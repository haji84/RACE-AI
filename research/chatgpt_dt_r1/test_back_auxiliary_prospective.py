"""Checks for the archived-weight comparison on independently admitted cards."""

from copy import deepcopy
from itertools import permutations
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from research.chatgpt_dt_r1 import back_auxiliary_prospective as trial
from research.chatgpt_dt_r1.features import FEATURE_INDEX, FEATURE_NAMES, _bind_feature_input
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.official_tactics_input_audit import CARD_COLUMNS


DAY = '2026-11-30'
INPUT = '2026-11-30T03:00:00+09:00'
CUTOFF = '2026-11-30T11:02:00+09:00'
REGISTRY = ('202611305301', '202611305302', '202611305303')


def _card():
    features = np.zeros((4, len(FEATURE_NAMES)))
    features[:, FEATURE_INDEX['points_relative']] = [1., -2., 4., -3.]
    features[:, FEATURE_INDEX['line_known']] = 1.
    return _bind_feature_input(dict(race_id=REGISTRY[0], day=DAY, cohort='prospective',
        available_at=INPUT, context_as_of=INPUT, cutoff_at=CUTOFF, source_attestation_sha256='b' * 64,
        input_sha256='a' * 64, riders=[dict(car=index) for index in (4, 1, 2, 3)],
        line_groups=[[4, 1], [2, 3]], lines_known=True, result_rows=[], feature_version='fixture',
        feature_names=FEATURE_NAMES, features=features, history_evidence={},
        feature_status='READY', feature_scope='fixture'))


def _forecast(arm, rid, order):
    permutations_by_order = sorted(permutations((1, 2, 3)), key=lambda t: t != tuple(order))
    masses = [0.5] + [0.1] * 5
    trip = [dict(cars=list(cars), probability=p) for cars, p in zip(permutations_by_order, masses, strict=True)]
    return dict(race_id=rid, day=DAY, cohort='prospective', status='READY', prediction_at=INPUT,
        cutoff_at=CUTOFF, model_id='chatgpt-dt-r1', model_sha256=trial.ARM_PINS[arm],
        input_sha256='a' * 64, source_attestation_sha256='b' * 64,
        trifectas=trip, exactas=[dict(t, cars=t['cars'][:2]) for t in trip])


class BackAuxiliaryProspectiveTests(TestCase):
    def test_card_gap_copies_the_original_front_rider_formula_and_keeps_base_row(self):
        source = _card()
        projected = trial.card_features(source)
        self.assertEqual(projected['feature_names'], CARD_COLUMNS)
        np.testing.assert_array_equal(projected['features'][:, -1], [3., 3., -3., -3.])
        self.assertNotEqual(projected['feature_input_sha256'], source['feature_input_sha256'])
        self.assertEqual(projected['input_sha256'], source['input_sha256'])
        source['features'][2, FEATURE_INDEX['points_missing']] = 1.
        _bind_feature_input(source)
        self.assertTrue(np.all(trial.card_features(source)['features'][:, -1] == 0.))

    def test_predict_rejects_result_material_before_the_model_is_called(self):
        row = dict(_card(), top3=[1, 2, 3])
        with patch.object(RankModel, 'distribution') as distribution:
            with self.assertRaisesRegex(ValueError, 'BACK_AUXILIARY_BLIND_OFFICIAL_CARD_REQUIRED'):
                trial.predict({}, row, prediction_at=INPUT)
            distribution.assert_not_called()

    def test_scores_only_verified_common_labels_and_keeps_paired_hit_matrix(self):
        first, second, missing = REGISTRY
        actual, other = [1, 2, 3], [2, 1, 3]
        arms = {arm: {first: _forecast(arm, first, actual if arm == 'back_auxiliary' else other),
                      second: _forecast(arm, second, other)} for arm in trial.ARM_PINS}
        outcomes = [dict(race_id=first, day=DAY, result_status='VERIFIED_NORMAL', top3=actual),
                    dict(race_id=second, day=DAY, result_status='RESULT_REPLAY_UNVERIFIED', top3=actual),
                    dict(race_id=missing, day=DAY, result_status='VERIFIED_NORMAL', top3=actual)]
        report = trial.score(arms, outcomes)
        self.assertEqual((report['registered_races'], report['official_scorable'], report['common_scorable']), (3, 2, 1))
        self.assertEqual(report['arms']['back_auxiliary']['trifecta']['1']['hits'], 1)
        self.assertEqual(report['arms']['back_auxiliary']['trifecta']['1']['all_target_rate'], 0.5)
        self.assertEqual(report['arms']['direct']['exacta']['1']['hits'], 0)
        paired = report['paired_top1']['back_auxiliary_minus_direct']['trifecta']
        self.assertEqual(paired, dict(both_hit=0, candidate_only=1, comparator_only=0, both_miss=0))
        self.assertNotIn(first, str(report))
        changed = deepcopy(arms)
        changed['direct'][first]['input_sha256'] = 'c' * 64
        with self.assertRaisesRegex(ValueError, 'BACK_AUXILIARY_COMMON_INPUT_REQUIRED'):
            trial.score(changed, outcomes)
