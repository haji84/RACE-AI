from datetime import datetime
import json
from pathlib import Path

from scripts import keirin_v36_daily_site_builder as site


def test_extract_settlement_all_four_markets_from_payouts():
    now = datetime(2026, 12, 10, 21, 18, tzinfo=site.JST)
    parsed = {
        'results': [],
        'payouts': [
            ('20261210', '74', '高知', 2, '2車単', '1-4', 750, 5, '2026-12-10T21:18:00+09:00'),
            ('20261210', '74', '高知', 2, '3連単', '1-4-3', 2990, 15, '2026-12-10T21:18:00+09:00'),
            ('20261210', '74', '高知', 2, '2車複', '1=4', 630, 4, '2026-12-10T21:18:00+09:00'),
            ('20261210', '74', '高知', 2, '3連複', '1=3=4', 1370, 6, '2026-12-10T21:18:00+09:00'),
        ],
    }
    raw = site.extract_settlement(parsed, now)
    assert raw is not None
    assert raw['tri_combo'] == '1-4-3'
    assert raw['tri_payout'] == 2990
    assert raw['exa_combo'] == '1-4'
    assert raw['trio_combo'] == '1=3=4'
    assert raw['trio_payout'] == 1370
    assert raw['qui_combo'] == '1=4'
    assert raw['qui_payout'] == 630


def test_reconcile_race_settlement_kochi2r_all_markets():
    race = {
        'race_id': '202612107402',
        'trifecta_top12': [
            {'combo': '1-2-3', 'prob': 0.1531, 'stake_6pt_1000yen': 200},
            {'combo': '1-2-4', 'prob': 0.1413, 'stake_6pt_1000yen': 200},
            {'combo': '1-4-2', 'prob': 0.0915, 'stake_6pt_1000yen': 200},
            {'combo': '1-2-5', 'prob': 0.0867, 'stake_6pt_1000yen': 200},
            {'combo': '1-3-2', 'prob': 0.0846, 'stake_6pt_1000yen': 100},
            {'combo': '1-4-3', 'prob': 0.0409, 'stake_6pt_1000yen': 100},
        ],
        'squeeze_2': [
            {'combo': '1-2-3', 'prob': 0.1531, 'stake': 600},
            {'combo': '1-2-4', 'prob': 0.1413, 'stake': 400},
        ],
        'exacta_top6': [
            {'combo': '1-2', 'prob': 0.4117},
            {'combo': '1-4', 'prob': 0.1647},
            {'combo': '1-3', 'prob': 0.1496},
        ],
        'trio_top10': [{'combo': '1=2=3', 'prob': 0.25}, {'combo': '1=3=4', 'prob': 0.18}],
        'quinella_top6': [{'combo': '1=2', 'prob': 0.45}, {'combo': '1=4', 'prob': 0.22}],
        'upset_picks': [{'combo': '4-1-3', 'prob': 0.04, 'tag': '別線強襲'}],
    }
    raw = {
        'settled_at_jst': '2026-12-10 21:18 JST', 'settled_hm': '21:18',
        'tri_combo': '1-4-3', 'tri_payout': 2990, 'tri_popularity': 15,
        'tri_all': [{'combo': '1-4-3', 'payout': 2990, 'popularity': 15}],
        'exa_combo': '1-4', 'exa_payout': 750, 'exa_popularity': 5,
        'exa_all': [{'combo': '1-4', 'payout': 750, 'popularity': 5}],
        'trio_combo': '1=3=4', 'trio_payout': 1370,
        'trio_all': [{'combo': '1=3=4', 'payout': 1370}],
        'qui_combo': '1=4', 'qui_payout': 630,
        'qui_all': [{'combo': '1=4', 'payout': 630}],
    }
    st = site.reconcile_race_settlement(race, raw)
    assert st['hit_6'] is True
    assert st['hit_exa3'] is True
    assert st['hit_trio6'] is True
    assert st['hit_qui6'] is True
    assert st['merihari6_return'] == 2990
    assert st['merihari6_profit'] == 1990
    assert st['trio6_return'] == 1370
    assert st['qui6_return'] == 630


