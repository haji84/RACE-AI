from copy import deepcopy
from dataclasses import replace
import unittest
from unittest.mock import patch

import numpy as np

from research.chatgpt_dt_r1 import official_prior_back_head as trial
from research.chatgpt_dt_r1.features import _bind_feature_input
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.test_official_tactics_input_audit import prior_back, projection, with_prior


class OfficialPriorBackHeadTests(unittest.TestCase):
    def test_new_columns_use_verified_registration_and_distinguish_missing(self):
        row = projection()
        prior = prior_back(row, leader=3)
        prior['result_rows'][-1]['status'] = 'DID_NOT_FINISH'
        row = with_prior(row, [prior])
        base, extended = trial.project(row, [prior], inputs_as_of=row['context_as_of'])
        np.testing.assert_array_equal(extended['features'][:, :-2], base['features'])
        self.assertEqual(extended['feature_names'], (*base['feature_names'], *trial.PRIOR_COLUMNS))
        np.testing.assert_allclose(extended['features'][:, -2:], [
            [1. / 30., (1 - 1 / 3) / 4], [1. / 30., -1 / 12], [0., 0.]])
        self.assertNotEqual(base['feature_input_sha256'], extended['feature_input_sha256'])

    def test_controls_preserve_zero_columns_when_prior_history_is_unavailable(self):
        row = with_prior(projection(), [])
        row['history_evidence']['official_support'].update(status='MISSING_HISTORY',
                                                           verification_receipt_sha256=None)
        _, extended = trial.project(_bind_feature_input(row), [], inputs_as_of=row['context_as_of'])
        np.testing.assert_array_equal(extended['features'][:, -2:], np.zeros((3, 2)))

    def test_two_phase_heads_return_sorted_roster_distributions(self):
        row = projection()
        prior = prior_back(row, leader=3)
        row = with_prior(row, [prior])
        at = row['context_as_of']
        base, extended = trial.project(row, [prior], inputs_as_of=at)
        chronology = dict(created_at='2026-11-29T10:55:00+09:00', training_last_day='2026-11-28')
        models = {
            trial.ARMS[0]: replace(RankModel.zero(base['feature_names']),
                fit_meta=dict(chronology, back_leader_auxiliary={'residual_weights': [0.] * 8})),
            trial.ARMS[1]: replace(RankModel.zero(extended['feature_names']),
                fit_meta=dict(chronology, back_leader_auxiliary={'residual_weights': [0.] * 9 + [1.]})),
        }
        with self.assertRaisesRegex(ValueError, 'MODEL_IDENTITY'):
            trial.predict(models, row, [prior], inputs_as_of=at, prediction_at=at)
        with patch.multiple(trial, **dict(zip(('BASE_SHA', 'CANDIDATE_SHA'),
                            (model.to_dict()['model_sha256'] for model in models.values()), strict=True))):
            predictions = trial.predict(models, row, [prior], inputs_as_of=at, prediction_at=at)
            with self.assertRaisesRegex(ValueError, 'PRE_CUTOFF_15_MINUTES_REQUIRED'):
                trial.predict(models, row, [prior], inputs_as_of=at, prediction_at='2026-11-29T11:01:00+09:00')
        for probabilities in predictions.values():
            self.assertEqual(list(probabilities), [1, 2, 3])
            self.assertAlmostEqual(sum(probabilities.values()), 1.)
        self.assertEqual(set(predictions[trial.ARMS[0]].values()), {predictions[trial.ARMS[0]][1]})
        self.assertGreater(predictions[trial.ARMS[1]][1], predictions[trial.ARMS[1]][2])

    def test_changed_snapshot_same_day_and_target_result_cannot_enter_model(self):
        row = projection()
        prior = prior_back(row)
        snapshot = with_prior(deepcopy(row), [prior])
        changed = dict(prior, official_back_leader_car=1)
        with self.assertRaises(ValueError):
            trial.project(snapshot, [changed], inputs_as_of=row['context_as_of'])
        same_day = prior_back(row, day=row['day'], result_at='2026-11-29T10:15:00+09:00')
        with self.assertRaises(ValueError):
            trial.project(with_prior(deepcopy(row), [same_day]), [same_day], inputs_as_of=row['context_as_of'])
        with self.assertRaisesRegex(ValueError, 'OFFICIAL_BLIND_CLOCK'):
            trial.project(dict(snapshot, result_status='FINAL'), [prior], inputs_as_of=row['context_as_of'])
        snapshot['result_rows'] = [{'car': 1, 'rank': 1}]
        with self.assertRaises(ValueError):
            trial.project(snapshot, [prior], inputs_as_of=row['context_as_of'])
