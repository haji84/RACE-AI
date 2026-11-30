from itertools import permutations
import unittest

import numpy as np

from .features import FEATURE_NAMES
from .history_mix_study import exacta_marginal
from .joint_trifecta_tree_study import joint_design, joint_law


class JointTrifectaTests(unittest.TestCase):
    def test_all_lexical_tickets_with_rank_specific_and_directional_inputs(self):
        cars = [4, 1, 2]
        riders = [dict(car=car, competition_points=70 + car) for car in cars]
        x = np.zeros((3, len(FEATURE_NAMES)))
        x[:, FEATURE_NAMES.index('points_relative')] = cars
        row = dict(riders=riders, features=x, feature_names=FEATURE_NAMES,
                   lines_known=True, line_groups=[[4, 1], [2]])
        tickets, matrix = joint_design(row)
        self.assertEqual(tickets, tuple(permutations([1, 2, 4], 3)))
        self.assertEqual(matrix.shape, (6, 34))
        self.assertEqual(matrix.dtype, np.float32)
        row_index = tickets.index((4, 1, 2))
        np.testing.assert_array_equal(matrix[row_index, [0, 8, 16, 24, 25, 26, 33]],
                                      [4, 1, 2, 1, 1, 0, 3])
        reverse = [2, 1, 0]
        same_tickets, same_matrix = joint_design(dict(row, riders=[riders[i] for i in reverse],
                                                       features=x[reverse]))
        self.assertEqual(tickets, same_tickets)
        np.testing.assert_array_equal(matrix, same_matrix)

    def test_full_support_normalized_with_prefix_marginal_and_invalid_input_held(self):
        tickets = tuple(permutations([1, 2, 3, 4], 3))
        logits = np.arange(len(tickets), dtype=float) - 12
        law = joint_law(tickets, logits, 2.)
        self.assertEqual(tuple(law), tickets)
        self.assertAlmostEqual(sum(law.values()), 1.)
        prefix = exacta_marginal(law)
        self.assertEqual(len(prefix), 12)
        self.assertAlmostEqual(prefix[(1, 2)], law[(1, 2, 3)] + law[(1, 2, 4)])
        with self.assertRaisesRegex(ValueError, 'JOINT_LOGITS_INVALID'):
            joint_law(tickets, np.full_like(logits, np.nan), 2.)