def test_build_torigami_free_ev_plan_compresses_and_avoids_torigami():
    tri = [
        {'combo': '1-2-3', 'prob': 0.28},
        {'combo': '1-2-4', 'prob': 0.20},
        {'combo': '1-4-2', 'prob': 0.12},
        {'combo': '1-3-2', 'prob': 0.10},
        {'combo': '1-2-5', 'prob': 0.06},
        {'combo': '1-3-4', 'prob': 0.04},
    ]
    # Tight chalk odds where 6 tickets would torigami, but compressing to 2-3 avoids torigami
    live_odds = {'1-2-3': 3.8, '1-2-4': 5.5, '1-4-2': 7.5, '1-3-2': 8.0, '1-2-5': 9.0, '1-3-4': 10.0}
    res = site.build_torigami_free_ev_plan(tri, live_odds, budget=1000, now_hm='12:00')
    assert res['available'] is True
    assert res['verdict'] in ('OK', 'COMPRESS')
    assert res['composite_odds'] >= 1.05
    assert isinstance(res['plan_ev'], float) and res['plan_ev'] > 0.5
    assert all(row['payout'] >= 1000 for row in res['ev_plan'])

    # Extreme torigami trap -> must flag SKIP
    trap_odds = {'1-2-3': 1.4, '1-2-4': 2.0, '1-4-2': 3.0, '1-3-2': 3.5}
    res_skip = site.build_torigami_free_ev_plan(tri, trap_odds, budget=1000, now_hm='12:00')
    assert res_skip['verdict'] == 'SKIP'


def test_compute_upset_profile_and_ss_plus_tier_classification():
    card_contested = {
        'competition': 'S_CLASS',
        'line_contested': True,
        'line_groups': [[1, 2], [3, 4], [5, 6], [7]],
        'riders': [{'car': c, 'points': 110.0 - c * 2.0} for c in range(1, 8)],
    }
    car_to_name = {c: f'選手{c}' for c in range(1, 8)}
    low_tri = [((c1, c2, c3), 0.025) for c1, c2, c3 in [
        (1, 2, 3), (2, 1, 3), (1, 2, 4), (2, 1, 5), (3, 4, 1), (5, 6, 7), (4, 3, 2), (7, 1, 5), (3, 1, 4), (5, 1, 3), (2, 4, 6),
    ]]
    up = site.compute_upset_profile(
        card_contested, low_tri, models_agreed=False, bante_type='risk', car_to_name=car_to_name,
        ml_p_mid=0.88, ml_p_big=0.52, upset_archetype='先行共倒れ・別線強襲型',
    )
    assert up['upset_algo_v'] == site.SITE_ALGO_VERSION
    assert up['upset_ml_used'] is True
    assert up['upset_score'] == 88
    assert up['big_upset_pct'] == 52
    assert up['upset_level'] == '大荒れ警戒'
    up_combos = {p['combo'] for p in up['upset_picks']}
    for forbidden in ('1-2-3', '2-1-3', '1-2-4', '2-1-5'):
        assert forbidden not in up_combos

    races = [
        {
            'race_id': '202612107401', 'venue_name': '高知', 'rno': 1, 'cutoff_jst': '20:40',
            'field_size': 7, 'line_contested': False, 'line_groups': [[1, 2], [3, 4], [5, 6, 7]],
            'models_agreed': True, 'top6_prob': 0.76, 'top8_prob': 0.84, 'top10_prob': 0.88, 'top12_prob': 0.91,
            'upset_ml_used': True, 'upset_score': 18, 'big_upset_pct': 4,
            'trifecta_top12': [{'combo': '1-2-3', 'prob': 0.2, 'stake_6pt_1000yen': 1000}],
            'exacta_top6': [{'combo': '1-2', 'prob': 0.4}], 'settlement': None,
        },
        {
            'race_id': '202612107402', 'venue_name': '高知', 'rno': 2, 'cutoff_jst': '21:05',
            'field_size': 7, 'line_contested': False, 'line_groups': [[1, 2], [3, 4], [5, 6, 7]],
            'models_agreed': True, 'top6_prob': 0.68, 'top8_prob': 0.77, 'top10_prob': 0.82, 'top12_prob': 0.85,
            'upset_ml_used': True, 'upset_score': 26, 'big_upset_pct': 8,
            'trifecta_top12': [{'combo': '1-2-3', 'prob': 0.2, 'stake_6pt_1000yen': 1000}],
            'exacta_top6': [{'combo': '1-2', 'prob': 0.4}], 'settlement': None,
        },
        {
            'race_id': '202612107403', 'venue_name': '高知', 'rno': 3, 'cutoff_jst': '21:30',
            'field_size': 7, 'line_contested': True, 'line_groups': [[1, 2], [3, 4], [5, 6], [7]],
            'models_agreed': False, 'top6_prob': 0.15, 'top8_prob': 0.20, 'top10_prob': 0.24, 'top12_prob': 0.28,
            **up,
            'trifecta_top12': [{'combo': '1-2-3', 'prob': 0.025, 'stake_6pt_1000yen': 1000}],
            'exacta_top6': [{'combo': '1-2', 'prob': 0.1}], 'settlement': None,
        },
    ]
    site.assign_reliability_tiers(races)
    assert races[0]['rank_tier'] == 'SS' and races[0]['is_ss_plus'] is True
    assert races[1]['rank_tier'] == 'SS' and races[1]['is_ss_plus'] is False
    assert races[2]['rank_tier'] == 'UPSET'


