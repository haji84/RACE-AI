"""Read the pinned historical CSV archive into the existing DT replay contract."""

from collections import defaultdict
import csv
from datetime import date, timedelta
from hashlib import sha1, sha256
from io import StringIO
import json
from pathlib import Path
import re
import tarfile

from race_ai.keirin_public_two_source_normalizer import _mark
from research.chatgpt_dt_r1.data import ArchiveError, _normalize, _text


COMMIT = '3e81075ab962ae0155025c532064c59b2e472f97'
TREE_SHA256 = '4735ee55b0f493c5a9feebf2255a1a81e7a3f8135cba55fffd16d5c510e3c467'
ARCHIVE_ROOT = f'keirin-data-{COMMIT}/'
PREFIX = 'keirin_data/'
MONTHS = {'2022_12'} | {f'{year}_{month:02d}' for year in range(2023, 2027) for month in range(1, 13)}
CSV_FILES = {f'{PREFIX}{month}_keirin.csv' for month in MONTHS}
KEY = re.compile(r'(\d{2})(20\d{6})(0[1-7])00(0[1-9]|1[0-2])')
MARK_TOKEN = re.compile(r'([◎○◯▲△☆注×✕])([1-9])')
MEN_CLASSES = {'SS', 'S1', 'S2', 'A1', 'A2', 'A3'}
COLUMNS = {'race_id', 'venue_slug', 'date', 'race_no', 'lineup', 'ni_sha_tan', 'san_ren_tan',
           'banum', 'player_name', 'pref', 'age', 'term', 'player_class', 'running_style', 'gear',
           'race_score', 'rank', 'agari'}


def _require(condition, reason):
    if not condition:
        raise ArchiveError(reason)


def _event(row):
    match = KEY.fullmatch(row['race_id'])
    if match is None:
        return None
    venue, meeting, offset, race_no = match.groups()
    try:
        start = date.fromisoformat(meeting)
        day = start + timedelta(days=int(offset) - 1)
        if date.fromisoformat(row['date']) not in (start, day) or int(row['race_no']) != int(race_no):
            return None
    except (ValueError, TypeError):
        return None
    compact = day.strftime('%Y%m%d')
    return compact + venue + race_no, compact, venue, int(race_no)


def _marks(raw, cars):
    text = _text(raw)
    tokens = text.split()
    parsed = [MARK_TOKEN.fullmatch(token) for token in tokens]
    if not parsed or not all(parsed):
        return {}
    marks = {int(match[2]): _mark(match[1], len(cars)) for match in parsed}
    if len(marks) != len(tokens) or not marks.keys() <= cars:
        return {}
    return {car: marks.get(car, 'UNMARKED') for car in sorted(cars)}


def _same(rows, name):
    values = {_text(row[name]) for row in rows}
    return values.pop() if len(values) == 1 else ''


def _payouts(raw, width, outcomes):
    # The saved CSV repeats the payout string on every entrant row. Read it
    # once per race and require each displayed winning order to match ranks.
    ticket = '[1-9]' + ' *- *[1-9]' * (width - 1)
    row = re.compile(rf'({ticket})\s+([0-9,]+)円\s*\([0-9,]+\)')
    matches = list(row.finditer(raw))
    if not matches or row.sub('', raw).strip():
        return {}
    ranks = {r['car']: r['rank'] for r in outcomes if r['rank'] is not None}
    expected = sorted(ranks.values())[:width]
    if len(expected) != width or expected[0] != 1:
        return {}
    paid = {}
    for match in matches:
        order = tuple(int(number) for number in match[1].split('-'))
        yen = int(match[2].replace(',', '')) if re.fullmatch(r'[1-9]\d*|[1-9]\d{0,2}(,\d{3})+', match[2]) else 0
        if (yen < 1 or len(set(order)) != width or order in paid or
                [ranks.get(car) for car in order] != expected):
            return {}
        paid[order] = yen
    return paid


