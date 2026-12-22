"""Keirin v4.5 All-5-Pillars Chaos Prediction Engine.

Combines all five 50,737-race OOS-validated chaos-accuracy pillars:
  1. Mixture-of-Regimes AI (スジ決着 / 番手ちぎれ / 踏み合い共倒れ・差しスジ違い)
     with U1 (Chaos-Only) + U2 (All-Race Chaos-3.5x) + Correlated Line-Collapse Shock
  2. Environmental & Tactical Features (細切れ戦, 逃げ屋人数, 風速, 雨, レース種別, 直線長バンク)
  3. Post-Prediction Smart-Money Odds Divergence (玄人買い穴馬検出 + 校正済み2車単後処理)
  4. Rider Comment NLP Scorer (先行宣言 / 飛びつき・競り示唆 / 好調 / 不調)
  5. Chaos Multi-Bet Hybrid Recommendations (3連複6点・2車複6点・番手ちぎれ6点・本命頭消し差し頭)

Base prediction remains 100% odds-independent; Pillar 3 (Smart-Money) runs strictly
post-prediction only when live pre-race odds are supplied.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import json
from math import fsum, log
from pathlib import Path
import re
from typing import Any

import lightgbm as lgb
import numpy as np

from race_ai import keirin_v4_upset_ensemble as v4

DEFAULT_MANIFEST = Path(__file__).resolve().parent / 'models' / 'keirin_v45_chaos_manifest.json'

# Pillar 4: Deterministic Japanese Keirin Comment NLP Lexicon
_RE_PACE_ATTACK = re.compile(r'先行|逃げ|カマシ|主導権|積極的|出し切|突っ張|駆ける|前々|自力勝負')
_RE_SERI_JUMP = re.compile(r'位置こだわらず|飛びつ|競り|イン粘|分断|番手狙|決めず|何でも|自在に')
_RE_GOOD_FORM = re.compile(r'絶好調|軽い|良好|いい感じ|伸び|反応.?いい|手応え|問題な|調子.?良|上向き|仕上が')
_RE_BAD_FORM = re.compile(r'重い|腰痛|疲労|欠場明|病み上|落車明|セッティング|微妙|きつい|不安|痛[いめ]|今イチ|イマイチ|風邪|体調')


def analyze_rider_comment(comment: str) -> dict[str, Any]:
    """Extract structured tactical & condition signals from a pre-race/post-race rider comment."""
    txt = str(comment or '').strip()
    if not txt or re.fullmatch(r'[-―－ー\s・]+', txt):
        return {
            'has_comment': False,
            'pace_intent': False,
            'seri_intent': False,
            'good_form': False,
            'bad_form': False,
            'tags': [],
        }
    pace = bool(_RE_PACE_ATTACK.search(txt))
    seri = bool(_RE_SERI_JUMP.search(txt))
    good = bool(_RE_GOOD_FORM.search(txt))
    bad = bool(_RE_BAD_FORM.search(txt))
    tags: list[str] = []
    if pace:
        tags.append('積極先行')
    if seri:
        tags.append('競り/飛びつき')
    if good and not bad:
        tags.append('好調気配')
    if bad:
        tags.append('不調/不安')
    return {
        'has_comment': True,
        'pace_intent': pace,
        'seri_intent': seri,
        'good_form': good and not bad,
        'bad_form': bad,
        'tags': tags,
    }


def analyze_race_comments(comments_by_car: dict[int, str], fav1: int | None = None) -> dict[str, Any]:
    """Aggregate rider comment NLP signals across a race."""
    per_car: dict[int, dict[str, Any]] = {}
    pace_cars: list[int] = []
    seri_cars: list[int] = []
    good_cars: list[int] = []
    bad_cars: list[int] = []
    for car, txt in (comments_by_car or {}).items():
        sig = analyze_rider_comment(txt)
        per_car[int(car)] = sig
        if sig['pace_intent']:
            pace_cars.append(int(car))
        if sig['seri_intent']:
            seri_cars.append(int(car))
        if sig['good_form']:
            good_cars.append(int(car))
        if sig['bad_form']:
            bad_cars.append(int(car))
    fav1_bad = bool(fav1 is not None and fav1 in bad_cars)
    notes: list[str] = []
    if len(pace_cars) >= 3:
        notes.append(f'先行宣言{len(pace_cars)}車(踏み合い警戒)')
    if seri_cars:
        notes.append(f'競り/飛びつき示唆({",".join(str(c) for c in sorted(seri_cars))}番)')
    if fav1_bad:
        notes.append(f'本命{fav1}番に不安コメント')
    return {
        'per_car': per_car,
        'pace_cars': sorted(pace_cars),
        'seri_cars': sorted(seri_cars),
        'good_cars': sorted(good_cars),
        'bad_cars': sorted(bad_cars),
        'fav1_bad_comment': fav1_bad,
        'notes': notes,
    }


def norm_race_type_code(race_type: str) -> int:
    rt = str(race_type or '')
    if not rt:
        return 0
    if '決勝' in rt and '準' not in rt:
        return 5
    if '準決' in rt:
        return 4
    if '特選' in rt or '初特' in rt:
        return 3
    if '選抜' in rt:
        return 2
    if '予選' in rt:
        return 1
    if '一般' in rt or '負け' in rt:
        return 6
    return 0


def parse_wind_speed(wind: Any) -> float:
    if wind in (None, ''):
        return -1.0
    m = re.search(r'(\d+(?:\.\d+)?)', str(wind))
    return float(m.group(1)) if m else -1.0


def classify_komagire(n_cars: int, is_girls: bool, line_groups: list[list[int]]) -> tuple[int, int, str]:
    """Return (is_komagire_7, is_komagire_9, human_label)."""
    if is_girls or not line_groups:
        return 0, 0, ''
    sizes = sorted((len(g) for g in line_groups if g), reverse=True)
    if not sizes:
        return 0, 0, ''
    ng = len(sizes)
    nm = sum(1 for s in sizes if s >= 2)
    ns = sum(1 for s in sizes if s == 1)
    mx = sizes[0]
    if n_cars >= 9 and ng >= 4:
        return 0, 1, f'9車細切れ戦({ng}分戦)'
    if n_cars == 7 and nm >= 3 and mx == 2:
        return 1, 0, '7車超細切れ戦(2車×3+単騎1)'
    if n_cars == 7 and ng >= 4 and ns >= 2:
        return 1, 0, f'7車細切れ戦(単騎{ns}車)'
    return 0, 0, ''


@dataclass
class V45ChaosBundle:
    manifest: dict[str, Any]
    u1_order: lgb.Booster
    u1_stage2: lgb.Booster
    u1_stage3: lgb.Booster
    u2_order: lgb.Booster
    u2_stage2: lgb.Booster
    u2_stage3: lgb.Booster
    regime: lgb.Booster
    fav_fade: lgb.Booster
    man_shaken: lgb.Booster
    smart_money: lgb.Booster


_BUNDLE_CACHE: dict[str, V45ChaosBundle] = {}


def load_v45_chaos_bundle(manifest_path: Path | str = DEFAULT_MANIFEST) -> V45ChaosBundle | None:
    p = Path(manifest_path)
    key = str(p.resolve())
    if key in _BUNDLE_CACHE:
        return _BUNDLE_CACHE[key]
    if not p.exists():
        return None
    man = json.loads(p.read_text(encoding='utf-8'))
    mdir = p.parent
    mfiles = man.get('models') or {}
    req = (
        'u1_order', 'u1_stage2', 'u1_stage3',
        'u2_order', 'u2_stage2', 'u2_stage3',
        'regime', 'fav_fade', 'man_shaken', 'smart_money',
    )
    if not all((mdir / mfiles.get(k, '')).exists() for k in req):
        return None
    bundle = V45ChaosBundle(
        manifest=man,
        u1_order=lgb.Booster(model_file=str(mdir / mfiles['u1_order'])),
        u1_stage2=lgb.Booster(model_file=str(mdir / mfiles['u1_stage2'])),
        u1_stage3=lgb.Booster(model_file=str(mdir / mfiles['u1_stage3'])),
        u2_order=lgb.Booster(model_file=str(mdir / mfiles['u2_order'])),
        u2_stage2=lgb.Booster(model_file=str(mdir / mfiles['u2_stage2'])),
        u2_stage3=lgb.Booster(model_file=str(mdir / mfiles['u2_stage3'])),
        regime=lgb.Booster(model_file=str(mdir / mfiles['regime'])),
        fav_fade=lgb.Booster(model_file=str(mdir / mfiles['fav_fade'])),
        man_shaken=lgb.Booster(model_file=str(mdir / mfiles['man_shaken'])),
        smart_money=lgb.Booster(model_file=str(mdir / mfiles['smart_money'])),
    )
    _BUNDLE_CACHE[key] = bundle
    return bundle


def _predict_u_trifecta(
    ctx: v4.ContextV4,
    order_m: lgb.Booster,
    s2_m: lgb.Booster,
    s3_m: lgb.Booster,
) -> dict[tuple[int, int, int], float]:
    joints = list(v4.predict_v4_order(order_m, [ctx], temperature=1.05, threads=2))
    tb = joints[0].trifectas()
    s2c = v4.predict_stage2_conditionals(s2_m, [ctx], temperature=1.0, threads=2)[0]
    s3c = v4.predict_stage3_conditionals(s3_m, [ctx], temperature=1.0, threads=2)[0]
    tb = v4.blend_stage3_split(ctx, tb, s3c, w_same=0.35, w_cross=0.60, mode='linear')
    tb = v4.blend_stage2_into_trifecta(tb, s2c, w_s2=0.25, mode='log')
    s = fsum(tb.values()) or 1.0
    return {k: v / s for k, v in tb.items()}


def enhance_race_with_v45_chaos(
    *,
    ctx: v4.ContextV4,
    base_tri: dict[tuple[int, int, int], float],
    card: dict[str, Any],
    comments_by_car: dict[int, str] | None = None,
    odds_exa: dict[str, float] | None = None,
    bundle: V45ChaosBundle | None = None,
) -> dict[str, Any]:
    """Run all 5 v4.5 Chaos Engine pillars on a single race.

    Solid races (top6 >= 0.30 and low man_shaken/fav_fade risk) keep base_tri untouched
    while still returning lightweight chaos radar scores and comment NLP tags.
    """
    if bundle is None:
        bundle = load_v45_chaos_bundle()
    if bundle is None or not base_tri:
        return {}

    riders = card.get('riders') or []
    line_groups = card.get('line_groups') or []
    ctl: dict[int, int] = {}
    for li, grp in enumerate(line_groups):
        for c in grp:
            ctl[int(c)] = li

    p1 = defaultdict(float)
    cross_p = 0.0
    for (a, b, c), p in base_tri.items():
        p1[a] += p
        if ctl and ctl.get(a, -a) != ctl.get(b, -b):
            cross_p += p
    vals = sorted(base_tri.values(), reverse=True)
    top6_p = fsum(vals[:6])
    top12_p = fsum(vals[:12])
    r1_ord = [c for c, _ in sorted(p1.items(), key=lambda kv: -kv[1])]
    fav1 = r1_ord[0]
    f1_p = p1[fav1]
    f2_p = p1[r1_ord[1]] if len(r1_ord) > 1 else 0.0
    ent1 = -fsum(p * log(p) for p in p1.values() if p > 1e-9)

    n_cars = len(riders) or len(p1)
    is_girls = bool(card.get('is_girls'))
    sizes = sorted((len(g) for g in line_groups if g), reverse=True)
    ng = len(sizes)
    nm = sum(1 for s in sizes if s >= 2)
    ns = sum(1 for s in sizes if s == 1)
    mx = sizes[0] if sizes else 0
    k7, k9, komagire_label = classify_komagire(n_cars, is_girls, line_groups)

    styles_by_car = {int(r['car']): str(r.get('style') or r.get('kyaku_shitsu') or '') for r in riders if r.get('car') is not None}
    n_nige = sum(1 for s in styles_by_car.values() if '逃' in s)
    n_oi = sum(1 for s in styles_by_car.values() if '追' in s)
    f1_st = styles_by_car.get(fav1, '')

    # Pillar 4: Comment NLP signals
    comment_nlp = analyze_race_comments(comments_by_car or {}, fav1=fav1)
    eff_n_nige = max(n_nige, len(comment_nlp['pace_cars']))

    pts = sorted((float(r['points']) for r in riders if r.get('points') is not None), reverse=True)
    g12 = (pts[0] - pts[1]) if len(pts) >= 2 else 0.0
    g13 = (pts[0] - pts[2]) if len(pts) >= 3 else 0.0

    venue_name = str(card.get('venue_name') or card.get('venue') or '').replace(' レース詳細', '').strip()
    wind = parse_wind_speed(card.get('wind_speed') or card.get('wind'))
    is_rain = int('雨' in str(card.get('weather') or ''))
    rtype_code = norm_race_type_code(str(card.get('race_type') or card.get('title') or ''))
    is_s = int('S' in str(card.get('grade') or ''))
    v_man_map = bundle.manifest.get('venue_man_rate') or {}
    long_set = set(bundle.manifest.get('long_straight_venues') or [])
    vr = float(v_man_map.get(venue_name, 0.27))
    v_long = int(venue_name in long_set)

    vec = np.array([[
        n_cars, int(is_girls), ng, nm, ns, mx, k7, k9,
        eff_n_nige, n_oi, int('追' in f1_st), int('逃' in f1_st),
        top6_p, top12_p, f1_p, f2_p, f1_p - f2_p, ent1, cross_p,
        g12, g13, wind, is_rain, rtype_code, is_s, vr, v_long,
    ]], dtype=np.float32)

    reg_p = bundle.regime.predict(vec)[0]
    p_suji, p_chigire, p_chaos = float(reg_p[0]), float(reg_p[1]), float(reg_p[2])
    fav_fade_prob = float(bundle.fav_fade.predict(vec)[0])
    man_shaken_prob = float(bundle.man_shaken.predict(vec)[0])

    # Small bounded comment-NLP adjustment when seri/bad-fav1 comments are present
    if comment_nlp['seri_cars']:
        man_shaken_prob = min(0.95, man_shaken_prob + 0.03)
    if comment_nlp['fav1_bad_comment']:
        fav_fade_prob = min(0.95, fav_fade_prob + 0.04)

    is_chaos_active = (top6_p < 0.30) or (man_shaken_prob >= 0.36) or (fav_fade_prob >= 0.34)

    # Solid races keep base_tri 100% untouched (fast path!)
    regime_tri = base_tri
    chigire_picks: list[dict[str, Any]] = []
    cross_picks: list[dict[str, Any]] = []
    fav_fade_picks: list[dict[str, Any]] = []
    if is_chaos_active:
        u1_tri = _predict_u_trifecta(ctx, bundle.u1_order, bundle.u1_stage2, bundle.u1_stage3)
        u2_tri = _predict_u_trifecta(ctx, bundle.u2_order, bundle.u2_stage2, bundle.u2_stage3)
        collapse_alpha = float(bundle.manifest.get('collapse_alpha', 0.65))
        f1_line = ctl.get(fav1, -999) if ctl else -999

        # Pillar 1: Mixture-of-Regimes with Correlated Line-Collapse Shock
        w0: dict[tuple[int, int, int], float] = {}
        w1: dict[tuple[int, int, int], float] = {}
        w2: dict[tuple[int, int, int], float] = {}
        for t, p44 in base_tri.items():
            a, b, _ = t
            same12 = bool(ctl) and (ctl.get(a, -a) == ctl.get(b, -b))
            p_b2 = 0.5 * p44 + 0.5 * u2_tri.get(t, p44)
            p_b1 = 0.5 * p44 + 0.5 * u1_tri.get(t, p44)
            if same12:
                w0[t] = 0.7 * p44 + 0.3 * u2_tri.get(t, p44)
            elif a == fav1:
                w1[t] = p_b2
            else:
                sc = p_b1
                if ctl and f1_line != -999 and (ctl.get(a, -a) == f1_line or ctl.get(b, -b) == f1_line):
                    sc *= collapse_alpha
                w2[t] = sc
        s0 = fsum(w0.values()) or 1.0
        s1 = fsum(w1.values()) or 1.0
        s2 = fsum(w2.values()) or 1.0
        regime_tri = {
            t: p_suji * (w0.get(t, 0.0) / s0) + p_chigire * (w1.get(t, 0.0) / s1) + p_chaos * (w2.get(t, 0.0) / s2)
            for t in base_tri
        }
        sr = fsum(regime_tri.values()) or 1.0
        regime_tri = {t: v / sr for t, v in regime_tri.items()}

        # Dedicated U2 番手ちぎれ6点 (with optional golden-ratio γ=0.20 when live odds exist)
        u2_blend = {t: 0.5 * base_tri[t] + 0.5 * u2_tri.get(t, base_tri[t]) for t in base_tri}
        wp_u2: dict[int, float] = defaultdict(float)
        for t, p in u2_blend.items():
            wp_u2[t[0]] += p
        f1_u2 = max(wp_u2, key=wp_u2.get)
        ch_cands = []
        for t, p in u2_blend.items():
            if t[0] == f1_u2 and (not ctl or ctl.get(t[0], -t[0]) != ctl.get(t[1], -t[1])):
                sc = p
                if odds_exa:
                    ov = float(odds_exa.get(f'{t[0]}-{t[1]}', 0.0) or 0.0)
                    if ov > 0:
                        sc *= (min(ov, 150.0) ** 0.20)
                ch_cands.append((sc, t, p))
        ch_cands.sort(key=lambda x: -x[0])
        chigire_picks = [
            {'combo': f'{t[0]}-{t[1]}-{t[2]}', 'prob': round(p * 100.0, 2)}
            for _, t, p in ch_cands[:6]
        ]

        # Dedicated U1 スジ違い12点
        u1_blend = {t: 0.5 * base_tri[t] + 0.5 * u1_tri.get(t, base_tri[t]) for t in base_tri}
        cr_cands = [
            (p, t) for t, p in u1_blend.items()
            if not ctl or ctl.get(t[0], -t[0]) != ctl.get(t[1], -t[1])
        ]
        cr_cands.sort(key=lambda x: -x[0])
        cross_picks = [
            {'combo': f'{t[0]}-{t[1]}-{t[2]}', 'prob': round(p * 100.0, 2)}
            for p, t in cr_cands[:12]
        ]

        # 本命頭消し × 差し頭 12点 (triggered when fav_fade_prob >= 0.30)
        if fav_fade_prob >= 0.30:
            ff_cands = []
            for t, p in u1_blend.items():
                if t[0] == fav1:
                    continue
                sc = p
                st_a = styles_by_car.get(t[0], '')
                if '追' in st_a or '両' in st_a:
                    sc *= 1.35
                ff_cands.append((sc, t, p))
            ff_cands.sort(key=lambda x: -x[0])
            fav_fade_picks = [
                {'combo': f'{t[0]}-{t[1]}-{t[2]}', 'prob': round(p * 100.0, 2)}
                for _, t, p in ff_cands[:12]
            ]

    # Pillar 3: Post-Prediction Smart-Money Odds Divergence (strictly post-prediction!)
    smart_tri = regime_tri
    smart_money_alerts: list[dict[str, Any]] = []
    if odds_exa:
        raw_m = {ek: 1.0 / float(ov) for ek, ov in odds_exa.items() if ov and float(ov) > 0}
        if len(raw_m) >= 6:
            sm_sum = fsum(raw_m.values()) or 1.0
            mkt_exa = {ek: v / sm_sum for ek, v in raw_m.items()}
            mkt_p1: dict[int, float] = defaultdict(float)
            mkt_p2: dict[int, float] = defaultdict(float)
            for ek, mp in mkt_exa.items():
                parts = ek.split('-')
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    mkt_p1[int(parts[0])] += mp
                    mkt_p2[int(parts[1])] += mp

            ai_exa: dict[str, float] = defaultdict(float)
            ai_p1: dict[int, float] = defaultdict(float)
            ai_p2: dict[int, float] = defaultdict(float)
            for (a, b, c), p in regime_tri.items():
                ai_exa[f'{a}-{b}'] += p
                ai_p1[a] += p
                ai_p2[b] += p

            ai_r1 = [c for c, _ in sorted(ai_p1.items(), key=lambda kv: -kv[1])]
            mk_r1 = [c for c, _ in sorted(mkt_p1.items(), key=lambda kv: -kv[1])]

            # Detect 玄人買い穴馬 (AI rank >= 4 yet market ranks >= 2 spots higher & ratio >= 1.45)
            for car in ai_r1:
                rk_a = ai_r1.index(car) + 1
                rk_m = mk_r1.index(car) + 1 if car in mk_r1 else 9
                ratio = mkt_p1.get(car, 0.0) / max(0.005, ai_p1[car])
                if rk_a >= 4 and (rk_a - rk_m) >= 2 and ratio >= 1.45:
                    smart_money_alerts.append({
                        'car': car,
                        'ai_rank': rk_a,
                        'market_rank': rk_m,
                        'ratio': round(ratio, 2),
                        'label': f'{car}番(AI{rk_a}位→市場{rk_m}位/{ratio:.1f}倍買われ)',
                    })
            smart_money_alerts.sort(key=lambda x: -x['ratio'])

            ek_list = list(ai_exa.keys())
            pX = []
            for ek in ek_list:
                pa = ai_exa[ek]
                pm = mkt_exa.get(ek, pa)
                a, b = (int(x) for x in ek.split('-'))
                ov = float(odds_exa.get(ek, 0.0) or 0.0)
                is_cr = int(bool(ctl) and ctl.get(a, -a) != ctl.get(b, -b))
                rk_a = ai_r1.index(a) + 1 if a in ai_r1 else 9
                rk_m = mk_r1.index(a) + 1 if a in mk_r1 else 9
                pX.append([
                    pa, pm, log(max(1e-6, pa)), log(max(1e-6, pm)),
                    pm - pa, pm / max(0.002, pa),
                    mkt_p1.get(a, ai_p1[a]) / max(0.005, ai_p1[a]),
                    mkt_p2.get(b, ai_p2[b]) / max(0.005, ai_p2[b]),
                    rk_a, rk_m, rk_a - rk_m, ov, is_cr, top6_p, n_cars,
                    p_suji, p_chigire, p_chaos,
                ])
            sm_preds = bundle.smart_money.predict(np.array(pX, dtype=np.float32))
            sm_map = {ek: float(v) for ek, v in zip(ek_list, sm_preds)}
            se = fsum(sm_map.values()) or 1.0
            fused = {}
            for t, p in regime_tri.items():
                ek = f'{t[0]}-{t[1]}'
                pa = max(1e-9, ai_exa[ek])
                fused[t] = (sm_map.get(ek, pa) / se) * (p / pa)
            sf = fsum(fused.values()) or 1.0
            smart_tri = {t: v / sf for t, v in fused.items()}

    # Pillar 5: Chaos Multi-Bet Hybrid (3連複6点 & 2車複6点 from calibrated posterior)
    trio_p: dict[str, float] = defaultdict(float)
    qui_p: dict[str, float] = defaultdict(float)
    for (a, b, c), p in smart_tri.items():
        trio_p['='.join(str(x) for x in sorted((a, b, c)))] += p
        qui_p['='.join(str(x) for x in sorted((a, b)))] += p
    trio6 = [
        {'combo': cb, 'prob': round(p * 100.0, 2)}
        for cb, p in sorted(trio_p.items(), key=lambda kv: -kv[1])[:6]
    ]
    qui6 = [
        {'combo': cb, 'prob': round(p * 100.0, 2)}
        for cb, p in sorted(qui_p.items(), key=lambda kv: -kv[1])[:6]
    ]

    # Build concise Japanese trigger reasons
    triggers: list[str] = []
    if komagire_label:
        triggers.append(komagire_label)
    if eff_n_nige >= 3:
        triggers.append(f'逃げ屋{eff_n_nige}車踏み合い')
    if v_long:
        triggers.append(f'{venue_name}(直線長)')
    if wind >= 2.0:
        triggers.append(f'風速{wind:.1f}m')
    if '追' in f1_st:
        triggers.append('本命追込(展開頼み)')
    triggers.extend(comment_nlp['notes'])

    return {
        'v45_active': is_chaos_active,
        'regime_probs': {
            'suji': round(p_suji * 100.0, 1),
            'chigire': round(p_chigire * 100.0, 1),
            'chaos_collapse': round(p_chaos * 100.0, 1),
        },
        'man_shaken_pct': round(man_shaken_prob * 100.0, 1),
        'fav_fade_pct': round(fav_fade_prob * 100.0, 1),
        'komagire_label': komagire_label,
        'triggers': triggers,
        'comment_nlp': comment_nlp,
        'smart_money_alerts': smart_money_alerts[:3],
        'regime_tri': regime_tri,
        'smart_tri': smart_tri,
        'chigire6_picks': chigire_picks,
        'cross12_picks': cross_picks,
        'fav_fade12_picks': fav_fade_picks,
        'multibet_trio6': trio6,
        'multibet_qui6': qui6,
    }
