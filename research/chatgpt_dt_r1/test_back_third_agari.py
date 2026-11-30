"""Checks for adding past recorded half-lap times to the frozen B/third fit."""

from itertools import permutations
from unittest import TestCase

import numpy as np

from research.chatgpt_dt_r1 import back_third_agari as study
from research.chatgpt_dt_r1.features import FEATURE_INDEX, FEATURE_NAMES
from research.chatgpt_dt_r1.history_mix_study import exacta_marginal


class BackThirdAgariTests(TestCase):
    cars = (1, 3, 5, 7)
    joint = {ticket: (2 if ticket == (1, 3, 5) else 1) / 25
             for ticket in permutations(cars, 3)}

    def setUp(self):
        self.relations = np.zeros((4, 4, 3))
        self.relations[:, :, 0] = np.eye(4)
        self.relations[0, 1, 1:] = 1.

    def test_only_observed_history_enters_the_median_and_missing_is_neutral(self):
        features = np.zeros((4, len(FEATURE_NAMES)))
        features[:, FEATURE_INDEX['history_half_lap_mean']] = [10 / 20, 12 / 20, 19 / 20, 11 / 20]
        features[2, FEATURE_INDEX['history_half_lap_missing']] = 1.
        design, count = study.timing_design({'features': features}, self.relations)
        self.assertEqual(count, 3)
        np.testing.assert_allclose(design[0, :, 0], [-1., 1., 0., 0.])
        np.testing.assert_allclose(design[:, 2], np.zeros((4, 4)))
        np.testing.assert_allclose(design[0, 1], [1., 0., 1., 1.])

    def test_both_timing_arms_preserve_exactas_and_share_the_same_main_coefficient(self):
        timing = np.array([.3, .1, -.5, .1])
        design = np.concatenate((np.ones((4, 4, 1)), self.relations), axis=-1) * timing[None, :, None]
        prior = np.array([.25, .35, .3, .1])
        frozen = self.relations @ np.array([1.2, .3, .5])
        main_fit = np.array([.9])
        laws = study.predict_laws(self.joint, self.cars, frozen, design, prior, main_fit, np.zeros(3))
        self.assertEqual(laws['past_half_lap'], laws['past_half_lap_by_back'])
        visited = study.predict_laws(self.joint, self.cars, frozen, design, prior, main_fit, np.array([2., 0., 0.]))
        self.assertEqual(laws['past_half_lap'], visited['past_half_lap'])
        self.assertNotEqual(visited['past_half_lap'], visited['past_half_lap_by_back'])
        for law in visited.values():
            exacta = exacta_marginal(law)
            for pair, p in exacta_marginal(self.joint).items():
                self.assertAlmostEqual(exacta[pair], p, places=15)

    def test_interaction_must_beat_both_controls_but_the_main_effect_can_advance(self):
        def row(hits, loss=4., brier=.9):
            return dict(hits=dict(tri1=hits), proper=dict(tri_log_loss=loss, tri_brier=brier))

        scores = dict(back_third=row(10), past_half_lap=row(11), past_half_lap_by_back=row(12))
        self.assertEqual(study.select(scores), 'past_half_lap_by_back')
        self.assertEqual(study.select(dict(scores, past_half_lap_by_back=row(11))), 'past_half_lap')
        self.assertEqual(study.select(dict(scores, past_half_lap_by_back=row(12, loss=4.01))), 'past_half_lap')
        self.assertIsNone(study.select(dict(scores, past_half_lap=row(9), past_half_lap_by_back=row(10))))
