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

    # v4.2 extension (105 base / 136 order features)
    ctx42 = v4.context_v4(_dummy_v3_card(), include_v42=True)
    assert ctx42.static.shape == (7, len(v4.BASE_V42))
    _, mat42 = ctx42.choices(())
    assert mat42.shape == (7, len(v4.FEATURES_V42))
    assert np.all(np.isfinite(ctx42.static[:, -len(v4.V42_EXTRA_NUMERIC):]))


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


def test_stage3_specialist_features_and_exacta_preservation():
    card = _dummy_v3_card()
    card['line_groups'] = [[1, 2, 7], [3, 4], [5, 6]]
    ctx = v4.context_v4(card)

    # Case 1: 1-2 same-line suji (1st=car1 idx0, 2nd=car2 idx1) -> car7 idx6 is 3rd behind suji, car3 idx2 is strongest rival leader
    options, mat = v4.stage3_choices(ctx, 0, 1)
    assert mat.shape == (5, len(v4.FEATURES_V4_STAGE3))
    i_same = v4.FEATURES_V4_STAGE3.index('s3_is_12_same_line')
    i_3rd = v4.FEATURES_V4_STAGE3.index('s3_is_3rd_behind_12_suji')
    i_riv = v4.FEATURES_V4_STAGE3.index('s3_is_strongest_rival_leader')
    i_rk = v4.FEATURES_V4_STAGE3.index('s3_pts_rank_remaining')

    assert np.all(mat[:, i_same] == 1.0)
    assert mat[options.index(6), i_3rd] == 1.0  # car 7 is 3rd behind 1-2
    assert mat[options.index(2), i_3rd] == 0.0
    assert mat[options.index(2), i_riv] == 1.0  # car 3 is strongest rival leader
    assert mat[options.index(2), i_rk] == 1.0   # car 3 has highest points among remaining (3,4,5,6,7)

    # Case 2: cross-line 1-3 (idx0, idx2) -> car4 idx3 is direct follower of p1, car2 idx1 is direct follower of p0
    opts2, mat2 = v4.stage3_choices(ctx, 0, 2)
    i_fp1 = v4.FEATURES_V4_STAGE3.index('s3_is_direct_follower_of_p1')
    i_fp0 = v4.FEATURES_V4_STAGE3.index('s3_is_direct_follower_of_p0_cross')
    assert mat2[opts2.index(3), i_fp1] == 1.0
    assert mat2[opts2.index(1), i_fp0] == 1.0

    # Exact preservation of P(c1, c2) marginal during blend_stage3_into_trifecta
    tri_base = {
        (1, 2, 3): 0.30, (1, 2, 4): 0.20, (1, 2, 7): 0.10,
        (3, 1, 2): 0.25, (3, 1, 4): 0.15,
    }
    s3_cond = {
        (1, 2): {3: 0.10, 4: 0.20, 7: 0.70},
        (3, 1): {2: 0.80, 4: 0.20},
    }
    for mode in ('log', 'linear'):
        blended = v4.blend_stage3_into_trifecta(tri_base, s3_cond, w_s3=0.6, mode=mode)
        assert abs(sum(blended.values()) - 1.0) < 1e-9
        # Marginal for (1, 2) must stay 0.60 and for (3, 1) must stay 0.40
        assert abs(sum(v for (a, b, _), v in blended.items() if (a, b) == (1, 2)) - 0.60) < 1e-9
        assert abs(sum(v for (a, b, _), v in blended.items() if (a, b) == (3, 1)) - 0.40) < 1e-9
        # Car 7 must gain share under (1, 2)
        assert blended[(1, 2, 7)] > tri_base[(1, 2, 7)]

    # End-to-end mini fit + calibrate + predict + tune
    examples = [(ctx, (1, 2, 7)) for _ in range(12)] + [(ctx, (1, 2, 3)) for _ in range(8)]
    b_s3 = v4.fit_stage3_specialist(examples, num_rounds=5, min_data_in_leaf=2, threads=1)
    t_s3 = v4.calibrate_stage3_temperature(b_s3, examples[:6], threads=1)
    assert 0.4 <= t_s3 <= 3.0
    preds = v4.predict_stage3_conditionals(b_s3, [ctx], temperature=t_s3, threads=1)
    assert len(preds) == 1
    assert abs(sum(preds[0][(1, 2)].values()) - 1.0) < 1e-6
    tuned = v4.tune_stage3_blend([tri_base], [preds[0]], [[(1, 2, 7)]])
    assert tuned['mode'] in ('log', 'linear')
    assert 0.0 <= tuned['w_s3'] <= 1.0


