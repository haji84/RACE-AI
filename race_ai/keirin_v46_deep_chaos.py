"""Keirin v4.6 Deep Chaos Module (Pillars #2 through #8).

Implements all seven advanced chaos-accuracy upgrades:
  #2 Same-day real-time venue kimarite & cross-line bias (rno < current rno)
  #3 Live odds time-series drop tracker (detects 30m -> 10m -> 3m smart-money drops)
  #4 Start-taking (S-rate) / Back-taking (B-rate) & Midnight car-1 front-receive rule
  #5 Gear-ratio change (gear_diff) + Bank perimeter (333/400/500m) & Timeband affinity
  #6 "Readable Chaos" vs "Unreadable Dice-Roll Chaos (見送り/ケン)" classifier
  #7 Line-mate 1-2 synergy & head-to-head (H2H) clash history lookup
  #8 Pure-NumPy Multi-Rider Self-Attention Set-ListNet Neural Network ensemble
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import gzip
import json
from math import fsum, log
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np

from race_ai import keirin_v45_chaos_engine as v45

MOD_DIR = Path(__file__).resolve().parent / 'models'
DEFAULT_KEN_PATH = MOD_DIR / 'keirin_v46_ken_classifier.txt'
DEFAULT_NET_PATH = MOD_DIR / 'keirin_v46_set_attention.npz'
DEFAULT_PROF_PATH = MOD_DIR / 'keirin_v46_rider_profile.json.gz'
DEFAULT_V50_S1_PATH = MOD_DIR / 'keirin_v50_stage1.txt'
DEFAULT_V50_S2_PATH = MOD_DIR / 'keirin_v50_stage2.txt'
DEFAULT_V50_S3_PATH = MOD_DIR / 'keirin_v50_stage3.txt'

BANK_333 = {'前橋', '松戸', '小田原', '伊東', '富山', '奈良', '防府'}
BANK_500 = {'大宮', '宇都宮', '高知'}
LONG_VENUES = {'立川', '和歌山', '四日市', '名古屋', '大宮', '松阪', '宇都宮', '京王閣', '高知', '熊本', '弥彦'}


def get_bank_perimeter(venue_name: str) -> int:
    vn = str(venue_name or '').replace(' レース詳細', '').strip()
    if vn in BANK_333:
        return 333
    if vn in BANK_500:
        return 500
    return 400


def get_timeband_code(title: str, cutoff_jst: str = '') -> int:
    s = str(title or '')
    if 'ミッドナイト' in s or 'ＭＮ' in s or 'MN' in s:
        return 2
    if 'ナイター' in s:
        return 1
    if 'モーニング' in s:
        return 3
    if cutoff_jst:
        try:
            hh = int(str(cutoff_jst).split(':')[0])
            if hh >= 20:
                return 2
            if hh >= 17:
                return 1
            if hh <= 10:
                return 3
        except Exception:
            pass
    return 0


def _norm_name(name: str) -> str:
    return str(name or '').replace(' ', '').replace('\u3000', '').strip()


def build_meeting_agari_lookup(
    archive_paths: list[Path],
    target_ymd: str,
    max_days_back: int = 3,
) -> dict[str, dict[str, Any]]:
    """Build per-rider same-meeting recent agari rank & ashi-amashi (脚余し) lookup from SQLite archives.

    Strictly uses races with ``0 < (target_date - race_date) <= max_days_back`` (zero leakage).
    """
    import sqlite3
    from datetime import datetime, timedelta

    if len(str(target_ymd)) != 8 or not str(target_ymd).isdigit():
        return {}
    try:
        t_dt = datetime.strptime(str(target_ymd), '%Y%m%d')
    except Exception:
        return {}
    min_ymd = (t_dt - timedelta(days=max_days_back)).strftime('%Y%m%d')
    max_ymd = (t_dt - timedelta(days=1)).strftime('%Y%m%d')

    # Group results by (race_date, venue_code, rno) deduplicated across DBs
    race_res: dict[tuple[str, str, int], dict[int, tuple[str, int, float]]] = {}
    for db in (archive_paths or []):
        p = Path(db)
        if not p.exists():
            continue
        try:
            con = sqlite3.connect(str(p))
            cur = con.cursor()
            rows = cur.execute(
                'SELECT race_date, venue_code, rno, kumiban, racer_name, rank, agari '
                'FROM results WHERE race_date >= ? AND race_date <= ?',
                (min_ymd, max_ymd),
            ).fetchall()
            con.close()
        except Exception:
            continue
        for rdate, vc, rno, car, rname, rk, ag in rows:
            if car is None or ag in (None, '', '-'):
                continue
            try:
                ci = int(car)
                rki = int(rk) if rk not in (None, '') else 9
                agf = float(ag)
            except Exception:
                continue
            if not (8.0 <= agf <= 20.0):
                continue
            nm = _norm_name(rname)
            if not nm:
                continue
            key = (str(rdate), str(vc).zfill(2), int(rno))
            race_res.setdefault(key, {})[ci] = (nm, rki, agf)

    out: dict[str, dict[str, Any]] = {}
    for key in sorted(race_res.keys()):
        ymd = key[0]
        cmap = race_res[key]
        if len(cmap) < 3:
            continue
        ag_mean = fsum(v[2] for v in cmap.values()) / len(cmap)
        ordered = sorted(cmap.items(), key=lambda kv: kv[1][2])
        for ag_rank, (_car, (nm, fin_rk, agf)) in enumerate(ordered, start=1):
            out[nm] = {
                'last_ymd': ymd,
                'meet_ag_fast': int(ag_rank <= 2),
                'meet_ag_diff': round(ag_mean - agf, 3),
                'meet_ashi_amashi': int(ag_rank <= 2 and fin_rk >= 4),
                'last_ag_rank': ag_rank,
                'last_fin_rank': fin_rk,
                'last_agari': round(agf, 1),
            }
    return out


def compute_same_day_venue_bias(
    races_same_day: list[dict[str, Any]],
    venue_name: str,
    current_rno: int,
) -> dict[str, Any]:
    """Pillar #2: Real-time same-day venue bias from earlier settled races (rno < current_rno)."""
    vn = str(venue_name or '').strip()
    n = 0
    n_kim = 0
    n_cross = 0
    sashi = 0
    nige = 0
    cross = 0
    for r in (races_same_day or []):
        if str(r.get('venue_name') or '').strip() != vn:
            continue
        if int(r.get('rno') or 99) >= int(current_rno):
            continue
        st = r.get('settlement')
        if not isinstance(st, dict) or not st.get('tri_combo'):
            continue
        n += 1
        kim = str(st.get('kimarite') or '').strip()
        if kim:
            n_kim += 1
            if '差' in kim:
                sashi += 1
            elif '逃' in kim:
                nige += 1
        # Check cross-line 1-2 from line_groups
        lgs = r.get('line_groups') or []
        ctl = {int(c): li for li, g in enumerate(lgs) for c in g}
        parts = [int(x) for x in str(st['tri_combo']).split('-') if x.isdigit()]
        if len(parts) >= 2 and ctl:
            n_cross += 1
            if ctl.get(parts[0], -parts[0]) != ctl.get(parts[1], -parts[1]):
                cross += 1

    day_sashi = (sashi + 0.9) / (n_kim + 2.0)
    day_nige = (nige + 0.5) / (n_kim + 2.0)
    day_cross = (cross + 0.9) / (n_cross + 2.0)
    label = ''
    if n_cross >= 3 and day_cross >= 0.62:
        label = f'本日{vn}スジ違い多発({cross}/{n_cross}R)'
    elif n_kim >= 3 and day_sashi >= 0.60:
        label = f'本日{vn}差し有利傾向({sashi}/{n_kim}R)'
    elif n_kim >= 3 and day_nige >= 0.45:
        label = f'本日{vn}先行残り傾向({nige}/{n_kim}R)'
    return {
        'n': n,
        'n_kim': n_kim,
        'day_sashi_rate': round(day_sashi, 3),
        'day_nige_rate': round(day_nige, 3),
        'day_cross_rate': round(day_cross, 3),
        'label': label,
    }


