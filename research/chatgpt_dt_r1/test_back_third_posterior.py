"""Tests for the ordered-exacta final-back scenario calibration."""

from datetime import date
from itertools import permutations
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from research.chatgpt_dt_r1 import back_third_posterior as study
from research.chatgpt_dt_r1.back_third_transition import adjust_thirds
from research.chatgpt_dt_r1.history_mix_study import exacta_marginal


class BackThirdPosteriorTests(TestCase):
    cars = (2, 4, 6, 9)
    joint = {ticket: (2 if ticket == (2, 4, 6) else 1) / 25
             for ticket in permutations(cars, 3)}
    prior = np.array([.10, .20, .30, .40])
    third = np.array([1.2, 0., 0.])

    def setUp(self):
        self.relations = np.zeros((4, 4, 3))
        self.relations[:, :, 0] = np.eye(4)

    def test_zero_back_offsets_reproduce_the_existing_third_adjustment(self):
        previous, candidate, posterior = study.adjust(self.joint, self.cars, self.relations,
                                                      self.prior, self.third, np.zeros(6))
        self.assertEqual(candidate.keys(), previous.keys())
        np.testing.assert_allclose(list(previous.values()), list(candidate.values()), rtol=0., atol=1e-15)
        for row in posterior.values():
            np.testing.assert_allclose(row, self.prior, rtol=0., atol=1e-15)

    def test_changes_depend_on_the_ordered_pair_and_never_fix_the_leader_to_that_pair(self):
        effects = np.array([2., 0., 0., .2, 0., 0.])
        previous, candidate, posterior = study.adjust(self.joint, self.cars, self.relations,
                                                      self.prior, self.third, effects)
        _, reference = adjust_thirds(self.joint, self.cars, self.relations @ self.third, self.prior)
        self.assertEqual(previous, reference)
        self.assertGreater(posterior[2, 4][0], posterior[4, 2][0])
        self.assertGreater(posterior[2, 4][2], 0.)
        self.assertNotEqual(candidate[2, 4, 6], previous[2, 4, 6])
        self.assertEqual(candidate.keys(), self.joint.keys())
        marginal = exacta_marginal(candidate)
        for pair, mass in exacta_marginal(self.joint).items():
            self.assertAlmostEqual(marginal[pair], mass, places=15)

    def test_evaluation_builds_every_race_before_reading_that_day_labels(self):
        truth = self.cars[:3]
        row = dict(feature_status='READY', riders=[{'car': car} for car in self.cars])
        laws = dict.fromkeys(study.ARMS, self.joint)
        prepared = laws, {truth[:2]: self.prior}, self.prior
        calls = []

        def infer(*args):
            calls.append('predict')
            return prepared

        def finish(_):
            calls.append('finish')
            self.assertEqual(calls[:2], ['predict', 'predict'])
            return truth

        def observed_back(_):
            calls.append('back')
            self.assertEqual(calls[:2], ['predict', 'predict'])
            return self.cars[-1], 'fixture'

        day = date(2026, 7, 1)
        with (patch.object(study, '_cards', return_value=[(day, [(object(), row), (object(), row)])]),
              patch.object(study, '_predict', side_effect=infer),
              patch.object(study, '_result_key', side_effect=finish),
              patch.object(study, 'back_label', side_effect=observed_back)):
            report = study._evaluate(None, None, None, self.third, np.zeros(6))
        self.assertEqual(report['coverage']['common'], 2)
        self.assertEqual(report['coverage']['with_back'], 2)

    def test_advancement_uses_both_controls_exactly(self):
        def cell(count, loss=4., brier=.9):
            return dict(hits=dict(tri1=count), proper=dict(tri_log_loss=loss, tri_brier=brier))

        arms = dict(fixed_106=cell(10), unconditional_back=cell(11), conditioned_back=cell(12))
        self.assertTrue(study.advances(arms))
        for failed in (cell(11), cell(12, loss=4.01), cell(12, brier=.91)):
            self.assertFalse(study.advances(dict(arms, conditioned_back=failed)))
