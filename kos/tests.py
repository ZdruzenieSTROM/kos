from datetime import timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from unittest import mock

from allauth.account.models import EmailAddress
from django.contrib.admin import helpers
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.timezone import now

from kos import puzzle_import
from kos.emails import html_to_text
from kos.events import collect_events, group_events
from kos.forms import RegisterForm
from kos.models import (Game, Hint, HintTaken, Puzzle, PuzzleTeamState,
                        Submission, Team, Year)

User = get_user_model()


class DeleteTeamUsersTest(TestCase):
    """Mazanie používateľov tímov (admin akcie a management command)"""

    def setUp(self):
        year = Year.objects.create(
            name='2026', start=now() - timedelta(days=2),
            end=now() - timedelta(days=1),
            registration_deadline=now() - timedelta(days=3))
        self.game = Game.objects.create(name='Hra', year=year)
        self.other_game = Game.objects.create(name='Iná hra', year=year)
        self.user = User.objects.create_user(
            'tim', email='tim@example.com', password='x')
        self.team = Team.objects.create(
            name='Tím', user=self.user, game=self.game)
        self.other_user = User.objects.create_user(
            'iny', email='iny@example.com', password='x')
        self.other_team = Team.objects.create(
            name='Iný tím', user=self.other_user, game=self.other_game)
        self.admin = User.objects.create_superuser(
            'admin', email='admin@example.com', password='x')
        self.client.force_login(self.admin)

    def test_delete_user_keeps_team_and_email(self):
        self.assertTrue(self.team.delete_user())
        self.team.refresh_from_db()
        self.assertIsNone(self.team.user)
        self.assertEqual(self.team.email, 'tim@example.com')
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())

    def test_delete_user_skips_staff(self):
        self.user.is_staff = True
        self.user.save()
        self.assertFalse(self.team.delete_user())
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_game_action_requires_confirmation(self):
        url = reverse('admin:kos_game_changelist')
        data = {'action': 'delete_users',
                helpers.ACTION_CHECKBOX_NAME: [self.game.pk]}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Áno, zmazať')
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

        response = self.client.post(url, {**data, 'confirm': 'yes'})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.other_user.pk).exists())

    def test_team_action(self):
        url = reverse('admin:kos_team_changelist')
        response = self.client.post(url, {
            'action': 'delete_users',
            helpers.ACTION_CHECKBOX_NAME: [self.other_team.pk],
            'confirm': 'yes'})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(User.objects.filter(pk=self.other_user.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_management_command(self):
        call_command('deleteusers', self.game.pk, stdout=StringIO())
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.other_user.pk).exists())


class RegistrationDeadlineTest(TestCase):
    """Registrácia sa musí uzavrieť po deadline, aj keď server beží
    od skôr (regresia pre issue #157)."""

    def setUp(self):
        current = now()
        self.year = Year.objects.create(
            name='Kos test',
            start=current + timedelta(days=7),
            end=current + timedelta(days=8),
            is_public=True,
            is_active=True,
            registration_deadline=current + timedelta(days=1),
        )
        self.game = Game.objects.create(name='Hlavná', year=self.year)
        self.after_deadline = current + timedelta(days=2)

    def form_data(self):
        return {
            'team_name': 'Neskorý tím',
            'email': 'late@example.com',
            'password': 'tajneheslo123',
            'password2': 'tajneheslo123',
            'team_member_1': 'Jano',
            'game': self.game.pk,
        }

    def test_game_offered_before_deadline(self):
        form = RegisterForm()
        self.assertIn(self.game, form.fields['game'].queryset)

    def test_game_not_offered_after_deadline(self):
        # Deadline prejde až po importe modulu s formulárom.
        with mock.patch('kos.forms.now', return_value=self.after_deadline):
            form = RegisterForm()
            self.assertNotIn(self.game, form.fields['game'].queryset)

    def test_form_invalid_after_deadline(self):
        with mock.patch('kos.forms.now', return_value=self.after_deadline):
            form = RegisterForm(data=self.form_data())
            self.assertFalse(form.is_valid())
            self.assertIn('game', form.errors)

    def test_signup_view_rejects_after_deadline(self):
        with mock.patch('kos.forms.now', return_value=self.after_deadline):
            response = self.client.post(
                reverse('kos:registration'), self.form_data())
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Team.objects.exists())
        self.assertFalse(
            get_user_model().objects.filter(email='late@example.com').exists())


