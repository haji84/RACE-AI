from copy import deepcopy
from math import nextafter
import unittest

from research.chatgpt_dt_r1.replay_forecast_diagnostics import classify_control_difference, classify_difference


class ForecastReplayDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.saved = dict(model_sha256='pinned', prediction_at='pinned clock',
            exactas=[{'cars': [1, 2], 'probability': .4}, {'cars': [2, 1], 'probability': .3}],
            trifectas=[{'cars': [1, 2, 3], 'probability': .3}],
            riders=[{'car': 1, 'rank_probabilities': [.4, .3, .3], 'win_probability': .4,
                'top2_probability': .7, 'top3_probability': 1., 'expected_rank': 1.9}])

    def test_small_numeric_difference_is_distinguished_from_larger_change(self):
        replay = deepcopy(self.saved)
        replay['exactas'][0]['probability'] = nextafter(.4, 1.)
        replay['riders'][0]['expected_rank'] = nextafter(1.9, 2.)
        self.assertEqual(classify_difference(self.saved, replay), 'SMALL_NUMERIC_DIFFERENCE')
        replay['exactas'][0]['probability'] = .41
        self.assertEqual(classify_difference(self.saved, replay), 'DISTRIBUTION_VALUES_CHANGED')

    def test_metadata_market_support_and_first_pick_are_separate(self):
        replay = deepcopy(self.saved)
        replay['prediction_at'] = 'changed clock'
        self.assertEqual(classify_difference(self.saved, replay), 'FORECAST_METADATA_CHANGED')
        replay = deepcopy(self.saved)
        replay['exactas'].reverse()
        self.assertEqual(classify_difference(self.saved, replay), 'FIRST_PICK_CHANGED')
        replay['exactas'][0]['cars'] = [3, 1]
        self.assertEqual(classify_difference(self.saved, replay), 'MARKET_SUPPORT_CHANGED')

    def test_unavailable_or_invalid_structure_has_no_values_in_diagnostic(self):
        replay = deepcopy(self.saved)
        replay['riders'][0]['rank_probabilities'] = [.5, .5]
        self.assertEqual(classify_difference(self.saved, replay), 'DISTRIBUTION_STRUCTURE_CHANGED')
        del replay['exactas']
        self.assertEqual(classify_difference(self.saved, replay), 'DISTRIBUTION_STRUCTURE_CHANGED')

    def test_no_history_control_hash_is_distinguished_from_a_rank_or_feature_difference(self):
        saved = dict(markets_sha256='a' * 64, feature_input_sha256='b' * 64,
                     policy='pinned', exacta_top2=[[1, 2], [2, 3]], trifecta_top12=[[1, 2, 3]])
        replay = dict(saved, markets_sha256='c' * 64)
        self.assertEqual(classify_control_difference(saved, replay), 'NO_HISTORY_CONTROL_MARKET_HASH_ONLY_CHANGED')
        self.assertEqual(classify_control_difference(saved, dict(replay, exacta_top2=[[2, 3], [1, 2]])),
                         'NO_HISTORY_CONTROL_CHANGED')
        self.assertEqual(classify_control_difference(saved, dict(replay, feature_input_sha256='d' * 64)),
                         'NO_HISTORY_CONTROL_CHANGED')
