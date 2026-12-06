"""Aggregate archived nationwide coverage without publishing race rows or rider identities."""

import argparse
from collections import Counter
from datetime import date
import gzip
from hashlib import file_digest
import json
from pathlib import Path
import re
import subprocess

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical.official import T15
from research.chatgpt_dt_r1.data import load_archives
from research.chatgpt_dt_r1.policy import clock, digest
from research.chatgpt_dt_r1.venues import VenueStore


FIRST, LAST = '2023-12-06', '2026-12-05'
WINDOW_DAYS = (date.fromisoformat(LAST) - date.fromisoformat(FIRST)).days + 1
_RESULTS = {'resolved', 'not_in_existing_model_archive', 'ended_cross_source', 'unobserved',
            'cancelled', 'result_held', 'result_pending'}
_MEN = {'S', 'A12', 'A3'}
_RACE = re.compile(r'\d{10}(?:0[1-9]|1[0-2])')


def _day_range(days):
    return dict(observed_days=len(days), first=min(days, default=None), last=max(days, default=None),
                window_days_without_rows=WINDOW_DAYS - len(days))


def ledger_inventory(path, expected_sha):
    with path.open('rb') as source:
        sha = file_digest(source, 'sha256').hexdigest()
    if sha != expected_sha:
        raise ValueError('WINTICKET_LEDGER_LINEAGE_MISMATCH')
    race_ids, days = set(), set()
    venues, states, counts = {}, Counter(), Counter({key: 0 for key in (
        'races', 'result_source_receipts', 'starts', 'starts_with_six_digit_registration')})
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
    return dict(source_sha256=sha, days=_day_range(days), counts=dict(counts), by_venue=venues,
                result_states=states, men_only=False, pre_cutoff_verified=False,
                official_registration_identity_reverified=False)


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
    args = parser.parse_args(argv)

    official_subset = official_inventory(Path.cwd(), args.archive_revision)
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