def track_live_odds_drops(
    prev_odds_2t: dict[str, float] | None,
    curr_odds_2t: dict[str, float] | None,
    prev_odds_3t: dict[str, float] | None = None,
    curr_odds_3t: dict[str, float] | None = None,
    min_drop_ratio: float = 1.35,
) -> list[dict[str, Any]]:
    """Pillar #3: Detect sharp time-series odds drops (prev -> curr) indicating late smart money."""
    alerts: list[dict[str, Any]] = []
    if prev_odds_2t and curr_odds_2t:
        for comb, curr_v in curr_odds_2t.items():
            prev_v = prev_odds_2t.get(comb)
            if not prev_v or not curr_v or curr_v <= 0 or prev_v <= 0:
                continue
            ratio = float(prev_v) / float(curr_v)
            if ratio >= min_drop_ratio and curr_v <= 60.0:
                alerts.append({
                    'bet': '2車単',
                    'combo': comb,
                    'prev': round(float(prev_v), 1),
                    'curr': round(float(curr_v), 1),
                    'ratio': round(ratio, 2),
                    'label': f'2車単{comb}({prev_v:.1f}→{curr_v:.1f}倍/{ratio:.1f}x急落)',
                })
    if prev_odds_3t and curr_odds_3t:
        for comb, curr_v in curr_odds_3t.items():
            prev_v = prev_odds_3t.get(comb)
            if not prev_v or not curr_v or curr_v <= 0 or prev_v <= 0:
                continue
            ratio = float(prev_v) / float(curr_v)
            if ratio >= (min_drop_ratio + 0.15) and curr_v <= 150.0:
                alerts.append({
                    'bet': '3連単',
                    'combo': comb,
                    'prev': round(float(prev_v), 1),
                    'curr': round(float(curr_v), 1),
                    'ratio': round(ratio, 2),
                    'label': f'3連単{comb}({prev_v:.1f}→{curr_v:.1f}倍/{ratio:.1f}x急落)',
                })
    alerts.sort(key=lambda x: -x['ratio'])
    return alerts[:4]


class SetAttentionInference:
    """Pure-NumPy forward pass for Pillar #8 Self-Attention Set-ListNet."""
    def __init__(self, weights: dict[str, np.ndarray]):
        self.p = weights
        self.D = int(weights['b_in'].shape[0])

    @classmethod
    def load_npz(cls, path: Path) -> 'SetAttentionInference':
        data = np.load(str(path))
        return cls({k: data[k].astype(np.float32) for k in data.files})

    def predict_probs(self, X: np.ndarray) -> np.ndarray:
        Z0 = X @ self.p['W_in'] + self.p['b_in']
        H0 = np.maximum(0.0, Z0)
        Q = H0 @ self.p['W_q']
        K = H0 @ self.p['W_k']
        V = H0 @ self.p['W_v']
        S = (Q @ K.T) / np.sqrt(self.D)
        S = S - S.max(axis=1, keepdims=True)
        E = np.exp(S)
        A = E / (E.sum(axis=1, keepdims=True) + 1e-9)
        C = A @ V
        H1 = H0 + np.maximum(0.0, C @ self.p['W_o'])
        logits = H1 @ self.p['W_out'] + self.p['b_out']
        ex = np.exp(logits - logits.max(axis=0, keepdims=True))
        return ex / (ex.sum(axis=0, keepdims=True) + 1e-9)


@dataclass
class V46DeepBundle:
    ken_model: lgb.Booster
    set_net: SetAttentionInference
    riders: dict[str, dict[str, Any]]
    pairs: dict[str, list[int]]
    h2h: dict[str, list[int]]


_V46_CACHE: dict[str, V46DeepBundle] = {}


def load_v46_deep_bundle(
    ken_path: Path = DEFAULT_KEN_PATH,
    net_path: Path = DEFAULT_NET_PATH,
    prof_path: Path = DEFAULT_PROF_PATH,
) -> V46DeepBundle | None:
    key = f'{ken_path}|{net_path}|{prof_path}'
    if key in _V46_CACHE:
        return _V46_CACHE[key]
    if not (ken_path.exists() and net_path.exists() and prof_path.exists()):
        return None
    with gzip.open(prof_path, 'rt', encoding='utf-8') as f:
        prof = json.load(f)
    bundle = V46DeepBundle(
        ken_model=lgb.Booster(model_file=str(ken_path)),
        set_net=SetAttentionInference.load_npz(net_path),
        riders=prof.get('riders') or {},
        pairs=prof.get('pairs') or {},
        h2h=prof.get('h2h') or {},
    )
    _V46_CACHE[key] = bundle
    return bundle


