"""Tests for out-of-time Isotonic calibration and S/A/B/C/D race selection filter."""
from itertools import permutations
import math
import random
import unittest

from race_ai.keirin_joint_finish import JointFinish
from race_ai import keirin_selection_filter as sf


def _peaked_joint(cars, concentration):
    """Build a synthetic JointFinish whose sharpness increases with ``concentration``."""
    orders = list(permutations(cars, 3))
    weights = [math.exp(-concentration * idx) for idx in range(len(orders))]
    total = math.fsum(weights)
    probs = {order: w / total for order, w in zip(orders, weights)}
    return JointFinish(cars, probs, tail=(0.0, 0.0))


def _calibration_dataset(n=120, seed=42):
    rng = random.Random(seed)
    cars7 = (1, 2, 3, 4, 5, 6, 7)
    cars9 = (1, 2, 3, 4, 5, 6, 7, 8, 9)
    rows = []
    for i in range(n):
        is_nine = (i % 10 == 0)
        lines_known = (i % 12 != 0)
        contested = (i % 15 == 0)
        cars = cars9 if is_nine else cars7
        # Spread concentration smoothly across races so raw_set_prob spans low to high
        conc = 0.02 + 0.35 * (i % 20) / 19.0
        joint = _peaked_joint(cars, conc)
        summary = sf.distribution_summary(joint, market='trifecta', points=6)
        hit = rng.random() < summary['raw_set_prob']
        meta = {
            'race_id': f'202610{(i % 25) + 1:02d}11{(i % 12) + 1:02d}',
            'field_size': len(cars),
            'lines_known': lines_known and not contested,
            'line_contested': contested,
            'is_sole_nige_race': (conc > 0.25),
            'points_std_in_field': 4.5 if conc > 0.2 else 1.5,
            'bank_circumference_m': 400.0,
            'bank_straight_m': 51.3,
        }
        rows.append((joint, meta, hit))
    return rows


