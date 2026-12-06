"""Audit registered men's venue support using retained official results only."""

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
from subprocess import SubprocessError
import sys

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_rider_history as history
from race_ai import keirin_official_sp_receipt as receipt
from research.chatgpt_dt_r1.data import _class
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import clock, digest

from .official import T15, official_model_history_record
from .venue_affinity_split import FIT_FREEZE, _training_index


SCHEMA = 'GORICAL_RETAINED_MENS_RIDER_VENUE_AUDIT_V1'
FIT_HISTORY_SCHEMA = 'GORICAL_RETAINED_VENUE_FIT_HISTORY_V1'
ARCHIVE_PIN = 'feeab95d4117fff743c6ecce6dbd569dcec6e6b4'
SOURCE_PROJECTION_PIN = 'bb07a75eb94d3076a30aa3ddabfb84973d5b23c6'
SOURCE_INPUTS_SHA256 = '95f02da881d5abacbd911be47de91b600b4b754fbbf34a10f7c5269d10a15bb1'
DAYS = tuple((date(2026, 11, 23) + timedelta(days=offset)).isoformat() for offset in range(13))
EXPECTED_RACES = 496
EXPECTED_FINISHES = 3469
FIT_HISTORY_DAYS = ('2026-11-21', '2026-11-22')
FIT_HISTORY_MANIFEST_SHA256 = '6bff05ab717247c40eb4786c399217e6e3d73453270513e70ad11f3d0cb84edc'
CLASSES = {'S': 'S', 'A1_A2': 'A12', 'CHALLENGE': 'A3', 'GIRLS': 'L1'}
MENS_CLASSES = frozenset({'S', 'A12', 'A3'})
CASE_ERRORS = (KeyError, ValueError, TypeError, OSError, OverflowError)


def _prefetch(store):
    folder = f'{records.ROOT}/{store.day}'
    paths = set()
    for race_id, revisions in store.index['results'].items():
        for meta in (store.index['originals'][race_id], *revisions):
            paths.add(f"{folder}/{meta['evidence_sha256']}.sealed.json")
        paths.update(archive._refs(race_id))
        paths.update(archive._form_refs(race_id))
    archive.prefetch_pinned_blobs(store.repo, store.head, paths, (folder, f'{archive.ROOT}/{store.day}'))


def _card_class(store, original_meta, finishes, private_pem):
    # Official history replay has already reparsed and authenticated this exact card.
    payload = store.read(original_meta, private_pem)
    args = payload['baseline_arguments']['card_arguments']
    snapshot = payload['snapshot']
    if (snapshot['race_id'] != original_meta['race_id']
            or clock(snapshot['published_cutoff_at']) != clock(original_meta['cutoff_at'])
            or snapshot['cutoff_source']['bytes_sha256'] != args['detail_sha256']):
        raise ValueError('GORICAL_RETAINED_MENS_VENUE_CLASS_BINDING')
    # Use the same published-card grade normalization as the native model input.
    embedded = receipt._embedded(receipt._body(args['detail_raw'], args['detail_sha256']))
    source = embedded['SJ0315']['sensyuTypeInfo']
    starters = {int(row['syaban']): row['sensyuRegistNo'] for row in source}
    grades = {int(row['syaban']): receipt._norm(row['kyuhan']).replace('級', '').removesuffix('班') for row in source}
    race_class = _class([{'rider_class': grade} for grade in grades.values()])
    if (len(grades) != len(source) or starters != {car: registration for car, (registration, _, _) in finishes.items()}
            or race_class != CLASSES.get(snapshot['competition'])):
        raise ValueError('GORICAL_RETAINED_MENS_VENUE_CLASS_UNVERIFIED')
    return race_class


