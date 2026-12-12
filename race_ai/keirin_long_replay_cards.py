"""Recover dated secondary racecard facts for the historical replay only."""

from datetime import datetime
from hashlib import sha256
import json
from math import isfinite
import re

from . import keirin_nationwide_auto_generator as ab
from . import keirin_public_two_source_normalizer as pages
from . import keirin_result_unread_racecard as entry
from research.chatgpt_dt_r1.data import _rider, input_digest


NET_CARD = 'https://keirin.netkeiba.com/race/entry/?race_id='
STATS_HEADER = ['競走得点', '脚質', 'S', 'H', 'B', '逃げ', 'まくり', '差し', 'マーク',
                '1着', '2着', '3着', '着外', '勝率', '2連対率', '3連対率', 'ギヤ倍数']
RACE_CLASSES = {'GIRLS': 'L1', 'S': 'S', 'CHALLENGE': 'A3', 'A1_A2': 'A12'}
PREFECTURE_NAMES = {'北海': '北海道', '神奈': '神奈川', '和歌': '和歌山', '鹿児': '鹿児島'}
WIN_CARD = re.compile(r'https://www\.winticket\.jp/keirin/[a-z0-9-]+/racecard/(20[0-9]{8})/([1-7])/([1-9]|1[0-2])')
WIN_PAGE_STATE = 'window.__PRELOADED_STATE__ = '
OFFICIAL_MANUAL_CARD = 'race_ai.keirin.official_visible_card_manual_transcription.v1'


def check_home_counts(riders):
    # Older pages expose the column but contain all-zero placeholders even
    # when the independently retained race newspaper prints positive counts.
    pages.need(any(rider['h_count'] > 0 for rider in riders), 'HISTORICAL_H_NOT_WITNESSED')


def _validate_facts(facts):
    ab.need(facts['competition'] in ab.CLASSES and facts['round_rule'] is None,
            'HISTORICAL_RACE_CLASS_OR_RULE_UNSUPPORTED')
    riders = facts['riders']
    field = len(riders)
    cars = {rider['car'] for rider in riders}
    ab.need(5 <= field <= 9 and len(cars) == field and cars <= set(range(1, 10)),
            'HISTORICAL_INVALID_STARTERS')
    for rider in riders:
        mark = rider['mark_rank']
        ab.need((type(mark) is int and 1 <= mark <= field or mark == 'UNMARKED')
                and rider['style'] in ab.STYLES
                and all(type(rider[key]) is int and 0 <= rider[key] <= 99 for key in ('h_count', 'b_count'))
                and all(isfinite(rider[key]) and 0 <= rider[key] <= maximum for key, maximum
                        in (('competition_points', 150), ('recent_form_score', 1))),
                'HISTORICAL_RIDER_FACTS_INVALID')
    groups = facts['line_groups']
    flat = [car for group in groups for car in group]
    ab.need(groups and all(groups) and set(flat) == cars and len(flat) == field,
            'LINE_GROUPS_NOT_AN_EXACT_STARTER_PARTITION')
    ab.need(facts['competition'] != 'GIRLS' or all(len(group) == 1 for group in groups),
            'GIRLS_PERMANENT_LINE_NOT_VERIFIED')


def rank(facts):
    """Replay the no-program-rule arm using the byte-pinned original core."""
    _validate_facts(facts)
    # The original's entry point authenticates prior capture times. Reuse its
    # strength, A ranking and six-phase simulation on retrospective facts,
    # with the same B branch weights and no unobserved advancement rule.
    strengths = ab._strengths(facts['riders'])
    a = ab._baseline_A(facts, strengths, max_tickets=12)
    styles = {rider['car']: rider['style'] for rider in facts['riders']}
    leaders = sorted((group[0] for group in facts['line_groups']), key=lambda car: (-strengths[car], car))
    weighted = []
    for pos, leader in enumerate(leaders[:5]):
        challenger = next((car for car in leaders if car != leader), leader)
        for variant, weight in enumerate((1.00, .77, .56, .37)):
            if styles[leader] == 'NIGE' and variant in (0, 3):
                weight *= 1.12
            elif styles[leader] in ('MAKURI', 'ALLROUND') and variant in (1, 2):
                weight *= 1.12
            phases = ab._scenario(facts, strengths, leader, challenger, variant)
            mass = max(.01, strengths[leader] + .15) * (1.0 / (1.0 + pos)) * weight
            weighted.append((tuple(phases[-1]['projected_top3']), mass))
    norm = sum(mass for _, mass in weighted)
    totals = {}
    for order, mass in weighted:
        totals[order] = totals.get(order, 0.0) + mass / norm
    b = [list(order) for order in sorted(totals, key=lambda order: (-totals[order], order))[:12]]
    return {'A': a, 'B': b}


