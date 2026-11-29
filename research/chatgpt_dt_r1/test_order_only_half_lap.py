"""Check the comparison and material contracts for the official half-lap pair."""

from copy import deepcopy
import unittest
from unittest.mock import patch

import numpy as np

from research.chatgpt_dt_r1 import order_only_half_lap as half_lap
from research.chatgpt_dt_r1.features import FEATURE_NAMES
from research.chatgpt_dt_r1.official_history import HALF_LAP_POLICY


class HalfLapComparisonTests(unittest.TestCase):
    def setUp(self):
        self.row = {
            'race_id': '202611294301',
            'riders': [{'official_registration_id': '015001'}],
            'features': np.zeros((1, len(FEATURE_NAMES))),
            'feature_input_sha256': 'base-feature',
            'history_evidence': {'official_support': {'history_races': 1, 'status': 'INDEPENDENTLY_VERIFIED'}},
        }
        self.ordinary = {'history_records': [{
            'day': '2026-11-26',
            'riders': [{'car': 1, 'official_registration_id': '015001'},
                       {'car': 2, 'official_registration_id': '015002'}],
            'result_rows': [{'car': 1, 'rank': 1, 'half_lap_seconds': None},
                            {'car': 2, 'rank': 2, 'half_lap_seconds': None}],
        }]}
        self.timed = deepcopy(self.ordinary)
        self.timed['history_records'][0]['result_rows'][0]['half_lap_seconds'] = 12.3
        self.timed['history_records'][0]['result_rows'][1]['half_lap_seconds'] = 12.4
        self.alternate = deepcopy(self.row)
        self.alternate['feature_input_sha256'] = 'alternate-feature'
        self.alternate['features'][0, FEATURE_NAMES.index('history_half_lap_mean')] = 12.3
        self.forecast = {'status': 'READY'}

    def compare(self):
        with patch.object(half_lap.order_only_future_candidate, 'prepare', return_value=self.alternate) as prepare:
            with patch.object(half_lap.order_only_future_candidate, 'forecast', return_value=self.forecast) as forecast:
                result = half_lap.compare(self.row, self.ordinary, self.timed, 'source-verifier',
                    payload='payload', original='original', input_at='input-clock',
                    prediction_at='prediction-clock', trained='fixed-model')
            forecast.assert_called_once_with('fixed-model', self.alternate, prediction_at='prediction-clock')
        prepare.assert_called_once_with('payload', 'original', prediction_at='input-clock',
            source_verifier='source-verifier', **self.timed)
        return result

    def test_compare_and_seal_only_subject_bound_support(self):
        result = self.compare()
        self.assertEqual(result, dict(forecast=self.forecast, features_changed=True,
            prior_timed_race_exposures=1, prior_timed_rider_finish_exposures=1))
        self.assertEqual(half_lap.trial_material(result),
            dict(schema=half_lap.TRIAL_SCHEMA, history_policy=HALF_LAP_POLICY, state='READY', **result))

    def test_no_target_support_keeps_after_fact_result_but_holds_prospective_material(self):
        self.timed['history_records'][0]['result_rows'][0]['half_lap_seconds'] = None
        self.alternate['features'] = self.row['features'].copy()
        result = self.compare()
        self.assertEqual(result['prior_timed_race_exposures'], 0)
        self.assertEqual(result['prior_timed_rider_finish_exposures'], 0)
        self.assertFalse(result['features_changed'])
        with self.assertRaisesRegex(half_lap.HalfLapComparisonError, '^ORDER_ONLY_REPLAY_HALF_LAP_HISTORY_UNAVAILABLE$'):
            half_lap.trial_material(result)

    def test_rejects_result_change_history_support_clock_card_or_other_feature(self):
        for change, reason in (
            (lambda: self.timed['history_records'][0]['result_rows'][0].update(rank=2), 'HISTORY_CHANGED'),
            (lambda: self.alternate['history_evidence']['official_support'].update(history_races=2), 'HISTORY_CHANGED'),
            (lambda: self.alternate.update(context_as_of='wrong-clock'), 'CARD_CHANGED'),
            (lambda: self.alternate['features'].__setitem__((0, half_lap.HALF_LAP_UNCHANGED_COLUMNS[0]), 1.),
             'FEATURES_CHANGED'),
            (lambda: self.forecast.update(status='HOLD'), 'UNVERIFIED'),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                change()
                with self.assertRaisesRegex(half_lap.HalfLapComparisonError, '^ORDER_ONLY_REPLAY_HALF_LAP_' + reason + '$'):
                    self.compare()

    def test_invalid_values_never_establish_timing_exposure(self):
        for value in (0, -1, 120.01, float('nan'), True, '12.3'):
            with self.subTest(value=value):
                self.timed['history_records'][0]['result_rows'][0]['half_lap_seconds'] = value
                with self.assertRaisesRegex(half_lap.HalfLapComparisonError,
                                            '^ORDER_ONLY_REPLAY_HALF_LAP_UNVERIFIED$'):
                    self.compare()

    def test_hold_material_has_exact_schema_and_normalizes_unknown_reason(self):
        self.assertEqual(half_lap.TRIAL_SCHEMA, 'DT_R1_ORDER_ONLY_OFFICIAL_HALF_LAP_PAIR_V1')
        prefix = 'ORDER_ONLY_REPLAY_HALF_LAP_'
        for reason in (half_lap.HALF_LAP_HOLD_REASONS |
                       {prefix + suffix for suffix in ('HISTORY_UNAVAILABLE', 'DEADLINE_RESERVE', 'UPLOAD_RESERVE')}):
            with self.subTest(reason=reason):
                self.assertEqual(half_lap.trial_hold(reason), dict(schema=half_lap.TRIAL_SCHEMA,
                    history_policy=HALF_LAP_POLICY, state='HOLD', reason=reason))
        for reason in ('private details or new code', None, []):
            with self.subTest(reason=reason):
                self.assertEqual(half_lap.trial_hold(reason)['reason'], prefix + 'UNVERIFIED')
