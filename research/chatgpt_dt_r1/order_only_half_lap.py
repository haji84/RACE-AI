"""Compare authenticated official histories that differ only in prior half-lap timing."""

import numpy as np

from . import order_only_future_candidate
from .features import FEATURE_NAMES
from .official_history import HALF_LAP_POLICY


TRIAL_SCHEMA = 'DT_R1_ORDER_ONLY_OFFICIAL_HALF_LAP_PAIR_V1'
HALF_LAP_COLUMNS = frozenset((
    'history_half_lap_mean', 'history_half_lap_log', 'history_half_lap_missing',
    'history_venue_half_lap_mean', 'history_venue_half_lap_log', 'history_venue_half_lap_missing',
))
HALF_LAP_UNCHANGED_COLUMNS = tuple(i for i, name in enumerate(FEATURE_NAMES) if name not in HALF_LAP_COLUMNS)
HALF_LAP_HOLD_REASONS = frozenset('ORDER_ONLY_REPLAY_' + reason for reason in (
    'HALF_LAP_HISTORY_CHANGED', 'HALF_LAP_CARD_CHANGED', 'HALF_LAP_FEATURES_CHANGED', 'HALF_LAP_UNVERIFIED',
))
_TRIAL_HOLD_REASONS = HALF_LAP_HOLD_REASONS | {
    'ORDER_ONLY_REPLAY_HALF_LAP_HISTORY_UNAVAILABLE',
    'ORDER_ONLY_REPLAY_HALF_LAP_DEADLINE_RESERVE',
    'ORDER_ONLY_REPLAY_HALF_LAP_UPLOAD_RESERVE',
}
_ASSESSMENT_FIELDS = {
    'forecast', 'features_changed', 'prior_timed_race_exposures', 'prior_timed_rider_finish_exposures',
}


class HalfLapComparisonError(ValueError):
    """A static reason for withholding the independent half-lap comparison."""


def _need(ok, reason):
    if not ok:
        raise HalfLapComparisonError('ORDER_ONLY_REPLAY_HALF_LAP_' + reason)


def _half_lap_support(ordinary, timed, target):
    ordinary_rows, timed_rows = ordinary['history_records'], timed['history_records']
    without_timing = [dict(item, result_rows=[dict(result, half_lap_seconds=None)
                      for result in item['result_rows']]) for item in timed_rows]
    _need(ordinary_rows == without_timing, 'HISTORY_CHANGED')
    target_ids = {rider['official_registration_id'] for rider in target['riders']}
    race_exposures = finish_exposures = 0
    for past in timed_rows:
        cars = {rider['car'] for rider in past['riders'] if rider['official_registration_id'] in target_ids}
        present = 0
        for item in past['result_rows']:
            seconds = item.get('half_lap_seconds')
            if seconds is not None:
                _need(type(seconds) in (int, float) and 0 < seconds <= 120, 'UNVERIFIED')
                present += item['car'] in cars
        race_exposures += present > 0
        finish_exposures += present
    return race_exposures, finish_exposures


def compare(row, ordinary, timed, source_verifier, *, payload, original, input_at, prediction_at, trained):
    """Replay the timing projection from OfficialHistory at the ordinary input clock."""
    race_exposures, finish_exposures = _half_lap_support(ordinary, timed, row)
    comparison = order_only_future_candidate.prepare(payload, original, prediction_at=input_at,
        source_verifier=source_verifier, **timed)
    excluded = {'features', 'feature_input_sha256', 'history_evidence'}
    _need({k: v for k, v in row.items() if k not in excluded} ==
          {k: v for k, v in comparison.items() if k not in excluded}, 'CARD_CHANGED')
    base_support = row['history_evidence']['official_support']
    alternate_support = comparison['history_evidence']['official_support']
    _need(all(base_support[key] == alternate_support[key] for key in ('history_races', 'status')),
          'HISTORY_CHANGED')
    _need(len(FEATURE_NAMES) - len(HALF_LAP_UNCHANGED_COLUMNS) == len(HALF_LAP_COLUMNS) and
          np.array_equal(row['features'][:, HALF_LAP_UNCHANGED_COLUMNS],
                         comparison['features'][:, HALF_LAP_UNCHANGED_COLUMNS]), 'FEATURES_CHANGED')
    forecast = order_only_future_candidate.forecast(trained, comparison, prediction_at=prediction_at)
    _need(forecast.get('status') == 'READY', 'UNVERIFIED')
    return dict(forecast=forecast, features_changed=not np.array_equal(row['features'], comparison['features']),
                prior_timed_race_exposures=race_exposures, prior_timed_rider_finish_exposures=finish_exposures)


def trial_material(assessment):
    """Package a READY assessment from compare for the prospective sealed pair."""
    _need(isinstance(assessment, dict) and assessment.keys() == _ASSESSMENT_FIELDS and
          isinstance(assessment['forecast'], dict) and assessment['forecast'].get('status') == 'READY' and
          type(assessment['features_changed']) is bool, 'UNVERIFIED')
    races = assessment['prior_timed_race_exposures']
    finishes = assessment['prior_timed_rider_finish_exposures']
    _need(type(races) is int and type(finishes) is int and 0 < races <= finishes, 'HISTORY_UNAVAILABLE')
    return dict(schema=TRIAL_SCHEMA, history_policy=HALF_LAP_POLICY, state='READY', **assessment)


def trial_hold(reason):
    """Package a stable hold without propagating private diagnostics."""
    if not isinstance(reason, str) or reason not in _TRIAL_HOLD_REASONS:
        reason = 'ORDER_ONLY_REPLAY_HALF_LAP_UNVERIFIED'
    return dict(schema=TRIAL_SCHEMA, history_policy=HALF_LAP_POLICY, state='HOLD', reason=reason)
