"""Compare an archived, independently reproduced lap study with official clocks."""

from collections import Counter
import re

from race_ai import keirin_official_nationwide_records as records
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .final_lap_prospective import read_verified_lap_study
from .official import _half_lap_report
from .settlement import _baseline_timing_score, _bound_timing_result, _now, _official_finish, _official_lookups, _utc


PUBLIC_SCHEMA = 'GORICAL_PROSPECTIVE_LAP_SEGMENT_AUDIT_PUBLIC_V1'


def evaluate_lap_segments(attestation, cases, lookup, timing_lookup, *, index_commit, at, pending_revisions=None):
    at = _utc(at)
    if not cases or clock(attestation['readback_completed_at']) > at:
        raise ValueError('GORICAL_LAP_SEGMENT_AUDIT_STUDY_CLOCK')

    counts, holds = Counter(), Counter()
    expected = {segment: sum(len(case[segment] or {}) for case in cases)
                for segment in ('early', 'late', 'final')}
    bindings, pairs = [], []
    pending_revisions = pending_revisions or {}
    for case in cases:
        payload = case['payload']
        binding = dict(origin_sha256=checked_sha(case['origin']['evidence_sha256']),
                       forecast_sha256=checked_sha(payload['forecast_sha256']))
        bindings.append(binding)
        pending = pending_revisions.get(payload['race_id'])
        if pending:
            binding['pending_result_revisions'] = pending
            counts['indexed'] += 1
            holds['official_result_clock_pending'] += 1
            continue
        reason, indexed, revision, admitted = _official_finish(payload, lookup, at)
        binding.update(indexed_result_revisions=indexed, official_revision=revision)
        counts['indexed'] += bool(indexed)
        if admitted is None:
            holds[reason] += 1
            continue
        counts['authenticated'] += 1
        truth, result, _ = admitted
        if set(case['late']) != {str(car) for car in truth['finish']}:
            holds['official_timing_field_mismatch'] += 1
            continue
        late, hold = _baseline_timing_score(case['late'], result,
            lambda: _bound_timing_result(payload, result, truth, at, timing_lookup))
        if not late:
            holds[hold or 'missing_official_rider_times'] += 1
            continue
        counts['timed'] += 1
        pairs.extend(late)
        binding['timing_result_source_sha256'] = checked_sha(result['result_source_sha256'])

    if holds['official_result_clock_pending']:
        state = 'AWAITING_OFFICIAL_RESULT_CLOCK'
    elif counts['indexed'] < len(cases):
        state = 'AWAITING_OFFICIAL_RESULTS'
    elif len(cases) < 2 or counts['timed'] != len(cases):
        state = 'HOLD_OFFICIAL_TIMING_COVERAGE'
    else:
        state = 'SCORED_OFFICIAL_LATE_SEGMENT'

    study_sha = checked_sha(attestation['evidence_sha256'])
    public = dict(schema=PUBLIC_SCHEMA, state=state, day=attestation['selection']['day_jst'],
                  archive_commit=index_commit, study_run_id=attestation['run']['run_id'],
                  study_attempt=attestation['run']['attempt'], study_evidence_sha256=study_sha,
                  binding_sha256=digest(dict(study=study_sha, index=index_commit,
                                             cases=sorted(bindings, key=lambda row: row['origin_sha256']))),
                  registered_races=len(cases), official_results_indexed=counts['indexed'],
                  official_results_authenticated=counts['authenticated'], races_with_official_late=counts['timed'],
                  holds=dict(sorted(holds.items())))
    public['segments'] = {
        segment: dict(forecast_rider_starts=expected[segment], paired_rider_starts=0,
                      state='HOLD_NO_INDEPENDENT_MEASUREMENT' if expected[segment] else 'HOLD_NO_ATTESTED_FORECAST')
        for segment in ('early', 'final')
    }
    public['segments']['late'] = dict(forecast_rider_starts=expected['late'],
                                      paired_rider_starts=len(pairs), state=state)
    metrics = _half_lap_report(dict(observed_rider_starts=len(pairs), observed_races=counts['timed']),
                               pairs if state == 'SCORED_OFFICIAL_LATE_SEGMENT' else ())
    return public, dict(official_late=metrics)


def run_lap_segment_audit(repo, day, index_commit, study_ref, private_pem, *, now=_now, as_of=None,
                          expected_result_set_sha256=None):
    """Use the same pinned official index for the study and post-race observations."""
    selected = re.fullmatch(r'([1-9][0-9]{0,16}):([1-9][0-9]{0,8})', study_ref)
    if not selected or not private_pem:
        raise ValueError('GORICAL_LAP_SEGMENT_AUDIT_STUDY_REF')
    run_id, attempt = selected.groups()
    at = _utc(now())
    if (as_of is None) != (expected_result_set_sha256 is None):
        raise ValueError('GORICAL_LAP_SEGMENT_AUDIT_INCOMPLETE_REQUEST')
    if as_of is not None:
        checked_sha(expected_result_set_sha256)
        requested_at = clock(as_of)
        if requested_at > at:
            raise ValueError('GORICAL_LAP_SEGMENT_AUDIT_REQUEST_CLOCK')
        at = requested_at
    attestation, cases = read_verified_lap_study(repo, day, index_commit, run_id, int(attempt), private_pem)
    store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
    if store.head != index_commit:
        raise ValueError('GORICAL_LAP_SEGMENT_AUDIT_RESULT_INDEX')
    if as_of is not None:
        from .lap_segment_registration import check_registered_study, lap_result_set_sha256

        check_registered_study(day, study_ref, attestation, cases)
        if lap_result_set_sha256(store.index, day, at) != expected_result_set_sha256:
            raise ValueError('GORICAL_LAP_SEGMENT_AUDIT_RESULT_SET')
    races = {case['payload']['race_id'] for case in cases}
    pending = {race: [checked_sha(row['evidence_sha256']) for row in store.index['results'].get(race, ())
                      if clock(row['observed_at']) >= at] for race in races}
    _, timing_lookup, paired_lookup = _official_lookups(store, private_pem, at)
    public, metrics = evaluate_lap_segments(attestation, cases, paired_lookup, timing_lookup, index_commit=index_commit,
                                            at=at, pending_revisions=pending)
    if as_of is not None:
        public.update(as_of=at.isoformat(), result_set_sha256=expected_result_set_sha256)
    return public, metrics
