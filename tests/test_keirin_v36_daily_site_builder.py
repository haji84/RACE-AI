from datetime import datetime
import json
from pathlib import Path

from scripts import keirin_v36_daily_site_builder as site


def _sample_tri_ranked():
    return [
        ((1, 2, 3), 0.16),
        ((1, 2, 4), 0.14),
        ((1, 4, 2), 0.09),
        ((1, 2, 5), 0.08),
        ((1, 3, 2), 0.07),
        ((1, 4, 3), 0.05),
        ((4, 1, 3), 0.04),
        ((3, 5, 1), 0.03),
        ((5, 3, 2), 0.025),
        ((2, 1, 4), 0.02),
    ]


def test_extract_settlement_from_payouts_even_without_results():
    now = datetime(2026, 12, 10, 21, 18, tzinfo=site.JST)
    parsed = {
        'results': [],
        'payouts': [
            ('20261210', '74', '高知', 2, '2車単', '1-4', 750, 5, '2026-12-10T21:18:00+09:00'),
            ('20261210', '74', '高知', 2, '3連単', '1-4-3', 2990, 15, '2026-12-10T21:18:00+09:00'),
        ],
    }
    raw = site.extract_settlement(parsed, now)
    assert raw is not None
    assert raw['tri_combo'] == '1-4-3'
    assert raw['tri_payout'] == 2990
    assert raw['tri_popularity'] == 15
    assert raw['exa_combo'] == '1-4'
    assert raw['exa_payout'] == 750


def test_reconcile_race_settlement_kochi2r_exact_merihari_profit():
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
        'exacta_top4': [
            {'combo': '1-2', 'prob': 0.4117},
            {'combo': '1-4', 'prob': 0.1647},
        ],
        'upset_picks': [{'combo': '4-1-3', 'prob': 0.04, 'tag': '別線強襲'}],
    }
    raw = {
        'settled_at_jst': '2026-12-10 21:18 JST',
        'settled_hm': '21:18',
        'tri_combo': '1-4-3',
        'tri_payout': 2990,
        'tri_popularity': 15,
        'tri_all': [{'combo': '1-4-3', 'payout': 2990, 'popularity': 15}],
        'exa_combo': '1-4',
        'exa_payout': 750,
        'exa_popularity': 5,
        'exa_all': [{'combo': '1-4', 'payout': 750, 'popularity': 5}],
    }
    st = site.reconcile_race_settlement(race, raw)
    assert st['hit_6'] is True
    assert st['hit_12'] is True
    assert st['hit_exa4'] is True
    assert st['hit_rank'] == 6
    assert st['merihari6_stake'] == 1000
    assert st['merihari6_return'] == 2990
    assert st['merihari6_profit'] == 1990
    assert st['result_badge'] == '🎯 6点的中'


def test_compute_upset_profile_and_tier_classification():
    card_contested = {
        'competition': 'S_CLASS',
        'line_contested': True,
        'line_groups': [[1, 2], [3, 4], [5, 6], [7]],
        'riders': [
            {'car': c, 'points': 110.0 - c * 2.0} for c in range(1, 8)
        ],
    }
    car_to_name = {c: f'選手{c}' for c in range(1, 8)}
    low_tri = [((c1, c2, c3), 0.025) for c1, c2, c3 in [
        (1, 2, 3), (2, 1, 3), (1, 2, 4), (2, 1, 5), (3, 4, 1), (5, 6, 7), (4, 3, 2), (7, 1, 5), (3, 1, 4), (5, 1, 3), (2, 4, 6),
    ]]
    up = site.compute_upset_profile(
        card_contested, low_tri, models_agreed=False, bante_type='risk', car_to_name=car_to_name,
    )
    assert up['upset_algo_v'] == 2
    assert up['upset_score'] >= 70
    assert up['upset_level'] == '大荒れ警戒'
    assert any('番手競り' in r for r in up['upset_reasons'])
    assert len(up['upset_picks']) >= 4
    up_combos = {p['combo'] for p in up['upset_picks']}
    # Must strictly exclude chalk top-3 AND main-line (1, 2) suji combos
    for forbidden in ('1-2-3', '2-1-3', '1-2-4', '2-1-5'):
        assert forbidden not in up_combos

    races = [
        {
            'race_id': '202612107401', 'venue_name': '高知', 'rno': 1, 'cutoff_jst': '20:40',
            'field_size': 7, 'line_contested': False, 'line_groups': [[1, 2], [3, 4], [5, 6, 7]],
            'models_agreed': True, 'top6_prob': 0.58, 'top8_prob': 0.67, 'top10_prob': 0.72, 'top12_prob': 0.76,
            'upset_score': 18, 'trifecta_top12': [{'combo': '1-2-3', 'prob': 0.2, 'stake_6pt_1000yen': 1000}],
            'exacta_top4': [{'combo': '1-2', 'prob': 0.4}], 'settlement': None,
        },
        {
            'race_id': '202612107402', 'venue_name': '高知', 'rno': 2, 'cutoff_jst': '21:05',
            'field_size': 7, 'line_contested': True, 'line_groups': [[1, 2], [3, 4], [5, 6], [7]],
            'models_agreed': False, 'top6_prob': 0.15, 'top8_prob': 0.20, 'top10_prob': 0.24, 'top12_prob': 0.28,
            'upset_score': up['upset_score'], 'upset_level': up['upset_level'],
            'upset_reasons': up['upset_reasons'], 'upset_dark_horses': up['upset_dark_horses'],
            'upset_picks': up['upset_picks'],
            'trifecta_top12': [{'combo': '1-2-3', 'prob': 0.025, 'stake_6pt_1000yen': 1000}],
            'exacta_top4': [{'combo': '1-2', 'prob': 0.1}], 'settlement': None,
        },
    ]
    site.assign_reliability_tiers(races)
    assert races[0]['rank_tier'] == 'SS'
    assert races[1]['rank_tier'] == 'UPSET'


