"""Synthetic numerical controls for the B leader to winner study."""

from dataclasses import replace
from unittest import TestCase

import numpy as np

from research.chatgpt_dt_r1 import back_finish_transition as transition
from research.chatgpt_dt_r1.back_auxiliary_prospective import card_features
from research.chatgpt_dt_r1.features import _bind_feature_input
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.official_tactics_input_audit import CARD_COLUMNS
from research.chatgpt_dt_r1.test_back_auxiliary_prospective import _card


class BackFinishTransitionTests(TestCase):
    def test_encode_only_known_teammates_and_immediate_following_position(self):
        row = _card()
        projected = card_features(row)
        features = transition.transition_features(row, projected)
        self.assertEqual(features.shape, (4, 4, 6))
        np.testing.assert_array_equal(features[:, :, 0], np.eye(4))
        self.assertEqual(features[0, 1, 1], 1.)
        self.assertEqual(features[0, 1, 2], 1.)
        self.assertEqual(features[1, 0, 1], 1.)
        self.assertEqual(features[1, 0, 2], 0.)
        self.assertEqual(features[0, 2, 1], 0.)
        self.assertEqual(features[0, 0, 4], 3.)
        no_lines = _bind_feature_input(dict(row, lines_known=False, line_groups=[]))
        missing = transition.transition_features(no_lines, card_features(no_lines))
        self.assertFalse(missing[:, :, (1, 2, 4, 5)].any())

    def test_fixed_auxiliary_scores_use_its_original_base_and_residual_weights(self):
        model = RankModel.zero(CARD_COLUMNS)
        head = [0.] * len(CARD_COLUMNS)
        head[0] = .5
        model = replace(model, fit_meta={'back_leader_auxiliary': {'residual_weights': head}})
        probability = transition.auxiliary_probabilities(model, card_features(_card()))
        self.assertEqual(probability.argmax(), 2)
        self.assertAlmostEqual(sum(probability), 1.)

    def test_marginalizing_all_b_leaders_preserves_the_frozen_baseline_with_zero_coefficients(self):
        winner = np.array([.11, .23, .57, .09])
        leaders = np.array([.34, .03, .01, .62])
        design = transition.transition_features(_card(), card_features(_card()))
        table = transition.conditional_winners(winner, design, np.zeros(6))
        np.testing.assert_allclose(leaders @ table, winner)
        adjusted = transition.conditional_winners(winner, design, np.array([1.5, 0., 0.]))
        np.testing.assert_allclose(adjusted.sum(axis=1), 1.)
        self.assertTrue(np.all(adjusted.diagonal() > winner))

    def test_fit_learns_retention_from_race_choices_with_the_same_offset(self):
        winner = np.ones(4) / 4
        features = transition.transition_features(_card(), card_features(_card()))
        examples = [(winner, features[leader], leader) for _ in range(25) for leader in range(len(winner))]
        fit = transition.fit_transition(examples, columns=3)
        self.assertGreater(fit['coefficients'][0], 0.)
        self.assertLess(fit['fitted_conditional_loss'], fit['baseline_conditional_loss'])
