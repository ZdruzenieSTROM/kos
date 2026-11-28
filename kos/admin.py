"""Admin for Kos app"""
import base64
import io
import json

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.core.exceptions import PermissionDenied
from django.db.models import F
from django.core.mail import EmailMultiAlternatives, get_connection
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.timezone import localtime

from kos import models, puzzle_import
from kos.emails import html_to_text, wrap_html
from kos.events import EVENT_TYPES, collect_events, group_events

# pylint: disable=missing-docstring


def delete_team_users(modeladmin, request, selected, teams):
    """
    Spoločná logika pre admin akcie na zmazanie používateľov tímov.
    Najprv zobrazí potvrdzovaciu stránku, po potvrdení používateľov zmaže."""
    teams = teams.select_related('user', 'game')
    if request.POST.get('confirm'):
        deleted = sum(1 for team in teams if team.delete_user())
        modeladmin.message_user(
            request, f'Zmazaných používateľov: {deleted}', messages.SUCCESS)
        return None

    teams_with_user = [team for team in teams if team.user is not None]
    context = {
        **modeladmin.admin_site.each_context(request),
        'title': 'Zmazať používateľov tímov',
        'opts': modeladmin.model._meta,
        'queryset': selected,
        'action_checkbox_name': helpers.ACTION_CHECKBOX_NAME,
        'action': request.POST.get('action'),
        'to_delete': [team for team in teams_with_user
                      if not (team.user.is_staff or team.user.is_superuser)],
        'skipped': [team for team in teams_with_user
                    if team.user.is_staff or team.user.is_superuser],
    }
    return TemplateResponse(
        request, 'admin/kos/delete_team_users_confirmation.html', context)


class TeamMemberInline(admin.TabularInline):
    model = models.TeamMember


class HintTakenInline(admin.TabularInline):
    model = models.HintTaken
    fields = ('hint', 'taken_at')
    autocomplete_fields = ('hint',)
    extra = 0


class EmailConfirmedFilter(admin.SimpleListFilter):
    title = 'email potvrdený'
    parameter_name = 'email_confirmed'

    def lookups(self, request, model_admin):
        return (('yes', 'Áno'), ('no', 'Nie'))

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return queryset.filter(user__emailaddress__verified=True).distinct()
        if self.value() == 'no':
            return queryset.exclude(user__emailaddress__verified=True)
        return queryset


class PaymentStatusFilter(admin.SimpleListFilter):
    """Stav platby podľa poplatku za aktuálnu verziu hry tímu"""
    title = 'stav platby'
    parameter_name = 'payment'

    def lookups(self, request, model_admin):
        return (
            ('unpaid', 'Neuhradené'),
            ('partial', 'Čiastočne uhradené'),
            ('paid', 'Uhradené'),
            ('free', 'Bez poplatku'),
        )

    def queryset(self, request, queryset):
        queryset = queryset.annotate(_price=models.Team.price_expression())
        required = queryset.filter(_price__gt=0)
        if self.value() == 'unpaid':
            return required.filter(amount_paid__lte=0)
        if self.value() == 'partial':
            return required.filter(
                amount_paid__gt=0, amount_paid__lt=F('_price'))
        if self.value() == 'paid':
            return required.filter(amount_paid__gte=F('_price'))
        if self.value() == 'free':
            return queryset.filter(_price__lte=0)
        return queryset


class TeamAdminForm(forms.ModelForm):
    mark_paid = forms.BooleanField(
        label='Označiť ako uhradené', required=False,
        help_text='Nastaví uhradenú sumu na výšku poplatku za aktuálnu verziu hry.')

    class Meta:
        model = models.Team
        fields = '__all__'

    def clean(self):
        cleaned_data = super().clean()
        game = cleaned_data.get('game')
        if cleaned_data.get('mark_paid') and game is not None:
            price = (game.price_online if cleaned_data.get('is_online')
                     else game.price_offline)
            amount_paid = cleaned_data.get('amount_paid') or 0
            cleaned_data['amount_paid'] = max(amount_paid, price)
        return cleaned_data


class TeamEmailForm(forms.Form):
    subject = forms.CharField(label='Predmet', max_length=200)
    body = forms.CharField(label='Text správy', widget=forms.Textarea(
        attrs={'rows': 15, 'cols': 80, 'class': 'rich-text-source'}))

    def clean_body(self):
        body = self.cleaned_data['body']
        if not html_to_text(body):
            raise forms.ValidationError('Text správy nesmie byť prázdny.')
        return body


