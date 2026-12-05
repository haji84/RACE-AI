"""Fit a bounded surge preference to explicitly observed tactical opportunities."""

from collections import defaultdict

from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from . import checkpoint_annotations
from .model import JST


SCHEMA = 'GORICAL_REVIEWED_OPEN_SPACE_SURGE_V1'
# Each packet independently reviews the first eligible opportunity between
# BELL and FINAL_HOME: behind the front, away from close contest, no follow.
# An unobserved interval, a finish tactic, or a B mark cannot be a negative.
_REVIEWED_PACKET_DIGESTS = frozenset()
_PACKET_FIELDS = {'schema', 'reviewed_at', 'observations', 'evidence_sha256'}
_ROW_FIELDS = {'race_id', 'car', 'rider_id', 'observed_at', 'result_available_at', 'source_sha256',
               'observable', 'choice'}
_CHOICES = {'SURGE_STARTED': 1, 'SURGE_NOT_STARTED': 0}
_PRIOR_WEIGHT = 6
_MAX_SHIFT = .2


def _admit(row, priors, reviewed):
    if (type(row) is not dict or row.keys() != _ROW_FIELDS or row['observable'] is not True
            or type(row['choice']) is not str or row['choice'] not in _CHOICES):
        return None
    try:
        source = checked_sha(row['source_sha256'])
        if source not in checkpoint_annotations._APPROVED_VIDEO_DERIVATIVES:
            return None
        available, _, race_at, entrants, _, _, _, _, activity_day = priors[row['race_id']]
        car = row['car']
        if type(car) is not int or entrants[car]['rider_id'] != row['rider_id']:
            return None
        day = activity_day or (race_at.astimezone(JST).date() if race_at else None)
        observed = clock(row['observed_at'])
        if (day is None or observed.astimezone(JST).date() != day
                or not observed < available <= reviewed
                or (race_at is not None and observed <= race_at)
                or clock(row['result_available_at']) != available):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return (row['race_id'], car), (day, row['rider_id'], _CHOICES[row['choice']])


def fit_open_space_surge(card, history, packet, as_of):
    """Use a protected exact review and already-admitted strict result revisions."""
    if type(packet) is not dict or packet.keys() != _PACKET_FIELDS or packet['schema'] != SCHEMA:
        return {}, None
    pin = packet['evidence_sha256']
    if type(pin) is not str or pin not in _REVIEWED_PACKET_DIGESTS:
        return {}, None
    rows = packet['observations']
    if (type(rows) is not list or len(rows) > 4096
            or digest({key: value for key, value in packet.items() if key != 'evidence_sha256'}) != pin):
        return {}, None
    try:
        reviewed = clock(packet['reviewed_at'])
    except (TypeError, ValueError):
        return {}, None
    if reviewed >= as_of:
        return {}, None

    priors = {row[1]: row for row in history}
    admitted, conflicting = {}, set()
    for row in rows:
        observation = _admit(row, priors, reviewed)
        if observation is not None:
            key, fact = observation
            # Identical receipts can be repeated; conflicting facts cannot train.
            if admitted.setdefault(key, (row, fact))[0] != row:
                conflicting.add(key)
    training = [fact for key, (_, fact) in admitted.items() if key not in conflicting]
    starts = sum(choice for _, _, choice in training)
    if not 0 < starts < len(training):
        return {}, None
    base_rate = starts / len(training)
    by_rider = defaultdict(list)
    for day, rider, choice in training:
        by_rider[rider].append((day, choice))

    shifts = {}
    for car, entrant in card['cars'].items():
        exposure = by_rider[entrant['rider_id']]
        if len({day for day, _ in exposure}) < 2:
            continue
        residual = sum(choice for _, choice in exposure) - len(exposure) * base_rate
        shift = residual / (_PRIOR_WEIGHT + len(exposure))
        if shift:
            shifts[car] = max(-_MAX_SHIFT, min(_MAX_SHIFT, shift))
    return shifts, dict(
        review_packet_sha256=pin,
        admitted_opportunities=len(training),
        admitted_starts=starts,
    )
