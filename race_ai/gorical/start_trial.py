"""Learn initial placement from reviewed complete orders, excluding pacer S marks."""

from collections import defaultdict
from math import exp, fsum, log
import re

from .model import JST

_PRIOR_WEIGHT = 4
_GAIN = 2.0
_MIN_REVIEW_DAYS = 2
_SHA = re.compile('[a-f0-9]{64}')


def reviewed_initial_order(raw, entrants, initial):
    """Read the reviewed order only from the caller's admitted video projection."""
    if not initial or initial[2] != 'reviewed_video' or not isinstance(raw, dict):
        return None
    order, review = raw.get('order'), raw.get('review_sha256')
    if (not isinstance(order, (tuple, list)) or len(order) != len(entrants)
            or any(type(car) is not int for car in order) or set(order) != entrants.keys()
            or order[0] != initial[0] or type(review) is not str or not _SHA.fullmatch(review)):
        return None
    return tuple(order), initial[1], initial[3], review


def fit_reviewed_start(card, admissions, orders, as_of, config):
    """Fit centered opening-rank effects with shrinkage across reviewed race days."""
    by_rider = defaultdict(list)
    candidate_heads = {line[0] for lines, _ in card['line_hypotheses'] if len(lines) > 1 for line in lines}
    target = {card['cars'][car]['rider_id']: car for car in candidate_heads}
    forecast_day = as_of.astimezone(JST).date()
    used = []
    for available, race_id, race_at, entrants, _, _, _, _, activity_day in admissions:
        if race_id not in orders:
            continue
        day = activity_day or (race_at.astimezone(JST).date() if race_at else None)
        if day is None or not 0 < (forecast_day - day).days <= config.baseline_days:
            continue
        order, confidence, review_at, review_sha = orders[race_id]
        weight = confidence * exp(-log(2) * (forecast_day - day).days / config.recency_days)
        matched = False
        for rank, car in enumerate(order):
            rider = entrants[car]['rider_id']
            if rider in target:
                matched = True
                by_rider[rider].append((day, .5 - rank / (len(order) - 1), weight))
        if matched:
            used.append((race_id, available.isoformat(), review_at, review_sha, order, confidence))

    offsets = {}
    for rider, observations in by_rider.items():
        if len({day for day, _, _ in observations}) >= _MIN_REVIEW_DAYS:
            offsets[target[rider]] = _GAIN * fsum(value * weight for _, value, weight in observations) / (
                _PRIOR_WEIGHT + fsum(weight for _, _, weight in observations))
    return offsets, used