def test_pretrained_v4_manifest_and_html_rendering():
    manifest = Path('race_ai/models/keirin_v40_50k_manifest.json')
    assert manifest.exists()
    suite = site.load_pretrained_v4_suite(manifest)
    assert set(suite['boosters'].keys()) == {'order', 'top2', 'top3', 'upset_mid', 'upset_big'}
    assert suite['has_stage_specialists'] is False

    manifest_v41 = Path('race_ai/models/keirin_v41_50k_manifest.json')
    assert manifest_v41.exists()
    suite_v41 = site.load_pretrained_v4_suite(manifest_v41)
    assert suite_v41['has_stage_specialists'] is True
    assert suite_v41['is_v42'] is False
    assert set(suite_v41['boosters'].keys()) == {
        'order', 'top2', 'top3', 'upset_mid', 'upset_big', 'stage1', 'stage2', 'stage3',
    }

    manifest_v42 = Path('race_ai/models/keirin_v42_78k_manifest.json')
    assert manifest_v42.exists()
    suite_v42 = site.load_pretrained_v4_suite(manifest_v42)
    assert suite_v42['has_stage_specialists'] is True
    assert suite_v42['is_v42'] is True
    assert set(suite_v42['boosters'].keys()) == {
        'order', 'top2', 'top3', 'upset_mid', 'upset_big', 'stage1', 'stage2', 'stage3',
    }

    payload = {
        'today_ymd': '20261210', 'generated_at_jst': '2026-12-10 21:20 JST',
        'day_label_ja': '2026年12月10日（木）', 'updated_hm': '21:20',
        'all_races': [], 'history_days': [],
    }
    html = site.render_standalone_html(payload)
    assert 'cdn.tailwindcss.com' not in html
    for label in (
        '🎯 勝負', '📋 全R', '💥 荒れ', '🎰 重勝式', '📊 結果',
        '絞り2点', '動的絞り', '2車複6点', '3連複6点',
        'classifyWinZones', 'classifyQuiZones', '全7R 生存チェック表', "jushoKind: 'random'",
        'id="picks-venue"', 'id="upset-venue"', 'id="upset-sort"', '締切順',
        'cutoffSortKey', 'refreshLatestData', './client_data.json',
    ):
        assert label in html
    marker = 'const DATA = '
    start = html.index(marker) + len(marker)
    end = html.index(';\n    let state', start)
    parsed_data = json.loads(html[start:end].replace('<\\/', '</'))
    assert parsed_data['totalScored'] == 0
    assert parsed_data['jusho'] == []


def test_jusho_chariloto_dp_and_live_progress():
    assert site._parse_ja_yen('4720万50円') == 47_200_050
    assert site._parse_ja_yen('12万9000円') == 129_000
    assert site._parse_ja_yen('3525円') == 3_525
    assert site._parse_ja_yen('0円') == 0

    # Build a synthetic 7-race meeting at 小田原競輪 (R1..R7)
    races = []
    for rno in range(1, 8):
        # R1..R4 are locks (car 1 at 80%), R5..R7 are tighter (car 1 40%, car 2 35%)
        wps = (
            [{'car': 1, 'name': '本命', 'prob': 0.80}, {'car': 2, 'name': '対抗', 'prob': 0.15}, {'car': 3, 'name': '単穴', 'prob': 0.05}]
            if rno <= 4
            else [{'car': 1, 'name': '本命', 'prob': 0.40}, {'car': 2, 'name': '対抗', 'prob': 0.35}, {'car': 3, 'name': '単穴', 'prob': 0.25}]
        )
        races.append({
            'race_id': f'20261211360{rno}',
            'venue_name': '小田原競輪',
            'rno': rno,
            'grade': 'F2',
            'field_size': 7,
            'cutoff_jst': f'1{rno}:00',
            'win_probs': wps,
            'settlement': {'tri_combo': '1-2-3'} if rno == 3 else None,
        })

    meetings = site.build_jusho_meetings(
        races,
        jusho_meta={'小田原': {'providers': ['チャリロト'], 'chariloto_on_sale': True, 'co_select7': 129000, 'co_5': 0, 'co_random7': 47200050, 'co_4two': 0}},
    )
    assert len(meetings) == 1
    m = meetings[0]
    assert m['charilotoOnSale'] is True
    assert m['coSelect7'] == 129_000
    assert set(m['plans'].keys()) == {'3', '5', '7'}

    # For 5-race (R3..R7) with budget 8: R3 & R4 are 80% locks (1 head each), R5..R7 get 2 heads each -> 1*1*2*2*2 = 8 tickets!
    p5 = m['plans']['5']['8']
    assert p5['cost'] == 8
    assert [lg['count'] for lg in p5['legs']] == [1, 1, 2, 2, 2]
    assert p5['status'] == 'alive'  # R3 settled as 1-2-3 (passed!), R4..R7 pending
    assert p5['passed'] == 1
    assert p5['legs'][0]['status'] == 'pass'
    assert len(m['random7Legs']) == 7
    assert m['random7Legs'][0]['isLock'] is True
    assert len(m['dokanto4twoLegs']) == 4


