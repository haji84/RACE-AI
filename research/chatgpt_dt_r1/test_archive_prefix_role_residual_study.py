"""Checks for the frozen conditional-third role experiment."""

from itertools import permutations
from math import fsum
import unittest

from research.chatgpt_dt_r1 import archive_prefix_role_residual_study as study
from research.chatgpt_dt_r1.history_mix_study import exacta_marginal


def original():
    triples = list(permutations((1, 2, 3, 4), 3))
    total = sum(range(1, len(triples) + 1))
    return {triple: weight / total for weight, triple in enumerate(triples, 1)}


class ArchivePrefixRoleResidualStudyTests(unittest.TestCase):
    def test_only_first_and_conditional_second_move(self):
        base = original()
        parents = study.build_prefix_tables(base)
        values = {1: -.2, 2: .25, 3: 0., 4: .12}
        output = study.reweight_prefix(base, parents, values, (1., -.5))
        self.assertEqual(output.keys(), base.keys())
        self.assertAlmostEqual(fsum(output.values()), 1., places=14)
        self.assertNotEqual(exacta_marginal(output), exacta_marginal(base))
        before, after = exacta_marginal(base), exacta_marginal(output)
        for triple, mass in base.items():
            self.assertAlmostEqual(output[triple] / after[triple[:2]], mass / before[triple[:2]], places=14)
        self.assertEqual(study.reweight_prefix(base, parents, values, (0., 0.)), base)
        self.assertEqual(study.reweight_prefix(base, parents, dict.fromkeys(values, 0.), (1., -.5)), base)

    def test_observed_first_is_excluded_from_second_training_competition(self):
        values = {1: -.2, 2: .25, 3: 0., 4: .12}
        tables = study.build_prefix_tables(original())
        first, second = study.training_examples(tables, values, (2, 4, 1))
        self.assertEqual(first[1], (-.2, .25, 0., .12))
        self.assertEqual(first[2], 1)
        self.assertEqual(second[1], (-.2, 0., .12))
        self.assertEqual(second[2], 2)
        self.assertAlmostEqual(fsum(second[0]), 1., places=14)

    def test_fit_regularizes_known_contrast_and_zero_support(self):
        good = study.fit_stage([((.5, .5), (0., 1.), 1)] * 40)
        self.assertGreater(good['coefficient'], 0.)
        self.assertLessEqual(good['coefficient'], study.BETA_BOUNDS[1])
        self.assertLess(good['adjusted_log_loss'], good['base_log_loss'])
        self.assertEqual(study.fit_stage([((.4, .6), (0., 0.), 0)] * 40)['coefficient'], 0.)
        incomplete = original()
        del incomplete[(4, 3, 2)]
        with self.assertRaisesRegex(ValueError, 'PREFIX_ROLE_SUPPORT'):
            study.build_prefix_tables(incomplete)

    def test_gate_compares_the_stronger_fixed_ticket_as_well(self):
        diffs = {name: {'tri1': {'delta': .002}, 'ex1': {'delta': 0.}, 'tri_log_loss': {'delta': 0.}}
                 for name in study.ARMS[:-1]}
        flags = study.continuation_gate(diffs, role_hits=224, prefix_reference_hits=224)
        self.assertFalse(flags['fixed_exacta_first']['tri1_strictly_better'])
        self.assertTrue(all(flags['fixed_106'].values()))
        diffs['role_free_prefix']['tri_log_loss']['delta'] = .01
        flags = study.continuation_gate(diffs, role_hits=225, prefix_reference_hits=224)
        self.assertTrue(flags['fixed_exacta_first']['tri1_strictly_better'])
        self.assertFalse(flags['role_free_prefix']['tri_log_loss_non_worse'])
