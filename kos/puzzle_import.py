"""Import šifier a hintov z xlsx tabuľky.

Tabuľka má jeden riadok na šifru, spoločný pre obe kategórie
(P = pokročilí, Z = začiatočníci). Z každého riadku vznikne jedna šifra
v každej šifrovačke a k nej hinty podľa pevných pravidiel:

P: Hint P (penalta 15 min, počíta sa do penalty)
   -> Dead (penalta 15 min, riešenie, vyžaduje Hint P)
Z: Hint Z1 -> Hint Z2 (vyžaduje Z1) -> Dead (riešenie, vyžaduje Z2),
   bez penalty

Časy v tabuľke sú celé minúty od začiatku šifry.
Stĺpce sa hľadajú podľa názvu v hlavičke (nezáleží na poradí ani diakritike).
"""
import io
import re
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from unidecode import unidecode

from kos.models import Game, Hint, Puzzle, Year

ADVANCED_HINT_PENALTY = timedelta(minutes=15)

# kľúč -> (názov stĺpca v šablóne, povinný)
COLUMNS = {
    'level': ('č. šifry', True),
    'name': ('Sifra', True),
    'location': ('Miesto', False),
    'hint_p': ('Hint P', True),
    'hint_p_time': ('Hint P time', True),
    'hint_z1': ('Hint Z1', True),
    'hint_z1_time': ('Hint Z1 time', True),
    'hint_z2': ('Hint Z2', True),
    'hint_z2_time': ('Hint Z2 time', True),
    'dead': ('Dead', True),
    'dead_p_time': ('Dead P time', True),
    'dead_z_time': ('Dead Z time', True),
    'skip_p_time': ('Skip P time', True),
    'skip_z_time': ('Skip Z time', True),
    'solution': ('Riesenie', True),
}
# Alternatívne názvy hlavičiek (napr. preklepy v starších tabuľkách)
ALIASES = {
    'level': ['c. cifry', 'c.', 'cislo', 'cislo sifry', 'level'],
    'name': ['nazov', 'nazov sifry'],
    'solution': ['riesenie sifry'],
}

URL_RE = re.compile(r'(?<!["\'>])(https?://[^\s<]+)')


class PuzzleImportError(Exception):
    """Chyba pri importe, obsahuje zoznam chýb pre používateľa"""

    def __init__(self, errors):
        super().__init__('\n'.join(errors))
        self.errors = errors


@dataclass
class HintData:
    text: str
    show_after: timedelta
    hint_penalty: timedelta
    count_as_penalty: bool
    is_dead: bool


@dataclass
class PuzzleData:
    level: int
    name: str
    location: str
    solution: str
    skip_allowed_after: timedelta
    # hinty v poradí, každý vyžaduje predchádzajúci
    hints: list = field(default_factory=list)


@dataclass
class ParsedSheet:
    advanced: list = field(default_factory=list)
    beginner: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    advanced_game: Game = None
    beginner_game: Game = None


def _normalize_header(value) -> str:
    return re.sub(r'\s+', ' ', unidecode(str(value or '')).strip().lower())


def format_text(value) -> str:
    """Pripraví text hintu na zobrazenie (šablóna ho vypisuje ako HTML):
    nové riadky na <br> a holé odkazy na klikateľné linky."""
    text = str(value).strip().replace('\r\n', '\n')
    text = URL_RE.sub(r'<a href="\1" target="_blank">\1</a>', text)
    return text.replace('\n', '<br>')


def _find_columns(header):
    """Vráti mapovanie kľúč -> index stĺpca a zoznam chýb"""
    normalized = [_normalize_header(cell) for cell in header]
    mapping = {}
    errors = []
    for key, (title, required) in COLUMNS.items():
        candidates = [_normalize_header(title)] + ALIASES.get(key, [])
        index = next((normalized.index(c)
                     for c in candidates if c in normalized), None)
        if index is not None:
            mapping[key] = index
        elif required:
            errors.append(f'Chýba povinný stĺpec „{title}“.')
    return mapping, errors


def _parse_minutes(value, label, row_number, errors):
    if value is None or str(value).strip() == '':
        errors.append(f'Riadok {row_number}: chýba čas v stĺpci „{label}“.')
        return None
    try:
        number = float(str(value).strip().replace(',', '.'))
    except ValueError:
        errors.append(
            f'Riadok {row_number}: „{value}“ v stĺpci „{label}“ nie je počet minút.')
        return None
    if number != int(number) or number < 0:
        errors.append(
            f'Riadok {row_number}: čas v stĺpci „{label}“ musí byť celý nezáporný počet minút.')
        return None
    return timedelta(minutes=int(number))


