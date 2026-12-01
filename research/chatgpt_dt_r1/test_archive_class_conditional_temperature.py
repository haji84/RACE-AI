"""Source-free checks of the fixed DT-R1 temperature research protocol."""
from datetime import date
from itertools import permutations
from math import fsum
import unittest
from unittest.mock import patch

import numpy as np

from research.chatgpt_dt_r1 import archive_class_conditional_temperature as study
from research.chatgpt_dt_r1.history_mix_study import exacta_marginal


class ConditionalTemperatureTests(unittest.TestCase):
    def setUp(self):
        tickets = list(permutations((1, 2, 3, 4), 3))
        self.joint = {ticket: (i + 1) / sum(range(1, 25)) for i, ticket in enumerate(tickets)}
        self.race = study.ConditionalRace.from_joint(self.joint)

    def test_identity_full_support_and_exacta_marginal(self):
        identity = self.race.adjust((1., 1., 1.))
        self.assertEqual(identity.keys(), self.joint.keys())
        np.testing.assert_allclose(tuple(identity.values()), tuple(self.joint.values()), atol=1e-13, rtol=0)
        changed = self.race.adjust((.5, 1.5, .75))
        self.assertAlmostEqual(fsum(changed.values()), 1.)
        self.assertTrue(all(p > 0 for p in changed.values()))
        np.testing.assert_allclose(tuple(exacta_marginal(changed).values()),
                                   self.race.adjusted_exactas((.5, 1.5, .75)).ravel(), atol=1e-13, rtol=0)

    def test_each_stage_exponentiates_its_own_risk_set(self):
        first, second, third = self.race.logs
        expected_first = np.exp(.7 * first)
        expected_first /= expected_first.sum()
        expected_second = np.exp(1.1 * second[0])
        expected_second /= expected_second.sum()
        expected_third = np.exp(1.4 * third[0, 0])
        expected_third /= expected_third.sum()
        adjusted = self.race.adjust((.7, 1.1, 1.4))
        self.assertAlmostEqual(adjusted[1, 2, 3], expected_first[0] * expected_second[0] * expected_third[0])

    def test_missing_support_and_invalid_temperature_fail(self):
        missing = dict(self.joint)
        del missing[1, 2, 3]
        with self.assertRaisesRegex(ValueError, 'CLASS_TEMP_JOINT_SUPPORT'):
            study.ConditionalRace.from_joint(missing)
        with self.assertRaisesRegex(ValueError, 'CLASS_TEMP_TEMPERATURES'):
            self.race.adjust((0., 1., 1.))

    def test_class_shrinkage_and_missing_class_fallback(self):
        bias = np.log((.7, .3))
        common, by_class = study.fit_temperatures([
            ('S', ((bias, 0),) * 3), ('A3', ((bias, 1),) * 3),
        ])
        self.assertEqual(common, (.5, .5, .5))
        self.assertEqual(set(by_class), {'S', 'A3'})
        self.assertTrue(all(.5 < value < .51 for value in by_class['S']))
        for grade in ('L1', 'UNKNOWN', None):
            self.assertEqual(study.class_temperatures(grade, common, by_class), common)
        self.assertEqual(study.class_temperatures('S', common, by_class), by_class['S'])

    def test_gate_requires_all_metrics_in_both_windows(self):
        base = dict(tri1=9, ex1=10, tri_log_loss=2., tri_brier=.8)
        good = dict(base, tri1=10)
        months = {window[0][:7]: dict(fixed_106=base, common=base, class_pooled=good) for window in study.EVAL}
        self.assertTrue(study.continuation_gate(months)['passed'])
        for metric, bad in (('tri1', 9), ('ex1', 9), ('tri_log_loss', 2.01), ('tri_brier', .81)):
            june = dict(months['2026-06'], class_pooled=dict(good, **{metric: bad}))
            self.assertFalse(study.continuation_gate(dict(months, **{'2026-06': june}))['passed'])

    def test_class_subtotals_keep_unknown_inputs_and_hold_missing_results(self):
        def predicted_days(records, model, period, counts):
            counts['registered'] += 3
            yield date.fromisoformat('2026-05-01'), [
                ((4, 3, 2), 'S', self.joint, self.race),
                ((1, 2, 3), 'UNKNOWN', self.joint, self.race),
                (None, 'S', self.joint, self.race),
            ]

        with (patch.object(study, '_prediction_days', side_effect=predicted_days),
              patch.object(study, '_result_key', side_effect=lambda row: row)):
            report = study.evaluate([], None, study.EVAL[0], (1., 1., 1.), {'S': (.8, .8, .8)})
        self.assertEqual(report['coverage'], dict(registered=3, common=2, input_held=0, result_held=1))
        self.assertEqual(report['race_classes'], {'S': 1, 'UNKNOWN': 1})
        self.assertEqual(report['common_fallback_races'], 1)
        self.assertEqual(report['class_scores']['UNKNOWN']['common'], report['class_scores']['UNKNOWN']['class_pooled'])
        for arm in study.ARMS:
            self.assertEqual(report['scores'][arm]['tri1'],
                             sum(counts[arm]['tri1'] for counts in report['class_scores'].values()))