def enhance_race_with_v46_deep_chaos(
    *,
    base_tri: dict[tuple[int, int, int], float],
    card: dict[str, Any],
    car_to_name: dict[int, str],
    v45_res: dict[str, Any] | None = None,
    same_day_bias: dict[str, Any] | None = None,
    odds_drop_alerts: list[dict[str, Any]] | None = None,
    bundle: V46DeepBundle | None = None,
    w_nn: float = 0.08,
) -> dict[str, Any]:
    """Run Pillars #2-#8 on a race and return deep chaos diagnostics + refined distribution."""
    if bundle is None:
        bundle = load_v46_deep_bundle()
    if bundle is None or not base_tri:
        return {}

    riders_list = card.get('riders') or []
    line_groups = card.get('line_groups') or []
    ctl = {int(c): li for li, g in enumerate(line_groups) for c in g}
    by_l: dict[int, list[int]] = defaultdict(list)
    for c, li in ctl.items():
        by_l[li].append(c)
    llen = {li: len(g) for li, g in by_l.items()}

    p1: dict[int, float] = defaultdict(float)
    p2: dict[int, float] = defaultdict(float)
    p3: dict[int, float] = defaultdict(float)
    cross_p = 0.0
    for (a, b, c), p in base_tri.items():
        p1[a] += p
        p2[b] += p
        p3[c] += p
        if ctl and ctl.get(a, -a) != ctl.get(b, -b):
            cross_p += p

    vals = sorted(base_tri.values(), reverse=True)
    top6 = fsum(vals[:6])
    top12 = fsum(vals[:12])
    r1_ord = [c for c, _ in sorted(p1.items(), key=lambda kv: -kv[1])]
    fav1 = r1_ord[0]
    f1_p = p1[fav1]
    f2_p = p1[r1_ord[1]] if len(r1_ord) > 1 else 0.0
    f3_p = p1[r1_ord[2]] if len(r1_ord) > 2 else 0.0
    ent1 = -fsum(p * log(p) for p in p1.values() if p > 1e-9)

    vname = str(card.get('venue_name') or card.get('venue') or '')
    blen = get_bank_perimeter(vname)
    tb = get_timeband_code(str(card.get('title') or card.get('race_type') or ''), str(card.get('cutoff_jst') or ''))
    dv = same_day_bias or {'n': 0, 'day_sashi_rate': 0.45, 'day_nige_rate': 0.25, 'day_cross_rate': 0.45, 'label': ''}

    n_cars = len(riders_list) or len(p1)
    is_girls = bool(card.get('is_girls'))
    k7, k9, _ = v45.classify_komagire(n_cars, is_girls, line_groups)
    sizes = sorted(llen.values(), reverse=True) if llen else []
    ng = len(sizes)
    nm_l = sum(1 for s in sizes if s >= 2)
    ns_l = sum(1 for s in sizes if s == 1)
    mx = sizes[0] if sizes else 0

    rider_by_car = {int(r['car']): r for r in riders_list if r.get('car') is not None}
    pts_list = sorted((float(r['points']) for r in riders_list if r.get('points') is not None), reverse=True)
    pts_top = pts_list[0] if pts_list else 0.0
    g13 = (pts_list[0] - pts_list[2]) if len(pts_list) >= 3 else 0.0
    n_nige = sum(1 for r in riders_list if '逃' in str(r.get('style') or r.get('kyaku_shitsu') or ''))

    # Pillars #4, #5, #7: Per-rider signals & feature matrix for Pillar #8 Set-Attention NN
    cars = sorted(p1.keys())
    f1_line = ctl.get(fav1, -999) if ctl else -999
    rows = []
    start_leader = None
    best_s_rate = -1.0
    gear_alerts: list[str] = []
    bank_specialists: list[str] = []
    synergy_notes: list[str] = []
    h2h_notes: list[str] = []

    for car in cars:
        rd = rider_by_car.get(car, {})
        nm = _norm_name(car_to_name.get(car) or rd.get('name') or '')
        prof = bundle.riders.get(nm) or {}
        s_rate = float(prof.get('sr', 0.10))
        b_rate = float(prof.get('br', 0.10))
        if s_rate > best_s_rate:
            best_s_rate = s_rate
            start_leader = car

        curr_g = float(rd.get('gear') or rd.get('gear_ratio') or prof.get('g', 3.92) or 3.92)
        last_g = float(prof.get('g', curr_g))
        gdiff = curr_g - last_g
        if abs(gdiff) >= 0.07:
            gear_alerts.append(f'{car}番ギア{"UP" if gdiff > 0 else "DOWN"}({last_g:.2f}→{curr_g:.2f})')

        bn_t3 = float((prof.get('b') or {}).get(str(blen), 0.30))
        tb_t3 = float((prof.get('t') or {}).get(str(tb), 0.30))
        if blen in (333, 500) and bn_t3 >= 0.55 and int(prof.get('n', 0)) >= 8:
            bank_specialists.append(f'{car}番({blen}m適性{bn_t3*100:.0f}%)')

        cl = ctl.get(car, -car) if ctl else -car
        clen = llen.get(cl, 0)
        best_syn = 0.20
        if cl in by_l and len(by_l[cl]) >= 2 and nm:
            for mt in by_l[cl]:
                if mt == car:
                    continue
                mnm = _norm_name(car_to_name.get(mt) or '')
                if mnm:
                    a_k, b_k = sorted((nm, mnm))
                    pv = bundle.pairs.get(f'{a_k}|{b_k}')
                    if pv:
                        sr_p = (pv[0] + 0.8) / (pv[1] + 4.0)
                        if sr_p > best_syn:
                            best_syn = sr_p
                        if car < mt and pv[1] >= 4 and (pv[0] / pv[1]) >= 0.45:
                            synergy_notes.append(f'{car}-{mt}黄金連携({pv[0]}/{pv[1]}回ワンツー)')

        hw = ht = 0.0
        if nm:
            for oc in cars:
                if oc == car:
                    continue
                onm = _norm_name(car_to_name.get(oc) or '')
                if not onm:
                    continue
                a_k, b_k = sorted((nm, onm))
                hv = bundle.h2h.get(f'{a_k}|{b_k}')
                if hv:
                    w_ab, tot_ab = hv
                    w_me = w_ab if nm == a_k else (tot_ab - w_ab)
                    hw += w_me
                    ht += tot_ab
        h2h_r = (hw + 1.0) / (ht + 2.0)
        if ht >= 8 and (hw / ht) >= 0.65:
            h2h_notes.append(f'{car}番直接対決強({int(hw)}/{int(ht)}勝)')

        st_str = str(rd.get('style') or rd.get('kyaku_shitsu') or '')
        pts_v = float(rd.get('points') or 0.0)
        rows.append([
            p1[car], p2[car], p3[car],
            p1[car], p2[car], p3[car],
            (pts_top - pts_v) / 10.0,
            int('逃' in st_str or st_str == 'NIGE'),
            int('両' in st_str or st_str == 'ALLROUND'),
            int('追' in st_str or st_str in ('MARK', 'SASHI')),
            clen / 4.0, int(clen == 1), int(bool(ctl) and cl == f1_line and car != fav1), int(car == fav1),
            s_rate, b_rate, int(tb == 2 and car == 1), car / 9.0,
            gdiff * 5.0, bn_t3, tb_t3, best_syn, h2h_r,
            float(dv['day_sashi_rate']), float(dv['day_nige_rate']), float(dv['day_cross_rate']),
            top6, n_nige / 5.0,
        ])

    # Pillar #6: "Readable Chaos" vs "Unreadable Dice-Roll (見送り/ケン)" Classifier
    u1_agree = 1
    if v45_res and v45_res.get('cross12_picks'):
        u1_agree = int(str(v45_res['cross12_picks'][0]['combo']).startswith(f'{fav1}-'))
    ken_vec = np.array([[
        top6, top12, f1_p, f2_p, f1_p - f2_p, f1_p - f3_p,
        ent1, cross_p, n_cars, int(is_girls), ng, nm_l, ns_l, mx, k7, k9,
        n_nige, u1_agree, blen / 500.0, tb,
        float(dv['day_sashi_rate']), float(dv['day_nige_rate']), float(dv['day_cross_rate']),
        float(dv['n']) / 12.0, g13,
    ]], dtype=np.float32)
    readable_prob = float(bundle.ken_model.predict(ken_vec)[0])
    if top6 >= 0.30:
        chaos_verdict = '堅実〜標準(v4.4軸)'
        verdict_code = 'NORMAL'
    elif readable_prob >= 0.34:
        chaos_verdict = '🔥 読める波乱・勝負OK'
        verdict_code = 'PLAY'
    elif readable_prob >= 0.27:
        chaos_verdict = '⚠️ 標準波乱・厳選推奨'
        verdict_code = 'CAUTIOUS'
    else:
        chaos_verdict = '🚫 サイコロ波乱・見送り(ケン)推奨'
        verdict_code = 'KEN'

    # Pillar #8: Pure-NumPy Set-Attention Neural Net residual blend (light w_nn=0.08 on chaos races!)
    refined_tri = base_tri
    nn_top1_car = fav1
    if rows:
        P_nn = bundle.set_net.predict_probs(np.array(rows, dtype=np.float32))
        p1_nn = {c: float(P_nn[i, 0]) for i, c in enumerate(cars)}
        p2_nn = {c: float(P_nn[i, 1]) for i, c in enumerate(cars)}
        p3_nn = {c: float(P_nn[i, 2]) for i, c in enumerate(cars)}
        nn_top1_car = max(p1_nn, key=p1_nn.get)
        if top6 < 0.30 and w_nn > 0.0:
            blended = {}
            for t, pt in base_tri.items():
                a, b, c = t
                pn = p1_nn.get(a, 1e-4) * p2_nn.get(b, 1e-4) * p3_nn.get(c, 1e-4)
                blended[t] = (max(1e-9, pt) ** (1.0 - w_nn)) * (max(1e-9, pn) ** w_nn)
            sb = fsum(blended.values()) or 1.0
            refined_tri = {t: v / sb for t, v in blended.items()}

    # Build concise tags for UI
    deep_tags: list[str] = []
    if dv.get('label'):
        deep_tags.append(dv['label'])
    for car in cars:
        rd = rider_by_car.get(car, {})
        st_str = str(rd.get('style') or rd.get('kyaku_shitsu') or '')
        if int(rd.get('meet_ashi_amashi') or 0) == 1 and ('追' in st_str or '両' in st_str or st_str in ('MARK', 'SASHI', 'ALLROUND')):
            ag_rk = rd.get('last_ag_rank') or 1
            fn_rk = rd.get('last_fin_rank') or 4
            deep_tags.append(f'🔥脚余し:{car}番(前日上がり{ag_rk}位/{fn_rk}着)')
    if tb == 2:
        deep_tags.append('ミッドナイト(1番車前受け優位)')
    elif start_leader is not None and best_s_rate >= 0.22:
        deep_tags.append(f'初手S最有力:{start_leader}番(S率{best_s_rate*100:.0f}%)')
    deep_tags.extend(gear_alerts[:2])
    deep_tags.extend(bank_specialists[:2])
    deep_tags.extend(synergy_notes[:2])
    deep_tags.extend(h2h_notes[:2])

    return {
        'chaos_verdict': chaos_verdict,
        'verdict_code': verdict_code,
        'readable_pct': round(readable_prob * 100.0, 1),
        'nn_top1_car': nn_top1_car,
        'same_day_bias': dv,
        'odds_drop_alerts': odds_drop_alerts or [],
        'deep_tags': deep_tags[:6],
        'refined_tri': refined_tri,
    }