class OnlineLockAfterDeadlineTest(TestCase):
    """Po deadline registrácie sa is_online nesmie dať zmeniť ani
    podvrhnutým requestom (regresia pre issue #158)."""

    def setUp(self):
        current = now()
        year = Year.objects.create(
            name='Kos test',
            start=current + timedelta(days=1),
            end=current + timedelta(days=2),
            is_public=True,
            is_active=True,
            registration_deadline=current - timedelta(days=1),
        )
        Game.objects.create(name='Hlavná', year=year)
        self.user = get_user_model().objects.create_user(
            'team@example.com', 'team@example.com', 'tajneheslo123')
        self.client.force_login(self.user)
        self.url = reverse('kos:change-profile')

    def make_team(self, is_online):
        return Team.objects.create(
            name='Tím', user=self.user, game=Game.objects.get(),
            is_online=is_online, email=self.user.email)

    def test_offline_team_cannot_switch_to_online(self):
        team = self.make_team(is_online=False)
        self.client.post(self.url, {
            'team_name': 'Tím', 'team_member_1': 'Jano', 'is_online': 'on'})
        team.refresh_from_db()
        self.assertFalse(team.is_online)

    def test_online_team_stays_online_without_is_online_in_post(self):
        # Prehliadač disabled pole neodošle - tím nesmie spadnúť na offline.
        team = self.make_team(is_online=True)
        self.client.post(self.url, {
            'team_name': 'Tím', 'team_member_1': 'Jano'})
        team.refresh_from_db()
        self.assertTrue(team.is_online)
        self.assertEqual(
            list(team.members.values_list('name', flat=True)), ['Jano'])

    def test_is_online_rendered_disabled(self):
        self.make_team(is_online=True)
        response = self.client.get(self.url)
        self.assertTrue(response.context['form'].fields['is_online'].disabled)


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='noreply@example.com')
class TeamBulkEmailTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            'admin', 'admin@example.com', 'pass')
        self.client.force_login(self.admin)
        year = Year.objects.create(
            name='2026', start=now(), end=now() + timedelta(hours=5),
            registration_deadline=now(), contact_email='contact@example.com')
        self.game = Game.objects.create(name='Hra', year=year)

        self.user_verified = User.objects.create_user(
            'a@example.com', 'a@example.com', 'x')
        EmailAddress.objects.create(
            user=self.user_verified, email='a@example.com', verified=True, primary=True)
        self.user_unverified = User.objects.create_user(
            'b@example.com', 'b@example.com', 'x')
        EmailAddress.objects.create(
            user=self.user_unverified, email='b@example.com', verified=False, primary=True)

        self.team_own_email = Team.objects.create(
            name='Own', game=self.game, user=self.user_verified, email='team@example.com')
        self.team_user_email = Team.objects.create(
            name='UserMail', game=self.game, user=self.user_unverified)
        self.team_no_email = Team.objects.create(name='NoMail', game=self.game)
        self.url = reverse('admin:kos_team_changelist')

    def _post(self, teams, **extra):
        data = {
            'action': 'send_email',
            helpers.ACTION_CHECKBOX_NAME: [t.pk for t in teams],
            **extra,
        }
        return self.client.post(self.url, data, follow=True)

    def _login_staff_with(self, *codenames):
        staff = User.objects.create_user(
            'staff', 'staff@example.com', 'x', is_staff=True)
        staff.user_permissions.set(Permission.objects.filter(
            content_type__app_label='kos', codename__in=codenames))
        self.client.force_login(staff)

    def test_view_only_staff_cannot_send(self):
        self._login_staff_with('view_team')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        action_form = response.context['action_form']
        if action_form is not None:
            self.assertNotIn(
                'send_email', dict(action_form.fields['action'].choices))
        self._post([self.team_own_email], apply='1',
                   subject='Info', body='<p>Ahoj</p>')
        self.assertEqual(len(mail.outbox), 0)

    def test_staff_with_change_permission_can_send(self):
        self._login_staff_with('view_team', 'change_team')
        self._post([self.team_own_email], apply='1',
                   subject='Info', body='<p>Ahoj</p>')
        self.assertEqual(len(mail.outbox), 1)

    def test_contact_email_fallback(self):
        self.assertEqual(self.team_own_email.contact_email, 'team@example.com')
        self.assertEqual(self.team_user_email.contact_email, 'b@example.com')
        self.assertIsNone(self.team_no_email.contact_email)

    def test_intermediate_page_lists_recipients(self):
        teams = [self.team_own_email, self.team_user_email, self.team_no_email]
        response = self._post(teams)
        self.assertTemplateUsed(response, 'admin/kos/team/send_email.html')
        self.assertContains(response, 'team@example.com')
        self.assertContains(response, 'b@example.com')
        self.assertContains(response, 'bez emailovej adresy')
        self.assertEqual(len(mail.outbox), 0)

    def test_sends_one_email_per_team(self):
        teams = [self.team_own_email, self.team_user_email, self.team_no_email]
        body = '<p>Ahoj <strong>tím</strong>, viac na <a href="https://kos.strom.sk">webe</a>.</p>'
        response = self._post(teams, apply='1', subject='Info', body=body)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(
            sorted(m.to[0] for m in mail.outbox), ['b@example.com', 'team@example.com'])
        for message in mail.outbox:
            self.assertEqual(len(message.to), 1)
            self.assertEqual(message.cc, [])
            self.assertEqual(message.subject, 'Info')
            self.assertEqual(
                message.body, 'Ahoj tím, viac na webe (https://kos.strom.sk).')
            html, mimetype = message.alternatives[0]
            self.assertEqual(mimetype, 'text/html')
            self.assertIn(body, html)
            self.assertEqual(message.from_email, 'noreply@example.com')
            self.assertEqual(message.reply_to, ['contact@example.com'])
        self.assertContains(response, 'Odoslané emaily: 2')
        self.assertContains(response, 'NoMail')

    def test_shared_address_receives_one_email(self):
        twin = Team.objects.create(
            name='Twin', game=self.game, email='TEAM@example.com ')
        teams = [self.team_own_email, twin, self.team_user_email]
        response = self._post(teams)
        self.assertContains(response, 'nepošle sa znova', count=1)
        response = self._post(teams, apply='1', subject='Info', body='<p>Ahoj</p>')
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(
            sorted(m.to[0].lower() for m in mail.outbox),
            ['b@example.com', 'team@example.com'])
        self.assertContains(response, 'Odoslané emaily: 2')
        self.assertContains(response, 'email poslaný iba raz')

    def test_empty_html_body_is_invalid(self):
        response = self._post(
            [self.team_own_email], apply='1', subject='Info', body='<p><br></p>')
        self.assertTemplateUsed(response, 'admin/kos/team/send_email.html')
        self.assertEqual(len(mail.outbox), 0)

    def test_invalid_form_does_not_send(self):
        response = self._post([self.team_own_email], apply='1', subject='', body='')
        self.assertTemplateUsed(response, 'admin/kos/team/send_email.html')
        self.assertEqual(len(mail.outbox), 0)

    def test_email_confirmed_filter(self):
        response = self.client.get(self.url, {'email_confirmed': 'yes'})
        self.assertEqual(
            list(response.context['cl'].queryset), [self.team_own_email])
        response = self.client.get(self.url, {'email_confirmed': 'no'})
        self.assertEqual(
            set(response.context['cl'].queryset),
            {self.team_user_email, self.team_no_email})


