"""Tests for odds-independent keirin_learned_order_v3: strict chronological non-leakage,
odds rejection, history/synergy features, and fit/predict/load_frozen roundtrip.
"""
from __future__ import annotations

import math
from pathlib import Path
import sqlite3
import tempfile
import unittest

from race_ai import keirin_learned_order_v3 as v3
from tests.test_keirin_learned_order_v2 import _make_7car_race


def _make_mini_archive(db_path: Path) -> None:
    con = sqlite3.connect(db_path)
    con.executescript("""
        CREATE TABLE results (
            race_date TEXT, venue_code TEXT, venue_name TEXT, rno INTEGER,
            kumiban INTEGER, rank INTEGER, is_incident INTEGER, racer_name TEXT,
            margin TEXT, agari REAL, sb_mark TEXT, fetched_at TEXT
        );
        CREATE TABLE line_predictions (
            race_date TEXT, venue_code TEXT, venue_name TEXT, rno INTEGER,
            line_no INTEGER, position_in_line INTEGER, line_size INTEGER,
            kumiban INTEGER, role TEXT, fetched_at TEXT
        );
    """)
    # Past runs on 2026-10-01 and 2026-10-02 (same venue '35' for meeting form!)
    # Rider A and Rider B rode in line 1 together and finished 1-2 on both days.
    for day, rk_a, rk_b, ag_a, inc_a in [
        ('20261001', 1, 2, 11.2, 0),
        ('20261002', 2, 1, 11.4, 0),
        ('20261003', 7, 6, 12.9, 1),  # SAME DAY as target race -> MUST NOT LEAK!
    ]:
        con.execute(
            'INSERT INTO results VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (day, '35', '平塚', 1, 1, rk_a, inc_a, '選手A', '', ag_a, 'B', ''),
        )
        con.execute(
            'INSERT INTO results VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (day, '35', '平塚', 1, 2, rk_b, 0, '選手B', '', 11.5, '', ''),
        )
        con.execute(
            'INSERT INTO line_predictions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (day, '35', '平塚', 1, 1, 1, 2, 1, '先行', ''),
        )
        con.execute(
            'INSERT INTO line_predictions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (day, '35', '平塚', 1, 1, 2, 2, 2, '番手', ''),
        )
    con.commit()
    con.close()