def run_audit(repo, pin, private_pem, *, now):
    if pin != ARCHIVE_PIN or not private_pem or clock(now.isoformat()).date() <= date.fromisoformat(DAYS[-1]):
        raise ValueError('GORICAL_RETAINED_MENS_VENUE_FIXED_SCOPE_REQUIRED')
    # RecordStore checks that each supplied index is in the protected official archive.
    stores = [records.RecordStore(repo, day, index_commit=pin, reuse_owner_key=True) for day in DAYS]
    inputs = {store.day: history.archive_signature(store) for store in stores}
    if digest(inputs) != SOURCE_INPUTS_SHA256:
        raise ValueError('GORICAL_RETAINED_MENS_VENUE_SOURCE_SIGNATURE_CHANGED')
    if sum(len(store.index['results']) for store in stores) != EXPECTED_RACES:
        raise ValueError('GORICAL_RETAINED_MENS_VENUE_INDEX_COUNT_CHANGED')

    counts = Counter(authenticated_results=0,
                     authenticated_numeric_finishes=0, result_held_races=0, class_held_races=0,
                     womens_excluded_races=0, mens_races=0, mens_numeric_finishes=0)
    by_day, by_class, by_venue = {}, defaultdict(Counter), defaultdict(Counter)
    registration_venues = set()
    for store in stores:
        _prefetch(store)
        originals, results = store.index['originals'], store.index['results']
        daily = Counter(indexed_originals=len(originals), indexed_results=len(results),
                        indexed_result_versions=sum(map(len, results.values())),
                        indexed_originals_without_result=len(originals) - len(results))
        for race_id, revisions in results.items():
            original = originals[race_id]
            try:
                finishes = history._latest_finishes(store, original, revisions, private_pem, now)
            except CASE_ERRORS:
                daily['result_held_races'] += 1
                continue
            numeric = {registration for registration, _, place in finishes.values() if place is not None}
            daily.update(authenticated_results=1, authenticated_numeric_finishes=len(numeric))
            try:
                race_class = _card_class(store, original, finishes, private_pem)
            except CASE_ERRORS:
                daily['class_held_races'] += 1
                continue
            if race_class not in MENS_CLASSES:
                daily['womens_excluded_races' if race_class == 'L1' else 'class_held_races'] += 1
                continue
            venue = race_id[8:10]
            daily.update(mens_races=1, mens_numeric_finishes=len(numeric))
            by_class[race_class].update(races=1, numeric_finishes=len(numeric))
            by_venue[venue].update(races=1, numeric_finishes=len(numeric))
            registration_venues.update((registration, venue) for registration in numeric)
        counts.update(daily)
        by_day[store.day] = dict(daily)

    for _, venue in registration_venues:
        by_venue[venue]['unique_registered_riders'] += 1
    counts.update(unique_mens_registrations=len({rider for rider, _ in registration_venues}),
                  unique_mens_registration_venue_pairs=len(registration_venues))
    matches_projection = counts['authenticated_numeric_finishes'] == EXPECTED_FINISHES
    held = not matches_projection or counts['result_held_races'] or counts['class_held_races']
    report = dict(schema=SCHEMA, scope='RETAINED_RETROSPECTIVE_RESULTS_ONLY', archive_commit=pin,
                  reference_projection_commit=SOURCE_PROJECTION_PIN, first_day=DAYS[0], last_day=DAYS[-1],
                  source_day_inputs_sha256=SOURCE_INPUTS_SHA256, source_expected_numeric_finishes=EXPECTED_FINISHES,
                  numeric_finish_count_matches_archive_projection=matches_projection,
                  state='AUDITED_RETAINED_SCOPE_WITH_HOLDS' if held else 'AUDITED_RETAINED_SCOPE',
                  counts=dict(counts), by_day=by_day, by_class=dict(by_class), by_venue=dict(by_venue),
                  provider_requests=0, pre_cutoff_model_validation=False, model_changed=False)
    return dict(report, evidence_sha256=digest(report))


def _fit_case(reader, store, original, revisions, private_pem):
    try:
        row = reader._latest(store, original, revisions, FIT_FREEZE)
        latest = revisions[-1]
        if (row is None or clock(row['result_at']) != clock(latest['observed_at'])
                or row['result_revision_evidence_sha256'] != latest['evidence_sha256']):
            return 'result_held_races', None
        if clock(row['source_verified_at']) > clock(original['cutoff_at']) - T15:
            return 't15_held_races', None
        ids = {rider['car']: rider['official_registration_id'] for rider in row['riders']}
        finishes = {finish['car']: (ids[finish['car']], finish['status'], finish['rank'])
                    for finish in row['result_rows']}
    except (archive.GitCipherArchiveError, OSError):
        raise
    except (KeyError, TypeError, ValueError, OverflowError):
        return 'result_held_races', None
    try:
        race_class = _card_class(store, original, finishes, private_pem)
    except (archive.GitCipherArchiveError, OSError):
        raise
    except (KeyError, TypeError, ValueError, OverflowError):
        return 'class_held_races', None
    if race_class not in MENS_CLASSES:
        return 'womens_excluded_races' if race_class == 'L1' else 'class_held_races', None
    numeric = {registration for registration, _, rank in finishes.values() if type(rank) is int}
    projected = official_model_history_record(dict(row, race_class=race_class), FIT_FREEZE.isoformat())
    return 'mens_races', (race_class, numeric, row['source_attestation_sha256'], latest['evidence_sha256'], projected)


