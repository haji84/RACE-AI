"""Numerical checks for the third-place transition and its fixed exactas."""

from itertools import permutations
from unittest import TestCase

import numpy as np

from research.chatgpt_dt_r1 import back_third_transition as study
from research.chatgpt_dt_r1.history_mix_study import exacta_marginal


class BackThirdTransitionTests(TestCase):
    cars = (1, 2, 3, 4)
    joint = {ticket: (2 if ticket == (1, 2, 3) else 1) / 25
             for ticket in permutations(cars, 3)}

    def test_zero_offsets_reproduce_the_frozen_distribution(self):
        controls = study.adjust_thirds(self.joint, self.cars, np.zeros((4, 4)),
                                      np.array([.05, .05, .05, .85]))
        for result in controls:
            self.assertEqual(result.keys(), self.joint.keys())
            for ticket, probability in self.joint.items():
                self.assertAlmostEqual(result[ticket], probability, places=15)

    def test_predicted_back_leader_can_reverse_the_third_choice_without_moving_exacta(self):
        uniform, predicted = study.adjust_thirds(self.joint, self.cars, np.eye(4) * 2,
                                               np.array([.05, .05, .05, .85]))
        self.assertGreater(uniform[1, 2, 3], uniform[1, 2, 4])
        self.assertGreater(predicted[1, 2, 4], predicted[1, 2, 3])
        original = exacta_marginal(self.joint)
        for result in (uniform, predicted):
            self.assertAlmostEqual(sum(result.values()), 1., places=15)
            for pair, probability in exacta_marginal(result).items():
                self.assertAlmostEqual(probability, original[pair], places=15)

    def test_unknown_or_invalid_scenario_weights_fail_closed(self):
        with self.assertRaisesRegex(ValueError, 'BACK_THIRD_LEADER_PROBABILITIES'):
            study.adjust_thirds(self.joint, self.cars, np.eye(4), np.ones(4))

    def test_advancing_requires_more_one_point_hits_and_both_proper_scores(self):
        def outcome(hits, loss=4., brier=.9):
            return dict(hits=dict(tri1=hits), proper=dict(tri_log_loss=loss, tri_brier=brier))

        arms = dict(fixed_106=outcome(10), uniform_back=outcome(11), predicted_back=outcome(12))
        self.assertTrue(study.advances(arms))
        for failed in (outcome(11), outcome(12, loss=4.01), outcome(12, brier=.91)):
            self.assertFalse(study.advances(dict(arms, predicted_back=failed)))