def parse_rows(rows) -> ParsedSheet:
    """Spracuje riadky tabuľky (prvý riadok je hlavička).
    Nič neukladá, iba vráti dáta pre obe šifrovačky a chyby."""
    result = ParsedSheet()
    rows = iter(rows)
    header = next(rows, None)
    if header is None:
        result.errors.append('Tabuľka je prázdna.')
        return result
    columns, errors = _find_columns(header)
    if errors:
        result.errors.extend(errors)
        return result

    levels = set()
    for row_number, row in enumerate(rows, start=2):
        def cell(key, row=row):
            index = columns.get(key)
            if index is None or index >= len(row):
                return None
            value = row[index]
            if isinstance(value, str):
                value = value.strip()
            return None if value == '' else value

        if all(cell(key) is None for key in columns):
            continue  # prázdny riadok

        row_errors = []

        def text(key, row_errors=row_errors, row_number=row_number):
            value = cell(key)
            if value is None:
                row_errors.append(
                    f'Riadok {row_number}: chýba hodnota v stĺpci „{COLUMNS[key][0]}“.')
                return ''
            return str(value).strip()

        def minutes(key, row_errors=row_errors, row_number=row_number):
            return _parse_minutes(cell(key), COLUMNS[key][0], row_number, row_errors)

        level = cell('level')
        try:
            level = int(level)
            if level < 1:
                raise ValueError
        except (TypeError, ValueError):
            row_errors.append(
                f'Riadok {row_number}: číslo šifry musí byť kladné celé číslo.')
            level = None
        if level is not None:
            if level in levels:
                row_errors.append(
                    f'Riadok {row_number}: číslo šifry {level} je v tabuľke viackrát.')
            levels.add(level)

        name = text('name')
        solution = text('solution')
        location = str(cell('location') or '').strip()
        hint_p, hint_z1, hint_z2, dead = (
            text('hint_p'), text('hint_z1'), text('hint_z2'), text('dead'))
        hint_p_time, dead_p_time, skip_p_time = (
            minutes('hint_p_time'), minutes('dead_p_time'), minutes('skip_p_time'))
        hint_z1_time, hint_z2_time, dead_z_time, skip_z_time = (
            minutes('hint_z1_time'), minutes('hint_z2_time'),
            minutes('dead_z_time'), minutes('skip_z_time'))

        for field_name, value in (('Sifra', name), ('Riesenie', solution)):
            limit = Puzzle._meta.get_field(
                'name' if field_name == 'Sifra' else 'solution').max_length
            if len(value) > limit:
                row_errors.append(
                    f'Riadok {row_number}: „{field_name}“ môže mať najviac {limit} znakov.')

        if None not in (hint_p_time, dead_p_time) and not hint_p_time < dead_p_time:
            row_errors.append(
                f'Riadok {row_number}: Hint P musí byť skôr ako Dead P.')
        if None not in (hint_z1_time, hint_z2_time, dead_z_time) \
                and not hint_z1_time < hint_z2_time < dead_z_time:
            row_errors.append(
                f'Riadok {row_number}: časy musia ísť po sebe: Hint Z1 < Hint Z2 < Dead Z.')

        if row_errors:
            result.errors.extend(row_errors)
            continue

        result.advanced.append(PuzzleData(
            level=level, name=name, location=location, solution=solution,
            skip_allowed_after=skip_p_time,
            hints=[
                HintData(format_text(hint_p), hint_p_time,
                         ADVANCED_HINT_PENALTY, True, False),
                HintData(format_text(dead), dead_p_time,
                         ADVANCED_HINT_PENALTY, False, True),
            ]))
        result.beginner.append(PuzzleData(
            level=level, name=name, location=location, solution=solution,
            skip_allowed_after=skip_z_time,
            hints=[
                HintData(format_text(hint_z1), hint_z1_time,
                         timedelta(0), False, False),
                HintData(format_text(hint_z2), hint_z2_time,
                         timedelta(0), False, False),
                HintData(format_text(dead), dead_z_time,
                         timedelta(0), False, True),
            ]))

    if not result.errors and not result.advanced:
        result.errors.append('Tabuľka neobsahuje žiadne šifry.')
    return result


def parse_workbook(file) -> ParsedSheet:
    """Načíta prvý hárok xlsx súboru (cesta alebo file-like objekt)"""
    # pylint: disable=import-outside-toplevel
    from openpyxl import load_workbook
    try:
        workbook = load_workbook(file, read_only=True, data_only=True)
    except Exception as exc:  # pylint: disable=broad-except
        result = ParsedSheet()
        result.errors.append(f'Súbor sa nepodarilo načítať ako xlsx: {exc}')
        return result
    try:
        return parse_rows(workbook.worksheets[0].iter_rows(values_only=True))
    finally:
        workbook.close()