def test_render_standalone_html_zero_cdn_and_all_four_tabs(tmp_path: Path):
    payload = {
        'today_ymd': '20261210',
        'generated_at_jst': '2026-12-10 21:20 JST',
        'day_label_ja': '2026年12月10日（木）',
        'updated_hm': '21:20',
        'all_races': [
            {
                'race_id': '202612107402',
                'venue_name': '高知',
                'rno': 2,
                'race_type': 'ガールズ予選2',
                'field_size': 7,
                'cutoff_jst': '21:05',
                'line_groups': [[1], [2], [3], [4], [5], [6], [7]],
                'line_contested': False,
                'models_agreed': True,
                'v3_top1_car': 1,
                'v3_top1_name': '吉川 美穂',
                'rank_tier': 'SS',
                'rank_badge': '👑 超厳選SS',
                'confidence_order': 1,
                'solid_rank_order': 1,
                'upset_order': 2,
                'top6_prob': 0.598,
                'top8_prob': 0.672,
                'top10_prob': 0.722,
                'top12_prob': 0.766,
                'upset_score': 15,
                'upset_level': '堅実寄り',
                'upset_reasons': ['軸の優位性が高く波乱要素少なめ'],
                'upset_dark_horses': [],
                'upset_picks': [{'combo': '1-4-3', 'prob': 0.041, 'tag': '中穴展開'}],
                'trifecta_top12': [{'combo': '1-4-3', 'prob': 0.041, 'stake_6pt_1000yen': 100}],
                'exacta_top4': [{'combo': '1-4', 'prob': 0.165}],
                'snapshot_kind': '事前確定',
                'settlement': {
                    'settled_hm': '21:18', 'tri_combo': '1-4-3', 'tri_payout': 2990, 'tri_popularity': 15,
                    'exa_combo': '1-4', 'exa_payout': 750, 'hit_6': True, 'hit_10': True, 'hit_12': True,
                    'hit_exa4': True, 'hit_upset': True, 'hit_rank': 6,
                    'merihari6_stake': 1000, 'merihari6_return': 2990, 'merihari6_profit': 1990,
                    'is_big_upset': False, 'is_mid_upset': False, 'result_badge': '🎯 6点的中', 'status_kind': 'hit6',
                },
                'url': 'https://keirin.kdreams.jp/kochi/racedetail/7420261209020002/',
            },
        ],
    }
    payload['results_summary'] = site.summarize_results(payload['all_races'])
    html = site.render_standalone_html(payload)
    # Zero external CDN links
    assert 'cdn.tailwindcss.com' not in html
    assert 'unpkg.com' not in html
    assert 'jsdelivr.net' not in html
    # All 4 tabs present in Japanese
    for label in ('🎯 勝負', '📋 全レース', '💥 荒れ予想', '📊 結果・収支'):
        assert label in html
    # Embedded JSON parses cleanly
    marker = 'const DATA = '
    start = html.index(marker) + len(marker)
    end = html.index(';\n    let state', start)
    parsed_data = json.loads(html[start:end].replace('<\\/', '</'))
    assert parsed_data['totalScored'] == 1
    assert parsed_data['summary']['overall']['hit6'] == 1
    assert parsed_data['summary']['overall']['merihari6_profit'] == 1990
