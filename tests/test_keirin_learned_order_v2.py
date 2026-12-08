"""Unit and end-to-end tests for keirin_learned_order_v2, project_v2, and v2 study."""
from hashlib import sha256
from itertools import permutations
from pathlib import Path
import random
import sqlite3
import tempfile
import unittest

import numpy as np

from race_ai import keirin_learned_official_inputs as inputs
from race_ai import keirin_learned_order as order_v1
from race_ai import keirin_learned_order_v2 as order_v2
from scripts import keirin_learned_order_v2_study as study_v2
from tests.test_keirin_learned_official_inputs import _original


def _make_7car_race(race_id='202608011101', *, sole_nige=True, line_groups=None, contested=False):
    styles = {1: 'NIGE', 2: 'MARK', 3: 'MARK', 4: 'ALLROUND', 5: 'SASHI', 6: 'MARK', 7: 'ALLROUND'}
    if not sole_nige:
        styles[4] = 'NIGE'
    points = {1: 96.0, 2: 94.0, 3: 88.0, 4: 91.0, 5: 89.0, 6: 84.0, 7: 86.0}
    riders = [
        dict(
            car=car,
            mark_rank=car if car <= 4 else 8,
            points=points[car],
            win_rate=30.0 - car * 3.0,
            top2_rate=55.0 - car * 4.0,
            top3_rate=72.0 - car * 4.0,
            age=25 + car,
            gear=3.92 if car != 7 else None,
            h_count=6 if styles[car] == 'NIGE' else 0,
            b_count=8 if styles[car] == 'NIGE' else 1,
            style=styles[car],
            rider_class='A1',
        )
        for car in range(1, 8)
    ]
    if line_groups is None and not contested:
        line_groups = [[1, 2, 3], [4, 5], [6], [7]]
    return dict(
        race_id=race_id,
        riders=riders,
        line_groups=line_groups,
        line_contested=contested,
        competition='A1_A2',
        meeting_grade='F1',
        round_stage='PRELIMINARY',
    )


