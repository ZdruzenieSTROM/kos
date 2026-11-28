

import json
import logging
from typing import Optional

from allauth.account.models import EmailAddress
from allauth.account.signals import email_confirmed
from django.contrib import messages
from django.contrib.auth import logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.views import LoginView
from django.db import IntegrityError
from django.dispatch import receiver
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils.timezone import now
from django.views.generic import DetailView, FormView, ListView, RedirectView

from .forms import AuthForm, ChangePasswordForm, EditTeamForm, RegisterForm
from .models import (Game, Hint, Puzzle, PuzzleTeamState, Team, TeamMember,
                     User, Year)


def view_404(request, exception=None):  # pylint: disable=unused-argument
    """Presmerovanie 404 na homepage"""
    return redirect('kos:home')


@receiver(email_confirmed)  # Signal sent to activate user upon confirmation
def email_confirmed_(request, email_address, **kwargs):
    user = User.objects.get(email=email_address.email)
    user.is_active = True
    user.save()
    # try:
    #     game = Game.get_current()
    #     # create_invoice(user,game)
    # except Game.DoesNotExist:
    #     pass


@login_required
def logout_view(request):
    """Odhlásenie"""
    logout(request)
    return redirect('kos:game')


class GetTeamMixin():
    """Support for resolving a team for any user"""

    def get_team(self) -> Optional[Team]:
        """Resolve team from game and user"""
        # TODO: Allow multiple teams for user maybe
        return getattr(self.request.user, 'team', None)


class LoginFormView(LoginView):
    """Prihlasovací formulár"""
    authentication_form = AuthForm
    next_page = reverse_lazy('kos:game')
    template_name = 'kos/login.html'


@login_required
def change_password(request):
    """Zmena hesla"""
    if request.method == 'POST':
        form = ChangePasswordForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            messages.success(
                request, 'Heslo bolo zmenené!')
            return redirect('kos:change-password')
        messages.error(request, 'Chyba pri zmene hesla')
    else:
        form = ChangePasswordForm(request.user)
    return render(request, 'kos/change_password.html', {
        'form': form
    })


class SignUpView(FormView):
    """Registračný formulár"""
    form_class = RegisterForm
    next_page = reverse_lazy("kos:login")
    success_url = reverse_lazy("kos:game")
    template_name = "kos/registration.html"

    def form_valid(self, form):
        team_name = form.cleaned_data['team_name']
        email = form.cleaned_data['email']
        password = form.cleaned_data['password']
        try:
            user = User.objects.create_user(email, email, password)
            user.is_active = False
            user.save()
            email_address = EmailAddress.objects.create(
                user=user, email=email, primary=True, verified=False)
        except IntegrityError:
            messages.error(
                self.request, 'Užívateľ s týmto emailom už existuje')
            return super().form_invalid(form)
        team = Team.objects.create(
            name=team_name,
            user=user,
            game=form.cleaned_data['game'],
            is_online=form.cleaned_data['is_online'],
            email=email
        )
        # paid sa nenastavuje automaticky - označujú ho organizátori pri
        # prijatí platby. Či je platba potrebná, určuje Team.payment_required.
        for i in range(5):
            member_name = form.cleaned_data[f'team_member_{i+1}']
            if member_name is None or member_name == '':
                continue
            TeamMember.objects.create(
                name=member_name,
                team=team
            )
        email_address.send_confirmation(self.request, signup=True)
        return super().form_valid(form)


class PuzzleView(UserPassesTestMixin, GetTeamMixin, DetailView):
    """Vráti PDF so šifrou"""
    model = Puzzle

    def test_func(self):
        puzzle = self.get_object()
        puzzle_year = puzzle.game.year
        team = self.get_team()
        if self.request.user.is_staff:
            return True
        if puzzle_year.solutions_public and (puzzle_year.is_public or puzzle.is_in_team_game(team)):
            return True
        if team is None:
            return False
        return team.current_level >= puzzle.level and puzzle.can_team_see(team)

    def get(self, request, *args, **kwargs):
        puzzle = self.get_object()
        return FileResponse(puzzle.file)


class PuzzleSolutionView(UserPassesTestMixin, GetTeamMixin, DetailView):
    """Vráti PDF so šifrou"""
    model = Puzzle

    def test_func(self):
        puzzle = self.get_object()
        puzzle_year = puzzle.game.year
        team = self.get_team()
        if self.request.user.is_staff:
            return True
        return puzzle_year.solutions_public and (puzzle_year.is_public or puzzle.is_in_team_game(team))

    def get(self, request, *args, **kwargs):
        puzzle = self.get_object()
        return FileResponse(puzzle.pdf_solution)