@admin.register(models.Team)
class TeamAdmin(admin.ModelAdmin):
    form = TeamAdminForm
    list_display = ('name', 'game', 'is_online', 'payment_status')
    list_filter = ('game', 'is_online', PaymentStatusFilter, EmailConfirmedFilter)
    inlines = [TeamMemberInline, HintTakenInline]
    search_fields = ('name',)
    list_select_related = ('game',)

    @admin.display(description='Platba', ordering='amount_paid')
    def payment_status(self, team):
        if not team.payment_required:
            return '—'
        return f'{team.amount_paid} / {team.price} €'

    actions = ['send_email', 'delete_users', 'mark_paid']

    @admin.action(description='Označiť vybrané tímy ako uhradené',
                  permissions=['change'])
    def mark_paid(self, request, queryset):
        """Nastaví uhradenú sumu na výšku poplatku za aktuálnu verziu hry"""
        teams = list(queryset.select_related('game'))
        for team in teams:
            team.mark_paid()
        self.message_user(
            request, f'Označených ako uhradené: {len(teams)}', messages.SUCCESS)

    @admin.action(description='Zmaž používateľov vybraných tímov',
                  permissions=['delete'])
    def delete_users(self, request, queryset):
        """Zmaže používateľov vybraných tímov"""
        return delete_team_users(self, request, queryset, queryset)

    @admin.action(description='Poslať email vybraným tímom',
                  permissions=['change'])
    def send_email(self, request, queryset):
        """Pošle email každému vybranému tímu zvlášť"""
        teams = list(queryset.select_related('user', 'game__year'))
        form = TeamEmailForm(request.POST if 'apply' in request.POST else None)

        if form.is_bound and form.is_valid():
            self._send_team_emails(request, teams, form.cleaned_data)
            return None

        context = {
            **self.admin_site.each_context(request),
            'title': 'Poslať email vybraným tímom',
            'opts': self.model._meta,
            'form': form,
            'recipients': self._plan_recipients(teams),
            'queryset': queryset,
            'action_checkbox_name': helpers.ACTION_CHECKBOX_NAME,
            'action_name': 'send_email',
        }
        return TemplateResponse(
            request, 'admin/kos/team/send_email.html', context)

    @staticmethod
    def _plan_recipients(teams):
        """Vráti zoznam (tím, adresa, tím s rovnakou adresou ktorému už email ide).
        Na každú adresu (bez ohľadu na veľkosť písmen) sa pošle iba jeden email."""
        first_team_by_address = {}
        rows = []
        for team in teams:
            address = (team.contact_email or '').strip() or None
            duplicate_of = None
            if address:
                key = address.lower()
                duplicate_of = first_team_by_address.setdefault(key, team)
                if duplicate_of is team:
                    duplicate_of = None
            rows.append((team, address, duplicate_of))
        return rows

    def _send_team_emails(self, request, teams, data):
        sent = 0
        failed = []
        no_email = []
        duplicates = []
        connection = get_connection()
        text_body = html_to_text(data['body'])
        html_body = wrap_html(data['body'])
        for team, address, duplicate_of in self._plan_recipients(teams):
            if not address:
                no_email.append(team.name)
                continue
            if duplicate_of is not None:
                duplicates.append(f'{team.name} (= {duplicate_of.name})')
                continue
            year = team.game.year
            reply_to = [year.contact_email] if year is not None and year.contact_email else None
            message = EmailMultiAlternatives(
                subject=data['subject'],
                body=text_body,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[address],
                reply_to=reply_to,
                connection=connection,
            )
            message.attach_alternative(html_body, 'text/html')
            try:
                message.send()
                sent += 1
            except Exception:  # pylint: disable=broad-except
                failed.append(f'{team.name} ({address})')

        self.message_user(request, f'Odoslané emaily: {sent}', messages.SUCCESS)
        if no_email:
            self.message_user(
                request, 'Tímy bez emailovej adresy: ' + ', '.join(no_email),
                messages.WARNING)
        if duplicates:
            self.message_user(
                request, 'Rovnaká adresa ako iný tím, email poslaný iba raz: '
                + ', '.join(duplicates), messages.INFO)
        if failed:
            self.message_user(
                request, 'Nepodarilo sa odoslať: ' + ', '.join(failed),
                messages.ERROR)


@admin.register(models.Puzzle)
class PuzzleAdmin(admin.ModelAdmin):
    list_display = ('name', 'game', 'location')
    list_filter = ('game',)
    search_fields = ('name',)


