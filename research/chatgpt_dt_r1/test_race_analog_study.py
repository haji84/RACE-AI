from collections import Counter
from itertools import permutations
from math import fsum
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from . import race_analog_study as study
from .history_mix_study import exacta_marginal


def joint(cars, winner=(.60, .25, .15)):
    weights = dict(zip(cars, winner, strict=True))
    return {outcome: weights[outcome[0]] / 2 for outcome in permutations(cars, 3)}


def row(cars, groups):
    return dict(riders=[dict(car=car) for car in cars], line_groups=groups,
                lines_known=bool(groups), lines_applicable=True)


class RaceAnalogTests(TestCase):
    def test_equivalent_races_match_by_win_rank_and_line_relation(self):
        a = study.describe(row((2, 4, 9), [[2, 9], [4]]), joint((2, 4, 9)))
        b = study.describe(row((3, 5, 8), [[3, 8], [5]]), joint((3, 5, 8)))
        c = study.describe(row((3, 5, 8), [[8, 3], [5]]), joint((3, 5, 8)))
        self.assertEqual(a[0], (2, 4, 9))
        self.assertEqual(b[0], (3, 5, 8))
        np.testing.assert_allclose(a[1], b[1])
        np.testing.assert_array_equal(a[2], b[2])
        self.assertFalse(np.array_equal(a[2], c[2]))

    def test_nearest_donors_use_only_prior_feature_distance_and_stable_ties(self):
        probabilities = np.array([[.8, .5, .1], [.8, .5, .1], [.7, .6, .1]])
        line = np.array([[.2, .2, .0], [-.2, .2, .0], [.1, .2, .0]])
        only = study.neighbors(probabilities, line, probabilities[1], line[1], include_lines=False)
        combined = study.neighbors(probabilities, line, probabilities[1], line[1], include_lines=True)
        self.assertEqual(list(only), [0, 1, 2])
        self.assertEqual(list(combined), [1, 2, 0])

    def test_empirical_joint_retains_each_missing_marker_and_marginalizes(self):
        base = joint((2, 4, 9))
        cases = Counter({(-1, 0, (2, 0, 1)): 2, (1, -1, (0, 1, 2)): 1})
        scenario, finish, start, back = study.mix(base, (2, 4, 9), cases)
        self.assertAlmostEqual(fsum(scenario.values()), 1.)
        self.assertAlmostEqual(fsum(finish.values()), 1.)
        self.assertAlmostEqual(fsum(exacta_marginal(finish).values()), 1.)
        self.assertAlmostEqual(back[None], .75 + .25 / 3)
        self.assertAlmostEqual(start[None], .75 + .25 * 2 / 3)
        self.assertAlmostEqual(scenario[(None, 2, (9, 2, 4))], .25 * 2 / 3)
        _, unchanged, unknown_start, unknown_back = study.mix(base, (2, 4, 9), Counter())
        self.assertEqual(unchanged, base)
        self.assertEqual(unknown_start, {None: 1.})
        self.assertEqual(unknown_back, {None: 1.})

    def test_target_label_input_is_rejected_and_wrong_freeze_cannot_read_archive(self):
        leaked = dict(row((1, 2, 3), [[1, 2], [3]]), result_rows=[{'car': 1, 'rank': 1}])
        with self.assertRaisesRegex(ValueError, 'RACE_ANALOG_BLIND_CARD'):
            study.describe(leaked, joint((1, 2, 3)))
        with TemporaryDirectory() as temporary:
            out = Path(temporary)
            (out / study.FIT_FILE).write_text('{}')
            with patch.object(study, '_development_archive') as read_archive:
                with self.assertRaisesRegex(ValueError, 'RACE_ANALOG_FIT_SHA'):
                    study.evaluate_run(out, Path('keirin.db'), out, '0' * 64)
                read_archive.assert_not_called()
