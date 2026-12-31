"""Unit tests for Keirin v4.6 Deep Chaos Module (Pillars #2 through #8)."""
from __future__ import annotations

from race_ai import keirin_v46_deep_chaos as v46


def test_same_day_venue_bias_and_odds_drops():
    races = [
        {'venue_name': '立川', 'rno': 1, 'line_groups': [[1, 2], [3, 4], [5, 6, 7]],
         'settlement': {'tri_combo': '3-1-5', 'kimarite': '差し'}},
        {'venue_name': '立川', 'rno': 2, 'line_groups': [[1, 2], [3, 4], [5, 6, 7]],
         'settlement': {'tri_combo': '5-3-2', 'kimarite': '差し'}},
        {'venue_name': '立川', 'rno': 3, 'line_groups': [[1, 2], [3, 4], [5, 6, 7]],
         'settlement': {'tri_combo': '2-5-1', 'kimarite': '差し'}},
        # Later race (rno 8) must NOT leak into rno 5
        {'venue_name': '立川', 'rno': 8, 'line_groups': [[1, 2], [3, 4]],
         'settlement': {'tri_combo': '1-2-3', 'kimarite': '逃げ'}},
    ]
    bias = v46.compute_same_day_venue_bias(races, '立川', current_rno=5)
    assert bias['n'] == 3
    assert bias['n_kim'] == 3
    assert bias['day_cross_rate'] > 0.70
    assert 'スジ違い多発' in bias['label']

    # When kimarite is missing (e.g. harailist-only settlement), sashi/nige stay at neutral prior
    no_kim_races = [
        {'venue_name': '武雄', 'rno': i, 'line_groups': [[1, 2], [3, 4], [5, 6]],
         'settlement': {'tri_combo': '3-1-5', 'kimarite': ''}}
        for i in (1, 2, 3, 4)
    ]
    bias_nk = v46.compute_same_day_venue_bias(no_kim_races, '武雄', current_rno=6)
    assert bias_nk['n'] == 4 and bias_nk['n_kim'] == 0
    assert bias_nk['day_sashi_rate'] == 0.45
    assert bias_nk['day_nige_rate'] == 0.25

    drops = v46.track_live_odds_drops(
        prev_odds_2t={'1-2': 5.0, '4-7': 45.0},
        curr_odds_2t={'1-2': 4.8, '4-7': 18.0},
        prev_odds_3t={'4-7-2': 180.0},
        curr_odds_3t={'4-7-2': 75.0},
    )
    assert len(drops) == 2
    assert drops[0]['combo'] == '4-7' and drops[0]['ratio'] == 2.5


def test_bank_perimeter_and_timeband():
    assert v46.get_bank_perimeter('大宮') == 500
    assert v46.get_bank_perimeter('松戸') == 333
    assert v46.get_bank_perimeter('立川') == 400
    assert v46.get_timeband_code('ミッドナイト競輪', '21:10') == 2
    assert v46.get_timeband_code('F2ナイター', '18:30') == 1
    assert v46.get_timeband_code('モーニング7', '09:00') == 3


def test_v46_deep_chaos_end_to_end_with_bundle():
    bundle = v46.load_v46_deep_bundle()
    assert bundle is not None
    assert len(bundle.riders) >= 2000
    assert len(bundle.pairs) >= 10000
    assert len(bundle.h2h) >= 30000

    # Pick real rider names from bundle to exercise synergy/profile lookup
    sample_names = list(bundle.riders.keys())[:7]
    car_to_name = {i + 1: sample_names[i] for i in range(7)}

    card = {
        'venue_name': '大宮',
        'title': 'ミッドナイト競輪',
        'race_type': 'A級特選',
        'cutoff_jst': '21:20',
        'is_girls': False,
        'line_groups': [[1, 2], [3, 4], [5, 6], [7]],
        'riders': [
            {'car': i + 1, 'name': sample_names[i], 'points': 88.0 - i * 0.3,
             'style': ('逃' if i in (0, 2, 4) else '追'), 'gear': 3.92 + (0.08 if i == 0 else 0.0)}
            for i in range(7)
        ],
    }
    cars = list(range(1, 8))
    base_tri = {}
    for a in cars:
        for b in cars:
            if b == a:
                continue
            for c in cars:
                if c in (a, b):
                    continue
                base_tri[(a, b, c)] = (10 - a) * (9 - b) * (8 - c)
    s = sum(base_tri.values())
    base_tri = {k: v / s for k, v in base_tri.items()}

    res = v46.enhance_race_with_v46_deep_chaos(
        base_tri=base_tri,
        card=card,
        car_to_name=car_to_name,
        same_day_bias={'n': 4, 'day_sashi_rate': 0.65, 'day_nige_rate': 0.15, 'day_cross_rate': 0.65, 'label': '本日大宮スジ違い多発(3/4R)'},
        odds_drop_alerts=[{'bet': '2車単', 'combo': '5-7', 'prev': 40.0, 'curr': 16.0, 'ratio': 2.5, 'label': '2車単5-7(40.0→16.0倍/2.5x急落)'}],
        bundle=bundle,
    )
    assert res['verdict_code'] in ('PLAY', 'CAUTIOUS', 'KEN')
    assert 0.0 < res['readable_pct'] < 100.0
    assert res['nn_top1_car'] in cars
    assert abs(sum(res['refined_tri'].values()) - 1.0) < 1e-6
    assert any('ミッドナイト' in t for t in res['deep_tags'])