class PuzzleImportForm(forms.Form):
    file = forms.FileField(
        label='Tabuľka (xlsx)', required=False,
        help_text='Jeden riadok na šifru, stĺpce podľa šablóny.')
    content = forms.CharField(widget=forms.HiddenInput, required=False)

    # (prefix polí, nadpis, predvolený názov novej šifrovačky)
    CATEGORIES = (('advanced', 'Pokročilí (P)', 'Pokročilí'),
                  ('beginner', 'Začiatočníci (Z)', 'Začiatočníci'))

    def __init__(self, *args, year, **kwargs):
        super().__init__(*args, **kwargs)
        games = year.games.select_related('year').order_by('pk')
        for prefix, _, default_name in self.CATEGORIES:
            self.fields[f'{prefix}_game'] = forms.ModelChoiceField(
                label='Šifrovačka', queryset=games, required=False,
                empty_label='— vytvoriť novú —')
            self.fields[f'{prefix}_name'] = forms.CharField(
                label='Názov novej', max_length=100, initial=default_name,
                required=False)
            self.fields[f'{prefix}_price_offline'] = forms.DecimalField(
                label='Poplatok terénna', max_digits=5, decimal_places=2,
                initial=0, min_value=0, required=False)
            self.fields[f'{prefix}_price_online'] = forms.DecimalField(
                label='Poplatok online', max_digits=5, decimal_places=2,
                initial=0, min_value=0, required=False)

    def categories(self):
        """Polia zoskupené podľa kategórie pre šablónu"""
        return [(title, [self[f'{prefix}_{name}'] for name in
                         ('game', 'name', 'price_offline', 'price_online')])
                for prefix, title, _ in self.CATEGORIES]

    def clean(self):
        cleaned_data = super().clean()
        for prefix, title, _ in self.CATEGORIES:
            game = cleaned_data.get(f'{prefix}_game')
            if game is None:
                name = (cleaned_data.get(f'{prefix}_name') or '').strip()
                if not name:
                    self.add_error(f'{prefix}_name',
                                   f'Zadaj názov novej šifrovačky – {title}.')
                game = puzzle_import.NewGame(
                    name=name,
                    price_offline=cleaned_data.get(
                        f'{prefix}_price_offline') or 0,
                    price_online=cleaned_data.get(f'{prefix}_price_online') or 0)
            cleaned_data[prefix] = game
        if cleaned_data.get('file'):
            cleaned_data['data'] = cleaned_data['file'].read()
        elif cleaned_data.get('content'):
            try:
                cleaned_data['data'] = base64.b64decode(
                    cleaned_data['content'], validate=True)
            except ValueError as exc:
                raise forms.ValidationError(
                    'Neplatný obsah súboru, nahraj ho znova.') from exc
        else:
            raise forms.ValidationError('Vyber súbor na import.')
        return cleaned_data