def test_compute_upset_profile_splits_solo_jiriki_vs_oikomi():
    card = {
        'competition': 'A1_A2',
        'line_contested': False,
        'line_groups': [[1, 2], [3, 4], [5], [6], [7]],
        'riders': [
            {'car': 1, 'points': 100.0, 'style': 'NIGE', 'b_count': 8},
            {'car': 2, 'points': 98.0, 'style': 'MARK', 'b_count': 0},
            {'car': 3, 'points': 95.0, 'style': 'ALLROUND', 'b_count': 4},
            {'car': 4, 'points': 94.0, 'style': 'MARK', 'b_count': 0},
            {'car': 5, 'points': 92.0, 'style': 'NIGE', 'b_count': 6},     # 自力単騎
            {'car': 6, 'points': 91.0, 'style': 'MARK', 'b_count': 0},     # 追込単騎
            {'car': 7, 'points': 89.0, 'style': 'ALLROUND', 'b_count': 2}, # 自力捲り単騎
        ],
    }
    car_to_name = {c: f'選手{c}' for c in range(1, 8)}
    # Equal probabilities for solo 5 (jiriki 1st), solo 6 (oikomi 1st), solo 6 (oikomi 2nd), solo 6 (oikomi 3rd)
    tri = [
        ((1, 2, 3), 0.14), ((2, 1, 3), 0.10), ((1, 2, 4), 0.09),
        ((5, 1, 3), 0.060),  # 自力単騎 1着 -> boost 1.25 -> 0.0750 (単騎自力捲り)
        ((5, 2, 1), 0.055),  # 自力単騎 1着 -> boost 1.25 -> 0.06875 (単騎自力捲り)
        ((3, 6, 1), 0.060),  # 追込単騎 2着 -> boost 1.25 -> 0.0750 (単騎切替差し)
        ((1, 3, 6), 0.060),  # 追込単騎 3着 -> boost 1.12*1.15 -> 0.07728 (単騎切替ヒモ)
        ((6, 1, 3), 0.060),  # 追込単騎 1着 -> boost 0.70 -> 0.0420 (deprioritized!)
        ((7, 3, 1), 0.056),  # 自力単騎 1着 -> boost 1.25 -> 0.0700 (単騎自力捲り)
        ((3, 5, 1), 0.054),  # 自力単騎 2着 -> boost 1.15 -> 0.0621
        ((4, 3, 6), 0.040),
        ((4, 3, 1), 0.035),
    ]
    up = site.compute_upset_profile(
        card, tri, models_agreed=False, bante_type='standard', car_to_name=car_to_name,
        ml_p_mid=0.80, ml_p_big=0.40,
    )
    dh_tags = {d['car']: d['tag'] for d in up['upset_dark_horses']}
    assert dh_tags.get(5) == '単騎・自力捲り警戒（頭あり）'
    assert dh_tags.get(6) == '単騎・切替差し警戒（2・3着）'

    picks = up['upset_picks']
    tag_by_combo = {p['combo']: p['tag'] for p in picks}
    assert tag_by_combo.get('5-1-3') == '単騎自力捲り'
    assert tag_by_combo.get('3-6-1') == '単騎切替差し'
    assert tag_by_combo.get('1-3-6') == '単騎切替ヒモ'
    # Deprioritized oikomi 1st (6-1-3, score 0.021) must rank below jiriki 1st (5-1-3) and oikomi 2nd/3rd
    assert '6-1-3' not in tag_by_combo


def test_fast_refresh_returns_none_on_missing_or_stale_day(tmp_path):
    assert site.fast_refresh_payload(tmp_path / 'missing.json') is None
    stale = tmp_path / 'stale.json'
    stale.write_text(json.dumps({'today_ymd': '20200101', 'all_races': [{'race_id': 'x'}]}), encoding='utf-8')
    assert site.fast_refresh_payload(stale) is None