def test_ev_selection_and_kelly_plan():
    # 12 tickets with generous live 3連単 odds -> EV_STRONG and exact budget conservation
    tri = {(1, 2, c): 0.04 for c in range(3, 8)}
    tri.update({(2, 1, c): 0.03 for c in range(3, 8)})
    tri.update({(3, 1, 2): 0.025, (3, 2, 1): 0.025})
    odds_3t = {f'{a}-{b}-{c}': (45.0 if a == 1 else 35.0) for (a, b, c) in tri}

    res = v46.compute_ev_selection_and_kelly_plan(tri, odds_3t=odds_3t, k=12, budget=2400)
    assert res['available'] is True
    assert res['ev_code'] == 'EV_STRONG'
    assert res['budget'] == 2400
    assert len(res['kelly_plan']) == 12
    assert sum(x['stake'] for x in res['kelly_plan']) == 2400
    assert all(x['stake'] >= 100 and x['stake'] % 100 == 0 for x in res['kelly_plan'])
    # Higher prob x EV ticket gets larger stake than lower ticket
    assert res['kelly_plan'][0]['stake'] > res['kelly_plan'][-1]['stake']

    # Low odds -> EV_LOW
    low_odds = {f'{a}-{b}-{c}': 12.0 for (a, b, c) in tri}
    res_low = v46.compute_ev_selection_and_kelly_plan(tri, odds_3t=low_odds, k=12, budget=2400)
    assert res_low['ev_code'] == 'EV_LOW'


def test_v50_core_calibration():
    v50_bundle = v46.load_v50_core_bundle()
    assert v50_bundle is not None
    v46_bundle = v46.load_v46_deep_bundle()
    assert v46_bundle is not None

    sample_names = list(v46_bundle.riders.keys())[:7]
    car_to_name = {i + 1: sample_names[i] for i in range(7)}
    card = {
        'venue_name': '立川',
        'title': 'F1 ナイター',
        'race_type': 'S級特選',
        'cutoff_jst': '18:30',
        'weather': '晴',
        'wind_speed': '3.5m',
        'is_girls': False,
        'line_groups': [[1, 2], [3, 4], [5, 6], [7]],
        'riders': [
            {'car': i + 1, 'name': sample_names[i], 'points': 105.0 - i * 1.2,
             'style': ('逃' if i in (0, 2) else ('両' if i == 4 else '追')),
             'gear': 3.92}
            for i in range(7)
        ],
    }
    cars = list(range(1, 8))
    base_tri = {}
    for a in cars:
        for b in cars:
            if b == a:
                continue
            for c in cars:
                if c in (a, b):
                    continue
                base_tri[(a, b, c)] = (10 - a) * (9 - b) * (8 - c)
    s = sum(base_tri.values())
    base_tri = {k: v / s for k, v in base_tri.items()}

    calibrated = v46.apply_v50_core_calibration(
        base_tri,
        card,
        car_to_name,
        same_day_bias={'n': 5, 'day_sashi_rate': 0.60, 'day_nige_rate': 0.20, 'day_cross_rate': 0.55},
        v46_bundle=v46_bundle,
        v50_bundle=v50_bundle,
        alpha=0.75,
    )
    assert len(calibrated) == len(base_tri)
    assert abs(sum(calibrated.values()) - 1.0) < 1e-6
    assert all(v > 0.0 for v in calibrated.values())
    # Calibration actually shifts probabilities away from raw base_tri
    max_diff = max(abs(calibrated[k] - base_tri[k]) for k in base_tri)
    assert max_diff > 1e-4