def _build_synthetic_archive(db_path: Path):
    """Create a tiny chronological SQLite archive across TRAIN, CALIBRATE, EVALUATE windows."""
    rng = random.Random(20261208)
    schema = """
    CREATE TABLE races (
        race_date TEXT, venue_code TEXT, rno INTEGER,
        is_girls INTEGER, grade TEXT, race_type TEXT
    );
    CREATE TABLE entries (
        race_date TEXT, venue_code TEXT, rno INTEGER,
        kumiban INTEGER, kyu TEXT, racer_class TEXT, kyaku_shitsu TEXT,
        forecast_mark TEXT, keisoku_tokuten REAL,
        recent_win_rate REAL, recent_2rentai_rate REAL, recent_3rentai_rate REAL,
        age INTEGER, gear_ratio REAL, h_count INTEGER, b_count INTEGER
    );
    CREATE TABLE line_predictions (
        race_date TEXT, venue_code TEXT, rno INTEGER,
        kumiban INTEGER, line_no INTEGER, position_in_line INTEGER,
        line_size INTEGER, role TEXT
    );
    CREATE TABLE payouts (
        race_date TEXT, venue_code TEXT, rno INTEGER,
        bet_type TEXT, combination TEXT, payout INTEGER, fetched_at TEXT
    );
    """
    windows = [
        # (days, races_per_day, fetched_date)
        (['20260901', '20260902', '20260903'], 8, '2026-09-10T12:00:00'),
        (['20261005', '20261006', '20261007'], 8, '2026-10-15T12:00:00'),
        (['20261102', '20261103', '20261104'], 8, '2026-11-10T12:00:00'),
    ]
    venues = ['11', '24', '31', '42', '75']
    marks = ['◎', '○', '▲', '△', '', '', '', '', '']

    with sqlite3.connect(db_path) as con:
        con.executescript(schema)
        for days, per_day, fetched_at in windows:
            for day in days:
                for rno in range(1, per_day + 1):
                    venue = venues[(rno + int(day[-1])) % len(venues)]
                    n_cars = 9 if rno == per_day else 7
                    contested = (rno == per_day - 1)
                    con.execute(
                        'INSERT INTO races VALUES (?,?,?,?,?,?)',
                        (day, venue, rno, 0, 'F1' if rno % 2 else 'F2', 'A級予選'),
                    )
                    # Strongest riders near car 1-3 with slight noise so model learns genuine signal
                    base_pts = sorted([82.0 + rng.uniform(0, 18.0) for _ in range(n_cars)], reverse=True)
                    cars = list(range(1, n_cars + 1))
                    rng.shuffle(cars)
                    pts_by_car = {c: p for c, p in zip(cars, base_pts)}

                    if n_cars == 7:
                        groups = [cars[:3], cars[3:5], [cars[5]], [cars[6]]]
                    else:
                        groups = [cars[:3], cars[3:6], cars[6:9]]

                    sole_nige = (rno % 2 == 1)
                    style_by_car = {}
                    for g_idx, grp in enumerate(groups):
                        for pos, c in enumerate(grp):
                            if pos == 0 and (g_idx == 0 or not sole_nige):
                                style_by_car[c] = '逃'
                            elif pos == 0:
                                style_by_car[c] = '両'
                            else:
                                style_by_car[c] = '追'

                    ranked_by_pts = sorted(cars, key=lambda c: -pts_by_car[c])
                    mark_by_car = {c: marks[i] for i, c in enumerate(ranked_by_pts)}

                    for c in range(1, n_cars + 1):
                        pt = pts_by_car[c]
                        con.execute(
                            'INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                            (
                                day, venue, rno, c, '115期', 'A1', style_by_car[c],
                                mark_by_car[c], round(pt, 2),
                                round(max(1.0, (pt - 78.0) * 1.8), 1),
                                round(max(5.0, (pt - 75.0) * 2.5), 1),
                                round(max(10.0, (pt - 72.0) * 3.0), 1),
                                28 + c, 3.92,
                                5 if style_by_car[c] == '逃' else 0,
                                7 if style_by_car[c] == '逃' else 1,
                            ),
                        )

                    for lno, grp in enumerate(groups, 1):
                        for pos, c in enumerate(grp, 1):
                            role = '競り' if (contested and lno == 1 and pos == 2) else ('先行' if pos == 1 else '番手')
                            con.execute(
                                'INSERT INTO line_predictions VALUES (?,?,?,?,?,?,?,?)',
                                (day, venue, rno, c, lno, pos, len(grp), role),
                            )

                    # Sample realistic finish favoring top line & sole-nige leader/follower
                    scores = {}
                    for lno, grp in enumerate(groups):
                        for pos, c in enumerate(grp):
                            bonus = 4.0 if (sole_nige and lno == 0 and pos in (0, 1)) else 0.0
                            scores[c] = pts_by_car[c] + bonus + rng.gauss(0, 3.5)
                    top3 = sorted(cars, key=lambda c: -scores[c])[:3]
                    con.execute(
                        'INSERT INTO payouts VALUES (?,?,?,?,?,?,?)',
                        (day, venue, rno, '3連単', f'{top3[0]}-{top3[1]}-{top3[2]}', 1450, fetched_at),
                    )
                    con.execute(
                        'INSERT INTO payouts VALUES (?,?,?,?,?,?,?)',
                        (day, venue, rno, '2車単', f'{top3[0]}-{top3[1]}', 540, fetched_at),
                    )


