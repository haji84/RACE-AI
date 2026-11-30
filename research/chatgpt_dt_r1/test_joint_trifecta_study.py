from itertools import permutations
from unittest import TestCase

import numpy as np

from .history_mix_study import exacta_marginal
from .joint_trifecta_study import COLUMNS, correct_joint, fit_joint, joint_features


class JointTrifectaStudyTests(TestCase):
    def setUp(self):
        self.tickets = list(permutations((1, 2, 3, 4), 3))
        self.groups = [[1, 2, 3], [4]]
        self.features = joint_features(self.tickets, self.groups)
        weights = np.linspace(1, 2, len(self.tickets))
        self.probabilities = weights / weights.sum()

    def test_only_distinct_scenarios_and_ordered_line_edges(self):
        self.assertEqual(len(COLUMNS), 9)
        forward = self.features[self.tickets.index((1, 2, 3))]
        reverse = self.features[self.tickets.index((3, 2, 1))]
        np.testing.assert_array_equal(forward, [1, 1, 0, 1, 0, 0, 1, 1, 0])
        np.testing.assert_array_equal(reverse, [1, 0, 1, 1, 0, 0, 1, 0, 1])
        with self.assertRaisesRegex(ValueError, 'JOINT_LINE_PARTITION'):
            joint_features(self.tickets, [[1, 2], [2, 3, 4]])

    def test_unknown_line_preserves_exact_base_and_valid_line_preserves_mass(self):
        baseline = dict(zip(self.tickets, self.probabilities, strict=True))
        coefficient = np.arange(1, 10) / 9
        no_line = joint_features(self.tickets, [])
        self.assertEqual(correct_joint(baseline, no_line, coefficient), baseline)
        self.assertEqual(correct_joint(baseline, self.features, np.zeros(9)), baseline)
        corrected = correct_joint(baseline, self.features, coefficient)
        self.assertEqual(corrected.keys(), baseline.keys())
        self.assertAlmostEqual(sum(corrected.values()), 1.)
        self.assertNotEqual(corrected, baseline)
        exacta = exacta_marginal(corrected)
        self.assertAlmostEqual(sum(exacta.values()), 1.)
        self.assertAlmostEqual(exacta[1, 2], corrected[1, 2, 3] + corrected[1, 2, 4])

    def test_hard_negative_objective_changes_fitted_joint(self):
        label = self.tickets.index((1, 2, 3))
        rows = [(self.probabilities, self.features, label)] * 24
        likelihood = fit_joint(rows, top_weight=0.)
        top_one = fit_joint(rows, top_weight=.5)
        self.assertLess(likelihood['fitted_loss'], likelihood['baseline_loss'])
        self.assertLess(top_one['fitted_loss'], top_one['baseline_loss'])
        self.assertFalse(np.allclose(likelihood['coefficients'], top_one['coefficients']))
        self.assertTrue(np.all(np.abs(top_one['coefficients']) <= 2.))
