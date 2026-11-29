"""Summarize an already failed exact replay without disclosing forecast data."""

from math import isfinite

from .policy import digest

MARKETS = {'exactas': 2, 'trifectas': 3}
DISTRIBUTIONS = {*MARKETS, 'riders'}
RIDER_PROBABILITIES = ('win_probability', 'top2_probability', 'top3_probability', 'expected_rank')


def classify_control_difference(saved, replayed):
    """Check whether only the market digest changed in a retained no-history control."""
    if isinstance(saved, dict) and isinstance(replayed, dict):
        original_hash = saved.get('markets_sha256')
        replay_hash = replayed.get('markets_sha256')
        if (isinstance(original_hash, str) and isinstance(replay_hash, str) and original_hash != replay_hash
                and digest(dict(saved, markets_sha256=replay_hash)) == digest(replayed)):
            return 'NO_HISTORY_CONTROL_MARKET_HASH_ONLY_CHANGED'
    return 'NO_HISTORY_CONTROL_CHANGED'


def _market(distribution, width):
    if not isinstance(distribution, list) or not distribution:
        raise ValueError('invalid market')
    order, values = [], []
    for ticket in distribution:
        if ticket.keys() != {'cars', 'probability'}:
            raise ValueError('invalid ticket')
        cars = tuple(ticket['cars'])
        if len(cars) != width or any(type(car) is not int for car in cars):
            raise ValueError('invalid cars')
        order.append(cars)
        values.append(ticket['probability'])
    if len(order) != len(set(order)):
        raise ValueError('duplicate ticket')
    return order, values


def _riders(riders):
    if not isinstance(riders, list):
        raise ValueError('invalid riders')
    shape, values = [], []
    for rider in riders:
        if rider.keys() != {'car', 'rank_probabilities', *RIDER_PROBABILITIES}:
            raise ValueError('invalid rider')
        ranks = rider['rank_probabilities']
        if type(rider['car']) is not int or not isinstance(ranks, list):
            raise ValueError('invalid rider distribution')
        shape.append((rider['car'], len(ranks)))
        values.extend(ranks)
        values.extend(rider[field] for field in RIDER_PROBABILITIES)
    return shape, values


def classify_difference(saved, replayed):
    """Return one static category after a digest mismatch, for aggregate counts only."""
    malformed = 'DISTRIBUTION_STRUCTURE_CHANGED'
    try:
        if ('riders' in saved) != ('riders' in replayed):
            return malformed
        saved_shape, saved_values = _riders(saved.get('riders', []))
        replayed_shape, replayed_values = _riders(replayed.get('riders', []))
        if saved_shape != replayed_shape:
            return malformed
        changes = set()
        for name, width in MARKETS.items():
            original, original_values = _market(saved[name], width)
            replay, replay_values = _market(replayed[name], width)
            if set(original) != set(replay):
                changes.add('MARKET_SUPPORT_CHANGED')
            elif original[0] != replay[0]:
                changes.add('FIRST_PICK_CHANGED')
            elif original != replay:
                changes.add('MARKET_ORDER_CHANGED')
            saved_values.extend(original_values)
            replayed_values.extend(replay_values)
        if any(type(value) not in (float, int) or not isfinite(value)
               for value in (*saved_values, *replayed_values)):
            return malformed
        if digest({key: value for key, value in saved.items() if key not in DISTRIBUTIONS}) != digest(
                {key: value for key, value in replayed.items() if key not in DISTRIBUTIONS}):
            return 'FORECAST_METADATA_CHANGED'
        for reason in ('MARKET_SUPPORT_CHANGED', 'FIRST_PICK_CHANGED', 'MARKET_ORDER_CHANGED'):
            if reason in changes:
                return reason
        if any(abs(left - right) > 1e-12 for left, right in zip(saved_values, replayed_values, strict=True)):
            return 'DISTRIBUTION_VALUES_CHANGED'
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return malformed
    return 'SMALL_NUMERIC_DIFFERENCE'