@admin.register(models.Year)
class YearAdmin(admin.ModelAdmin):
    list_display = ('name', 'start', 'end', 'is_active', 'is_public',
                    'contact_email')

    def get_list_display(self, request):
        # Sprievodca importom šifier je iba pre superusera
        if request.user.is_superuser:
            return self.list_display + ('import_link',)
        return self.list_display

    @admin.display(description='Šifry')
    def import_link(self, obj):
        url = reverse('admin:kos_year_import_puzzles', args=[obj.pk])
        return format_html('<a href="{}">Importovať šifry</a>', url)

    def get_urls(self):
        return [
            path('<int:year_id>/import-puzzles/',
                 self.admin_site.admin_view(self.import_puzzles_view),
                 name='kos_year_import_puzzles'),
            path('import-puzzles/template.xlsx',
                 self.admin_site.admin_view(self.import_template_view),
                 name='kos_year_import_template'),
        ] + super().get_urls()

    def import_template_view(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied
        response = HttpResponse(
            puzzle_import.template_workbook(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = 'attachment; filename="sifry-sablona.xlsx"'
        return response

    def import_puzzles_view(self, request, year_id):
        """Import šifier z xlsx: najprv náhľad a kontrola, potom potvrdenie"""
        if not request.user.is_superuser:
            raise PermissionDenied
        year = get_object_or_404(models.Year, pk=year_id)
        form = PuzzleImportForm(
            request.POST or None, request.FILES or None, year=year)
        preview = None
        errors = []
        content = None
        if request.method == 'POST' and form.is_valid():
            data = form.cleaned_data['data']
            advanced = form.cleaned_data['advanced']
            beginner = form.cleaned_data['beginner']
            if request.POST.get('confirm'):
                try:
                    result = puzzle_import.import_puzzles(
                        io.BytesIO(data), year, advanced, beginner)
                except puzzle_import.PuzzleImportError as exc:
                    errors = exc.errors
                else:
                    self.message_user(
                        request,
                        f'Naimportovaných šifier: {len(result.advanced)} do '
                        f'„{result.advanced_game}“ a „{result.beginner_game}“.',
                        messages.SUCCESS)
                    return redirect(
                        reverse('admin:kos_game_changelist')
                        + f'?year__id__exact={year.pk}')
            else:
                preview = puzzle_import.parse_workbook(io.BytesIO(data))
                errors = preview.errors + \
                    puzzle_import.check_games(year, advanced, beginner)
                content = base64.b64encode(data).decode()

        context = {
            **self.admin_site.each_context(request),
            'title': f'Import šifier – {year}',
            'opts': self.model._meta,
            'year': year,
            'form': form,
            'preview': preview,
            'errors': errors,
            'content': content,
        }
        return TemplateResponse(
            request, 'admin/kos/year/import_puzzles.html', context)


@admin.register(models.Game)
class GameAdmin(admin.ModelAdmin):
    list_display = ('name', 'year', 'events_link')
    list_filter = ('year',)

    @admin.display(description='Udalosti')
    def events_link(self, obj):
        url = reverse('admin:kos_gameevent_changelist')
        return format_html('<a href="{}?game={}">Udalosti</a>', url, obj.pk)

    actions = ["freeze_results", "delete_users"]

    @admin.action(description="Zmraz výsledky")
    def freeze_results(self, request, queryset):
        """Zmrazit výsledky"""
        for game in queryset.all():
            game.frozen_results_json = json.dumps(
                game.generate_results(), default=str)
            game.save()

    @admin.action(description="Zmaž používateľov tímov",
                  permissions=['delete'])
    def delete_users(self, request, queryset):
        """Zmaže používateľov všetkých tímov vo vybraných šifrovačkách"""
        return delete_team_users(
            self, request, queryset,
            models.Team.objects.filter(game__in=queryset))


@admin.register(models.GameEvent)
class GameEventAdmin(admin.ModelAdmin):
    """
    Položka „Udalosti“ v menu adminu. Namiesto zoznamu záznamov zobrazí
    časovú os udalostí tímov (začiatky, odovzdania, hinty, vyriešenia, skipy)."""

    def has_view_permission(self, request, obj=None):
        # Proxy model nemá vlastné oprávnenia, stačí vidieť zdrojové dáta
        return (request.user.has_perm('kos.view_puzzleteamstate')
                and request.user.has_perm('kos.view_submission')
                and request.user.has_perm('kos.view_hinttaken'))

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_urls(self):
        # Iba stránka s udalosťami, žiadne detaily/pridávanie
        return [path('', self.admin_site.admin_view(self.changelist_view),
                     name='kos_gameevent_changelist')]

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_permission(request):
            raise PermissionDenied
        form = EventFilterForm(request.GET or None)
        groups = None
        if form.is_valid():
            data = form.cleaned_data
            events = collect_events(
                data['game'], team=data['team'], puzzle=data['puzzle'],
                types=data['types'], descending=data['order'] == 'desc')
            groups = group_events(events, data['group_by'])
        context = {
            **self.admin_site.each_context(request),
            'title': 'Udalosti',
            'opts': self.model._meta,
            'form': form,
            'groups': groups,
        }
        return TemplateResponse(request, 'admin/kos/game/events.html', context)


class EventFilterForm(forms.Form):
    game = forms.ModelChoiceField(
        label='Šifrovačka', queryset=models.Game.objects.select_related('year'))
    team = forms.ModelChoiceField(
        label='Tím', queryset=models.Team.objects.none(), required=False)
    puzzle = forms.ModelChoiceField(
        label='Šifra', queryset=models.Puzzle.objects.none(), required=False)
    types = forms.MultipleChoiceField(
        label='Typ udalosti', choices=EVENT_TYPES, required=False,
        widget=forms.CheckboxSelectMultiple)
    group_by = forms.ChoiceField(
        label='Zoskupiť', required=False,
        choices=(('', 'Nezoskupovať'), ('team', 'Podľa tímu'), ('puzzle', 'Podľa šifry')))
    order = forms.ChoiceField(
        label='Poradie', required=False,
        choices=(('asc', 'Od najstarších'), ('desc', 'Od najnovších')))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Ponúkni iba tímy a šifry z vybranej šifrovačky
        game_id = self.data.get('game') if self.is_bound else None
        if game_id and str(game_id).isdigit():
            self.fields['team'].queryset = models.Team.objects.filter(
                game_id=game_id).order_by('name')
            self.fields['puzzle'].queryset = models.Puzzle.objects.filter(
                game_id=game_id).order_by('level')


class PuzzleGameFilter(admin.SimpleListFilter):
    """Filter podľa šifrovačky pre modely naviazané na šifru"""
    title = 'šifrovačka'
    parameter_name = 'game'
    game_lookup = 'puzzle__game'

    def lookups(self, request, model_admin):
        return [(game.pk, str(game)) for game in models.Game.objects.select_related('year')]

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(**{self.game_lookup: self.value()})
        return queryset


class SubmissionGameFilter(PuzzleGameFilter):
    game_lookup = 'puzzle_team_state__puzzle__game'


class HintTakenGameFilter(PuzzleGameFilter):
    game_lookup = 'hint__puzzle__game'


@admin.register(models.Submission)
class SubmissionAdmin(admin.ModelAdmin):
    list_display = ('submitted_at', 'get_team', 'get_puzzle', 'competitor_answer',
                    'correct', 'is_submitted_as_unlock_code')
    list_filter = (SubmissionGameFilter, 'correct', 'is_submitted_as_unlock_code',
                   ('puzzle_team_state__team', admin.RelatedOnlyFieldListFilter),
                   ('puzzle_team_state__puzzle', admin.RelatedOnlyFieldListFilter))
    list_select_related = ('puzzle_team_state__team', 'puzzle_team_state__puzzle')
    readonly_fields = ('submitted_at',)

    @admin.display(ordering='puzzle_team_state__team__name', description='Tím')
    def get_team(self, obj):
        return obj.puzzle_team_state.team if obj.puzzle_team_state else None

    @admin.display(ordering='puzzle_team_state__puzzle__level', description='Šifra')
    def get_puzzle(self, obj):
        return obj.puzzle_team_state.puzzle if obj.puzzle_team_state else None


@admin.register(models.PuzzleTeamState)
class TeamPuzzleStateAdmin(admin.ModelAdmin):
    list_display = ('puzzle', 'team', 'skipped',
                    'solved', 'started_at', 'ended_at', 'get_hints_taken')
    list_filter = (PuzzleGameFilter, 'solved', 'skipped',
                   ('team', admin.RelatedOnlyFieldListFilter),
                   ('puzzle', admin.RelatedOnlyFieldListFilter))
    list_select_related = ('team', 'puzzle')
    search_fields = ('team__name', 'puzzle__name')

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related(
            'team__hints_taken_set__hint')

    @admin.display(description='Zobraté hinty')
    def get_hints_taken(self, obj):
        """Hinty/deady, ktoré si tím zobral na tejto šifre"""
        taken = sorted(
            (t for t in obj.team.hints_taken_set.all() if t.hint.puzzle_id == obj.puzzle_id),
            key=lambda t: t.hint.show_after)
        if not taken:
            return '-'
        return ', '.join(
            ('Riešenie' if t.hint.is_dead else 'Nápoveda')
            + (f' ({localtime(t.taken_at):%H:%M})' if t.taken_at else '')
            for t in taken)


@admin.register(models.HintTaken)
class HintTakenAdmin(admin.ModelAdmin):
    list_display = ('taken_at', 'team', 'get_puzzle', 'hint', 'get_is_dead')
    list_filter = (HintTakenGameFilter, 'hint__is_dead',
                   ('team', admin.RelatedOnlyFieldListFilter),
                   ('hint__puzzle', admin.RelatedOnlyFieldListFilter))
    list_select_related = ('team', 'hint__puzzle')
    autocomplete_fields = ('team', 'hint')

    @admin.display(ordering='hint__puzzle__level', description='Šifra')
    def get_puzzle(self, obj):
        return obj.hint.puzzle

    @admin.display(boolean=True, ordering='hint__is_dead', description='Riešenie')
    def get_is_dead(self, obj):
        return obj.hint.is_dead


@admin.register(models.Hint)
class HintAdmin(admin.ModelAdmin):
    list_display = ('puzzle', 'show_after',
                    'hint_penalty', 'count_as_penalty', 'is_dead', 'get_game')
    list_filter = ('count_as_penalty', 'puzzle')
    search_fields = ('text', 'puzzle__name')

    @admin.display(ordering='puzzle__game', description='Šifrovačka')
    def get_game(self, obj):
        return obj.puzzle.game