class BeforeGameView(LoginRequiredMixin, DetailView):
    """Zobrazí sa tímu pred začiatkom hry"""
    model = Game
    template_name = 'kos/before_game.html'
    context_object_name = 'game'

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        if self.object.year.start <= now():
            # After game start
            return redirect('kos:game')
        return response


class AfterGameView(LoginRequiredMixin, DetailView):
    """Zobrazí sa tímu po konci hry"""
    model = Game
    template_name = 'kos/after_game.html'
    context_object_name = 'game'

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        if self.object.year.end >= now():
            # Before game end
            return redirect('kos:game')
        return response


class GameView(LoginRequiredMixin, GetTeamMixin, DetailView):
    """View current game state"""
    model = Game
    template_name = 'kos/game.html'
    context_object_name = 'game'

    def get(self, request, *args, **kwargs):
        team = self.get_team()
        if team is None:
            return redirect('kos:home')
        self.object = self.get_object()
        if self.object.year.start > now():
            # Pred začatím hry
            return redirect('kos:before-game', pk=self.object.pk)
        if self.object.year.end < now():
            # Po konci hry
            return redirect('kos:after-game', pk=self.object.pk)
        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        team = self.get_team()
        puzzles = Puzzle.objects.filter(
            game=self.object, level__lte=team.current_level).order_by('-level')
        if team.current_level > puzzles[0].level:
            context['message'] = self.object.final_message
        for puzzle in puzzles:
            # TODO: This probably can be done with annotate as a part of the first filter
            # but I couldn't make it work
            # It feels like new States should not be created here, but I didn't find a good place
            # for creating states for the first puzzle
            state = PuzzleTeamState.get_or_create(
                team=team,
                puzzle=puzzle
            )
            puzzle.passed = not state.is_open
            puzzle.current_submissions = puzzle.team_submissions(
                team).order_by('-submitted_at')
        context['visible_puzzles'] = puzzles
        context['team'] = team
        timeout = puzzles[0].earliest_timeout(team)
        string = (now() + timeout).isoformat() if timeout is not None else None
        context['timeout_string'] = string
        return context

    def get_object(self):
        team = self.get_team()  # Should never be None
        return team.game if team is not None else None

    def post(self, request, *args, **kwargs):
        """Submit answer for puzzle"""
        answer = request.POST['answer']
        if answer == '':
            return redirect('kos:game')
        team = self.get_team()
        puzzle_id = int(request.POST['puzzle'])
        # Check if team can submit
        puzzle = Puzzle.objects.get(pk=puzzle_id)
        if not puzzle.can_team_submit(team):
            messages.error(request, 'Odpoveď nie je možné odovzdať')
            return redirect('kos:game')
        state = PuzzleTeamState.get_or_create(
            team=team,
            puzzle=puzzle
        )
        if not puzzle.can_team_see(team):
            # The team can't see the puzzle, so it's an unlock code
            state.submit_unlock_code(answer)
            return redirect('kos:game')

        # The team can see the puzzle, so it's not an unlock code
        state.submit_solution(answer)
        return redirect('kos:game')


class SkipPuzzleView(LoginRequiredMixin, GetTeamMixin, UserPassesTestMixin, DetailView):
    model = Puzzle
    http_method_names = ['post']

    def post(self, request, *args, **kwargs):
        state = PuzzleTeamState.objects.get(team=self.team, puzzle=self.puzzle)
        state.skip_puzzle()
        return redirect('kos:game')

    def test_func(self):
        self.puzzle: Puzzle = self.get_object()
        self.team = self.get_team()
        return self.puzzle.can_team_skip(self.team)


class ResultsView(DetailView):
    """Výsledková listina"""
    model = Year
    template_name = 'kos/results.html'

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object is None or not self.object.is_public:
            # Will redirect forever if there are no public years
            return redirect('kos:results-latest')
        context = self.get_context_data(object=object)
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['games'] = []
        context['years'] = Year.objects.filter(is_public=True)
        if self.object is None:
            return context
        for game in self.object.games.all():
            if game.frozen_results_json:
                game_results = json.loads(game.frozen_results_json)
            else:
                game_results = game.generate_results()
            context['games'].append(game_results)

        return context