def test_build_meeting_agari_lookup(tmp_path):
    import sqlite3
    db = tmp_path / 'sample.db'
    con = sqlite3.connect(str(db))
    con.execute('CREATE TABLE results (race_date TEXT, venue_code TEXT, rno INT, kumiban INT, racer_name TEXT, rank INT, agari TEXT)')
    # Yesterday race: car 5 finished 5th with fastest agari (11.1) -> ashi_amashi=1
    con.executemany(
        'INSERT INTO results VALUES (?, ?, ?, ?, ?, ?, ?)',
        [
            ('20261223', '75', 1, 1, '山田太郎', 1, '11.8'),
            ('20261223', '75', 1, 2, '佐藤花子', 2, '11.6'),
            ('20261223', '75', 1, 3, '鈴木一郎', 3, '11.9'),
            ('20261223', '75', 1, 5, '田中脚余', 5, '11.1'),
            # Same-day race (20261224) must NOT leak!
            ('20261224', '75', 1, 1, '未来選手', 4, '10.9'),
        ],
    )
    con.commit()
    con.close()

    lu = v46.build_meeting_agari_lookup([db], '20261224')
    assert '未来選手' not in lu
    assert lu['田中脚余']['meet_ag_fast'] == 1
    assert lu['田中脚余']['meet_ashi_amashi'] == 1
    assert lu['田中脚余']['last_ag_rank'] == 1
    assert lu['田中脚余']['last_fin_rank'] == 5
    assert lu['田中脚余']['meet_ag_diff'] > 0.3
    assert lu['山田太郎']['meet_ashi_amashi'] == 0


def test_post_odds_fusion_plan():
    tri = {(1, 2, c): 0.08 for c in range(3, 8)}
    tri.update({(2, 1, c): 0.05 for c in range(3, 8)})
    tri.update({(3, 1, 2): 0.04, (3, 2, 1): 0.04, (4, 1, 2): 0.03})
    s = sum(tri.values())
    tri = {k: v / s for k, v in tri.items()}
    odds_3t = {f'{a}-{b}-{c}': (18.0 if a == 1 else (9.0 if a == 2 else 30.0)) for (a, b, c) in tri}

    res = v46.compute_post_odds_fusion_plan(tri, odds_3t=odds_3t, w_mkt=0.45, k=6, budget=1200)
    assert res['available'] is True
    assert len(res['picks']) == 6
    assert res['budget'] == 1200
    assert sum(p['stake'] for p in res['picks']) == 1200
    assert all(p['stake'] >= 100 and p['stake'] % 100 == 0 for p in res['picks'])
    assert res['basket_ev_pct'] is not None and res['basket_ev_pct'] > 0


def test_anti_torigami_auto_k():
    # SS+ (top8 >= 0.82) -> k=2
    ss_plus = {(1, 2, 3): 0.48, (1, 2, 4): 0.20, (1, 3, 2): 0.10, (2, 1, 3): 0.08, (1, 2, 5): 0.05}
    k, tag = v46.recommended_fusion_k(ss_plus)
    assert k == 2 and '2点' in tag

    # SS (0.76 <= top8 < 0.82) -> k=3
    ss = {(1, 2, c): 0.11 for c in range(3, 8)}  # 5 * 0.11 = 0.55
    ss.update({(2, 1, 3): 0.08, (2, 1, 4): 0.08, (1, 3, 2): 0.07})  # top8 = 0.78
    ss.update({(3, 1, c): 0.04 for c in range(2, 8)})
    k, tag = v46.recommended_fusion_k(ss)
    assert k == 3 and '3点' in tag

    # Narrow S (top8 >= 0.55 & top4 >= 0.50) -> k=4
    narrow_s = {(1, 2, 3): 0.18, (1, 2, 4): 0.15, (2, 1, 3): 0.10, (1, 3, 2): 0.09}  # top4 = 0.52
    narrow_s.update({(1, 2, 5): 0.05, (2, 1, 4): 0.04, (3, 1, 2): 0.04, (3, 2, 1): 0.04})  # top8 = 0.69
    narrow_s.update({(4, 1, c): 0.05 for c in range(2, 8)})
    k, tag = v46.recommended_fusion_k(narrow_s)
    assert k == 4 and '4点' in tag

    # A/B (spread out) -> k=6
    wide = {(a, b, 7): 0.04 for a in range(1, 6) for b in range(1, 6) if a != b}
    k, tag = v46.recommended_fusion_k(wide)
    assert k == 6 and tag == ''

    # End-to-end auto_k inside compute_post_odds_fusion_plan
    odds_3t = {f'{a}-{b}-{c}': 3.5 for (a, b, c) in ss_plus}
    plan = v46.compute_post_odds_fusion_plan(ss_plus, odds_3t=odds_3t, budget=1000, auto_k=True)
    assert plan['available'] is True
    assert plan['k'] == 2 and len(plan['picks']) == 2
    assert sum(p['stake'] for p in plan['picks']) == 1000


