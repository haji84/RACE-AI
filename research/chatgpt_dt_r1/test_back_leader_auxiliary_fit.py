"""Synthetic verification for DT-R1's optional B-leader training objective."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import numpy as np
from scipy.optimize import minimize

from research.chatgpt_dt_r1.model import RankModel, fit_ranker


def fixture():
    rows, leaders = [], {}
    for index in range(36):
        cars = [1, 2, 3] if index % 2 else [1, 2, 3, 4]
        winner = cars[index % len(cars)]
        leader = cars[(index + 1) % len(cars)]
        order = [winner] + [car for car in cars if car != winner]
        race = f'synthetic-{index}'
        rows.append(dict(race_id=race, day='2025-12-01',
                         riders=[dict(car=car) for car in cars],
                         input_sha256='a' * 64, top3=order[:3], finish=order,
                         feature_names=('winner_signal', 'back_signal', 'masked_signal'),
                         features=np.array([[float(car == winner), float(car == leader), car]
                                            for car in cars])))
        if index % 3 != 1:
            leaders[race] = leader
    return rows, leaders


class BackLeaderAuxiliaryFitTests(unittest.TestCase):
    def test_auxiliary_is_optional_and_distribution_uses_only_pre_race_inputs(self):
        rows, leaders = fixture()
        control = fit_ranker(rows, before='2026-01-01')
        model = fit_ranker(rows, before='2026-01-01', back_leader_labels=leaders)
        expected = model.fit_meta['back_leader_auxiliary']
        self.assertEqual(expected['training_races'], len(leaders))
        self.assertEqual(expected['weight'], .25)
        self.assertNotIn('back_leader_auxiliary', control.fit_meta)
        self.assertEqual(control.fit_meta['training_fingerprint'], model.fit_meta['training_fingerprint'])
        self.assertEqual(control.to_dict().keys(), model.to_dict().keys())
        self.assertNotEqual(model.weights[0, 1], control.weights[0, 1])
        blind = {key: value for key, value in rows[0].items() if key not in ('top3', 'finish')}
        restored = RankModel.from_dict(model.to_dict())
        self.assertEqual(model.distribution(blind), restored.distribution(blind))
        self.assertEqual(model.distribution(blind).keys(), control.distribution(blind).keys())
        probs = restored.back_leader_probabilities(blind)
        self.assertAlmostEqual(sum(probs.values()), 1.)
        self.assertEqual(max(probs, key=probs.get), leaders[rows[0]['race_id']])
        with self.assertRaisesRegex(ValueError, 'BACK_LEADER_AUXILIARY_UNAVAILABLE'):
            control.back_leader_probabilities(blind)

    def test_rejects_an_unusable_or_out_of_roster_label(self):
        rows, leaders = fixture()
        bad = (
            [], {}, dict(leaders, absent=1), dict(leaders, **{rows[0]['race_id']: 9}),
            dict(leaders, **{rows[0]['race_id']: True}),
        )
        for labels in bad:
            with self.subTest(labels=type(labels).__name__), self.assertRaisesRegex(ValueError, 'BACK_LEADER'):
                fit_ranker(rows, before='2026-01-01', back_leader_labels=labels)
        rows[0]['feature_status'] = 'HOLD'
        with self.assertRaisesRegex(ValueError, 'BACK_LEADER'):
            fit_ranker(rows, before='2026-01-01', back_leader_labels=leaders)
        for weight in (0., float('nan'), True):
            with self.subTest(weight=weight), self.assertRaisesRegex(ValueError, 'BACK_LEADER'):
                fit_ranker(rows, before='2026-01-01', back_leader_labels={rows[2]['race_id']: 1},
                           back_leader_weight=weight)

    def test_auxiliary_loss_denominator_uses_only_labelled_races(self):
        rows, leaders = fixture()
        # Two labelled 4-rider races and one labelled 3-rider race.
        selected = {rows[i]['race_id']: leaders[rows[i]['race_id']] for i in (0, 2, 3)}
        initial = []

        def checked_minimize(objective, start, **kwargs):
            initial.append(objective(start)[0])
            return minimize(objective, start, **kwargs)

        with patch('research.chatgpt_dt_r1.model.minimize', side_effect=checked_minimize):
            fit_ranker(rows, before='2026-01-01')
            fit_ranker(rows, before='2026-01-01', back_leader_labels=selected)
        self.assertAlmostEqual(initial[1] - initial[0], .25 * (2*np.log(4) + np.log(3)) / 3)

    def test_auxiliary_analytic_gradient_and_mask(self):
        rows, leaders = fixture()
        observed = []

        def checked_minimize(objective, start, **kwargs):
            theta = np.linspace(-.1, .2, len(start))
            direction = np.cos(np.arange(len(start)))
            epsilon = 1e-6
            scaled = (objective(theta + epsilon * direction)[0] -
                      objective(theta - epsilon * direction)[0]) / (2 * epsilon)
            np.testing.assert_allclose(objective(theta)[1] @ direction, scaled, rtol=1e-6, atol=1e-7)
            observed.append(True)
            return minimize(objective, start, **kwargs)

        with patch('research.chatgpt_dt_r1.model.minimize', side_effect=checked_minimize):
            model = fit_ranker(rows, before='2026-01-01', feature_mask=[True, True, False],
                               back_leader_labels=leaders, back_leader_weight=.4)
        self.assertEqual(observed, [True])
        residual = model.fit_meta['back_leader_auxiliary']['residual_weights']
        self.assertEqual(residual[-1], 0.)
        self.assertTrue(np.all(model.weights[:, -1] == 0.))
        changed = deepcopy(rows[0])
        changed['features'][:, -1] += np.arange(len(changed['riders'])) * 5.
        self.assertEqual(model.back_leader_probabilities(rows[0]), model.back_leader_probabilities(changed))