def _winticket_home_counts(raw, race_id, cutoff, names, riders):
    """Read only published entry statistics from the matching public racecard."""
    from bs4 import BeautifulSoup

    pages.need(type(raw) is bytes and 0 < len(raw) <= 6_000_000, 'WINTICKET_CARD_BYTES')
    doc = BeautifulSoup(raw, 'html.parser')
    canonical = entry._one(doc.select('head > link[rel~=canonical]'), 'WINTICKET_CARD_CANONICAL')
    url = canonical.get('href', '')
    link = WIN_CARD.fullmatch(url)
    pages.need(link and link[1][-2:] == race_id[8:10] and int(link[3]) == int(race_id[-2:]),
               'WINTICKET_CARD_RACE_BINDING')
    cup, index, number = link.groups()
    sources = [tag.string.strip()[len(WIN_PAGE_STATE):] for tag in doc.select('script')
               if tag.string and tag.string.strip().startswith(WIN_PAGE_STATE)]
    text = entry._one(sources, 'WINTICKET_CARD_STATE')
    try:
        state, _ = json.JSONDecoder().raw_decode(text)
        args = dict(cupId=cup, index=int(index), raceNumber=int(number))
        query = entry._one([item['state']['data'] for item in state['tanStackQuery']['queries']
                            if item['queryKey'] == ['keirin/race/common', 'FETCH_KEIRIN_RACE', args]],
                           'WINTICKET_SELECTED_CARD')
        schedule, race = query['schedule'], query['race']
        pages.need(schedule['id'] == race['scheduleId'] == race_id[:10]
                   and schedule['date'] == race_id[:8] and schedule['cupId'] == cup
                   and schedule['index'] == int(index) and race['number'] == int(number)
                   and race['id'] == race_id[-2:] + race_id[8:10] + race_id[:8]
                   and race['closeAt'] == ab.when(cutoff).timestamp(), 'WINTICKET_CARD_RACE_BINDING')
        rows = [row for row in query['entries'] if row['absent'] is False]
        entrants = {row['number']: row['playerId'] for row in rows}
        players = {row['id']: row['name'] for row in query['players']}
        stats = {row['playerId']: row for row in query['records']}
        pages.need(len(rows) == len(entrants) == len(set(entrants.values()))
                   and len(stats) == len(query['records']) and set(names) == set(entrants)
                   and all(row['raceId'] == race['id'] for row in rows), 'WINTICKET_CARD_ROSTER')
        confirmed = {}
        for rider in riders:
            car = rider['car']
            identity = entrants[car]
            pages.need(entry._compact(names[car]) == entry._compact(pages.normalize('NFKC', players[identity])),
                       'WINTICKET_CARD_IDENTITY')
            row = stats[identity]
            pages.need(row.get('hasHome') is True, 'WINTICKET_H_NOT_PUBLISHED')
            pages.need(type(row['home']) is int and 0 <= row['home'] <= 99,
                       'WINTICKET_CARD_HOME_COUNT')
            # The public cards can display one tenth of a percentage point
            # differently when rounding the same place record.
            pages.need(row['back'] == rider['b_count']
                       and abs(row['firstRate']/100 - rider['recent_form_score']) <= .001001
                       and abs(row['racePoint'] - rider['competition_points']) <= .011,
                       'WINTICKET_CARD_MEMBER_STATS_DISAGREE')
            confirmed[car] = row['home']
    except (KeyError, TypeError, json.JSONDecodeError):
        raise pages.PublicPageNormalizeError('WINTICKET_CARD_STATE') from None
    return confirmed, url


