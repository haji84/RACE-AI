from itertools import permutations
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from . import stage_mixture_study as study
from .history_mix_study import exacta_marginal
from .joint_trifecta_tree_study import joint_law
from .stage_mixture_study import fit_weight, mix_stages, trial_laws
from .test_data_features import archive


class StageMixtureTests(TestCase):
    def test_weight_optimization_recovers_interior_and_edges(self):
        self.assertAlmostEqual(fit_weight([.7, .3], [.3, .7]), .5)
        self.assertEqual(fit_weight([.2, .3], [.3, .4]), 1.)
        self.assertEqual(fit_weight([.3, .4], [.2, .3]), 0.)
        self.assertEqual(fit_weight([.1, .2], [.1, .2]), 0.)
        with self.assertRaisesRegex(ValueError, 'STAGE_FIT_SUPPORT'):
            fit_weight([.4, 0.], [.2, .6])

    def test_distinct_weights_preserve_every_exacta_prefix(self):
        triples = tuple(permutations(range(1, 5), 3))
        smaller = joint_law(triples, [.2 * a + .3 * b for a, b, c in triples], 1.)
        larger = joint_law(triples, [-.1 * a + .5 * c for a, b, c in triples], 1.)
        a, b = .2, .8
        combined = mix_stages(smaller, larger, a, b)
        m0, m1, actual = map(exacta_marginal, (smaller, larger, combined))
        self.assertAlmostEqual(sum(combined.values()), 1.)
        for prefix in actual:
            self.assertAlmostEqual(actual[prefix], (1. - a) * m0[prefix] + a * m1[prefix])
        for ticket, probability in combined.items():
            prefix = ticket[:2]
            conditional = (1. - b) * smaller[ticket] / m0[prefix] + b * larger[ticket] / m1[prefix]
            self.assertAlmostEqual(probability / actual[prefix], conditional)
        self.assertEqual(mix_stages(smaller, larger, 0., 0.), smaller)
        self.assertEqual(mix_stages(smaller, larger, 1., 1.), larger)

    def test_unknown_order_keeps_the_complete_smaller_distribution(self):
        triples = tuple(permutations(range(1, 5), 3))
        smaller = joint_law(triples, [.2 * a + .3 * b for a, b, c in triples], 1.)
        larger = joint_law(triples, [-.1 * a + .5 * c for a, b, c in triples], 1.)
        result = trial_laws(smaller, larger, known_order=False, prefix_weight=.8, third_weight=.3)
        self.assertEqual(result['stage_mixture'], smaller)
        self.assertEqual(result['equal_known'], smaller)
        self.assertEqual(result['frozen_462'], larger)
        known = trial_laws(smaller, larger, known_order=True, prefix_weight=.8, third_weight=.3)
        self.assertNotEqual(known['stage_mixture'], smaller)
        self.assertNotEqual(known['stage_mixture'], known['equal_known'])

    def test_frozen_controls_keep_both_order_strata_in_the_same_denominator(self):
        repo = Path(__file__).resolve().parents[2]
        frozen, venues = study.frozen_source.load_frozen(repo)
        order = study.order_only_future_candidate.load_frozen(repo)
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'development.db'
            pins = archive(path, [{'day': '20260601', 'n': 7},
                                  {'day': '20260601', 'n': 7, 'rno': 2, 'lines': []}])
            rows, _ = study._development_archive(path, day_range=study.ARCHIVE_RANGE, expected=pins)
            with patch.dict(study.EXPECTED_COMMON, june=2):
                result = study._evaluate(rows, 'june', frozen, order, venues, '2026-12-01T00:00:00+09:00',
                                         dict(prefix_weight=.3, third_weight=.7))
        self.assertEqual(result['coverage']['common'], 2)
        self.assertEqual(result['by_published_order']['published_order']['stage_mixture']['n'], 1)
        unknown = result['by_published_order']['order_unavailable']
        self.assertEqual(unknown['stage_mixture']['n'], 1)
        self.assertEqual(unknown['stage_mixture'], unknown['frozen_106'])
