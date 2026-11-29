"""Source-free checks for the third-place DT-R1 correction."""
from math import log
import unittest

import numpy as np

from research.chatgpt_dt_r1.boosted_first_study import _joint, marginal
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.third_residual_study import _correct_joint, _third_groups


class ConditionalThirdStudyTests(unittest.TestCase):
    def setUp(self):
        self.frozen = RankModel.zero(('form',))
        self.frozen.weights[:, 0] = [.3, .6, -.5, -.1]
        self.row = dict(riders=[dict(car=car) for car in (8, 2, 5, 1)],
            features=np.array([[.5], [1.], [2.], [-.5]]), feature_names=('form',),
            lines_known=True, line_groups=[[8, 5, 2], [1]])

    def test_group_features_bind_to_both_predecessors_in_order(self):
        group, = _third_groups(self.frozen, self.row, [0], observed_pair=(8, 2))
        self.assertEqual(group.pair, (8, 2))
        self.assertEqual(group.thirds, (5, 1))
        np.testing.assert_array_equal(group.features[0], [
            2., 1., 1., 0., 1., 0., 0., 1., 0., 1., 0., 0., 0.,
        ])

    def test_nonzero_correction_preserves_every_exacta_and_shifts_one_pair(self):
        joint = _joint(self.frozen, self.row)
        groups = _third_groups(self.frozen, self.row, [0])
        self.assertEqual(len(groups), 12)
        self.assertTrue(all(set(group.pair).isdisjoint(group.thirds) for group in groups))
        corrected, error = _correct_joint(joint, groups, np.array([log(2.), *([0.] * 23)]))
        self.assertEqual(joint.keys(), corrected.keys())
        for pair, probability in marginal(joint, count=2).items():
            self.assertAlmostEqual(marginal(corrected, count=2)[pair], probability, delta=1e-12)
        self.assertLessEqual(error, 1e-12)
        a, b = (8, 2, 5), (8, 2, 1)
        self.assertAlmostEqual(corrected[a] / corrected[b], 2 * joint[a] / joint[b])
        self.assertAlmostEqual(corrected[(2, 8, 5)], joint[(2, 8, 5)])

    def test_zero_correction_is_equivalent_for_every_trifecta(self):
        joint = _joint(self.frozen, self.row)
        groups = _third_groups(self.frozen, self.row, [0])
        corrected, _ = _correct_joint(joint, groups, np.zeros(24))
        np.testing.assert_allclose([corrected[order] for order in joint], list(joint.values()), atol=1e-12, rtol=0.)
