"""Match approved direct video intervals to one authenticated race revision."""

from collections import Counter
from statistics import mean

from research.chatgpt_dt_r1.policy import checked_sha, clock, digest


VIDEO_SEGMENTS = ('early', 'final')


def score_interval(interval, prediction):
    lo, hi = interval
    estimate, p10, p90 = (prediction[key] for key in ('mean_seconds', 'p10_seconds', 'p90_seconds'))
    if p90 < lo or hi < p10:
        relation = 'DISJOINT'
    elif p10 <= lo and hi <= p90:
        relation = 'CONTAINS_OBSERVED_INTERVAL'
    else:
        relation = 'PARTIAL_OVERLAP'
    return dict(observed_interval_seconds=list(interval), predicted=dict(prediction),
                absolute_mean_error_bounds_seconds=[max(0.0, lo-estimate, estimate-hi),
                                                    max(abs(estimate-lo), abs(estimate-hi))],
                signed_mean_error_bounds_seconds=[estimate-hi, estimate-lo], predictive_80pct_relation=relation)


def match_reviewed_laps(review, original, result, forecasts, at):
    """Use only direct intervals from a trusted reader, with the result and clock held fixed."""
    if (review['race_id'] != result['race_id'] or review['day_jst'] != result['day']
            or clock(review['cutoff_at']) != clock(result['cutoff_at'])
            or checked_sha(review['original_evidence_sha256']) != original['evidence_sha256']
            or review['original_evidence_sha256'] != result['source_original_evidence_sha256']
            or checked_sha(review['result_revision_sha256']) != result['result_revision_evidence_sha256']
            or not clock(result['cutoff_at']) < clock(result['result_at']) <= clock(review['available_at']) <= at):
        raise ValueError('GORICAL_VIDEO_LAP_REVIEW_BINDING')
    checked_sha(review['video_evidence_sha256'])

    roster = {str(row['car']): row['official_registration_id'] for row in result['riders']}
    finishers = {str(row['car']) for row in result['result_rows'] if row['status'] == 'FINISHED'}
    intervals = review['intervals']
    if (not intervals or not intervals.keys() <= set(VIDEO_SEGMENTS)
            or len(roster) != len(result['riders']) or len(set(roster.values())) != len(roster)):
        raise ValueError('GORICAL_VIDEO_LAP_REVIEW_SEGMENTS')
    scored = {}
    for name, riders in intervals.items():
        if not riders or not riders.keys() <= finishers or not riders.keys() <= roster.keys():
            raise ValueError('GORICAL_VIDEO_LAP_REVIEW_RIDERS')
        prediction = forecasts.get(name) or {}
        for car, (registration, (lo, hi)) in riders.items():
            if (not isinstance(registration, str) or registration != roster[car]
                    or any(type(value) not in (int, float) for value in (lo, hi)) or not 0 < lo <= hi <= 180):
                raise ValueError('GORICAL_VIDEO_LAP_REVIEW_INTERVAL')
            if car in prediction:
                scored.setdefault(name, []).append(score_interval((lo, hi), prediction[car]))
    return digest(review), scored


def summarize_intervals(scores):
    """Summarize interval errors without substituting the bracket midpoint for the clock."""
    if not scores:
        return dict(mae_bounds_seconds=None, predictive_80pct_relations={})
    lower, upper = zip(*(row['absolute_mean_error_bounds_seconds'] for row in scores), strict=True)
    relations = Counter(row['predictive_80pct_relation'] for row in scores)
    return dict(mae_bounds_seconds=[mean(lower), mean(upper)],
                predictive_80pct_relations=dict(sorted(relations.items())))
