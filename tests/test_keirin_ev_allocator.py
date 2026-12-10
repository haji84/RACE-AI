"""Tests for keirin_ev_allocator: anti-torigami, Kelly caps, EV filtering, drawdown brake, and pre-odds fallback."""
import unittest

from race_ai import keirin_ev_allocator as alloc


def _decision(rank, play_style, shortlist, probs, cal_prob, reason_ja='判定理由'):
    return {
        'race_id': '202612081105',
        'market': 'trifecta',
        'points': len(shortlist),
        'rank': rank,
        'play_style': play_style,
        'play_style_ja': '堅実勝負（本命スジ決着）' if play_style == 'SOLID_SUJI' else '展開波乱狙い',
        'shortlist': shortlist,
        'shortlist_probs': probs,
        'calibrated_set_prob': cal_prob,
        'reason_ja': reason_ja,
    }


class EvAllocatorTests(unittest.TestCase):
    def test_solid_suji_equalizes_payouts_without_torigami_and_respects_cap(self):
        dec = _decision(
            'S', 'SOLID_SUJI',
            [[1, 5, 2], [1, 5, 4], [5, 1, 2], [1, 5, 3]],
            [0.28, 0.16, 0.14, 0.10],
            0.68,
        )
        odds = {'1-5-2': 5.5, '1-5-4': 9.8, '5-1-2': 11.5, '1-5-3': 16.0}
        cfg = alloc.AllocatorConfig(bankroll_yen=100_000, max_race_stake_yen=3_000, max_bankroll_fraction=0.03)
        res = alloc.allocate_race(dec, odds_map=odds, config=cfg)

        self.assertEqual(res['status'], 'ALLOCATED')
        self.assertGreater(res['total_stake_yen'], 0)
        self.assertLessEqual(res['total_stake_yen'], 3_000)
        self.assertGreaterEqual(res['synthetic_odds'], cfg.min_synthetic_odds)
        self.assertTrue(all(p['stake_yen'] % 100 == 0 for p in res['picks']))
        self.assertTrue(all(not p['is_torigami'] for p in res['picks']))
        self.assertTrue(all(p['expected_payout_yen'] >= res['total_stake_yen'] for p in res['picks']))

    def test_solid_suji_skips_inevitable_torigami(self):
        dec = _decision(
            'S', 'SOLID_SUJI',
            [[1, 2, 3], [1, 2, 4], [2, 1, 3]],
            [0.30, 0.20, 0.15],
            0.65,
        )
        # All odds super short -> synthetic odds < 1.0 even after pruning
        odds = {'1-2-3': 1.1, '1-2-4': 1.1, '2-1-3': 1.1}
        res = alloc.allocate_race(dec, odds_map=odds)
        self.assertIn(res['status'], ('SKIP_TORIGAMI', 'SKIP_LOW_EV'))
        self.assertEqual(res['total_stake_yen'], 0)
        self.assertEqual(res['picks'], [])

    def test_tactical_upset_filters_by_ev_threshold_and_applies_drawdown_brake(self):
        dec = _decision(
            'A', 'TACTICAL_UPSET',
            [[3, 5, 1], [3, 1, 5], [4, 1, 3], [5, 3, 1]],
            [0.15, 0.12, 0.10, 0.08],
            0.45,
        )
        # Ticket 4-1-3 has low odds (5.0 -> EV ~0.48) and must be excluded; others have EV >= 1.15
        odds = {'3-5-1': 18.0, '3-1-5': 24.0, '4-1-3': 5.0, '5-3-1': 32.0}
        cfg = alloc.AllocatorConfig(bankroll_yen=100_000, max_race_stake_yen=3_000, upset_min_ev=1.15)

        normal = alloc.allocate_race(dec, odds_map=odds, config=cfg, risk_state=alloc.RiskState(0, 0.0))
        self.assertEqual(normal['status'], 'ALLOCATED')
        chosen_tickets = {p['ticket'] for p in normal['picks']}
        self.assertNotIn('4-1-3', chosen_tickets)
        self.assertIn('3-5-1', chosen_tickets)
        self.assertIsNone(normal['safety_note_ja'])

        # 6 consecutive losses -> 50% lot reduction safety brake
        braked1 = alloc.allocate_race(dec, odds_map=odds, config=cfg, risk_state=alloc.RiskState(6, 0.10))
        self.assertEqual(braked1['risk_multiplier'], 0.50)
        self.assertIsNotNone(braked1['safety_note_ja'])
        self.assertLessEqual(braked1['total_stake_yen'], normal['total_stake_yen'])

        # 26% drawdown -> 25% lot reduction safety brake
        braked2 = alloc.allocate_race(dec, odds_map=odds, config=cfg, risk_state=alloc.RiskState(2, 0.26))
        self.assertEqual(braked2['risk_multiplier'], 0.25)
        self.assertLessEqual(braked2['total_stake_yen'], braked1['total_stake_yen'])

    def test_pre_odds_fallback_preserves_recommended_tickets_and_style(self):
        dec = _decision(
            'A', 'SOLID_SUJI',
            [[1, 7, 3], [7, 1, 3], [1, 7, 2], [7, 1, 2]],
            [0.20, 0.16, 0.10, 0.08],
            0.58,
        )
        res = alloc.allocate_race(dec, odds_map=None)
        self.assertEqual(res['status'], 'PRE_ODDS_PROVISIONAL')
        self.assertFalse(res['odds_available'])
        self.assertEqual(res['total_stake_yen'], 0)
        self.assertEqual(len(res['picks']), 4)
        self.assertIsNone(res['picks'][0]['odds'])
        self.assertIsNone(res['picks'][0]['ev'])
        self.assertIn('事前推奨', res['summary_ja'])

    def test_d_rank_skip_never_allocates_stake(self):
        dec = _decision('D', 'SKIP', [[1, 2, 3]], [0.10], 0.10, reason_ja='見送り（9車立て）')
        res = alloc.allocate_race(dec, odds_map={'1-2-3': 50.0})
        self.assertEqual(res['status'], 'SKIP')
        self.assertEqual(res['total_stake_yen'], 0)
        self.assertEqual(res['picks'], [])

    def test_simulate_stacking_roi_strategies_grid_dutch_and_bands(self):
        # Synthetic S-rank races where top-1 favorite hits with low payout (420 yen):
        # 6-ticket flat loses money (420/600=0.70), while 2-ticket flat or model-dutch makes profit!
        ranked = [
            ((1, 2, 3), 0.30),
            ((1, 2, 4), 0.16),
            ((2, 1, 3), 0.11),
            ((1, 3, 2), 0.08),
            ((2, 1, 4), 0.06),
            ((1, 2, 5), 0.05),
            ((3, 1, 2), 0.03),
            ((4, 1, 2), 0.02),
        ]
        rows = [
            {
                'race_id': f'20261101_01_{i:02d}',
                'rank': 'S',
                'play_style': 'SOLID_SUJI',
                'ranked_trifectas': ranked,
                'actual_payouts': {(1, 2, 3): 420},
            }
            for i in range(1, 5)
        ] + [
            {
                'race_id': f'20261102_01_{i:02d}',
                'rank': 'A',
                'play_style': 'TACTICAL_UPSET',
                'ranked_trifectas': ranked,
                'actual_payouts': {(2, 1, 3): 1800},
            }
            for i in range(1, 5)
        ]
        sim = alloc.simulate_stacking_roi_strategies(rows, dutch_race_budget_yen=1000)
        s_top2_flat = sim['rank_budget_grid']['S']['top2']['flat']
        s_top6_flat = sim['rank_budget_grid']['S']['top6']['flat']
        s_top6_dutch = sim['rank_budget_grid']['S']['top6']['model_dutch']
        self.assertEqual(s_top2_flat['races'], 4)
        self.assertGreater(s_top2_flat['roi'], s_top6_flat['roi'])
        self.assertGreater(s_top6_dutch['roi'], s_top6_flat['roi'])
        # Mid-prob band (0.08<=p<0.15) contains (2,1,3) with 1800 payout on 4 of 8 races -> strong ROI
        mid_band = sim['probability_band_ticket_roi']['all_races_top12']['0.08<=p<0.15_solid']
        self.assertGreater(mid_band['tickets'], 0)
        self.assertGreater(mid_band['roi'], 1.0)
        self.assertIn('hybrid_S2_A6_dutch', sim['portfolio_strategies'])

    def test_empirical_defaults_s_rank_two_ticket_cap_and_overbet_ev_cut(self):
        cfg = alloc.AllocatorConfig()
        self.assertEqual(cfg.s_rank_max_tickets, 2)
        self.assertEqual(cfg.a_rank_max_tickets, 6)
        self.assertEqual(cfg.solid_min_ev, 1.00)
        self.assertEqual(cfg.min_synthetic_odds, 1.25)

        # S-rank with 6 shortlist candidates must be capped to top-2 dutching by default
        dec_s = _decision(
            'S', 'SOLID_SUJI',
            [[1, 5, 2], [1, 5, 4], [5, 1, 2], [1, 5, 3], [5, 1, 4], [1, 2, 5]],
            [0.28, 0.16, 0.10, 0.06, 0.04, 0.04],
            0.68,
        )
        odds_s = {
            '1-5-2': 5.5, '1-5-4': 9.8, '5-1-2': 14.0,
            '1-5-3': 22.0, '5-1-4': 30.0, '1-2-5': 35.0,
        }
        res_s = alloc.allocate_race(dec_s, odds_map=odds_s)
        self.assertEqual(res_s['status'], 'ALLOCATED')
        self.assertEqual(len(res_s['picks']), 2)
        self.assertEqual(res_s['recommended_max_tickets'], 2)
        self.assertIn('2点', res_s['allocation_policy_ja'])

        # Over-bet favorite (prob=0.28, odds=3.0 -> conservative_ev = 0.28*3.0*0.95 = 0.798 < 1.00) is cut
        odds_overbet = {'1-5-2': 3.0, '1-5-4': 9.8}
        res_cut = alloc.allocate_race(dec_s, odds_map=odds_overbet)
        self.assertEqual(res_cut['status'], 'ALLOCATED')
        self.assertEqual([p['ticket'] for p in res_cut['picks']], ['1-5-4'])


if __name__ == '__main__':
    unittest.main()