class HintView(LoginRequiredMixin, GetTeamMixin, UserPassesTestMixin,  DetailView):
    """Vezme hint"""
    model = Hint

    def test_func(self):
        hint = self.get_object()
        team = self.get_team()
        return hint.can_team_take(team)

    def post(self, request, *args, **kwargs):
        """Pridaj hint"""
        hint: Hint = self.get_object()
        team = self.get_team()
        game_logger = logging.getLogger('game')
        game_logger.info('Team %s: took hint %s', team, hint)
        team.hints_taken.add(hint)
        return redirect('kos:game')

    def handle_no_permission(self):
        object_name = 'Nápovedu' if self.get_object().count_as_penalty else 'Riešenie'
        messages.error(self.request, f'{object_name} nie je možné zobrať')
        return redirect('kos:game')


class ResultsLatestView(ResultsView, GetTeamMixin):
    """Výsledky poslednej šiforvačky"""
    template_name = 'kos/results.html'

    def get_object(self, *args, **kwargs):
        team = self.get_team()
        if self.request.user.is_authenticated and team is not None:
            return team.game.year
        return Year.objects.filter(
            is_public=True).order_by('-end').first()


class ArchiveView(ListView, GetTeamMixin):
    """Archive of old games"""
    template_name = 'kos/archive.html'
    context_object_name = 'years'

    def get_queryset(self):
        queryset = Year.objects.filter(
            is_public=True).all()
        team = self.get_team()
        if self.request.user.is_authenticated and team is not None:
            queryset |= Year.objects.filter(
                pk=team.game.year.pk).all()
        return queryset


class PuzzleArchiveView(DetailView):
    """Archive of puzzles"""
    template_name = 'kos/puzzle_archive.html'
    context_object_name = 'year'
    model = Year
    queryset = Year.objects.filter(
        is_public=True)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        year = self.object
        if year is None:
            context['games'] = []
            return context
        games = year.games.all()
        if not year.is_public and not self.request.user.is_staff:
            # Neverejný ročník vidí tím len vo svojej kategórii
            team = getattr(self.request.user, 'team', None)
            games = games.filter(
                pk=team.game_id) if team is not None else games.none()
        context['games'] = games
        return context

class PuzzleArchiveLegacyRedirect(RedirectView):
    """Presmeruje staré URL archívu s ID na URL so slugom"""
    permanent = True

    def get_redirect_url(self, *args, **kwargs):
        year = get_object_or_404(Year, pk=kwargs['pk'])
        return reverse('kos:puzzle-archive', kwargs={'slug': year.slug})


class PuzzleArchiveLatest(PuzzleArchiveView, GetTeamMixin):

    def get_object(self, *args, **kwargs):
        team = self.get_team()
        if self.request.user.is_authenticated and team is not None:
            return team.game.year
        return Year.objects.filter(
            is_public=True).order_by('-end').first()


class TeamInfoView(LoginRequiredMixin, GetTeamMixin, FormView):
    """Team profile"""
    form_class = EditTeamForm
    success_url = reverse_lazy("kos:change-profile")
    template_name = "kos/change_profile.html"

    def get(self, request, *args, **kwargs):
        team = self.get_team()
        if team is None:
            return redirect('kos:game')
        return super().get(request, *args, **kwargs)

    def get_initial(self):
        team = self.get_team()
        init_dict = {
            'team_name': team.name,
            'is_online': team.is_online
        }
        for i, member in enumerate(team.members.all()):
            init_dict[f'team_member_{i+1}'] = member.name
        return init_dict

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        team = self.get_team()  # Should never be None
        if team is None:
            return context
        context['payment_required'] = team.payment_required
        context['paid'] = team.paid
        context['amount_paid'] = team.amount_paid
        context['amount_due'] = team.amount_due
        context['disabled'] = not team.editable
        return context

    def post(self, request, *args, **kwargs):
        team = self.get_team()
        if team is None:
            return redirect('kos:game')
        if not team.editable:
            messages.error(
                request, 'Tieto údaje nie je možné meniť po skončení registrácie')
            return redirect('kos:change-profile')
        return super().post(request, *args, **kwargs)

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        team = self.get_team()
        if not team.editable:
            for field in form.fields.values():
                field.disabled = True
        # Po konci registracie uz nechceme timu dovolit menit ci je online.
        # Disabled pole Django ignoruje v POST dátach a použije initial
        # hodnotu, takže zámok platí aj na backende.
        if team.game.year.registration_deadline < now():
            form.fields['is_online'].disabled = True
        return form

    def form_valid(self, form):
        team = self.get_team()
        team.members.all().delete()
        member_id = 1
        try:
            while True:
                if form.cleaned_data[f'team_member_{member_id}'] == '':
                    break
                team.members.add(
                    TeamMember(
                        name=form.cleaned_data[f'team_member_{member_id}']), bulk=False)
                member_id += 1
        except KeyError:
            pass

        team.is_online = form.cleaned_data['is_online']
        team.save()

        return super().form_valid(form)
