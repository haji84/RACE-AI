"""Aggregate as-of official input coverage for the Draft #485 research schema."""

from collections import Counter
from datetime import timedelta
import re

import numpy as np

from research.chatgpt_dt_r1 import official_inputs
from research.chatgpt_dt_r1.features import FEATURE_INDEX
from research.chatgpt_dt_r1.model import _cars, _verify_feature_binding
from research.chatgpt_dt_r1.official_history import HALF_LAP_POLICY, LOOKBACK_DAYS, POLICY
from research.chatgpt_dt_r1.order_only_future_candidate import _check_projection
from research.chatgpt_dt_r1.order_only_half_lap import HALF_LAP_UNCHANGED_COLUMNS
from research.chatgpt_dt_r1.pipeline import validate_prediction_inputs
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest


SCHEMA = 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_V1'
CARD_COLUMNS = ('points_relative', 'style_nige', 'style_ryo', 'style_oi',
                'line_known', 'line_size_fraction', 'line_position_fraction', 'history_dt_rival_strength_gap')
PARTIAL_COLUMNS = ('history_form_last10', 'history_same_venue_form',
                   'history_venue_half_lap_mean', 'history_venue_half_lap_missing')
HOLD_REASONS = {
    'history_profile_opponent_strength_vs_field': 'NO_MATCHED_LONGITUDINAL_OPPONENT_RATING_HISTORY',
    'history_profile_teammate_strength_vs_field': 'NO_MATCHED_LONGITUDINAL_OPPONENT_RATING_HISTORY',
    'history_profile_b_rate': 'NO_MATCHED_LAST_30_STARTS_B_HISTORY',
    'history_profile_b_count': 'NO_MATCHED_LAST_30_STARTS_B_HISTORY',
    'history_dt_rival_pressure': 'NO_MATCHED_PAST_B_RATE_FOR_LINE_LEADERS',
}
COLUMNS = CARD_COLUMNS + PARTIAL_COLUMNS + tuple(HOLD_REASONS)
_STATS = ('supported_rider_rows', 'missing_rider_rows', 'known_zero_rider_rows',
          'supported_races', 'missing_races', 'known_zero_races')
_HISTORY_COUNTS = ('numeric_finish_races', 'numeric_finish_rider_rows',
                   'full_last10_races', 'full_last10_rider_rows',
                   'same_venue_form_races', 'same_venue_form_rider_rows',
                   'same_venue_timing_races', 'same_venue_timing_rider_rows',
                   'same_venue_timed_finish_exposures')


def _need(ok):
    if not ok:
        raise ValueError('DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_INVALID')


def _bounded_int(value, limit):
    return type(value) is int and 0 <= value <= limit