def _official_home_counts(raw, race_id, cutoff, names, riders):
    """Admit an independently transcribed historical public card."""
    try:
        card = json.loads(raw)
        source = card['source']
        updated = ab.when(source['displayed_updated_at'])
        official_cutoff = ab.when(source['published_cutoff_at'])
        observed = ab.when(source['observed_at'])
        start = ab.when(source['published_start_at'])
        net_cutoff = ab.when(cutoff)
        day = race_id[:8]
        calendar = f'https://keirin.jp/pc/raceschedule?scym={day[4:6]}&scyy={day[:4]}'
        pages.need(card['schema'] == OFFICIAL_MANUAL_CARD and card['race_id'] == race_id
                   and card['race_day'].replace('-', '') == day and card['venue_code'] == race_id[8:10]
                   and card['race_number'] == int(race_id[-2:])
                   and source['mode'] == 'VISIBLE_PUBLIC_BROWSER_MANUAL_TRANSCRIPTION'
                   and source['publisher'] == 'KEIRIN.JP' and source['schedule_url'] == calendar
                   and source['display_url'] == 'https://keirin.jp/pc/racelive'
                   and all(value.astimezone(pages.JST).strftime('%Y%m%d') == day
                           for value in (updated, official_cutoff, net_cutoff, start))
                   and updated < min(official_cutoff, net_cutoff)
                   and max(official_cutoff, net_cutoff) <= start < observed,
                   'OFFICIAL_ARCHIVED_CARD_RACE_OR_CLOCK')
        by_car = {row['car']: row for row in card['riders']}
        pages.need(len(by_car) == len(card['riders']) and set(by_car) == set(names),
                   'OFFICIAL_ARCHIVED_CARD_ROSTER')
        homes = {}
        for rider in riders:
            car = rider['car']
            row = by_car[car]
            pages.need(entry._compact(pages.normalize('NFKC', row['name'])) == entry._compact(names[car])
                       and abs(row['competition_points'] - rider['competition_points']) <= .011
                       and row['b_count'] == rider['b_count']
                       and row['win_rate_percent'] == int(rider['recent_form_score'] * 100 + 1e-8)
                       and type(row['h_count']) is int and 0 <= row['h_count'] <= 99,
                       'OFFICIAL_ARCHIVED_CARD_MEMBER_STATS_DISAGREE')
            homes[car] = row['h_count']
    except (KeyError, TypeError, json.JSONDecodeError):
        raise pages.PublicPageNormalizeError('OFFICIAL_ARCHIVED_CARD_FIELDS') from None
    return homes, dict(url=calendar, displayed_updated_at=source['displayed_updated_at'],
                       official_cutoff_at=source['published_cutoff_at'], observed_at=source['observed_at'],
                       bytes_sha256=sha256(raw).hexdigest(), mode=source['mode'])


def _race_header(selected, race_day):
    label = entry._compact(entry._text(entry._one(selected.select('.Race_Name'), 'HISTORICAL_CARD_CLASS')))
    if 'ガールズ' in label or 'L級' in label:
        competition = 'GIRLS'
    elif 'チャレンジ' in label or label.startswith('A級チ'):
        competition = 'CHALLENGE'
    elif label.startswith('S級'):
        competition = 'S'
    else:
        pages.need(label.startswith('A級'), 'HISTORICAL_CARD_CLASS')
        competition = 'A1_A2'
    timing = entry._one(selected.select('.Race_Data'), 'HISTORICAL_CARD_TIMING')
    clock = re.search(r'締切\s+([0-2][0-9]:[0-5][0-9])', entry._text(timing))
    pages.need(clock is not None, 'HISTORICAL_CARD_CUTOFF')
    try:
        cutoff = datetime.fromisoformat(f'{race_day}T{clock[1]}:00+09:00').isoformat()
    except ValueError:
        raise pages.PublicPageNormalizeError('HISTORICAL_CARD_CUTOFF') from None
    grade = entry._one(selected.select('.Race_Group .Icon_GradeType'), 'HISTORICAL_CARD_GRADE')
    return competition, label, cutoff, entry._text(grade)


