"""Target-blind rank quality and matched-support controls for the archive study."""

from datetime import date
import unittest

import numpy as np

from research.chatgpt_dt_r1 import archive_order_role_form_study as study
from research.chatgpt_dt_r1.features import FEATURE_NAMES, _bind_feature_input
from research.chatgpt_dt_r1.model import pair_features


TARGET = date(2026, 5, 8)
FIRST = date(2026, 5, 1)
LAST = date(2026, 5, 7)


def record(day, groups, identities=('a', 'b', 'c'), *, ranks=None):
    riders = [dict(car=i, identity_key=identity, identity_usable=bool(identity), competition_points=100.)
              for i, identity in enumerate(identities, 1)]
    row = dict(day=day.isoformat(), race_id=day.strftime('%Y%m%d') + '4301',
               cohort='retrospective', pre_cutoff_authenticated=False, riders=riders, field_size=len(riders),
               lines_applicable=True, lines_known=bool(groups), line_groups=groups)
    if ranks is not None:
        row.update(result_status='COMPLETE', result_rows=[dict(car=i, rank=rank) for i, rank in enumerate(ranks, 1)])
    return row


class ArchiveOrderRoleFormStudyTests(unittest.TestCase):
    def test_shrinkage_and_matched_support_are_computed_from_the_same_prior_starts(self):
        first = record(FIRST, ((1, 2), (3,)), ranks=(1, 3, 2))
        last = record(LAST, ((2, 1), (3,)), ('a', 'b', 'd'), ranks=(1, 2, 3))
        priors = study.build_role_form(((FIRST, [first]), (LAST, [last])), TARGET)
        target = record(TARGET, ((1, 2), (3,)), ('a', 'b', 'new'))
        role_free, same_role, supported = study.role_form_features(target, priors)
        np.testing.assert_allclose(same_role, [(.25 / 9), -(.5 / 9), 0.])
        np.testing.assert_allclose(role_free, [.1, -.05, 0.])
        self.assertEqual(supported, 2)
        # A and B have usable overall starts, but neither previously rode solo.
        target = record(TARGET, ((1,), (2,), (3,)), ('a', 'b', 'new'))
        free, role, supported = study.role_form_features(target, priors)
        self.assertEqual(supported, 0)
        np.testing.assert_equal(free, np.zeros(3))
        np.testing.assert_equal(role, np.zeros(3))

    def test_window_boundaries_and_exact_roster_for_normal_results(self):
        inside = record(FIRST, ((1, 2, 3), (4,)), ('a', 'b', 'c', 'd'), ranks=(2, 1, 3, 4))
        self.assertEqual(list(study.eligible_starts(inside)), [
            ('a', 'leader', 2 / 3), ('b', 'second', 1.), ('c', 'rear', 1 / 3), ('d', 'solo', 0.)])
        study.build_role_form(((FIRST, [inside]),), TARGET)
        for day in (date(2026, 4, 30), TARGET, date(2026, 5, 9)):
            with self.subTest(day=day), self.assertRaisesRegex(ValueError, 'ROLE_FORM_PAST_WINDOW'):
                study.build_role_form(((day, [record(day, ((1, 2), (3,)), ranks=(1, 2, 3))]),), TARGET)
        invalid = record(FIRST, ((1, 2), (3,)), ranks=(1, 2, 2))
        self.assertEqual(list(study.eligible_starts(invalid)), [])
        invalid = record(FIRST, ((1, 2), (3,)), ranks=(1, 2, 3))
        invalid['result_rows'][2]['incident'] = True
        self.assertEqual(list(study.eligible_starts(invalid)), [])
        ambiguous = record(FIRST, ((1, 2), (3,)), ('a', 'a', 'c'), ranks=(1, 2, 3))
        self.assertEqual(list(study.eligible_starts(ambiguous)), [('c', 'solo', 0.)])
        invalid = record(FIRST, ((1, 2), (2,)), ranks=(1, 2, 3))
        with self.assertRaisesRegex(ValueError, 'ROLE_FORM_LINE_PARTITION'):
            list(study.eligible_starts(invalid))

    def test_bound_columns_retain_the_frozen_feature_and_pair_inputs(self):
        first = record(FIRST, ((1, 2), (3,)), ranks=(1, 3, 2))
        prior = study.build_role_form(((FIRST, [first]),), TARGET)
        target = record(TARGET, ((1, 2), (3,)))
        target['feature_names'] = FEATURE_NAMES
        target['features'] = np.zeros((3, len(FEATURE_NAMES)))
        target.update(feature_status='READY', feature_scope='synthetic', feature_version='fixture', history_evidence={})
        _bind_feature_input(target)
        free, role, support = study.augment(target, prior)
        self.assertEqual(support, 3)
        np.testing.assert_equal(free['features'][:, :-1], target['features'])
        np.testing.assert_equal(role['features'][:, :-1], target['features'])
        np.testing.assert_equal(pair_features(free), pair_features(target))
        np.testing.assert_equal(pair_features(role), pair_features(target))
        self.assertNotEqual(free['feature_input_sha256'], role['feature_input_sha256'])
        self.assertEqual(tuple(free['feature_names']), FEATURE_NAMES + (study.ROLE_FREE_FEATURE,))
        with self.assertRaisesRegex(ValueError, 'ROLE_FORM_TARGET_LABELS'):
            study.role_form_features(dict(target, result_rows=[]), prior)

    def test_continuation_requires_all_metrics_against_both_controls(self):
        comparisons = {name: {'tri1': {'delta': .1}, 'ex1': {'delta': 0.}, 'tri_log_loss': {'delta': -.01}}
                       for name in ('fixed_106', 'pooled_free_107')}
        self.assertTrue(all(all(gates.values()) for gates in study.continuation_gate(comparisons).values()))
        comparisons['pooled_free_107']['tri1']['delta'] = 0.
        self.assertFalse(study.continuation_gate(comparisons)['pooled_free_107']['tri1_strictly_better'])
        comparisons['fixed_106']['tri_log_loss']['delta'] = .0001
        self.assertFalse(study.continuation_gate(comparisons)['fixed_106']['tri_log_loss_non_worse'])
        with self.assertRaisesRegex(ValueError, 'ROLE_FORM_GATE_COMPARATORS'):
            study.continuation_gate({'fixed_106': comparisons['fixed_106']})
