"""Select posted entry facts for result-unread KEIRIN research."""

from __future__ import annotations

from itertools import product
import re
from unicodedata import normalize
from urllib.parse import urlsplit

from .keirin_dossier_conditions import round_stage
from .keirin_nationwide_auto_generator import VENUE, generate_evidence_analysis
from .keirin_public_two_source_normalizer import (
    PublicPageNormalizeError, _count, _float, _kdreams_header_cutoff, _mark,
    _selected_net_link, _style, _url_role, need,
)


CAR = re.compile(r'[1-9]')
WITHDRAWN = {'欠場', '病気欠場', '負傷欠場', '欠車', '出走取消', '出走取り消し', '不出走'}
LINE_MISSING = '並び予想を取得できません。'
LINE_CONFLICT = '並び予想の車番と出走表が一致しません。'
LINE_CONTEST = '並び予想に競りの記載があり、単一の並びを確定できません。'


def _one(nodes, error):
    need(len(nodes) == 1, error)
    return nodes[0]


def _text(node):
    return normalize('NFKC', node.get_text(' ', strip=True))


def _compact(text):
    return ''.join(text.split())


def _name(node):
    # Direct text excludes demographics and favorite-button SVG captions.
    return next((part.strip() for part in node.find_all(string=True, recursive=False)
                 if part.strip()), '')


def _document(raw, url):
    from bs4 import BeautifulSoup

    need(type(raw) is bytes and 0 < len(raw) <= 6_000_000, 'RACECARD_BYTES_REQUIRED')
    try:
        html = raw.decode('utf-8')
    except UnicodeDecodeError:
        raise PublicPageNormalizeError('RACECARD_NOT_UTF8') from None
    document = BeautifulSoup(html, 'html.parser')
    canonical = _one(document.select('head > link[rel~=canonical]'), 'RACECARD_CANONICAL_REQUIRED')
    need(canonical.get('href') == url, 'RACECARD_CANONICAL_URL_MISMATCH')
    return document


def _table_rows(table):
    return table.select(':scope > thead > tr, :scope > tbody > tr, :scope > tr')


def _withdrawn(row, identity):
    notices = row.select(':scope > td.absence, :scope > td.cancel')
    notices.extend(identity.select(':scope > span, :scope > a.Player01 > span'))
    return any(_compact(_text(notice)) in WITHDRAWN for notice in notices)


def _competition(content):
    label = _one(content.select(':scope > div.racecard_header h2.title > span.status'),
                 'KDREAMS_SELECTED_CLASS_REQUIRED')
    title = _compact(_text(label))
    for text, competition in (('ガールズ', 'GIRLS'), ('L級', 'GIRLS'), ('チャレンジ', 'CHALLENGE'),
                              ('S級', 'S'), ('A級', 'A1_A2')):
        if text in title:
            return competition
    need(False, 'KDREAMS_SELECTED_CLASS_REQUIRED')


def _kdreams_entry_statistics(cells, headings):
    """Read only named pre-race statistics from the selected entrant row."""
    first, recent = headings
    grade = _compact(_text(cells[0]))
    if _compact(_text(first[6])) != '級班' or not re.fullmatch(r'(?:SS|S[12]|A[123]|L1)', grade):
        grade = None
    fields = {'rider_class': grade}
    missing = ('', '-', '--', '―', '—')
    back_count = _compact(_text(cells[5]))
    if _compact(_text(recent[2])) == 'B' and back_count not in missing:
        fields['b_count'] = _count(back_count)
    columns = (
        ('gear_ratio', first[8], 'ギヤ倍数', 2, 10, 1),
        ('win_rate', recent[11], '勝率', 14, 100, 100),
        ('top2_rate', recent[12], '2連対率', 15, 100, 100),
        ('top3_rate', recent[13], '3連対率', 16, 100, 100),
    )
    for key, heading, label, index, maximum, scale in columns:
        if _compact(_text(heading)) != label:
            continue
        value = _compact(_text(cells[index]))
        if value not in missing:
            fields[key] = _float(value, lo=0, hi=maximum) / scale
    return fields