def _row_evidence(row):
    _check_projection(row)
    _verify_feature_binding(row, required=True)
    validate_prediction_inputs(row, prediction_at=row['context_as_of'])
    _need(clock(row['available_at']) <= clock(row['source_verified_at']) <= clock(row['context_as_of']))
    _need(row['identity_scope'] == official_inputs.IDENTITY_NAMESPACE and np.isfinite(row['features']).all())
    proof = row['source_proof']
    _need(proof['schema'] == official_inputs.SCHEMA and
          proof['source_receipt_sha256'] == row['source_attestation_sha256'])
    for key in ('input_payload_sha256', 'baseline_cipher_sha256', 'origin_receipt_sha256'):
        checked_sha(proof[key])
    cars = _cars(row)
    _need(row['field_size'] == len(cars))
    registrations = set()
    for rider in row['riders']:
        registration = rider['official_registration_id']
        _need(isinstance(registration, str) and re.fullmatch('[0-9]{6}', registration) is not None and
              registration != '000000' and registration not in registrations and
              rider['identity_usable'] is True and rider['identity_status'] == 'OFFICIAL_REGISTRATION_SOURCE_BOUND' and
              rider['identity_key'] == digest(dict(namespace=official_inputs.IDENTITY_NAMESPACE,
                                                  registration=registration)))
        registrations.add(registration)
    evidence = row['history_evidence']
    support, by_car = evidence['official_support'], evidence['rider_evidence']
    prior = support['history_races']
    _need(type(prior) is int and prior >= 0 and by_car.keys() == {str(car) for car in cars} and
          evidence['identity_namespace'] == official_inputs.IDENTITY_NAMESPACE and
          evidence['identities_are_unresolved'] is False and
          support['status'] == ('INDEPENDENTLY_VERIFIED' if prior else 'MISSING_HISTORY'))
    checked_sha(support['history_snapshot_sha256'])
    if prior:
        checked_sha(support['verification_receipt_sha256'])
    else:
        _need(support['verification_receipt_sha256'] is None)
    day = checked_day(row['day'])
    starters = [by_car[str(car)] for car in cars]
    for index, item in enumerate(starters):
        entries, numeric = item['entries'], item['numeric_finishes']
        overall = item['timing_counts']['half_lap']
        venue = item['timing_counts']['venue_half_lap']
        _need(item['official_identity_verified'] is True and _bounded_int(entries, prior) and
              _bounded_int(numeric, entries) and _bounded_int(overall, min(20, numeric)) and
              _bounded_int(venue, overall))
        latest = item['latest_day']
        _need(day - timedelta(days=LOOKBACK_DAYS) <= checked_day(latest) < day if entries else latest is None)
        _need(row['features'][index, FEATURE_INDEX['history_count_last10']] == min(numeric, 10) / 10 and
              row['features'][index, FEATURE_INDEX['history_venue_half_lap_missing']] == (venue == 0))
        checked_sha(item['history_input_sha256'])
    return starters


def _without_timing(evidence):
    result = dict(evidence)
    result['official_support'] = {key: value for key, value in evidence['official_support'].items()
                                  if key not in ('history_snapshot_sha256', 'verification_receipt_sha256')}
    result['rider_evidence'] = {
        car: {key: value for key, value in item.items() if key not in ('timing_counts', 'history_input_sha256')}
        for car, item in evidence['rider_evidence'].items()
    }
    return result


def _validate_pair(row, timed_row):
    excluded = {'features', 'feature_input_sha256', 'history_evidence'}
    _need({key: value for key, value in row.items() if key not in excluded} ==
          {key: value for key, value in timed_row.items() if key not in excluded} and
          _without_timing(row['history_evidence']) == _without_timing(timed_row['history_evidence']) and
          np.array_equal(row['features'][:, HALF_LAP_UNCHANGED_COLUMNS],
                         timed_row['features'][:, HALF_LAP_UNCHANGED_COLUMNS]))


