import unittest
from dataclasses import replace

import numpy as np

from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1 import shared_line_scenarios as scenarios


class SharedLineScenarioTests(unittest.TestCase):
    def setUp(self):
        self.cars = [7, 2, 5, 4]
        self.model = RankModel.zero(('points',))
        self.model.weights[:, 0] = [1., -.5, .6, 0.]
        self.model.pair_weights[1:3, 0] = [.3, .8]
        self.model.temperature = 1.13
        self.card = dict(riders=[dict(car=car) for car in self.cars],
                         feature_names=('points',), features=[[.2], [.1], [.7], [-.8]],
                         lines_known=True, lines_applicable=True, line_groups=[[7, 5], [2, 4]])
        self.groups = np.asarray([[True, False, True, False], [False, True, False, True]])

    def test_baseline_reproduces_frozen_formula(self):
        cars, choices = scenarios.rank_choices(self.model, self.card)
        self.assertEqual(cars, self.cars)
        mass = scenarios.joint_from_choices(choices)
        for item in self.model.distribution(self.card)['trifectas']:
            index = tuple(cars.index(car) for car in item['cars'])
            self.assertAlmostEqual(mass[index], item['probability'], places=14)
        self.assertAlmostEqual(float(mass.sum()), 1, places=14)

    def test_shared_line_mixture_matches_explicit_scenarios(self):
        cars, choices = scenarios.rank_choices(self.model, self.card)
        shared, redrawn = scenarios.scenario_laws(choices, self.groups, .9)
        expected = np.zeros((4, 4, 4))
        for membership in self.groups:
            # Add a feature with the known logit increment for this scenario.
            ranker = replace(self.model, feature_names=('points', 'advantage'),
                             mean=np.zeros(2), scale=np.ones(2),
                             weights=np.column_stack((self.model.weights, np.full(4, .9 * self.model.temperature))))
            card = dict(self.card, feature_names=ranker.feature_names,
                        features=np.column_stack((self.card['features'], membership)))
            for ticket in ranker.distribution(card)['trifectas']:
                expected[tuple(cars.index(car) for car in ticket['cars'])] += ticket['probability'] / 2
        np.testing.assert_allclose(shared, expected, atol=1e-14, rtol=0)
        self.assertGreater(np.max(np.abs(redrawn - shared)), .001)
        self.assertAlmostEqual(float(redrawn.sum()), 1, places=14)

    def test_zero_effect_and_classification(self):
        _, choices = scenarios.rank_choices(self.model, self.card)
        base = scenarios.joint_from_choices(choices)
        for law in scenarios.scenario_laws(choices, self.groups, 0.):
            np.testing.assert_array_equal(law, base)
        self.assertIsNone(scenarios.line_membership(dict(self.card, lines_known=False), self.cars))
        np.testing.assert_array_equal(scenarios.line_membership(self.card, self.cars), self.groups)

    def test_likelihood_compaction_reproduces_complete_distribution(self):
        _, choices = scenarios.rank_choices(self.model, self.card)
        path = scenarios.truth_path(choices, self.groups, (1, 0, 2))
        base = scenarios.joint_from_choices(choices)[1, 0, 2]
        for shift in (0., .37, 1.5):
            shared, _ = scenarios.scenario_laws(choices, self.groups, shift)
            loss = scenarios.mixture_objective(np.array([path]), shift, base_losses=np.array([-np.log(base)]))
            self.assertAlmostEqual(loss, -np.log(shared[1, 0, 2]) + .002 * shift ** 2, places=14)
