"""Tests for scripts.keirin_mobile_daily_pipeline: end-to-end daily automation,
pre-odds fallback, S-rank 2-ticket dutching + over-bet EV cut, and rolling risk/history state.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from race_ai import keirin_ev_allocator as allocator
from race_ai import keirin_mobile_dashboard as dashboard
from scripts import keirin_mobile_daily_pipeline as pipeline
from tests.test_keirin_learned_order_v2 import _make_7car_race


def _sample_card(race_id: str, field_size: int = 7, *, lines_known: bool = True) -> dict:
    card = _make_7car_race(race_id=race_id, sole_nige=True)
    if field_size == 9:
        card['riders'] = list(card['riders']) + [
            {**card['riders'][-1], 'car': 8, 'points': 80.0, 'mark_rank': 8, 'style': 'MARK', 'h_count': 0, 'b_count': 0},
            {**card['riders'][-1], 'car': 9, 'points': 78.0, 'mark_rank': 9, 'style': 'MARK', 'h_count': 0, 'b_count': 0},
        ]
    if not lines_known:
        card['line_groups'] = None
    return card


class MobileDailyPipelineTests(unittest.TestCase):
    def test_end_to_end_live_cards_pre_odds_and_settled_modes(self):
        entries = [
            {
                'race_id': '202612083511',
                'venue_code': '35',
                'venue_name': '平塚',
                'race_no': 11,
                'race_title': 'Ｓ級特選',
                'grade_ja': 'G3',
                'cutoff_time_jst': '15:45',
                'card': _sample_card('202612083511', field_size=7, lines_known=True),
            },
            {
                'race_id': '202612083512',
                'venue_code': '35',
                'venue_name': '平塚',
                'race_no': 12,
                'race_title': '決勝（9車）',
                'grade_ja': 'G3',
                'cutoff_time_jst': '16:25',
                'card': _sample_card('202612083512', field_size=9, lines_known=False),
            },
        ]

        # 1. Morning pre-odds mode (odds_by_race=None)
        payload_am, risk_am, hist_am = pipeline.run_daily_pipeline(
            day_iso='2026-12-08',
            race_entries=entries,
            odds_by_race=None,
            results_by_race=None,
            updated_at_jst='2026-12-08 08:30 JST',
        )
        self.assertEqual(payload_am['counts']['total'], 2)
        # 9-car unknown-lines race must be D-rank SKIP
        r12 = next(r for r in payload_am['all_races'] if r['race_id'] == '202612083512')
        self.assertEqual(r12['rank'], 'D')
        self.assertEqual(r12['state_code'], 'skipped')
        # 7-car race should show provisional picks without crashing
        r11 = next(r for r in payload_am['all_races'] if r['race_id'] == '202612083511')
        self.assertEqual(r11['state_code'], 'open')
        self.assertEqual(risk_am['consecutive_losses'], 0)
        self.assertEqual(hist_am, [])
        # Strict 100%-Japanese sanitizer check
        dashboard._assert_clean_text(payload_am)

        # 2. Live odds + settled result mode -> updates rolling risk & daily history
        top_tickets = [p['ticket'] for p in r11['picks']]
        self.assertTrue(len(top_tickets) >= 1)
        odds_by_race = {'202612083511': {t: 18.0 for t in top_tickets}}
        results_by_race = {
            '202612083511': {'winning_combo': top_tickets[0], 'payout_yen': 1800},
        }
        payload_pm, risk_pm, hist_pm = pipeline.run_daily_pipeline(
            day_iso='2026-12-08',
            race_entries=entries,
            odds_by_race=odds_by_race,
            results_by_race=results_by_race,
            daily_history=[{'date': '2026-12-07', 'races': 3, 'hits': 2, 'stake_yen': 3000, 'payout_yen': 4200}],
            updated_at_jst='2026-12-08 17:00 JST',
        )
        r11_pm = next(r for r in payload_pm['all_races'] if r['race_id'] == '202612083511')
        self.assertEqual(r11_pm['state_code'], 'settled')
        self.assertTrue(r11_pm['hit'])
        self.assertGreater(r11_pm['payout_yen'], r11_pm['total_stake_yen'])
        self.assertEqual(risk_pm['consecutive_losses'], 0)
        self.assertGreater(risk_pm['cum_profit_yen'], 0)
        self.assertEqual(len(hist_pm), 2)
        self.assertEqual(hist_pm[0]['date'], '2026-12-08')
        dashboard._assert_clean_text(payload_pm)

    def test_cli_persists_dashboard_risk_state_and_history_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cards_path = tdir / 'cards.json'
            out_path = tdir / 'latest.json'
            risk_path = tdir / 'risk_state.json'
            hist_path = tdir / 'daily_history.json'

            cards_path.write_text(
                json.dumps([
                    {
                        'race_id': '202612083511',
                        'venue_code': '35',
                        'venue_name': '平塚',
                        'race_no': 11,
                        'race_title': 'Ｓ級特選',
                        'grade_ja': 'G3',
                        'cutoff_time_jst': '15:45',
                        'card': _sample_card('202612083511', field_size=7, lines_known=True),
                    }
                ], ensure_ascii=False),
                encoding='utf-8',
            )
            rc = pipeline.main([
                '--day', '2026-12-08',
                '--cards-json', str(cards_path),
                '--risk-state-json', str(risk_path),
                '--history-json', str(hist_path),
                '--out', str(out_path),
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(out_path.exists())
            self.assertTrue(risk_path.exists())
            self.assertTrue(hist_path.exists())
            loaded = json.loads(out_path.read_text(encoding='utf-8'))
            self.assertEqual(loaded['day_label_ja'], '2026年12月8日')
            dashboard._assert_clean_text(loaded)


if __name__ == '__main__':
    unittest.main()
