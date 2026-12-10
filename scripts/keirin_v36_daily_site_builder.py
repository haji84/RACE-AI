"""Daily Keirin v3.9 mobile prediction, upset radar & per-race result reconciliation site builder.

100% standalone (zero external CDN, Safari/iPhone ready), 100% odds-independent prediction model:
  - Scores ALL races of the day (7-car, 9-car, Girls, contested '競り', model-disagreed races)
  - Classifies every race into 5 reliability tiers: SS / S / A / B / UPSET (波乱警戒)
  - Computes 100% odds-independent upset score, tactical upset reasons, dark-horse riders & upset picks
  - Freezes pre-race predictions via ``--prev-json`` and automatically reconciles official payouts
    as each race finishes (exact 6pt merihari P&L, 10pt/12pt/exacta-4pt hits, upset verification)
  - Emits:
      - ``index.html``: 4-tab mobile-first Japanese web app (勝負 / 全レース / 荒れ予想 / 結果・収支)
      - ``today_v36.json``: Full structured daily ledger (backward-compatible ``top5_ss_picks`` + ``all_races`` + ``upset_races`` + ``results_summary``)
      - ``history_summary.json``: Rolling 30-day daily performance summary
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
from math import fsum
from pathlib import Path
import re
from typing import Any

from bs4 import BeautifulSoup
import lightgbm as lgb

from race_ai import keirin_ev_allocator as ev_alloc
from race_ai import keirin_learned_order_v2 as learned_v2
from race_ai import keirin_learned_order_v3 as learned_v3
from race_ai import keirin_stacking_ensemble as stacking
from scripts import keirin_historical_backfill as bf
from scripts import keirin_learned_order_v2_study as v2_study
from scripts import keirin_learned_order_v3_study as v3s

JST = timezone(timedelta(hours=9))
STYLE_MAP = {'逃': 'NIGE', '両': 'ALLROUND', '追': 'MARK', '捲': 'MAKURI', '差': 'SASHI'}
MARK_RANK = {'◎': 1, '○': 2, '▲': 3, '△': 4, '×': 5, '注': 6}
WEEKDAYS_JA = ('月', '火', '水', '木', '金', '土', '日')

TIER_ORDER = ('SS', 'S', 'A', 'B', 'UPSET')
TIER_LABELS = {
    'SS': '👑 超厳選SS',
    'S': '🔥 主力S',
    'A': '⭐ 準勝負A',
    'B': '📌 参考B',
    'UPSET': '💥 波乱警戒',
}

MONTHLY_VERIFIED = [
    {'ym': '2025年10月', 'ss': 69, 't6': 79.7, 't10': 87.0, 't12': 88.4, 'e4': 94.2},
    {'ym': '2025年11月', 'ss': 61, 't6': 83.6, 't10': 90.2, 't12': 93.4, 'e4': 91.8},
    {'ym': '2025年12月', 'ss': 67, 't6': 67.2, 't10': 82.1, 't12': 92.5, 'e4': 86.6},
    {'ym': '2026年03月', 'ss': 68, 't6': 75.0, 't10': 82.3, 't12': 85.3, 'e4': 91.2},
    {'ym': '2026年04月', 'ss': 70, 't6': 82.9, 't10': 87.1, 't12': 91.4, 'e4': 95.7},
    {'ym': '2026年05月', 'ss': 69, 't6': 72.5, 't10': 78.3, 't12': 84.1, 'e4': 89.9},
    {'ym': '2026年06月', 'ss': 68, 't6': 76.5, 't10': 83.8, 't12': 85.3, 'e4': 86.8},
    {'ym': '2026年07月', 'ss': 72, 't6': 77.8, 't10': 81.9, 't12': 86.1, 'e4': 93.1},
    {'ym': '2026年08月', 'ss': 70, 't6': 67.1, 't10': 81.4, 't12': 82.9, 'e4': 87.1},
    {'ym': '2026年09月', 'ss': 66, 't6': 69.7, 't10': 80.3, 't12': 81.8, 'e4': 93.9},
    {'ym': '2026年10月', 'ss': 56, 't6': 73.2, 't10': 82.1, 't12': 87.5, 'e4': 94.6},
    {'ym': '2026年11月', 'ss': 49, 't6': 71.4, 't10': 87.8, 't12': 91.8, 'e4': 93.9},
]


def _format_day_ja(now_jst: datetime) -> str:
    wd = WEEKDAYS_JA[now_jst.weekday()]
    return f'{now_jst.year}年{now_jst.month}月{now_jst.day}日（{wd}）'


def _load_pretrained_v3(model_path: Path, manifest_path: Path) -> tuple[lgb.Booster, float, dict[str, Any]]:
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    expected_sha = manifest.get('booster_sha256')
    actual_sha = hashlib.sha256(model_path.read_bytes()).hexdigest()
    if expected_sha and actual_sha != expected_sha:
        raise ValueError(f'PRETRAINED_V3_SHA_MISMATCH: expected {expected_sha}, got {actual_sha}')
    if list(manifest.get('features', [])) != list(learned_v3.FEATURES):
        raise ValueError('PRETRAINED_V3_FEATURE_MISMATCH')
    booster = lgb.Booster(model_file=str(model_path))
    temp = float(manifest['temperature'])
    return booster, temp, manifest


def extract_settlement(parsed: dict[str, Any], now_jst: datetime) -> dict[str, Any] | None:
    """Extract official trifecta/exacta results & payouts from parsed kdreams page.

    Works immediately after payout posting even before ``result_table`` finishes populating.
    """
    payouts = parsed.get('payouts') or []
    results = parsed.get('results') or []

    tri_items: list[dict[str, Any]] = []
    exa_items: list[dict[str, Any]] = []
    for p in payouts:
        if len(p) < 8:
            continue
        btype, combo, pay, pop = p[4], str(p[5]).strip(), p[6], p[7]
        if btype == '3連単' and combo:
            tri_items.append({'combo': combo, 'payout': int(pay), 'popularity': pop})
        elif btype == '2車単' and combo:
            exa_items.append({'combo': combo, 'payout': int(pay), 'popularity': pop})

    # Fallback to finishing ranks if result_table exists before refund_table
    if not tri_items and results:
        ranked = sorted(
            [(int(r[5]), int(r[4])) for r in results if r[5] is not None and int(r[5]) in (1, 2, 3)],
            key=lambda x: x[0],
        )
        cars_by_rank = {rk: car for rk, car in ranked}
        if 1 in cars_by_rank and 2 in cars_by_rank and 3 in cars_by_rank:
            tri_items.append({
                'combo': f'{cars_by_rank[1]}-{cars_by_rank[2]}-{cars_by_rank[3]}',
                'payout': None,
                'popularity': None,
            })
            if not exa_items:
                exa_items.append({
                    'combo': f'{cars_by_rank[1]}-{cars_by_rank[2]}',
                    'payout': None,
                    'popularity': None,
                })

    if not tri_items and not exa_items:
        return None

    primary_tri = tri_items[0] if tri_items else {'combo': '', 'payout': None, 'popularity': None}
    primary_exa = exa_items[0] if exa_items else {'combo': '', 'payout': None, 'popularity': None}
    return {
        'settled_at_jst': now_jst.strftime('%Y-%m-%d %H:%M JST'),
        'settled_hm': now_jst.strftime('%H:%M'),
        'tri_combo': primary_tri['combo'],
        'tri_payout': primary_tri['payout'],
        'tri_popularity': primary_tri['popularity'],
        'tri_all': tri_items,
        'exa_combo': primary_exa['combo'],
        'exa_payout': primary_exa['payout'],
        'exa_popularity': primary_exa['popularity'],
        'exa_all': exa_items,
    }


def reconcile_race_settlement(race: dict[str, Any], raw_settlement: dict[str, Any]) -> dict[str, Any]:
    """Reconcile a race's prediction against official results & payouts."""
    tri_all = raw_settlement.get('tri_all') or (
        [{'combo': raw_settlement.get('tri_combo', ''), 'payout': raw_settlement.get('tri_payout')}]
        if raw_settlement.get('tri_combo')
        else []
    )
    exa_all = raw_settlement.get('exa_all') or (
        [{'combo': raw_settlement.get('exa_combo', ''), 'payout': raw_settlement.get('exa_payout')}]
        if raw_settlement.get('exa_combo')
        else []
    )
    tri_pay_map = {it['combo']: it.get('payout') for it in tri_all if it.get('combo')}
    exa_pay_map = {it['combo']: it.get('payout') for it in exa_all if it.get('combo')}

    tri_top12 = race.get('trifecta_top12') or []
    exa_top4 = race.get('exacta_top4') or []
    upset_picks = race.get('upset_picks') or []

    c6 = [x['combo'] for x in tri_top12[:6]]
    c10 = [x['combo'] for x in tri_top12[:10]]
    c12 = [x['combo'] for x in tri_top12[:12]]
    e4 = [x['combo'] for x in exa_top4[:4]]
    u6 = [x['combo'] for x in upset_picks[:6]]

    hit_6 = any(c in tri_pay_map for c in c6)
    hit_10 = any(c in tri_pay_map for c in c10)
    hit_12 = any(c in tri_pay_map for c in c12)
    hit_exa4 = any(c in exa_pay_map for c in e4)
    hit_upset = any(c in tri_pay_map for c in u6)

    hit_rank = None
    for idx, x in enumerate(tri_top12, start=1):
        if x['combo'] in tri_pay_map:
            hit_rank = idx
            break

    merihari6_stake = sum(int(x.get('stake_6pt_1000yen', 0)) for x in tri_top12[:6]) or 1000
    merihari6_return: int | None = 0
    has_tri_payout = any(v is not None for v in tri_pay_map.values())
    if has_tri_payout:
        ret = 0
        for x in tri_top12[:6]:
            pay = tri_pay_map.get(x['combo'])
            if pay is not None:
                stake = int(x.get('stake_6pt_1000yen', 0))
                ret += (stake * int(pay)) // 100
        merihari6_return = ret
        merihari6_profit: int | None = ret - merihari6_stake
    else:
        merihari6_return = None
        merihari6_profit = None

    tri_payout_max = max((int(v) for v in tri_pay_map.values() if v is not None), default=None)
    is_big_upset = bool(tri_payout_max is not None and tri_payout_max >= 10000)
    is_mid_upset = bool(tri_payout_max is not None and tri_payout_max >= 3000)

    if hit_6:
        badge = '🎯 6点的中'
        status_kind = 'hit6'
    elif hit_10:
        badge = '✅ 10点的中'
        status_kind = 'hit10'
    elif hit_12:
        badge = '✅ 12点的中'
        status_kind = 'hit12'
    elif hit_upset:
        badge = '💥 穴狙い的中'
        status_kind = 'hit_upset'
    elif hit_exa4:
        badge = '🎯 2車単的中'
        status_kind = 'hit_exa'
    else:
        badge = '❌ 不的中'
        status_kind = 'miss'

    return {
        **raw_settlement,
        'hit_6': hit_6,
        'hit_10': hit_10,
        'hit_12': hit_12,
        'hit_exa4': hit_exa4,
        'hit_upset': hit_upset,
        'hit_rank': hit_rank,
        'merihari6_stake': merihari6_stake,
        'merihari6_return': merihari6_return,
        'merihari6_profit': merihari6_profit,
        'is_big_upset': is_big_upset,
        'is_mid_upset': is_mid_upset,
        'result_badge': badge,
        'status_kind': status_kind,
    }