def _lines(document, cars, competition):
    if competition == 'GIRLS':
        return [[car] for car in sorted(cars)]
    panel = entry._one(document.select('.DeployYosoIn .DeployYosoWrap > .DeployBox'),
                       'HISTORICAL_CARD_LINES_MISSING_OR_AMBIGUOUS')
    groups = [[]]
    for block in panel.select(':scope > .DeployInBox'):
        numbers = block.select('.Shaban_Num')
        separator = block.select_one('.WakuSeparat')
        if separator is not None:
            pages.need(not numbers, 'HISTORICAL_CARD_LINE_CONTEST')
            if groups[-1]:
                groups.append([])
        elif numbers:
            pages.need(len(numbers) == 1 and entry.CAR.fullmatch(entry._text(numbers[0])),
                       'HISTORICAL_CARD_LINE_CONTEST')
            groups[-1].append(int(entry._text(numbers[0])))
    return [group for group in groups if group]


def _published_entry(cells):
    parts = [entry._text(cell) for cell in cells]
    pages.need(len(parts) == 23 and entry.CAR.fullmatch(parts[1]), 'HISTORICAL_CARD_ENTRY_COLUMNS')
    runner = pages._netkeirin_race_fields(parts)
    identity_cell = cells[4]
    name = entry._name(entry._one(identity_cell.select('dt.PlayerName'), 'HISTORICAL_CARD_IDENTITY'))
    place = entry._one(identity_cell.select('dd.PlayerFrom > span'), 'HISTORICAL_CARD_IDENTITY')
    rank_cell = entry._one(identity_cell.select('dd.PlayerClass'), 'HISTORICAL_CARD_IDENTITY')
    identity = re.fullmatch(r'([0-9]{1,3})期\s*(SS|S[12]|A[123]|L1)', entry._text(rank_cell))
    pages.need(bool(name) and identity is not None, 'HISTORICAL_CARD_IDENTITY')
    rating = runner['competition_points']
    prefecture = entry._text(place)
    prefecture = PREFECTURE_NAMES.get(prefecture, prefecture)
    profile = dict(kumiban=runner['car'], racer_name=name, prefecture=prefecture,
                          kyu=identity[1], racer_class=identity[2], keisoku_tokuten=rating,
                          recent_win_rate=parts[18].removesuffix('%'),
                          recent_2rentai_rate=pages._float(parts[19], lo=0, hi=100),
                          recent_3rentai_rate=pages._float(parts[20], lo=0, hi=100))
    learned = _rider(profile)
    # Some CSV rows split the prefecture, appending its prefix to the name.
    split = dict(profile, racer_name=name + prefecture[:-1], prefecture=prefecture[-1:])
    archive_keys = {
        _rider(dict(source, kyu=term))['identity_key']
        for source in (profile, split) for term in (identity[1], identity[1] + '.0')
    }
    pages.need(rating > 0, 'HISTORICAL_CARD_SCORE_MISSING')
    return runner, learned, archive_keys