class HtmlToTextTests(TestCase):
    def test_formatting_and_lists(self):
        html = ('<h2>Info</h2><p>Riadok <em>jeden</em><br>riadok dva</p>'
                '<ul><li>prvý</li><li>druhý</li></ul>'
                '<ol><li>a</li><li>b</li></ol>'
                '<p><a href="https://x.sk">https://x.sk</a> &amp; koniec</p>')
        self.assertEqual(
            html_to_text(html),
            'Info\n\nRiadok jeden\nriadok dva\n\n- prvý\n- druhý\n\n'
            '1. a\n2. b\n\nhttps://x.sk & koniec')


class HintsAndEventsTests(TestCase):
    """Čas zobratia hintov, odovzdania a admin stránka Udalosti"""

    def setUp(self):
        year = Year.objects.create(
            name='2026', start=now() - timedelta(hours=3),
            end=now() + timedelta(hours=3),
            registration_deadline=now() - timedelta(days=1))
        self.game = Game.objects.create(name='Hra', year=year)
        self.puzzle = Puzzle.objects.create(
            name='Prvá', game=self.game, solution='abc', level=1,
            skip_allowed_after=timedelta(hours=1))
        self.puzzle2 = Puzzle.objects.create(
            name='Druhá', game=self.game, solution='xyz', level=2,
            skip_allowed_after=timedelta(hours=1))
        self.hint = Hint.objects.create(
            puzzle=self.puzzle, text='<b>Nápoveda</b>', show_after=timedelta(0),
            count_as_penalty=True)
        self.dead = Hint.objects.create(
            puzzle=self.puzzle, text='Postup', show_after=timedelta(0),
            count_as_penalty=False, is_dead=True)
        self.dead.prerequisites.add(self.hint)
        self.user = User.objects.create_user('tim', password='x')
        self.team = Team.objects.create(
            name='Tím', user=self.user, game=self.game, is_online=True)
        self.other_team = Team.objects.create(
            name='Iný', game=self.game, is_online=True)
        self.state = PuzzleTeamState.get_or_create(self.team, self.puzzle)
        PuzzleTeamState.get_or_create(self.other_team, self.puzzle)
        self.admin = User.objects.create_superuser('admin', password='x')

    def test_hint_view_records_taken_at(self):
        self.client.force_login(self.user)
        before = now()
        self.client.post(reverse('kos:hint', kwargs={'pk': self.hint.pk}))
        taken = HintTaken.objects.get(team=self.team, hint=self.hint)
        self.assertGreaterEqual(taken.taken_at, before)
        self.assertIn(self.hint, self.team.hints_taken.all())

    def test_prerequisites_and_penalties_use_through_model(self):
        self.assertFalse(self.dead.all_prerequisites_met(self.team))
        self.team.hints_taken.add(self.hint)
        self.assertTrue(self.dead.all_prerequisites_met(self.team))
        self.assertFalse(self.hint.can_team_take(self.team))
        self.assertEqual(self.team.get_penalties(2), 1)

    def test_submitted_at_not_changed_on_save(self):
        self.state.submit_solution('zle')
        submission = Submission.objects.get()
        original = submission.submitted_at
        submission.competitor_answer = 'ine'
        submission.save()
        submission.refresh_from_db()
        self.assertEqual(submission.submitted_at, original)

    def test_collect_events_merges_sources(self):
        self.state.submit_solution('zle')
        self.team.hints_taken.add(self.hint)
        self.team.hints_taken.add(self.dead, through_defaults={'taken_at': None})
        self.state.submit_solution('abc')
        events = collect_events(self.game, team=self.team)
        self.assertEqual(
            [e.type for e in events],
            ['start', 'submission', 'hint', 'submission', 'solved', 'dead'])
        self.assertIsNone(events[-1].time)
        self.assertEqual(
            [e.type for e in collect_events(self.game, types=['start'])],
            ['start', 'start'])
        descending = collect_events(self.game, team=self.team, descending=True)
        self.assertEqual(descending[0].type, 'solved')

    def test_group_events_by_team(self):
        groups = group_events(collect_events(self.game), 'team')
        self.assertEqual([group for group, _ in groups],
                         [self.other_team, self.team])

    def test_events_admin_view(self):
        self.state.submit_solution('zle')
        self.client.force_login(self.admin)
        url = reverse('admin:kos_gameevent_changelist')
        response = self.client.get(url, {
            'game': self.game.pk, 'team': self.team.pk, 'group_by': 'puzzle'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'zle')
        self.assertEqual(len(response.context['groups']), 1)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_events_admin_view_requires_permission(self):
        staff = User.objects.create_user('staff', password='x', is_staff=True)
        self.client.force_login(staff)
        response = self.client.get(
            reverse('admin:kos_gameevent_changelist'), {'game': self.game.pk})
        self.assertEqual(response.status_code, 403)

    def test_events_in_admin_menu(self):
        url = reverse('admin:kos_gameevent_changelist')
        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin:index'))
        self.assertContains(response, f'href="{url}"')
        self.assertNotContains(response, f'href="{url}add/"')
        # Staff bez oprávnení položku v menu nevidí
        staff = User.objects.create_user('staff', password='x', is_staff=True)
        staff.user_permissions.add(
            Permission.objects.get(codename='view_puzzleteamstate'))
        self.client.force_login(staff)
        self.assertNotContains(self.client.get(reverse('admin:index')), f'href="{url}"')

    def test_admin_changelists_render(self):
        self.team.hints_taken.add(self.hint)
        self.state.submit_solution('zle')
        self.client.force_login(self.admin)
        for name in ('puzzleteamstate', 'submission', 'hinttaken', 'game'):
            response = self.client.get(reverse(f'admin:kos_{name}_changelist'))
            self.assertEqual(response.status_code, 200, name)
        response = self.client.get(
            reverse('admin:kos_team_change', args=[self.team.pk]))
        self.assertEqual(response.status_code, 200)


class SubmitAfterGameEndTest(TestCase):
    """Po konci hry sa nesmie dať odovzdať riešenie, ani keď má tím
    ešte načítanú stránku (regresia pre issue #152)."""

    def setUp(self):
        current = now()
        self.year = Year.objects.create(
            name='Kos test',
            start=current - timedelta(hours=5),
            end=current + timedelta(hours=1),
            is_public=True,
            is_active=True,
            registration_deadline=current - timedelta(days=1),
        )
        self.game = Game.objects.create(name='Hlavná', year=self.year)
        self.puzzle = Puzzle.objects.create(
            name='Šifra', game=self.game, solution='RIESENIE',
            unlock_code='KOD', file='zadanie.pdf', level=1,
            skip_allowed_after=timedelta(0))
        self.user = User.objects.create_user(
            'team@example.com', 'team@example.com', 'tajneheslo123')
        self.team = Team.objects.create(
            name='Tím', user=self.user, game=self.game, is_online=True)
        PuzzleTeamState.get_or_create(team=self.team, puzzle=self.puzzle)
        self.client.force_login(self.user)

    def end_game(self):
        self.year.end = now() - timedelta(minutes=1)
        self.year.save()

    def test_can_submit_during_game(self):
        self.assertTrue(self.puzzle.can_team_submit(self.team))
        self.assertTrue(self.puzzle.can_team_skip(self.team))

    def test_cannot_submit_or_skip_after_end(self):
        self.end_game()
        self.puzzle.refresh_from_db()
        self.assertFalse(self.puzzle.can_team_submit(self.team))
        self.assertFalse(self.puzzle.can_team_skip(self.team))

    def test_post_after_end_is_rejected(self):
        self.end_game()
        self.client.post(reverse('kos:game'), {
            'answer': 'RIESENIE', 'puzzle': self.puzzle.pk})
        state = PuzzleTeamState.objects.get(
            team=self.team, puzzle=self.puzzle)
        self.assertFalse(state.solved)
        self.assertFalse(state.submissions.exists())
        self.team.refresh_from_db()
        self.assertEqual(self.team.current_level, 1)


class PuzzleOtherGameAccessTest(TestCase):
    """Tím nesmie pristupovať k šifrám z inej kategórie (hry) cez URL"""

    def setUp(self):
        self.year = Year.objects.create(
            name='2026', start=now() - timedelta(hours=1),
            end=now() + timedelta(hours=5),
            registration_deadline=now() - timedelta(days=1))
        self.game = Game.objects.create(name='Hra', year=self.year)
        self.other_game = Game.objects.create(name='Iná hra', year=self.year)
        self.puzzle = Puzzle.objects.create(
            name='Moja', game=self.game, solution='a', unlock_code='u',
            file='moja.pdf', level=1, skip_allowed_after=timedelta(0))
        self.other_puzzle = Puzzle.objects.create(
            name='Cudzia', game=self.other_game, solution='b', unlock_code='v',
            file='cudzia.pdf', level=1, skip_allowed_after=timedelta(0))
        self.other_hint = Hint.objects.create(
            puzzle=self.other_puzzle, text='hint', show_after=timedelta(0),
            count_as_penalty=False)
        self.user = User.objects.create_user(
            'tim', email='tim@example.com', password='x')
        self.team = Team.objects.create(
            name='Tím', user=self.user, game=self.game, is_online=True)
        self.client.force_login(self.user)

    def test_cannot_open_puzzle_from_other_game(self):
        response = self.client.get(
            reverse('kos:puzzle', args=[self.other_puzzle.pk]))
        self.assertEqual(response.status_code, 403)

    def test_cannot_submit_to_puzzle_from_other_game(self):
        self.client.post(reverse('kos:game'), {
            'answer': 'b', 'puzzle': self.other_puzzle.pk})
        self.team.refresh_from_db()
        self.assertEqual(self.team.current_level, 1)
        self.assertFalse(PuzzleTeamState.objects.filter(
            team=self.team, puzzle=self.other_puzzle).exists())

    def test_cannot_skip_or_take_hint_from_other_game(self):
        self.assertFalse(self.other_puzzle.can_team_skip(self.team))
        self.assertFalse(self.other_hint.can_team_take(self.team))
        response = self.client.post(
            reverse('kos:hint', args=[self.other_hint.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.team.hints_taken.exists())

    def test_permission_checks_ok_for_own_game(self):
        self.assertTrue(self.puzzle.is_in_team_game(self.team))
        self.assertFalse(self.other_puzzle.is_in_team_game(self.team))
        self.assertFalse(self.puzzle.is_in_team_game(None))


class PuzzleOtherGameAfterGameTest(TestCase):
    """Po zverejnení riešení neverejného ročníka vidí tím len svoju kategóriu"""

    def setUp(self):
        self.year = Year.objects.create(
            name='2026', start=now() - timedelta(days=2),
            end=now() - timedelta(days=1),
            registration_deadline=now() - timedelta(days=3),
            is_public=False, solutions_public=True)
        self.game = Game.objects.create(name='Moja kategória', year=self.year)
        self.other_game = Game.objects.create(
            name='Cudzia kategória', year=self.year)
        self.puzzle = Puzzle.objects.create(
            name='Moja', game=self.game, solution='a', unlock_code='u',
            file='moja.pdf', pdf_solution='moja_r.pdf', level=1,
            skip_allowed_after=timedelta(0))
        self.other_puzzle = Puzzle.objects.create(
            name='Cudzia', game=self.other_game, solution='b', unlock_code='v',
            file='cudzia.pdf', pdf_solution='cudzia_r.pdf', level=1,
            skip_allowed_after=timedelta(0))
        self.user = User.objects.create_user(
            'tim', email='tim@example.com', password='x')
        self.team = Team.objects.create(
            name='Tím', user=self.user, game=self.game)
        self.client.force_login(self.user)

    def test_cannot_open_other_game_puzzle_or_solution(self):
        for name in ('kos:puzzle', 'kos:puzzle-solution'):
            response = self.client.get(
                reverse(name, args=[self.other_puzzle.pk]))
            self.assertEqual(response.status_code, 403)

    def test_archive_lists_only_own_game(self):
        response = self.client.get(reverse('kos:puzzle-archive-latest'))
        self.assertContains(response, 'Moja kategória')
        self.assertNotContains(response, 'Cudzia kategória')

    def test_public_year_shows_all_games(self):
        self.year.is_public = True
        self.year.save()
        response = self.client.get(reverse('kos:puzzle-archive-latest'))
        self.assertContains(response, 'Cudzia kategória')


class TeamPaymentTest(TestCase):
    """Platba sa vyžaduje podľa poplatku za aktuálnu verziu tímu a uhradená
    suma sa pri registrácii nenastavuje automaticky (regresia pre issue #135)."""

    def setUp(self):
        current = now()
        self.year = Year.objects.create(
            name='Kos test',
            start=current + timedelta(days=7),
            end=current + timedelta(days=8),
            is_public=True,
            is_active=True,
            registration_deadline=current + timedelta(days=1),
        )
        self.game = Game.objects.create(
            name='Hlavná', year=self.year, price_online=0, price_offline=10)
        self.user = User.objects.create_user(
            'team@example.com', 'team@example.com', 'tajneheslo123')

    def make_team(self, is_online, amount_paid=0, name='Tím', user=None):
        user = user or self.user
        return Team.objects.create(
            name=name, user=user, game=self.game,
            is_online=is_online, amount_paid=amount_paid, email=user.email)

    def test_online_signup_does_not_set_amount_paid(self):
        self.client.post(reverse('kos:registration'), {
            'team_name': 'Nový tím',
            'email': 'new@example.com',
            'password': 'tajneheslo123',
            'password2': 'tajneheslo123',
            'team_member_1': 'Jano',
            'game': self.game.pk,
            'is_online': 'on',
        })
        team = Team.objects.get(name='Nový tím')
        self.assertTrue(team.is_online)
        self.assertEqual(team.amount_paid, 0)
        self.assertFalse(team.payment_required)

    def test_switch_to_offline_requires_payment(self):
        team = self.make_team(is_online=True)
        self.assertFalse(team.payment_outstanding)
        self.client.force_login(self.user)
        self.client.post(reverse('kos:change-profile'), {
            'team_name': 'Tím', 'team_member_1': 'Jano'})
        team.refresh_from_db()
        self.assertFalse(team.is_online)
        self.assertTrue(team.payment_required)
        self.assertTrue(team.payment_outstanding)

    def test_switch_to_pricier_version_needs_top_up(self):
        self.game.price_online = 5
        self.game.save()
        team = self.make_team(is_online=True, amount_paid=5)
        self.assertTrue(team.paid)
        team.is_online = False
        self.assertFalse(team.paid)
        self.assertEqual(team.amount_due, 5)

    def test_profile_hides_payment_for_free_version(self):
        self.make_team(is_online=True)
        self.client.force_login(self.user)
        response = self.client.get(reverse('kos:change-profile'))
        self.assertNotContains(response, 'Platbu za súťaž zatiaľ neevidujeme')
        self.assertNotContains(response, 'Platba prijatá')

    def test_profile_shows_payment_status_for_paid_version(self):
        team = self.make_team(is_online=False)
        self.client.force_login(self.user)
        url = reverse('kos:change-profile')
        self.assertContains(
            self.client.get(url), 'Platbu za súťaž zatiaľ neevidujeme')
        team.amount_paid = 4
        team.save()
        self.assertContains(self.client.get(url), 'zostáva doplatiť 6.00')
        team.mark_paid()
        self.assertContains(self.client.get(url), 'Platba prijatá')

    def test_admin_mark_paid_action_and_filter(self):
        admin_user = User.objects.create_superuser(
            'admin@example.com', 'admin@example.com', 'tajneheslo123')
        self.client.force_login(admin_user)
        offline = self.make_team(is_online=False, name='Offline')
        partial = self.make_team(
            is_online=False, amount_paid=3, name='Čiastočne',
            user=User.objects.create_user('p@example.com', 'p@example.com', 'x'))
        free = self.make_team(
            is_online=True, name='Online',
            user=User.objects.create_user('o@example.com', 'o@example.com', 'x'))
        url = reverse('admin:kos_team_changelist')

        def filtered(value):
            response = self.client.get(url, {'payment': value})
            return set(response.context['cl'].queryset)

        self.assertEqual(filtered('unpaid'), {offline})
        self.assertEqual(filtered('partial'), {partial})
        self.assertEqual(filtered('paid'), set())
        self.assertEqual(filtered('free'), {free})

        self.client.post(url, {
            'action': 'mark_paid',
            helpers.ACTION_CHECKBOX_NAME: [offline.pk, partial.pk],
        })
        offline.refresh_from_db()
        partial.refresh_from_db()
        self.assertEqual(offline.amount_paid, 10)
        self.assertEqual(partial.amount_paid, 10)
        self.assertEqual(filtered('paid'), {offline, partial})

    def test_admin_form_mark_paid_checkbox(self):
        from kos.admin import TeamAdminForm
        team = self.make_team(is_online=False)
        form = TeamAdminForm(instance=team, data={
            'name': team.name, 'game': self.game.pk, 'current_level': 1,
            'amount_paid': '0', 'is_public': 'on', 'mark_paid': 'on',
        })
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        team.refresh_from_db()
        self.assertEqual(team.amount_paid, 10)
        self.assertTrue(team.paid)


class ResultsSkippedPuzzlesTest(TestCase):
    """Výsledková listina zobrazuje počet preskočených šifier (issue #147)."""

    def setUp(self):
        current = now()
        self.year = Year.objects.create(
            name='Kos test',
            start=current - timedelta(hours=5),
            end=current + timedelta(hours=1),
            is_public=True,
            registration_deadline=current - timedelta(days=1),
        )
        self.game = Game.objects.create(name='Hlavná', year=self.year)
        puzzles = [
            Puzzle.objects.create(
                name=f'Šifra {level}', game=self.game, solution='RIESENIE',
                unlock_code=f'KOD{level}', file='zadanie.pdf', level=level,
                skip_allowed_after=timedelta(0))
            for level in (1, 2, 3)
        ]
        self.team = Team.objects.create(
            name='Tím', game=self.game, is_online=True, is_public=True)
        PuzzleTeamState.objects.create(
            team=self.team, puzzle=puzzles[0], solved=True, ended_at=current)
        PuzzleTeamState.objects.create(
            team=self.team, puzzle=puzzles[1], skipped=True, ended_at=current)
        PuzzleTeamState.objects.create(
            team=self.team, puzzle=puzzles[2], skipped=True, ended_at=current)

    def test_generate_results_counts_skipped(self):
        row = self.game.generate_results()['online_teams'][0]
        self.assertEqual(row['solved_puzzles'], 1)
        self.assertEqual(row['skipped_puzzles'], 2)

    def test_results_page_shows_skipped_column(self):
        response = self.client.get(
            reverse('kos:results', kwargs={'pk': self.year.pk}))
        self.assertContains(response, 'Počet preskočených šifier')
        self.assertContains(response, '<td>2</td>', html=True)

    def test_old_frozen_results_without_skipped(self):
        self.game.frozen_results_json = (
            '{"name": "x", "offline_teams": [], "online_teams": [{"place": 1, '
            '"name": "Tím", "members_joined": "", "solved_puzzles": 1, '
            '"last_correct_submission": null}]}')
        self.game.save()
        response = self.client.get(
            reverse('kos:results', kwargs={'pk': self.year.pk}))
        self.assertContains(response, '<td>-</td>', html=True)


class PuzzleImportTest(TestCase):
    """Import šifier z xlsx tabuľky (kos.puzzle_import a sprievodca v admine)"""

    HEADER = ['č. šifry', 'Sifra', 'Miesto', 'Hint P', 'Hint P time',
              'Hint Z1', 'Hint Z1 time', 'Hint Z2', 'Hint Z2 time', 'Dead',
              'Dead P time', 'Dead Z time', 'Skip P time', 'Skip Z time',
              'Riesenie']

    def setUp(self):
        self.year = Year.objects.create(
            name='2027', start=now(), end=now() + timedelta(hours=5),
            registration_deadline=now())
        self.advanced = Game.objects.create(name='Pokročilí', year=self.year)
        self.beginner = Game.objects.create(name='Začiatočníci', year=self.year)

    def row(self, level=1, **overrides):
        values = dict(zip(self.HEADER, [
            level, f'Šifra {level}', 'Park', 'Hint P\ndruhý riadok', 45,
            'https://example.com/a', 30, 'Hint Z2', 50, 'Dead text', 85, 75,
            115, 105, 'riesenie']))
        values.update(overrides)
        return [values[column] for column in self.HEADER]

    def workbook(self, rows, header=None):
        from openpyxl import Workbook  # pylint: disable=import-outside-toplevel
        workbook = Workbook()
        workbook.active.append(header or self.HEADER)
        for row in rows:
            workbook.active.append(row)
        output = BytesIO()
        workbook.save(output)
        output.seek(0)
        output.name = 'sifry.xlsx'
        return output

    def test_parse_rules(self):
        parsed = puzzle_import.parse_rows([self.HEADER, self.row()])
        self.assertEqual(parsed.errors, [])
        advanced, beginner = parsed.advanced[0], parsed.beginner[0]
        self.assertEqual(advanced.skip_allowed_after, timedelta(minutes=115))
        self.assertEqual(beginner.skip_allowed_after, timedelta(minutes=105))
        self.assertEqual(
            [(h.show_after, h.hint_penalty, h.count_as_penalty, h.is_dead)
             for h in advanced.hints],
            [(timedelta(minutes=45), timedelta(minutes=15), True, False),
             (timedelta(minutes=85), timedelta(minutes=15), False, True)])
        self.assertEqual(
            [(h.show_after, h.hint_penalty, h.count_as_penalty, h.is_dead)
             for h in beginner.hints],
            [(timedelta(minutes=30), timedelta(0), False, False),
             (timedelta(minutes=50), timedelta(0), False, False),
             (timedelta(minutes=75), timedelta(0), False, True)])
        self.assertEqual(advanced.hints[0].text, 'Hint P<br>druhý riadok')
        self.assertEqual(
            beginner.hints[0].text,
            '<a href="https://example.com/a" target="_blank">https://example.com/a</a>')

    def test_parse_columns_by_header(self):
        header = list(reversed(self.HEADER))
        header[-1] = 'č. čifry'  # preklep v pôvodnej tabuľke
        parsed = puzzle_import.parse_rows(
            [header, list(reversed(self.row(level=3)))])
        self.assertEqual(parsed.errors, [])
        self.assertEqual(parsed.advanced[0].level, 3)

    def test_parse_errors(self):
        parsed = puzzle_import.parse_rows([self.HEADER[:-1]])
        self.assertIn('Chýba povinný stĺpec „Riesenie“.', parsed.errors)

        parsed = puzzle_import.parse_rows([
            self.HEADER,
            self.row(**{'Riesenie': None, 'Hint P time': 12.5}),
            self.row(level=2, **{'Hint Z2 time': 20}),
            self.row(level=2),
        ])
        self.assertEqual(len(parsed.errors), 4, parsed.errors)

    def test_import_creates_puzzles_and_hints(self):
        puzzle_import.import_puzzles(
            self.workbook([self.row(1), self.row(2)]),
            self.year, self.advanced, self.beginner)
        self.assertEqual(self.advanced.puzzle_set.count(), 2)
        puzzle = self.beginner.puzzle_set.get(level=2)
        self.assertEqual(puzzle.unlock_code, 'Šifra 2')
        hints = list(puzzle.hint_set.order_by('show_after'))
        self.assertEqual(len(hints), 3)
        self.assertEqual(list(hints[1].prerequisites.all()), [hints[0]])
        self.assertEqual(list(hints[2].prerequisites.all()), [hints[1]])
        self.assertFalse(hints[0].prerequisites.exists())

    def test_import_refuses_game_with_puzzles(self):
        puzzle_import.import_puzzles(
            self.workbook([self.row()]), self.year, self.advanced, self.beginner)
        with self.assertRaises(puzzle_import.PuzzleImportError):
            puzzle_import.import_puzzles(
                self.workbook([self.row()]), self.year, self.advanced, self.beginner)
        self.assertEqual(Puzzle.objects.count(), 2)

    def test_import_nothing_saved_on_error(self):
        with self.assertRaises(puzzle_import.PuzzleImportError):
            puzzle_import.import_puzzles(
                self.workbook([self.row(1), self.row(2, Sifra=None)]),
                self.year, self.advanced, self.beginner)
        self.assertFalse(Puzzle.objects.exists())

    def test_import_creates_games(self):
        result = puzzle_import.import_puzzles(
            self.workbook([self.row()]), self.year,
            puzzle_import.NewGame('Nová P', Decimal('5'), Decimal('3')),
            self.beginner)
        game = Game.objects.get(name='Nová P')
        self.assertEqual(result.advanced_game, game)
        self.assertEqual(game.year, self.year)
        self.assertEqual(game.price_offline, Decimal('5'))
        self.assertEqual(game.puzzle_set.count(), 1)
        self.assertEqual(self.beginner.puzzle_set.count(), 1)

    def test_import_no_game_created_on_error(self):
        with self.assertRaises(puzzle_import.PuzzleImportError):
            puzzle_import.import_puzzles(
                self.workbook([self.row(Sifra=None)]), self.year,
                puzzle_import.NewGame('P'), puzzle_import.NewGame('Z'))
        self.assertEqual(Game.objects.count(), 2)

    def test_import_refuses_game_from_other_year(self):
        other_year = Year.objects.create(
            name='2028', start=now(), end=now(), registration_deadline=now())
        errors = puzzle_import.check_games(
            other_year, self.advanced, puzzle_import.NewGame('Z'))
        self.assertEqual(len(errors), 1, errors)

    def test_admin_creates_games(self):
        admin = User.objects.create_superuser(
            'admin', email='admin@example.com', password='x')
        self.client.force_login(admin)
        url = reverse('admin:kos_year_import_puzzles', args=[self.year.pk])
        games = {'advanced_game': '', 'advanced_name': 'P 2027',
                 'advanced_price_offline': '4', 'advanced_price_online': '2',
                 'beginner_game': '', 'beginner_name': 'Z 2027'}
        response = self.client.post(
            url, {**games, 'file': self.workbook([self.row()])})
        self.assertContains(response, 'Potvrdiť import')
        self.assertEqual(Game.objects.count(), 2)

        response = self.client.post(url, {
            **games, 'content': response.context['content'], 'confirm': '1'})
        self.assertEqual(response.status_code, 302)
        advanced = Game.objects.get(name='P 2027', year=self.year)
        self.assertEqual(advanced.price_online, Decimal('2'))
        self.assertEqual(advanced.puzzle_set.count(), 1)
        self.assertEqual(
            Game.objects.get(name='Z 2027', year=self.year).puzzle_set.count(), 1)

    def test_admin_new_game_needs_name(self):
        admin = User.objects.create_superuser(
            'admin', email='admin@example.com', password='x')
        self.client.force_login(admin)
        url = reverse('admin:kos_year_import_puzzles', args=[self.year.pk])
        response = self.client.post(url, {
            'advanced_game': self.advanced.pk, 'beginner_name': ' ',
            'file': self.workbook([self.row()])})
        self.assertNotContains(response, 'Potvrdiť import')
        self.assertContains(response, 'Zadaj názov novej šifrovačky')

    def test_admin_preview_and_confirm(self):
        admin = User.objects.create_superuser(
            'admin', email='admin@example.com', password='x')
        self.client.force_login(admin)
        url = reverse('admin:kos_year_import_puzzles', args=[self.year.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        games = {'advanced_game': self.advanced.pk,
                 'beginner_game': self.beginner.pk}

        response = self.client.post(
            url, {**games, 'file': self.workbook([self.row()])})
        self.assertContains(response, 'Potvrdiť import')
        self.assertFalse(Puzzle.objects.exists())

        content = response.context['content']
        response = self.client.post(
            url, {**games, 'content': content, 'confirm': '1'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Puzzle.objects.count(), 2)
        self.assertEqual(Hint.objects.count(), 5)

    def test_admin_template_download(self):
        admin = User.objects.create_superuser(
            'admin', email='admin@example.com', password='x')
        self.client.force_login(admin)
        response = self.client.get(reverse('admin:kos_year_import_template'))
        self.assertEqual(response.status_code, 200)
        parsed = puzzle_import.parse_workbook(BytesIO(response.content))
        self.assertEqual(parsed.errors, ['Tabuľka neobsahuje žiadne šifry.'])

    def test_admin_import_only_for_superuser(self):
        staff = User.objects.create_user(
            'staff', email='staff@example.com', password='x', is_staff=True)
        staff.user_permissions.set(Permission.objects.filter(
            content_type__app_label='kos'))
        self.client.force_login(staff)
        url = reverse('admin:kos_year_import_puzzles', args=[self.year.pk])
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.get(
            reverse('admin:kos_year_import_template')).status_code, 403)
        response = self.client.get(reverse('admin:kos_year_changelist'))
        self.assertNotContains(response, 'Importovať šifry')
