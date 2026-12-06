"""Aggregate archived nationwide coverage without publishing race rows or rider identities."""

import argparse
from collections import Counter
from datetime import date, timedelta
import gzip
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import subprocess
from unicodedata import normalize
from urllib.parse import urlsplit

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai import keirin_public_forecasts as public
from race_ai.gorical.official import T15
from research.chatgpt_dt_r1.data import load_archives
from research.chatgpt_dt_r1.policy import checked_day, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore
from scripts.keirin_public_rider_projection import _checked_starters


FIRST, LAST = '2023-12-06', '2026-12-05'
WINDOW_DAYS = (date.fromisoformat(LAST) - date.fromisoformat(FIRST)).days + 1
_RESULTS = {'resolved', 'not_in_existing_model_archive', 'ended_cross_source', 'unobserved',
            'cancelled', 'result_held', 'result_pending'}
_MEN = {'S', 'A12', 'A3'}
_RACE = re.compile(r'\d{10}(?:0[1-9]|1[0-2])')
_REGISTRATION = re.compile(r'(?!000000)[0-9]{6}')
_RESULT_URL = re.compile(r'/keirin/[a-z0-9-]+/raceresult/([0-9]{8})([0-9]{2})/([1-9][0-9]?)/([1-9][0-9]?)')
_START_STATUSES = {'finished', 'crashed', 'disqualified'}
_RESULT_STATUSES = _START_STATUSES | {'absent'}


def _day_range(days):
    return dict(observed_days=len(days), first=min(days, default=None), last=max(days, default=None),
                window_days_without_rows=WINDOW_DAYS - len(days))


def _registration(value):
    return type(value) is str and _REGISTRATION.fullmatch(value) is not None


def _name(value):
    return ''.join(normalize('NFKC', value).split()) if type(value) is str else ''


def _same_winticket_race(url, race):
    if type(url) is not str:
        return False
    try:
        parts = urlsplit(url)
        match = _RESULT_URL.fullmatch(parts.path)
        if (parts.scheme != 'https' or parts.netloc not in ('winticket.jp', 'www.winticket.jp')
                or parts.query or parts.fragment or match is None):
            return False
        start, venue, stage, number = match.groups()
        day = date.fromisoformat(start) + timedelta(days=int(stage) - 1)
    except (ValueError, OverflowError):
        return False
    return day.strftime('%Y%m%d') + venue + f'{int(number):02}' == race


def _embedded_result_riders(row):
    """Recover a roster from the pinned ledger's already corroborated result receipt."""
    receipt = row.get('winticket_result_observation')
    if (row.get('result_state') != 'ended_cross_source' or not isinstance(receipt, dict)
            or receipt.get('state') != 'two_source_podium_matched'
            or not _same_winticket_race(receipt.get('source_url'), row['race_id'])):
        return None
    result_sha = receipt.get('source_sha256')
    if type(result_sha) is not str or re.fullmatch(r'[0-9a-f]{64}', result_sha) is None:
        return None
    riders = receipt.get('riders')
    if (not isinstance(riders, list) or not 3 <= len(riders) <= 9
            or any(not isinstance(rider, dict) or type(rider.get('car')) is not int
                   or type(rider.get('status')) is not str or rider['status'] not in _RESULT_STATUSES
                   for rider in riders)):
        return None
    top = sorted((rider['finish_rank'], rider['car']) for rider in riders
                 if rider['status'] == 'finished' and type(rider.get('finish_rank')) is int
                 and 1 <= rider['finish_rank'] <= 3)
    podium = row.get('published_podium')
    if (type(podium) is not list or any(type(car) is not int for car in podium)
            or [rank for rank, _ in top] != [1, 2, 3] or [car for _, car in top] != podium):
        return None
    return [dict(rider, started=rider['status'] in _START_STATUSES) for rider in riders]


