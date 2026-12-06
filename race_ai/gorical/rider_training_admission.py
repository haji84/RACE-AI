"""Reauthenticate the archived identity-alignment cohort for rider research."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import check_race_day, checked_sha, clock, digest
from scripts.keirin_gorical_nationwide_inventory import official_starter_projections

from .official import T15, official_model_history_record, official_race


SCHEMA = 'GORICAL_OFFICIAL_RIDER_TRAINING_ADMISSION_V1'
_SCOPE_SCHEMA = 'GORICAL_RIDER_TRAINING_ADMISSION_SCOPE_V1'
_EVIDENCE = 'docs/evidence/gorical-611/'
_SCOPE_FILE = _EVIDENCE + 'rider-training-admission-scope-20261206.json'
_IDENTITY_FILE = _EVIDENCE + 'official-rider-alignment-20261206.json'
_TICK = timedelta(microseconds=1)


def _select(index, day_scope):
    excluded = day_scope['excluded_race_id_sha256']
    if excluded != sorted({checked_sha(value) for value in excluded}):
        raise ValueError('GORICAL_RIDER_ADMISSION_EXCLUSION_SCOPE')
    originals, results = index['originals'], index['results']
    eligible = {digest(rid): rid for rid in sorted(originals.keys() & results.keys()) if results[rid]}
    if not set(excluded) <= eligible.keys():
        raise ValueError('GORICAL_RIDER_ADMISSION_EXCLUSION_NOT_INDEXED')
    selected = sorted(rid for key, rid in eligible.items() if key not in excluded)
    bindings = [[rid, originals[rid]['evidence_sha256'], [row['evidence_sha256'] for row in results[rid]]]
                for rid in selected]
    if len(selected) != day_scope['selected_count'] or digest(bindings) != day_scope['selection_sha256']:
        raise ValueError('GORICAL_RIDER_ADMISSION_EXACT_SCOPE')
    return selected


def _verified_revision_changes(reader, store, meta, versions):
    changed = False
    for previous, amended in zip(versions, versions[1:]):
        boundary = clock(amended['observed_at'])
        before = reader._latest(store, meta, versions, boundary - _TICK)
        after = reader._latest(store, meta, versions, boundary)
        if not before or not after or (
            before['result_revision_evidence_sha256'], after['result_revision_evidence_sha256']
        ) != (previous['evidence_sha256'], amended['evidence_sha256']):
            raise ValueError('GORICAL_RIDER_ADMISSION_RESULT_REVISION_CLOCK')
        changed |= before['result_rows'] != after['result_rows']
    return changed


def _audit_day(store, selected, starters, day_scope, reader, as_of, *, retained_history=None):
    originals, results = store.index['originals'], store.index['results']
    counts = Counter(selected=len(selected), reference_clock_candidates=0, official_strict_finishes=0,
                     reference_clock_admitted=0, admitted_with_late_reference_clock=0, source_after_t15=0,
                     source_or_result_held=0, roster_binding_held=0, strict_history_held=0,
                     revision_races=0, verified_revision_races=0,
                     changed_finish_revision_races=0, admitted_rider_starts=0)
    bindings = []
    inputs = [(store, originals[rid], results[rid]) for rid in selected]
    reader._prefetch(inputs, as_of)
    for _, original, revisions in inputs:
        rid = original['race_id']
        cutoff = clock(original['cutoff_at'])
        check_race_day(store.day, original['cutoff_at'])
        t15 = cutoff - T15
        retained_at = clock(original['observed_at'])
        reference_clock_ok = max(retained_at, clock(starters[rid]['source_at'])) <= t15
        counts['reference_clock_candidates'] += reference_clock_ok
        counts['revision_races'] += len(revisions) > 1
        try:
            row = reader._latest(store, original, revisions, as_of)
            if not row or (row['race_id'], clock(row['cutoff_at']), row['source_original_evidence_sha256'],
                           row['result_revision_evidence_sha256']) != (
                               rid, cutoff, original['evidence_sha256'], revisions[-1]['evidence_sha256']):
                raise ValueError('GORICAL_RIDER_ADMISSION_ARCHIVED_CASE_BINDING')
            source_roster = {rider['number']: rider['registration'] for rider in starters[rid]['riders']}
            archive_roster = {rider['car']: rider['official_registration_id'] for rider in row['riders']}
            if source_roster != archive_roster:
                counts['roster_binding_held'] += 1
                continue
            if len(revisions) > 1:
                changed = _verified_revision_changes(reader, store, original, revisions)
                counts['verified_revision_races'] += 1
                counts['changed_finish_revision_races'] += changed
            history = official_model_history_record(row, as_of.isoformat())
            if history is None or row['race_class'] == 'L1':
                counts['strict_history_held'] += 1
                continue
            counts['official_strict_finishes'] += 1
            available, verified = clock(row['available_at']), clock(row['source_verified_at'])
            if available > verified:
                raise ValueError('GORICAL_RIDER_ADMISSION_SOURCE_CLOCK')
            if max(retained_at, verified) > t15:
                counts['source_after_t15'] += 1
                continue
            card = official_race(row, t15.isoformat())
            bindings.append([rid, checked_sha(row['source_attestation_sha256']),
                             row['result_revision_evidence_sha256'], digest(card), digest(history)])
            if retained_history is not None:
                retained_history.append(history)
            counts['reference_clock_admitted' if reference_clock_ok else 'admitted_with_late_reference_clock'] += 1
            counts['admitted_rider_starts'] += len(history['entrants'])
        except archive.GitCipherArchiveError:
            raise
        except (KeyError, TypeError, ValueError, OverflowError):
            counts['source_or_result_held'] += 1
    if counts['reference_clock_candidates'] != day_scope['reference_clock_candidates']:
        raise ValueError('GORICAL_RIDER_ADMISSION_REFERENCE_CLOCK_SCOPE')
    return dict(counts=dict(counts, admitted=len(bindings)), admitted_scope_sha256=digest(bindings))


def _registered_training_scope(repo, archive_commit):
    scope = json.loads((repo / _SCOPE_FILE).read_bytes())
    scope_sha = checked_sha(scope.pop('scope_sha256'))
    alignment = json.loads((repo / _IDENTITY_FILE).read_bytes())
    if (scope['schema'] != _SCOPE_SCHEMA or digest(scope) != scope_sha
            or scope['identity_alignment_sha256'] != alignment['evidence_sha256']
            or archive_commit != scope['archive_commit']):
        raise ValueError('GORICAL_RIDER_ADMISSION_SCOPE_REQUIRED')
    return scope, scope_sha


def _registered_training_day(repo, scope, day, private_pem, starters, lineage, *, retained_history=None):
    store = records.RecordStore(repo, day, index_commit=scope['archive_commit'], reuse_owner_key=True)
    day_scope = scope['days'][day]
    raw_index = archive.read_blob_bytes(store.repo, store.head, store.path, max_bytes=records.MAX_INDEX_BYTES)
    if (raw_index is None or sha256(raw_index).hexdigest() != day_scope['index_sha256']
            or lineage['snapshots'][day]['bytes_sha256'] != day_scope['starter_sha256']):
        raise ValueError('GORICAL_RIDER_ADMISSION_SOURCE_PINS')
    selected = _select(store.index, day_scope)
    as_of = max(clock(row['observed_at']) for rid in selected for row in store.index['results'][rid]) + _TICK
    if as_of > datetime.now(timezone.utc):
        raise ValueError('GORICAL_RIDER_ADMISSION_UNCLOSED_RESULTS')
    reader = OfficialHistory(store, private_pem)
    coverage = _audit_day(store, selected, starters, day_scope, reader, as_of, retained_history=retained_history)
    return coverage, as_of


def run_rider_training_admission(repo, day, archive_commit, private_pem):
    """Report exact aggregate, with the source and result rows kept in runner memory."""
    scope, scope_sha = _registered_training_scope(repo, archive_commit)
    if not private_pem or day not in scope['days']:
        raise ValueError('GORICAL_RIDER_ADMISSION_SCOPE_REQUIRED')
    records.fetch_partial_head(repo, with_ancestry=True)
    starters, lineage = official_starter_projections(repo, scope['starter_projection_commit'], [day])
    coverage, as_of = _registered_training_day(repo, scope, day, private_pem, starters, lineage)
    report = dict(schema=SCHEMA, day=day, archive_commit=archive_commit, scope_sha256=scope_sha,
                  selected_scope_sha256=scope['days'][day]['selection_sha256'], result_as_of=as_of.isoformat(),
                  trained_model=False, **coverage)
    return dict(report, evidence_sha256=digest(report))