def _qualified_fit_history(repo, pin, private_pem, *, now):
    """Qualify the two earlier official days using the frozen study's availability rules."""
    if pin != ARCHIVE_PIN or not private_pem or clock(now.isoformat()) < FIT_FREEZE:
        raise ValueError('GORICAL_RETAINED_MENS_VENUE_FIT_SCOPE')
    stores = [records.RecordStore(repo, day, index_commit=pin, reuse_owner_key=True) for day in FIT_HISTORY_DAYS]
    training = {store.day: _training_index(store.index) for store in stores}
    manifest = {day: [[race_id, index['originals'][race_id]['evidence_sha256'],
                       [revision['evidence_sha256'] for revision in revisions]]
                      for race_id, revisions in index['results'].items()] for day, index in training.items()}
    if digest(manifest) != FIT_HISTORY_MANIFEST_SHA256:
        raise ValueError('GORICAL_RETAINED_MENS_VENUE_FIT_MANIFEST')

    reader = OfficialHistory(stores[0], private_pem, include_back=True)
    priors = [(store, training[store.day]['originals'][race_id], revisions)
              for store in stores for race_id, revisions in training[store.day]['results'].items()]
    reader._prefetch(priors, FIT_FREEZE)
    by_day = {day: Counter(index_candidates=len(manifest[day]), mens_races=0, mens_numeric_finishes=0,
                           result_held_races=0, t15_held_races=0, class_held_races=0, womens_excluded_races=0,
                           strict_fit_races=0, strict_fit_numeric_finishes=0, strict_history_held_races=0)
              for day in FIT_HISTORY_DAYS}
    by_class, registration_venues, strict_registration_venues, admitted = defaultdict(Counter), set(), set(), []
    qualified = []
    for store, original, revisions in priors:
        status, fit = _fit_case(reader, store, original, revisions, private_pem)
        daily = by_day[store.day]
        daily[status] += 1
        if fit is None:
            continue
        race_class, numeric, source_sha, result_sha, projected = fit
        race_id = original['race_id']
        daily['mens_numeric_finishes'] += len(numeric)
        by_class[race_class].update(races=1, numeric_finishes=len(numeric))
        registration_venues.update((registration, race_id[8:10]) for registration in numeric)
        if projected is None:
            daily['strict_history_held_races'] += 1
            continue
        daily.update(strict_fit_races=1, strict_fit_numeric_finishes=len(numeric))
        by_class[race_class]['strict_fit_races'] += 1
        strict_registration_venues.update((registration, race_id[8:10]) for registration in numeric)
        admitted.append([race_id, original['evidence_sha256'], source_sha, result_sha, race_class, digest(projected)])
        qualified.append(projected)

    counts = Counter()
    for daily in by_day.values():
        counts.update(daily)
    counts.update(unique_mens_registrations=len({rider for rider, _ in registration_venues}),
                  unique_mens_venues=len({venue for _, venue in registration_venues}),
                  unique_mens_registration_venue_pairs=len(registration_venues),
                  unique_strict_registrations=len({rider for rider, _ in strict_registration_venues}),
                  unique_strict_registration_venue_pairs=len(strict_registration_venues))
    report = dict(schema=FIT_HISTORY_SCHEMA, scope='FROZEN_OFFICIAL_T15_TRAINING_ONLY', archive_commit=pin,
                  history_days=list(FIT_HISTORY_DAYS), fit_freeze=FIT_FREEZE.isoformat(),
                  candidate_manifest_sha256=FIT_HISTORY_MANIFEST_SHA256,
                  admitted_training_sha256=digest(admitted), counts=dict(counts),
                  by_day=dict((day, dict(values)) for day, values in by_day.items()), by_class=dict(by_class),
                  provider_requests=0, evaluation_performed=False, model_changed=False)
    return dict(report, evidence_sha256=digest(report)), qualified


def run_fit_history_audit(repo, pin, private_pem, *, now):
    report, _ = _qualified_fit_history(repo, pin, private_pem, now=now)
    return report


def main(argv=None):
    from scripts.keirin_gorical import _require_protected_replay

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--index-commit', required=True)
    parser.add_argument('--fit-history', action='store_true')
    args = parser.parse_args(argv)
    try:
        _require_protected_replay(args.repo, 'official-replay', '.github/workflows/keirin-gorical-research.yml',
                                  'GORICAL_RETAINED_MENS_VENUE')
        if args.index_commit != ARCHIVE_PIN:
            raise ValueError('GORICAL_RETAINED_MENS_VENUE_FIXED_SCOPE_REQUIRED')
        audit = run_fit_history_audit if args.fit_history else run_audit
        report = audit(args.repo, args.index_commit, os.environ['RACE_AI_KEIRIN_PRIVATE_RSA_PEM'].encode(),
                       now=datetime.now(timezone.utc))
    except (*CASE_ERRORS, SubprocessError):
        print('GORICAL_RETAINED_MENS_VENUE_RUNTIME_OR_ARCHIVE_HELD', file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