def _kdreams_riders(content, *, entry_statistics=False):
    table = _one(content.select(':scope > div.racecard_contents > '
                                'table.racecard_table:not(.none,.past_racecard_table,[hidden])'),
                 'KDREAMS_SELECTED_ENTRY_TABLE_REQUIRED')
    rows = _table_rows(table)
    headings = [row.find_all('th', recursive=False) for row in rows]
    headings = [cells for cells in headings if cells]
    # Read only the headings for fields that bind the allowed entry columns.
    need(len(headings) == 2 and len(headings[0]) == 10 and len(headings[1]) == 14
         and [_compact(_text(headings[0][index])) for index in (0, 4, 5, 7)] ==
         ['予想', '車番', '選手名府県/年齢/期別', '脚質']
         and _compact(_text(headings[1][0])) == '競走得点', 'KDREAMS_ENTRY_COLUMNS_CHANGED')

    riders, scratches = {}, set()
    for row in rows:
        number = row.select_one(':scope > td.num')
        identity = row.select_one(':scope > td.rider')
        if number is None and identity is None:
            continue
        need(number is not None and identity is not None, 'KDREAMS_ENTRY_ROW_INCOMPLETE')
        raw_car = _text(number)
        need(CAR.fullmatch(raw_car), 'KDREAMS_ENTRY_CAR_INVALID')
        car = int(raw_car)
        need(car not in riders and car not in scratches, 'KDREAMS_ENTRY_CAR_DUPLICATED')
        if _withdrawn(row, identity):
            scratches.add(car)
            continue

        name = _name(identity)
        cells = row.find_all('td', recursive=False)
        offset = cells.index(identity)
        need(1 <= len(name) <= 160 and len(cells) - offset == 18,
             'KDREAMS_ENTRY_ROW_INCOMPLETE')
        tip = _one(row.select(':scope > td.tip'), 'KDREAMS_ENTRY_MARK_COLUMN_REQUIRED')
        published_style = _text(cells[offset + 2])
        score = _text(cells[offset + 4])
        points = None if score in ('', '-', '--', '―', '—') else _float(score, lo=0, hi=150) or None
        riders[car] = dict(car=car, name=name, competition_points=points,
                           mark_rank=_mark(_text(tip), 9),
                           style=_style(published_style) if published_style in ('逃', '追', '両') else 'UNKNOWN')
        if entry_statistics:
            riders[car].update(_kdreams_entry_statistics(cells[offset + 1:], headings))
    return riders, scratches


def _netkeirin_riders(document, url, race_id):
    selected = _one(document.select('div.RaceList_NameBox > div.RaceList_NameBox_inner'),
                    'NETKEIRIN_SELECTED_ENTRY_REQUIRED')
    tab = _one(selected.parent.select('a.Active'), 'NETKEIRIN_SELECTED_RACE_TAB_REQUIRED')
    heading = _one(selected.select('.Race_Num'), 'NETKEIRIN_SELECTED_RACE_NUMBER_REQUIRED')
    need(_selected_net_link(tab.get('href'), url, race_id) and
         _text(heading) == f'{int(race_id[-2:])}R', 'NETKEIRIN_SELECTED_RACE_MISMATCH')
    table = _one(document.select('div.RaceCard_PlayerList01 > div.RaceCard_Simple_Table_Static > '
                                 'table#RaceCard_Table_Static.RaceCard_Table'),
                 'NETKEIRIN_SELECTED_ENTRY_TABLE_REQUIRED')
    names, scratches = {}, set()
    for row in _table_rows(table):
        if 'PlayerList' not in row.get('class', []):
            continue
        number = _one(row.select(':scope > td.RaceCardCell01:nth-child(2)'), 'NETKEIRIN_ENTRY_CAR_REQUIRED')
        raw_car = _text(number)
        need(CAR.fullmatch(raw_car) and row.get('id') == f'player-{raw_car}', 'NETKEIRIN_ENTRY_CAR_INVALID')
        car = int(raw_car)
        need(car not in names and car not in scratches, 'NETKEIRIN_ENTRY_CAR_DUPLICATED')
        identity = _one(row.select(':scope > td.Player_Info'), 'NETKEIRIN_ENTRY_IDENTITY_REQUIRED')
        if _withdrawn(row, identity):
            scratches.add(car)
            continue
        player = _one(identity.select(':scope > a.Player01 dt.PlayerName'), 'NETKEIRIN_ENTRY_IDENTITY_REQUIRED')
        names[car] = _name(player)
        need(1 <= len(names[car]) <= 160, 'NETKEIRIN_ENTRY_IDENTITY_REQUIRED')
    return names, scratches


def _netkeirin_line_visible(node):
    return not (node.has_attr('hidden') or str(node.get('aria-hidden', '')).lower() == 'true' or
                {'none', 'hidden', 'hide', 'is-hidden'}.intersection(node.get('class', [])) or
                re.search(r'(?:display:none|visibility:hidden)', _compact(node.get('style', '')).lower()))