class SelectionFilterTests(unittest.TestCase):
    def test_isotonic_calibrator_is_monotonic_and_serializes_roundtrip(self):
        samples = [
            (0.10, 0), (0.15, 1), (0.20, 0), (0.25, 0),
            (0.40, 1), (0.45, 0), (0.50, 1), (0.70, 1), (0.85, 1),
        ]
        cal = sf.IsotonicCalibrator.fit(samples)
        grid = [i / 20.0 for i in range(21)]
        preds = [cal.predict(x) for x in grid]
        for a, b in zip(preds, preds[1:]):
            self.assertLessEqual(a, b + 1e-12)
            self.assertTrue(0.0 <= a <= 1.0)

        restored = sf.IsotonicCalibrator.from_dict(cal.to_dict())
        for x in grid:
            self.assertAlmostEqual(cal.predict(x), restored.predict(x), places=12)

    def test_structural_skip_rules_force_d_rank_with_explicit_reasons(self):
        rows = _calibration_dataset(100)
        policy = sf.SelectionFilterPolicy.fit(
            rows,
            config=sf.FilterConfig(market='trifecta', points=6, prefer_seven_car=True),
        )
        sharp7 = _peaked_joint((1, 2, 3, 4, 5, 6, 7), 0.50)
        sharp9 = _peaked_joint((1, 2, 3, 4, 5, 6, 7, 8, 9), 0.50)
        uniform7 = _peaked_joint((1, 2, 3, 4, 5, 6, 7), 0.0)

        # 1. Missing lines -> D / SKIP_LINES_UNKNOWN
        res_missing = policy.evaluate_race(sharp7, {'race_id': '202611011101', 'field_size': 7, 'lines_known': False, 'line_contested': False})
        self.assertEqual(res_missing['rank'], 'D')
        self.assertEqual(res_missing['action'], 'SKIP')
        self.assertIn('SKIP_LINES_UNKNOWN', res_missing['skip_reasons'])

        # 2. Contested lines -> D / SKIP_LINES_CONTESTED
        res_contested = policy.evaluate_race(sharp7, {'race_id': '202611011102', 'field_size': 7, 'lines_known': True, 'line_contested': True})
        self.assertEqual(res_contested['rank'], 'D')
        self.assertIn('SKIP_LINES_CONTESTED', res_contested['skip_reasons'])

        # 3. 9-car field under 7-car priority -> D / SKIP_NINE_CAR_FIELD
        res_nine = policy.evaluate_race(sharp9, {'race_id': '202611011103', 'field_size': 9, 'lines_known': True, 'line_contested': False})
        self.assertEqual(res_nine['rank'], 'D')
        self.assertIn('SKIP_NINE_CAR_FIELD', res_nine['skip_reasons'])

        # 4. Uniform/chaotic entropy -> D / SKIP_HIGH_ENTROPY
        res_chaos = policy.evaluate_race(uniform7, {'race_id': '202611011104', 'field_size': 7, 'lines_known': True, 'line_contested': False})
        self.assertEqual(res_chaos['rank'], 'D')
        self.assertIn('SKIP_HIGH_ENTROPY', res_chaos['skip_reasons'])

        # 5. Clean sharp 7-car sole-nige race -> S rank (BET_PRIORITY)
        res_top = policy.evaluate_race(sharp7, {
            'race_id': '202611011105', 'field_size': 7, 'lines_known': True,
            'line_contested': False, 'is_sole_nige_race': True,
        })
        self.assertEqual(res_top['rank'], 'S')
        self.assertEqual(res_top['action'], 'BET_PRIORITY')
        self.assertEqual(res_top['skip_reasons'], [])
        self.assertIn('先行一車', res_top['reason_ja'])
        self.assertEqual(len(res_top['shortlist']), 6)

    def test_quantile_ranks_isolate_s_and_a_without_collapsing_to_low(self):
        cal_rows = _calibration_dataset(160, seed=101)
        eval_rows = _calibration_dataset(160, seed=202)

        for market, points in (('trifecta', 4), ('trifecta', 6), ('trifecta', 8), ('trifecta', 12), ('exacta', 2)):
            with self.subTest(market=market, points=points):
                cfg = sf.FilterConfig(market=market, points=points, prefer_seven_car=True)
                policy = sf.SelectionFilterPolicy.fit(cal_rows, config=cfg)

                # Round-trip JSON serialization must produce identical decisions
                restored = sf.SelectionFilterPolicy.from_dict(policy.to_dict())

                scored = []
                for joint, meta, hit in eval_rows:
                    d1 = policy.evaluate_race(joint, meta)
                    d2 = restored.evaluate_race(joint, meta)
                    self.assertEqual(d1, d2)
                    scored.append({
                        'rank': d1['rank'],
                        'raw_set_prob': d1['raw_set_prob'],
                        'calibrated_set_prob': d1['calibrated_set_prob'],
                        'points': points,
                        'hit': hit,
                        'payout_yen': 1200 if hit else 0,
                    })

                summary = sf.summarize_rank_performance(scored)
                # S and A must actually contain races (not collapsed into D/LOW)
                self.assertGreater(summary['S']['races'], 0)
                self.assertGreater(summary['A']['races'], 0)
                self.assertGreater(summary['D']['races'], 0)
                # Coverage across S/A/B/C/D sums to 1.0
                self.assertAlmostEqual(
                    sum(summary[r]['coverage'] for r in sf.RANKS),
                    1.0,
                    places=12,
                )
                # S+A calibrated probability must exceed ALL baseline
                self.assertGreater(
                    summary['S_PLUS_A']['mean_calibrated_prob'],
                    summary['ALL']['mean_calibrated_prob'],
                )
                self.assertIsNotNone(summary['S_PLUS_A']['hit_rate_ci95'])
                self.assertIsNotNone(summary['S_PLUS_A']['return_rate'])

    def test_ss_rank_requires_top1_agreement_and_expands_trifecta_shortlist_to_10(self):
        cal_rows = _calibration_dataset(n=120, seed=17)
        cfg = sf.FilterConfig(market='trifecta', points=6, ss_points=10, ss_quantile=0.95)
        policy = sf.SelectionFilterPolicy.fit(cal_rows, config=cfg)

        sharp = _peaked_joint((1, 2, 3, 4, 5, 6, 7), 0.55)
        base_meta = {
            'race_id': '202611223511',
            'field_size': 7,
            'lines_known': True,
            'line_contested': False,
            'is_sole_nige_race': True,
        }
        dec_ss = policy.evaluate_race(sharp, {**base_meta, 'learned_top1_agreement': True})
        self.assertEqual(dec_ss['rank'], 'SS')
        self.assertEqual(dec_ss['points'], 10)
        self.assertEqual(len(dec_ss['shortlist']), 10)
        self.assertIn('SSランク', dec_ss['reason_ja'])

        # Without multi-model top-1 agreement, the same sharp race stays S (6-ticket shortlist)
        dec_s = policy.evaluate_race(sharp, {**base_meta, 'learned_top1_agreement': False})
        self.assertEqual(dec_s['rank'], 'S')
        self.assertEqual(dec_s['points'], 6)
        self.assertEqual(len(dec_s['shortlist']), 6)


if __name__ == '__main__':
    unittest.main()