def compute_ev_selection_and_kelly_plan(
    tri_probs: dict[tuple[int, int, int], float],
    *,
    odds_3t: dict[str, float] | None = None,
    odds_2t: dict[str, float] | None = None,
    k: int = 12,
    budget: int = 1200,
) -> dict[str, Any]:
    """Strictly post-prediction fixed-ticket EV race selector & Kelly-tilt allocator.

    Keeps ticket count strictly fixed at ``k`` and total stake strictly equal to ``budget``
    (100-yen increments, >=100 yen per ticket). Uses live 3連単 odds directly when available,
    falling back to 2車単-implied 3連単 odds proxy ``(odds_2t / P(c3|c1,c2)) * 0.90``.
    """
    if not tri_probs or (not odds_3t and not odds_2t):
        return {
            'available': False,
            'ev_code': 'NO_ODDS',
            'ev_verdict': '',
            'basket_ev_pct': None,
            'kelly_plan': [],
        }

    exa_p: dict[str, float] = defaultdict(float)
    for (a, b, c), p in tri_probs.items():
        exa_p[f'{a}-{b}'] += float(p)

    ranked = sorted(tri_probs.items(), key=lambda kv: -kv[1])[:k]
    if not ranked:
        return {
            'available': False,
            'ev_code': 'NO_ODDS',
            'ev_verdict': '',
            'basket_ev_pct': None,
            'kelly_plan': [],
        }

    o3 = odds_3t or {}
    o2 = odds_2t or {}
    rows: list[dict[str, Any]] = []
    valid_ev_cnt = 0
    for t, p in ranked:
        comb = f'{t[0]}-{t[1]}-{t[2]}'
        ek = f'{t[0]}-{t[1]}'
        ov = float(o3.get(comb) or 0.0)
        if ov <= 0.0 and o2.get(ek):
            p3_cond = float(p) / max(1e-6, exa_p[ek])
            ov = (float(o2[ek]) / max(0.08, p3_cond)) * 0.90
        ev = float(p) * ov if ov > 0.0 else 0.0
        if ov > 0.0:
            valid_ev_cnt += 1
        rows.append({'combo': comb, 'prob': float(p), 'odds': ov, 'ev': ev})

    if valid_ev_cnt == 0:
        return {
            'available': False,
            'ev_code': 'NO_ODDS',
            'ev_verdict': '',
            'basket_ev_pct': None,
            'kelly_plan': [],
        }

    basket_ev = fsum(r['ev'] for r in rows) / max(1, len(rows))
    if basket_ev >= 1.10:
        ev_code = 'EV_STRONG'
        ev_verdict = f'💎 EV超厳選・勝負推奨（期待回収 {basket_ev*100:.0f}%）'
    elif basket_ev >= 0.95:
        ev_code = 'EV_OK'
        ev_verdict = f'🔥 EV合格・参加OK（期待回収 {basket_ev*100:.0f}%）'
    else:
        ev_code = 'EV_LOW'
        ev_verdict = f'⚠️ EV不足・見送り推奨（期待回収 {basket_ev*100:.0f}%）'

    # Kelly-tilt allocation keeping EXACT budget in 100-yen units (>=100 yen each)
    n_tix = len(rows)
    eff_budget = max(n_tix * 100, (int(budget) // 100) * 100)
    base_units = [1] * n_tix
    rem_units = (eff_budget // 100) - n_tix
    if rem_units > 0:
        w_raw = [max(1e-9, (r['prob'] ** 1.5) * (max(0.5, r['ev']) ** 0.5)) for r in rows]
        sw = fsum(w_raw) or 1.0
        exact_extra = [rem_units * (w / sw) for w in w_raw]
        fl = [int(x) for x in exact_extra]
        leftover = rem_units - sum(fl)
        order = sorted(range(n_tix), key=lambda i: (-w_raw[i], i))
        for idx in order[:leftover]:
            fl[idx] += 1
        stakes = [(base_units[i] + fl[i]) * 100 for i in range(n_tix)]
    else:
        stakes = [100] * n_tix

    kelly_plan = [
        {
            'combo': r['combo'],
            'prob': round(r['prob'] * 100.0, 2),
            'odds': round(r['odds'], 1) if r['odds'] > 0 else None,
            'ev': round(r['ev'], 2),
            'stake': stakes[i],
        }
        for i, r in enumerate(rows)
    ]
    return {
        'available': True,
        'ev_code': ev_code,
        'ev_verdict': ev_verdict,
        'basket_ev_pct': round(basket_ev * 100.0, 1),
        'budget': sum(stakes),
        'kelly_plan': kelly_plan,
    }


def recommended_fusion_k(
    tri_probs: dict[tuple[int, int, int], float],
    *,
    tier: str | None = None,
) -> tuple[int, str]:
    """Select anti-torigami ticket count k validated on 50,737R OOS (SS: 924R, S: 8,112R).

    - SS+ (top8 >= 0.82): k=2 (cuts torigami 72.2% -> 12.6%, raises ROI 79.0% -> 85.6%)
    - SS  (top8 >= 0.76): k=3 (cuts torigami 72.2% -> 18.3%, raises ROI 79.0% -> 85.3%)
    - Narrow S (top8 >= 0.55 & top4 >= 0.50): k=4 (cuts torigami 55.9% -> 17.4%, ROI 78.4% -> 80.1%)
    - Standard / A / B / UPSET: k=6 (B/chaos fusion Kelly ROI 83.5%)
    """
    if not tri_probs:
        return 6, ''
    s = sorted((float(v) for v in tri_probs.values()), reverse=True)
    top8 = fsum(s[:8])
    top4 = fsum(s[:4])
    if tier == 'SS' or top8 >= 0.76:
        if top8 >= 0.82:
            return 2, 'SS+トリガミ防止2点'
        return 3, 'SSトリガミ防止3点'
    if (tier == 'S' or top8 >= 0.55) and top4 >= 0.50:
        return 4, 'Sトリガミ防止4点'
    return 6, ''


def compute_post_odds_fusion_plan(
    tri_probs: dict[tuple[int, int, int], float],
    *,
    odds_3t: dict[str, float] | None = None,
    odds_2t: dict[str, float] | None = None,
    w_mkt: float = 0.45,
    k: int = 6,
    budget: int = 1000,
    auto_k: bool = False,
    tier: str | None = None,
) -> dict[str, Any]:
    """Strictly post-prediction AI(55%) x Live-Market(45%) geometric fusion + Kelly-tilt top-k plan.

    Validated on 4,060 strictly OOS races with pre-race odds:
      - Raises 6pt hit rate 36.31% -> 37.64% (+1.33pt) and LogLoss 4.0838 -> 4.0508 (-0.0330)
      - With Kelly-tilt allocation: raises all-race 6pt ROI 74.9% -> 80.4% (+5.5pt),
        EV>=0.90 -> 88.2% (+13.3pt), EV>=1.20 -> 93.5% (+18.6pt) at fixed 6 tickets.
      - With auto_k=True on SS/S: narrows to 2-4 tickets to eliminate torigami (SS: 72% -> 10-18%).
    """
    if not tri_probs or (not odds_3t and not odds_2t):
        return {'available': False, 'picks': [], 'basket_ev_pct': None, 'verdict': '', 'k': 0, 'mode_tag': ''}

    mode_tag = ''
    if auto_k:
        k, mode_tag = recommended_fusion_k(tri_probs, tier=tier)

    o3 = odds_3t or {}
    o2 = odds_2t or {}
    ai_e: dict[str, float] = defaultdict(float)
    for (a, b, c), p in tri_probs.items():
        ai_e[f'{a}-{b}'] += float(p)

    # Build market implied probabilities (prefer direct 3連単 odds if sufficient coverage, else 2車単)
    use_3t = len(o3) >= 12
    if use_3t:
        raw_m3 = {cb: 1.0 / float(ov) for cb, ov in o3.items() if ov and float(ov) > 0}
        sm3 = fsum(raw_m3.values()) or 1.0
        mkt_3 = {cb: v / sm3 for cb, v in raw_m3.items()}
    else:
        mkt_3 = {}
    raw_m2 = {ek: 1.0 / float(ov) for ek, ov in o2.items() if ov and float(ov) > 0}
    sm2 = fsum(raw_m2.values()) or 1.0
    mkt_2 = {ek: v / sm2 for ek, v in raw_m2.items()}

    fused: dict[tuple[int, int, int], float] = {}
    eff_o3: dict[tuple[int, int, int], float] = {}
    for t, p in tri_probs.items():
        a, b, c = t
        cb = f'{a}-{b}-{c}'
        ek = f'{a}-{b}'
        p_ai = max(1e-7, float(p))
        p_ai_e = max(1e-6, ai_e[ek])
        p_c3 = p_ai / p_ai_e

        ov3 = float(o3.get(cb) or 0.0)
        if ov3 <= 0.0 and o2.get(ek):
            ov3 = (float(o2[ek]) / max(0.08, p_c3)) * 0.90
        eff_o3[t] = ov3

        if use_3t and cb in mkt_3:
            p_m = max(1e-7, mkt_3[cb])
            fused[t] = (p_ai ** (1.0 - w_mkt)) * (p_m ** w_mkt)
        elif ek in mkt_2:
            pe_f = (p_ai_e ** (1.0 - w_mkt)) * (max(1e-6, mkt_2[ek]) ** w_mkt)
            fused[t] = pe_f * p_c3
        else:
            fused[t] = p_ai

    sf = fsum(fused.values()) or 1.0
    fused = {t: v / sf for t, v in fused.items()}

    ranked = sorted(fused.items(), key=lambda kv: -kv[1])[:k]
    if not ranked:
        return {'available': False, 'picks': [], 'basket_ev_pct': None, 'verdict': ''}

    rows = []
    valid_cnt = 0
    for t, pf in ranked:
        ov = eff_o3.get(t, 0.0)
        ev = pf * ov if ov > 0.0 else 0.0
        if ov > 0.0:
            valid_cnt += 1
        rows.append({'combo': f'{t[0]}-{t[1]}-{t[2]}', 'prob': pf, 'odds': ov, 'ev': ev})

    if valid_cnt == 0:
        return {'available': False, 'picks': [], 'basket_ev_pct': None, 'verdict': ''}

    basket_ev = fsum(r['ev'] for r in rows) / len(rows)
    if basket_ev >= 1.15:
        verdict = f'💎 融合超厳選（期待回収 {basket_ev*100:.0f}%）'
    elif basket_ev >= 0.90:
        verdict = f'🔥 融合勝負OK（期待回収 {basket_ev*100:.0f}%）'
    else:
        verdict = f'⚠️ 融合EV低め（期待回収 {basket_ev*100:.0f}%）'

    n_tix = len(rows)
    eff_budget = max(n_tix * 100, (int(budget) // 100) * 100)
    base_units = [1] * n_tix
    rem_units = (eff_budget // 100) - n_tix
    w_raw = [max(1e-9, (r['prob'] ** 1.4) * (max(0.5, r['ev']) ** 0.6)) for r in rows]
    sw = fsum(w_raw) or 1.0
    if rem_units > 0:
        exact_extra = [rem_units * (w / sw) for w in w_raw]
        fl = [int(x) for x in exact_extra]
        leftover = rem_units - sum(fl)
        order = sorted(range(n_tix), key=lambda i: (-w_raw[i], i))
        for idx in order[:leftover]:
            fl[idx] += 1
        stakes = [(base_units[i] + fl[i]) * 100 for i in range(n_tix)]
    else:
        stakes = [100] * n_tix

    picks = [
        {
            'combo': r['combo'],
            'prob': round(r['prob'] * 100.0, 2),
            'odds': round(r['odds'], 1) if r['odds'] > 0 else None,
            'ev': round(r['ev'], 2),
            'w': round(w_raw[i] / sw, 4),
            'stake': stakes[i],
        }
        for i, r in enumerate(rows)
    ]

    # Strictly post-prediction 2-car Exacta AI(55%) x Market(45%) Top-4 + AI_EV screening
    # Validated on 4,060R OOS: all-race 56.9%(78.5%), AI_EV>=1.05 56.5%(83.7%), AI_EV>=1.15 60.4%(88.0%)
    exa4: dict[str, Any] = {'available': False, 'picks': [], 'ai_ev_pct': None, 'verdict': ''}
    if len(mkt_2) >= 4:
        fused_e: dict[str, float] = {}
        for ek, pe in ai_e.items():
            if ek in mkt_2:
                fused_e[ek] = (max(1e-6, pe) ** (1.0 - w_mkt)) * (max(1e-6, mkt_2[ek]) ** w_mkt)
            else:
                fused_e[ek] = max(1e-6, pe)
        sfe = fsum(fused_e.values()) or 1.0
        fused_e = {ek: v / sfe for ek, v in fused_e.items()}
        e_ranked = [
            (ek, pf, float(o2.get(ek) or 0.0), float(ai_e.get(ek, 0.0)))
            for ek, pf in sorted(fused_e.items(), key=lambda kv: -kv[1])
            if float(o2.get(ek) or 0.0) > 0.0
        ][:4]
        if len(e_ranked) >= 2:
            e_ai_ev = fsum(pai * ov for _, _, ov, pai in e_ranked) / len(e_ranked)
            e_w = [max(1e-9, (pf ** 1.3) * (max(0.5, pai * ov) ** 0.7)) for _, pf, ov, pai in e_ranked]
            e_sw = fsum(e_w) or 1.0
            e_rem = max(0, (eff_budget // 100) - len(e_ranked))
            e_fl = [int(e_rem * (w / e_sw)) for w in e_w]
            for idx in sorted(range(len(e_ranked)), key=lambda i: (-e_w[i], i))[: max(0, e_rem - sum(e_fl))]:
                e_fl[idx] += 1
            e_stakes = [(1 + e_fl[i]) * 100 for i in range(len(e_ranked))]
            if e_ai_ev >= 1.15:
                e_verdict = f'💎 2車単4点 超厳選（AI期待値 {e_ai_ev*100:.0f}%・検証的中60%/回収88%）'
            elif e_ai_ev >= 1.05:
                e_verdict = f'🔥 2車単4点 勝負OK（AI期待値 {e_ai_ev*100:.0f}%・検証的中56%/回収84%）'
            else:
                e_verdict = f'2車単4点（AI期待値 {e_ai_ev*100:.0f}%）'
            exa4 = {
                'available': True,
                'ai_ev_pct': round(e_ai_ev * 100.0, 1),
                'verdict': e_verdict,
                'picks': [
                    {
                        'combo': ek,
                        'prob': round(pf * 100.0, 1),
                        'odds': round(ov, 1),
                        'w': round(e_w[i] / e_sw, 4),
                        'stake': e_stakes[i],
                    }
                    for i, (ek, pf, ov, _) in enumerate(e_ranked)
                ],
            }

    # S-below (A/B/UPSET) high-EV distortion flag (4,060R OOS: EV>=0.90 89.1%, EV>=1.20 95.0%, EV>=1.30 102.6%)
    below_s = (tier in ('A', 'B', 'UPSET')) if tier else (fsum(sorted((float(v) for v in tri_probs.values()), reverse=True)[:8]) < 0.55)
    below_s_edge = bool(below_s and basket_ev >= 0.90)

    return {
        'available': True,
        'basket_ev_pct': round(basket_ev * 100.0, 1),
        'verdict': verdict,
        'budget': sum(stakes),
        'k': n_tix,
        'mode_tag': mode_tag,
        'below_s_edge': below_s_edge,
        'picks': picks,
        'exa4': exa4,
    }


FORECAST_MARK_SCORE: dict[str, float] = {'◎': 5.0, '○': 4.0, '▲': 3.0, '△': 2.0, '×': 1.0, '注': 1.5}

V50_RIDER_FEATS = [
    'p1', 'p2', 'p3', 'log_p1', 'log_p2', 'log_p3',
    'u1_p1', 'u2_p2', 'u2_p3', 'u1_minus_p1', 'u2_minus_p2',
    'pts_diff', 'is_nige', 'is_ryo', 'is_oi',
    'clen', 'is_solo', 'same_f1', 'is_fav1', 'car_no',
    's_rate', 'b_rate', 'is_mn_car1',
    'gear_diff', 'bank_t3', 'tb_t3',
    'pair_syn', 'h2h_rate',
    'day_sashi', 'day_nige', 'day_cross',
    'oi_x_day_sashi', 'nige_x_day_nige', 'oi_x_wind', 'oi_x_long',
    'meet_ag_fast', 'meet_ag_diff', 'meet_ashi_amashi', 'oi_x_ashi_amashi',
    'top6', 'n_cars', 'k7', 'k9', 'n_nige', 'wind', 'is_rain', 'rtype',
    's_rate_rel', 'b_rate_rel', 'bank_t3_rel', 'h2h_rel', 'p1_gap_f1', 'p2_share',
    'line_no_norm', 'is_front_line', 'is_mid_line', 'is_rear_line',
    'is_front_leader', 'is_front_bante', 'is_rear_leader',
    'role_senko', 'role_osae', 'role_jizai', 'role_kamashi_makuri',
    'role_seri_inmachi', 'role_oiage', 'line_lead_is_senko',
    'race_n_senko_roles', 'front_line_size',
    'fmark_score', 'fmark_is_honmei', 'fmark_diff_max',
]


@dataclass
class V50CoreBundle:
    stage1: lgb.Booster
    stage2: lgb.Booster
    stage3: lgb.Booster


_V50_CACHE: dict[str, V50CoreBundle] = {}


def load_v50_core_bundle(
    s1_path: Path = DEFAULT_V50_S1_PATH,
    s2_path: Path = DEFAULT_V50_S2_PATH,
    s3_path: Path = DEFAULT_V50_S3_PATH,
) -> V50CoreBundle | None:
    key = f'{s1_path}|{s2_path}|{s3_path}'
    if key in _V50_CACHE:
        return _V50_CACHE[key]
    if not (s1_path.exists() and s2_path.exists() and s3_path.exists()):
        return None
    bundle = V50CoreBundle(
        stage1=lgb.Booster(model_file=str(s1_path)),
        stage2=lgb.Booster(model_file=str(s2_path)),
        stage3=lgb.Booster(model_file=str(s3_path)),
    )
    _V50_CACHE[key] = bundle
    return bundle


def _norm_race_type(rt: Any) -> int:
    s = str(rt or '')
    if '決勝' in s and '準' not in s:
        return 5
    if '準決' in s:
        return 4
    if '特選' in s or '初特' in s:
        return 3
    if '選抜' in s:
        return 2
    if '予選' in s:
        return 1
    if '一般' in s or '負け' in s:
        return 6
    return 0


def _parse_wind_speed(w: Any) -> float:
    if w in (None, ''):
        return -1.0
    try:
        return float(str(w).replace('m', '').strip())
    except Exception:
        return -1.0


def apply_v50_core_calibration(
    base_tri: dict[tuple[int, int, int], float],
    card: dict[str, Any],
    car_to_name: dict[int, str],
    same_day_bias: dict[str, Any] | None = None,
    *,
    u1_tri: dict[tuple[int, int, int], float] | None = None,
    u2_tri: dict[tuple[int, int, int], float] | None = None,
    v46_bundle: V46DeepBundle | None = None,
    v50_bundle: V50CoreBundle | None = None,
    alpha: float = 0.75,
) -> dict[tuple[int, int, int], float]:
    """v5.0 Core 47-feature multiplicative marginal calibration (100% odds-free).

    Validated across 50,737 strict 2-fold chronological OOF races (2025 <-> 2026):
    improves LogLoss, 6pt hit/ROI, and 12pt hit/ROI simultaneously across ALL buckets
    (SS+S solid races AND chaos/ultra-chaos races) with zero extra tickets.
    """
    if not base_tri:
        return base_tri
    if v50_bundle is None:
        v50_bundle = load_v50_core_bundle()
    if v50_bundle is None:
        return base_tri
    if v46_bundle is None:
        v46_bundle = load_v46_deep_bundle()

    riders_list = card.get('riders') or []
    line_groups = card.get('line_groups') or []
    ctl = {int(c): li for li, g in enumerate(line_groups) for c in g}
    by_l: dict[int, list[int]] = defaultdict(list)
    for c, li in ctl.items():
        by_l[li].append(c)
    llen = {li: len(g) for li, g in by_l.items()}

    p1: dict[int, float] = defaultdict(float)
    p2: dict[int, float] = defaultdict(float)
    p3: dict[int, float] = defaultdict(float)
    for (a, b, c), p in base_tri.items():
        p1[a] += p
        p2[b] += p
        p3[c] += p

    d1 = u1_tri if u1_tri else base_tri
    d2 = u2_tri if u2_tri else base_tri
    u1_p1: dict[int, float] = defaultdict(float)
    u2_p2: dict[int, float] = defaultdict(float)
    u2_p3: dict[int, float] = defaultdict(float)
    for (a, b, c), p in d1.items():
        u1_p1[a] += p
    for (a, b, c), p in d2.items():
        u2_p2[b] += p
        u2_p3[c] += p

    cars = sorted(p1.keys())
    if not cars:
        return base_tri
    top6 = fsum(sorted(base_tri.values(), reverse=True)[:6])
    fav1 = max(p1, key=p1.get)
    f1_line = ctl.get(fav1, -999) if ctl else -999

    vname = str(card.get('venue_name') or card.get('venue') or '').replace(' レース詳細', '').strip()
    blen = get_bank_perimeter(vname)
    tb = get_timeband_code(str(card.get('title') or card.get('race_type') or ''), str(card.get('cutoff_jst') or ''))
    dv = same_day_bias or {'n': 0, 'day_sashi_rate': 0.45, 'day_nige_rate': 0.25, 'day_cross_rate': 0.45}
    dsr = float(dv.get('day_sashi_rate', 0.45))
    dnr = float(dv.get('day_nige_rate', 0.25))
    dcr = float(dv.get('day_cross_rate', 0.45))

    n_cars = len(riders_list) or len(p1)
    is_girls = bool(card.get('is_girls'))
    k7, k9, _ = v45.classify_komagire(n_cars, is_girls, line_groups)
    rider_by_car = {int(r['car']): r for r in riders_list if r.get('car') is not None}
    pts_list = sorted((float(r['points']) for r in riders_list if r.get('points') is not None), reverse=True)
    pts_top = pts_list[0] if pts_list else 0.0
    nnige = sum(1 for r in riders_list if '逃' in str(r.get('style') or r.get('kyaku_shitsu') or '') or str(r.get('style') or '') == 'NIGE')
    vlong = int(vname in LONG_VENUES)
    wind = _parse_wind_speed(card.get('wind_speed'))
    is_rain = int('雨' in str(card.get('weather') or ''))
    rtype = _norm_race_type(card.get('race_type'))

    riders_prof = v46_bundle.riders if v46_bundle is not None else {}
    pairs_prof = v46_bundle.pairs if v46_bundle is not None else {}
    h2h_prof = v46_bundle.h2h if v46_bundle is not None else {}

    rows = []
    for car in cars:
        rd = rider_by_car.get(car, {})
        nm = _norm_name(car_to_name.get(car) or rd.get('name') or '')
        prof = riders_prof.get(nm) or {}
        sr = float(prof.get('sr', 0.10))
        br = float(prof.get('br', 0.10))
        curr_g = float(rd.get('gear') or rd.get('gear_ratio') or prof.get('g', 3.92) or 3.92)
        last_g = float(prof.get('g', curr_g))
        gd = curr_g - last_g
        bt3 = float((prof.get('b') or {}).get(str(blen), 0.30))
        tt3 = float((prof.get('t') or {}).get(str(tb), 0.30))

        cl = ctl.get(car, -car) if ctl else -car
        clen = llen.get(cl, 0)
        bsyn = 0.20
        if cl in by_l and len(by_l[cl]) >= 2 and nm and pairs_prof:
            for mt in by_l[cl]:
                if mt == car:
                    continue
                mnm = _norm_name(car_to_name.get(mt) or '')
                if mnm:
                    a_k, b_k = sorted((nm, mnm))
                    pv = pairs_prof.get(f'{a_k}|{b_k}')
                    if pv:
                        bsyn = max(bsyn, (pv[0] + 0.8) / (pv[1] + 4.0))
        hw = ht = 0.0
        if nm and h2h_prof:
            for oc in cars:
                if oc == car:
                    continue
                onm = _norm_name(car_to_name.get(oc) or '')
                if not onm:
                    continue
                a_k, b_k = sorted((nm, onm))
                hv = h2h_prof.get(f'{a_k}|{b_k}')
                if hv:
                    w_ab, tot_ab = hv
                    w_me = w_ab if nm == a_k else (tot_ab - w_ab)
                    hw += w_me
                    ht += tot_ab
        h2h_r = (hw + 1.0) / (ht + 2.0)

        st_str = str(rd.get('style') or rd.get('kyaku_shitsu') or '')
        inige = int('逃' in st_str or st_str == 'NIGE')
        iryo = int('両' in st_str or st_str == 'ALLROUND')
        ioi = int('追' in st_str or st_str in ('MARK', 'SASHI'))
        pts_v = float(rd.get('points') or 0.0)
        ag_fast = int(rd.get('meet_ag_fast') or 0)
        ag_diff = float(rd.get('meet_ag_diff') or 0.0)
        ashi_amashi = int(rd.get('meet_ashi_amashi') or 0)

        p1c = p1[car]
        p2c = p2[car]
        p3c = p3[car]
        u1c = u1_p1.get(car, p1c)
        u2c = u2_p2.get(car, p2c)
        u3c = u2_p3.get(car, p3c)

        rows.append([
            p1c, p2c, p3c, log(max(1e-6, p1c)), log(max(1e-6, p2c)), log(max(1e-6, p3c)),
            u1c, u2c, u3c, u1c - p1c, u2c - p2c,
            pts_top - pts_v, inige, iryo, ioi,
            clen, int(clen == 1), int(bool(ctl) and cl == f1_line and car != fav1), int(car == fav1), car,
            sr, br, int(tb == 2 and car == 1),
            gd, bt3, tt3, bsyn, h2h_r,
            dsr, dnr, dcr,
            ioi * dsr, inige * dnr, ioi * max(0.0, wind), ioi * vlong,
            ag_fast, ag_diff, ashi_amashi, (ioi or iryo) * ashi_amashi,
            top6, n_cars, int(k7), int(k9), nnige, wind, is_rain, rtype,
        ])

    # v5.1: append 6 within-race relative features (exact match to V50_RIDER_FEATS[47:53])
    f1_p = p1[fav1]
    sr_m = fsum(r[20] for r in rows) / len(rows)
    br_m = fsum(r[21] for r in rows) / len(rows)
    bt_m = fsum(r[24] for r in rows) / len(rows)
    h2_m = fsum(r[27] for r in rows) / len(rows)
    for r in rows:
        r.extend([
            r[20] - sr_m,
            r[21] - br_m,
            r[24] - bt_m,
            r[27] - h2_m,
            f1_p - r[0],
            r[1] / max(1e-4, r[0] + r[1]),
        ])

    # v5.4: append 16 Shukai start-order/tactical-role + 3 pre-race forecast-mark features (indices 53..71)
    # Parse line_predictions map (car -> (line_no, pos, line_size, role)), falling back to line_groups order
    lp_map: dict[int, tuple[int, int, int, str]] = {}
    raw_lp = card.get('line_predictions') or {}
    if isinstance(raw_lp, dict):
        for k_c, val in raw_lp.items():
            try:
                ci = int(k_c)
                if isinstance(val, dict):
                    lp_map[ci] = (int(val.get('line_no') or 0), int(val.get('pos') or 0), int(val.get('line_size') or 1), str(val.get('role') or ''))
                elif isinstance(val, (list, tuple)) and len(val) >= 4:
                    lp_map[ci] = (int(val[0] or 0), int(val[1] or 0), int(val[2] or 1), str(val[3] or ''))
            except Exception:
                continue
    elif isinstance(raw_lp, list):
        for row_lp in raw_lp:
            if isinstance(row_lp, (list, tuple)) and len(row_lp) >= 9:
                try:
                    lp_map[int(row_lp[7])] = (int(row_lp[4] or 0), int(row_lp[5] or 0), int(row_lp[6] or 1), str(row_lp[8] or '').strip())
                except Exception:
                    continue
    if not lp_map and line_groups:
        for li, grp in enumerate(line_groups, start=1):
            for pi, ci in enumerate(grp, start=1):
                lp_map[int(ci)] = (li, pi, len(grp), '')

    max_lno = max((v[0] for v in lp_map.values() if v[0] > 0), default=0)
    lead_role_by_lno: dict[int, str] = {}
    front_line_size = 0
    race_n_senko_roles = 0
    for c in cars:
        lno, lpos, lsize, role = lp_map.get(c, (0, 0, 1, ''))
        if lpos == 1 and lno > 0:
            lead_role_by_lno[lno] = role
            if lno == 1:
                front_line_size = lsize
        if role in ('先行', '押え先', 'カマシ'):
            race_n_senko_roles += 1

    fmark_raw: dict[int, str] = {}
    raw_fm = card.get('forecast_marks') or {}
    if isinstance(raw_fm, dict):
        for k_c, v_m in raw_fm.items():
            try:
                fmark_raw[int(k_c)] = str(v_m or '').strip()
            except Exception:
                continue
    for c in cars:
        if c not in fmark_raw:
            fmark_raw[c] = str((rider_by_car.get(c) or {}).get('forecast_mark') or '').strip()
    fmarks = {c: FORECAST_MARK_SCORE.get(fmark_raw.get(c, ''), 0.0) for c in cars}
    max_fmark = max(fmarks.values()) if fmarks else 0.0

    for i, c in enumerate(cars):
        lno, lpos, lsize, role = lp_map.get(c, (0, 0, 1, ''))
        line_no_norm = (lno - 1.0) / max(1.0, max_lno - 1.0) if (lno > 0 and max_lno >= 2) else 0.5
        is_front = float(lno == 1 and max_lno >= 2)
        is_rear = float(lno == max_lno and max_lno >= 2)
        is_mid = float(1 < lno < max_lno)
        lead_role = lead_role_by_lno.get(lno, '')
        fm = fmarks[c]
        rows[i].extend([
            line_no_norm, is_front, is_mid, is_rear,
            float(is_front > 0.5 and lpos == 1), float(is_front > 0.5 and lpos == 2),
            float(is_rear > 0.5 and lpos == 1),
            float(role == '先行'), float(role == '押え先'), float(role == '自在'),
            float(role in ('カマシ', 'まくり')), float(role in ('競り', 'イン待')), float(role == '追上'),
            float(lead_role in ('先行', '押え先', 'カマシ')),
            float(race_n_senko_roles), float(front_line_size),
            fm, float(fmark_raw.get(c, '') == '◎'), fm - max_fmark,
        ])

    X = np.array(rows, dtype=np.float32)
    n_expected = v50_bundle.stage1.num_feature()
    if X.shape[1] > n_expected:
        X = X[:, :n_expected]
    q1_arr = v50_bundle.stage1.predict(X)
    q2_arr = v50_bundle.stage2.predict(X)
    q3_arr = v50_bundle.stage3.predict(X)

    p1_d = {c: float(q1_arr[i]) for i, c in enumerate(cars)}
    p2_d = {c: float(q2_arr[i]) for i, c in enumerate(cars)}
    p3_d = {c: float(q3_arr[i]) for i, c in enumerate(cars)}

    s1 = fsum(p1_d.values()) or 1.0
    s2 = fsum(p2_d.values()) or 2.0
    s3 = fsum(p3_d.values()) or 3.0

    r1 = {c: (p1_d[c] / s1) / max(1e-4, p1[c]) for c in cars}
    r2 = {c: (2.0 * p2_d[c] / s2) / max(1e-4, p1[c] + p2[c]) for c in cars}
    r3 = {c: (3.0 * p3_d[c] / s3) / max(1e-4, p1[c] + p2[c] + p3[c]) for c in cars}

    out: dict[tuple[int, int, int], float] = {}
    for (a, b, c), p in base_tri.items():
        mult = (
            (max(0.2, min(4.0, r1.get(a, 1.0))) ** alpha)
            * (max(0.2, min(4.0, r2.get(b, 1.0))) ** (alpha * 0.6))
            * (max(0.2, min(4.0, r3.get(c, 1.0))) ** (alpha * 0.4))
        )
        out[(a, b, c)] = p * mult
    st = fsum(out.values()) or 1.0
    return {k: v / st for k, v in out.items()}


def extract_comment_intent_tags(
    comments_by_car: dict[int, str] | None,
    line_predictions: list[tuple[Any, ...]] | None = None,
) -> list[str]:
    """Build concise, structured tactical intent tags from rider comments & Shukai start-order."""
    tags: list[str] = []
    if line_predictions:
        front_cars = []
        front_role = ''
        for row in line_predictions:
            if isinstance(row, (list, tuple)) and len(row) >= 9 and int(row[4] or 0) == 1:
                front_cars.append((int(row[5] or 0), int(row[7]), str(row[8] or '')))
        front_cars.sort()
        if front_cars:
            f_str = '-'.join(str(c) for _, c, _ in front_cars)
            front_role = front_cars[0][2]
            role_txt = f'({front_role})' if front_role else ''
            tags.append(f'🚦初手前受け {f_str}{role_txt}')

    if not comments_by_car:
        return tags[:4]

    senko_cars, seri_cars, hot_cars, cold_cars, gear_cars = [], [], [], [], []
    for car, raw_txt in sorted(comments_by_car.items()):
        txt = str(raw_txt or '').strip()
        if not txt:
            continue
        if any(k in txt for k in ('先行', '積極的', '主導権', '逃げる', '突っ張', '出し切る', '駆ける')):
            senko_cars.append(car)
        if any(k in txt for k in ('粘', '競', 'イン', '番手勝負', '飛び付', '分断')):
            seri_cars.append(car)
        if any(k in txt for k in ('絶好調', '脚は良', '感じは良', '軽', '悪くない', '仕上が', '手応え', '余裕')):
            hot_cars.append(car)
        if any(k in txt for k in ('重い', '重た', '疲れ', '不調', '良くない', '病み上', '落車', '痛み', 'セッティング出')):
            cold_cars.append(car)
        if any(k in txt for k in ('新車', 'フレーム', 'セッティング', 'ギア', 'サドル', 'ハンドル')):
            gear_cars.append(car)

    if len(senko_cars) >= 2:
        tags.append(f'🔥先行意欲{len(senko_cars)}車(' + ','.join(f'{c}番' for c in senko_cars[:3]) + ')')
    elif len(senko_cars) == 1:
        tags.append(f'🚀先行宣言 {senko_cars[0]}番')
    if seri_cars:
        tags.append('⚔️粘り/分断宣言 ' + ','.join(f'{c}番' for c in seri_cars[:2]))
    if hot_cars:
        tags.append('💪好気配 ' + ','.join(f'{c}番' for c in hot_cars[:2]))
    if cold_cars:
        tags.append('⚠️重め/不安 ' + ','.join(f'{c}番' for c in cold_cars[:2]))
    elif gear_cars:
        tags.append('🔧セッティング変更 ' + ','.join(f'{c}番' for c in gear_cars[:2]))
    return tags[:4]


def record_odds_timeseries_snapshot(
    history: list[dict[str, Any]] | None,
    *,
    hm: str,
    mins_to_cutoff: int | None,
    odds_2t: dict[str, float] | None,
    odds_3t: dict[str, float] | None,
    max_points: int = 12,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Append compact time-series odds snapshot (30m->15m->5m->cutoff) and detect late smart-money drops."""
    hist = [dict(x) for x in (history or []) if isinstance(x, dict)]
    o2 = {k: round(float(v), 1) for k, v in sorted((odds_2t or {}).items(), key=lambda kv: float(kv[1]))[:16] if v and float(v) > 0}
    o3 = {k: round(float(v), 1) for k, v in sorted((odds_3t or {}).items(), key=lambda kv: float(kv[1]))[:20] if v and float(v) > 0}
    if not o2 and not o3:
        return hist, []

    # Compare against earliest recorded baseline (captures 15-30m cumulative smart-money drift)
    alerts: list[dict[str, Any]] = []
    if hist:
        base = hist[0]
        alerts = track_live_odds_drops(
            base.get('2t'), o2,
            base.get('3t'), o3,
            min_drop_ratio=1.35,
        )

    if not hist or hist[-1].get('hm') != hm:
        hist.append({'hm': hm, 'm': mins_to_cutoff, '2t': o2, '3t': o3})
        if len(hist) > max_points:
            # Keep earliest baseline + latest (max_points - 1) snapshots
            hist = [hist[0]] + hist[-(max_points - 1):]
    return hist, alerts


def compute_unified_bet_router(
    fusion_plan: dict[str, Any] | None,
    *,
    tier: str = 'B',
    verdict_code: str = 'NORMAL',
    odds_drop_alerts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Unified Meta-AI Router selecting ONE optimal bet type or KEN per race.

    Validated on 4,060R strictly OOS pre-race odds + 50,737R OOS:
      - Selected plays (14.7% of races): 53.2% hit rate / 83.1% ROI (2車単4点超厳選: 60.2% / 85.3-88.0%)
    """
    fp = fusion_plan or {}
    drop_note = f'（📉急落検知: {odds_drop_alerts[0]["label"]}）' if odds_drop_alerts else ''
    if verdict_code == 'KEN':
        return {
            'action': 'KEN',
            'is_play': False,
            'badge': '🚫 最適一手: 見送り（ケン）推奨',
            'reason': f'サイコロ波乱判定のため見送り推奨{drop_note}',
        }
    if not fp.get('available'):
        if tier == 'SS':
            return {
                'action': 'SS_SQUEEZE',
                'is_play': True,
                'badge': '💎 最適一手: 3連単 2〜3点厚張り（SS）',
                'reason': 'SS帯は6点だと72%トリガミ → 2〜3点厚張り（検証回収85.5%）',
            }
        return {
            'action': 'PENDING',
            'is_play': False,
            'badge': '⏳ 直前オッズ待ち',
            'reason': 'オッズ反映後に最適券種（2車単4点 / 3連単 / 見送り）を自動判定します',
        }

    ev_tri = float(fp.get('basket_ev_pct') or 0.0)
    e4 = fp.get('exa4') or {}
    ev_exa = float(e4.get('ai_ev_pct') or 0.0) if e4.get('available') else 0.0

    if e4.get('available') and ev_exa >= 115.0:
        return {
            'action': 'EXA4_STRONG',
            'is_play': True,
            'badge': '💎 最適一手: 2車単4点 超厳選',
            'reason': f'AI期待値{ev_exa:.0f}%（4,060R検証: 的中60.2%・回収85〜88%）{drop_note}',
        }
    if tier in ('A', 'B', 'UPSET') and ev_tri >= 120.0:
        return {
            'action': 'TRI6_EDGE',
            'is_play': True,
            'badge': '🎯 最適一手: 3連単6点 中穴歪み勝負',
            'reason': f'S以下で市場の歪み大（融合EV {ev_tri:.0f}%・検証回収95〜103%ゾーン）{drop_note}',
        }
    if tier == 'SS':
        k_ss = int(fp.get('k') or 3)
        return {
            'action': 'SS_SQUEEZE',
            'is_play': True,
            'badge': f'💎 最適一手: 3連単{k_ss}点 厚張り（SSトリガミ防止）',
            'reason': f'SS帯トリガミ防止モード（50k検証回収85.5%・トリガミ13〜18%）{drop_note}',
        }
    if e4.get('available') and ev_exa >= 105.0:
        return {
            'action': 'EXA4_OK',
            'is_play': True,
            'badge': '🔥 最適一手: 2車単4点 勝負OK',
            'reason': f'2車単AI期待値{ev_exa:.0f}%（検証的中54〜56%・回収84〜87%）{drop_note}',
        }
    if tier in ('A', 'B', 'UPSET') and ev_tri >= 90.0:
        return {
            'action': 'TRI6_EDGE',
            'is_play': True,
            'badge': '⚡ 最適一手: 3連単6点 融合Kelly（S以下中穴）',
            'reason': f'S以下×融合EV {ev_tri:.0f}%（中穴狙い可）{drop_note}',
        }
    if tier == 'S':
        k_s = int(fp.get('k') or 4)
        return {
            'action': 'TRI_FUSION',
            'is_play': True,
            'badge': f'⚡ 最適一手: 3連単{k_s}点 融合Kelly（S帯）',
            'reason': f'S帯堅実ゾーン（融合EV {ev_tri:.0f}%・トリガミ抑制）{drop_note}',
        }
    return {
        'action': 'KEN',
        'is_play': False,
        'badge': '🚫 最適一手: 見送り（ケン）推奨',
        'reason': f'S以下で期待値不足（3連単EV {ev_tri:.0f}% / 2車単EV {ev_exa:.0f}%）→ 勝負レース待ち推奨{drop_note}',
    }