def test_compute_line_bante_profiles_ok_vs_chigire_risk():
    card = {
        'competition': 'A1_A2',
        'line_groups': [[1, 2, 3], [4, 5], [6]],
        'riders': [
            {'car': 1, 'points': 102.0, 'age': 26},
            {'car': 2, 'points': 101.0, 'age': 31},  # Strong follower -> 追走◎
            {'car': 3, 'points': 95.0, 'age': 35},
            {'car': 4, 'points': 100.0, 'age': 24},
            {'car': 5, 'points': 92.0, 'age': 46},   # Weak + 46yo + pts gap 8.0 -> 千切れ警戒
            {'car': 6, 'points': 94.0, 'age': 33},
        ],
    }
    car_to_name = {c: f'選手{c}' for c in range(1, 7)}
    # Line 1->2 has high follow rate (75% 2nd, 85% top3); Line 4->5 has low follow rate (15% 2nd, 25% top3)
    tri = [
        ((1, 2, 3), 0.30), ((1, 2, 4), 0.15), ((1, 4, 2), 0.06), ((1, 4, 6), 0.09),  # p_win(1)=0.60, f2=0.45/0.60=75%, f3=0.51/0.60=85%
        ((4, 5, 1), 0.06), ((4, 1, 5), 0.04), ((4, 1, 2), 0.20), ((4, 2, 1), 0.10),  # p_win(4)=0.40, f2=0.06/0.40=15%, f3=0.10/0.40=25%
    ]
    exa = [
        ((1, 2), 0.45), ((1, 4), 0.15),
        ((4, 5), 0.06), ((4, 1), 0.24), ((4, 2), 0.10),
    ]
    profs = site.compute_line_bante_profiles(card, tri, exa, car_to_name=car_to_name)
    assert len(profs) == 2
    p12, p45 = profs[0], profs[1]
    assert p12['leadCar'] == 1 and p12['banteCar'] == 2
    assert p12['chaseLevel'] == 'ok' and '追走◎' in p12['chaseLabel']
    assert p12['follow2Pct'] == 75.0 and p12['follow3Pct'] == 85.0

    assert p45['leadCar'] == 4 and p45['banteCar'] == 5
    assert p45['chaseLevel'] == 'risk' and '千切れ警戒' in p45['chaseLabel']
    assert '得点-8.0' in p45['note'] and '46歳' in p45['note']

    # 3-car line [1, 2, 3] exposes 3rd-in-line trailing diagnosis + sashi/tsukinuke win %
    assert 'sashiWinPct' in p12 and 'sashiAlert' in p12
    assert len(p12['trailing']) == 1
    tr3 = p12['trailing'][0]
    assert tr3['pos'] == 3 and tr3['car'] == 3
    assert tr3['follow3Pct'] == 50.0
    assert 'tsukiWinPct' in tr3 and 'tsukiAlert' in tr3
    assert tr3['chaseLevel'] in ('ok', 'mid', 'risk')
    assert p45['trailing'] == []


def test_compute_pace_battle_profile_regimes():
    car_to_name = {c: f'選手{c}' for c in range(1, 8)}
    card_clash = {
        'competition': 'A1_A2',
        'line_groups': [[1, 2], [3, 4], [5, 6, 7]],
        'line_contested': False,
        'riders': [
            {'car': 1, 'b_count': 14, 'style': 'NIGE', 'points': 95.0},
            {'car': 3, 'b_count': 12, 'style': 'NIGE', 'points': 94.0},
            {'car': 5, 'b_count': 2, 'style': 'MAKURI', 'points': 96.0},
        ],
    }
    pb_danger = site.compute_pace_battle_profile(
        card_clash, car_to_name=car_to_name, race_signals={'race_leader_b_clash': 0.42}
    )
    assert pb_danger['level'] == 'danger'
    assert '先行激突' in pb_danger['label']
    assert pb_danger['bClashPct'] == 42
    assert len(pb_danger['runners']) == 2

    card_calm = {
        'competition': 'A1_A2',
        'line_groups': [[1, 2, 3], [4, 5], [6, 7]],
        'line_contested': False,
        'riders': [
            {'car': 1, 'b_count': 13, 'style': 'NIGE', 'points': 98.0},
            {'car': 4, 'b_count': 2, 'style': 'MAKURI', 'points': 94.0},
            {'car': 6, 'b_count': 1, 'style': 'OIKOMI', 'points': 92.0},
        ],
    }
    pb_calm = site.compute_pace_battle_profile(
        card_calm, car_to_name=car_to_name, race_signals={'race_leader_b_clash': 0.05}
    )
    assert pb_calm['level'] == 'calm'
    assert '先行1車' in pb_calm['label']
    assert pb_calm['nigeCount'] == 1