def netkeirin_explicit_lineup(*, race_id, raw, url):
    """Return the displayed groups and active entry identities for one ordinary card."""
    need(type(race_id) is str and VENUE.fullmatch(race_id), 'RACECARD_RACE_ID_REQUIRED')
    need(url == f'https://keirin.netkeiba.com/race/entry/?race_id={race_id}',
         'NETKEIRIN_ORDINARY_RACECARD_URL_REQUIRED')
    document = _document(raw, url)
    names, _ = _netkeirin_riders(document, url, race_id)
    panel = _one(document.select('section.Contents_Box.DeployYoso > div.DeployYosoIn'),
                 'NETKEIRIN_LINE_PANEL_REQUIRED')
    title = _one(panel.select(':scope > .DeployTitle'), 'NETKEIRIN_LINE_TITLE_REQUIRED')
    box = _one(panel.select(':scope > .DeployYosoWrap > .DeployBox'), 'NETKEIRIN_LINE_BOX_REQUIRED')
    need(_compact(_name(title)) == '並び予想' and
         all(_netkeirin_line_visible(node) for node in (title, box, *box.parents)),
         'NETKEIRIN_LINE_DISPLAY_REQUIRED')
    groups = [[]]
    for slot in box.find_all(recursive=False):
        need(slot.name == 'div' and 'DeployInBox' in slot.get('class', []), 'NETKEIRIN_LINE_SLOT')
        cell = _one(slot.select(':scope > div.Shaban_InBox'), 'NETKEIRIN_LINE_SLOT')
        token = _one(cell.select(':scope > span.Shaban_Num, :scope > span.WakuSeparat'), 'NETKEIRIN_LINE_TOKEN')
        need(all(_netkeirin_line_visible(node) for node in (slot, cell, token)), 'NETKEIRIN_LINE_DISPLAY_REQUIRED')
        classes = token.get('class', [])
        if 'WakuSeparat' in classes:
            need('Shaban_Num' not in classes and groups[-1] and not _text(token), 'NETKEIRIN_LINE_SEPARATOR')
            groups.append([])
        else:
            number = _text(token)
            need(CAR.fullmatch(number), 'NETKEIRIN_LINE_CAR')
            groups[-1].append(int(number))
    flat = [car for group in groups for car in group]
    need(groups[-1] and len(flat) == len(names) and set(flat) == names.keys(), 'NETKEIRIN_LINE_ROSTER_MISMATCH')
    return groups, names


def netkeirin_line_crosscheck(kdreams, *, raw, url):
    """Classify corroboration without substituting lines in any forecast input."""
    if kdreams['competition'] == 'GIRLS':
        return 'girls_excluded_races'
    if LINE_CONTEST in kdreams['line_warnings']:
        return 'kdreams_contested_races'
    need(LINE_CONFLICT not in kdreams['line_warnings'], 'NETKEIRIN_KDREAMS_LINE_CONFLICT')
    groups, net_names = netkeirin_explicit_lineup(race_id=kdreams['race_id'], raw=raw, url=url)
    kd_names = {row['car']: row['name'] for row in kdreams['riders']}
    need(kd_names.keys() == net_names.keys() and all(
        _compact(normalize('NFKC', kd_names[car])) == _compact(normalize('NFKC', net_names[car]))
        for car in kd_names), 'NETKEIRIN_KDREAMS_ACTIVE_IDENTITY_MISMATCH')
    if kdreams['line_groups'] is None:
        return 'netkeirin_eligible_missing_kdreams_races'
    need(groups == kdreams['line_groups'], 'NETKEIRIN_KDREAMS_LINE_DISAGREEMENT')
    return 'matching_existing_line_races'


def _predicted_layout(content):
    labels = [dt for dt in content.select(':scope > dl.racecard_footer-contents > dt')
              if _compact(_text(dt)) == '並び予想']
    if len(labels) != 1:
        return None, [LINE_MISSING]
    panel = labels[0].find_next_sibling()
    if panel is None or panel.name != 'dd':
        return None, [LINE_MISSING]
    layouts = panel.select(':scope > div.line_position')
    if len(layouts) != 1:
        return None, [LINE_MISSING]
    layout = layouts[0]
    inner = layout.select(':scope > div.line_position_inner')
    if len(inner) > 1:
        return None, [LINE_CONFLICT]
    return inner[0] if inner else layout, []


