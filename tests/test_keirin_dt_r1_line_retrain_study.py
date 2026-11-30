from itertools import permutations
import unittest

from scripts.keirin_dt_r1_line_retrain_study import market_scores, only_line_changed


class DTLineRetrainTests(unittest.TestCase):
    def test_recovery_cannot_change_a_rider_or_a_result(self):
        base = {'race_id': '202609011301', 'riders': [{'car': 1, 'points': 80}],
                'lines_known': False, 'line_status': 'MISSING'}
        supplement = {**base, 'lines_known': True, 'line_status': 'KNOWN',
                      'riders': [{'car': 1, 'points': 80, 'published_line_role': '先行'}]}
        self.assertTrue(only_line_changed(base, supplement))
        self.assertFalse(only_line_changed(base, {**supplement, 'top3': [1, 2, 3]}))
        self.assertFalse(only_line_changed(base, {**supplement, 'riders': [{'car': 1, 'points': 90}]}))

    def test_dead_heat_counts_both_paid_orders_and_combines_their_mass(self):
        orders = [(1, 2), (1, 3), (2, 1), (2, 3), (3, 1), (3, 2)]
        self.assertEqual(set(orders), set(permutations((1, 2, 3), 2)))
        law = [[order, probability] for order, probability in zip(orders, (.3, .2, .2, .1, .1, .1))]
        score = market_scores(law, {(1, 3), (2, 1)}, (1, 2, 4), (1, 2, 3))
        self.assertEqual([score[f'hit{k}'] for k in (1, 2, 4)], [0, 1, 1])
        self.assertAlmostEqual(score['log_loss'], 0.916290731874155)
        self.assertEqual(score['brier_n'], 0)

    def test_scores_brier_when_only_one_order_won(self):
        law = [[(1, 2), .7], [(2, 1), .3]]
        score = market_scores(law, {(1, 2)}, (1,), (1, 2))
        self.assertEqual(score['brier_n'], 1)
        self.assertAlmostEqual(score['brier_sum'], .18)


if __name__ == '__main__':
    unittest.main()