def test_detect_kdreams_scratches_and_fast_escalation(tmp_path, monkeypatch):
    normal_html = (
        '<table class="racecard_table">'
        '<tr class="n1"><td class="num">1</td><td class="rider">山田太郎</td></tr>'
        '<tr class="n2"><td class="num">2</td><td class="rider">鈴木一郎</td></tr>'
        '</table>'
    )
    assert site.detect_kdreams_scratches(normal_html) == []

    scratched_html = (
        '<table class="racecard_table">'
        '<tr class="n1"><td class="num">1</td><td class="rider">山田太郎</td></tr>'
        '<tr class="n2"><td class="num">2</td><td class="rider">鈴木一郎<span>欠車</span></td><td class="absence">欠場</td></tr>'
        '<tr class="n5 cancel"><td class="num">5</td><td class="rider">佐藤花子</td></tr>'
        '</table>'
    )
    assert site.detect_kdreams_scratches(scratched_html) == [2, 5]

    # Verify fast_refresh_payload escalates (returns None) when a live race suddenly has a scratched car
    today_ymd = site.datetime.now(site.JST).strftime('%Y%m%d')
    prev_path = tmp_path / 'prev.json'
    prev_path.write_text(json.dumps({
        'today_ymd': today_ymd,
        'all_races': [{
            'race_id': f'{today_ymd}2201',
            'url': 'https://keirin.kdreams.jp/maebashi/racedetail/2220261216010001/',
            'venue_name': '前橋',
            'rno': 1,
            'cutoff_jst': '23:55',
            'upset_algo_v': site.SITE_ALGO_VERSION,
            'win_probs': [{'car': c, 'prob': 1 / 7} for c in range(1, 8)],
            'scratched_cars': [],
            'live_odds_summary': {'available': False},
        }],
    }), encoding='utf-8')
    monkeypatch.setattr(site.bf, '_fetch_html', lambda url: scratched_html if 'racedetail' in url else '<html></html>')
    assert site.fast_refresh_payload(prev_path) is None


def test_compute_bet_type_recommendation_regimes():
    # 1. Solid SS race -> 3連単推奨
    r_tri = {
        'rank_tier': 'SS', 'upset_score': 25, 'top6_prob': 0.68, 'top2_prob': 0.40,
        'exacta_top6': [{'prob': 0.30}, {'prob': 0.20}, {'prob': 0.15}, {'prob': 0.10}],
        'trio_top10': [{'prob': 0.30}, {'prob': 0.20}, {'prob': 0.15}, {'prob': 0.10}],
        'v3_top1_car': 1, 'line_bante_profiles': [{'leadCar': 1, 'chaseLevel': 'ok', 'sashiAlert': False}],
    }
    assert site.compute_bet_type_recommendation(r_tri)['kind'] == 'trifecta'

    # 2. Strong top-2 (exacta4=72%) but messy 3rd (tri6=44%) -> 2車単推奨
    r_exa = {
        'rank_tier': 'A', 'upset_score': 45, 'top6_prob': 0.44, 'top2_prob': 0.22,
        'exacta_top6': [{'prob': 0.25}, {'prob': 0.20}, {'prob': 0.15}, {'prob': 0.12}],
        'trio_top10': [{'prob': 0.12}, {'prob': 0.10}, {'prob': 0.09}, {'prob': 0.08}],
        'v3_top1_car': 1, 'line_bante_profiles': [{'leadCar': 1, 'chaseLevel': 'ok', 'sashiAlert': False}],
    }
    assert site.compute_bet_type_recommendation(r_exa)['kind'] == 'exacta'

    # 3. Bante sashi reversal alert + strong trio6 (60%) -> 3連複推奨
    r_trio = {
        'rank_tier': 'S', 'upset_score': 55, 'top6_prob': 0.42, 'top2_prob': 0.18,
        'exacta_top6': [{'prob': 0.15}, {'prob': 0.14}, {'prob': 0.12}, {'prob': 0.10}],
        'trio_top10': [{'prob': 0.14}, {'prob': 0.12}, {'prob': 0.11}, {'prob': 0.10}, {'prob': 0.08}, {'prob': 0.06}],
        'v3_top1_car': 1, 'line_bante_profiles': [{'leadCar': 1, 'chaseLevel': 'ok', 'sashiAlert': True}],
    }
    assert site.compute_bet_type_recommendation(r_trio)['kind'] == 'trio'

    # 4. Contested high-upset race -> 2車複/穴6点推奨
    r_qui = {
        'rank_tier': 'UPSET', 'upset_score': 82, 'line_contested': True, 'top6_prob': 0.20,
        'quinella_top6': [{'prob': 0.12}] * 6, 'trio_top10': [{'prob': 0.06}] * 6,
    }
    assert site.compute_bet_type_recommendation(r_qui)['kind'] == 'quinella'