def _compare_starters(row, official_row):
    counts = Counter(races_linked_by_id=1)
    if row['race_id'][8:10] == '32':
        counts['races_held_venue_era'] += 1
        return counts
    if 'source_at' not in official_row:
        counts['races_held_missing_source_clock'] += 1
        return counts
    source = {entry['number']: entry for entry in official_row['riders']}
    ledger = row.get('riders')
    recovered = not ledger
    if recovered:
        ledger = _embedded_result_riders(row)
        if ledger is None:
            counts['races_held_undated_or_uncorroborated_result'] += 1
            return counts
        counts['races_with_embedded_result'] += 1
    cars = [rider.get('car') for rider in ledger]
    if (len(cars) != len(source) or any(type(car) is not int for car in cars)
            or set(cars) != source.keys()):
        counts['races_held_car_set'] += 1
        return counts

    counts['matched_fields'] += 1
    ranks = []
    for rider in ledger:
        if rider.get('started') is not True:
            continue
        counts['matched_field_starts'] += 1
        expected = source[rider['car']]
        name = _name(rider.get('name'))
        recorded = rider.get('registration')
        reference = rider.get('registration_reference')
        if not name or name != _name(expected['name']):
            counts['nonmatching_names'] += 1
        elif recorded is not None and recorded != expected['registration']:
            counts['recorded_registration_conflicts'] += 1
        elif _registration(reference) and reference != expected['registration']:
            counts['reference_registration_conflicts'] += 1
        else:
            status = ('confirmed_recorded_registrations' if recorded is not None
                      else 'recovered_by_official_projection')
            counts[status] += 1
            regular_finish = rider['status'] == 'finished' if recovered else rider.get('result_incident') in (None, '')
            if regular_finish:
                ranks.append(rider.get('finish_rank'))

    if ((row.get('result_state') == 'resolved' or recovered) and len(ranks) == len(ledger) >= 3
            and all(type(rank) is int for rank in ranks)
            and sorted(ranks) == list(range(1, len(ranks) + 1))):
        counts['strict_finish_with_full_confirmed_roster'] += 1
    return counts


def ledger_inventory(path, expected_sha, *, official_starters=None):
    with path.open('rb') as source:
        sha = file_digest(source, 'sha256').hexdigest()
    if sha != expected_sha:
        raise ValueError('WINTICKET_LEDGER_LINEAGE_MISMATCH')
    race_ids, days = set(), set()
    venues, states, counts = {}, Counter(), Counter({key: 0 for key in (
        'races', 'result_source_receipts', 'starts', 'starts_with_six_digit_registration')})
    alignment, alignment_venues, alignment_days, identity_fields = Counter(), {}, {}, Counter()

    with gzip.open(path, 'rt', encoding='utf-8') as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            day = date.fromisoformat(row['race_date']).isoformat()
            if not FIRST <= day <= LAST:
                continue
            rid = row['race_id']
            if not _RACE.fullmatch(rid) or not rid.startswith(day.replace('-', '')) or rid in race_ids:
                raise ValueError('WINTICKET_LEDGER_RACE_IDENTITY')
            race_ids.add(rid)
            days.add(day)
            venue = venues.setdefault(rid[8:10], Counter())
            status = row.get('result_state')
            states[status if status in _RESULTS else 'UNKNOWN'] += 1
            receipt = row.get('winticket_result_source') or {}
            starts = [rider for rider in row.get('riders', ()) if rider.get('started') is True]
            register = sum(bool(re.fullmatch(r'[0-9]{6}', str(rider.get('registration', '')))) for rider in starts)
            row_counts = dict(races=1, result_source_receipts=int(bool(re.fullmatch(
                r'[0-9a-f]{64}', str(receipt.get('sha256', ''))))), starts=len(starts),
                starts_with_six_digit_registration=register)
            counts.update(row_counts)
            venue.update(row_counts)
            if official_starters is None:
                continue
            identity_fields['valid_recorded_registrations'] += sum(
                _registration(rider.get('registration')) for rider in starts)
            identity_fields['reference_only_registrations'] += sum(
                rider.get('registration') is None and _registration(rider.get('registration_reference'))
                for rider in starts)
            if rid in official_starters:
                delta = _compare_starters(row, official_starters[rid])
                alignment.update(delta)
                alignment_venues.setdefault(rid[8:10], Counter()).update(delta)
                alignment_days.setdefault(day, Counter()).update(delta)

    result = dict(source_sha256=sha, days=_day_range(days), counts=dict(counts), by_venue=venues,
                  result_states=states, men_only=False, pre_cutoff_verified=False,
                  official_registration_identity_reverified=False)
    if official_starters is not None:
        alignment.update(projected_races=len(official_starters),
                         projected_races_missing_in_ledger=len(official_starters) - alignment['races_linked_by_id'])
        result['official_starter_alignment'] = dict(
            scope='DATED_OFFICIAL_PUBLIC_STARTER_PROJECTION_VS_RETROSPECTIVE_LEDGER',
            counts=dict(alignment), by_day=alignment_days, by_venue=alignment_venues,
            nationwide_identity_fields=dict(identity_fields), independent_pre_cutoff_origin_verified=False,
            independent_official_result_verified=False, model_training_eligibility_verified=False)
    return result