def _coverage(row, timed_row):
    ordinary = _row_evidence(row)
    _need(all(item['timing_counts']['half_lap'] == 0 for item in ordinary))
    timed = None
    if timed_row is not None:
        timed = _row_evidence(timed_row)
        _validate_pair(row, timed_row)

    def col(name, projection=row):
        return projection['features'][:, FEATURE_INDEX[name]]

    n = len(ordinary)
    all_rows, no_rows = np.ones(n, dtype=bool), np.zeros(n, dtype=bool)
    points = col('points_missing') == 0
    styles = col('style_unknown') == 0
    lines = col('line_known') == 1
    numeric = np.array([item['numeric_finishes'] for item in ordinary])
    venue_form = col('history_same_venue_missing') == 0
    timing_counts = (np.array([item['timing_counts']['venue_half_lap'] for item in timed])
                     if timed is not None else np.zeros(n, dtype=int))
    zero_gap = no_rows.copy()
    gap_supported = no_rows
    if lines.all() and len(row['line_groups']) > 1:
        by_car = {rider['car']: i for i, rider in enumerate(row['riders'])}
        fronts = [by_car[group[0]] for group in row['line_groups']]
        if points[fronts].all():
            gap_supported = all_rows
            points_relative = col('points_relative')
            for group, front in zip(row['line_groups'], fronts, strict=True):
                rival = max(points_relative[other] for other in fronts if other != front)
                zero_gap[[by_car[car] for car in group]] = rival == points_relative[front]

    support = {
        'points_relative': points, **{name: styles for name in CARD_COLUMNS[1:4]},
        'line_known': all_rows, 'line_size_fraction': lines, 'line_position_fraction': lines,
        'history_form_last10': numeric > 0, 'history_same_venue_form': venue_form,
        'history_venue_half_lap_mean': timing_counts > 0,
        'history_venue_half_lap_missing': all_rows if timed is not None else no_rows,
    }
    masks = {name: (eligible, eligible & (col(name, timed_row if timed is not None and
                    name.startswith('history_venue_half_lap_') else row) == 0))
             for name, eligible in support.items()}
    masks['history_dt_rival_strength_gap'] = (gap_supported, zero_gap)
    masks.update({name: (no_rows, no_rows) for name in HOLD_REASONS})
    counts = dict(same_venue_timed_finish_exposures=int(timing_counts.sum()))
    for prefix, mask in (('numeric_finish', numeric > 0), ('full_last10', numeric >= 10),
                         ('same_venue_form', venue_form), ('same_venue_timing', timing_counts > 0)):
        counts[prefix + '_races'] = int(mask.any())
        counts[prefix + '_rider_rows'] = int(mask.sum())
    return masks, counts


class OfficialTacticsInputAudit:
    """Consume independently replayed rows. Reports contain aggregate counts only."""

    def __init__(self):
        self._seen = set()
        self._totals = Counter()
        self._columns = {name: Counter(dict.fromkeys(_STATS, 0)) for name in COLUMNS}
        self._history = Counter(dict.fromkeys(_HISTORY_COUNTS, 0))

    def add(self, row, timed_row=None):
        """Add one ordinary replay, optionally its independently certified timing variant."""
        try:
            rid = row['race_id']
            _need(rid not in self._seen)
            masks, history = _coverage(row, timed_row)
        except (KeyError, ValueError, TypeError, AttributeError, IndexError):
            raise ValueError('DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_INVALID') from None
        self._seen.add(rid)
        n = len(row['riders'])
        self._totals.update(rider_rows=n, timed_projection_races=int(timed_row is not None),
                            timed_projection_rider_rows=n if timed_row is not None else 0)
        self._history.update(history)
        for name, (support, zero) in masks.items():
            missing = ~support
            self._columns[name].update(
                supported_rider_rows=int(support.sum()), missing_rider_rows=int(missing.sum()),
                known_zero_rider_rows=int(zero.sum()), supported_races=int(support.any()),
                missing_races=int(missing.any()), known_zero_races=int(zero.any()))

    def report(self):
        """Race counts indicate at least one qualifying row and may overlap."""
        columns = {}
        for name in COLUMNS:
            counts = dict(self._columns[name])
            if name in HOLD_REASONS:
                counts.update(scope='STRUCTURAL_HOLD', reason=HOLD_REASONS[name])
            elif name in PARTIAL_COLUMNS:
                counts['scope'] = 'PARTIAL_OFFICIAL_7_JST_DAYS'
            else:
                counts['scope'] = 'OFFICIAL_CARD_OR_PUBLISHED_LINE'
            columns[name] = counts
        return dict(schema=SCHEMA, audited_races=len(self._seen),
                    rider_rows=self._totals['rider_rows'],
                    timed_projection_races=self._totals['timed_projection_races'],
                    timed_projection_rider_rows=self._totals['timed_projection_rider_rows'],
                    history_policy=POLICY, timing_history_policy=HALF_LAP_POLICY,
                    history_coverage=dict(self._history), columns=columns,
                    draft_feature_parity_verified=False)