class LearnedOrderV2Tests(unittest.TestCase):
    def test_v1_module_is_byte_for_byte_unchanged(self):
        v1_path = Path(order_v1.__file__)
        expected = '9fb5de6869ba081e85074b1fed39f2f0dac3542905804a41e999de330f55655e'
        self.assertEqual(sha256(v1_path.read_bytes()).hexdigest(), expected)

    def test_venue_geometry_loads_all_43_velodromes(self):
        geometry = order_v2.load_venue_geometry()
        self.assertEqual(len(geometry), 43)
        self.assertIn('11', geometry)
        self.assertAlmostEqual(geometry['11']['circumference_m'], 400.0)
        self.assertAlmostEqual(geometry['11']['straight_m'], 51.3)

    def test_tactical_line_sole_nige_and_bank_features(self):
        race = _make_7car_race(race_id='202608011101', sole_nige=True)
        ctx = order_v2.context(race)
        idx = {name: i for i, name in enumerate(order_v2.BASE)}

        self.assertEqual(ctx.static.shape, (7, len(order_v2.BASE)))
        self.assertTrue(ctx.meta['lines_known'])
        self.assertTrue(ctx.meta['is_sole_nige_race'])
        self.assertEqual(ctx.meta['field_size'], 7)

        # Car 1 is leader of sole-nige 3-car line [1, 2, 3]
        self.assertEqual(ctx.static[0, idx['is_line_leader']], 1.0)
        self.assertEqual(ctx.static[0, idx['is_solo']], 0.0)
        self.assertEqual(ctx.static[0, idx['is_sole_nige_race']], 1.0)
        self.assertEqual(ctx.static[0, idx['is_sole_nige_line']], 1.0)
        self.assertEqual(ctx.static[0, idx['nige_leader_count']], 1.0)
        self.assertEqual(ctx.static[0, idx['multi_line_count']], 2.0)
        self.assertEqual(ctx.static[0, idx['solo_count_in_race']], 2.0)
        self.assertTrue(np.isnan(ctx.static[0, idx['predecessor_points_gap']]))
        self.assertAlmostEqual(ctx.static[0, idx['successor_points_gap']], 2.0, places=5)  # 96 - 94

        # Car 2 is 2nd in sole-nige line [1, 2, 3]; leader_style == NIGE
        self.assertEqual(ctx.static[1, idx['is_line_second']], 1.0)
        self.assertEqual(ctx.static[1, idx['is_sole_nige_line']], 1.0)
        self.assertEqual(ctx.static[1, idx['leader_style']], float(order_v2.STYLE.index('NIGE')))
        self.assertAlmostEqual(ctx.static[1, idx['predecessor_points_gap']], -2.0, places=5)  # 94 - 96

        # Car 4 leads [4, 5] with ALLROUND style -> NOT sole nige line
        self.assertEqual(ctx.static[3, idx['is_sole_nige_race']], 1.0)
        self.assertEqual(ctx.static[3, idx['is_sole_nige_line']], 0.0)

        # Car 7 is solo and has gear=None -> gear_missing == 1.0
        self.assertEqual(ctx.static[6, idx['is_solo']], 1.0)
        self.assertEqual(ctx.static[6, idx['gear_missing']], 1.0)
        self.assertEqual(ctx.static[0, idx['gear_missing']], 0.0)

        # Bank geometry (venue 11 = Hakodate: 400m, straight 51.3m)
        self.assertAlmostEqual(ctx.static[0, idx['bank_circumference_m']], 400.0, places=4)
        self.assertAlmostEqual(ctx.static[0, idx['bank_straight_m']], 51.3, places=4)
        self.assertAlmostEqual(ctx.static[1, idx['straight_x_role']], 51.3 * 2.0, places=3)
        self.assertEqual(ctx.static[0, idx['is_short_bank']], 0.0)
        self.assertEqual(ctx.static[0, idx['is_long_bank']], 0.0)

        # Multi-nige race disables is_sole_nige_race
        multi = order_v2.context(_make_7car_race(sole_nige=False))
        self.assertFalse(multi.meta['is_sole_nige_race'])
        self.assertEqual(multi.static[0, idx['nige_leader_count']], 2.0)
        self.assertEqual(multi.static[0, idx['is_sole_nige_race']], 0.0)

    def test_conditional_tactical_features_for_follower_leader_and_sweep(self):
        ctx = order_v2.context(_make_7car_race(sole_nige=True))
        fidx = {name: i for i, name in enumerate(order_v2.FEATURES)}

        # Prefix = (car 1 idx=0) -> car 2 (idx=1) is direct follower; car 4 (idx=3) is other line leader
        options, mat = ctx.choices((0,))
        pos_car2 = options.index(1)
        pos_car4 = options.index(3)
        self.assertEqual(mat[pos_car2, fidx['is_direct_follower_of_first']], 1.0)
        self.assertEqual(mat[pos_car2, fidx['is_direct_leader_of_first']], 0.0)
        self.assertEqual(mat[pos_car4, fidx['is_other_line_leader_vs_first']], 1.0)

        # Prefix = (car 2 idx=1) -> car 1 (idx=0) is direct leader of 1st (差され残り)
        options2, mat2 = ctx.choices((1,))
        pos_car1 = options2.index(0)
        self.assertEqual(mat2[pos_car1, fidx['is_direct_leader_of_first']], 1.0)

        # Prefix = (car 1 idx=0, car 2 idx=1) -> car 3 (idx=2) completes same-line 1-2-3 sweep
        options3, mat3 = ctx.choices((0, 1))
        pos_car3 = options3.index(2)
        pos_car4_3 = options3.index(3)
        self.assertEqual(mat3[pos_car3, fidx['same_line_first_and_second']], 1.0)
        self.assertEqual(mat3[pos_car4_3, fidx['same_line_first_and_second']], 0.0)

    def test_contested_or_missing_lines_and_leakage_field_rejection(self):
        contested = _make_7car_race(line_groups=None, contested=True)
        ctx = order_v2.context(contested)
        self.assertFalse(ctx.meta['lines_known'])
        self.assertTrue(ctx.meta['line_contested'])
        self.assertTrue(np.isnan(ctx.static[:, order_v2.FEATURES.index('line_role')]).all())

        # Reject any leakage fields (finish_rank, odds)
        bad_rider = _make_7car_race()
        bad_rider['riders'][0]['finish_rank'] = 1
        with self.assertRaises(ValueError):
            order_v2.context(bad_rider)

        bad_race = _make_7car_race()
        bad_race['odds'] = {'1-2-3': 5.0}
        with self.assertRaises(ValueError):
            order_v2.context(bad_race)

    def test_project_v2_preserves_hb_optional_gear_and_bank_geometry(self):
        extra = (
            '<table><tr><th>年齢</th><td>29歳</td></tr>'
            '<tr><th>2連対率</th><td>42.0%</td></tr>'
            '<tr><th>3連対率</th><td>64.5%</td></tr>'
            '<tr><th>ギヤ倍数</th><td>3.77</td></tr></table>'
        ).encode()
        payload, admitted = _original(extra=extra)

        # v1 project() remains untouched (gear stays None, no h_count/b_count)
        v1_card = inputs.project(payload, admitted)
        self.assertTrue(all(r['gear'] is None for r in v1_card['riders']))
        self.assertNotIn('h_count', v1_card['riders'][0])

        # v2 project_v2() preserves h_count, b_count, labelled gear, and bank_geometry
        v2_card = inputs.project_v2(payload, admitted)
        self.assertIn('bank_geometry', v2_card)
        self.assertFalse(v2_card['line_contested'])
        for r_v2, r_snap in zip(v2_card['riders'], admitted['snapshot']['riders'], strict=True):
            self.assertEqual(r_v2['h_count'], r_snap['h_count'])
            self.assertEqual(r_v2['b_count'], r_snap['b_count'])
        gears = [r['gear'] for r in v2_card['riders'] if r['gear'] is not None]
        self.assertEqual(gears, [3.77])
        avail = inputs.availability_v2(v2_card)
        self.assertEqual(avail['h_count'], 7)
        self.assertEqual(avail['b_count'], 7)
        self.assertEqual(avail['gear'], 1)
        # Fixture uses synthetic venue code '98' not in the 43 real velodromes -> None (never fabricated)
        self.assertEqual(avail['bank_geometry'], 0)
        self.assertIsNone(v2_card['bank_geometry'])

        # With matching venue geometry supplied, bank_geometry binds and flows into v2.context()
        v2_with_bank = inputs.project_v2(
            payload,
            admitted,
            venue_geometry={'98': {'circumference_m': 333.0, 'straight_m': 40.0, 'cant_deg': 33.5, 'home_width_m': 9.5}},
        )
        self.assertEqual(inputs.availability_v2(v2_with_bank)['bank_geometry'], 1)
        ctx = order_v2.context(v2_with_bank)
        self.assertEqual(len(ctx.cars), 7)
        self.assertEqual(ctx.meta['bank_circumference_m'], 333.0)
        self.assertEqual(ctx.static[0, order_v2.BASE.index('is_short_bank')], 1.0)

    def test_end_to_end_v2_study_fit_calibrate_freeze_and_paired_compare(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'synthetic_keirin.db'
            out_dir = root / 'private_out'
            out_dir.mkdir(mode=0o700)
            _build_synthetic_archive(db_path)

            report = study_v2.run(
                [db_path],
                out_dir,
                threads=1,
                allow_unpinned=True,
                train_window=('20260901', '20260929'),
                calibrate_window=('20261001', '20261029'),
                evaluate_window=('20261101', '20261122'),
                train_results_before='20260930',
                calibration_results_before='20261031',
                v1_num_rounds=8,
                v2_num_rounds=10,
                min_data_in_leaf=4,
            )

            self.assertEqual(report['schema'], study_v2.SCHEMA)
            self.assertEqual(report['coverage']['trifecta_settled'], 24)
            self.assertEqual(report['coverage']['exacta_settled'], 24)

            # Verify paired metrics for all target ticket counts 1, 2, 4, 6, 8, 9, 12
            tri = report['v1_vs_v2_paired']['trifecta']
            for k in (1, 2, 4, 6, 8, 9, 12):
                self.assertIn(f'Hit@{k}', tri['hit_rates'])
                self.assertEqual(tri['hit_rates'][f'Hit@{k}']['races'], 24)
                self.assertIsNotNone(tri['hit_rates'][f'Hit@{k}']['diff_ci95'])
            self.assertIsNotNone(tri['v2_mean_log_loss'])
            self.assertIsNotNone(tri['v2_mean_multiclass_brier'])

            # Verify S/A/B/C/D rank evaluation tables exist for 4, 6, 8, 12 & exacta 1, 2
            for series in ('trifecta_top4', 'trifecta_top6', 'trifecta_top8', 'trifecta_top12',
                           'exacta_top1', 'exacta_top2'):
                self.assertIn(series, report['rank_selection'])
                table = report['rank_selection'][series]
                self.assertEqual(table['ALL']['races'], 24)
                # 9-car + contested races must be routed to D (SKIP)
                self.assertGreaterEqual(table['D']['races'], 6)
                self.assertEqual(
                    sum(table[r]['races'] for r in ('S', 'A', 'B', 'C', 'D')),
                    24,
                )

            # Verify frozen v2 model reloads identically via load_frozen
            manifest = report['v2_model']
            tree_text = (out_dir / 'trees-v2.txt').read_text(encoding='utf-8')
            reloaded, temp = order_v2.load_frozen(manifest, tree_text)
            self.assertEqual(reloaded.feature_name(), list(order_v2.FEATURES))
            self.assertAlmostEqual(temp, manifest['calibration']['temperature'])

            # Predict on a single 7-car race and check valid joint distribution
            sample_ctx = order_v2.context(_make_7car_race())
            joint, = order_v2.predict(reloaded, [sample_ctx], temperature=temp, threads=1)
            self.assertEqual(set(joint.trifectas()), set(permutations(sample_ctx.cars, 3)))
            self.assertAlmostEqual(sum(joint.trifectas().values()), 1.0, places=6)


if __name__ == '__main__':
    unittest.main()
