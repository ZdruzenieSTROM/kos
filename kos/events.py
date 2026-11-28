"""Časová os udalostí tímov v hre (pre admin stránku Udalosti)"""
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from typing import Optional

from kos.models import HintTaken, Puzzle, PuzzleTeamState, Submission, Team

EVENT_TYPES = (
    ('start', 'Začiatok šifry'),
    ('unlock', 'Vstupný kód'),
    ('submission', 'Odpoveď'),
    ('hint', 'Nápoveda'),
    ('dead', 'Riešenie (dead)'),
    ('solved', 'Vyriešená šifra'),
    ('skipped', 'Preskočená šifra'),
)
EVENT_TYPE_LABELS = dict(EVENT_TYPES)


@dataclass
class Event:
    # Hinty zobraté pred zavedením HintTaken.taken_at čas nemajú
    time: Optional[datetime]
    type: str
    team: Team
    puzzle: Puzzle
    detail: str = ''
    correct: Optional[bool] = None

    @property
    def type_label(self):
        return EVENT_TYPE_LABELS[self.type]


def collect_events(game, team=None, puzzle=None, types=None, descending=False):
    """
    Pozbiera udalosti zo stavov tímov na šifrách, odovzdaní a zobratých hintov
    a zoradí ich podľa času. Udalosti bez času sú vždy na konci.
    Objem dát je malý (desiatky tímov x ~10 šifier), preto sa spájajú v Pythone."""
    types = set(types) if types else set(EVENT_TYPE_LABELS)

    states = PuzzleTeamState.objects.filter(
        puzzle__game=game).select_related('team', 'puzzle')
    submissions = Submission.objects.filter(
        puzzle_team_state__puzzle__game=game).select_related(
            'puzzle_team_state__team', 'puzzle_team_state__puzzle')
    hints = HintTaken.objects.filter(
        hint__puzzle__game=game).select_related('team', 'hint__puzzle')
    if team is not None:
        states = states.filter(team=team)
        submissions = submissions.filter(puzzle_team_state__team=team)
        hints = hints.filter(team=team)
    if puzzle is not None:
        states = states.filter(puzzle=puzzle)
        submissions = submissions.filter(puzzle_team_state__puzzle=puzzle)
        hints = hints.filter(hint__puzzle=puzzle)

    events = []
    for state in states:
        if 'start' in types and state.started_at is not None:
            events.append(Event(state.started_at, 'start', state.team, state.puzzle))
        if 'solved' in types and state.solved and state.ended_at is not None:
            events.append(Event(state.ended_at, 'solved', state.team, state.puzzle))
        if 'skipped' in types and state.skipped and state.ended_at is not None:
            events.append(Event(state.ended_at, 'skipped', state.team, state.puzzle))

    for submission in submissions:
        event_type = 'unlock' if submission.is_submitted_as_unlock_code else 'submission'
        if event_type in types:
            state = submission.puzzle_team_state
            events.append(Event(
                submission.submitted_at, event_type, state.team, state.puzzle,
                detail=submission.competitor_answer, correct=submission.correct))

    for taken in hints:
        event_type = 'dead' if taken.hint.is_dead else 'hint'
        if event_type in types:
            events.append(Event(
                taken.taken_at, event_type, taken.team, taken.hint.puzzle,
                detail=str(taken.hint.text)))

    with_time = sorted((e for e in events if e.time is not None),
                       key=lambda e: e.time, reverse=descending)
    return with_time + [e for e in events if e.time is None]


def group_events(events, group_by):
    """
    Rozdelí udalosti do skupín podľa tímu alebo šifry (poradie udalostí
    v skupine zostane zachované). Vráti zoznam dvojíc (skupina, udalosti)."""
    if not events:
        return []
    if group_by == 'team':
        attr, sort_attr = 'team', 'name'
    elif group_by == 'puzzle':
        attr, sort_attr = 'puzzle', 'level'
    else:
        return [(None, events)]

    def group_key(event):
        return getattr(event, attr)

    def sort_key(event):
        group = group_key(event)
        value = getattr(group, sort_attr)
        return (value.lower() if isinstance(value, str) else value, group.pk)

    # sorted je stabilné, takže časové poradie v skupine ostane
    ordered = sorted(events, key=sort_key)
    return [(group, list(items)) for group, items in groupby(ordered, key=group_key)]