def compute_upset_profile(
    card: dict[str, Any],
    tri_ranked: list[tuple[tuple[int, int, int], float]],
    *,
    models_agreed: bool,
    bante_type: str,
    car_to_name: dict[int, str],
) -> dict[str, Any]:
    """Compute 100% odds-independent upset score, tactical reasons, dark horses & upset picks."""
    riders = card.get('riders') or []
    line_groups = card.get('line_groups') or []
    is_girls = card.get('competition') == 'GIRLS'
    line_contested = bool(card.get('line_contested'))
    field_size = len(riders)

    top6_prob = fsum(p for _, p in tri_ranked[:6])

    # Line structure counts
    multi_lines = [g for g in line_groups if len(g) >= 2]
    solo_cars = {g[0] for g in line_groups if len(g) == 1}
    car_line_idx: dict[int, int] = {}
    car_line_pos: dict[int, int] = {}
    for li, grp in enumerate(line_groups):
        for pos, c in enumerate(grp):
            car_line_idx[c] = li
            car_line_pos[c] = pos

    score = 0.0
    reasons: list[str] = []

    # 1. Concentration / entropy (0..58 pts)
    conc_pts = min(58.0, max(0.0, (0.44 - top6_prob) / 0.32 * 58.0))
    score += conc_pts
    if top6_prob < 0.20:
        reasons.append(f'本命不在の大混戦（上位6点計 {top6_prob * 100:.1f}%）')
    elif top6_prob < 0.30:
        reasons.append(f'力関係拮抗の混戦（上位6点計 {top6_prob * 100:.1f}%）')

    # 2. Contested '競り' (+28 pts)
    if line_contested:
        score += 28.0
        reasons.append('番手競り発生（共倒れ・別線強襲リスク大）')

    # 3. Model disagreement (+15 pts)
    if not models_agreed:
        score += 15.0
        reasons.append('AI 2モデルで1着見解が分裂（展開分岐）')

    # 4. Multi-line pace battle (non-girls)
    if not is_girls:
        if len(multi_lines) >= 4:
            score += 14.0
            reasons.append(f'細切れ{len(multi_lines)}分戦（先行もがき合い警戒）')
        elif len(multi_lines) == 3:
            score += 8.0
            reasons.append('3分戦の踏み合い構図')
        if len(solo_cars) >= 2:
            score += 6.0
            reasons.append(f'単騎勢{len(solo_cars)}名の位置取り乱戦')

    # 5. 9-car race (+10 pts)
    if field_size >= 8:
        score += 10.0
        reasons.append(f'{field_size}車立て（別線・中団捲り波乱域）')

    # 6. Follower sink risk (+6 pts)
    if bante_type == 'risk':
        score += 6.0
        reasons.append('軸ライン番手が共倒れ傾向（スジ違い警戒）')

    upset_score = int(round(min(100.0, max(0.0, score))))
    if upset_score >= 68:
        upset_level = '大荒れ警戒'
    elif upset_score >= 52:
        upset_level = '波乱含み'
    elif upset_score >= 38:
        upset_level = 'やや波乱'
    else:
        upset_level = '堅実寄り'

    if not reasons:
        reasons.append('軸の優位性が高く波乱要素少なめ')

    # Marginal win / top3 probabilities per car
    win_prob: dict[int, float] = {}
    top3_prob: dict[int, float] = {}
    for (c1, c2, c3), p in tri_ranked:
        win_prob[c1] = win_prob.get(c1, 0.0) + p
        top3_prob[c1] = top3_prob.get(c1, 0.0) + p
        top3_prob[c2] = top3_prob.get(c2, 0.0) + p
        top3_prob[c3] = top3_prob.get(c3, 0.0) + p

    # Rank riders by competition points (fallback: win_prob)
    by_pts = sorted(
        riders,
        key=lambda r: (-(float(r['points']) if r.get('points') is not None else -1.0), r['car']),
    )
    pts_rank = {int(r['car']): idx for idx, r in enumerate(by_pts, start=1)}
    chalk_car = int(by_pts[0]['car']) if by_pts else (tri_ranked[0][0][0] if tri_ranked else 1)

    # Dark-horse candidates: ranked 3rd+ in points yet high AI win/top3 probability
    dark_candidates: list[tuple[float, dict[str, Any]]] = []
    for r in riders:
        car = int(r['car'])
        prk = pts_rank.get(car, 1)
        wp = win_prob.get(car, 0.0)
        t3p = top3_prob.get(car, 0.0)
        if prk < 3:
            continue
        if wp < 0.05 and t3p < 0.24:
            continue
        pos = car_line_pos.get(car)
        if not is_girls and car in solo_cars:
            tag = '単騎一発警戒'
        elif not is_girls and pos is not None and pos >= 2:
            tag = '3番手突き抜け候補'
        elif not is_girls and pos == 1:
            tag = '番手差し・切替警戒'
        elif not is_girls and pos == 0:
            tag = '別線先行・捲り強襲'
        else:
            tag = '伏兵浮上（近況・相性◎）'
        score_dh = wp * 2.2 + t3p * 0.6 + (prk - 2) * 0.02
        dark_candidates.append((
            score_dh,
            {
                'car': car,
                'name': car_to_name.get(car, ''),
                'pts_rank': prk,
                'win_prob': round(wp, 4),
                'top3_prob': round(t3p, 4),
                'tag': tag,
            },
        ))
    dark_candidates.sort(key=lambda x: -x[0])
    dark_horses = [x[1] for x in dark_candidates[:3]]

    # Upset / non-chalk trifecta picks (6 genuinely non-chalk upset patterns, strictly excluding chalk top-3 & main-line 1-2 suji)
    v3_top1_car = tri_ranked[0][0][0] if tri_ranked else chalk_car
    main_lines = {
        li for c in (v3_top1_car, chalk_car)
        if (li := car_line_idx.get(c, -1)) >= 0 and c not in solo_cars
    }
    chalk_top3 = {t for t, _ in tri_ranked[:3]}
    top2_pts_cars = {int(r['car']) for r in by_pts[:2]}

    upset_scored: list[tuple[float, dict[str, Any]]] = []
    for idx, (t, p) in enumerate(tri_ranked[:80]):
        c1, c2, c3 = t
        l1 = car_line_idx.get(c1, -1)
        l2 = car_line_idx.get(c2, -2)
        p1 = car_line_pos.get(c1, 0)
        p2 = car_line_pos.get(c2, 0)
        same_line_12 = (not is_girls) and (l1 == l2) and (l1 >= 0) and (c1 not in solo_cars)

        # Strictly exclude chalk top-3 AND main-line front-two suji (1-2 / 2-1 of favorite line)
        if t in chalk_top3:
            continue
        is_main_line_suji = same_line_12 and (l1 in main_lines) and (p1 <= 1) and (p2 <= 1)
        if is_main_line_suji:
            continue

        is_cross_line = (not is_girls) and (not same_line_12)
        is_rival_line_sweep = (not is_girls) and same_line_12 and (l1 not in main_lines)
        is_third_break = (not is_girls) and (p1 >= 2 or (same_line_12 and p2 >= 2))
        is_solo_attack = (not is_girls) and (c1 in solo_cars or c2 in solo_cars)
        is_girls_upset = is_girls and (
            (c1 not in top2_pts_cars and c1 != v3_top1_car)
            or (c2 not in top2_pts_cars and idx >= 4)
        )

        if not (is_cross_line or is_rival_line_sweep or is_third_break or is_solo_attack or is_girls_upset):
            continue

        # Assign authentic Japanese tactical upset tag + structural multiplier (100% odds-independent)
        if is_solo_attack:
            utag = '単騎強襲'
            boost = 1.25 if c1 in solo_cars else 1.15
        elif is_third_break:
            utag = '3番手突抜'
            boost = 1.25
        elif is_rival_line_sweep:
            utag = '別線ワンツー'
            boost = 1.22
        elif is_cross_line and c1 != v3_top1_car and c1 != chalk_car:
            utag = '別線スジ違'
            boost = 1.30
        elif is_cross_line:
            utag = 'スジ違い'
            boost = 1.12
        else:
            utag = '伏兵一発'
            boost = 1.15

        upset_scored.append((
            p * boost,
            {
                'combo': f'{c1}-{c2}-{c3}',
                'prob': round(p, 4),
                'tag': utag,
                '_pair': (c1, c2),
            },
        ))

    upset_scored.sort(key=lambda x: -x[0])
    upset_picks: list[dict[str, Any]] = []
    pair_counts: dict[tuple[int, int], int] = {}
    for _, item in upset_scored:
        pair = item['_pair']
        if pair_counts.get(pair, 0) >= 2:
            continue
        pair_counts[pair] = pair_counts.get(pair, 0) + 1
        upset_picks.append({
            'combo': item['combo'],
            'prob': item['prob'],
            'tag': item['tag'],
        })
        if len(upset_picks) >= 6:
            break

    return {
        'upset_algo_v': 2,
        'upset_score': upset_score,
        'upset_level': upset_level,
        'upset_reasons': reasons[:4],
        'upset_dark_horses': dark_horses,
        'upset_picks': upset_picks,
    }


def assign_reliability_tiers(races: list[dict[str, Any]]) -> None:
    """Assign 5 reliability tiers (SS / S / A / B / UPSET) and rank orders in-place."""
    solid_candidates = [
        r for r in races
        if r.get('field_size', 9) <= 7
        and not r.get('line_contested')
        and r.get('line_groups') is not None
        and r.get('models_agreed')
        and int(r.get('upset_score', 0)) < 52
    ]
    solid_candidates.sort(key=lambda x: (-float(x.get('top8_prob', 0.0)), x.get('cutoff_jst') or '99:99'))
    solid_rank_map = {r['race_id']: idx for idx, r in enumerate(solid_candidates, start=1)}

    for r in races:
        rid = r['race_id']
        t8 = float(r.get('top8_prob', 0.0))
        us = int(r.get('upset_score', 0))
        contested = bool(r.get('line_contested'))
        s_idx = solid_rank_map.get(rid)

        if s_idx is not None and t8 >= 0.75:
            tier = 'SS'
        elif s_idx is not None and t8 >= 0.55:
            tier = 'S'
        elif contested or us >= 52:
            tier = 'UPSET'
        elif (not contested) and t8 >= 0.36:
            tier = 'A'
        else:
            tier = 'B'

        r['rank_tier'] = tier
        r['rank_badge'] = TIER_LABELS[tier]
        r['solid_rank_order'] = s_idx if s_idx is not None else 999

    # Assign overall display order (by tier priority then top8_prob) and upset rank order
    tier_prio = {t: i for i, t in enumerate(TIER_ORDER)}
    by_conf = sorted(races, key=lambda x: (tier_prio.get(x['rank_tier'], 9), -float(x.get('top8_prob', 0.0)), x.get('cutoff_jst') or '99:99'))
    for i, r in enumerate(by_conf, start=1):
        r['confidence_order'] = i

    by_upset = sorted(races, key=lambda x: (-int(x.get('upset_score', 0)), float(x.get('top6_prob', 1.0)), x.get('cutoff_jst') or '99:99'))
    for i, r in enumerate(by_upset, start=1):
        r['upset_order'] = i