def _record(event, rows, source_digest, coverage):
    race_id, day, venue, number = event
    entries = [dict(kumiban=r['banum'], racer_name=r['player_name'], prefecture=r['pref'], kyu=r['term'],
                    racer_class=r['player_class'], keisoku_tokuten=r['race_score'], age=r['age'],
                    kyaku_shitsu=r['running_style'], gear_ratio=r['gear']) for r in rows]
    results = [dict(kumiban=r['banum'], rank=r['rank'], agari=r['agari']) for r in rows]
    race = dict(race_date=day, venue_code=venue, rno=number)
    try:
        record = _normalize(race, entries, [], results, source_digest)
    except ArchiveError as error:
        coverage[f'archive_held_{error}'] += 1
        return None
    _require(record['race_id'] == race_id, 'CSV_CANONICAL_RACE_KEY_CHANGED')
    classes = {r['rider_class'] for r in record['riders']}
    if classes == {'L1'}:
        sex = 'female'
    elif classes and classes <= MEN_CLASSES:
        sex = 'male'
    else:
        sex = 'unknown'
    cars = {r['car'] for r in record['riders']}
    record['field_supported'] &= 5 <= len(cars) <= 9
    marks = _marks(_same(rows, 'lineup'), cars) if record['field_supported'] else {}
    outcomes = record['result_rows']
    trifecta = _payouts(_same(rows, 'san_ren_tan'), 3, outcomes)
    exacta = _payouts(_same(rows, 'ni_sha_tan'), 2, outcomes)
    actual_field = None
    if outcomes and all(r['rank'] is not None or r['absence'] or r['incident'] for r in outcomes):
        actual_field = sum(not r['absence'] for r in outcomes)
    record.update(sex=sex, venue_slug=_same(rows, 'venue_slug'), marks=marks,
                  actual_field_size=actual_field, winners=sorted(trifecta), exacts=sorted(exacta),
                  payouts_3t_100yen={'-'.join(map(str, key)): yen for key, yen in sorted(trifecta.items())},
                  payouts_2t_100yen={'-'.join(map(str, key)): yen for key, yen in sorted(exacta.items())},
                  archive_source='KENSEIMK_GIT_CSV_RETROSPECTIVE')
    coverage['archive_races_emitted'] += 1
    coverage[f'archive_sex_{sex}'] += 1
    coverage[f'archive_result_{record["result_status"].lower()}'] += 1
    coverage['archive_races_with_marks'] += bool(marks)
    coverage['archive_field_unsupported'] += not record['field_supported']
    coverage['trifecta_payout_unverified'] += not trifecta
    coverage['exacta_payout_unverified'] += not exacta
    return record


def _tree(path):
    raw = Path(path).read_bytes()
    _require(sha256(raw).hexdigest() == TREE_SHA256, 'ARCHIVE_GIT_TREE_SHA256_MISMATCH')
    obj = json.loads(raw)
    _require(obj['truncated'] is False, 'ARCHIVE_GIT_TREE_TRUNCATED')
    pins = {item['path']: (item['size'], item['sha']) for item in obj['files']}
    _require(pins.keys() == CSV_FILES and len(obj['files']) == len(CSV_FILES), 'ARCHIVE_CSV_MONTHS_CHANGED')
    return pins


def iter_archive(tar_path, tree_path, coverage):
    """Yield matched 2022-12 warm-up through 2026-11-30 race histories.

    The December 2026 file is still verified, so records crossing a file
    boundary are classified by the canonical event day. Exhaust this iterator
    before relying on coverage or writing a public aggregate report.
    """
    pins = _tree(tree_path)
    seen_files, seen_races = set(), {}
    with tarfile.open(tar_path, mode='r|gz') as bundle:
        for member in bundle:
            if not member.name.startswith(ARCHIVE_ROOT):
                continue
            path = member.name[len(ARCHIVE_ROOT):]
            if path not in pins:
                continue
            size, git_blob = pins[path]
            _require(path not in seen_files and member.isfile() and size == member.size,
                     'ARCHIVE_CSV_MEMBER_MISMATCH')
            seen_files.add(path)
            with bundle.extractfile(member) as stream:
                raw = stream.read(size + 1)
            _require(len(raw) == size and sha1(f'blob {size}\0'.encode() + raw).hexdigest() == git_blob,
                     'ARCHIVE_CSV_GIT_BLOB_MISMATCH')
            coverage['archive_months_verified'] += 1
            digest = sha256(raw).hexdigest()
            reader = csv.DictReader(StringIO(raw.decode('utf-8-sig')))
            _require(COLUMNS <= set(reader.fieldnames or []), 'ARCHIVE_CSV_SCHEMA_MISMATCH')
            grouped = defaultdict(list)
            for row in reader:
                coverage['archive_source_rows'] += 1
                if None in row or any(row[field] is None for field in COLUMNS):
                    coverage['archive_rows_malformed_columns'] += 1
                    continue
                event = _event(row)
                if event is None:
                    coverage['archive_rows_held_invalid_identity'] += 1
                    continue
                if not '20221201' <= event[1] <= '20261130':
                    coverage['archive_rows_outside_window'] += 1
                    continue
                grouped[event].append(row)
            for event, rows in sorted(grouped.items()):
                by_car = sorted(rows, key=lambda item: item['banum'])
                signature = sha256(json.dumps(by_car, sort_keys=True, separators=(',', ':')).encode()).digest()
                race_id = event[0]
                if race_id in seen_races:
                    _require(seen_races[race_id] == signature, 'ARCHIVE_CSV_RACE_CONFLICT')
                    coverage['archive_identical_duplicate_races'] += 1
                    continue
                seen_races[race_id] = signature
                coverage['archive_races_listed'] += 1
                record = _record(event, rows, digest, coverage)
                if record is not None:
                    yield record
    _require(seen_files == CSV_FILES, 'ARCHIVE_CSV_MONTHS_MISSING')
