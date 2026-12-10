import numpy as np

from race_ai import keirin_v4_upset_ensemble as v4


def _dummy_v3_card(race_id='202611107401', contested=False):
    riders = []
    for c in range(1, 8):
        riders.append({
            'car': c,
            'style': 'NIGE' if c in (1, 3) else ('MAKURI' if c == 5 else 'MARK'),
            'rider_class': 'S1',
            'mark_rank': c if c <= 5 else None,
            'points': 108.0 - c * 1.5,
            'win_rate': 35.0 - c * 4.0,
            'top2_rate': 50.0 - c * 5.0,
            'top3_rate': 65.0 - c * 6.0,
            'age': 28 + c,
            'gear': 3.92,
            'h_count': 4 if c in (1, 3) else 0,
            'b_count': 10 if c in (1, 3) else 1,
            'history_features': {
                'hist_recent5_b_rate': 0.8 if c in (1, 3) else 0.1,
                'hist_b_hold_top3_rate': 0.45 if c == 1 else 0.30,
                'hist_recent3_incident_flag': 1.0 if c == 1 else 0.0,
                'hist_meeting_avg_rank': 4.5 if c == 1 else (1.5 if c == 5 else 3.0),
                'hist_form_trend': -0.25 if c == 1 else 0.10,
            },
        })
    return {
        'race_id': race_id,
        'riders': riders,
        'line_groups': None if contested else [[1, 2], [3, 4], [5, 6], [7]],
        'line_contested': contested,
        'competition': 'S_CLASS',
        'meeting_grade': 'F1',
        'round_stage': '予選',
        'pair_coop_matrix': {},
        'h2h_matrix': {},
    }


def test_context_v4_pace_clash_and_vulnerability_signals():
    ctx = v4.context_v4(_dummy_v3_card())
    assert ctx.static.shape == (7, len(v4.BASE_V4))
    _, mat0 = ctx.choices(())
    assert mat0.shape == (7, len(v4.FEATURES_V4))
    _, mat2 = ctx.choices((0, 1))
    assert mat2.shape == (5, len(v4.FEATURES_V4))

    # Pace clash between car 1 and car 3 (both high B-rate) must be positive
    assert ctx.race_signals['race_leader_b_clash'] > 0.5
    assert ctx.race_signals['race_fav_vulnerability'] > 1.5
    # Car 5 (3rd line makuri) & Car 7 (solo) must receive positive pace_war_beneficiary
    ben_idx = v4.BASE_V4.index('is_pace_war_beneficiary')
    vic_idx = v4.BASE_V4.index('is_pace_war_victim')
    assert ctx.static[0, vic_idx] > 0.0  # car 1 colliding leader
    assert ctx.static[2, vic_idx] > 0.0  # car 3 colliding leader
    assert ctx.static[4, ben_idx] > 0.0  # car 5 3rd-line makuri beneficiary
    assert ctx.static[6, ben_idx] > 0.0  # car 7 solo beneficiary
    # Car 5 outperforming points rank (pts_rank=5, meeting_avg=1.5 -> +3.5)
    ov_idx = v4.BASE_V4.index('rider_meeting_overperform')
    assert ctx.static[4, ov_idx] > 2.5


def test_stacking_and_upset_feature_extraction():
    ctx = v4.context_v4(_dummy_v3_card())
    tri_v4 = {(1, 2, 3): 0.20, (5, 6, 7): 0.15, (3, 4, 1): 0.15, (7, 5, 2): 0.50}
    tri_dt = {(1, 2, 3): 0.45, (3, 4, 1): 0.30, (5, 6, 7): 0.15, (7, 5, 2): 0.10}
    p2 = {c: 2.0 / 7.0 for c in range(1, 8)}
    p3 = {c: 3.0 / 7.0 for c in range(1, 8)}
    stacked = v4.stack_trifecta_distribution(tri_v4, tri_dt, p2, p3, w_dt=0.25, alpha_top2=0.2, beta_top3=0.2)
    assert abs(sum(stacked.values()) - 1.0) < 1e-6

    markets = v4.derive_markets_from_stacked(stacked, p2, p3)
    for m in ('trifecta', 'exacta', 'trio', 'quinella'):
        assert abs(sum(markets[m].values()) - 1.0) < 1e-6

    vec, fmap = v4.extract_upset_features(ctx, tri_v4, tri_dt)
    assert vec.shape == (len(v4.UPSET_FEATURES),)
    assert np.all(np.isfinite(vec))
    assert fmap['models_agreed'] == 0.0
    assert fmap['kl_v4_dt'] > 0.0
    assert v4.classify_upset_archetype_ja(fmap) == '先行共倒れ・別線強襲型'