def template_workbook() -> bytes:
    """Prázdna šablóna tabuľky (hlavička + hárok s návodom) ako xlsx"""
    # pylint: disable=import-outside-toplevel
    from openpyxl import Workbook
    from openpyxl.worksheet.datavalidation import DataValidation
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Šifry'
    sheet.append([title for title, _ in COLUMNS.values()])
    sheet.freeze_panes = 'A2'
    keys = list(COLUMNS)
    minutes = DataValidation(
        type='whole', operator='greaterThanOrEqual', formula1='0',
        showErrorMessage=True, error='Zadaj celý počet minút.')
    sheet.add_data_validation(minutes)
    for index, key in enumerate(keys, start=1):
        letter = sheet.cell(row=1, column=index).column_letter
        sheet.column_dimensions[letter].width = 14 if key.endswith('time') else 30
        if key.endswith('time') or key == 'level':
            minutes.add(f'{letter}2:{letter}200')

    guide = workbook.create_sheet('Návod')
    for line in (
        'Jeden riadok = jedna šifra, vytvorí sa v oboch kategóriách (P aj Z).',
        'Časy sú celé minúty od začiatku šifry (napr. 45 = 0:45:00).',
        'Sifra = názov šifry a zároveň kód na odomknutie na stanovišti.',
        'Riesenie: viac správnych riešení sa oddeľuje čiarkou.',
        'P: Hint P (penalta 15 min) -> Dead (vyžaduje Hint P).',
        'Z: Hint Z1 -> Hint Z2 -> Dead, bez penalty. Musí platiť Z1 < Z2 < Dead Z.',
        'Dead je spoločný text riešenia pre obe kategórie, časy sú zvlášť.',
        'Odkazy (https://...) sa v hintoch automaticky zmenia na klikateľné.',
    ):
        guide.append([line])
    guide.column_dimensions['A'].width = 100

    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def _create_puzzles(game: Game, puzzles):
    for data in puzzles:
        puzzle = Puzzle.objects.create(
            game=game, name=data.name, unlock_code=data.name,
            solution=data.solution, level=data.level,
            location=data.location or None,
            skip_allowed_after=data.skip_allowed_after)
        previous = None
        for hint_data in data.hints:
            hint = Hint.objects.create(
                puzzle=puzzle, text=hint_data.text,
                show_after=hint_data.show_after,
                hint_penalty=hint_data.hint_penalty,
                count_as_penalty=hint_data.count_as_penalty,
                is_dead=hint_data.is_dead)
            if previous is not None:
                hint.prerequisites.add(previous)
            previous = hint


@dataclass
class NewGame:
    """Šifrovačka, ktorá sa pri importe vytvorí pod ročníkom"""
    name: str
    price_offline: Decimal = Decimal(0)
    price_online: Decimal = Decimal(0)

    def __str__(self):
        return self.name


def check_games(year: Year, advanced_game, beginner_game):
    """Vráti zoznam chýb, pre ktoré nie je možné do šifrovačiek importovať.
    Šifrovačka je buď existujúca Game, alebo NewGame (vytvorí sa)."""
    errors = []
    existing = [game for game in (advanced_game, beginner_game)
                if isinstance(game, Game)]
    if len(existing) == 2 and existing[0].pk == existing[1].pk:
        errors.append('Pokročilí a začiatočníci musia byť rôzne šifrovačky.')
    for game in {game.pk: game for game in existing}.values():
        if game.year_id != year.pk:
            errors.append(f'Šifrovačka „{game}“ nepatrí do ročníka {year}.')
        elif game.puzzle_set.exists():
            errors.append(
                f'Šifrovačka „{game}“ už obsahuje šifry, najprv ich zmaž.')
    for game in (advanced_game, beginner_game):
        if isinstance(game, NewGame) and not game.name.strip():
            errors.append('Nová šifrovačka musí mať názov.')
    return errors


def _get_or_create_game(year: Year, game):
    if isinstance(game, Game):
        return game
    return Game.objects.create(
        year=year, name=game.name.strip(),
        price_offline=game.price_offline, price_online=game.price_online)


def import_puzzles(file, year: Year, advanced_game, beginner_game) -> ParsedSheet:
    """Načíta xlsx a v jednej transakcii vytvorí šifry a hinty
    pre pokročilých (P) a začiatočníkov (Z). Šifrovačky zadané ako NewGame
    sa vytvoria pod daným ročníkom.
    Pri akejkoľvek chybe nič neuloží a vyhodí PuzzleImportError."""
    parsed = parse_workbook(file)
    errors = parsed.errors + check_games(year, advanced_game, beginner_game)
    if errors:
        raise PuzzleImportError(errors)
    with transaction.atomic():
        parsed.advanced_game = _get_or_create_game(year, advanced_game)
        parsed.beginner_game = _get_or_create_game(year, beginner_game)
        _create_puzzles(parsed.advanced_game, parsed.advanced)
        _create_puzzles(parsed.beginner_game, parsed.beginner)
    return parsed