def test_postponed_kdreams_racedetail_rno_parsing():
    from scripts import keirin_historical_backfill as bf
    for url, expected_rno in [
        ('https://keirin.kdreams.jp/beppu/racedetail/8620261224030001/', 1),
        ('https://keirin.kdreams.jp/hiratsuka/racedetail/3520261225010101/', 1),
        ('https://keirin.kdreams.jp/hiratsuka/racedetail/3520261225010112/', 12),
        ('https://keirin.kdreams.jp/matsusaka/racedetail/4720261224010207/', 7),
    ]:
        parsed = bf.parse_racedetail_html('<html><title>平塚競輪</title></html>', url, '20261226')
        assert parsed is not None
        assert parsed['race'][4] == expected_rno


def test_fusion_exa4_and_below_s_edge():
    # Spread-out B-tier probabilities + attractive 2-car exacta odds
    tri = {(a, b, c): 0.025 for a in range(1, 5) for b in range(1, 5) for c in range(5, 7) if a != b}
    s = sum(tri.values())
    tri = {k: v / s for k, v in tri.items()}
    odds_2t = {f'{a}-{b}': (16.0 if a == 1 else 22.0) for a in range(1, 5) for b in range(1, 5) if a != b}
    plan = v46.compute_post_odds_fusion_plan(tri, odds_2t=odds_2t, budget=1000, auto_k=True, tier='B')
    assert plan['available'] is True
    assert plan['k'] == 6
    assert plan['below_s_edge'] is True
    assert plan['exa4']['available'] is True
    assert len(plan['exa4']['picks']) == 4
    assert plan['exa4']['ai_ev_pct'] >= 115.0
    assert '超厳選' in plan['exa4']['verdict']
    assert sum(p['stake'] for p in plan['exa4']['picks']) == 1000


def test_comment_intent_tags():
    raw_lp = [
        ('20261229', '43', '岐阜', 1, 1, 1, 3, 1, '先行', 'now'),
        ('20261229', '43', '岐阜', 1, 1, 2, 3, 4, '追込', 'now'),
        ('20261229', '43', '岐阜', 1, 2, 1, 2, 5, '押え先', 'now'),
    ]
    comments = {
        1: '積極的に先行して主導権を取りたい。感じは良い。',
        5: '前々に踏んでイン粘りも視野。',
        7: '少し重いのでセッティング見直す。',
    }
    tags = v46.extract_comment_intent_tags(comments, raw_lp)
    joined = ' '.join(tags)
    assert '初手前受け 1-4(先行)' in joined
    assert '先行宣言 1番' in joined
    assert '粘り/分断宣言 5番' in joined
    assert '好気配 1番' in joined


def test_odds_timeseries_and_unified_router():
    h, alerts0 = v46.record_odds_timeseries_snapshot(
        None, hm='14:30', mins_to_cutoff=25,
        odds_2t={'1-2': 12.0, '2-1': 8.0}, odds_3t={'1-2-3': 30.0},
    )
    assert len(h) == 1 and alerts0 == []
    # Sharp drop 12.0 -> 7.0 (1.71x) triggers smart-money alert
    h, alerts1 = v46.record_odds_timeseries_snapshot(
        h, hm='14:45', mins_to_cutoff=10,
        odds_2t={'1-2': 7.0, '2-1': 8.5}, odds_3t={'1-2-3': 18.0},
    )
    assert len(h) == 2
    assert any(a['combo'] == '1-2' for a in alerts1)

    # Router branches
    r_exa = v46.compute_unified_bet_router(
        {'available': True, 'basket_ev_pct': 82.0, 'exa4': {'available': True, 'ai_ev_pct': 118.0}},
        tier='A', odds_drop_alerts=alerts1,
    )
    assert r_exa['action'] == 'EXA4_STRONG' and r_exa['is_play'] is True and '急落検知' in r_exa['reason']

    r_edge = v46.compute_unified_bet_router(
        {'available': True, 'basket_ev_pct': 125.0, 'exa4': {'available': True, 'ai_ev_pct': 95.0}},
        tier='B',
    )
    assert r_edge['action'] == 'TRI6_EDGE' and r_edge['is_play'] is True

    r_ken = v46.compute_unified_bet_router(
        {'available': True, 'basket_ev_pct': 74.0, 'exa4': {'available': True, 'ai_ev_pct': 82.0}},
        tier='B',
    )
    assert r_ken['action'] == 'KEN' and r_ken['is_play'] is False