def test_render_three_stage_verdict_and_custom_budget_allocator():
    import re
    import shutil
    import subprocess

    payload = {
        'generated_at_jst': '2026-12-16 18:00 JST',
        'day_label_ja': '12月16日（水）',
        'today_ymd': '20261216',
        'model_suite': 'v4.2-test',
        'venues': ['高知'],
        'all_races': [],
        'top5_ss_picks': [],
        'upset_races': [],
        'jusho_meetings': [],
        'results_summary': site.summarize_results([]),
        'history_days': [],
    }
    html = site.render_standalone_html(payload)
    assert 'id="budget-custom-inp"' in html
    assert 'badge-refhit' in html
    assert 'res-banner.refhit' in html
    assert 'value="REC_HIT"' in html
    assert 'value="REF_HIT"' in html
    assert 'value="MISS"' in html
    assert 'function allocateBudget100(' in html
    assert 'function classifySettlementStage(' in html

    m = re.search(r'<script>(.*)</script>', html, flags=re.S)
    assert m is not None
    js = m.group(1)
    if shutil.which('node'):
        res = subprocess.run(['node', '--check'], input=js, text=True, capture_output=True)
        assert res.returncode == 0, res.stderr
        fn_m = re.search(r'(function allocateBudget100\(.*?\n    \})', js, flags=re.S)
        assert fn_m is not None
        probe = fn_m.group(1) + """
const assert = require('assert');
for (const [w, b, expSum] of [
  [[300, 200, 200, 100, 100, 100], 1000, 1000],
  [[300, 200, 200, 100, 100, 100], 2500, 2500],
  [[300, 200, 200, 100, 100, 100], 5000, 5000],
  [[300, 200, 200, 100, 100, 100], 7700, 7700],
  [[300, 200, 200, 100, 100, 100], 500, 600],
  [[1, 1, 1, 1], 1500, 1500],
  [[1, 1, 1, 1, 1, 1], 2500, 2500],
]) {
  const out = allocateBudget100(w, b);
  assert.strictEqual(out.length, w.length);
  assert.strictEqual(out.reduce((s, v) => s + v, 0), expSum);
  for (const v of out) {
    assert(v >= 100 && v % 100 === 0, 'invalid stake: ' + v);
  }
}
console.log('ALLOC_OK');
"""
        run_res = subprocess.run(['node', '-e', probe], text=True, capture_output=True)
        assert run_res.returncode == 0 and 'ALLOC_OK' in run_res.stdout, run_res.stderr


def test_compute_comeback_diagnostics_per_rider():
    idx = {
        '落車太郎': {
            'last_date': '20261025', 'last_incident': 1, 'prev_was_layoff_day1': False,
            'crash_n': 3, 'crash_w1': 0, 'crash_w3': 1,
            'layoff_n': 0, 'layoff_w1': 0, 'layoff_w3': 0,
        },
        '休養花子': {
            'last_date': '20261101', 'last_incident': 0, 'prev_was_layoff_day1': False,
            'crash_n': 0, 'crash_w1': 0, 'crash_w3': 0,
            'layoff_n': 2, 'layoff_w1': 2, 'layoff_w3': 2,
        },
        '通常次郎': {
            'last_date': '20261206', 'last_incident': 0, 'prev_was_layoff_day1': False,
            'crash_n': 0, 'crash_w1': 0, 'crash_w3': 0,
            'layoff_n': 0, 'layoff_w1': 0, 'layoff_w3': 0,
        },
        '二走三郎': {
            'last_date': '20261215', 'last_incident': 0, 'prev_was_layoff_day1': True,
            'crash_n': 0, 'crash_w1': 0, 'crash_w3': 0,
            'layoff_n': 1, 'layoff_w1': 0, 'layoff_w3': 1,
        },
    }
    card = {
        'competition': 'KEIRIN',
        'grade': 'A1',
        'riders': [
            {'car': 1, 'name': '落車 太郎', 'racer_class': 'S1'},
            {'car': 2, 'name': '休養 花子', 'racer_class': 'A1'},
            {'car': 3, 'name': '通常 次郎', 'racer_class': 'A1'},
            {'car': 4, 'name': '二走 三郎', 'racer_class': 'A2'},
        ],
    }
    out = site.compute_comeback_diagnostics(
        card,
        car_to_name={1: '落車 太郎', 2: '休養 花子', 3: '通常 次郎', 4: '二走 三郎'},
        top1_car=1,
        comeback_index=idx,
        target_ymd='20261216',
    )
    by_car = {x['car']: x for x in out}
    assert 3 not in by_car  # normal rider not flagged
    assert by_car[1]['kind'] == 'crash_layoff' and by_car[1]['level'] == 'danger' and by_car[1]['isAxis']
    assert '復帰脆い型' in by_car[1]['detail']
    assert by_car[2]['kind'] == 'layoff_fresh' and by_car[2]['level'] == 'ok'
    assert '復帰強い型' in by_car[2]['detail']
    assert by_car[4]['kind'] == 'comeback_day2' and by_car[4]['level'] == 'warn'


