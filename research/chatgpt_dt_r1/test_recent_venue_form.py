from datetime import date
import unittest

import numpy as np

from research.chatgpt_dt_r1 import recent_venue_form as form


class RecentVenueFormTests(unittest.TestCase):
    def test_prior_opponents_strength_has_correct_scale(self):
        np.testing.assert_allclose(form.expected_finish_share(np.array([.6, .3, .1])),
                                   [(.6 / .9 + .6 / .7) / 2, (.3 / .9 + .3 / .4) / 2,
                                    (.1 / .7 + .1 / .4) / 2])
        np.testing.assert_allclose(form.expected_finish_share(np.full(7, 1. / 7)), .5)

    def test_same_venue_history_uses_three_prior_dates_only(self):
        current = date(2026, 9, 5)
        rider = dict(identity_key='stable-key', identity_usable=True)
        history = [
            (current, {('21', 'stable-key'): (.5, .5)}),
            (date(2026, 9, 6), {('21', 'stable-key'): (.5, .5)}),
            (date(2026, 9, 4), {('22', 'stable-key'): (.5, .5)}),
            (date(2026, 9, 3), {('21', 'stable-key'): (.5, .35)}),
            (date(2026, 9, 2), {('21', 'stable-key'): (-.5, -.2)}),
            (date(2026, 9, 1), {('21', 'stable-key'): (.5, .5)}),
        ]
        features, support = form.venue_features([rider, dict(identity_key=None, identity_usable=False)],
                                                '21', current, history)
        np.testing.assert_allclose(features, [[(.25 - .125) / 2.75, 0], [(.175 - .05) / 2.75, 0]])
        self.assertEqual(support.tolist(), [2, 0])

    def test_adjustment_preserves_third_and_ticket_support(self):
        first = np.array([.5, .3, .2])
        second = np.array([[0, .7, .3], [.55, 0, .45], [.6, .4, 0]])
        third = np.zeros((3, 3, 3))
        for a, b in np.ndindex(3, 3):
            if a != b:
                third[a, b, 3 - a - b] = 1.
        result = form.adjust_choices((first, second, third), np.array([.2, -.05, .1]), (2., -.7))
        self.assertIs(result[2], third)
        np.testing.assert_allclose(result[1].sum(axis=1), 1.)
        np.testing.assert_array_equal(second == 0, result[1] == 0)
        self.assertGreater(result[0][0], first[0])
        self.assertAlmostEqual(float(form.joint_from_choices(result).sum()), 1, places=14)

    def test_training_loss_matches_conditional_probability(self):
        rows = np.array([[.4, .25, .35, 0, 0, 0, 0, 0, 0]])
        features = np.array([[.1, -.2, .4, 0, 0, 0, 0, 0, 0]])
        outcomes = np.array([2])
        for beta in (-.6, 0., 1.4):
            conditional = form.tilt(rows[0], features[0], beta)
            expected = -np.log(conditional[2]) + .005 * beta * beta
            self.assertAlmostEqual(form.offset_loss(rows, features, outcomes, beta), expected, places=14)
