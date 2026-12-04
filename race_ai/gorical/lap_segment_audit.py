"""Compare an archived, independently reproduced lap study with official clocks."""

from collections import Counter
import re

from race_ai import keirin_official_nationwide_records as records
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .final_lap_prospective import read_verified_lap_study
from .lap_segment_video import VIDEO_SEGMENTS, match_reviewed_laps, summarize_intervals
from .official import _half_lap_report
from .settlement import _baseline_timing_score, _bound_timing_result, _now, _official_finish, _official_lookups, _utc


PUBLIC_SCHEMA = 'GORICAL_PROSPECTIVE_LAP_SEGMENT_AUDIT_PUBLIC_V1'


def evaluate_lap_segments(attestation, cases, lookup, timing_lookup, *, index_commit, at,
                          pending_revisions=None, approved_video_lookup=None):
    at = _utc(at)
    if not cases or clock(attestation['readback_completed_at']) > at:
        raise ValueError('GORICAL_LAP_SEGMENT_AUDIT_STUDY_CLOCK')

    counts, holds = Counter(), Counter()
    expected = {segment: sum(len(case[segment] or {}) for case in cases)
                for segment in ('early', 'late', 'final')}
    bindings, pairs = [], []
    video_reviews, video_races = [], Counter()
    video_pairs = {segment: [] for segment in VIDEO_SEGMENTS}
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
        truth, result, original = admitted
        if approved_video_lookup is not None:
            try:
                review = approved_video_lookup(original, result)
                if review is not None:
                    review_sha, scored = match_reviewed_laps(review, original, result, case, at)
                    binding['video_review_sha256'] = review_sha
                    video_reviews.append((binding['origin_sha256'], review_sha))
                    video_races.update(scored.keys())
                    for segment, readings in scored.items():
                        video_pairs[segment].extend(readings)
            except (AttributeError, KeyError, OSError, TypeError, ValueError):
                holds['independent_video_review_held'] += 1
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
        for segment in VIDEO_SEGMENTS
    }
    public['segments']['late'] = dict(forecast_rider_starts=expected['late'],
                                      paired_rider_starts=len(pairs), state=state)
    metrics = _half_lap_report(dict(observed_rider_starts=len(pairs), observed_races=counts['timed']),
                               pairs if state == 'SCORED_OFFICIAL_LATE_SEGMENT' else ())
    exact = dict(official_late=metrics)
    if video_reviews:
        public['video_review_set_sha256'] = digest(sorted(video_reviews))
        video_metrics = {}
        for segment, readings in video_pairs.items():
            if not readings:
                continue
            complete = len(cases) >= 2 and video_races[segment] == len(cases)
            public['segments'][segment].update(
                paired_rider_starts=len(readings), paired_races=video_races[segment],
                state='SCORED_INDEPENDENT_VIDEO_SEGMENT' if complete else 'HOLD_INDEPENDENT_MEASUREMENT_COVERAGE')
            video_metrics[segment] = summarize_intervals(readings if complete else ())
        if video_metrics:
            exact['independent_video'] = video_metrics
    return public, exact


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

    def approved_video(original, result):
        from . import komatsushima_video, lap_video_approvals

        if (result['race_id'] == komatsushima_video.RACE
                and original['evidence_sha256'] == komatsushima_video.ORIGINAL_SHA
                and result['result_revision_evidence_sha256'] == komatsushima_video.RESULT_SHA):
            evidence = komatsushima_video.read_approved_lap_review(repo, index_commit, private_pem, original, result, at)
            if evidence is not None:
                return evidence[0]
        return lap_video_approvals.read_approved_lap_review(repo, index_commit, private_pem, original, result, at)

    public, metrics = evaluate_lap_segments(
        attestation, cases, paired_lookup, timing_lookup, index_commit=index_commit, at=at,
        pending_revisions=pending, approved_video_lookup=approved_video)
    if as_of is not None:
        public.update(as_of=at.isoformat(), result_set_sha256=expected_result_set_sha256)
    return public, metrics