def labeled_inventory(rows):
    days, venues = set(), {}
    counts = Counter({key: 0 for key in ('races', 'known_men', 'known_l1', 'unknown_or_mixed',
                                         'known_men_unique_podium')})
    for row in rows:
        if not FIRST <= row['day'] <= LAST:
            continue
        counts['races'] += 1
        days.add(row['day'])
        race_class = row['race_class']
        if race_class not in _MEN:
            counts['known_l1' if race_class == 'L1' else 'unknown_or_mixed'] += 1
            continue
        counts['known_men'] += 1
        counts['known_men_unique_podium'] += row['top3'] is not None
        venue = venues.setdefault(row['venue_code'], dict(
            races=0, unique_podium=0, field_sizes=Counter(), classes=Counter(), meeting_grades=Counter()))
        venue['races'] += 1
        venue['unique_podium'] += row['top3'] is not None
        venue['field_sizes'][str(row['field_size'])] += 1
        venue['classes'][race_class] += 1
        grade = row['meeting_grade'].upper()
        venue['meeting_grades'][grade if grade in {'GP', 'G1', 'G2', 'G3', 'F1', 'F2'} else 'UNKNOWN'] += 1
    return dict(days=_day_range(days), counts=dict(counts), by_venue=venues,
                pre_cutoff_verified=False, official_results_authenticated=False)


def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), '--no-replace-objects', *args],
                          check=True, stdout=subprocess.PIPE, timeout=30).stdout


def official_starter_projections(repo, revision, days):
    """Read only named days from a pinned ancestor of the canonical public projection branch."""
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('OFFICIAL_STARTER_COMMIT_REQUIRED')
    days = sorted({checked_day(day).isoformat() for day in days})
    if not days or any(not FIRST <= day <= LAST for day in days):
        raise ValueError('OFFICIAL_STARTER_RESEARCH_DAYS_REQUIRED')
    store = public.PublicForecastGit(repo)
    tip = store.head()
    if not tip or not re.fullmatch(r'[0-9a-f]{40}', tip):
        raise ValueError('OFFICIAL_STARTER_PUBLIC_BRANCH_REQUIRED')
    _git(repo, 'fetch', '--no-tags', '--quiet', '--filter=blob:none', store.remote, tip)
    _git(repo, 'merge-base', '--is-ancestor', revision, tip)
    cards, snapshots = {}, {}
    for day in days:
        raw = archive.read_blob_bytes(repo, revision, f'starters/{day}.json', max_bytes=public.MAX_BYTES)
        if raw is None:
            raise ValueError('OFFICIAL_STARTER_DAY_UNAVAILABLE')
        packet = _checked_starters(public._json(raw))
        if packet['day'] != day:
            raise ValueError('OFFICIAL_STARTER_DAY_MISMATCH')
        snapshots[day] = dict(bytes_sha256=sha256(raw).hexdigest(), projected_races=len(packet['races']))
        cards.update((row['race_id'], row) for row in packet['races'])
    return cards, dict(commit=revision, snapshots=snapshots)


