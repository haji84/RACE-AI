"""Keirin v4.0 Pace-Clash Order Model, Direct Top-2/3 Inclusion Stacking & 25-Feature ML Upset Classifier.

100% odds-independent. Leaves ``keirin_learned_order`` (v1), ``v2``, and ``v3`` untouched while
building three tightly integrated, strictly leak-free upgrades:

  1. ``v4.0`` Order Booster (+9 pace-clash / favorite-vulnerability / meeting-overperform features
     on top of v3.9's 121 features = 130 features total).
  2. Direct ``Top-2`` & ``Top-3`` Inclusion LightGBM Models + Regime-Aware 3-Model Stacking
     (``v4.0`` + ``DT-R1`` + Direct ``Top-2/Top-3`` inclusion) producing calibrated Trifecta,
     Trio (3連複), Exacta (2車単), and Quinella (2車複) distributions.
  3. 25-Feature ML Upset Classifier predicting calibrated ``P(payout >= 3,000円)`` and
     ``P(payout >= 10,000円)`` plus Japanese upset archetype classification
     (先行共倒れ型 / 本命失速型 / 混戦・ヒモ荒れ型).
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from math import isfinite, log
from typing import Any

import lightgbm as lgb
import numpy as np
from scipy.optimize import minimize

from . import keirin_learned_order_v2 as v2
from . import keirin_learned_order_v3 as v3
from .keirin_joint_finish import JointFinish

SCHEMA = 'RACE_AI_KEIRIN_V4_UPSET_ENSEMBLE'
NAN = float('nan')
EPS = 1e-12

V4_EXTRA_NUMERIC = (
    'race_leader_b_clash',
    'race_leader_b_ratio',
    'is_pace_war_victim',
    'is_pace_war_beneficiary',
    'race_pts_gap_1_to_3',
    'race_pts_gap_1_to_5',
    'race_fav_vulnerability',
    'my_fav_shock_benefit',
    'rider_meeting_overperform',
)

BASE_V4 = v3.BASE + V4_EXTRA_NUMERIC
FEATURES_V4 = BASE_V4 + v3.CONDITIONAL
CATEGORICAL_V4 = v3.CATEGORICAL

UPSET_FEATURES = (
    'top1_prob',
    'top3_prob',
    'top6_prob',
    'top8_prob',
    'top12_prob',
    't8_minus_t6',
    't12_minus_t6',
    'trifecta_entropy',
    'win_entropy',
    'top1_win_prob',
    'top2_win_prob',
    'win_gap_1_to_2',
    'models_agreed',
    'kl_v4_dt',
    'js_v4_dt',
    'top3_win_overlap',
    'race_leader_b_clash',
    'race_leader_b_ratio',
    'race_fav_vulnerability',
    'race_pts_gap_1_to_3',
    'race_pts_gap_1_to_5',
    'pts_std',
    'field_size',
    'multi_lines',
    'solos',
    'max_line',
    'line_contested',
    'bank_straight_m',
    'is_girls',
)


@dataclass(frozen=True)
class ContextV4:
    """v4.0 race context extending ContextV3 with 9 pace-clash & vulnerability static features."""
    race_id: str
    cars: tuple[int, ...]
    static: np.ndarray  # (n_cars, len(BASE_V4))
    lines: tuple[int, ...] | None
    pair_coop: np.ndarray
    h2h: np.ndarray | None = None
    meta: dict = field(default_factory=dict)
    race_signals: dict[str, float] = field(default_factory=dict)

    def choices(self, prefix: tuple[int, ...]):
        # Delegate conditional columns to a lightweight ContextV3 view over the first len(v3.BASE) cols,
        # then stitch back the full BASE_V4 static matrix so all conditional logic stays 100% consistent.
        v3_view = v3.ContextV3(
            race_id=self.race_id,
            cars=self.cars,
            static=self.static[:, :len(v3.BASE)],
            lines=self.lines,
            pair_coop=self.pair_coop,
            h2h=self.h2h,
            meta=self.meta,
        )
        options, v3_mat = v3_view.choices(prefix)
        cond_cols = v3_mat[:, len(v3.BASE):]
        extra_cols = self.static[list(options), len(v3.BASE):]
        return options, np.column_stack((v3_mat[:, :len(v3.BASE)], extra_cols, cond_cols))


def context_v4(v3_card: dict[str, Any], *, venue_geometry=None) -> ContextV4:
    """Build ContextV4 from a v3-enriched (odds-free) card."""
    base_v3 = v3.context(v3_card, venue_geometry=venue_geometry)
    n = len(base_v3.cars)
    extra = np.zeros((n, len(V4_EXTRA_NUMERIC)), dtype=np.float32)

    pts_idx = v3.BASE.index('points')
    pos_idx = v3.BASE.index('line_role')
    style_idx = v3.BASE.index('style')
    b_cnt_idx = v3.BASE.index('b_count')
    hist_b_idx = v3.BASE.index('hist_recent5_b_rate')
    b_hold_idx = v3.BASE.index('hist_b_hold_top3_rate')
    inc_idx = v3.BASE.index('hist_recent3_incident_flag')
    meet_rk_idx = v3.BASE.index('hist_meeting_avg_rank')
    trend_idx = v3.BASE.index('hist_form_trend')
    straight_idx = v3.BASE.index('bank_straight_m')
    solo_idx = v3.BASE.index('is_solo')

    pts = base_v3.static[:, pts_idx]
    valid_pts = [float(x) for x in pts if np.isfinite(x)]
    sorted_pts = sorted(valid_pts, reverse=True)
    pts_std = float(np.std(valid_pts)) if len(valid_pts) >= 2 else 0.0
    gap_1_3 = (sorted_pts[0] - sorted_pts[2]) if len(sorted_pts) >= 3 else (
        (sorted_pts[0] - sorted_pts[-1]) if len(sorted_pts) >= 2 else 0.0
    )
    gap_1_5 = (sorted_pts[0] - sorted_pts[4]) if len(sorted_pts) >= 5 else (
        (sorted_pts[0] - sorted_pts[-1]) if len(sorted_pts) >= 2 else 0.0
    )

    # Identify points rank per rider (1 = highest points)
    order_pts = sorted(
        range(n),
        key=lambda i: (-(float(pts[i]) if np.isfinite(pts[i]) else -1e9), base_v3.cars[i]),
    )
    pts_rank = {idx: rk for rk, idx in enumerate(order_pts, start=1)}
    fav_idx = order_pts[0] if order_pts else 0

    # Favorite vulnerability (recent incident + poor meeting rank + negative form trend)
    fav_inc = float(base_v3.static[fav_idx, inc_idx]) if np.isfinite(base_v3.static[fav_idx, inc_idx]) else 0.0
    fav_mrk = float(base_v3.static[fav_idx, meet_rk_idx]) if np.isfinite(base_v3.static[fav_idx, meet_rk_idx]) else NAN
    fav_trd = float(base_v3.static[fav_idx, trend_idx]) if np.isfinite(base_v3.static[fav_idx, trend_idx]) else 0.0
    fav_vuln = (
        fav_inc * 1.5
        + (max(0.0, fav_mrk - 2.5) * 0.55 if isfinite(fav_mrk) else 0.0)
        + max(0.0, -fav_trd) * 1.8
    )

    # Leader B-count / hist_b_rate clash across distinct lines
    leader_aggr: list[tuple[float, int, int]] = []  # (aggression, rider_idx, line_id)
    if base_v3.lines is not None:
        by_line: dict[int, list[int]] = defaultdict(list)
        for i in range(n):
            by_line[base_v3.lines[i]].append(i)
        for lid, members in by_line.items():
            if len(members) < 2:
                continue
            lead_i = next((i for i in members if base_v3.static[i, pos_idx] == 1.0), members[0])
            hb = float(base_v3.static[lead_i, hist_b_idx]) if np.isfinite(base_v3.static[lead_i, hist_b_idx]) else NAN
            bc = float(base_v3.static[lead_i, b_cnt_idx]) if np.isfinite(base_v3.static[lead_i, b_cnt_idx]) else NAN
            bc_norm = min(1.0, max(0.0, bc / 12.0)) if isfinite(bc) else NAN
            if isfinite(hb) and isfinite(bc_norm):
                aggr = 0.6 * hb + 0.4 * bc_norm
            elif isfinite(hb):
                aggr = hb
            elif isfinite(bc_norm):
                aggr = bc_norm
            else:
                st = base_v3.static[lead_i, style_idx]
                aggr = 0.45 if st == 0.0 else (0.20 if st == 1.0 else 0.05)
            leader_aggr.append((aggr, lead_i, lid))

    leader_aggr.sort(key=lambda x: -x[0])
    if len(leader_aggr) >= 2:
        b1, lead1_i, lid1 = leader_aggr[0]
        b2, lead2_i, lid2 = leader_aggr[1]
        b_clash = float(min(b1, b2))
        b_ratio = float(b2 / (b1 + 0.15))
        clashing_leaders = {lead1_i, lead2_i} if b_clash >= 0.15 else set()
        clashing_lines = {lid1, lid2} if b_clash >= 0.15 else set()
    else:
        b_clash = 0.0
        b_ratio = 0.0
        clashing_leaders = set()
        clashing_lines = set()

    s_raw = float(base_v3.static[0, straight_idx]) if (n > 0 and np.isfinite(base_v3.static[0, straight_idx])) else 50.0
    straight_scale = s_raw / 50.0

    for i in range(n):
        extra[i, 0] = b_clash
        extra[i, 1] = b_ratio

        # is_pace_war_victim
        if i in clashing_leaders:
            bh = float(base_v3.static[i, b_hold_idx]) if np.isfinite(base_v3.static[i, b_hold_idx]) else 0.40
            extra[i, 2] = float(b_clash * (1.2 - bh) * straight_scale)

        # is_pace_war_beneficiary (3rd-line leader/makuri, solo rider, or non-clashing stalker)
        if b_clash > 0.0 and base_v3.lines is not None:
            my_lid = base_v3.lines[i]
            is_solo = bool(base_v3.static[i, solo_idx] == 1.0)
            my_pos = float(base_v3.static[i, pos_idx]) if np.isfinite(base_v3.static[i, pos_idx]) else 0.0
            my_st = base_v3.static[i, style_idx]
            is_mak_sashi = my_st in (1.0, 2.0, 3.0, 4.0)
            if is_solo or (my_lid not in clashing_lines):
                role_m = 1.35 if (is_solo or my_pos == 1.0) else 0.95
                extra[i, 3] = float(b_clash * straight_scale * role_m * (1.2 if is_mak_sashi else 0.8))
            elif my_pos >= 2.0:
                # Follower behind clashing leader can still benefit modestly on long straight if switcher
                extra[i, 3] = float(b_clash * straight_scale * 0.35)

        extra[i, 4] = gap_1_3
        extra[i, 5] = gap_1_5
        extra[i, 6] = fav_vuln
        extra[i, 7] = (-fav_vuln if i == fav_idx else fav_vuln * (1.0 / max(1.0, pts_rank[i] - 1.0)))

        # rider_meeting_overperform: positive when beating points-expected rank in THIS meeting
        mrk = float(base_v3.static[i, meet_rk_idx]) if np.isfinite(base_v3.static[i, meet_rk_idx]) else NAN
        extra[i, 8] = float(pts_rank[i] - mrk) if isfinite(mrk) else 0.0

    static_v4 = np.column_stack((base_v3.static, extra))
    lg = v3_card.get('line_groups') or []
    race_signals = {
        'race_leader_b_clash': float(b_clash),
        'race_leader_b_ratio': float(b_ratio),
        'race_fav_vulnerability': float(fav_vuln),
        'race_pts_gap_1_to_3': float(gap_1_3),
        'race_pts_gap_1_to_5': float(gap_1_5),
        'pts_std': float(pts_std),
        'field_size': float(n),
        'multi_lines': float(sum(1 for g in lg if len(g) >= 2)),
        'solos': float(sum(1 for g in lg if len(g) == 1)),
        'max_line': float(max((len(g) for g in lg), default=1)),
        'line_contested': float(1.0 if v3_card.get('line_contested') else 0.0),
        'bank_straight_m': float(s_raw),
        'is_girls': float(1.0 if v3_card.get('competition') == 'GIRLS' else 0.0),
    }
    return ContextV4(
        race_id=base_v3.race_id,
        cars=base_v3.cars,
        static=static_v4,
        lines=base_v3.lines,
        pair_coop=base_v3.pair_coop,
        h2h=base_v3.h2h,
        meta=dict(base_v3.meta),
        race_signals=race_signals,
    )


def fit_v4_order(
    examples,
    *,
    num_rounds: int = v3.NUM_ROUNDS,
    learning_rate: float = 0.05,
    num_leaves: int = 31,
    min_data_in_leaf: int = 160,
    feature_fraction: float = 0.80,
    l2: float = 8.0,
    threads: int = 2,
) -> lgb.Booster:
    """Fit conditional LightGBM order booster on v4.0 130-feature matrix."""
    rows, targets, offsets = [], [], [0]
    for ctx, winners in examples:
        place_of = {car: i for i, car in enumerate(ctx.cars)}
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        for finish in finish_list:
            if not all(c in place_of for c in finish[:3]):
                continue
            chosen: list[int] = []
            for winner in finish[:3]:
                options, matrix = ctx.choices(tuple(chosen))
                target = options.index(place_of[winner])
                rows.append(matrix)
                targets.append(target)
                offsets.append(offsets[-1] + len(options))
                chosen.append(place_of[winner])

    x = np.vstack(rows)
    y = np.asarray(targets, dtype=np.int32)
    off = np.asarray(offsets, dtype=np.int32)

    def objective(preds, _data):
        probs = v2.group_softmax(preds, off)
        grad = probs.copy()
        grad[off[:-1] + y] -= 1.0
        hess = np.maximum(probs * (1.0 - probs), 1e-6)
        return grad, hess

    dataset = lgb.Dataset(
        x,
        label=np.zeros(len(x), dtype=np.float32),
        feature_name=list(FEATURES_V4),
        categorical_feature=[FEATURES_V4.index(name) for name in CATEGORICAL_V4],
        free_raw_data=True,
    )
    params = {
        'objective': objective,
        'learning_rate': learning_rate,
        'num_leaves': num_leaves,
        'min_data_in_leaf': min_data_in_leaf,
        'feature_fraction': feature_fraction,
        'lambda_l2': l2,
        'num_threads': threads,
        'verbosity': -1,
        'seed': 42,
    }
    return lgb.train(params, dataset, num_boost_round=num_rounds)


def predict_v4_order(booster: lgb.Booster, contexts: list[ContextV4], *, temperature: float = 1.0, threads: int = 2):
    """Yield JointFinish distributions from v4.0 booster (reuses v3 batched scoring)."""
    yield from v3.predict(booster, contexts, temperature=temperature, threads=threads)


def calibrate_v4_temperature(booster: lgb.Booster, examples, *, threads: int = 2) -> float:
    cal = v3.calibrate_temperature(booster, examples, threads=threads)
    return float(cal['temperature'] if isinstance(cal, dict) else cal)


def fit_inclusion_models(
    examples,
    *,
    num_rounds: int = 220,
    learning_rate: float = 0.04,
    num_leaves: int = 31,
    min_data_in_leaf: int = 120,
    threads: int = 2,
) -> tuple[lgb.Booster, lgb.Booster]:
    """Fit direct Top-2 and Top-3 rider inclusion LightGBM binary classifiers on BASE_V4."""
    xs = []
    y2s = []
    y3s = []
    for ctx, winners in examples:
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        if not finish_list:
            continue
        top2_cars = {c for f in finish_list for c in f[:2]}
        top3_cars = {c for f in finish_list for c in f[:3]}
        xs.append(ctx.static)
        y2s.extend(1.0 if car in top2_cars else 0.0 for car in ctx.cars)
        y3s.extend(1.0 if car in top3_cars else 0.0 for car in ctx.cars)

    x_mat = np.vstack(xs)
    cat_idx = [BASE_V4.index(name) for name in CATEGORICAL_V4 if name in BASE_V4]
    params = {
        'objective': 'binary',
        'metric': 'binary_logloss',
        'learning_rate': learning_rate,
        'num_leaves': num_leaves,
        'min_data_in_leaf': min_data_in_leaf,
        'feature_fraction': 0.80,
        'bagging_fraction': 0.85,
        'bagging_freq': 1,
        'lambda_l2': 6.0,
        'num_threads': threads,
        'verbosity': -1,
        'seed': 42,
    }
    d2 = lgb.Dataset(x_mat, label=np.asarray(y2s, dtype=np.float32), feature_name=list(BASE_V4), categorical_feature=cat_idx)
    d3 = lgb.Dataset(x_mat, label=np.asarray(y3s, dtype=np.float32), feature_name=list(BASE_V4), categorical_feature=cat_idx)
    m2 = lgb.train(params, d2, num_boost_round=num_rounds)
    m3 = lgb.train(params, d3, num_boost_round=num_rounds)
    return m2, m3


def predict_inclusion_probs(
    m_top2: lgb.Booster,
    m_top3: lgb.Booster,
    contexts: list[ContextV4],
    *,
    threads: int = 2,
) -> list[tuple[dict[int, float], dict[int, float]]]:
    """Return per-race ``(p_top2_by_car, p_top3_by_car)`` dictionaries."""
    if not contexts:
        return []
    x_all = np.vstack([ctx.static for ctx in contexts])
    p2_all = m_top2.predict(x_all, num_threads=threads)
    p3_all = m_top3.predict(x_all, num_threads=threads)
    out = []
    pos = 0
    for ctx in contexts:
        n = len(ctx.cars)
        p2_slice = p2_all[pos:pos + n]
        p3_slice = p3_all[pos:pos + n]
        pos += n
        # Normalize mean to 2.0 / 3.0 per race so scale is field-size invariant
        s2 = float(np.sum(p2_slice)) or 1.0
        s3 = float(np.sum(p3_slice)) or 1.0
        p2_map = {car: float(np.clip(p * 2.0 / s2, 1e-4, 0.999)) for car, p in zip(ctx.cars, p2_slice)}
        p3_map = {car: float(np.clip(p * 3.0 / s3, 1e-4, 0.999)) for car, p in zip(ctx.cars, p3_slice)}
        out.append((p2_map, p3_map))
    return out


def stack_trifecta_distribution(
    tri_v4: dict[tuple[int, int, int], float],
    tri_dt: dict[tuple[int, int, int], float] | None,
    p_top2: dict[int, float] | None,
    p_top3: dict[int, float] | None,
    *,
    w_dt: float = 0.22,
    alpha_top2: float = 0.20,
    beta_top3: float = 0.20,
) -> dict[tuple[int, int, int], float]:
    """Blend v4.0 + DT-R1 + Direct Top-2/3 inclusion into a calibrated Trifecta law."""
    has_dt = bool(tri_dt)
    eff_w_dt = w_dt if has_dt else 0.0
    eff_w_v4 = 1.0 - eff_w_dt
    raw: dict[tuple[int, int, int], float] = {}
    total = 0.0
    for k, pv4 in tri_v4.items():
        base_p = eff_w_v4 * pv4 + (eff_w_dt * tri_dt.get(k, 0.0) if has_dt else 0.0)
        if base_p <= 0.0:
            continue
        mult = 1.0
        a, b, c = k
        if p_top2 and alpha_top2 > 0.0:
            mult *= (max(EPS, p_top2.get(a, 0.25) * p_top2.get(b, 0.25))) ** alpha_top2
        if p_top3 and beta_top3 > 0.0:
            mult *= (max(EPS, p_top3.get(a, 0.35) * p_top3.get(b, 0.35) * p_top3.get(c, 0.35))) ** beta_top3
        val = base_p * mult
        raw[k] = val
        total += val
    if total <= 0.0:
        return dict(tri_v4)
    inv = 1.0 / total
    return {k: v * inv for k, v in raw.items()}


def derive_markets_from_stacked(
    tri_stacked: dict[tuple[int, int, int], float],
    p_top2: dict[int, float] | None = None,
    p_top3: dict[int, float] | None = None,
    *,
    gamma_trio: float = 0.25,
    gamma_quinella: float = 0.25,
) -> dict[str, dict[tuple[int, ...], float]]:
    """Derive Trifecta, Exacta, Trio (3連複), and Quinella (2車複) distributions."""
    exa: dict[tuple[int, int], float] = defaultdict(float)
    trio_base: dict[tuple[int, int, int], float] = defaultdict(float)
    qui_base: dict[tuple[int, int], float] = defaultdict(float)

    for (a, b, c), p in tri_stacked.items():
        exa[(a, b)] += p
        trio_base[tuple(sorted((a, b, c)))] += p
        qui_base[tuple(sorted((a, b)))] += p

    # Blend Trio with direct Top-3 product & Quinella with direct Top-2 product
    if p_top3 and gamma_trio > 0.0:
        trio_raw = {}
        tot = 0.0
        for k, pb in trio_base.items():
            prod3 = max(EPS, p_top3.get(k[0], 0.3) * p_top3.get(k[1], 0.3) * p_top3.get(k[2], 0.3))
            v = (pb ** (1.0 - gamma_trio)) * (prod3 ** gamma_trio)
            trio_raw[k] = v
            tot += v
        trio = {k: v / tot for k, v in trio_raw.items()} if tot > 0 else dict(trio_base)
    else:
        trio = dict(trio_base)

    if p_top2 and gamma_quinella > 0.0:
        qui_raw = {}
        tot = 0.0
        for k, pb in qui_base.items():
            prod2 = max(EPS, p_top2.get(k[0], 0.25) * p_top2.get(k[1], 0.25))
            v = (pb ** (1.0 - gamma_quinella)) * (prod2 ** gamma_quinella)
            qui_raw[k] = v
            tot += v
        qui = {k: v / tot for k, v in qui_raw.items()} if tot > 0 else dict(qui_base)
    else:
        qui = dict(qui_base)

    return {
        'trifecta': tri_stacked,
        'exacta': dict(exa),
        'trio': trio,
        'quinella': qui,
    }


def tune_stacking_weights(
    cal_records: list[dict[str, Any]],
) -> dict[str, float]:
    """Tune (w_dt, alpha_top2, beta_top3) by minimizing trifecta log-loss on calibration window."""
    if not cal_records:
        return {'w_dt': 0.20, 'alpha_top2': 0.15, 'beta_top3': 0.15}

    def loss(theta):
        w_dt, a2, b3 = float(theta[0]), float(theta[1]), float(theta[2])
        tot = 0.0
        for rec in cal_records:
            law = stack_trifecta_distribution(
                rec['tri_v4'], rec['tri_dt'], rec['p_top2'], rec['p_top3'],
                w_dt=w_dt, alpha_top2=a2, beta_top3=b3,
            )
            win_mass = sum(law.get(w, 0.0) for w in rec['winners'])
            tot -= log(max(1e-12, win_mass))
        return tot / len(cal_records)

    res = minimize(
        loss,
        x0=[0.20, 0.15, 0.15],
        bounds=[(0.0, 0.50), (0.0, 0.60), (0.0, 0.60)],
        method='L-BFGS-B',
        options={'maxiter': 15},
    )
    w_dt, a2, b3 = [float(x) for x in res.x]
    return {'w_dt': round(w_dt, 4), 'alpha_top2': round(a2, 4), 'beta_top3': round(b3, 4)}


def extract_upset_features(
    ctx: ContextV4,
    tri_v4: dict[tuple[int, int, int], float],
    tri_dt: dict[tuple[int, int, int], float] | None,
) -> tuple[np.ndarray, dict[str, float]]:
    """Build the 29-feature odds-independent vector for the ML Upset Classifier."""
    tri_sorted = sorted(tri_v4.items(), key=lambda kv: (-kv[1], kv[0]))
    probs_desc = [p for _, p in tri_sorted]
    top1 = probs_desc[0] if probs_desc else 0.0
    top3 = sum(probs_desc[:3])
    top6 = sum(probs_desc[:6])
    top8 = sum(probs_desc[:8])
    top12 = sum(probs_desc[:12])
    tri_ent = -sum(p * log(max(EPS, p)) for p in probs_desc if p > 0.0)

    win_v4: dict[int, float] = defaultdict(float)
    for (a, _, _), p in tri_v4.items():
        win_v4[a] += p
    win_sorted = sorted(win_v4.items(), key=lambda kv: (-kv[1], kv[0]))
    top1_win = win_sorted[0][1] if win_sorted else 0.0
    top2_win = win_sorted[1][1] if len(win_sorted) >= 2 else 0.0
    win_ent = -sum(p * log(max(EPS, p)) for _, p in win_sorted if p > 0.0)

    v4_top1_car = win_sorted[0][0] if win_sorted else 0
    v4_top3_cars = {c for c, _ in win_sorted[:3]}

    if tri_dt:
        win_dt: dict[int, float] = defaultdict(float)
        for (a, _, _), p in tri_dt.items():
            win_dt[a] += p
        dt_sorted = sorted(win_dt.items(), key=lambda kv: (-kv[1], kv[0]))
        dt_top1_car = dt_sorted[0][0] if dt_sorted else 0
        dt_top3_cars = {c for c, _ in dt_sorted[:3]}
        agreed = 1.0 if v4_top1_car == dt_top1_car else 0.0
        overlap = float(len(v4_top3_cars & dt_top3_cars))
        cars_u = set(win_v4.keys()) | set(win_dt.keys())
        kl = 0.0
        js = 0.0
        for c in cars_u:
            p = max(1e-6, win_v4.get(c, 1e-6))
            q = max(1e-6, win_dt.get(c, 1e-6))
            m = 0.5 * (p + q)
            kl += p * log(p / q)
            js += 0.5 * (p * log(p / m) + q * log(q / m))
    else:
        agreed = 1.0
        overlap = 3.0
        kl = 0.0
        js = 0.0

    rs = ctx.race_signals
    feat_map = {
        'top1_prob': float(top1),
        'top3_prob': float(top3),
        'top6_prob': float(top6),
        'top8_prob': float(top8),
        'top12_prob': float(top12),
        't8_minus_t6': float(top8 - top6),
        't12_minus_t6': float(top12 - top6),
        'trifecta_entropy': float(tri_ent),
        'win_entropy': float(win_ent),
        'top1_win_prob': float(top1_win),
        'top2_win_prob': float(top2_win),
        'win_gap_1_to_2': float(top1_win - top2_win),
        'models_agreed': float(agreed),
        'kl_v4_dt': float(kl),
        'js_v4_dt': float(js),
        'top3_win_overlap': float(overlap),
        'race_leader_b_clash': rs.get('race_leader_b_clash', 0.0),
        'race_leader_b_ratio': rs.get('race_leader_b_ratio', 0.0),
        'race_fav_vulnerability': rs.get('race_fav_vulnerability', 0.0),
        'race_pts_gap_1_to_3': rs.get('race_pts_gap_1_to_3', 0.0),
        'race_pts_gap_1_to_5': rs.get('race_pts_gap_1_to_5', 0.0),
        'pts_std': rs.get('pts_std', 0.0),
        'field_size': rs.get('field_size', 7.0),
        'multi_lines': rs.get('multi_lines', 2.0),
        'solos': rs.get('solos', 0.0),
        'max_line': rs.get('max_line', 3.0),
        'line_contested': rs.get('line_contested', 0.0),
        'bank_straight_m': rs.get('bank_straight_m', 50.0),
        'is_girls': rs.get('is_girls', 0.0),
    }
    vec = np.asarray([feat_map[k] for k in UPSET_FEATURES], dtype=np.float32)
    return vec, feat_map


def classify_upset_archetype_ja(feat_map: dict[str, float]) -> str:
    """Classify the dominant Japanese upset archetype from pre-race signals."""
    if feat_map.get('line_contested', 0.0) >= 1.0:
        return '番手競り・共倒れ型'
    if feat_map.get('race_leader_b_clash', 0.0) >= 0.35 and feat_map.get('multi_lines', 0.0) >= 3.0:
        return '先行共倒れ・別線強襲型'
    if feat_map.get('race_fav_vulnerability', 0.0) >= 1.2 or feat_map.get('kl_v4_dt', 0.0) >= 0.25:
        return '本命失速・展開分岐型'
    return '混戦・ヒモ荒れ型'


def fit_upset_classifiers(
    x_mat: np.ndarray,
    y_mid: np.ndarray,
    y_big: np.ndarray,
    *,
    num_rounds: int = 160,
    threads: int = 2,
) -> tuple[lgb.Booster, lgb.Booster]:
    """Fit calibrated LightGBM classifiers for P(>=3,000円) and P(>=10,000円)."""
    params = {
        'objective': 'binary',
        'metric': 'binary_logloss',
        'learning_rate': 0.04,
        'num_leaves': 15,
        'max_depth': 4,
        'min_data_in_leaf': 80,
        'feature_fraction': 0.85,
        'bagging_fraction': 0.85,
        'bagging_freq': 1,
        'lambda_l2': 8.0,
        'num_threads': threads,
        'verbosity': -1,
        'seed': 42,
    }
    dm = lgb.Dataset(x_mat, label=y_mid.astype(np.float32), feature_name=list(UPSET_FEATURES))
    db = lgb.Dataset(x_mat, label=y_big.astype(np.float32), feature_name=list(UPSET_FEATURES))
    return (
        lgb.train(params, dm, num_boost_round=num_rounds),
        lgb.train(params, db, num_boost_round=num_rounds),
    )