def _predicted_lines(layout, cars):
    icons = layout.select(':scope > span.icon_p')
    if layout.select(':scope > span.bracket_open, :scope > span.bracket_close'):
        return None, [LINE_CONTEST]
    groups = [[]]
    for icon in icons:
        if 'space' in icon.get('class', []):
            if groups[-1]:
                groups.append([])
            continue
        if icon.select_one(':scope > span.p000'):
            continue  # Pacemaker icon has no assigned car.
        parts = icon.find_all('span', recursive=False)
        number = _text(parts[0]) if parts else ''
        if not CAR.fullmatch(number):
            return None, [LINE_CONFLICT]
        if len(parts) > 1 and _text(parts[1]) == '競り':
            return None, [LINE_CONTEST]
        groups[-1].append(int(number))
    groups = [group for group in groups if group]
    flat = [car for group in groups for car in group]
    if not flat:
        return None, [LINE_MISSING]
    if len(flat) != len(cars) or set(flat) != cars:
        return None, [LINE_CONFLICT]
    return groups, []


def _snapshot_and_layout(*, race_id, kdreams_raw, kdreams_url, netkeirin_raw, netkeirin_url,
                         entry_statistics=False):
    need(type(race_id) is str and VENUE.fullmatch(race_id), 'RACECARD_RACE_ID_REQUIRED')
    _url_role(kdreams_url, 'k', race_id)
    expected = 'https://keirin.kdreams.jp' + urlsplit(kdreams_url).path
    need(kdreams_url == expected, 'KDREAMS_ORDINARY_RACECARD_URL_REQUIRED')
    need((netkeirin_raw is None) == (netkeirin_url is None), 'NETKEIRIN_CARD_AND_URL_REQUIRED')

    document = _document(kdreams_raw, kdreams_url)
    content = _one(document.select('section.raceinfo_section div.raceinfo_contents'),
                   'KDREAMS_SELECTED_RACE_CONTENT_REQUIRED')
    competition = _competition(content)
    riders, scratches = _kdreams_riders(content, entry_statistics=entry_statistics)
    if netkeirin_raw is not None:
        _url_role(netkeirin_url, 'net', race_id)
        need(netkeirin_url == f'https://keirin.netkeiba.com/race/entry/?race_id={race_id}',
             'NETKEIRIN_ORDINARY_RACECARD_URL_REQUIRED')
        net = _document(netkeirin_raw, netkeirin_url)
        names, net_scratches = _netkeirin_riders(net, netkeirin_url, race_id)
        scratches |= net_scratches
        common = set(riders) - scratches
        need(common == set(names) - scratches and all(
            _compact(normalize('NFKC', riders[car]['name'])) == _compact(normalize('NFKC', names[car]))
            for car in common), 'NETKEIRIN_ROSTER_CONFLICT')

    cars = set(riders) - scratches
    need(5 <= len(cars) <= 9, 'RACECARD_FIVE_TO_NINE_STARTER_ROSTER_REQUIRED')
    starters = [riders[car] for car in sorted(cars)]
    need(any(rider['competition_points'] for rider in starters), 'RACECARD_COMPETITION_POINTS_REQUIRED')
    layout, warnings = _predicted_layout(content)
    groups = None
    if layout is not None:
        groups, warnings = _predicted_lines(layout, cars)
    if competition == 'GIRLS':
        if groups is None:
            groups = [[car] for car in sorted(cars)]
            warnings.append('ガールズは車番順の単独枠で扱い、掲載の初周位置は未確認です。')
        else:
            groups = [[car] for group in groups for car in group]
    snapshot = dict(race_id=race_id, riders=starters, competition=competition,
                    line_groups=groups, line_warnings=warnings)
    if entry_statistics:
        header = _one(content.select(':scope > div.racecard_header'), 'KDREAMS_RACE_HEADER_AMBIGUOUS')
        snapshot['published_cutoff_at'] = _kdreams_header_cutoff(header, race_id)
        snapshot['round_stage'] = round_stage(_text(header.select_one('h2.title > span.status')))
    return snapshot, layout


def snapshot_from_cards(*, race_id, kdreams_raw, kdreams_url, netkeirin_raw=None, netkeirin_url=None):
    """Build the existing evidence model's limited snapshot from selected racecards.

    The ordinary netkeirin card can cross-check car/name and published
    withdrawals. Kdreams supplies the displayed score, mark, style and line
    hypothesis. Time and source-byte receipts belong to the caller.
    """
    snapshot, _ = _snapshot_and_layout(race_id=race_id, kdreams_raw=kdreams_raw, kdreams_url=kdreams_url,
                                      netkeirin_raw=netkeirin_raw, netkeirin_url=netkeirin_url)
    return snapshot



