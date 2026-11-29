"""Source-free checks for the adaptive seven-day history pool."""
import unittest

from research.chatgpt_dt_r1.history_support_mix_study import _alpha, _select, _support


class HistorySupportMixTests(unittest.TestCase):
    def test_support_counts_starters_with_at_least_two_numeric_finishes(self):
        row = {'riders': [{'car': car} for car in (3, 1, 9)], 'history_evidence': {
            'rider_evidence': {'3': {'numeric_finishes': 2}, '1': {'numeric_finishes': 0},
                               '9': {'numeric_finishes': 1}},
        }}
        self.assertEqual(_support(row), (1, 3))
        del row['history_evidence']['rider_evidence']['1']
        with self.assertRaises(ValueError):
            _support(row)

    def test_adaptive_and_constant_minimize_train_logloss_independently(self):
        adaptive, constant = _select([(0., .8, .2), (1., .2, .8)])
        self.assertEqual(adaptive[1:], (0., 1.))
        self.assertEqual(constant[1:], (.5, .5))

    def test_loss_ties_choose_lexicographically_first_endpoints(self):
        adaptive, constant = _select([(3/7, .2, .2)])
        self.assertEqual(adaptive, constant)
        self.assertEqual(adaptive[1:], (0., 0.))
        self.assertEqual(_alpha(3/7, (.75, .75)), .75)
        self.assertEqual(_alpha(.5, (.25, .75)), .5)