def official_inventory(repo, revision):
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('OFFICIAL_ARCHIVE_COMMIT_REQUIRED')
    repo = archive._remote(repo, synthetic_local=False)
    official._check_archive_commit(repo, revision)
    paths = _git(repo, 'ls-tree', '-r', '--name-only', revision, '--', official.ROOT).decode().splitlines()
    days, venues, index_digests = set(), {}, {}
    for path in paths:
        match = re.fullmatch(re.escape(official.ROOT) + r'/(\d{4}-\d{2}-\d{2})/index\.json', path)
        if match is None or not FIRST <= match[1] <= LAST:
            continue
        day = match[1]
        raw = archive.read_blob_bytes(repo, revision, path, max_bytes=official.MAX_INDEX_BYTES)
        index = official.checked_index(official.history._json(raw), day)
        index_digests[day] = digest(index)
        if index['originals']:
            days.add(day)
        for rid, original in index['originals'].items():
            venue = venues.setdefault(rid[8:10], Counter())
            revisions = index['results'].get(rid, ())
            venue.update(dict(official_originals_indexed=1, with_official_result_index=int(bool(revisions)),
                              result_revision_rows=len(revisions), original_indexed_before_t15=int(
                                  clock(original['observed_at']) <= clock(original['cutoff_at']) - T15)))
    counts = Counter()
    for source in venues.values():
        counts.update(source)
    return dict(index_commit=revision, ordered_day_index_sha256=digest(index_digests),
                days=_day_range(days), index_days=_day_range(index_digests),
                counts=dict(counts), by_venue=venues, men_only=False,
                originals_and_results_independently_replayed=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive-revision', required=True)
    parser.add_argument('--ledger', type=Path, required=True)
    parser.add_argument('--ledger-sha256', required=True)
    parser.add_argument('--archive-db', type=Path, action='append', required=True)
    parser.add_argument('--official-starter-revision', help='Pin the public starters branch for identity alignment')
    parser.add_argument('--official-starter-day', action='append', default=[],
                        help='Limit roster alignment to this checked JST research day. Repeat as needed.')
    args = parser.parse_args(argv)
    if bool(args.official_starter_revision) != bool(args.official_starter_day):
        parser.error('Supply --official-starter-revision and at least one --official-starter-day together')

    repo = Path.cwd()
    official_subset = official_inventory(repo, args.archive_revision)
    if args.official_starter_revision:
        starters, lineage = official_starter_projections(repo, args.official_starter_revision, args.official_starter_day)
        ledger = ledger_inventory(args.ledger, args.ledger_sha256, official_starters=starters)
        ledger['official_starter_alignment']['source'] = lineage
    else:
        ledger = ledger_inventory(args.ledger, args.ledger_sha256)
    records, sources = load_archives(args.archive_db)
    labeled = labeled_inventory(records)
    labeled.update(source_manifest=sources['dataset_manifest'], source_sha256=sources['dataset_sha256'])
    directory = {row.venue_code for row in VenueStore.load().records}
    report = dict(
        schema='GORICAL_NATIONWIDE_VENUE_INVENTORY_V1',
        window=dict(first_jst=FIRST, last_jst=LAST, calendar_days=WINDOW_DAYS),
        nationwide_official_hosting_confirmed=False,
        official_archive_subset=official_subset, secondary_ledger=ledger, secondary_labeled_subset=labeled,
        directory=dict(geometry_venue_count=len(directory), scope='NOMINAL_GEOMETRY_NOT_HOSTING_EVIDENCE',
                       ledger_venues_without_geometry=sorted(ledger['by_venue'].keys() - directory),
                       geometry_venues_not_in_secondary_ledger=sorted(directory - ledger['by_venue'].keys())))
    report['evidence_sha256'] = digest(report)
    print(json.dumps(report, sort_keys=True, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