def kdreams_starter_facts(*, race_id, raw, url):
    """Project only the selected Kdreams starter table, cutoff and published line."""
    snapshot, _ = _snapshot_and_layout(race_id=race_id, kdreams_raw=raw, kdreams_url=url,
                                      netkeirin_raw=None, netkeirin_url=None, entry_statistics=True)
    return snapshot

def _contest_slots(layout, cars):
    need(layout is not None, 'RACECARD_CONTEST_BRACKET_REQUIRED')
    groups, contests, displayed_cars = [[]], [], []
    bracket = None
    malformed = 'RACECARD_CONTEST_BRACKET_UNSUPPORTED'
    for icon in layout.select(':scope > span.icon_p'):
        markers = {'space', 'bracket_open', 'bracket_close'}.intersection(icon.get('class', []))
        need(len(markers) <= 1, malformed)
        if 'space' in markers:
            need(bracket is None, malformed)
            if groups[-1]:
                groups.append([])
            continue
        if 'bracket_open' in markers:
            need(bracket is None and bool(groups[-1]), malformed)
            bracket = []
            continue
        if 'bracket_close' in markers:
            need(bracket is not None and len(bracket) == 2, malformed)
            slot = tuple(bracket)
            groups[-1].append(slot)
            contests.append(slot)
            bracket = None
            continue
        if icon.select_one(':scope > span.p000'):
            need(bracket is None, malformed)
            continue
        parts = icon.find_all('span', recursive=False)
        number = _text(parts[0]) if parts else ''
        contest_role = len(parts) == 2 and _text(parts[1]) == '競り'
        need(CAR.fullmatch(number) and contest_role == (bracket is not None), malformed)
        car = int(number)
        displayed_cars.append(car)
        if bracket is None:
            groups[-1].append(car)
        else:
            bracket.append(car)
    need(bracket is None, malformed)
    need(contests, 'RACECARD_CONTEST_BRACKET_REQUIRED')
    need(len(contests) <= 2, 'RACECARD_CONTEST_COUNT_UNSUPPORTED')
    need(len(displayed_cars) == len(cars) and set(displayed_cars) == cars, 'RACECARD_CONTEST_ROSTER_CONFLICT')
    return [group for group in groups if group], contests


def contested_hypotheses_from_card(*, race_id, kdreams_raw, kdreams_url, netkeirin_raw=None, netkeirin_url=None):
    """Run evidence-model B for each assignment of explicit two-car contest slots.

    Every assignment keeps the rest of the posted lines and assumes the other
    contestants ride independently behind them. The caller verifies receipts.
    """
    snapshot, layout = _snapshot_and_layout(race_id=race_id, kdreams_raw=kdreams_raw, kdreams_url=kdreams_url,
                                           netkeirin_raw=netkeirin_raw, netkeirin_url=netkeirin_url)
    need(snapshot['competition'] != 'GIRLS', 'RACECARD_CONTEST_REQUIRES_LINE_COMPETITION')
    cars = {rider['car'] for rider in snapshot['riders']}
    published, slots = _contest_slots(layout, cars)

    cases = []
    for assigned in product(*slots):
        occupants = dict(zip(slots, assigned))
        others = [second if occupant == first else first for (first, second), occupant in occupants.items()]
        groups = [[occupants.get(position, position) for position in group] for group in published]
        groups.extend([car] for car in others)
        who = '、'.join(f'{car}番' for car in others)
        if len(slots) == 1:
            occupancy = f'{assigned[0]}番が競り位置に入る'
        else:
            occupancy = '、'.join(f'{car}番が{index}か所目の競り位置に入る'
                                 for index, car in enumerate(assigned, 1))
        condition = f'{occupancy}とし、{who}は掲載ラインの後ろにそれぞれ単独で置く仮定。'
        arm = generate_evidence_analysis(dict(snapshot, line_groups=groups, line_warnings=[]))['B']
        need(arm['state'] == 'GENERATED_RESEARCH_ONLY', 'RACECARD_CONTEST_MODEL_UNAVAILABLE')
        cases.append(dict(cars=list(assigned), independent_cars=others, condition=condition, line_groups=groups,
                          tickets={'3t': arm['ranked_tickets'], '2t': arm['ranked_2ren_tan']}))
    need(any(case['tickets']['3t'] for case in cases), 'RACECARD_CONTEST_NO_TRIFECTA_SELECTION')
    return cases
