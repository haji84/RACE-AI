from itertools import permutations
import unittest

import numpy as np

from scripts.keirin_dt_r1_line_winner_study import WinnerLaw


class LineWinnerStudyTest(unittest.TestCase):
    def test_changes_winner_mass_but_preserves_conditional_order(self):
        triples = list(permutations((1, 2, 3, 6), 3))
        raw = np.arange(1, len(triples) + 1, dtype=float)
        raw /= raw.sum()
        law = WinnerLaw(triples, raw, ((1, 3), (2, 6)))
        projected = law.project((1.4, 0.5, 0.8))
        self.assertAlmostEqual(projected.sum(), 1.)
        self.assertFalse(np.allclose(projected, raw))
        for car in (1, 2, 3, 6):
            same_winner = [order[0] == car for order in triples]
            np.testing.assert_allclose(projected[same_winner] / projected[same_winner].sum(),
                                       raw[same_winner] / raw[same_winner].sum())
        np.testing.assert_allclose(law.project((1., 0., 1.)), raw, rtol=0., atol=1e-15)

    def test_uses_baseline_when_verified_grouping_is_absent(self):
        triples = list(permutations((1, 2, 3), 3))
        raw = np.full(6, 1. / 6)
        for groups in ((), ((1, 2), (2, 3)), ((1,), (2,), (3,))):
            law = WinnerLaw(triples, raw, groups)
            self.assertFalse(law.groups)
            np.testing.assert_array_equal(law.project((2., 1., 0.5)), raw)


if __name__ == '__main__':
    unittest.main()
