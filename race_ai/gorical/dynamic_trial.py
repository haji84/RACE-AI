"""Optional late-lane clearance research, gated by an independent video review."""

import numpy as np

from research.chatgpt_dt_r1.policy import checked_sha, clock, digest


DYNAMIC_VERSION = 'gorical-dynamic-late-clearance-v1'
DYNAMIC_SCHEMA = 'RACE_AI_GORICAL_DYNAMIC_DISTRIBUTION_V1'
_REVIEW_SCHEMA = 'GORICAL_DYNAMIC_LATERAL_REVIEW_V1'
# Existing checkpoint leaders and official half laps do not measure lane/gap.
# Only exact protected-code review receipts for independently measured assets
# can enroll this arm. No qualifying receipt is currently admitted.
_APPROVED_REVIEW_DIGESTS = frozenset()
_REVIEW_FIELDS = {'schema', 'phase_window', 'measurement', 'approved_at', 'source_sha256',
                  'review_sha256', 'rights_sha256', 'measured_transitions'}
_PREVIEW_SECONDS = .20


def _approved_review(review, at):
    """Return the protected review digest only for complete pre-input evidence."""
    if type(review) is not dict or review.keys() != _REVIEW_FIELDS:
        return None
    try:
        if (review['schema'] != _REVIEW_SCHEMA or review['phase_window'] != 'AFTER_FINAL_BACK'
                or review['measurement'] != 'NATIVE_VIDEO_LANE_AND_LONGITUDINAL_GAP'
                or not clock(review['approved_at']) < at
                or type(review['measured_transitions']) is not int or not 1 <= review['measured_transitions'] <= 10_000):
            return None
        for field in ('source_sha256', 'review_sha256', 'rights_sha256'):
            checked_sha(review[field])
        binding = digest(review)
    except (TypeError, ValueError):
        return None
    return binding if binding in _APPROVED_REVIEW_DIGESTS else None


def closing_lane_conflict(gap, speed, lane, target_lane, *, clearance_m):
    """Find another current occupant of the target lane closing that gap."""
    relative_speed = speed[:, None, :] - speed[:, :, None]
    projected = gap + relative_speed * _PREVIEW_SECONDS
    # Signed future separation also catches a crossing inside the horizon.
    closing_into_clearance = (np.abs(gap) >= clearance_m) & (np.sign(gap) * projected < clearance_m)
    return np.any((target_lane[:, :, None] == lane[:, None, :]) & closing_into_clearance, axis=2)


def predict_dynamic_challenger(race, history, *, seed, config=None, review=None):
    """Return a private research forecast, falling back to the ordinary law."""
    from .model import predict

    return predict(race, history, seed=seed, config=config, _dynamic_review=review)