def summarize_results(all_races: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute real-time settled results & ROI breakdown overall and per reliability tier."""
    def _bucket(items: list[dict[str, Any]]) -> dict[str, Any]:
        settled = [r for r in items if r.get('settlement')]
        n = len(settled)
        hit6 = sum(1 for r in settled if r['settlement'].get('hit_6'))
        hit10 = sum(1 for r in settled if r['settlement'].get('hit_10'))
        hit12 = sum(1 for r in settled if r['settlement'].get('hit_12'))
        hit_e4 = sum(1 for r in settled if r['settlement'].get('hit_exa4'))
        hit_up = sum(1 for r in settled if r['settlement'].get('hit_upset'))
        big_up = sum(1 for r in settled if r['settlement'].get('is_big_upset'))
        mid_up = sum(1 for r in settled if r['settlement'].get('is_mid_upset'))

        priced = [r for r in settled if r['settlement'].get('merihari6_return') is not None]
        stake = sum(int(r['settlement'].get('merihari6_stake', 1000)) for r in priced)
        ret = sum(int(r['settlement'].get('merihari6_return', 0)) for r in priced)
        roi = round((ret / stake * 100.0), 1) if stake > 0 else 0.0
        return {
            'total': len(items),
            'settled': n,
            'upcoming': len(items) - n,
            'hit6': hit6,
            'hit10': hit10,
            'hit12': hit12,
            'hit_exa4': hit_e4,
            'hit_upset': hit_up,
            'hit6_pct': round(hit6 / n * 100.0, 1) if n else 0.0,
            'hit10_pct': round(hit10 / n * 100.0, 1) if n else 0.0,
            'hit12_pct': round(hit12 / n * 100.0, 1) if n else 0.0,
            'hit_exa4_pct': round(hit_e4 / n * 100.0, 1) if n else 0.0,
            'hit_upset_pct': round(hit_up / n * 100.0, 1) if n else 0.0,
            'big_upset_count': big_up,
            'mid_upset_count': mid_up,
            'mid_upset_pct': round(mid_up / n * 100.0, 1) if n else 0.0,
            'merihari6_stake': stake,
            'merihari6_return': ret,
            'merihari6_profit': ret - stake,
            'merihari6_roi_pct': roi,
        }

    by_tier = {
        t: _bucket([r for r in all_races if r.get('rank_tier') == t])
        for t in TIER_ORDER
    }
    ss_s = _bucket([r for r in all_races if r.get('rank_tier') in ('SS', 'S')])
    return {
        'overall': _bucket(all_races),
        'ss_s': ss_s,
        'by_tier': by_tier,
    }


def _load_prev_snapshots(prev_json_path: Path | None, today_ymd: str) -> dict[str, dict[str, Any]]:
    """Load frozen same-day race predictions from previous ``today_v36.json``."""
    if prev_json_path is None or not prev_json_path.exists():
        return {}
    try:
        prev = json.loads(prev_json_path.read_text(encoding='utf-8'))
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key in ('all_races', 'top5_ss_picks'):
        for item in prev.get(key) or []:
            rid = str(item.get('race_id') or '')
            if rid.startswith(today_ymd) and rid not in out:
                # Only treat as frozen pre-race snapshot if it has predictions
                if item.get('trifecta_top12'):
                    out[rid] = item
    return out


def _update_history_summary(
    history_path: Path | None,
    today_ymd: str,
    day_label_ja: str,
    results_summary: dict[str, Any],
) -> list[dict[str, Any]]:
    existing: list[dict[str, Any]] = []
    if history_path is not None and history_path.exists():
        try:
            loaded = json.loads(history_path.read_text(encoding='utf-8'))
            if isinstance(loaded, list):
                existing = loaded
            elif isinstance(loaded, dict) and isinstance(loaded.get('days'), list):
                existing = loaded['days']
        except Exception:
            existing = []

    ov = results_summary['overall']
    ss_s = results_summary['ss_s']
    ss = results_summary['by_tier']['SS']
    entry = {
        'date_ymd': today_ymd,
        'day_label_ja': day_label_ja,
        'settled': ov['settled'],
        'total': ov['total'],
        'overall_hit6_pct': ov['hit6_pct'],
        'overall_hit12_pct': ov['hit12_pct'],
        'overall_roi_pct': ov['merihari6_roi_pct'],
        'ss_s_settled': ss_s['settled'],
        'ss_s_hit6': ss_s['hit6'],
        'ss_s_hit12': ss_s['hit12'],
        'ss_s_hit_exa4': ss_s['hit_exa4'],
        'ss_s_roi_pct': ss_s['merihari6_roi_pct'],
        'ss_s_profit': ss_s['merihari6_profit'],
        'ss_settled': ss['settled'],
        'ss_hit6': ss['hit6'],
        'ss_hit12': ss['hit12'],
        'ss_roi_pct': ss['merihari6_roi_pct'],
    }
    by_day = {d['date_ymd']: d for d in existing if isinstance(d, dict) and d.get('date_ymd')}
    by_day[today_ymd] = entry
    return [by_day[k] for k in sorted(by_day.keys(), reverse=True)[:30]]


def build_live_payload(
    archive_paths: list[Path],
    *,
    threads: int = 4,
    cache_dir: Path | None = None,
    pretrained_model: Path | None = None,
    pretrained_manifest: Path | None = None,
    recent_db: Path | None = None,
    recent_days: int = 3,
    top_n: int = 10,
    prev_json_path: Path | None = None,
    history_json_path: Path | None = None,
) -> dict[str, Any]:
    now_jst = datetime.now(JST)
    today_ymd = now_jst.strftime('%Y%m%d')
    day_label_ja = _format_day_ja(now_jst)

    # Auto-backfill recent completed days (yesterday & current meeting Day 1..3) so RiderHistoryIndex is always fresh
    effective_archives = list(archive_paths)
    if recent_db is not None and recent_days > 0:
        end_dt = now_jst - timedelta(days=1)
        start_dt = now_jst - timedelta(days=recent_days)
        bf.backfill_range(
            db_path=recent_db,
            start_date=start_dt.strftime('%Y-%m-%d'),
            end_date=end_dt.strftime('%Y-%m-%d'),
            delay_sec=0.08,
        )
        if recent_db.exists():
            effective_archives.append(recent_db)

    prev_snapshots = _load_prev_snapshots(prev_json_path, today_ymd)

    # Discover all race URLs on today's kdreams racecard + preserve any URL from prev_snapshots
    html = bf._fetch_html('https://keirin.kdreams.jp/racecard/')
    soup = BeautifulSoup(html, 'html.parser')
    url_set = {
        (a['href'] if a['href'].startswith('http') else f"{bf.BASE_URL}{a['href']}").split('?')[0]
        for a in soup.find_all('a', href=True)
        if '/racedetail/' in a['href']
    }
    for snap in prev_snapshots.values():
        if snap.get('url'):
            url_set.add(str(snap['url']).split('?')[0])
    urls = sorted(url_set)

    # Already fully settled races with payouts from prev_snapshots do not need network re-fetching
    settled_by_url: dict[str, dict[str, Any]] = {}
    urls_to_fetch: list[str] = []
    for u in urls:
        matched = next(
            (s for s in prev_snapshots.values() if str(s.get('url', '')).split('?')[0] == u),
            None,
        )
        if (
            matched is not None
            and matched.get('settlement')
            and matched['settlement'].get('tri_payout') is not None
            and matched.get('upset_algo_v') == 2
        ):
            settled_by_url[u] = matched
        else:
            urls_to_fetch.append(u)

    def fetch_card(u: str):
        try:
            rhtml = bf._fetch_html(u)
            parsed = bf.parse_racedetail_html(rhtml, u, today_ymd)
            if not parsed or not parsed['entries']:
                return None
            rsoup = BeautifulSoup(rhtml, 'html.parser')
            cutoff_m = re.search(
                r'発走時間\s*(\d{1,2}:\d{2})|締切時間\s*(\d{1,2}:\d{2})|(\d{1,2}:\d{2})\s*発走',
                rhtml,
            )
            cutoff_str = next((g for g in cutoff_m.groups() if g), '') if cutoff_m else ''
            if not cutoff_str:
                tm = re.search(r'(\d{2}:\d{2})', rsoup.get_text(' ', strip=True))
                cutoff_str = tm.group(1) if tm else ''
            return (u, parsed, cutoff_str)
        except Exception:
            return None

    fetched = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for res in pool.map(fetch_card, urls_to_fetch):
            if res is not None:
                fetched.append(res)

    vg = learned_v2.load_venue_geometry()
    hidx = learned_v3.RiderHistoryIndex.build_from_archives(effective_archives)

    cache_model = (cache_dir / 'v39_cached_booster.txt') if cache_dir else None
    cache_meta = (cache_dir / 'v39_cached_meta.json') if cache_dir else None
    if pretrained_model and pretrained_manifest and pretrained_model.exists() and pretrained_manifest.exists():
        booster, temp, _ = _load_pretrained_v3(pretrained_model, pretrained_manifest)
    elif cache_model and cache_meta and cache_model.exists() and cache_meta.exists():
        booster = lgb.Booster(model_file=str(cache_model))
        temp = float(json.loads(cache_meta.read_text(encoding='utf-8'))['temperature'])
    else:
        _, tr_c = v2_study._cards_v1_v2(archive_paths, v2_study.TRAIN, venue_geometry=vg)
        _, ca_c = v2_study._cards_v1_v2(archive_paths, v2_study.CALIBRATE, venue_geometry=vg)
        tr_n = v3s._load_car_names(archive_paths, v2_study.TRAIN)
        ca_n = v3s._load_car_names(archive_paths, v2_study.CALIBRATE)
        tr_p = v2_study._settlements(archive_paths, v2_study.TRAIN)
        ca_p = v2_study._settlements(archive_paths, v2_study.CALIBRATE)
        tr_ctx = v3s._enrich_v3_contexts(tr_c, hidx, tr_n, vg)
        ca_ctx = v3s._enrich_v3_contexts(ca_c, hidx, ca_n, vg)
        tr_ex = list(v2_study._labels([tr_ctx[r] for r in sorted(tr_ctx)], tr_p))
        ca_ex = list(v2_study._labels([ca_ctx[r] for r in sorted(ca_ctx)], ca_p))
        booster, *_ = learned_v3.fit(tr_ex, threads=threads)
        cal = learned_v3.calibrate_temperature(booster, ca_ex, threads=threads)
        temp = float(cal['temperature'] if isinstance(cal, dict) else cal)
        if cache_model and cache_meta:
            cache_dir.mkdir(parents=True, exist_ok=True)
            booster.save_model(str(cache_model))
            cache_meta.write_text(json.dumps({'temperature': temp}), encoding='utf-8')

    dt_scorer = stacking.DtR1CardScorer.from_repository()
    as_of_utc = now_jst.astimezone(timezone.utc).isoformat()

    all_races_map: dict[str, dict[str, Any]] = {}
    for s in settled_by_url.values():
        all_races_map[s['race_id']] = s

    # Prepare cards for batched v3.9 prediction
    pending_items: list[dict[str, Any]] = []
    for u, parsed, cutoff_str in fetched:
        race_row = parsed['race']
        vcode = str(race_row[1]).zfill(2)
        vname = str(race_row[3] or '').replace(' レース詳細', '').strip()
        rno = int(race_row[4])
        race_type, grade, is_girls = str(race_row[6] or ''), str(race_row[7] or ''), bool(race_row[8])
        wind_speed = race_row[10]
        w_str = str(race_row[9] or '')
        is_rain = 1.0 if ('雨' in w_str or '雪' in w_str) else (0.0 if w_str else None)
        rid = f'{today_ymd}{vcode}{rno:02d}'

        raw_settlement = extract_settlement(parsed, now_jst)

        # If we already have a frozen pre-race snapshot for this race and it has now finished,
        # keep the frozen pre-race predictions and ONLY attach/update the settlement!
        frozen = prev_snapshots.get(rid)
        if frozen is not None and raw_settlement is not None and frozen.get('upset_algo_v') == 2:
            updated_race = dict(frozen)
            updated_race['settlement'] = reconcile_race_settlement(updated_race, raw_settlement)
            all_races_map[rid] = updated_race
            continue

        riders = []
        car_to_name = {}
        sb_map = parsed.get('rider_sb') or {}
        for e in parsed['entries']:
            car = int(e[4])
            car_to_name[car] = e[6]
            sb = sb_map.get(car) or {}
            riders.append({
                'car': car,
                'style': STYLE_MAP.get(e[12], None),
                'rider_class': e[11] or None,
                'mark_rank': MARK_RANK.get(e[18]),
                'points': e[14],
                'win_rate': e[15],
                'top2_rate': e[16],
                'top3_rate': e[17],
                'age': e[9],
                'gear': e[13],
                'h_count': None,
                'b_count': sb.get('b_count'),
            })
        cars_all = sorted(r['car'] for r in riders)
        line_groups, line_contested = learned_v3.parse_kdreams_line_predictions(
            parsed['line_predictions'], cars_all, is_girls=is_girls
        )

        comp = (
            'GIRLS' if is_girls
            else ('S_CLASS' if any((r['rider_class'] or '').startswith('S') for r in riders) else 'A1_A2')
        )
        card = {
            'race_id': rid,
            'riders': riders,
            'line_groups': line_groups,
            'line_contested': bool(line_contested),
            'competition': comp,
            'meeting_grade': grade or 'F1',
            'round_stage': race_type or 'PRELIMINARY',
        }
        v3_card = hidx.enrich_card(card, car_to_name=car_to_name, wind_speed=wind_speed, is_rain=is_rain)
        ctx = learned_v3.context(v3_card, venue_geometry=vg)
        pending_items.append({
            'u': u,
            'rid': rid,
            'vcode': vcode,
            'vname': vname,
            'rno': rno,
            'race_type': race_type,
            'grade': grade,
            'is_girls': is_girls,
            'cutoff_str': cutoff_str,
            'card': card,
            'ctx': ctx,
            'car_to_name': car_to_name,
            'line_groups': line_groups,
            'line_contested': bool(line_contested),
            'raw_settlement': raw_settlement,
            'frozen': frozen,
        })

    if pending_items:
        joints = list(learned_v3.predict(
            booster,
            [it['ctx'] for it in pending_items],
            temperature=temp,
            threads=threads,
        ))
        for it, joint in zip(pending_items, joints):
            rid = it['rid']
            card = it['card']
            car_to_name = it['car_to_name']
            line_groups = it['line_groups']
            line_contested = it['line_contested']

            tri_ranked = sorted(joint.trifectas().items(), key=lambda kv: (-kv[1], kv[0]))
            exa_ranked = sorted(joint.exactas().items(), key=lambda kv: (-kv[1], kv[0]))

            v3_top1 = tri_ranked[0][0][0]
            dt_out = dt_scorer.score_card(card, as_of=as_of_utc)
            dt_law = dt_out.get('dt_r1')
            dt_top1 = max(dt_law.items(), key=lambda kv: kv[1])[0][0] if dt_law else None
            agreed = (v3_top1 == dt_top1)

            bante_info = None
            bante_type = 'standard'
            if line_groups:
                for g in line_groups:
                    if g and g[0] == v3_top1 and len(g) >= 2:
                        b_car = g[1]
                        b_name = car_to_name.get(b_car, '')
                        b_hf = hidx.rider_features(b_name, today_ymd, it['vcode'])
                        b_label = learned_v3.classify_follower_resilience_ja(b_hf)
                        bante_info = f'{b_car}番 {b_name}（{b_label}）'
                        bante_type = (
                            'switcher' if '自力切替型' in b_label
                            else ('risk' if '共倒れ' in b_label else 'standard')
                        )
                        break

            plan6 = ev_alloc._model_dutch_stakes([(t, p ** 1.5) for t, p in tri_ranked[:6]], 1000)
            plan6_map = {t: s for t, s in plan6}

            upset_prof = compute_upset_profile(
                card,
                tri_ranked,
                models_agreed=agreed,
                bante_type=bante_type,
                car_to_name=car_to_name,
            )

            # Preserve frozen pre-race top12/exacta from earlier run if this is a legacy snapshot upgrading
            frozen = it['frozen']
            if frozen is not None and it['raw_settlement'] is not None:
                trifecta_top12 = frozen.get('trifecta_top12') or [
                    {'combo': '-'.join(map(str, t)), 'prob': round(p, 4), 'stake_6pt_1000yen': plan6_map.get(t, 0)}
                    for t, p in tri_ranked[:12]
                ]
                exacta_top4 = frozen.get('exacta_top4') or [
                    {'combo': '-'.join(map(str, t)), 'prob': round(p, 4)}
                    for t, p in exa_ranked[:4]
                ]
                top6_p = float(frozen.get('top6_prob', fsum(p for _, p in tri_ranked[:6])))
                top8_p = float(frozen.get('top8_prob', fsum(p for _, p in tri_ranked[:8])))
                top10_p = float(frozen.get('top10_prob', fsum(p for _, p in tri_ranked[:10])))
                top12_p = float(frozen.get('top12_prob', fsum(p for _, p in tri_ranked[:12])))
                snapshot_kind = '事前確定'
            else:
                trifecta_top12 = [
                    {'combo': '-'.join(map(str, t)), 'prob': round(p, 4), 'stake_6pt_1000yen': plan6_map.get(t, 0)}
                    for t, p in tri_ranked[:12]
                ]
                exacta_top4 = [
                    {'combo': '-'.join(map(str, t)), 'prob': round(p, 4)}
                    for t, p in exa_ranked[:4]
                ]
                top6_p = round(fsum(p for _, p in tri_ranked[:6]), 4)
                top8_p = round(fsum(p for _, p in tri_ranked[:8]), 4)
                top10_p = round(fsum(p for _, p in tri_ranked[:10]), 4)
                top12_p = round(fsum(p for _, p in tri_ranked[:12]), 4)
                snapshot_kind = '当日遡及照合' if it['raw_settlement'] is not None else '事前確定'

            race_obj: dict[str, Any] = {
                'race_id': rid,
                'venue_name': it['vname'],
                'rno': it['rno'],
                'race_type': it['race_type'],
                'grade': it['grade'],
                'is_girls': it['is_girls'],
                'cutoff_jst': it['cutoff_str'],
                'field_size': len(card['riders']),
                'line_groups': line_groups,
                'line_contested': line_contested,
                'v3_top1_car': v3_top1,
                'v3_top1_name': car_to_name.get(v3_top1, ''),
                'models_agreed': agreed,
                'bante_resilience': bante_info,
                'bante_type': bante_type,
                'top6_prob': round(top6_p, 4),
                'top8_prob': round(top8_p, 4),
                'top10_prob': round(top10_p, 4),
                'top12_prob': round(top12_p, 4),
                'trifecta_top12': trifecta_top12,
                'exacta_top4': exacta_top4,
                'snapshot_kind': snapshot_kind,
                'predicted_at_jst': (
                    frozen.get('predicted_at_jst')
                    if frozen and frozen.get('predicted_at_jst')
                    else now_jst.strftime('%Y-%m-%d %H:%M JST')
                ),
                'url': it['u'],
                **upset_prof,
                'settlement': None,
            }
            if it['raw_settlement'] is not None:
                race_obj['settlement'] = reconcile_race_settlement(race_obj, it['raw_settlement'])

            all_races_map[rid] = race_obj

    all_races = list(all_races_map.values())
    assign_reliability_tiers(all_races)
    all_races.sort(key=lambda x: (x.get('confidence_order', 999), x.get('cutoff_jst') or '99:99'))

    contested_list = [
        {
            'venue_name': r['venue_name'],
            'rno': r['rno'],
            'cutoff_jst': r.get('cutoff_jst', ''),
            'race_type': r.get('race_type', ''),
        }
        for r in all_races
        if r.get('line_contested')
    ]

    # Backward-compatible top5_ss_picks: SS & S picks (upcoming prioritized first, then settled)
    ss_s_picks = [r for r in all_races if r.get('rank_tier') in ('SS', 'S')]
    ss_s_picks.sort(key=lambda x: (1 if x.get('settlement') else 0, x.get('solid_rank_order', 999)))

    upset_races = [
        r for r in all_races
        if r.get('rank_tier') == 'UPSET' or int(r.get('upset_score', 0)) >= 50
    ]
    upset_races.sort(key=lambda x: (1 if x.get('settlement') else 0, -int(x.get('upset_score', 0))))

    results_summary = summarize_results(all_races)
    history_days = _update_history_summary(history_json_path, today_ymd, day_label_ja, results_summary)

    return {
        'today_ymd': today_ymd,
        'generated_at_jst': now_jst.strftime('%Y-%m-%d %H:%M JST'),
        'day_label_ja': day_label_ja,
        'updated_hm': now_jst.strftime('%H:%M'),
        'total_discovered': len(urls),
        'total_scored': len(all_races),
        'total_upcoming_clean': sum(1 for r in all_races if not r.get('settlement') and not r.get('line_contested')),
        'eligible_7car_agreed': sum(
            1 for r in all_races
            if r.get('field_size', 9) <= 7 and not r.get('line_contested') and r.get('models_agreed')
        ),
        'contested_auto_skipped': contested_list,
        'top5_ss_picks': ss_s_picks[:max(top_n, len(ss_s_picks))],
        'all_races': all_races,
        'upset_races_count': len(upset_races),
        'results_summary': results_summary,
        'history_days': history_days,
    }


def render_standalone_html(payload: dict[str, Any]) -> str:
    """Render a 100% standalone, zero-CDN, Safari/iPhone-ready 4-tab Japanese HTML web app."""
    day_label = payload.get('day_label_ja') or payload.get('generated_at_jst', '')[:10]
    updated_hm = payload.get('updated_hm') or payload.get('generated_at_jst', '--:--')[11:16]
    all_races = payload.get('all_races') or payload.get('top5_ss_picks') or []
    results_summary = payload.get('results_summary') or summarize_results(all_races)
    history_days = payload.get('history_days') or []

    races_js = []
    venues_set: set[str] = set()
    for idx, r in enumerate(all_races):
        venue = str(r.get('venue_name', '')).replace(' レース詳細', '').strip()
        if venue:
            venues_set.add(venue)
        bante = r.get('bante_resilience') or '単騎／ガールズ戦（番手なし）'
        bante_type = r.get('bante_type') or (
            'switcher' if '自力切替型' in bante else ('risk' if '共倒れ' in bante else 'standard')
        )
        tier = r.get('rank_tier') or ('SS' if float(r.get('top8_prob', 0)) >= 0.65 else 'S')
        rank_badge = r.get('rank_badge') or TIER_LABELS.get(tier, '🔥 主力S')
        st = r.get('settlement')
        st_js = None
        if st:
            st_js = {
                'settledHm': st.get('settled_hm') or '',
                'triCombo': st.get('tri_combo') or '',
                'triPayout': st.get('tri_payout'),
                'triPop': st.get('tri_popularity'),
                'exaCombo': st.get('exa_combo') or '',
                'exaPayout': st.get('exa_payout'),
                'hit6': bool(st.get('hit_6')),
                'hit10': bool(st.get('hit_10')),
                'hit12': bool(st.get('hit_12')),
                'hitExa4': bool(st.get('hit_exa4')),
                'hitUpset': bool(st.get('hit_upset')),
                'hitRank': st.get('hit_rank'),
                'stake6': int(st.get('merihari6_stake', 1000)),
                'ret6': st.get('merihari6_return'),
                'profit6': st.get('merihari6_profit'),
                'isBigUpset': bool(st.get('is_big_upset')),
                'isMidUpset': bool(st.get('is_mid_upset')),
                'badge': st.get('result_badge') or '',
                'kind': st.get('status_kind') or 'miss',
            }

        races_js.append({
            'id': r['race_id'],
            'confOrder': int(r.get('confidence_order', idx + 1)),
            'solidOrder': int(r.get('solid_rank_order', 999)),
            'upsetOrder': int(r.get('upset_order', idx + 1)),
            'tier': tier,
            'badge': rank_badge,
            'venue': venue,
            'rno': int(r['rno']),
            'raceType': f"{r.get('race_type', '')}（{r.get('field_size', 7)}車）",
            'cutoff': r.get('cutoff_jst') or '--:--',
            'lines': r.get('line_groups') or [],
            'contested': bool(r.get('line_contested')),
            'agreed': bool(r.get('models_agreed', True)),
            'top1Car': int(r.get('v3_top1_car', 1)),
            'top1Name': r.get('v3_top1_name') or '',
            'banteText': bante,
            'banteType': bante_type,
            'snapshotKind': r.get('snapshot_kind') or '事前確定',
            'probs': {
                6: round(float(r.get('top6_prob', 0)) * 100, 1),
                10: round(float(r.get('top10_prob', 0)) * 100, 1),
                12: round(float(r.get('top12_prob', 0)) * 100, 1),
            },
            'upsetScore': int(r.get('upset_score', 0)),
            'upsetLevel': r.get('upset_level') or '堅実寄り',
            'upsetReasons': r.get('upset_reasons') or [],
            'darkHorses': [
                {
                    'car': int(d['car']),
                    'name': d.get('name', ''),
                    'ptsRank': int(d.get('pts_rank', 0)),
                    'winPct': round(float(d.get('win_prob', 0)) * 100, 1),
                    'top3Pct': round(float(d.get('top3_prob', 0)) * 100, 1),
                    'tag': d.get('tag', ''),
                }
                for d in (r.get('upset_dark_horses') or [])
            ],
            'upsetPicks': [
                {
                    'combo': u['combo'],
                    'prob': round(float(u['prob']) * 100, 1),
                    'tag': u.get('tag', ''),
                }
                for u in (r.get('upset_picks') or [])
            ],
            'trifecta': [
                {
                    'combo': t['combo'],
                    'prob': round(float(t['prob']) * 100, 1),
                    'base6': int(t.get('stake_6pt_1000yen', 0)),
                }
                for t in (r.get('trifecta_top12') or [])
            ],
            'exacta': [
                {'combo': e['combo'], 'prob': round(float(e['prob']) * 100, 1)}
                for e in (r.get('exacta_top4') or [])
            ],
            'settlement': st_js,
            'url': r.get('url', 'https://keirin.kdreams.jp/racecard/'),
        })

    data_json = json.dumps(
        {
            'dayLabel': day_label,
            'updatedHm': updated_hm,
            'totalScored': len(races_js),
            'venues': sorted(venues_set),
            'races': races_js,
            'summary': results_summary,
            'historyDays': history_days,
            'monthly': MONTHLY_VERIFIED,
        },
        ensure_ascii=False,
    ).replace('</', '<\\/')

    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <title>競輪AI 全レース予想＆結果速報</title>
  <style>
    :root {{
      --bg: #f1f5f9;
      --card: #ffffff;
      --border: #e2e8f0;
      --fg: #0f172a;
      --muted: #64748b;
      --primary: #2563eb;
      --primary-fg: #ffffff;
      --success: #16a34a;
      --success-bg: #dcfce7;
      --warning: #d97706;
      --warning-bg: #fef3c7;
      --error: #dc2626;
      --error-bg: #fee2e2;
      --purple: #7c3aed;
      --purple-bg: #ede9fe;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0b1120;
        --card: #111827;
        --border: #1f2937;
        --fg: #f8fafc;
        --muted: #94a3b8;
        --primary: #3b82f6;
        --primary-fg: #ffffff;
        --success: #22c55e;
        --success-bg: rgba(34, 197, 94, 0.16);
        --warning: #f59e0b;
        --warning-bg: rgba(245, 158, 11, 0.16);
        --error: #ef4444;
        --error-bg: rgba(239, 68, 68, 0.18);
        --purple: #a78bfa;
        --purple-bg: rgba(167, 139, 250, 0.18);
      }}
    }}
    * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
    html, body {{
      margin: 0; padding: 0;
      background: var(--bg); color: var(--fg);
      font-family: -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Hiragino Kaku Gothic ProN", "Yu Gothic", sans-serif;
      font-size: 14px; line-height: 1.5;
      overflow-x: hidden;
    }}
    .shell {{ max-width: 480px; margin: 0 auto; padding-bottom: 84px; }}
    .header {{
      position: sticky; top: 0; z-index: 20;
      background: var(--card); border-bottom: 1px solid var(--border);
      padding: 10px 12px;
    }}
    .row {{ display: flex; align-items: center; justify-content: space-between; gap: 6px; }}
    .badge {{
      display: inline-flex; align-items: center; padding: 2px 7px;
      border-radius: 999px; font-size: 11px; font-weight: 800;
      background: var(--primary); color: var(--primary-fg); white-space: nowrap;
    }}
    .badge-ss {{ background: var(--error); color: #fff; }}
    .badge-s {{ background: var(--primary); color: #fff; }}
    .badge-a {{ background: #0d9488; color: #fff; }}
    .badge-b {{ background: var(--muted); color: #fff; }}
    .badge-upset {{ background: var(--purple); color: #fff; }}
    .badge-hit {{ background: var(--success); color: #fff; }}
    .badge-miss {{ background: var(--bg); color: var(--muted); border: 1px solid var(--border); }}
    .muted {{ color: var(--muted); font-size: 12px; }}
    .title {{ margin: 3px 0 0; font-size: 17px; font-weight: 800; }}
    .chip-time {{
      font-size: 11px; padding: 4px 7px; border-radius: 8px;
      background: var(--bg); border: 1px solid var(--border);
      color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap;
    }}
    .kpi-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 5px; margin-top: 8px; text-align: center; }}
    .kpi-box {{ background: var(--bg); border: 1px solid var(--border); border-radius: 9px; padding: 5px 3px; }}
    .kpi-val {{ font-size: 13px; font-weight: 800; font-variant-numeric: tabular-nums; }}
    .ctrl-wrap {{ margin-top: 8px; display: flex; flex-direction: column; gap: 5px; }}
    .ctrl-row {{ display: flex; align-items: center; gap: 6px; }}
    .ctrl-lbl {{ width: 42px; flex-shrink: 0; font-size: 11px; font-weight: 700; color: var(--muted); }}
    .btn-grp {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 5px; flex: 1; }}
    .pill-wrap {{ display: flex; flex-wrap: wrap; gap: 5px; }}
    .pill-btn {{
      appearance: none; border: 1px solid var(--border); border-radius: 999px;
      background: var(--card); color: var(--fg); font-size: 11px; font-weight: 700;
      padding: 5px 9px; cursor: pointer;
    }}
    .pill-btn.active {{ background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }}
    .seg-btn {{
      appearance: none; border: 1px solid var(--border); border-radius: 8px;
      background: var(--bg); color: var(--fg); font-size: 12px; font-weight: 700;
      padding: 6px 4px; cursor: pointer;
    }}
    .seg-btn.active {{ background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }}
    .sel {{
      padding: 6px 8px; border-radius: 8px; border: 1px solid var(--border);
      background: var(--card); color: var(--fg); font-size: 12px; font-weight: 700;
    }}
    .main {{ padding: 12px; display: flex; flex-direction: column; gap: 12px; }}
    .card {{
      background: var(--card); border: 1px solid var(--border);
      border-radius: 14px; padding: 12px;
      display: flex; flex-direction: column; gap: 9px;
    }}
    .card-hit {{ border-color: var(--success); }}
    .card-upset {{ border-color: var(--purple); }}
    .subbox {{
      background: var(--bg); border: 1px solid var(--border);
      border-radius: 10px; padding: 9px;
      display: flex; flex-direction: column; gap: 7px;
    }}
    .res-banner {{
      border-radius: 10px; padding: 8px 10px;
      display: flex; flex-direction: column; gap: 3px;
      font-size: 12px;
    }}
    .res-banner.hit {{ background: var(--success-bg); border: 1px solid var(--success); }}
    .res-banner.miss {{ background: var(--bg); border: 1px solid var(--border); }}
    .res-banner.upset-hit {{ background: var(--purple-bg); border: 1px solid var(--purple); }}
    .lines {{ display: flex; flex-wrap: wrap; align-items: center; gap: 4px; }}
    .line-pill {{
      display: inline-flex; align-items: center; gap: 2px;
      padding: 2px 6px; border-radius: 999px;
      background: var(--card); border: 1px solid var(--border);
    }}
    .car {{
      display: inline-flex; align-items: center; justify-content: center;
      width: 21px; height: 21px; border-radius: 6px;
      font-size: 11px; font-weight: 800; flex-shrink: 0;
    }}
    .car-1 {{ background: #f8fafc; color: #0f172a; border: 1px solid #94a3b8; }}
    .car-2 {{ background: #1e293b; color: #f8fafc; border: 1px solid #475569; }}
    .car-3 {{ background: #dc2626; color: #ffffff; }}
    .car-4 {{ background: #2563eb; color: #ffffff; }}
    .car-5 {{ background: #eab308; color: #0f172a; }}
    .car-6 {{ background: #16a34a; color: #ffffff; }}
    .car-7 {{ background: #ea580c; color: #ffffff; }}
    .car-8 {{ background: #ec4899; color: #ffffff; }}
    .car-9 {{ background: #7c3aed; color: #ffffff; }}
    .bante {{
      font-size: 12px; padding: 6px 8px; border-radius: 8px;
      background: var(--card); border: 1px solid var(--border);
    }}
    .bante.switcher {{ border-color: var(--success); color: var(--success); }}
    .bante.risk {{ border-color: var(--warning); color: var(--warning); }}
    .pick-row {{
      display: flex; align-items: center; justify-content: space-between;
      padding: 6px 0; border-bottom: 1px solid var(--border);
    }}
    .pick-row:last-child {{ border-bottom: 0; }}
    .pick-row.hit-row {{ background: var(--success-bg); margin: 0 -8px; padding: 6px 8px; border-radius: 6px; }}
    .tier {{
      display: inline-block; font-size: 10px; font-weight: 800;
      padding: 2px 5px; border-radius: 5px; margin-right: 5px;
    }}
    .tier-hot {{ background: var(--error); color: #fff; }}
    .tier-main {{ background: var(--primary); color: #fff; }}
    .tier-sub {{ background: var(--card); border: 1px solid var(--border); color: var(--muted); }}
    .tier-upset {{ background: var(--purple); color: #fff; }}
    .combo {{ font-size: 15px; font-weight: 800; font-variant-numeric: tabular-nums; margin-right: 5px; }}
    .stake {{ font-size: 13px; font-weight: 800; font-variant-numeric: tabular-nums; }}
    .exa-wrap {{ display: flex; flex-wrap: wrap; gap: 5px; }}
    .exa-chip {{
      font-size: 12px; font-weight: 700; padding: 3px 7px; border-radius: 7px;
      background: var(--bg); border: 1px solid var(--border);
      font-variant-numeric: tabular-nums;
    }}
    .exa-chip.hit-chip {{ background: var(--success-bg); border-color: var(--success); color: var(--success); }}
    .reason-chip {{
      font-size: 11px; font-weight: 700; padding: 3px 7px; border-radius: 7px;
      background: var(--purple-bg); color: var(--purple);
    }}
    .meter-bg {{ height: 8px; border-radius: 999px; background: var(--bg); border: 1px solid var(--border); overflow: hidden; }}
    .meter-fg {{ height: 100%; border-radius: 999px; }}
    .odds-inp {{
      width: 72px; padding: 4px 7px; border-radius: 7px;
      border: 1px solid var(--border); background: var(--card); color: var(--fg);
      font-size: 13px; font-weight: 700; text-align: right;
    }}
    .act-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 7px; }}
    .act-btn {{
      display: block; text-align: center; text-decoration: none;
      padding: 9px 7px; border-radius: 9px; font-size: 12px; font-weight: 800;
      border: 1px solid var(--border); background: var(--bg); color: var(--fg); cursor: pointer;
    }}
    .act-btn.primary {{ background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }}
    .act-btn.bought {{ background: var(--success); color: #fff; border-color: var(--success); }}
    .expand-btn {{
      width: 100%; appearance: none; border: 1px solid var(--border); border-radius: 9px;
      background: var(--bg); color: var(--fg); padding: 7px; font-size: 12px; font-weight: 700; cursor: pointer;
    }}
    .nav {{
      position: fixed; left: 0; right: 0; bottom: 0; z-index: 30;
      background: var(--card); border-top: 1px solid var(--border);
      padding-bottom: env(safe-area-inset-bottom, 0px);
    }}
    .nav-inner {{ max-width: 480px; margin: 0 auto; display: grid; grid-template-columns: repeat(4, 1fr); }}
    .nav-btn {{
      appearance: none; background: transparent; border: 0;
      border-top: 2px solid transparent; padding: 10px 2px;
      font-size: 11px; font-weight: 700; color: var(--muted); cursor: pointer;
    }}
    .nav-btn.active {{ color: var(--primary); border-top-color: var(--primary); font-weight: 800; }}
    .hidden {{ display: none !important; }}
    .grid2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 7px; }}
    .grid3 {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 5px; text-align: center; }}
    .ok {{ color: var(--success); font-weight: 700; }}
    .warn {{ color: var(--warning); font-weight: 700; }}
    .err {{ color: var(--error); font-weight: 700; }}
    .tbl {{ width: 100%; border-collapse: collapse; font-size: 11px; font-variant-numeric: tabular-nums; }}
    .tbl th, .tbl td {{ padding: 6px 3px; border-bottom: 1px solid var(--border); text-align: right; }}
    .tbl th:first-child, .tbl td:first-child {{ text-align: left; }}
  </style>
</head>
<body>
  <div class="shell">
    <header class="header">
      <div class="row">
        <div>
          <span class="badge">完全オッズ非依存</span>
          <span class="muted" id="day-lbl"></span>
          <h1 class="title">競輪AI 全レース予想＆結果速報</h1>
        </div>
        <span class="chip-time" id="upd-lbl"></span>
      </div>
      <div class="kpi-grid">
        <div class="kpi-box"><div class="muted">全レース</div><div class="kpi-val" id="k-total">0R</div></div>
        <div class="kpi-box"><div class="muted">勝負SS/S</div><div class="kpi-val" style="color:var(--primary)" id="k-ss">0R</div></div>
        <div class="kpi-box"><div class="muted">波乱警戒</div><div class="kpi-val" style="color:var(--purple)" id="k-upset">0R</div></div>
        <div class="kpi-box"><div class="muted">結果確定</div><div class="kpi-val" style="color:var(--success)" id="k-settled">0R</div></div>
      </div>
      <div id="ctrl-panel" class="ctrl-wrap">
        <div class="ctrl-row">
          <span class="ctrl-lbl">買い方</span>
          <div class="btn-grp">
            <button type="button" class="seg-btn active" data-mode="6">6点メリハリ</button>
            <button type="button" class="seg-btn" data-mode="10">10点均等</button>
            <button type="button" class="seg-btn" data-mode="12">12点的中重視</button>
          </div>
        </div>
        <div class="ctrl-row">
          <span class="ctrl-lbl">1R予算</span>
          <div class="btn-grp">
            <button type="button" class="seg-btn active" data-budget="1000">1,000円</button>
            <button type="button" class="seg-btn" data-budget="2000">2,000円</button>
            <button type="button" class="seg-btn" data-budget="3000">3,000円</button>
          </div>
        </div>
      </div>
    </header>

    <main class="main">
      <!-- TAB 1: 本日の勝負 (SS / S) -->
      <section id="sec-picks" style="display:flex;flex-direction:column;gap:12px;">
        <div class="row">
          <div>
            <div style="font-size:15px;font-weight:800;">本日の勝負レース（SS・S厳選）</div>
            <div class="muted">7車以下・競り除外・2モデル一致の高信頼度</div>
          </div>
          <select id="picks-sort" class="sel">
            <option value="rank">信頼度順</option>
            <option value="time">発走順</option>
          </select>
        </div>
        <div class="row">
          <div class="pill-wrap">
            <button type="button" class="pill-btn active" data-prank="ALL">すべて (<span id="cnt-p-all">0</span>)</button>
            <button type="button" class="pill-btn" data-prank="SS">👑SS (<span id="cnt-p-ss">0</span>)</button>
            <button type="button" class="pill-btn" data-prank="S">🔥S (<span id="cnt-p-s">0</span>)</button>
          </div>
          <select id="picks-status" class="sel">
            <option value="ALL">確定含む</option>
            <option value="UPCOMING">発走前のみ</option>
            <option value="SETTLED">結果確定</option>
          </select>
        </div>
        <div id="cards-picks" style="display:flex;flex-direction:column;gap:12px;"></div>
        <div class="card muted">※ 毎日 07:00（朝一全レース）および 09:00〜23:45 は30分ごとに自動で結果照合・更新されます。投票前に実オッズでトリガミをご確認ください。</div>
      </section>

      <!-- TAB 2: 全レース (信頼度別・開催場別) -->
      <section id="sec-all" class="hidden" style="display:flex;flex-direction:column;gap:12px;">
        <div>
          <div style="font-size:15px;font-weight:800;">全レース予想（信頼度5段階）</div>
          <div class="muted">本日開催の全レースを信頼度・開催場・確定状況で絞込</div>
        </div>
        <div class="pill-wrap" id="all-tier-pills">
          <button type="button" class="pill-btn active" data-atier="ALL">全件 (<span id="cnt-a-all">0</span>)</button>
          <button type="button" class="pill-btn" data-atier="SS">👑SS (<span id="cnt-a-ss">0</span>)</button>
          <button type="button" class="pill-btn" data-atier="S">🔥S (<span id="cnt-a-s">0</span>)</button>
          <button type="button" class="pill-btn" data-atier="A">⭐A (<span id="cnt-a-a">0</span>)</button>
          <button type="button" class="pill-btn" data-atier="B">📌B (<span id="cnt-a-b">0</span>)</button>
          <button type="button" class="pill-btn" data-atier="UPSET">💥波乱 (<span id="cnt-a-up">0</span>)</button>
        </div>
        <div class="grid3" style="text-align:left;">
          <select id="all-venue" class="sel" style="width:100%"><option value="ALL">全開催場</option></select>
          <select id="all-status" class="sel" style="width:100%">
            <option value="ALL">全状態</option>
            <option value="UPCOMING">発走前のみ</option>
            <option value="SETTLED">結果確定</option>
          </select>
          <select id="all-sort" class="sel" style="width:100%">
            <option value="conf">信頼度順</option>
            <option value="time">発走順</option>
            <option value="upset">波乱度順</option>
          </select>
        </div>
        <div id="cards-all" style="display:flex;flex-direction:column;gap:10px;"></div>
      </section>

      <!-- TAB 3: 荒れ予想 (波乱レーダー) -->
      <section id="sec-upset" class="hidden" style="display:flex;flex-direction:column;gap:12px;">
        <div class="row">
          <div>
            <div style="font-size:15px;font-weight:800;">💥 荒れ予想・波乱レーダー</div>
            <div class="muted">競り・細切れ戦・AI見解割れ・混戦から高配当候補を自動抽出</div>
          </div>
          <select id="upset-status" class="sel">
            <option value="ALL">確定含む</option>
            <option value="UPCOMING">発走前のみ</option>
            <option value="SETTLED">結果確定</option>
          </select>
        </div>
        <div class="card subbox" style="gap:4px;">
          <div style="font-size:12px;font-weight:800;color:var(--purple);">波乱レースの立ち回りガイド（2026年11月 1,639R検証済）</div>
          <div class="muted"><strong>🔴 大荒れ警戒（68%以上）</strong>は3,000円以上決着84.6%・万車券47.1%で、本命スジ除外の穴狙い6点が<strong>回収率107.7%</strong>。堅実勝負は見送り、少額（各100円）で高配当待ちが有効です。</div>
        </div>
        <div class="pill-wrap">
          <button type="button" class="pill-btn active" data-ulvl="ALL">すべて (<span id="cnt-u-all">0</span>)</button>
          <button type="button" class="pill-btn" data-ulvl="BIG">🔴 大荒れ特化 68%+ (<span id="cnt-u-big">0</span>)</button>
          <button type="button" class="pill-btn" data-ulvl="MID">🟠 波乱含み (<span id="cnt-u-mid">0</span>)</button>
        </div>
        <div id="cards-upset" style="display:flex;flex-direction:column;gap:12px;"></div>
      </section>

      <!-- TAB 4: 結果・収支 -->
      <section id="sec-results" class="hidden" style="display:flex;flex-direction:column;gap:12px;">
        <div class="card">
          <div class="row">
            <div style="font-size:15px;font-weight:800;">本日のリアルタイム照合サマリー</div>
            <span class="muted" id="res-settled-lbl">0/0R 確定</span>
          </div>
          <div class="grid2" id="res-kpi-cards"></div>
        </div>

        <div class="card">
          <div style="font-size:14px;font-weight:800;">信頼度ランク別 本日の成績</div>
          <table class="tbl">
            <thead>
              <tr><th>ランク</th><th>確定</th><th>6点</th><th>12点</th><th>2車単</th><th>6点収支</th></tr>
            </thead>
            <tbody id="res-tier-tbody"></tbody>
          </table>
          <div class="muted" id="res-upset-note" style="font-size:11px;"></div>
        </div>

        <div class="card">
          <div class="row">
            <div style="font-size:14px;font-weight:800;">確定レース結果一覧</div>
            <select id="res-tier-filter" class="sel">
              <option value="ALL">全ランク</option>
              <option value="SS_S">SS・Sのみ</option>
              <option value="UPSET">💥波乱のみ</option>
              <option value="HIT">的中のみ</option>
            </select>
          </div>
          <div id="res-timeline" style="display:flex;flex-direction:column;gap:8px;"></div>
        </div>

        <div class="card" id="history-card">
          <div style="font-size:14px;font-weight:800;">日別 結果履歴</div>
          <div id="history-list" style="display:flex;flex-direction:column;gap:6px;"></div>
        </div>

        <div class="card">
          <div style="font-size:14px;font-weight:800;">年間検証実績（全26,207R・超厳選SS）</div>
          <div class="grid2" style="margin-bottom:4px;">
            <div class="subbox"><div class="muted">SS・2車単4点</div><div style="font-size:18px;font-weight:800;color:var(--success)">93.9%</div><div class="muted">5万R学習済・直近月</div></div>
            <div class="subbox"><div class="muted">SS・3連単12点</div><div style="font-size:18px;font-weight:800;color:var(--primary)">91.8%</div><div class="muted">年間平均 87.4%</div></div>
          </div>
          <div id="monthly-box" style="display:flex;flex-direction:column;gap:6px;"></div>
        </div>
      </section>
    </main>

    <nav class="nav">
      <div class="nav-inner">
        <button type="button" class="nav-btn active" data-tab="picks">🎯 勝負</button>
        <button type="button" class="nav-btn" data-tab="all">📋 全レース</button>
        <button type="button" class="nav-btn" data-tab="upset">💥 荒れ予想</button>
        <button type="button" class="nav-btn" data-tab="results">📊 結果・収支</button>
      </div>
    </nav>
  </div>

  <script>
    const DATA = {data_json};
    let state = {{
      tab: 'picks',
      mode: 6,
      budget: 1000,
      picksRank: 'ALL',
      picksSort: 'rank',
      picksStatus: 'ALL',
      allTier: 'ALL',
      allVenue: 'ALL',
      allStatus: 'ALL',
      allSort: 'conf',
      upsetStatus: 'ALL',
      upsetLevel: 'ALL',
      resFilter: 'ALL',
      expanded: {{}},
      bought: {{}},
    }};
    try {{ state.bought = JSON.parse(localStorage.getItem('keirin_v39_bought_' + DATA.dayLabel) || '{{}}'); }} catch (e) {{}}

    const ssRaces = DATA.races.filter(r => r.tier === 'SS');
    const sRaces = DATA.races.filter(r => r.tier === 'S');
    const sssRaces = DATA.races.filter(r => r.tier === 'SS' || r.tier === 'S');
    const upsetListAll = DATA.races.filter(r => r.tier === 'UPSET' || r.upsetScore >= 50);
    const settledAll = DATA.races.filter(r => Boolean(r.settlement));

    document.getElementById('day-lbl').textContent = ' ' + DATA.dayLabel;
    document.getElementById('upd-lbl').textContent = DATA.updatedHm + ' 更新';
    document.getElementById('k-total').textContent = DATA.totalScored + 'R';
    document.getElementById('k-ss').textContent = sssRaces.length + 'R';
    document.getElementById('k-upset').textContent = upsetListAll.length + 'R';
    document.getElementById('k-settled').textContent = settledAll.length + 'R';

    document.getElementById('cnt-p-all').textContent = sssRaces.length;
    document.getElementById('cnt-p-ss').textContent = ssRaces.length;
    document.getElementById('cnt-p-s').textContent = sRaces.length;
    document.getElementById('cnt-a-all').textContent = DATA.races.length;
    document.getElementById('cnt-a-ss').textContent = ssRaces.length;
    document.getElementById('cnt-a-s').textContent = sRaces.length;
    document.getElementById('cnt-a-a').textContent = DATA.races.filter(r => r.tier === 'A').length;
    document.getElementById('cnt-a-b').textContent = DATA.races.filter(r => r.tier === 'B').length;
    document.getElementById('cnt-a-up').textContent = DATA.races.filter(r => r.tier === 'UPSET').length;
    document.getElementById('cnt-u-all').textContent = upsetListAll.length;
    document.getElementById('cnt-u-big').textContent = upsetListAll.filter(r => r.upsetScore >= 68).length;
    document.getElementById('cnt-u-mid').textContent = upsetListAll.filter(r => r.upsetScore < 68).length;

    const venueSel = document.getElementById('all-venue');
    DATA.venues.forEach(v => {{
      const opt = document.createElement('option');
      opt.value = v;
      opt.textContent = v;
      venueSel.appendChild(opt);
    }});

    function badgeCls(tier) {{
      if (tier === 'SS') return 'badge badge-ss';
      if (tier === 'S') return 'badge badge-s';
      if (tier === 'A') return 'badge badge-a';
      if (tier === 'UPSET') return 'badge badge-upset';
      return 'badge badge-b';
    }}

    function calcStakes(race, mode, budget) {{
      const items = race.trifecta.slice(0, mode);
      if (mode === 6) {{
        const mult = budget / 1000;
        return items.map(it => Object.assign({{}}, it, {{ stake: Math.round(it.base6 * mult) }}));
      }}
      const per = Math.max(100, Math.floor(budget / mode / 100) * 100);
      return items.map(it => Object.assign({{}}, it, {{ stake: per }}));
    }}

    function tierHtml(item, idx, mode) {{
      if (mode !== 6) return idx === 0 ? '<span class="tier tier-main">本命</span>' : '<span class="tier tier-sub">均等</span>';
      if (item.base6 >= 300) return '<span class="tier tier-hot">🔥 厚張り</span>';
      if (item.base6 >= 200) return '<span class="tier tier-main">⭐ 本線</span>';
      return '<span class="tier tier-sub">📌 押さえ</span>';
    }}

    function linesHtml(lines) {{
      if (!lines || !lines.length) return '<div class="muted">並び予想なし</div>';
      return '<div class="lines"><span class="muted" style="font-weight:800">←</span>' +
        lines.map(g => '<span class="line-pill">' + g.map(c => '<span class="car car-' + c + '">' + c + '</span>').join('') + '</span>').join('<span class="muted">・</span>') +
        '</div>';
    }}

    function fmtYen(v) {{
      if (v === null || v === undefined) return '---';
      return (v > 0 ? '+' : '') + v.toLocaleString() + '円';
    }}

    function settlementBannerHtml(race) {{
      const st = race.settlement;
      if (!st) return '';
      const isHit = st.hit6 || st.hit10 || st.hit12 || st.hitUpset;
      const bCls = st.hitUpset && !st.hit12 ? 'res-banner upset-hit' : (isHit ? 'res-banner hit' : 'res-banner miss');
      const payStr = st.triPayout ? st.triPayout.toLocaleString() + '円' + (st.triPop ? '（' + st.triPop + '番人気）' : '') : '払戻集計中';
      const exaStr = st.exaCombo ? ('2車単 ' + st.exaCombo + (st.exaPayout ? '（' + st.exaPayout.toLocaleString() + '円）' : '')) : '';
      const plStr = st.profit6 !== null && st.profit6 !== undefined
        ? ('6点収支: <strong class="' + (st.profit6 >= 0 ? 'ok' : 'err') + '">' + fmtYen(st.profit6) + '</strong>')
        : '';
      const rankStr = st.hitRank ? ('・AI ' + st.hitRank + '位的中') : '';
      const upsetTag = st.isBigUpset ? ' <span class="badge badge-upset">万車券</span>' : (st.isMidUpset ? ' <span class="badge" style="background:var(--warning);color:#fff;">中穴</span>' : '');
      return '<div class="' + bCls + '">' +
        '<div class="row"><strong>' + st.badge + rankStr + upsetTag + '</strong><span class="muted">' + race.snapshotKind + '</span></div>' +
        '<div>結果：<strong>3連単 ' + st.triCombo + '</strong> ' + payStr + '</div>' +
        '<div class="row"><span class="muted">' + exaStr + '</span><span>' + plStr + '</span></div>' +
        '</div>';
    }}

    function renderFullCard(race, collapsible) {{
      const picks = calcStakes(race, state.mode, state.budget);
      const total = picks.reduce((s, p) => s + p.stake, 0);
      const isBought = Boolean(state.bought[race.id]);
      const st = race.settlement;
      const isExpanded = !collapsible || Boolean(state.expanded[race.id]);
      const bCls = race.banteType === 'switcher' ? 'bante switcher' : (race.banteType === 'risk' ? 'bante risk' : 'bante');
      const cardCls = 'card' + (st && (st.hit6 || st.hit10 || st.hit12) ? ' card-hit' : (race.tier === 'UPSET' ? ' card-upset' : ''));
      const statusPill = st
        ? '<span class="badge ' + ((st.hit6 || st.hit10 || st.hit12 || st.hitUpset) ? 'badge-hit' : 'badge-miss') + '">' + st.badge + '</span>'
        : '<span class="chip-time">発走 ' + race.cutoff + '</span>';

      const isUpsetTier = race.tier === 'UPSET';
      const picksSectionHtml = isUpsetTier ? (
        '<div class="bante" style="border-color:var(--purple);color:var(--purple);"><strong>💥 波乱モード：</strong>ガチガチ本命スジを除外し、スジ違い・別線強襲・単騎・3番手突抜の穴買い目を優先表示しています。</div>' +
        '<div class="exa-wrap">' + race.upsetReasons.map(x => '<span class="reason-chip">⚡ ' + x + '</span>').join('') + '</div>' +
        '<div class="subbox" style="padding:4px 9px;gap:0;"><div class="muted" style="font-weight:800;padding:5px 0;color:var(--purple);">💥 AI穴狙い 6点（各100円・高配当狙い）</div>' +
          race.upsetPicks.map(p => {{
            const isWinCombo = st && st.triCombo === p.combo;
            return '<div class="pick-row' + (isWinCombo ? ' hit-row' : '') + '"><div><span class="tier tier-upset">' + p.tag + '</span><span class="combo">' + p.combo + '</span><span class="muted">' + p.prob.toFixed(1) + '%</span>' + (isWinCombo ? ' <span class="ok">💥的中!</span>' : '') + '</div><div class="stake">100円</div></div>';
          }}).join('') +
        '</div>' +
        '<div class="muted" style="font-size:11px;">※参考（除外した本命ライン上位）：' + race.trifecta.slice(0, 3).map(x => x.combo).join(' / ') + '</div>'
      ) : (
        '<div class="row"><span class="muted" style="font-weight:700">3連単 ' + state.mode + '点 推定的中率</span><span style="font-size:13px;font-weight:800;color:var(--primary)">' + race.probs[state.mode].toFixed(1) + '%（計 ' + total.toLocaleString() + '円）</span></div>' +
        '<div class="subbox" style="padding:4px 9px;gap:0;">' +
          picks.map((p, i) => {{
            const isWinCombo = st && st.triCombo === p.combo;
            return '<div class="pick-row' + (isWinCombo ? ' hit-row' : '') + '"><div>' + tierHtml(p, i, state.mode) + '<span class="combo">' + p.combo + '</span><span class="muted">' + p.prob.toFixed(1) + '%</span>' + (isWinCombo ? ' <span class="ok">🎯</span>' : '') + '</div><div class="stake">' + p.stake.toLocaleString() + '円</div></div>';
          }}).join('') +
        '</div>' +
        '<div><div class="muted" style="font-weight:700;margin-bottom:4px;">2車単 上位4点</div><div class="exa-wrap">' +
          race.exacta.map(e => {{
            const isExaHit = st && st.exaCombo === e.combo;
            return '<span class="exa-chip' + (isExaHit ? ' hit-chip' : '') + '">' + e.combo + ' <span class="muted">' + e.prob.toFixed(0) + '%</span>' + (isExaHit ? ' 🎯' : '') + '</span>';
          }}).join('') +
        '</div></div>' +
        (!st ? (
          '<div class="subbox"><div class="row"><label class="muted" style="font-weight:700" for="o-' + race.id + '">直前オッズ判定（1位 ' + (picks[0] ? picks[0].combo : '') + '）</label><div><input id="o-' + race.id + '" class="odds-inp" type="number" step="0.1" min="1.0" placeholder="3.5" data-id="' + race.id + '" data-p="' + (picks[0] ? picks[0].prob : 0) + '" data-s="' + (picks[0] ? picks[0].stake : 100) + '" data-t="' + total + '" /> <span class="muted">倍</span></div></div><div id="ev-' + race.id + '" class="muted">1位オッズ入力でトリガミ回避＆期待値を即判定</div></div>'
        ) : '')
      );

      const detailHtml = !isExpanded ? '' : (
        '<div class="subbox">' + linesHtml(race.lines) +
        '<div class="row" style="border-top:1px solid var(--border);padding-top:6px;"><span class="muted">AI本命軸' + (race.agreed ? '（2モデル一致）' : '（見解割れ）') + '</span><span style="font-weight:800;display:inline-flex;align-items:center;gap:5px;"><span class="car car-' + race.top1Car + '">' + race.top1Car + '</span>' + race.top1Name + '</span></div>' +
        '<div class="' + bCls + '"><strong>番手診断：</strong>' + race.banteText + '</div>' +
        (race.contested ? '<div class="bante risk"><strong>⚠️ 競り発生：</strong>番手競りあり（波乱警戒対象）</div>' : '') +
        '</div>' +
        picksSectionHtml +
        '<div class="act-grid"><button type="button" class="act-btn ' + (isBought ? 'bought' : '') + '" data-buy="' + race.id + '">' + (isBought ? '✅ 購入メモ済' : '☑️ 購入メモ') + '</button><a class="act-btn primary" href="' + race.url + '" target="_blank" rel="noopener noreferrer">出走表・結果 ↗</a></div>'
      );

      return '<article class="' + cardCls + '">' +
        '<div class="row"><div><span class="' + badgeCls(race.tier) + '">' + race.badge + '</span> <span class="muted">' + race.raceType + '</span><div style="font-size:17px;font-weight:800;margin-top:3px;">' + race.venue + ' ' + race.rno + 'R</div></div><div style="text-align:right">' + statusPill + '<div class="muted" style="margin-top:3px;">波乱度 ' + race.upsetScore + '%</div></div></div>' +
        settlementBannerHtml(race) +
        (collapsible && !isExpanded ? ('<div class="row muted"><span>' + (isUpsetTier ? ('💥 穴狙い筆頭 ' + (race.upsetPicks[0] ? race.upsetPicks[0].combo : '---')) : ('軸 ' + race.top1Car + '番 ' + race.top1Name)) + '</span><span>' + (isUpsetTier ? ('本命スジ除外・穴6点') : ('6点 ' + race.probs[6].toFixed(1) + '% / 12点 ' + race.probs[12].toFixed(1) + '%')) + '</span></div>') : '') +
        detailHtml +
        (collapsible ? ('<button type="button" class="expand-btn" data-exp="' + race.id + '">' + (isExpanded ? '閉じる ▲' : (isUpsetTier ? '💥 穴狙い買い目を見る ▼' : '買い目・詳細を見る ▼')) + '</button>') : '') +
        '</article>';
    }}

    function bindCardEvents(container) {{
      container.querySelectorAll('.odds-inp').forEach(inp => {{
        inp.addEventListener('input', () => {{
          const v = parseFloat(inp.value);
          const out = document.getElementById('ev-' + inp.dataset.id);
          if (!out) return;
          if (!v || v < 1.0) {{ out.className = 'muted'; out.textContent = '1位オッズ入力でトリガミ回避＆期待値を即判定'; return; }}
          const p = parseFloat(inp.dataset.p) / 100, s = parseFloat(inp.dataset.s), t = parseFloat(inp.dataset.t);
          const pay = Math.round(s * v), ev = p * v;
          if (pay < t) {{ out.className = 'err'; out.textContent = '🚫 トリガミ注意：払戻 ' + pay.toLocaleString() + '円 < 投資 ' + t.toLocaleString() + '円'; }}
          else if (ev >= 1.0) {{ out.className = 'ok'; out.textContent = '✅ 勝負OK！的中時 ' + pay.toLocaleString() + '円（+' + (pay - t).toLocaleString() + '円 / EV ' + ev.toFixed(2) + '）'; }}
          else {{ out.className = 'warn'; out.textContent = '⚠️ プラス払戻（' + pay.toLocaleString() + '円）だがEVやや低め（' + ev.toFixed(2) + '）'; }}
        }});
      }});
      container.querySelectorAll('[data-buy]').forEach(btn => {{
        btn.addEventListener('click', () => {{
          const id = btn.dataset.buy;
          state.bought[id] = !state.bought[id];
          try {{ localStorage.setItem('keirin_v39_bought_' + DATA.dayLabel, JSON.stringify(state.bought)); }} catch (e) {{}}
          renderActiveTab();
        }});
      }});
      container.querySelectorAll('[data-exp]').forEach(btn => {{
        btn.addEventListener('click', () => {{
          const id = btn.dataset.exp;
          state.expanded[id] = !state.expanded[id];
          renderActiveTab();
        }});
      }});
    }}

    function renderPicksTab() {{
      let list = sssRaces.filter(r => state.picksRank === 'ALL' || r.tier === state.picksRank);
      if (state.picksStatus === 'UPCOMING') list = list.filter(r => !r.settlement);
      if (state.picksStatus === 'SETTLED') list = list.filter(r => Boolean(r.settlement));
      list = list.slice().sort((a, b) => {{
        const sa = a.settlement ? 1 : 0, sb = b.settlement ? 1 : 0;
        if (state.picksSort === 'time') return a.cutoff.localeCompare(b.cutoff);
        if (sa !== sb) return sa - sb;
        return a.solidOrder - b.solidOrder;
      }});
      const wrap = document.getElementById('cards-picks');
      if (!list.length) {{
        wrap.innerHTML = '<div class="card"><div style="font-weight:800;">該当する勝負レースはありません</div><div class="muted">フィルタを「確定含む」や「すべて」に切り替えるか、「全レース」タブをご覧ください。</div></div>';
        return;
      }}
      wrap.innerHTML = list.map(r => renderFullCard(r, false)).join('');
      bindCardEvents(wrap);
    }}

    function renderAllTab() {{
      let list = DATA.races.slice();
      if (state.allTier !== 'ALL') list = list.filter(r => r.tier === state.allTier);
      if (state.allVenue !== 'ALL') list = list.filter(r => r.venue === state.allVenue);
      if (state.allStatus === 'UPCOMING') list = list.filter(r => !r.settlement);
      if (state.allStatus === 'SETTLED') list = list.filter(r => Boolean(r.settlement));
      list.sort((a, b) => {{
        if (state.allSort === 'time') return a.cutoff.localeCompare(b.cutoff) || a.venue.localeCompare(b.venue) || a.rno - b.rno;
        if (state.allSort === 'upset') return b.upsetScore - a.upsetScore;
        return a.confOrder - b.confOrder;
      }});
      const wrap = document.getElementById('cards-all');
      if (!list.length) {{
        wrap.innerHTML = '<div class="card"><div style="font-weight:800;">条件に一致するレースはありません</div></div>';
        return;
      }}
      wrap.innerHTML = list.map(r => renderFullCard(r, true)).join('');
      bindCardEvents(wrap);
    }}

    function renderUpsetTab() {{
      let list = upsetListAll.slice();
      if (state.upsetLevel === 'BIG') list = list.filter(r => r.upsetScore >= 68);
      if (state.upsetLevel === 'MID') list = list.filter(r => r.upsetScore < 68);
      if (state.upsetStatus === 'UPCOMING') list = list.filter(r => !r.settlement);
      if (state.upsetStatus === 'SETTLED') list = list.filter(r => Boolean(r.settlement));
      list.sort((a, b) => {{
        const sa = a.settlement ? 1 : 0, sb = b.settlement ? 1 : 0;
        if (sa !== sb) return sa - sb;
        return b.upsetScore - a.upsetScore;
      }});
      const wrap = document.getElementById('cards-upset');
      if (!list.length) {{
        wrap.innerHTML = '<div class="card"><div style="font-weight:800;">該当する波乱警戒レースはありません</div></div>';
        return;
      }}
      wrap.innerHTML = list.map(r => {{
        const st = r.settlement;
        const barColor = r.upsetScore >= 68 ? 'var(--error)' : (r.upsetScore >= 52 ? 'var(--purple)' : 'var(--warning)');
        const lvlBadge = r.upsetScore >= 68 ? '🔴 大荒れ警戒' : (r.upsetScore >= 52 ? '🟠 波乱含み' : '🟡 やや波乱');
        const dhHtml = r.darkHorses.length
          ? r.darkHorses.map(d => '<div class="row" style="padding:4px 0;border-bottom:1px solid var(--border);"><span style="display:inline-flex;align-items:center;gap:5px;font-weight:800;"><span class="car car-' + d.car + '">' + d.car + '</span>' + d.name + ' <span class="muted">(得点' + d.ptsRank + '位)</span></span><span style="font-size:11px;font-weight:700;color:var(--purple);">' + d.tag + '・3着内' + d.top3Pct.toFixed(0) + '%</span></div>').join('')
          : '<div class="muted">突出した単独伏兵なし（ライン全体の混戦）</div>';
        const upPicksHtml = r.upsetPicks.map(p => {{
          const hitU = st && st.triCombo === p.combo;
          return '<div class="pick-row' + (hitU ? ' hit-row' : '') + '"><div><span class="tier tier-upset">' + p.tag + '</span><span class="combo">' + p.combo + '</span><span class="muted">' + p.prob.toFixed(1) + '%</span>' + (hitU ? ' <span class="ok">💥的中!</span>' : '') + '</div><div class="stake">100円</div></div>';
        }}).join('');
        return '<article class="card card-upset">' +
          '<div class="row"><div><span class="badge badge-upset">' + lvlBadge + '</span> <span class="muted">' + r.raceType + '</span><div style="font-size:17px;font-weight:800;margin-top:3px;">' + r.venue + ' ' + r.rno + 'R</div></div><div style="text-align:right"><div style="font-size:16px;font-weight:800;color:' + barColor + '">波乱度 ' + r.upsetScore + '%</div><div class="muted">発走 ' + r.cutoff + '</div></div></div>' +
          '<div class="meter-bg"><div class="meter-fg" style="width:' + r.upsetScore + '%;background:' + barColor + '"></div></div>' +
          '<div class="exa-wrap">' + r.upsetReasons.map(x => '<span class="reason-chip">⚡ ' + x + '</span>').join('') + '</div>' +
          settlementBannerHtml(r) +
          '<div class="subbox">' + linesHtml(r.lines) + '</div>' +
          '<div class="subbox"><div style="font-size:12px;font-weight:800;">🕵️ 注目伏兵・穴候補</div>' + dhHtml + '</div>' +
          '<div class="subbox" style="padding:4px 9px;gap:0;"><div class="muted" style="font-weight:800;padding:5px 0;color:var(--purple);">💥 AI穴狙い 6点（本命スジ完全除外・別線／スジ違い特化）</div>' + upPicksHtml + '</div>' +
          '<div class="muted" style="font-size:11px;">※除外したガチガチ本命上位：' + r.trifecta.slice(0, 3).map(x => x.combo).join(' / ') + '</div>' +
          '<a class="act-btn primary" href="' + r.url + '" target="_blank" rel="noopener noreferrer">出走表・オッズ・結果 ↗</a>' +
          '</article>';
      }}).join('');
    }}

    function renderResultsTab() {{
      const s = DATA.summary;
      const ov = s.overall;
      const sss = s.ss_s;
      document.getElementById('res-settled-lbl').textContent = ov.settled + ' / ' + ov.total + 'R 確定';
      document.getElementById('res-kpi-cards').innerHTML =
        '<div class="subbox"><div class="muted">勝負SS・S（6点的中）</div><div style="font-size:19px;font-weight:800;color:var(--primary)">' + sss.hit6 + '/' + sss.settled + 'R <span style="font-size:13px">(' + sss.hit6_pct.toFixed(1) + '%)</span></div><div class="muted">12点 ' + sss.hit12_pct.toFixed(1) + '% / 2車単 ' + sss.hit_exa4_pct.toFixed(1) + '%</div></div>' +
        '<div class="subbox"><div class="muted">勝負SS・S 6点収支</div><div style="font-size:19px;font-weight:800;color:' + (sss.merihari6_profit >= 0 ? 'var(--success)' : 'var(--error)') + '">' + fmtYen(sss.merihari6_profit) + '</div><div class="muted">回収率 ' + sss.merihari6_roi_pct.toFixed(1) + '%</div></div>' +
        '<div class="subbox"><div class="muted">全レース（12点的中）</div><div style="font-size:18px;font-weight:800;">' + ov.hit12 + '/' + ov.settled + 'R <span style="font-size:12px">(' + ov.hit12_pct.toFixed(1) + '%)</span></div><div class="muted">6点 ' + ov.hit6_pct.toFixed(1) + '% / 2車単 ' + ov.hit_exa4_pct.toFixed(1) + '%</div></div>' +
        '<div class="subbox"><div class="muted">全レース 6点収支</div><div style="font-size:18px;font-weight:800;color:' + (ov.merihari6_profit >= 0 ? 'var(--success)' : 'var(--error)') + '">' + fmtYen(ov.merihari6_profit) + '</div><div class="muted">回収率 ' + ov.merihari6_roi_pct.toFixed(1) + '%</div></div>';

      const tiers = [
        ['SS', '👑 超厳選SS'],
        ['S', '🔥 主力S'],
        ['A', '⭐ 準勝負A'],
        ['B', '📌 参考B'],
        ['UPSET', '💥 波乱警戒'],
      ];
      document.getElementById('res-tier-tbody').innerHTML = tiers.map(([k, lbl]) => {{
        const b = s.by_tier[k] || {{ settled: 0, hit6_pct: 0, hit12_pct: 0, hit_exa4_pct: 0, merihari6_profit: 0 }};
        const pCls = b.merihari6_profit >= 0 ? 'ok' : 'err';
        return '<tr><td><strong>' + lbl + '</strong></td><td>' + b.settled + 'R</td><td>' + b.hit6_pct.toFixed(0) + '%</td><td>' + b.hit12_pct.toFixed(0) + '%</td><td>' + b.hit_exa4_pct.toFixed(0) + '%</td><td class="' + pCls + '">' + fmtYen(b.merihari6_profit) + '</td></tr>';
      }}).join('');

      const upB = s.by_tier.UPSET || {{ settled: 0, mid_upset_count: 0, big_upset_count: 0, hit_upset: 0 }};
      document.getElementById('res-upset-note').textContent =
        '💥 波乱警戒 確定 ' + upB.settled + 'R中：3,000円以上の荒れ決着 ' + upB.mid_upset_count + 'R（うち万車券 ' + upB.big_upset_count + 'R）／ AI穴狙い6点的中 ' + upB.hit_upset + 'R';

      let settled = settledAll.slice();
      if (state.resFilter === 'SS_S') settled = settled.filter(r => r.tier === 'SS' || r.tier === 'S');
      if (state.resFilter === 'UPSET') settled = settled.filter(r => r.tier === 'UPSET' || r.upsetScore >= 50);
      if (state.resFilter === 'HIT') settled = settled.filter(r => r.settlement.hit6 || r.settlement.hit10 || r.settlement.hit12 || r.settlement.hitUpset);
      settled.sort((a, b) => b.cutoff.localeCompare(a.cutoff) || a.venue.localeCompare(b.venue) || b.rno - a.rno);

      document.getElementById('res-timeline').innerHTML = settled.length
        ? settled.map(r => {{
            const st = r.settlement;
            const pay = st.triPayout ? st.triPayout.toLocaleString() + '円' : '---';
            const top3Pred = r.trifecta.slice(0, 3).map(x => x.combo).join(' / ');
            return '<div class="subbox" style="gap:4px;">' +
              '<div class="row"><div><span class="' + badgeCls(r.tier) + '">' + r.badge + '</span> <strong>' + r.venue + ' ' + r.rno + 'R</strong> <span class="muted">(' + r.cutoff + ')</span></div><strong>' + st.badge + '</strong></div>' +
              '<div class="row"><span>結果 <strong>' + st.triCombo + '</strong> (' + pay + ')</span><span class="' + ((st.profit6 || 0) >= 0 ? 'ok' : 'err') + '">' + fmtYen(st.profit6) + '</span></div>' +
              '<div class="muted" style="font-size:11px;">AI上位: ' + top3Pred + ' ｜ 2車単結果: ' + st.exaCombo + ' (' + (st.exaPayout ? st.exaPayout.toLocaleString() + '円' : '---') + ')</div>' +
              '</div>';
          }}).join('')
        : '<div class="muted">該当する確定レースはまだありません。レース終了後、30分ごとの自動更新で順次反映されます。</div>';

      document.getElementById('history-list').innerHTML = DATA.historyDays.length
        ? DATA.historyDays.map(d =>
            '<div class="subbox" style="gap:3px;"><div class="row"><strong>' + d.day_label_ja + '</strong><span class="muted">確定 ' + d.settled + '/' + d.total + 'R</span></div>' +
            '<div class="row" style="font-size:12px;"><span>SS・S 6点 ' + d.ss_s_hit6 + '/' + d.ss_s_settled + 'R / 12点 ' + d.ss_s_hit12 + 'R</span><strong class="' + (d.ss_s_profit >= 0 ? 'ok' : 'err') + '">' + fmtYen(d.ss_s_profit) + ' (' + d.ss_s_roi_pct.toFixed(0) + '%)</strong></div></div>'
          ).join('')
        : '<div class="muted">本日より自動記録を開始しました。</div>';

      document.getElementById('monthly-box').innerHTML = DATA.monthly.map(m =>
        '<div class="subbox"><div class="row"><strong style="font-size:12px">' + m.ym + '（SS ' + m.ss + 'R）</strong><span style="font-size:12px;font-weight:800;color:var(--primary)">2車単4点 ' + m.e4.toFixed(1) + '%</span></div>' +
        '<div class="grid3"><div style="background:var(--card);padding:4px;border-radius:7px;border:1px solid var(--border)"><div class="muted">6点</div><strong>' + m.t6.toFixed(1) + '%</strong></div>' +
        '<div style="background:var(--card);padding:4px;border-radius:7px;border:1px solid var(--border)"><div class="muted">10点</div><strong>' + m.t10.toFixed(1) + '%</strong></div>' +
        '<div style="background:var(--card);padding:4px;border-radius:7px;border:1px solid var(--border)"><div class="muted">12点</div><strong style="color:var(--success)">' + m.t12.toFixed(1) + '%</strong></div></div></div>'
      ).join('');
    }}

    function renderActiveTab() {{
      if (state.tab === 'picks') renderPicksTab();
      else if (state.tab === 'all') renderAllTab();
      else if (state.tab === 'upset') renderUpsetTab();
      else renderResultsTab();
    }}

    document.querySelectorAll('[data-mode]').forEach(b => b.addEventListener('click', () => {{
      state.mode = parseInt(b.dataset.mode, 10);
      document.querySelectorAll('[data-mode]').forEach(x => x.classList.toggle('active', parseInt(x.dataset.mode, 10) === state.mode));
      renderActiveTab();
    }}));
    document.querySelectorAll('[data-budget]').forEach(b => b.addEventListener('click', () => {{
      state.budget = parseInt(b.dataset.budget, 10);
      document.querySelectorAll('[data-budget]').forEach(x => x.classList.toggle('active', parseInt(x.dataset.budget, 10) === state.budget));
      renderActiveTab();
    }}));
    document.querySelectorAll('[data-prank]').forEach(b => b.addEventListener('click', () => {{
      state.picksRank = b.dataset.prank;
      document.querySelectorAll('[data-prank]').forEach(x => x.classList.toggle('active', x.dataset.prank === state.picksRank));
      renderPicksTab();
    }}));
    document.getElementById('picks-sort').addEventListener('change', e => {{ state.picksSort = e.target.value; renderPicksTab(); }});
    document.getElementById('picks-status').addEventListener('change', e => {{ state.picksStatus = e.target.value; renderPicksTab(); }});

    document.querySelectorAll('[data-atier]').forEach(b => b.addEventListener('click', () => {{
      state.allTier = b.dataset.atier;
      document.querySelectorAll('[data-atier]').forEach(x => x.classList.toggle('active', x.dataset.atier === state.allTier));
      renderAllTab();
    }}));
    document.getElementById('all-venue').addEventListener('change', e => {{ state.allVenue = e.target.value; renderAllTab(); }});
    document.getElementById('all-status').addEventListener('change', e => {{ state.allStatus = e.target.value; renderAllTab(); }});
    document.getElementById('all-sort').addEventListener('change', e => {{ state.allSort = e.target.value; renderAllTab(); }});
    document.getElementById('upset-status').addEventListener('change', e => {{ state.upsetStatus = e.target.value; renderUpsetTab(); }});
    document.querySelectorAll('[data-ulvl]').forEach(b => b.addEventListener('click', () => {{
      state.upsetLevel = b.dataset.ulvl;
      document.querySelectorAll('[data-ulvl]').forEach(x => x.classList.toggle('active', x.dataset.ulvl === state.upsetLevel));
      renderUpsetTab();
    }}));
    document.getElementById('res-tier-filter').addEventListener('change', e => {{ state.resFilter = e.target.value; renderResultsTab(); }});

    document.querySelectorAll('.nav-btn').forEach(b => b.addEventListener('click', () => {{
      state.tab = b.dataset.tab;
      ['picks', 'all', 'upset', 'results'].forEach(k => document.getElementById('sec-' + k).classList.toggle('hidden', k !== state.tab));
      document.getElementById('ctrl-panel').classList.toggle('hidden', state.tab !== 'picks' && state.tab !== 'all');
      document.querySelectorAll('.nav-btn').forEach(x => x.classList.toggle('active', x.dataset.tab === state.tab));
      renderActiveTab();
      window.scrollTo({{ top: 0, behavior: 'smooth' }});
    }}));

    renderPicksTab();
  </script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Build standalone Safari-ready daily Keirin v3.9 site.')
    parser.add_argument('--archives', nargs='+', type=Path, default=None)
    parser.add_argument('--from-json', type=Path, default=None)
    parser.add_argument('--cache-dir', type=Path, default=None)
    parser.add_argument('--pretrained-model', type=Path, default=None)
    parser.add_argument('--pretrained-manifest', type=Path, default=None)
    parser.add_argument('--recent-db', type=Path, default=None)
    parser.add_argument('--recent-days', type=int, default=3)
    parser.add_argument('--prev-json', type=Path, default=None)
    parser.add_argument('--history-json', type=Path, default=None)
    parser.add_argument('--out-dir', type=Path, required=True)
    parser.add_argument('--threads', type=int, default=4)
    parser.add_argument('--top-n', type=int, default=10)
    args = parser.parse_args(argv)

    if args.from_json:
        payload = json.loads(args.from_json.read_text(encoding='utf-8'))
    elif args.archives:
        payload = build_live_payload(
            args.archives,
            threads=args.threads,
            cache_dir=args.cache_dir,
            pretrained_model=args.pretrained_model,
            pretrained_manifest=args.pretrained_manifest,
            recent_db=args.recent_db,
            recent_days=args.recent_days,
            top_n=args.top_n,
            prev_json_path=args.prev_json,
            history_json_path=args.history_json,
        )
    else:
        raise SystemExit('Either --from-json or --archives is required')

    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / 'today_v36.json').write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    if 'history_days' in payload:
        (args.out_dir / 'history_summary.json').write_text(
            json.dumps({'days': payload['history_days']}, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
    (args.out_dir / 'index.html').write_text(
        render_standalone_html(payload),
        encoding='utf-8',
    )
    print(
        f"BUILT_V39_SITE {args.out_dir / 'index.html'} "
        f"all={len(payload.get('all_races', []))} "
        f"ss_s={len(payload.get('top5_ss_picks', []))} "
        f"settled={payload.get('results_summary', {}).get('overall', {}).get('settled', 0)}"
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