def test_rider_charts_and_comments():
    sample_html = (
        '<table>'
        '<tr><td class="num">1</td><td class="rider">山田 太郎</td><td class="comment bdr_r">自力。</td></tr>'
        '<tr><td class="num">2</td><td class="rider">佐藤 次郎</td><td class="comment bdr_r">山田君へ。</td></tr>'
        '</table>'
    )
    cmts = site.extract_kdreams_rider_comments(sample_html)
    assert cmts == {1: '自力。', 2: '山田君へ。'}

    chart_idx = {
        'class_avg_pts': {'A3': 72.0, 'A1': 86.0},
        'riders': {
            '山田太郎': {
                'recent': ['1', '1', '2', '1', '3'],
                'n': 20, 'w1': 12, 'w2': 16, 'w3': 18,
                'venue': {'26': [10, 5, 8]},
                'kima': {'逃': 8, '捲': 4, '差': 0, 'マ': 0},
                'pace': [10, 6, 8],
                'gk': [6, 1, 3],
                'f7': [12, 10],
                'f9': [0, 0],
            },
            '佐藤次郎': {
                'recent': ['2', '3', '4'],
                'n': 10, 'w1': 1, 'w2': 4, 'w3': 6,
                'venue': {'26': [4, 0, 2]},
                'kima': {'差': 1},
                'pace': [0, 0, 0],
                'gk': [6, 1, 3],
                'solo': [0, 0, 0],
                'bessen': [0, 0, 0],
                'himo': [8, 4],
                'f7': [6, 3],
                'f9': [0, 0],
            },
            '鈴木三郎': {
                'recent': ['2', '1', '5'],
                'n': 12, 'w1': 3, 'w2': 5, 'w3': 7,
                'venue': {'26': [3, 1, 2]},
                'kima': {'捲': 3},
                'pace': [2, 0, 1],
                'gk': [8, 2, 5],
                'solo': [6, 2, 4],
                'bessen': [8, 3, 6],
                'himo': [6, 2],
                'f7': [8, 5],
                'f9': [0, 0],
            },
        },
        'h2h': {('佐藤次郎', '山田太郎'): [4, 1]},
    }
    card = {
        'competition': 'KEIRIN',
        'line_groups': [[1, 2], [3, 4]],
        'riders': [
            {'car': 1, 'points': 79.5, 'rider_class': 'A3', 'b_count': 12, 'win_rate': 55.0, 'top3_rate': 85.0},
            {'car': 2, 'points': 73.0, 'rider_class': 'A3', 'b_count': 0, 'win_rate': 10.0, 'top3_rate': 50.0},
            {'car': 3, 'points': 71.0, 'rider_class': 'A3', 'b_count': 4, 'win_rate': 15.0, 'top3_rate': 40.0},
            {'car': 4, 'points': 70.0, 'rider_class': 'A3', 'b_count': 0, 'win_rate': 5.0, 'top3_rate': 30.0},
        ],
    }
    entries = [
        (None, None, None, None, 1, 1, '山田 太郎', '男', '東京', 23, '125', 'A3', '逃', 3.92, 79.5, 55.0, 75.0, 85.0, '◎'),
        (None, None, None, None, 2, 2, '佐藤 次郎', '男', '埼玉', 35, '101', 'A3', '追', 3.92, 73.0, 10.0, 30.0, 50.0, '○'),
        (None, None, None, None, 3, 3, '鈴木 三郎', '男', '千葉', 28, '115', 'A3', '両', 3.92, 71.0, 15.0, 25.0, 40.0, '▲'),
        (None, None, None, None, 4, 4, '高橋 四郎', '男', '神奈川', 40, '95', 'A3', '追', 3.92, 70.0, 5.0, 15.0, 30.0, '△'),
    ]
    tri_base = {(1, 2, 3): 0.5, (1, 2, 4): 0.2, (2, 1, 3): 0.15, (3, 1, 2): 0.15}
    charts = site.compute_race_rider_charts(
        card,
        entries=entries,
        vcode='26',
        vname='西武園',
        tri_base=tri_base,
        line_bante_profiles=[],
        comeback_diagnostics=[],
        comments_by_car=cmts,
        chart_index=chart_idx,
    )
    assert len(charts) == 4
    c1, c2, c3 = charts[0], charts[1], charts[2]
    assert c1['car'] == 1 and c1['comment'] == '自力。'
    assert len(c1['radar']) == 6
    assert c1['vPct'] == 80.0 and c1['vN'] == 10
    skill_lbls = [s['lbl'] for s in c1['skills']]
    assert any('同級突出' in s for s in skill_lbls)
    assert any('踏み合い強い' in s for s in skill_lbls)
    assert 'vs 2番 佐藤 次郎：3勝1敗' in c1['h2h']
    assert c2['dhAlert'] is not None and 'ヒモ穴候補' in c2['dhAlert']['tag']
    assert c3['dhAlert'] is not None and '別線穴候補' in c3['dhAlert']['tag']

    payload = {
        'generated_at_jst': '2026-12-16 23:55 JST',
        'day_label_ja': '12月16日（水）',
        'today_ymd': '20261216',
        'model_suite': 'v4.2-test',
        'venues': ['西武園'],
        'all_races': [],
        'top5_ss_picks': [],
        'upset_races': [],
        'jusho_meetings': [],
        'results_summary': site.summarize_results([]),
        'history_days': [],
    }
    html = site.render_standalone_html(payload)
    assert 'data-alloc="smart"' in html
    assert 'function renderRadarSvg(' in html
    assert 'function renderRiderChartsHtml(' in html
    assert 'function renderDarkHorseAlertsHtml(' in html





