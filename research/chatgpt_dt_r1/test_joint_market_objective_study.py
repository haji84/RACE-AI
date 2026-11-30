from itertools import permutations
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np
from scipy.optimize import approx_fprime

from . import joint_market_objective_study as study
from .history_mix_study import exacta_marginal
from .joint_trifecta_study import COLUMNS, correct_joint, joint_features


class JointMarketObjectiveTests(TestCase):
    def samples(self):
        for cars, order, truth in (
            ((1, 3, 5, 9), [[1, 3, 5], [9]], (3, 5, 1)),
            ((2, 3, 5, 7, 9), [[2, 3], [5, 7, 9]], (9, 7, 2)),
        ):
            tickets = list(permutations(cars, 3))
            mass = np.linspace(1, 3, len(tickets))
            yield tickets, mass / mass.sum(), joint_features(tickets, order), truth

    def test_joint_and_exacta_loss_and_gradient_match_direct_calculation(self):
        samples = list(self.samples())
        examples = [(p, x, tickets.index(truth)) for tickets, p, x, truth in samples]
        objective = study.market_objective(examples)
        beta = np.linspace(-.7, .9, len(COLUMNS))

        losses = []
        for tickets, p, features, truth in samples:
            joint = correct_joint(dict(zip(tickets, p, strict=True)), features, beta)
            exacta = exacta_marginal(joint)
            losses.append(-.5 * (np.log(joint[truth]) + np.log(exacta[truth[:2]])))
            self.assertAlmostEqual(sum(exacta.values()), 1.)
        value, gradient = objective(beta)
        self.assertAlmostEqual(value, np.mean(losses))
        np.testing.assert_allclose(gradient, approx_fprime(beta, lambda b: objective(b)[0], 1e-6),
                                   rtol=0, atol=3e-7)

    def test_fit_reduces_both_market_objective_and_preserves_no_line_fallback(self):
        tickets, p, features, truth = next(self.samples())
        result = study.fit_markets([(p, features, tickets.index(truth))] * 12)
        self.assertLess(result['fitted_loss'], result['baseline_loss'])
        self.assertEqual(len(result['coefficients']), len(COLUMNS))
        self.assertTrue(np.all(np.abs(result['coefficients']) <= 2.))
        base = dict(zip(tickets, p, strict=True))
        self.assertEqual(correct_joint(base, joint_features(tickets, []), result['coefficients']), base)

    def test_evaluation_requires_frozen_hash_before_any_archive_read(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / 'fitted-model.json').write_text('{}')
            with patch.object(study, '_development_archive') as read_archive:
                with self.assertRaisesRegex(ValueError, 'MARKET_FIT_SHA'):
                    study.evaluate(output, Path('keirin.db'), output, Path('prior.json'), '0' * 64)
                read_archive.assert_not_called()