class LearnedOrderV3Tests(unittest.TestCase):
    def test_history_index_strictly_excludes_same_day_and_future_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'mini.db'
            _make_mini_archive(db)
            idx = v3.RiderHistoryIndex.build_from_archives([db])

            # Querying for 20261003 MUST only see 20261001 and 20261002 (NOT the 20261003 crash!)
            hf_a = idx.rider_features('選手A', '20261003', '35')
            self.assertAlmostEqual(hf_a['hist_recent5_avg_rank'], 1.5, places=6)
            self.assertAlmostEqual(hf_a['hist_recent5_agari_mean'], 11.3, places=6)
            self.assertAlmostEqual(hf_a['hist_recent5_b_rate'], 1.0, places=6)
            self.assertEqual(hf_a['hist_recent3_incident_flag'], 0.0)
            self.assertEqual(hf_a['hist_meeting_runs'], 2.0)
            self.assertAlmostEqual(hf_a['hist_venue_top2_rate'], 1.0, places=6)

            # Querying for 20261004 NOW sees the 20261003 incident flag
            hf_a_next = idx.rider_features('選手A', '20261004', '35')
            self.assertEqual(hf_a_next['hist_recent3_incident_flag'], 1.0)

            # Pair synergy between 選手A and 選手B before 20261003: 2/2 one-two finishes
            pn, prate = idx.pair_synergy('選手A', '選手B', '20261003')
            self.assertEqual(pn, 2)
            self.assertAlmostEqual(prate, (2 + 0.4) / (2 + 2.0), places=6)

    def test_v3_rejects_odds_fields_and_fits_predicts_roundtrip(self):
        card = _make_7car_race(race_id='202610033511', sole_nige=True)
        with self.assertRaises(ValueError):
            v3.context({**card, 'odds': {'1-2-3': 5.0}})

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'mini.db'
            _make_mini_archive(db)
            idx = v3.RiderHistoryIndex.build_from_archives([db])
            car_names = {1: '選手A', 2: '選手B', 3: '選手C', 4: '選手D', 5: '選手E', 6: '選手F', 7: '選手G'}

            examples = []
            for i in range(12):
                c = _make_7car_race(race_id=f'2026100335{i+1:02d}', sole_nige=(i % 2 == 0))
                enriched = idx.enrich_card(c, car_to_name=car_names)
                ctx = v3.context(enriched)
                examples.append((ctx, (1, 2, 3) if i % 2 == 0 else (2, 1, 3)))

            booster, manifest, tree_text = v3.fit(examples, num_rounds=8, min_data_in_leaf=2, threads=1)
            reloaded = v3.load_frozen(manifest, tree_text)
            joint = next(iter(v3.predict(reloaded, [examples[0][0]], temperature=1.0, threads=1)))
            self.assertEqual(len(joint.trifectas()), 7 * 6 * 5)
            self.assertAlmostEqual(sum(joint.trifectas().values()), 1.0, places=6)

    def test_follower_resilience_distinguishes_switcher_from_sink_with_leader(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'resilience.db'
            con = sqlite3.connect(db)
            con.executescript("""
                CREATE TABLE results (
                    race_date TEXT, venue_code TEXT, venue_name TEXT, rno INTEGER,
                    kumiban INTEGER, rank INTEGER, is_incident INTEGER, racer_name TEXT,
                    margin TEXT, agari REAL, sb_mark TEXT, fetched_at TEXT
                );
                CREATE TABLE line_predictions (
                    race_date TEXT, venue_code TEXT, venue_name TEXT, rno INTEGER,
                    line_no INTEGER, position_in_line INTEGER, line_size INTEGER,
                    kumiban INTEGER, role TEXT, fetched_at TEXT
                );
            """)
            # Across 5 past races, leader sank (rank=6):
            # Switcher (自力切替型) still finished 2nd every time; CoSinker (共倒れ型) finished 7th every time.
            for d_i in range(1, 6):
                ymd = f'2026100{d_i}'
                # Line 1: Leader1 sinks (6th), Switcher finishes 2nd
                con.execute('INSERT INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', (ymd, '35', '平塚', 1, 1, 6, 0, '先行1', '', 12.5, 'B', ''))
                con.execute('INSERT INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', (ymd, '35', '平塚', 1, 2, 2, 0, '切替番手', '', 11.4, '', ''))
                con.execute('INSERT INTO line_predictions VALUES (?,?,?,?,?,?,?,?,?,?)', (ymd, '35', '平塚', 1, 1, 1, 2, 1, '先行', ''))
                con.execute('INSERT INTO line_predictions VALUES (?,?,?,?,?,?,?,?,?,?)', (ymd, '35', '平塚', 1, 1, 2, 2, 2, '番手', ''))
                # Line 2: Leader2 sinks (5th), CoSinker also sinks (7th)
                con.execute('INSERT INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', (ymd, '35', '平塚', 1, 3, 5, 0, '先行2', '', 12.4, '', ''))
                con.execute('INSERT INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', (ymd, '35', '平塚', 1, 4, 7, 0, '共倒番手', '', 12.6, '', ''))
                con.execute('INSERT INTO line_predictions VALUES (?,?,?,?,?,?,?,?,?,?)', (ymd, '35', '平塚', 1, 2, 1, 2, 3, '先行', ''))
                con.execute('INSERT INTO line_predictions VALUES (?,?,?,?,?,?,?,?,?,?)', (ymd, '35', '平塚', 1, 2, 2, 2, 4, '番手', ''))
            con.commit()
            con.close()

            idx = v3.RiderHistoryIndex.build_from_archives([db])
            hf_sw = idx.rider_features('切替番手', '20261010', '35')
            hf_co = idx.rider_features('共倒番手', '20261010', '35')
            self.assertGreater(hf_sw['hist_leader_sink_top3_rate'], 0.65)
            self.assertLess(hf_co['hist_leader_sink_top3_rate'], 0.15)
            self.assertIn('自力切替型', v3.classify_follower_resilience_ja(hf_sw))
            self.assertIn('前依存・共倒れ注意', v3.classify_follower_resilience_ja(hf_co))

    def test_parse_kdreams_line_predictions_detects_seri(self):
        # Exact pattern from Seibuen 6R: 1-leader with contested followers ('競り')
        seri_rows = [
            ('20261209', '26', '西武園', 6, 1, 1, 5, 1, '先行', ''),
            ('20261209', '26', '西武園', 6, 1, 2, 5, 2, '競り', ''),
            ('20261209', '26', '西武園', 6, 1, 3, 5, 5, '競り', ''),
            ('20261209', '26', '西武園', 6, 1, 4, 5, 7, '競り', ''),
            ('20261209', '26', '西武園', 6, 1, 5, 5, 6, '競り', ''),
            ('20261209', '26', '西武園', 6, 2, 1, 2, 4, '自在', ''),
            ('20261209', '26', '西武園', 6, 2, 2, 2, 3, '追込', ''),
        ]
        groups, contested = v3.parse_kdreams_line_predictions(seri_rows, [1, 2, 3, 4, 5, 6, 7])
        self.assertIsNone(groups)
        self.assertTrue(contested)

        clean_rows = [
            ('20261209', '74', '高知', 7, 1, 1, 3, 1, '先行', ''),
            ('20261209', '74', '高知', 7, 1, 2, 3, 2, '追込', ''),
            ('20261209', '74', '高知', 7, 1, 3, 3, 5, '追込', ''),
            ('20261209', '74', '高知', 7, 2, 1, 2, 4, '自在', ''),
            ('20261209', '74', '高知', 7, 2, 2, 2, 3, '追込', ''),
        ]
        groups2, contested2 = v3.parse_kdreams_line_predictions(clean_rows, [1, 2, 3, 4, 5])
        self.assertEqual(groups2, [[1, 2, 5], [4, 3]])
        self.assertFalse(contested2)

    def test_v34_zubuzubu_and_contested_conditional_features(self):
        vg = v3.v2.load_venue_geometry()
        # Kochi (venue 74, 500m bank) zubuzubu scenario: 1-2-5 line, 1st=2 (bante), 2nd=5 (3rd), 3rd=1 (leader)
        card = {
            'race_id': '202612097407',
            'riders': [
                {'car': 1, 'style': 'NIGE', 'rider_class': 'A3', 'mark_rank': 1, 'points': 78.0, 'win_rate': 50.0, 'top2_rate': 70.0, 'top3_rate': 80.0, 'age': 24, 'gear': 3.92, 'h_count': 5, 'b_count': 8},
                {'car': 2, 'style': 'MARK', 'rider_class': 'A3', 'mark_rank': 2, 'points': 76.0, 'win_rate': 20.0, 'top2_rate': 50.0, 'top3_rate': 70.0, 'age': 35, 'gear': 3.92, 'h_count': 0, 'b_count': 0},
                {'car': 3, 'style': 'MARK', 'rider_class': 'A3', 'mark_rank': 4, 'points': 70.0, 'win_rate': 5.0, 'top2_rate': 15.0, 'top3_rate': 30.0, 'age': 40, 'gear': 3.92, 'h_count': 0, 'b_count': 0},
                {'car': 4, 'style': 'NIGE', 'rider_class': 'A3', 'mark_rank': 5, 'points': 71.0, 'win_rate': 10.0, 'top2_rate': 20.0, 'top3_rate': 35.0, 'age': 28, 'gear': 3.92, 'h_count': 2, 'b_count': 3},
                {'car': 5, 'style': 'MARK', 'rider_class': 'A3', 'mark_rank': 3, 'points': 73.0, 'win_rate': 10.0, 'top2_rate': 30.0, 'top3_rate': 50.0, 'age': 38, 'gear': 3.92, 'h_count': 0, 'b_count': 0},
            ],
            'line_groups': [[1, 2, 5], [4, 3]],
            'line_contested': False,
            'competition': 'A1_A2',
            'meeting_grade': 'F2',
            'round_stage': 'PRELIMINARY',
        }
        ctx = v3.context(card, venue_geometry=vg)
        # Stage 2 after bante (car 2, idx 1) wins 1st: car 5 (idx 4) should get positive zubuzubu_2nd_boost
        opts2, x2 = ctx.choices((1,))
        zub_idx = v3.FEATURES.index('zubuzubu_2nd_boost')
        car5_row = opts2.index(4)
        car1_row = opts2.index(0)
        self.assertGreater(float(x2[car5_row, zub_idx]), 1.0)
        self.assertEqual(float(x2[car1_row, zub_idx]), 0.0)

        # Stage 3 after bante (idx 1) + 3rd (idx 4): fading leader car 1 (idx 0) should get positive leader_fade_to_third_boost
        opts3, x3 = ctx.choices((1, 4))
        fade_idx = v3.FEATURES.index('leader_fade_to_third_boost')
        self.assertGreater(float(x3[opts3.index(0), fade_idx]), 1.0)
        self.assertEqual(float(x3[opts3.index(3), fade_idx]), 0.0)

        # Contested race: rival jiriki (car 4, NIGE) gets +1.0, markers get -1.0 for 2nd place
        contested_card = {**card, 'line_groups': None, 'line_contested': True}
        ctx_c = v3.context(contested_card, venue_geometry=vg)
        opts_c, x_c = ctx_c.choices((0,))
        c_idx = v3.FEATURES.index('contested_other_leader_2nd_boost')
        self.assertEqual(float(x_c[opts_c.index(3), c_idx]), 1.0)
        self.assertEqual(float(x_c[opts_c.index(1), c_idx]), -1.0)

        # v3.5 3rd-in-line breakthrough: car 5 (pos 3) gets positive third_tsukinuke_potential;
        # when car 5 (idx 4) wins 1st, same-line bante car 2 (idx 1) gets 1.0 and leader car 1 (idx 0) gets 0.6
        tsuk_idx = v3.BASE.index('third_tsukinuke_potential')
        self.assertGreater(float(ctx.static[4, tsuk_idx]), 0.5)
        self.assertEqual(float(ctx.static[0, tsuk_idx]), 0.0)
        opts_t, x_t = ctx.choices((4,))
        tw_idx = v3.FEATURES.index('third_win_to_same_line_2nd')
        self.assertAlmostEqual(float(x_t[opts_t.index(1), tw_idx]), 1.0)
        self.assertAlmostEqual(float(x_t[opts_t.index(0), tw_idx]), 0.6)
        self.assertEqual(float(x_t[opts_t.index(3), tw_idx]), 0.0)

    def test_v36_cross_line_and_solo_chain_features(self):
        vg = v3.v2.load_venue_geometry()
        # 2 two-car lines ([1,2], [3,4]) + 2 solo riders ([5], [6]) + 1 more line ([7]) -> test all chains
        card = {
            'race_id': '202612097408',
            'riders': [
                {'car': 1, 'style': 'NIGE', 'rider_class': 'A1', 'mark_rank': 1, 'points': 90.0, 'win_rate': 40.0, 'top2_rate': 60.0, 'top3_rate': 75.0, 'age': 25, 'gear': 3.92, 'h_count': 4, 'b_count': 6},
                {'car': 2, 'style': 'MARK', 'rider_class': 'A1', 'mark_rank': 2, 'points': 88.0, 'win_rate': 20.0, 'top2_rate': 45.0, 'top3_rate': 65.0, 'age': 34, 'gear': 3.92, 'h_count': 0, 'b_count': 0},
                {'car': 3, 'style': 'NIGE', 'rider_class': 'A1', 'mark_rank': 3, 'points': 89.0, 'win_rate': 35.0, 'top2_rate': 55.0, 'top3_rate': 70.0, 'age': 26, 'gear': 3.92, 'h_count': 3, 'b_count': 5},
                {'car': 4, 'style': 'MARK', 'rider_class': 'A1', 'mark_rank': 4, 'points': 87.0, 'win_rate': 18.0, 'top2_rate': 42.0, 'top3_rate': 60.0, 'age': 36, 'gear': 3.92, 'h_count': 0, 'b_count': 0},
                {'car': 5, 'style': 'ALLROUND', 'rider_class': 'A1', 'mark_rank': 5, 'points': 86.0, 'win_rate': 22.0, 'top2_rate': 40.0, 'top3_rate': 55.0, 'age': 29, 'gear': 3.92, 'h_count': 1, 'b_count': 2},
                {'car': 6, 'style': 'MAKURI', 'rider_class': 'A1', 'mark_rank': 6, 'points': 85.0, 'win_rate': 15.0, 'top2_rate': 35.0, 'top3_rate': 50.0, 'age': 28, 'gear': 3.92, 'h_count': 1, 'b_count': 1},
            ],
            'line_groups': [[1, 2], [3, 4], [5], [6]],
            'line_contested': False,
            'competition': 'A1_A2',
            'meeting_grade': 'F1',
            'round_stage': 'PRELIMINARY',
        }
        ctx = v3.context(card, venue_geometry=vg)
        sol_idx = v3.FEATURES.index('solo_chain_in_chaos')
        # Stage 2: 単騎-単騎 (1st=car5 idx4 -> cand=car6 idx5)
        opts_s2, x_s2 = ctx.choices((4,))
        self.assertGreater(float(x_s2[opts_s2.index(5), sol_idx]), 1.5)
        # Stage 3: 単騎-単騎-番手 / 単騎-単騎-先行 (1st=car5 idx4, 2nd=car6 idx5 -> cand=car2 idx1, car1 idx0)
        opts_s, x_s = ctx.choices((4, 5))
        self.assertGreater(float(x_s[opts_s.index(1), sol_idx]), 1.2)
        self.assertGreater(float(x_s[opts_s.index(0), sol_idx]), 1.0)

    def test_v37_h2h_b_hold_and_makuri_fail_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'h2h.db'
            con = sqlite3.connect(db)
            con.executescript("""
                CREATE TABLE results (
                    race_date TEXT, venue_code TEXT, venue_name TEXT, rno INTEGER,
                    kumiban INTEGER, rank INTEGER, is_incident INTEGER, racer_name TEXT,
                    margin TEXT, agari REAL, sb_mark TEXT, fetched_at TEXT
                );
                CREATE TABLE line_predictions (
                    race_date TEXT, venue_code TEXT, venue_name TEXT, rno INTEGER,
                    line_no INTEGER, position_in_line INTEGER, line_size INTEGER,
                    kumiban INTEGER, role TEXT, fetched_at TEXT
                );
            """)
            # Across 4 prior meetings:
            # 粘先行 takes B and finishes 1st/2nd every time (high B-hold, beats 垂捲り 4-0 in H2H)
            # 垂捲り is non-B leader (pos=1, no B) and fails to 6th every time (high makuri-fail)
            for d_i in range(1, 5):
                ymd = f'2026100{d_i}'
                con.execute('INSERT INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', (ymd, '35', '平塚', 1, 1, 1, 0, '粘先行', '', 11.4, 'B', ''))
                con.execute('INSERT INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', (ymd, '35', '平塚', 1, 2, 6, 0, '垂捲り', '', 12.1, '', ''))
                con.execute('INSERT INTO line_predictions VALUES (?,?,?,?,?,?,?,?,?,?)', (ymd, '35', '平塚', 1, 1, 1, 1, 1, '先行', ''))
                con.execute('INSERT INTO line_predictions VALUES (?,?,?,?,?,?,?,?,?,?)', (ymd, '35', '平塚', 1, 2, 1, 1, 2, '自在', ''))
            con.commit()
            con.close()

            idx = v3.RiderHistoryIndex.build_from_archives([db])
            self.assertEqual(idx.h2h_record('粘先行', '垂捲り', '20261010'), (4, 4))
            self.assertEqual(idx.h2h_record('垂捲り', '粘先行', '20261010'), (0, 4))
            hf_b = idx.rider_features('粘先行', '20261010', '35')
            hf_m = idx.rider_features('垂捲り', '20261010', '35')
            self.assertGreater(hf_b['hist_b_hold_top3_rate'], 0.70)
            self.assertGreater(hf_m['hist_makuri_fail_rate'], 0.70)


if __name__ == '__main__':
    unittest.main()