def test_stage1_stage2_and_split_stage3_orthogonality():
    card = _dummy_v3_card()
    card['line_groups'] = [[1, 2, 7], [3, 4], [5, 6]]
    ctx = v4.context_v4(card)

    opts2, mat2 = v4.stage2_choices(ctx, 0)
    assert mat2.shape == (6, len(v4.FEATURES_V4_STAGE2))
    assert mat2[opts2.index(1), v4.FEATURES_V4_STAGE2.index('s2_is_direct_bante_of_p0')] == 1.0
    assert mat2[opts2.index(2), v4.FEATURES_V4_STAGE2.index('s2_is_strongest_rival_leader')] == 1.0

    tri_base = {
        (1, 2, 7): 0.25, (1, 2, 3): 0.15,
        (1, 3, 2): 0.12, (1, 3, 4): 0.08,
        (3, 4, 1): 0.25, (3, 4, 2): 0.15,
    }
    # Stage-1 blend must preserve P(c2, c3 | c1) ratios exactly
    s1 = {1: 0.80, 3: 0.20}
    b1 = v4.blend_stage1_into_trifecta(tri_base, s1, w_s1=0.5, mode='linear')
    assert abs(sum(b1.values()) - 1.0) < 1e-9
    assert abs(b1[(1, 2, 7)] / b1[(1, 2, 3)] - 0.25 / 0.15) < 1e-9

    # Stage-2 blend must preserve P(c1) and P(c3 | c1, c2) ratios exactly
    s2 = {1: {2: 0.30, 3: 0.70}, 3: {4: 1.0}}
    b2 = v4.blend_stage2_into_trifecta(tri_base, s2, w_s2=0.5, mode='linear')
    assert abs(sum(b2.values()) - 1.0) < 1e-9
    assert abs(sum(v for (a, _, _), v in b2.items() if a == 1) - 0.60) < 1e-9
    assert abs(b2[(1, 2, 7)] / b2[(1, 2, 3)] - 0.25 / 0.15) < 1e-9

    # Split Stage-3 blend must apply w_same to (1, 2) and w_cross to (1, 3)
    s3 = {(1, 2): {7: 0.10, 3: 0.90}, (1, 3): {2: 0.10, 4: 0.90}, (3, 4): {1: 0.50, 2: 0.50}}
    b3 = v4.blend_stage3_split(ctx, tri_base, s3, w_same=0.0, w_cross=1.0, mode='linear')
    assert abs(b3[(1, 2, 7)] - tri_base[(1, 2, 7)]) < 1e-9  # same-line unchanged when w_same=0
    assert b3[(1, 3, 4)] > b3[(1, 3, 2)]                   # cross-line replaced when w_cross=1

    # End-to-end mini S1 & S2 train/cal/predict
    examples = [(ctx, (1, 2, 7)) for _ in range(10)] + [(ctx, (3, 4, 1)) for _ in range(10)]
    m1 = v4.fit_stage1_specialist(examples, num_rounds=5, min_data_in_leaf=2, threads=1)
    t1 = v4.calibrate_stage1_temperature(m1, examples[:6], threads=1)
    p1 = v4.predict_stage1_probs(m1, [ctx], temperature=t1, threads=1)
    assert abs(sum(p1[0].values()) - 1.0) < 1e-6

    m2 = v4.fit_stage2_specialist(examples, num_rounds=5, min_data_in_leaf=2, threads=1)
    t2 = v4.calibrate_stage2_temperature(m2, examples[:6], threads=1)
    p2 = v4.predict_stage2_conditionals(m2, [ctx], temperature=t2, threads=1)
    assert abs(sum(p2[0][1].values()) - 1.0) < 1e-6