def read_netkeirin(raw, archive, *, retrieved_at, home_witness=None, official_card=None):
    """Bind the selected entry table to the existing ledger and hash the inputs."""
    race_id, day = archive['race_id'], archive['day']
    url = NET_CARD + race_id
    pages._url_role(url, 'net', race_id)
    pages.need(day.replace('-', '') == race_id[:8], 'HISTORICAL_CARD_DATE_MISMATCH')
    document = entry._document(raw, url)
    selected, table = entry._selected_netkeirin_card_and_table(document, url, race_id)
    competition, label, cutoff, grade = _race_header(selected, day)
    pages.need((competition == 'GIRLS') == (archive['sex'] == 'female'), 'HISTORICAL_CARD_SEX_MISMATCH')
    pages.need(ab.when(retrieved_at) >= ab.when(cutoff), 'HISTORICAL_CARD_RETRIEVAL_CLOCK')
    headers = [entry._compact(entry._text(cell)) for cell in table.select(':scope > thead > tr > th')]
    pages.need(headers[5:22] == STATS_HEADER, 'HISTORICAL_CARD_STAT_HEADERS')
    active = {}
    for tr in table.select(':scope > tbody > tr.PlayerList'):
        cells = tr.find_all('td', recursive=False)
        pages.need(len(cells) == 23, 'HISTORICAL_CARD_ENTRY_COLUMNS')
        if entry._withdrawn(tr, cells[4]):
            continue
        runner, learned, archive_keys = _published_entry(cells)
        car = runner['car']
        pages.need(car not in active and tr.get('id') == f'player-{car}', 'HISTORICAL_CARD_CAR_BINDING')
        active[car] = runner, learned, archive_keys
    baseline = {rider['car']: rider for rider in archive['riders']}
    pages.need(set(active) == set(baseline), 'HISTORICAL_CARD_ROSTER_MISMATCH')
    facts = [active[car][0] for car in sorted(active)]
    evidence = dict(url=url, bytes_sha256=sha256(raw).hexdigest(), retrieved_at=retrieved_at)
    if official_card is not None and all(rider['h_count'] == 0 for rider in facts):
        names, _ = entry._netkeirin_riders(document, url, race_id)
        homes, evidence['official_card'] = _official_home_counts(official_card, race_id, cutoff, names, facts)
        for rider in facts:
            rider['h_count'] = homes[rider['car']]
    elif home_witness is not None and all(rider['h_count'] == 0 for rider in facts):
        win_raw, win_at = home_witness
        pages.need(ab.when(win_at) >= ab.when(cutoff), 'WINTICKET_CARD_RETRIEVAL_CLOCK')
        names, _ = entry._netkeirin_riders(document, url, race_id)
        homes, win_url = _winticket_home_counts(win_raw, race_id, cutoff, names, facts)
        for rider in facts:
            rider['h_count'] = homes[rider['car']]
        evidence['home_witness'] = dict(url=win_url, bytes_sha256=sha256(win_raw).hexdigest(), retrieved_at=win_at)
    else:
        check_home_counts(facts)
    pages.need(any(type(rider['mark_rank']) is int for rider in facts), 'HISTORICAL_CARD_MARKS_MISSING')
    groups = _lines(document, set(active), competition)
    rank_input = dict(competition=competition, round_stage=label, round_rule=None,
                      line_groups=groups, riders=facts)
    _validate_facts(rank_input)
    enriched = []
    for car in sorted(active):
        runner, observed, archive_keys = active[car]
        original = baseline[car]
        matches = {observed['identity_key']}
        if archive.get('archive_source') == 'KENSEIMK_GIT_CSV_RETROSPECTIVE':
            matches.update(archive_keys)
        pages.need(bool(original['identity_key']) and original['identity_key'] in matches
                   and observed['rider_class'] == original['rider_class'], 'HISTORICAL_CARD_IDENTITY_MISMATCH')
        points = original['competition_points']
        pages.need(points is None or abs(points - runner['competition_points']) <= .011,
                   'HISTORICAL_CARD_SCORE_DISAGREEMENT')
        rates = {key: observed[key] for key in ('win_rate', 'top2_rate', 'top3_rate')}
        missing = set(original['missing_fields']) - rates.keys() - {'competition_points'}
        enriched.append(dict(original, **rates, competition_points=runner['competition_points'],
                             b_count=runner['b_count'], missing_fields=sorted(missing)))
    # The recorded women's order does not create a cooperating line for the
    # learned models. The A/B rules represent each woman as a singleton.
    line_applicable = competition != 'GIRLS'
    card = dict(archive, riders=enriched, race_class=RACE_CLASSES[competition],
                meeting_grade=grade, race_type=label, lines_applicable=line_applicable,
                lines_known=line_applicable, line_groups=groups if line_applicable else [],
                published_line_groups=groups if line_applicable else [],
                line_status='KNOWN' if line_applicable else 'NOT_APPLICABLE',
                marks={str(rider['car']): rider['mark_rank'] for rider in facts})
    card['input_sha256'] = input_digest(card)
    return dict(card=card, rank_input=rank_input, published_cutoff_at=cutoff, evidence=evidence)
