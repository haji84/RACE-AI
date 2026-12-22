"""Unit tests for Keirin v4.5 All-5-Pillars Chaos Engine."""
from __future__ import annotations

from race_ai import keirin_v4_upset_ensemble as v4
from race_ai import keirin_v45_chaos_engine as v45


def test_comment_nlp_lexicon_and_race_aggregation():
    s1 = v45.analyze_rider_comment('積極的に先行して主導権を取る')
    assert s1['pace_intent'] is True and '積極先行' in s1['tags']

    s2 = v45.analyze_rider_comment('位置こだわらず飛びつきも視野に何でもやる')
    assert s2['seri_intent'] is True and '競り/飛びつき' in s2['tags']

    s3 = v45.analyze_rider_comment('落車明けで少し重いがセッティング修正')
    assert s3['bad_form'] is True and s3['good_form'] is False

    s4 = v45.analyze_rider_comment('---')
    assert s4['has_comment'] is False and s4['tags'] == []

    agg = v45.analyze_race_comments(
        {
            1: '脚が重くて不安',
            2: '先行基本でカマシたい',
            3: '積極先行で出し切る',
            4: '前々から主導権',
            5: '位置こだわらず飛びつき狙う',
        },
        fav1=1,
    )
    assert agg['fav1_bad_comment'] is True
    assert len(agg['pace_cars']) == 3
    assert agg['seri_cars'] == [5]
    assert any('踏み合い' in n for n in agg['notes'])
    assert any('飛びつき' in n for n in agg['notes'])


def test_komagire_and_env_helpers():
    assert v45.classify_komagire(9, False, [[1, 2], [3, 4], [5, 6], [7, 8], [9]])[:2] == (0, 1)
    assert v45.classify_komagire(7, False, [[1, 2], [3, 4], [5, 6], [7]])[:2] == (1, 0)
    assert v45.classify_komagire(7, False, [[1, 2, 3], [4, 5, 6, 7]])[:2] == (0, 0)
    assert v45.classify_komagire(7, True, [[1], [2], [3], [4], [5], [6], [7]])[:2] == (0, 0)
    assert v45.norm_race_type_code('S級準決勝') == 4
    assert v45.norm_race_type_code('A級特選') == 3
    assert v45.parse_wind_speed('3.5m') == 3.5
    assert v45.parse_wind_speed('') == -1.0


def test_v45_chaos_engine_end_to_end_with_bundle_and_smart_money():
    bundle = v45.load_v45_chaos_bundle()
    assert bundle is not None

    # Construct a realistic 7-car 超細切れ戦 (2x3 + 1 solo) card
    v2_card = {
        'race_id': '202612222807',
        'line_groups': [[1, 2], [3, 4], [5, 6], [7]],
        'line_contested': False,
        'riders': [
            {'car': i, 'points': 108.0 - i * 0.4, 'style': ('NIGE' if i in (1, 3, 5) else 'MARK')}
            for i in range(1, 8)
        ],
    }
    ctx = v4.context_v4(v2_card, include_v42=True, include_v44=True)
    card = {
        **v2_card,
        'venue_name': '立川',
        'race_type': 'S級選抜',
        'grade': 'G3',
        'is_girls': False,
        'wind_speed': '3.2m',
        'weather': '晴',
        'riders': [
            {**r, 'style': ('逃' if r['car'] in (1, 3, 5) else '追')}
            for r in v2_card['riders']
        ],
    }

    # Flat/chaotic base trifecta distribution (top6 < 0.20)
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

    # Mock live 2車単 odds where car 6 (AI 6th) is heavily backed by smart money!
    odds_exa = {}
    for a in cars:
        for b in cars:
            if a == b:
                continue
            odds_exa[f'{a}-{b}'] = 4.5 if a == 6 else (18.0 + a * 2.0 + b)

    res = v45.enhance_race_with_v45_chaos(
        ctx=ctx,
        base_tri=base_tri,
        card=card,
        comments_by_car={1: '先行基本だが脚重い', 3: 'カマシて主導権', 5: '積極的に先行', 7: '位置こだわらず飛びつき'},
        odds_exa=odds_exa,
        bundle=bundle,
    )
    assert res['v45_active'] is True
    assert 0.0 < res['man_shaken_pct'] < 100.0
    assert 0.0 < res['fav_fade_pct'] < 100.0
    assert res['komagire_label'] == '7車超細切れ戦(2車×3+単騎1)'
    assert len(res['chigire6_picks']) == 6
    assert len(res['cross12_picks']) == 12
    assert len(res['multibet_trio6']) == 6
    assert len(res['multibet_qui6']) == 6
    assert any(a['car'] == 6 for a in res['smart_money_alerts'])
    assert abs(sum(res['regime_tri'].values()) - 1.0) < 1e-6
    assert abs(sum(res['smart_tri'].values()) - 1.0) < 1e-6
