"""Daily Keirin v4.0 Hybrid mobile prediction, ML upset radar, live-odds EV/torigami & auto-reconciliation builder.

100% standalone (zero external CDN, Safari/iPhone ready), 100% odds-independent prediction models:
  - Production ``v4.0`` Hybrid Suite (50,737 races trained + 26,207 OOF races for ML Upset Classifiers):
      * ``v4.0`` Order Booster (+9 pace-clash / favorite-vulnerability / meeting-overperform features)
      * Direct ``Top-2`` & ``Top-3`` Inclusion Models + ``DT-R1`` Regime-Aware 3-Model Stacking
        -> best-in-class 3連単 & 2車単 probabilities
      * ``v4.0`` Marginal -> best-in-class 3連複 & 2車複 probabilities
      * 29-Feature ML Upset Classifiers -> calibrated ``P(>=3,000円)``, ``P(>=10,000円)``, & upset archetype
  - Tightened SS tiers (26,207R verified):
      * ``💎 神厳選SS+`` (top8 >= 82%: 6pt 89.6% / ROI 86.4% / Exa4 97.2% / Qui4 99.3%)
      * ``👑 超厳選SS`` (top8 >= 76%: 6pt 78.7% / ROI 79.2% / 12pt 89.7% / Exa3 88.8% ROI 86.8%)
  - Tight-ticket squeeze modes: ``絞り2点`` / ``動的絞り(2〜5点)`` / ``6点メリハリ`` / ``10点`` / ``12点``
  - Strictly post-prediction live odds auto-fetch (isolated from model inputs) for automatic
    composite-odds torigami avoidance & EV-filtered Dutching stakes.
  - Pre-race snapshot locking via ``--prev-json`` and all-market result auto-reconciliation
    (3連単 / 2車単 / 3連複 / 2車複) every 30 minutes.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
from math import fsum, isfinite
from pathlib import Path
import re
from typing import Any
import urllib.request

from bs4 import BeautifulSoup
import lightgbm as lgb
import numpy as np

from race_ai import keirin_ev_allocator as ev_alloc
from race_ai import keirin_learned_order_v2 as learned_v2
from race_ai import keirin_learned_order_v3 as learned_v3
from race_ai import keirin_public_forecast_odds as odds_src
from race_ai import keirin_public_live_odds as live_odds_mod
from race_ai import keirin_stacking_ensemble as stacking
from race_ai import keirin_v4_upset_ensemble as learned_v4
from race_ai import keirin_v45_chaos_engine as v45_chaos
from race_ai import keirin_v46_deep_chaos as v46_deep
from scripts import keirin_historical_backfill as bf
from scripts import keirin_winticket_provider as wt_provider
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
SITE_ALGO_VERSION = 23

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


def load_pretrained_v4_suite(manifest_path: Path) -> dict[str, Any]:
    """Load and SHA-256-verify the production v4.0/v4.1/v4.2/v4.4 Hybrid + Decoupled Stage-1/2/3 + XGB + ML Upset suite."""
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    is_v44 = list(manifest.get('base_v4', [])) == list(learned_v4.BASE_V44)
    is_v42 = is_v44 or (list(manifest.get('base_v4', [])) == list(learned_v4.BASE_V42))
    exp_base = learned_v4.BASE_V44 if is_v44 else (learned_v4.BASE_V42 if is_v42 else learned_v4.BASE_V4)
    exp_feat = learned_v4.FEATURES_V44 if is_v44 else (learned_v4.FEATURES_V42 if is_v42 else learned_v4.FEATURES_V4)
    exp_s2 = learned_v4.FEATURES_V44_STAGE2 if is_v44 else (learned_v4.FEATURES_V42_STAGE2 if is_v42 else learned_v4.FEATURES_V4_STAGE2)
    exp_s3 = learned_v4.FEATURES_V44_STAGE3 if is_v44 else (learned_v4.FEATURES_V42_STAGE3 if is_v42 else learned_v4.FEATURES_V4_STAGE3)

    if list(manifest.get('features_v4', [])) != list(exp_feat):
        raise ValueError('PRETRAINED_V4_FEATURES_MISMATCH')
    if list(manifest.get('base_v4', [])) != list(exp_base):
        raise ValueError('PRETRAINED_V4_BASE_MISMATCH')
    if list(manifest.get('upset_features', [])) != list(learned_v4.UPSET_FEATURES):
        raise ValueError('PRETRAINED_V4_UPSET_FEATURES_MISMATCH')

    base_dir = manifest_path.parent
    boosters: dict[str, lgb.Booster] = {}
    for key in ('order', 'top2', 'top3', 'upset_mid', 'upset_big'):
        finfo = manifest['files'][key]
        fpath = base_dir / finfo['path']
        actual_sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
        if finfo.get('sha256') and actual_sha != finfo['sha256']:
            raise ValueError(f'PRETRAINED_V4_SHA_MISMATCH_{key}: {actual_sha}')
        boosters[key] = lgb.Booster(model_file=str(fpath))

    has_stages = all(k in manifest['files'] for k in ('stage1', 'stage2', 'stage3'))
    if has_stages:
        if list(manifest.get('features_v4_stage2', [])) != list(exp_s2):
            raise ValueError('PRETRAINED_V41_STAGE2_FEATURES_MISMATCH')
        if list(manifest.get('features_v4_stage3', [])) != list(exp_s3):
            raise ValueError('PRETRAINED_V41_STAGE3_FEATURES_MISMATCH')
        for key in ('stage1', 'stage2', 'stage3'):
            finfo = manifest['files'][key]
            fpath = base_dir / finfo['path']
            actual_sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
            if finfo.get('sha256') and actual_sha != finfo['sha256']:
                raise ValueError(f'PRETRAINED_V41_SHA_MISMATCH_{key}: {actual_sha}')
            boosters[key] = lgb.Booster(model_file=str(fpath))

    xgb_order = None
    if 'xgb_order' in manifest.get('files', {}):
        try:
            import xgboost as xgb
            finfo = manifest['files']['xgb_order']
            fpath = base_dir / finfo['path']
            if fpath.exists():
                actual_sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
                if finfo.get('sha256') and actual_sha != finfo['sha256']:
                    raise ValueError(f'PRETRAINED_V44_SHA_MISMATCH_xgb_order: {actual_sha}')
                xb = xgb.Booster()
                xb.load_model(str(fpath))
                xgb_order = xb
        except ImportError:
            xgb_order = None

    return {
        'manifest': manifest,
        'model_version': str(manifest.get('model_version') or ('v4.4-78k-meet-bias-xgb' if is_v44 else ('v4.2-78k-decoupled-s123' if is_v42 else ('v4.1-50k-decoupled-s123' if has_stages else 'v4.0-50k-hybrid')))),
        'is_v42': is_v42,
        'is_v44': is_v44,
        'boosters': boosters,
        'xgb_order': xgb_order,
        'xgb_temperature': float(manifest.get('xgb_temperature', 1.0)),
        'xgb_order_weight': float(manifest.get('xgb_order_weight', 0.45)),
        'temperature': float(manifest['temperature']),
        'weights_solid': dict(manifest['weights_solid']),
        'weights_chaos': dict(manifest['weights_chaos']),
        'has_stage_specialists': has_stages,
        'stage1_temperature': float(manifest.get('stage1_temperature', 1.0)),
        'stage2_temperature': float(manifest.get('stage2_temperature', 1.0)),
        'stage3_temperature': float(manifest.get('stage3_temperature', 1.0)),
        'stage1_blend': dict(manifest.get('stage1_blend') or {}),
        'stage2_blend': dict(manifest.get('stage2_blend') or {}),
        'stage3_blend': dict(manifest.get('stage3_blend') or {}),
    }


WITHDRAWN_MARKERS = ('欠場', '病気欠場', '負傷欠場', '欠車', '出走取消', '出走取り消し', '不出走')
_WITHDRAWN_FAST_TOKENS = ('absence', 'cancel', '欠車', '欠場', '出走取消', '出走取り消し', '不出走')


def detect_kdreams_scratches(rhtml: str) -> list[int]:
    """Detect scratched/withdrawn car numbers (欠場・欠車) from kdreams racedetail HTML.

    Uses a sub-millisecond substring pre-check so normal races incur zero BeautifulSoup cost.
    """
    if not rhtml or not any(tok in rhtml for tok in _WITHDRAWN_FAST_TOKENS):
        return []
    soup = BeautifulSoup(rhtml, 'html.parser')
    rc_tables = [
        t for t in soup.find_all('table', class_='racecard_table')
        if 'none' not in (t.get('class') or [])
    ]
    if not rc_tables:
        return []
    rc = rc_tables[0]
    scratches: list[int] = []
    for car_i in range(1, 10):
        tr = rc.find('tr', class_=f'n{car_i}')
        if tr is None:
            continue
        tr_classes = set(tr.get('class') or [])
        if 'absence' in tr_classes or 'cancel' in tr_classes:
            scratches.append(car_i)
            continue
        notices = tr.select('td.absence, td.cancel, td.rider span, td.rider a span')
        hit = False
        for el in notices:
            txt = re.sub(r'\s+', '', el.get_text('', strip=True))
            if txt in WITHDRAWN_MARKERS or any(m in txt for m in WITHDRAWN_MARKERS):
                hit = True
                break
        if not hit:
            # Also handle cells whose entire compact text is a withdrawn marker
            for td in tr.find_all(['td', 'th']):
                td_cls = set(td.get('class') or [])
                if 'absence' in td_cls or 'cancel' in td_cls:
                    hit = True
                    break
                txt = re.sub(r'\s+', '', td.get_text('', strip=True))
                if txt in WITHDRAWN_MARKERS:
                    hit = True
                    break
        if hit:
            scratches.append(car_i)
    return sorted(set(scratches))


def extract_live_odds_post_prediction(rhtml: str, cars: list[int]) -> dict[str, dict[str, float]]:
    """Strictly post-prediction live odds parser from kdreams racedetail HTML.

    NEVER called before or passed into any prediction model. Returns ``{'3t': {...}, '2t': {...}}``
    mapping ``'a-b-c'`` / ``'a-b'`` -> float decimal odds, or empty dicts if odds are not open.
    """
    out: dict[str, dict[str, float]] = {'3t': {}, '2t': {}}
    if not rhtml or '#JS_ODDSCONTENTS_' not in rhtml and 'JS_ODDSCONTENTS_' not in rhtml:
        return out
    try:
        soup = BeautifulSoup(rhtml, 'html.parser')
        car_set = set(cars)
        sec3 = soup.select_one('#JS_ODDSCONTENTS_3rentan')
        if sec3 is not None:
            q3 = odds_src._table_quotes(sec3, car_set)
            out['3t'] = {
                k: float(v) for k, v in q3.items()
                if v is not None and isfinite(float(v)) and 1.0 <= float(v) < 9999.9
            }
        sec2 = soup.select_one('#JS_ODDSCONTENTS_2shatan')
        if sec2 is not None:
            q2 = live_odds_mod._exacta_table(sec2, car_set)
            out['2t'] = {
                k: float(v) for k, v in q2.items()
                if v is not None and isfinite(float(v)) and 1.0 <= float(v) < 9999.9
            }
    except Exception:
        return out
    return out


def build_torigami_free_ev_plan(
    trifecta_top12: list[dict[str, Any]],
    live_odds_3t: dict[str, float],
    *,
    budget: int = 1000,
    now_hm: str = '',
) -> dict[str, Any]:
    """Post-prediction EV & torigami-avoidance allocator using live 3連単 odds.

    Dynamically compresses 6 -> 4 -> 3 -> 2 tickets if needed to avoid torigami
    (composite odds < 1.05) and flags ``SKIP`` if even the top 2 are torigami traps.
    """
    top6 = trifecta_top12[:6]
    priced = [
        {
            'combo': x['combo'],
            'prob': float(x['prob']),
            'odds': float(live_odds_3t[x['combo']]),
            'ev': round(float(x['prob']) * float(live_odds_3t[x['combo']]), 2),
        }
        for x in top6
        if x['combo'] in live_odds_3t and live_odds_3t[x['combo']] >= 1.0
    ]
    if len(priced) < 2:
        return {
            'available': False,
            'source_hm': now_hm,
            'verdict': 'PENDING',
            'verdict_ja': '⏳ 実オッズ未発売（発走直前に手動または自動更新で判定）',
            'composite_odds': None,
            'best_ev': None,
            'recommended_count': len(top6),
            'ev_plan': [],
        }

    def _dutch(items: list[dict[str, Any]], total_yen: int) -> tuple[float, list[dict[str, Any]], bool]:
        inv_sum = sum(1.0 / it['odds'] for it in items)
        comp_odds = (1.0 / inv_sum) if inv_sum > 0 else 0.0
        # Equal-return Dutching in 100-yen units
        raw_units = [(1.0 / it['odds']) / inv_sum * (total_yen // 100) for it in items]
        units = [max(1, int(u)) for u in raw_units]
        total_u = total_yen // 100
        while sum(units) > total_u:
            # Trim 1 unit from highest-unit ticket (>1)
            idx_max = max(range(len(units)), key=lambda i: units[i])
            if units[idx_max] <= 1:
                break
            units[idx_max] -= 1
        while sum(units) < total_u:
            # Add 1 unit to ticket with lowest projected payout
            idx_low = min(range(len(units)), key=lambda i: units[i] * items[i]['odds'])
            units[idx_low] += 1
        plan_rows = []
        tot_stake = sum(units) * 100
        min_payout = None
        for it, u in zip(items, units):
            st = u * 100
            pay = int(round(st * it['odds']))
            min_payout = pay if min_payout is None else min(min_payout, pay)
            plan_rows.append({
                **it,
                'stake': st,
                'payout': pay,
                'profit': pay - tot_stake,
            })
        no_torigami = bool(min_payout is not None and min_payout >= tot_stake)
        return round(comp_odds, 2), plan_rows, no_torigami

    best_ev = max(it['ev'] for it in priced)
    # Try full priced set (up to 6), then compress to 4 -> 3 -> 2 (prioritizing highest EV*prob) until torigami-free
    chosen_comp = 0.0
    chosen_plan: list[dict[str, Any]] = []
    chosen_ok = False
    chosen_k = len(priced)
    for k in (len(priced), 4, 3, 2):
        if k > len(priced) or k < 2:
            continue
        sub = priced[:k]
        comp, plan, ok = _dutch(sub, budget)
        chosen_comp, chosen_plan, chosen_ok, chosen_k = comp, plan, ok, k
        if ok and comp >= 1.05:
            break

    tot_plan_stake = sum(int(row['stake']) for row in chosen_plan)
    plan_ev = (
        round(sum(float(row['prob']) * float(row['payout']) for row in chosen_plan) / tot_plan_stake, 2)
        if tot_plan_stake > 0 else 0.0
    )
    is_early_thin_pool = bool(plan_ev >= 2.0 or chosen_comp >= 8.0)

    if chosen_ok and (plan_ev >= 1.0 or best_ev >= 0.95):
        if chosen_k < len(priced):
            verdict = 'COMPRESS'
            verdict_ja = f'🎯 トリガミ回避のため {chosen_k}点へ自動圧縮（合成 {chosen_comp:.2f}倍 / 全体EV {plan_ev:.2f} / 最大EV {best_ev:.2f}）'
        else:
            verdict = 'OK'
            verdict_ja = f'✅ 勝負OK・トリガミなし（{chosen_k}点 合成 {chosen_comp:.2f}倍 / 全体EV {plan_ev:.2f} / 最大EV {best_ev:.2f}）'
    elif chosen_ok:
        verdict = 'COMPRESS'
        verdict_ja = f'⚠️ トリガミ回避済（{chosen_k}点 合成 {chosen_comp:.2f}倍）だが期待値やや控えめ（全体EV {plan_ev:.2f}）'
    else:
        verdict = 'SKIP'
        verdict_ja = f'🚫 トリガミ警戒（2点圧縮でも合成 {chosen_comp:.2f}倍・見送りまたは1点絞り推奨）'

    return {
        'available': True,
        'source_hm': now_hm,
        'verdict': verdict,
        'verdict_ja': verdict_ja,
        'composite_odds': chosen_comp,
        'plan_ev': plan_ev,
        'best_ev': round(best_ev, 2),
        'is_early_thin_pool': is_early_thin_pool,
        'recommended_count': chosen_k,
        'ev_plan': chosen_plan,
    }


def extract_settlement(parsed: dict[str, Any], now_jst: datetime) -> dict[str, Any] | None:
    """Extract official 3連単 / 2車単 / 3連複 / 2車複 results & payouts from parsed kdreams page."""
    payouts = parsed.get('payouts') or []
    results = parsed.get('results') or []

    tri_items: list[dict[str, Any]] = []
    exa_items: list[dict[str, Any]] = []
    trio_items: list[dict[str, Any]] = []
    qui_items: list[dict[str, Any]] = []
    for p in payouts:
        if len(p) < 8:
            continue
        btype, combo, pay, pop = p[4], str(p[5]).strip(), p[6], p[7]
        if not combo:
            continue
        item = {'combo': combo, 'payout': int(pay), 'popularity': pop}
        if btype == '3連単':
            tri_items.append(item)
        elif btype == '2車単':
            exa_items.append(item)
        elif btype == '3連複':
            # Normalize unordered key to sorted '=' form e.g. '1=3=4'
            nums = sorted(x for x in combo.replace('-', '=').split('=') if x.isdigit())
            trio_items.append({'combo': '='.join(nums) if nums else combo, 'payout': int(pay), 'popularity': pop})
        elif btype == '2車複':
            nums = sorted(x for x in combo.replace('-', '=').split('=') if x.isdigit())
            qui_items.append({'combo': '='.join(nums) if nums else combo, 'payout': int(pay), 'popularity': pop})

    if not tri_items and results:
        ranked = sorted(
            [(int(r[5]), int(r[4])) for r in results if r[5] is not None and int(r[5]) in (1, 2, 3)],
            key=lambda x: x[0],
        )
        cars_by_rank = {rk: car for rk, car in ranked}
        if 1 in cars_by_rank and 2 in cars_by_rank and 3 in cars_by_rank:
            c1, c2, c3 = cars_by_rank[1], cars_by_rank[2], cars_by_rank[3]
            tri_items.append({'combo': f'{c1}-{c2}-{c3}', 'payout': None, 'popularity': None})
            if not exa_items:
                exa_items.append({'combo': f'{c1}-{c2}', 'payout': None, 'popularity': None})
            if not trio_items:
                trio_items.append({'combo': '='.join(map(str, sorted((c1, c2, c3)))), 'payout': None, 'popularity': None})
            if not qui_items:
                qui_items.append({'combo': '='.join(map(str, sorted((c1, c2)))), 'payout': None, 'popularity': None})

    if not tri_items and not exa_items:
        return None

    primary_tri = tri_items[0] if tri_items else {'combo': '', 'payout': None, 'popularity': None}
    primary_exa = exa_items[0] if exa_items else {'combo': '', 'payout': None, 'popularity': None}
    primary_trio = trio_items[0] if trio_items else {'combo': '', 'payout': None, 'popularity': None}
    primary_qui = qui_items[0] if qui_items else {'combo': '', 'payout': None, 'popularity': None}
    race_row = parsed.get('race') or ()
    kimarite = str(race_row[11] or '').strip() if len(race_row) > 11 else ''
    return {
        'settled_at_jst': now_jst.strftime('%Y-%m-%d %H:%M JST'),
        'settled_hm': now_jst.strftime('%H:%M'),
        'kimarite': kimarite,
        'tri_combo': primary_tri['combo'],
        'tri_payout': primary_tri['payout'],
        'tri_popularity': primary_tri['popularity'],
        'tri_all': tri_items,
        'exa_combo': primary_exa['combo'],
        'exa_payout': primary_exa['payout'],
        'exa_popularity': primary_exa['popularity'],
        'exa_all': exa_items,
        'trio_combo': primary_trio['combo'],
        'trio_payout': primary_trio['payout'],
        'trio_all': trio_items,
        'qui_combo': primary_qui['combo'],
        'qui_payout': primary_qui['payout'],
        'qui_all': qui_items,
    }


def parse_kdreams_harailist_html(html: str, now_jst: datetime) -> dict[tuple[str, int], dict[str, Any]]:
    """Parse kdreams /harailist/YYYY/MM/DD/ into {(short_venue_name, rno): raw_settlement}."""
    soup = BeautifulSoup(html, 'html.parser')
    by_vr: dict[tuple[str, int], dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: {'3連単': [], '2車単': [], '3連複': [], '2車複': []}
    )
    bet_types = ('3連単', '2車単', '3連複', '2車複')
    cur_btype: str | None = None
    cur_venue: str | None = None

    for el in soup.find_all(['h2', 'h3', 'h4', 'p', 'div', 'table']):
        if el.name in ('h2', 'h3', 'h4', 'p', 'div'):
            # Only inspect leaf-ish headings to avoid matching whole-page wrappers
            if el.find('table'):
                continue
            txt = el.get_text(' ', strip=True)
            if not txt or len(txt) > 40:
                continue
            if txt in bet_types:
                cur_btype = txt
                continue
            m_v = re.search(r'([一-龥ぁ-んァ-ヶー]{2,6})競輪', txt)
            if m_v:
                cur_venue = _short_venue_name(m_v.group(1))
                continue
        elif el.name == 'table' and cur_btype in bet_types and cur_venue:
            rows = el.find_all('tr')
            for tr in rows:
                cells = [c.get_text(' ', strip=True) for c in tr.find_all(['th', 'td'])]
                if len(cells) < 4:
                    continue
                m_r = re.match(r'^(\d{1,2})R$', cells[0])
                if not m_r:
                    continue
                rno = int(m_r.group(1))
                combos = re.findall(r'\d(?:[-=]\d){1,2}', cells[1])
                pays = [int(x.replace(',', '')) for x in re.findall(r'\d[\d,]*', cells[2])]
                pops = [int(x) for x in re.findall(r'\d+', cells[3])]
                if not combos or not pays:
                    continue
                for idx, cb in enumerate(combos):
                    pay = pays[idx] if idx < len(pays) else pays[0]
                    pop = pops[idx] if idx < len(pops) else None
                    if cur_btype in ('3連複', '2車複'):
                        nums = sorted(x for x in cb.replace('-', '=').split('=') if x.isdigit())
                        cb_norm = '='.join(nums) if nums else cb
                    else:
                        cb_norm = cb.replace('=', '-')
                    by_vr[(cur_venue, rno)][cur_btype].append({
                        'combo': cb_norm,
                        'payout': pay,
                        'popularity': pop,
                    })

    out: dict[tuple[str, int], dict[str, Any]] = {}
    for key, bmap in by_vr.items():
        tri_items = bmap['3連単']
        exa_items = bmap['2車単']
        trio_items = bmap['3連複']
        qui_items = bmap['2車複']
        if not tri_items and not exa_items:
            continue
        primary_tri = tri_items[0] if tri_items else {'combo': '', 'payout': None, 'popularity': None}
        primary_exa = exa_items[0] if exa_items else {'combo': '', 'payout': None, 'popularity': None}
        primary_trio = trio_items[0] if trio_items else {'combo': '', 'payout': None, 'popularity': None}
        primary_qui = qui_items[0] if qui_items else {'combo': '', 'payout': None, 'popularity': None}
        out[key] = {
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
            'trio_combo': primary_trio['combo'],
            'trio_payout': primary_trio['payout'],
            'trio_all': trio_items,
            'qui_combo': primary_qui['combo'],
            'qui_payout': primary_qui['payout'],
            'qui_all': qui_items,
        }
    return out


def fetch_kdreams_harailist_settlements(ymd: str, now_jst: datetime) -> dict[tuple[str, int], dict[str, Any]]:
    """Fetch single-page kdreams /harailist/YYYY/MM/DD/ as settlement fallback."""
    if len(ymd) != 8 or not ymd.isdigit():
        return {}
    url = f'https://keirin.kdreams.jp/harailist/{ymd[:4]}/{ymd[4:6]}/{ymd[6:8]}/'
    try:
        html = bf._fetch_html(url, retries=2, timeout=20.0)
        return parse_kdreams_harailist_html(html, now_jst)
    except Exception as exc:
        print(f'HARAILIST_FETCH_ERR {url}: {exc!r}', flush=True)
        return {}


def parse_kdreams_harailist_cancellations(html: str) -> set[tuple[str, int]]:
    """Detect canceled/postponed (開催中止・順延) (short_venue, rno) pairs from kdreams /harailist/ HTML."""
    soup = BeautifulSoup(html, 'html.parser')
    canceled: set[tuple[str, int]] = set()
    for li in soup.select('li'):
        v_el = li.select_one('.velodrome')
        if not v_el:
            continue
        v_txt = v_el.get_text(' ', strip=True)
        m_v = re.search(r'([一-龥ぁ-んァ-ヶー]{2,6})競輪', v_txt)
        v_short = _short_venue_name(m_v.group(1) if m_v else v_txt)
        if not v_short:
            continue
        rows = li.select('tr')
        rem_span = 0
        for tr in rows:
            race_td = tr.select_one('td.race') or tr.find('td')
            if not race_td:
                continue
            m_r = re.match(r'^(\d{1,2})R$', race_td.get_text(' ', strip=True))
            if not m_r:
                continue
            rno = int(m_r.group(1))
            canc_td = tr.select_one('td.canceled')
            if canc_td is None:
                for td in tr.find_all('td')[1:]:
                    txt = td.get_text(' ', strip=True)
                    if '中止' in txt or '順延' in txt:
                        canc_td = td
                        break
            if canc_td is not None:
                canceled.add((v_short, rno))
                try:
                    span = int(canc_td.get('rowspan') or 1)
                except Exception:
                    span = 1
                if span > 1:
                    rem_span = max(rem_span, span - 1)
            elif rem_span > 0:
                canceled.add((v_short, rno))
                rem_span -= 1
    return canceled


def fetch_kdreams_harailist_cancellations(ymd: str) -> set[tuple[str, int]]:
    """Fetch canceled/postponed (short_venue, rno) pairs from kdreams /harailist/YYYY/MM/DD/."""
    if len(ymd) != 8 or not ymd.isdigit():
        return set()
    url = f'https://keirin.kdreams.jp/harailist/{ymd[:4]}/{ymd[4:6]}/{ymd[6:8]}/'
    try:
        html = bf._fetch_html(url, retries=2, timeout=15.0)
        return parse_kdreams_harailist_cancellations(html)
    except Exception:
        return set()


def _apply_cancellations(races: list[dict[str, Any]], canceled_keys: set[tuple[str, int]]) -> int:
    """Mark matching unsettled races with is_canceled=True; returns count of canceled races."""
    cnt = 0
    for r in races:
        st = r.get('settlement')
        if st and st.get('tri_combo'):
            r['is_canceled'] = False
            r['cancel_reason'] = ''
            continue
        key = (_short_venue_name(r.get('venue_name') or ''), int(r.get('rno') or 0))
        if key in canceled_keys:
            r['is_canceled'] = True
            r['cancel_reason'] = '開催中止・順延'
            cnt += 1
    return cnt


def _extract_oddspark_combos(td: Any, *, unordered: bool) -> list[str]:
    """Extract combo strings (e.g. '3-2-1' or '1=2=3') from an OddsPark payout combo <td>."""
    if td is None:
        return []
    # Split on <br> or <p>/<div>/<li> blocks for dead-heats (同着)
    lines: list[list[str]] = [[]]
    for node in td.descendants:
        name = getattr(node, 'name', None)
        if name in ('br', 'p', 'div', 'li'):
            if lines[-1]:
                lines.append([])
        elif name == 'img':
            alt = str(node.get('alt') or '').strip()
            src = str(node.get('src') or '')
            m = re.search(r'[1-9]', alt)
            if not m:
                m = re.search(r'(?:car|num|sha|no)[_-]?([1-9])(?:\D|$)', src, re.I)
            if m:
                lines[-1].append(m.group(1) if m.lastindex else m.group(0))
        elif name is None:
            txt = str(node)
            for d in re.findall(r'[1-9]', txt):
                lines[-1].append(d)
    combos: list[str] = []
    for digits in lines:
        if len(digits) in (2, 3):
            if unordered:
                combos.append('='.join(sorted(digits)))
            else:
                combos.append('-'.join(digits))
    return combos


def _extract_oddspark_payouts(td: Any) -> list[tuple[int, int | None]]:
    """Extract [(payout_yen, popularity)] pairs from an OddsPark payout cell like '4,660円(16)'."""
    if td is None:
        return []
    txt = td.get_text(' ', strip=True)
    out: list[tuple[int, int | None]] = []
    for m in re.finditer(r'([\d,]+)\s*円(?:\s*[\(（]\s*(\d+)\s*[\)）])?', txt):
        pay = int(m.group(1).replace(',', ''))
        pop = int(m.group(2)) if m.group(2) else None
        out.append((pay, pop))
    return out


def parse_oddspark_all_results_html(html: str, now_jst: datetime) -> dict[int, dict[str, Any]]:
    """Parse OddsPark ALLRaceResult.do HTML into {rno: raw_settlement}."""
    soup = BeautifulSoup(html, 'html.parser')
    by_rno: dict[int, dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: {'3連単': [], '2車単': [], '3連複': [], '2車複': []}
    )
    cur_rno: int | None = None

    for tr in soup.find_all('tr'):
        cells = tr.find_all(['th', 'td'])
        if len(cells) < 6:
            continue
        first_txt = cells[0].get_text(' ', strip=True)
        m_r = re.match(r'^(\d{1,2})R\b', first_txt)
        if m_r:
            cur_rno = int(m_r.group(1))
        if cur_rno is None:
            continue

        # Walk cells looking for '複' or '単' labels: 1st=2枠, 2nd=2車, 3rd=3連
        fuku_idx = 0
        tan_idx = 0
        for i, cell in enumerate(cells):
            lbl = cell.get_text(' ', strip=True)
            if lbl not in ('複', '単') or i + 2 >= len(cells):
                continue
            combo_td = cells[i + 1]
            pay_td = cells[i + 2]
            if lbl == '複':
                fuku_idx += 1
                btype = {2: '2車複', 3: '3連複'}.get(fuku_idx)
            else:
                tan_idx += 1
                btype = {2: '2車単', 3: '3連単'}.get(tan_idx)
            if not btype:
                continue
            unordered = btype in ('2車複', '3連複')
            combos = _extract_oddspark_combos(combo_td, unordered=unordered)
            pays = _extract_oddspark_payouts(pay_td)
            if not combos or not pays:
                continue
            for idx, cb in enumerate(combos):
                pay, pop = pays[idx] if idx < len(pays) else pays[0]
                by_rno[cur_rno][btype].append({'combo': cb, 'payout': pay, 'popularity': pop})

    out: dict[int, dict[str, Any]] = {}
    for rno, bmap in by_rno.items():
        tri_items = bmap['3連単']
        exa_items = bmap['2車単']
        trio_items = bmap['3連複']
        qui_items = bmap['2車複']
        if not tri_items and not exa_items:
            continue
        primary_tri = tri_items[0] if tri_items else {'combo': '', 'payout': None, 'popularity': None}
        primary_exa = exa_items[0] if exa_items else {'combo': '', 'payout': None, 'popularity': None}
        primary_trio = trio_items[0] if trio_items else {'combo': '', 'payout': None, 'popularity': None}
        primary_qui = qui_items[0] if qui_items else {'combo': '', 'payout': None, 'popularity': None}
        out[rno] = {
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
            'trio_combo': primary_trio['combo'],
            'trio_payout': primary_trio['payout'],
            'trio_all': trio_items,
            'qui_combo': primary_qui['combo'],
            'qui_payout': primary_qui['payout'],
            'qui_all': qui_items,
        }
    return out


def fetch_oddspark_venue_settlements(vcode: str, ymd: str, now_jst: datetime) -> dict[int, dict[str, Any]]:
    """Fetch OddsPark ALLRaceResult.do for a single venue/day as independent settlement fallback."""
    vc = str(vcode).zfill(2)
    url = f'https://www.oddspark.com/keirin/ALLRaceResult.do?joCode={vc}&kaisaiBi={ymd}'
    try:
        status, raw, ctype = wt_provider.fetch_bytes_via_jp_relay(
            url, accept='text/html,*/*;q=0.8', referer='https://www.oddspark.com/keirin/', timeout=20.0
        )
        if status != 200 or not raw:
            print(f'ODDSPARK_FETCH_ERR vc={vc} {url}: status={status}', flush=True)
            return {}
        ctype = ctype.lower()
        enc = 'cp932' if ('shift_jis' in ctype or 'sjis' in ctype) else 'utf-8'
        html = raw.decode(enc, 'ignore')
        if '払戻' not in html and enc != 'cp932':
            alt = raw.decode('cp932', 'ignore')
            if '払戻' in alt:
                html = alt
        res = parse_oddspark_all_results_html(html, now_jst)
        print(f'ODDSPARK_FALLBACK vc={vc} ymd={ymd} len={len(html)} parsed={len(res)}', flush=True)
        return res
    except Exception as exc:
        print(f'ODDSPARK_FETCH_ERR vc={vc} {url}: {exc!r}', flush=True)
        return {}



def reconcile_race_settlement(race: dict[str, Any], raw_settlement: dict[str, Any]) -> dict[str, Any]:
    """Reconcile all bet types (3連単 2/動的/6/10/12/穴, 2車単 3/4/6, 3連複 4/6, 2車複 4/6)."""
    tri_all = raw_settlement.get('tri_all') or (
        [{'combo': raw_settlement.get('tri_combo', ''), 'payout': raw_settlement.get('tri_payout')}]
        if raw_settlement.get('tri_combo') else []
    )
    exa_all = raw_settlement.get('exa_all') or (
        [{'combo': raw_settlement.get('exa_combo', ''), 'payout': raw_settlement.get('exa_payout')}]
        if raw_settlement.get('exa_combo') else []
    )
    trio_all = raw_settlement.get('trio_all') or (
        [{'combo': raw_settlement.get('trio_combo', ''), 'payout': raw_settlement.get('trio_payout')}]
        if raw_settlement.get('trio_combo') else []
    )
    qui_all = raw_settlement.get('qui_all') or (
        [{'combo': raw_settlement.get('qui_combo', ''), 'payout': raw_settlement.get('qui_payout')}]
        if raw_settlement.get('qui_combo') else []
    )

    tri_pay_map = {it['combo']: it.get('payout') for it in tri_all if it.get('combo')}
    exa_pay_map = {it['combo']: it.get('payout') for it in exa_all if it.get('combo')}
    trio_pay_map = {it['combo']: it.get('payout') for it in trio_all if it.get('combo')}
    qui_pay_map = {it['combo']: it.get('payout') for it in qui_all if it.get('combo')}

    tri_top12 = race.get('trifecta_top12') or []
    sq2 = race.get('squeeze_2') or tri_top12[:2]
    dyn = race.get('dynamic_picks') or tri_top12[:4]
    exa_top = race.get('exacta_top6') or race.get('exacta_top4') or []
    trio_top = race.get('trio_top10') or []
    qui_top = race.get('quinella_top6') or []
    upset_picks = race.get('upset_picks') or []

    hit_2 = any(x['combo'] in tri_pay_map for x in sq2[:2])
    hit_dyn = any(x['combo'] in tri_pay_map for x in dyn)
    hit_6 = any(x['combo'] in tri_pay_map for x in tri_top12[:6])
    hit_10 = any(x['combo'] in tri_pay_map for x in tri_top12[:10])
    hit_12 = any(x['combo'] in tri_pay_map for x in tri_top12[:12])
    hit_upset = any(x['combo'] in tri_pay_map for x in upset_picks[:6])
    hit_exa3 = any(x['combo'] in exa_pay_map for x in exa_top[:3])
    hit_exa4 = any(x['combo'] in exa_pay_map for x in exa_top[:4])
    hit_exa6 = any(x['combo'] in exa_pay_map for x in exa_top[:6])
    hit_trio4 = any(x['combo'] in trio_pay_map for x in trio_top[:4])
    hit_trio6 = any(x['combo'] in trio_pay_map for x in trio_top[:6])
    hit_qui4 = any(x['combo'] in qui_pay_map for x in qui_top[:4])
    hit_qui6 = any(x['combo'] in qui_pay_map for x in qui_top[:6])

    hit_rank = next((i for i, x in enumerate(tri_top12, start=1) if x['combo'] in tri_pay_map), None)

    has_tri_pay = any(v is not None for v in tri_pay_map.values())
    merihari6_stake = sum(int(x.get('stake_6pt_1000yen', 0)) for x in tri_top12[:6]) or 1000
    if has_tri_pay:
        merihari6_return: int | None = sum(
            (int(x.get('stake_6pt_1000yen', 0)) * int(tri_pay_map[x['combo']])) // 100
            for x in tri_top12[:6]
            if x['combo'] in tri_pay_map and tri_pay_map[x['combo']] is not None
        )
        merihari6_profit: int | None = merihari6_return - merihari6_stake
        sq2_stake = sum(int(x.get('stake', 500)) for x in sq2[:2]) or 1000
        sq2_return: int | None = sum(
            (int(x.get('stake', 500)) * int(tri_pay_map[x['combo']])) // 100
            for x in sq2[:2]
            if x['combo'] in tri_pay_map and tri_pay_map[x['combo']] is not None
        )
    else:
        merihari6_return = None
        merihari6_profit = None
        sq2_stake = 1000
        sq2_return = None

    has_trio_pay = any(v is not None for v in trio_pay_map.values())
    trio6_return = (
        sum(int(trio_pay_map[x['combo']]) for x in trio_top[:6] if x['combo'] in trio_pay_map and trio_pay_map[x['combo']] is not None)
        if has_trio_pay else None
    )
    has_qui_pay = any(v is not None for v in qui_pay_map.values())
    qui6_return = (
        sum(int(qui_pay_map[x['combo']]) for x in qui_top[:6] if x['combo'] in qui_pay_map and qui_pay_map[x['combo']] is not None)
        if has_qui_pay else None
    )
    has_exa_pay = any(v is not None for v in exa_pay_map.values())
    exa3_return = (
        sum(int(exa_pay_map[x['combo']]) for x in exa_top[:3] if x['combo'] in exa_pay_map and exa_pay_map[x['combo']] is not None)
        if has_exa_pay else None
    )
    exa6_return = (
        sum(int(exa_pay_map[x['combo']]) for x in exa_top[:6] if x['combo'] in exa_pay_map and exa_pay_map[x['combo']] is not None)
        if has_exa_pay else None
    )

    tri_payout_max = max((int(v) for v in tri_pay_map.values() if v is not None), default=None)
    is_big_upset = bool(tri_payout_max is not None and tri_payout_max >= 10000)
    is_mid_upset = bool(tri_payout_max is not None and tri_payout_max >= 3000)

    if hit_2:
        badge, status_kind = '💎 2点絞り的中', 'hit6'
    elif hit_6:
        badge, status_kind = '🎯 6点的中', 'hit6'
    elif hit_10:
        badge, status_kind = '✅ 10点的中', 'hit10'
    elif hit_12:
        badge, status_kind = '✅ 12点的中', 'hit12'
    elif hit_upset:
        badge, status_kind = '💥 穴狙い的中', 'hit_upset'
    elif hit_trio6:
        badge, status_kind = '🎯 3連複6点的中', 'hit_trio'
    elif hit_qui6:
        badge, status_kind = '🎯 2車複6点的中', 'hit_qui'
    elif hit_exa4:
        badge, status_kind = '🎯 2車単的中', 'hit_exa'
    else:
        badge, status_kind = '❌ 不的中', 'miss'

    return {
        **raw_settlement,
        'hit_2': hit_2,
        'hit_dyn': hit_dyn,
        'hit_6': hit_6,
        'hit_10': hit_10,
        'hit_12': hit_12,
        'hit_exa3': hit_exa3,
        'hit_exa4': hit_exa4,
        'hit_exa6': hit_exa6,
        'hit_trio4': hit_trio4,
        'hit_trio6': hit_trio6,
        'hit_qui4': hit_qui4,
        'hit_qui6': hit_qui6,
        'hit_upset': hit_upset,
        'hit_rank': hit_rank,
        'merihari6_stake': merihari6_stake,
        'merihari6_return': merihari6_return,
        'merihari6_profit': merihari6_profit,
        'squeeze2_stake': sq2_stake,
        'squeeze2_return': sq2_return,
        'trio6_return': trio6_return,
        'qui6_return': qui6_return,
        'exa3_return': exa3_return,
        'exa6_return': exa6_return,
        'is_big_upset': is_big_upset,
        'is_mid_upset': is_mid_upset,
        'result_badge': badge,
        'status_kind': status_kind,
    }


def compute_line_bante_profiles(
    card: dict[str, Any],
    tri_ranked: list[tuple[tuple[int, int, int], float]],
    exa_ranked: list[tuple[tuple[int, int], float]],
    *,
    car_to_name: dict[int, str],
    rider_hist_fn: Any = None,
) -> list[dict[str, Any]]:
    """Diagnose every multi-car line's bante (2nd-in-line) chasing ability vs chigire risk.

    Combines exact conditional AI probabilities P(bante top-2/top-3 | leader 1st) with the
    physical chigire risk formula (leader-follower points gap x age factor) and historical
    follower resilience (自力切替型 / 標準マーク型 / 前依存・共倒れ注意).
    """
    if card.get('competition') == 'GIRLS':
        return []
    line_groups = card.get('line_groups') or []
    riders_by_car = {int(r['car']): r for r in (card.get('riders') or [])}
    if not line_groups or not riders_by_car:
        return []

    p_win: dict[int, float] = {}
    p_exa: dict[tuple[int, int], float] = {}
    for (a, b), p in exa_ranked:
        p_win[a] = p_win.get(a, 0.0) + p
        p_exa[(a, b)] = p_exa.get((a, b), 0.0) + p

    p_follow3: dict[tuple[int, int], float] = {}
    for (c1, c2, c3), p in tri_ranked:
        p_follow3[(c1, c2)] = p_follow3.get((c1, c2), 0.0) + p
        p_follow3[(c1, c3)] = p_follow3.get((c1, c3), 0.0) + p

    profiles: list[dict[str, Any]] = []
    for g in line_groups:
        if len(g) < 2:
            continue
        lead_car = int(g[0])
        ban_car = int(g[1])
        lead_r = riders_by_car.get(lead_car) or {}
        ban_r = riders_by_car.get(ban_car) or {}
        ban_name = car_to_name.get(ban_car, '')

        pw = p_win.get(lead_car, 0.0)
        p_ban_win = p_win.get(ban_car, 0.0)
        f2_pct = round(p_exa.get((lead_car, ban_car), 0.0) / pw * 100.0, 1) if pw > 1e-6 else 0.0
        f3_pct = round(p_follow3.get((lead_car, ban_car), 0.0) / pw * 100.0, 1) if pw > 1e-6 else 0.0
        sashi_win_pct = round(p_ban_win * 100.0, 1)
        sashi_alert = bool(sashi_win_pct >= 20.0 or (sashi_win_pct >= 14.0 and p_ban_win >= pw * 0.85))

        l_pts = lead_r.get('points')
        b_pts = ban_r.get('points')
        b_age = ban_r.get('age')
        pts_gap = round(float(l_pts) - float(b_pts), 1) if (l_pts is not None and b_pts is not None) else 0.0
        age_mult = max(0.5, (float(b_age) - 25.0) / 15.0) if (b_age is not None and isfinite(float(b_age))) else 1.0
        chigire_score = max(0.0, pts_gap) * age_mult

        b_hf = rider_hist_fn(ban_name) if callable(rider_hist_fn) else {}
        resilience_full = learned_v3.classify_follower_resilience_ja(b_hf)
        if '自力切替型' in resilience_full:
            res_short, res_type = '自力切替', 'switcher'
        elif '共倒れ' in resilience_full:
            res_short, res_type = '共倒れ注意', 'risk'
        else:
            res_short, res_type = '標準マーク', 'standard'

        hist_hold = b_hf.get('hist_leader_hold_top3_rate') if isinstance(b_hf, dict) else None
        hist_hold_pct = (
            int(round(float(hist_hold) * 100.0))
            if (hist_hold is not None and isfinite(float(hist_hold)))
            else None
        )

        # 3-tier chasing verdict
        if f3_pct >= 68.0 and f2_pct >= 45.0 and chigire_score < 4.0:
            chase_level = 'ok'
            chase_label = '🟢 追走◎'
        elif f3_pct < 48.0 or f2_pct < 26.0 or chigire_score >= 7.5 or (pts_gap >= 5.0 and (b_age or 0) >= 40):
            chase_level = 'risk'
            chase_label = '🔴 千切れ警戒'
        else:
            chase_level = 'mid'
            chase_label = '🟡 追走◯'

        notes: list[str] = []
        if pts_gap >= 3.5:
            notes.append(f'得点-{pts_gap:.1f}')
        elif pts_gap <= -2.0:
            notes.append(f'格上+{abs(pts_gap):.1f}')
        if b_age is not None and int(b_age) >= 44 and pts_gap >= 2.0:
            notes.append(f'{int(b_age)}歳')
        if hist_hold_pct is not None:
            notes.append(f'実績{hist_hold_pct}%')

        trailing: list[dict[str, Any]] = []
        p_line_win = p_win.get(lead_car, 0.0) + p_win.get(ban_car, 0.0)
        front_pts_candidates = [float(x) for x in (l_pts, b_pts) if x is not None and isfinite(float(x))]
        front_pts = max(front_pts_candidates) if front_pts_candidates else None
        for pos_idx in range(2, len(g)):
            t_car = int(g[pos_idx])
            t_r = riders_by_car.get(t_car) or {}
            t_name = car_to_name.get(t_car, '')
            p_t_f3 = p_follow3.get((lead_car, t_car), 0.0) + p_follow3.get((ban_car, t_car), 0.0)
            p_t_f2 = p_exa.get((lead_car, t_car), 0.0) + p_exa.get((ban_car, t_car), 0.0)
            t_f3_pct = round(p_t_f3 / p_line_win * 100.0, 1) if p_line_win > 1e-6 else 0.0
            t_f2_pct = round(p_t_f2 / p_line_win * 100.0, 1) if p_line_win > 1e-6 else 0.0
            tsuki_win_pct = round(p_win.get(t_car, 0.0) * 100.0, 1)
            tsuki_alert = bool(tsuki_win_pct >= 8.0)

            t_pts = t_r.get('points')
            t_age = t_r.get('age')
            t_pts_gap = round(front_pts - float(t_pts), 1) if (front_pts is not None and t_pts is not None) else 0.0
            t_age_mult = max(0.5, (float(t_age) - 25.0) / 15.0) if (t_age is not None and isfinite(float(t_age))) else 1.0
            t_chigire = max(0.0, t_pts_gap) * t_age_mult
            cascade = (chase_level == 'risk')

            if t_f3_pct >= 42.0 and t_chigire < 4.5 and not cascade:
                t_level, t_label = 'ok', '🟢 追走◎'
            elif (
                t_f3_pct < 24.0
                or t_chigire >= 8.0
                or (t_pts_gap >= 5.5 and (t_age or 0) >= 40)
                or (cascade and t_f3_pct < 35.0)
            ):
                t_level, t_label = 'risk', '🔴 千切れ警戒'
            else:
                t_level, t_label = 'mid', '🟡 追走◯'

            t_notes: list[str] = []
            if t_pts_gap >= 3.5:
                t_notes.append(f'得点-{t_pts_gap:.1f}')
            elif t_pts_gap <= -1.5:
                t_notes.append(f'格上+{abs(t_pts_gap):.1f}')
            if t_age is not None and int(t_age) >= 44 and t_pts_gap >= 2.0:
                t_notes.append(f'{int(t_age)}歳')
            if t_f2_pct >= 18.0:
                t_notes.append('ズブ注意')
            if cascade:
                t_notes.append('番手千切れ連動')

            trailing.append({
                'pos': pos_idx + 1,
                'car': t_car,
                'name': t_name,
                'follow2Pct': t_f2_pct,
                'follow3Pct': t_f3_pct,
                'tsukiWinPct': tsuki_win_pct,
                'tsukiAlert': tsuki_alert,
                'ptsGap': t_pts_gap,
                'chaseLevel': t_level,
                'chaseLabel': t_label,
                'note': '・'.join(t_notes),
            })

        profiles.append({
            'line': list(g),
            'leadCar': lead_car,
            'banteCar': ban_car,
            'banteName': ban_name,
            'follow2Pct': f2_pct,
            'follow3Pct': f3_pct,
            'sashiWinPct': sashi_win_pct,
            'sashiAlert': sashi_alert,
            'ptsGap': pts_gap,
            'chaseLevel': chase_level,
            'chaseLabel': chase_label,
            'resLabel': res_short,
            'resFull': resilience_full,
            'resType': res_type,
            'note': '・'.join(notes),
            'trailing': trailing,
        })
    return profiles


def compute_pace_battle_profile(
    card: dict[str, Any],
    *,
    car_to_name: dict[int, str],
    race_signals: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Diagnose front-runner pace battle (先行同士の踏み合い・消耗) vs solo-lead calm pace."""
    riders = card.get('riders') or []
    riders_by_car = {int(r['car']): r for r in riders}
    line_groups = card.get('line_groups') or []
    is_girls = card.get('competition') == 'GIRLS'
    contested = bool(card.get('line_contested'))
    rs = race_signals or {}
    b_clash = float(rs.get('race_leader_b_clash', 0.0) or 0.0)

    candidates: list[dict[str, Any]] = []
    if is_girls or not line_groups:
        for r in riders:
            c = int(r['car'])
            bc = int(r.get('b_count') or 0)
            st = str(r.get('style') or '')
            if bc >= 5 or st == 'NIGE':
                candidates.append({
                    'car': c,
                    'name': car_to_name.get(c, str(r.get('name') or '')),
                    'bCount': bc,
                    'style': st,
                    'lineLen': 1,
                    'pts': float(r.get('points') or 0.0),
                })
    else:
        for g in line_groups:
            if not g:
                continue
            lead_car = int(g[0])
            r = riders_by_car.get(lead_car) or {}
            bc = int(r.get('b_count') or 0)
            st = str(r.get('style') or '')
            if bc >= 5 or st == 'NIGE':
                candidates.append({
                    'car': lead_car,
                    'name': car_to_name.get(lead_car, str(r.get('name') or '')),
                    'bCount': bc,
                    'style': st,
                    'lineLen': len(g),
                    'pts': float(r.get('points') or 0.0),
                })

    candidates.sort(key=lambda x: (-x['bCount'], -x['pts'], x['car']))
    strong_nige = [x for x in candidates if x['bCount'] >= 7 or (x['style'] == 'NIGE' and x['bCount'] >= 4)]
    clash_pct = int(round(min(100.0, max(0.0, b_clash * 100.0))))

    if contested:
        level = 'danger'
        label = '🔴 番手競り・ライン消耗警戒'
        summary = '番手競りで主導権ラインが消耗しやすく、別線強襲・波乱に注意'
    elif (
        b_clash >= 0.35
        or len(strong_nige) >= 3
        or (len(strong_nige) >= 2 and strong_nige[1]['bCount'] >= 10 and b_clash >= 0.22)
    ):
        level = 'danger'
        label = '🔴 先行激突・消耗警戒'
        summary = '先行同士のもがき合い共倒れリスク高 → 中団捲り・追い込み有利'
    elif b_clash >= 0.18 or len(strong_nige) >= 2:
        level = 'warn'
        label = '🟡 先行踏み合い注意'
        summary = '先行候補が複数おり、主導権争いで終盤失速の可能性'
    elif len(strong_nige) == 1:
        level = 'calm'
        label = '🟢 先行1車・マイペース有利'
        summary = '単騎先行ペースで前残り・ライン決着が濃厚'
    else:
        level = 'slow'
        label = '⚪ 先行不在・捲り勝負'
        summary = '積極先行が薄くスローからの瞬発力・捲り勝負'

    return {
        'level': level,
        'label': label,
        'summary': summary,
        'bClashPct': clash_pct,
        'nigeCount': len(strong_nige),
        'runners': [
            {
                'car': x['car'],
                'name': x['name'],
                'bCount': x['bCount'],
                'lineLen': x['lineLen'],
            }
            for x in (strong_nige or candidates)[:3]
        ],
    }


def _norm_rider_key(name: str | None) -> str:
    return re.sub(r'\s+', '', str(name or '')).strip()


def build_rider_comeback_index(
    archive_paths: list[Path],
    target_ymd: str,
) -> dict[str, dict[str, Any]]:
    """Build per-rider layoff / crash-recovery state and personal historical comeback record."""
    import sqlite3

    records: dict[tuple[str, str, int, int], tuple[str, str, int, str, int]] = {}
    for p in archive_paths:
        if not p or not Path(p).exists():
            continue
        try:
            conn = sqlite3.connect(str(p))
            q = (
                "SELECT e.race_date, e.venue_code, e.rno, e.kumiban, e.racer_name, r.rank, r.is_incident "
                "FROM entries e JOIN results r "
                "ON e.race_date = r.race_date AND e.venue_code = r.venue_code "
                "AND e.rno = r.rno AND e.kumiban = r.kumiban "
                "WHERE e.race_date < ? AND e.racer_name IS NOT NULL AND e.racer_name != ''"
            )
            for row in conn.execute(q, (str(target_ymd),)):
                rdate, vcode, rno, kumi, rname, rnk, inc = row
                key = (str(rdate), str(vcode), int(rno), int(kumi))
                rnk_s = str(rnk or '').strip()
                try:
                    r_int = int(rnk_s)
                except Exception:
                    r_int = 99
                is_inc = 1 if (inc == 1 or rnk_s in ('落', '棄', '失', '欠', '故', '妨') or r_int == 99) else 0
                records[key] = (str(rdate), _norm_rider_key(rname), int(rno), rnk_s, is_inc if r_int == 99 or is_inc else 0)
            conn.close()
        except Exception:
            continue

    by_rider: dict[str, list[tuple[str, int, int, int]]] = defaultdict(list)
    for rdate, nkey, rno, rnk_s, is_inc in records.values():
        if not nkey:
            continue
        try:
            r_int = int(rnk_s)
        except Exception:
            r_int = 99
        by_rider[nkey].append((rdate, rno, r_int, is_inc))

    index: dict[str, dict[str, Any]] = {}
    for nkey, starts in by_rider.items():
        starts.sort(key=lambda x: (x[0], x[1]))
        prev_dt: datetime | None = None
        prev_inc = 0
        prev_was_layoff_day1 = False

        crash_n = crash_w1 = crash_w3 = 0
        layoff_n = layoff_w1 = layoff_w3 = 0
        crash_layoff_n = crash_layoff_w1 = crash_layoff_w3 = 0

        for rdate, _rno, r_int, is_inc in starts:
            try:
                cur_dt = datetime.strptime(rdate, '%Y%m%d')
            except Exception:
                continue
            if prev_dt is not None:
                gap = (cur_dt - prev_dt).days
                w1 = 1 if r_int == 1 else 0
                w3 = 1 if r_int <= 3 else 0
                if prev_inc and gap >= 36:
                    crash_layoff_n += 1
                    crash_layoff_w1 += w1
                    crash_layoff_w3 += w3
                if prev_inc and gap >= 1:
                    crash_n += 1
                    crash_w1 += w1
                    crash_w3 += w3
                if (not prev_inc) and gap >= 36:
                    layoff_n += 1
                    layoff_w1 += w1
                    layoff_w3 += w3
                prev_was_layoff_day1 = (gap >= 36)
            else:
                prev_was_layoff_day1 = False
            prev_dt = cur_dt
            prev_inc = is_inc

        if prev_dt is not None:
            index[nkey] = {
                'last_date': prev_dt.strftime('%Y%m%d'),
                'last_incident': int(prev_inc),
                'prev_was_layoff_day1': bool(prev_was_layoff_day1),
                'crash_n': crash_n,
                'crash_w1': crash_w1,
                'crash_w3': crash_w3,
                'layoff_n': layoff_n,
                'layoff_w1': layoff_w1,
                'layoff_w3': layoff_w3,
                'crash_layoff_n': crash_layoff_n,
                'crash_layoff_w1': crash_layoff_w1,
                'crash_layoff_w3': crash_layoff_w3,
            }
    return index


def compute_comeback_diagnostics(
    card: dict[str, Any],
    *,
    car_to_name: dict[int, str],
    top1_car: int | None,
    comeback_index: dict[str, dict[str, Any]],
    target_ymd: str,
) -> list[dict[str, Any]]:
    """Return per-rider injury/crash/layoff comeback diagnostics grounded in 50,820-race study."""
    if not comeback_index:
        return []
    try:
        tgt_dt = datetime.strptime(str(target_ymd), '%Y%m%d')
    except Exception:
        return []

    is_girls = card.get('competition') == 'GIRLS'
    grade_str = str(card.get('grade') or '')
    out: list[dict[str, Any]] = []

    for rider in (card.get('riders') or []):
        car = int(rider.get('car') or 0)
        name = car_to_name.get(car) or str(rider.get('name') or '')
        rec = comeback_index.get(_norm_rider_key(name))
        if not rec:
            continue
        try:
            last_dt = datetime.strptime(rec['last_date'], '%Y%m%d')
        except Exception:
            continue
        gap = (tgt_dt - last_dt).days
        if gap < 1:
            continue

        prev_inc = bool(rec.get('last_incident'))
        prev_l1 = bool(rec.get('prev_was_layoff_day1'))
        rcls = str(rider.get('racer_class') or grade_str or '')
        is_s_class = (not is_girls) and rcls.startswith('S')

        kind = ''
        level = 'ok'
        label = ''
        base_note = ''
        hist_n = hist_w1 = hist_w3 = 0
        hist_prefix = ''

        if prev_inc and gap >= 36:
            kind = 'crash_layoff'
            level = 'danger'
            label = f'🚨 落車＋長期明け({gap}日ぶり)'
            base_note = '5万R基準: 本命1着率-16%と激落ち危険'
            hist_n = int(rec.get('crash_n') or 0)
            hist_w1 = int(rec.get('crash_w1') or 0)
            hist_w3 = int(rec.get('crash_w3') or 0)
            hist_prefix = '個人落車明け'
        elif gap >= 61:
            kind = 'long_layoff'
            level = 'warn'
            label = f'⚠️ 超長期欠場明け({gap}日ぶり)'
            base_note = '5万R基準: 2ヶ月超ブランクは1着率-14%'
            hist_n = int(rec.get('layoff_n') or 0)
            hist_w1 = int(rec.get('layoff_w1') or 0)
            hist_w3 = int(rec.get('layoff_w3') or 0)
            hist_prefix = '個人長期明け'
        elif prev_inc:
            kind = 'crash_recent'
            level = 'warn'
            label = f'🩹 前走落車/事故明け({gap}日ぶり)'
            base_note = '5万R基準: 前走落車明けは1着率-6.5%'
            hist_n = int(rec.get('crash_n') or 0)
            hist_w1 = int(rec.get('crash_w1') or 0)
            hist_w3 = int(rec.get('crash_w3') or 0)
            hist_prefix = '個人落車明け'
        elif gap >= 36 and is_s_class:
            kind = 'layoff_s'
            level = 'warn'
            label = f'⚠️ S級長期明け({gap}日ぶり)'
            base_note = '5万R基準: S級の長期明けは1着率-12%'
            hist_n = int(rec.get('layoff_n') or 0)
            hist_w1 = int(rec.get('layoff_w1') or 0)
            hist_w3 = int(rec.get('layoff_w3') or 0)
            hist_prefix = '個人長期明け'
        elif gap >= 36:
            kind = 'layoff_fresh'
            level = 'ok'
            label = f'🟢 事故なし復帰戦({gap}日ぶり)'
            base_note = '5万R基準: 事故なし休養明けはフレッシュ好走傾向'
            hist_n = int(rec.get('layoff_n') or 0)
            hist_w1 = int(rec.get('layoff_w1') or 0)
            hist_w3 = int(rec.get('layoff_w3') or 0)
            hist_prefix = '個人長期明け'
        elif prev_l1 and gap <= 3:
            kind = 'comeback_day2'
            level = 'warn'
            label = '🟡 復帰2走目(疲れ注意)'
            base_note = '5万R基準: 復帰初戦より2走目に疲れが出やすい'
            hist_n = int(rec.get('layoff_n') or 0)
            hist_w1 = int(rec.get('layoff_w1') or 0)
            hist_w3 = int(rec.get('layoff_w3') or 0)
            hist_prefix = '個人長期明け'
        else:
            continue

        if hist_n >= 2:
            w3_rate = hist_w3 / hist_n
            w1_rate = hist_w1 / hist_n
            if w1_rate >= 0.45 or w3_rate >= 0.65:
                type_tag = '復帰強い型'
            elif w3_rate <= 0.35:
                type_tag = '復帰脆い型'
            else:
                type_tag = '復帰標準型'
            detail = f'{hist_prefix} {hist_w1}/{hist_n}勝(3着内{hist_w3})・{type_tag}'
        elif hist_n == 1:
            detail = f'{hist_prefix} 1走({hist_w1}勝/3着内{hist_w3})・{base_note}'
        else:
            detail = base_note

        out.append({
            'car': car,
            'name': name,
            'isAxis': bool(top1_car is not None and car == int(top1_car)),
            'kind': kind,
            'level': level,
            'gapDays': int(gap),
            'label': label,
            'detail': detail,
            'histN': hist_n,
            'histW1': hist_w1,
            'histW3': hist_w3,
        })

    lvl_ord = {'danger': 0, 'warn': 1, 'ok': 2}
    out.sort(key=lambda x: (0 if x['isAxis'] else 1, lvl_ord.get(x['level'], 9), x['car']))
    return out


def extract_kdreams_rider_comments(rhtml: str) -> dict[int, str]:
    """Extract per-car tactical rider comments directly from already-fetched kdreams racedetail HTML."""
    out: dict[int, str] = {}
    if not rhtml:
        return out
    try:
        soup = BeautifulSoup(rhtml, 'html.parser')
        for tr in soup.find_all('tr'):
            c_td = tr.find('td', class_='comment')
            if not c_td:
                continue
            num_td = tr.find('td', class_='num')
            if not num_td:
                continue
            m = re.search(r'(\d+)', num_td.get_text(strip=True))
            if not m:
                continue
            car = int(m.group(1))
            txt = re.sub(r'\s+', ' ', c_td.get_text(' ', strip=True)).strip()
            if txt and not re.fullmatch(r'[-―－ー\s]+', txt):
                out[car] = txt
    except Exception:
        pass
    return out


def extract_kdreams_current_meet_form(rhtml: str) -> dict[int, dict[str, Any]]:
    """Extract per-car current-meeting results (runs, last_rank, best_rank, last_agari, inc) from kdreams HTML."""
    out: dict[int, dict[str, Any]] = {}
    if not rhtml or '今場所成績' not in rhtml:
        return out
    try:
        soup = BeautifulSoup(rhtml, 'html.parser')
        for tbl in soup.find_all('table'):
            hdr = tbl.get_text(' ', strip=True)
            if '今場所成績' not in hdr and '着順/上り' not in hdr:
                continue
            for tr in tbl.find_all('tr'):
                num_td = tr.find('td', class_='num')
                if not num_td:
                    continue
                m_car = re.search(r'(\d+)', num_td.get_text(strip=True))
                if not m_car:
                    continue
                car = int(m_car.group(1))
                row_txt = tr.get_text(' ', strip=True)
                # Match tokens like "2着11.9" or "1着 11.4" or "落" / "失" / "棄"
                hits = re.findall(r'([1-9])着\s*(\d{2}\.\d)?', row_txt)
                inc = any(k in row_txt for k in ('落', '失', '棄'))
                if not hits and not inc:
                    continue
                ranks = [int(r) for r, _ in hits]
                agaris = [float(a) for _, a in hits if a and 7.0 < float(a) < 25.0]
                out[car] = {
                    'runs': len(ranks) + (1 if (inc and not ranks) else 0),
                    'last_rank': ranks[-1] if ranks else None,
                    'best_rank': min(ranks) if ranks else None,
                    'last_agari': agaris[-1] if agaris else None,
                    'inc': inc,
                }
            if out:
                break
    except Exception:
        pass
    return out


def parse_netkeirin_entry_fallback(
    html: str,
    active_cars: list[int],
    *,
    is_girls: bool = False,
) -> dict[str, Any]:
    """Extract fallback line predictions and per-car comments from netkeirin entry HTML."""
    result: dict[str, Any] = {
        'line_groups': None,
        'line_contested': False,
        'contested_groups': [],
        'contested_cars': [],
        'comments': {},
    }
    if not html:
        return result
    try:
        soup = BeautifulSoup(html, 'html.parser')
        cars_sorted = sorted(int(c) for c in active_cars)
        cars_set = set(cars_sorted)

        # 1. Rider comments from RaceCard table rows
        comments: dict[int, str] = {}
        for tr in soup.find_all('tr'):
            tds = tr.find_all(['th', 'td'], recursive=False)
            if len(tds) < 6:
                continue
            # Find car number in first 3 cells
            car = None
            for cell in tds[:3]:
                cls_s = ' '.join(cell.get('class') or []).lower()
                t = re.sub(r'\s+', '', cell.get_text(strip=True))
                if ('car' in cls_s or 'umaban' in cls_s or 'syaban' in cls_s) and re.fullmatch(r'[1-9]', t):
                    car = int(t)
                    break
            if car is None and len(tds) >= 15:
                t1 = re.sub(r'\s+', '', tds[1].get_text(strip=True))
                if re.fullmatch(r'[1-9]', t1):
                    car = int(t1)
            if car is None or car not in cars_set:
                continue
            # Find comment cell
            c_txt = ''
            for cell in reversed(tds):
                cls_s = ' '.join(cell.get('class') or []).lower()
                if 'comment' in cls_s or 'coment' in cls_s:
                    c_txt = re.sub(r'\s+', ' ', cell.get_text(' ', strip=True)).strip()
                    break
            if not c_txt and len(tds) >= 18:
                cand = re.sub(r'\s+', ' ', tds[-1].get_text(' ', strip=True)).strip()
                if cand and not re.fullmatch(r'[\d.%+\-―－ー\s]+', cand) and len(cand) <= 120:
                    c_txt = cand
            if c_txt and not re.fullmatch(r'[-―－ー\s]+', c_txt):
                comments[car] = c_txt
        result['comments'] = comments

        # 2. Line predictions from 並び予想 container (men's races only)
        if is_girls:
            result['line_groups'] = [[c] for c in cars_sorted]
            return result

        line_box = None
        for sel in (
            '.Line_Prediction', '.LinePrediction', '.Predict_Line',
            '.LineBox', '.Line_Box', '[class*="LinePredict"]', '[class*="Formation"]',
        ):
            found = soup.select_one(sel)
            if found:
                line_box = found
                break
        if line_box is None:
            for hdr in soup.find_all(['h2', 'h3', 'h4', 'dt', 'p', 'div']):
                if hdr.get_text(strip=True) == '並び予想':
                    sib = hdr.find_next_sibling()
                    if sib:
                        line_box = sib
                        break
                    if hdr.parent:
                        line_box = hdr.parent
                        break

        if line_box is not None:
            box_txt = line_box.get_text(' ', strip=True)
            is_contested = ('競り' in box_txt) or bool(line_box.select('[class*="seri"], [class*="Seri"], [class*="Contest"]'))
            groups: list[list[int]] = []
            contested_cars: set[int] = set()

            # Group containers are typically <ul> or direct child <div>/<dl> blocks
            grp_nodes = line_box.select('ul, .Line_Group, .LineGroup, [class*="LineItem"]')
            if not grp_nodes:
                grp_nodes = [ch for ch in line_box.find_all(['div', 'dl', 'p'], recursive=False)]
            for gn in grp_nodes:
                g_cars: list[int] = []
                items = gn.find_all(['li', 'dd', 'span'], recursive=True)
                if not items:
                    items = [gn]
                seen_local: set[int] = set()
                for it in items:
                    it_txt = re.sub(r'\s+', ' ', it.get_text(' ', strip=True)).strip()
                    m = re.match(r'^([1-9])(?:\s|\D|$)', it_txt)
                    if m:
                        c = int(m.group(1))
                        if c in cars_set and c not in seen_local:
                            seen_local.add(c)
                            g_cars.append(c)
                            it_cls = ' '.join(it.get('class') or []).lower()
                            if '競' in it_txt or 'seri' in it_cls:
                                contested_cars.add(c)
                if g_cars:
                    groups.append(g_cars)

            flat = [c for g in groups for c in g]
            if sorted(flat) == cars_sorted:
                if is_contested or contested_cars:
                    result['line_contested'] = True
                    result['contested_groups'] = groups
                    result['contested_cars'] = sorted(contested_cars)
                else:
                    result['line_groups'] = groups
    except Exception:
        pass
    return result


def fetch_netkeirin_fallback(rid: str, active_cars: list[int], *, is_girls: bool = False) -> dict[str, Any]:
    """Fetch netkeirin entry page for a single race as fallback when kdreams lacks lines or comments."""
    url = f'https://keirin.netkeiba.com/race/entry/?race_id={rid}'
    try:
        status, raw, ctype = wt_provider.fetch_bytes_via_jp_relay(
            url, accept='text/html,*/*;q=0.8', referer='https://keirin.netkeiba.com/', timeout=12.0
        )
        if status != 200 or not raw:
            print(f'NETKEIRIN_FETCH_ERR {rid}: status={status}', flush=True)
            return {'line_groups': None, 'line_contested': False, 'contested_groups': [], 'contested_cars': [], 'comments': {}}
        ctype = ctype.lower()
        head_ascii = raw[:2048].decode('ascii', 'ignore').lower()
        enc = 'utf-8'
        if 'euc-jp' in ctype or 'euc_jp' in ctype or 'euc-jp' in head_ascii or 'euc_jp' in head_ascii:
            enc = 'euc_jp'
        elif 'shift_jis' in ctype or 'sjis' in ctype or 'shift_jis' in head_ascii:
            enc = 'cp932'
        html = raw.decode(enc, 'ignore')
        if '並び予想' not in html and '出走表' not in html and enc != 'euc_jp':
            alt = raw.decode('euc_jp', 'ignore')
            if '並び予想' in alt or '出走表' in alt:
                html = alt
        return parse_netkeirin_entry_fallback(html, active_cars, is_girls=is_girls)
    except Exception as exc:
        print(f'NETKEIRIN_FETCH_ERR {rid}: {exc!r}', flush=True)
        return {'line_groups': None, 'line_contested': False, 'contested_groups': [], 'contested_cars': [], 'comments': {}}


def _backfill_missing_lines_from_netkeirin(all_races: list[dict[str, Any]]) -> int:
    """Directly fetch netkeirin lines and comments for any non-girls race still missing lines or comments."""
    targets = []
    for r in all_races:
        if r.get('is_girls'):
            continue
        missing_lines = (not r.get('line_groups')) and (not r.get('line_contested'))
        charts = r.get('rider_charts') or []
        missing_comments = bool(charts) and all(
            (not c.get('comment')) or re.fullmatch(r'[-―－ー\s]+', str(c.get('comment')))
            for c in charts
        )
        if missing_lines or missing_comments:
            cars = sorted(int(w['car']) for w in (r.get('win_probs') or []) if w.get('car'))
            if not cars:
                cars = sorted(int(c['car']) for c in charts if c.get('car'))
            if len(cars) >= 4 and r.get('race_id'):
                targets.append((r, cars, missing_lines))
    if not targets:
        return 0

    updated = 0
    def _one(item):
        r_obj, cars_l, miss_l = item
        return r_obj, miss_l, fetch_netkeirin_fallback(str(r_obj['race_id']), cars_l, is_girls=False)

    with ThreadPoolExecutor(max_workers=3) as pool:
        for r_obj, miss_l, nk in pool.map(_one, targets):
            changed = False
            if miss_l:
                if nk.get('line_contested'):
                    r_obj['line_contested'] = True
                    r_obj['contested_groups'] = nk.get('contested_groups') or []
                    r_obj['contested_cars'] = nk.get('contested_cars') or []
                    changed = True
                elif nk.get('line_groups'):
                    r_obj['line_groups'] = nk['line_groups']
                    changed = True
            nk_c = nk.get('comments') or {}
            if nk_c and r_obj.get('rider_charts'):
                for ch in r_obj['rider_charts']:
                    c_no = int(ch.get('car') or 0)
                    cur_c = str(ch.get('comment') or '').strip()
                    if c_no in nk_c and (not cur_c or re.fullmatch(r'[-―－ー\s]+', cur_c)):
                        ch['comment'] = nk_c[c_no]
                        changed = True
            if changed:
                updated += 1
    return updated


def build_rider_chart_index(
    archive_paths: list[Path],
    target_ymd: str,
) -> dict[str, Any]:
    """Build per-rider real historical stats for rider charts (recent 7, bank affinity, kimarite, pace battle, giant-killing, H2H, class averages)."""
    import sqlite3

    # Deduplicated race-rider rows: key=(race_date, venue_code, rno, kumiban)
    rows_by_race: dict[tuple[str, str, int], list[tuple[int, str, str, float | None, str, int, str, str, int, int | None, int | None]]] = defaultdict(list)
    seen_keys: set[tuple[str, str, int, int]] = set()
    class_pts_sum: dict[str, float] = defaultdict(float)
    class_pts_cnt: dict[str, int] = defaultdict(int)

    for p in archive_paths:
        if not p or not Path(p).exists():
            continue
        try:
            conn = sqlite3.connect(str(p))
            q = (
                "SELECT e.race_date, e.venue_code, e.rno, e.kumiban, e.racer_name, "
                "e.racer_class, e.keisoku_tokuten, r.rank, r.is_incident, r.sb_mark, "
                "ra.kimarite, ra.is_girls, lp.line_no, lp.line_size "
                "FROM entries e "
                "JOIN results r ON e.race_date=r.race_date AND e.venue_code=r.venue_code AND e.rno=r.rno AND e.kumiban=r.kumiban "
                "LEFT JOIN races ra ON e.race_date=ra.race_date AND e.venue_code=ra.venue_code AND e.rno=ra.rno "
                "LEFT JOIN line_predictions lp ON e.race_date=lp.race_date AND e.venue_code=lp.venue_code AND e.rno=lp.rno AND e.kumiban=lp.kumiban "
                "WHERE e.race_date < ? AND e.racer_name IS NOT NULL AND e.racer_name != ''"
            )
            for row in conn.execute(q, (str(target_ymd),)):
                rdate, vcode, rno, kumi, rname, rcls, pts, rnk, inc, sb, kima, is_g, lno, lsize = row
                key = (str(rdate), str(vcode), int(rno), int(kumi))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                nkey = _norm_rider_key(rname)
                if not nkey:
                    continue
                rcls_s = str(rcls or '').strip()
                pts_f = float(pts) if pts is not None else None
                if rcls_s and pts_f is not None and pts_f > 30.0:
                    class_pts_sum[rcls_s] += pts_f
                    class_pts_cnt[rcls_s] += 1
                rows_by_race[(str(rdate), str(vcode), int(rno))].append((
                    int(kumi), nkey, rcls_s, pts_f, str(rnk or '').strip(),
                    int(inc or 0), str(sb or '').strip(), str(kima or '').strip(),
                    int(is_g or 0), (int(lno) if lno is not None else None), (int(lsize) if lsize is not None else None),
                ))
            conn.close()
        except Exception:
            continue

    class_avg_pts = {
        k: round(class_pts_sum[k] / class_pts_cnt[k], 2)
        for k in class_pts_cnt if class_pts_cnt[k] >= 20
    }

    riders: dict[str, dict[str, Any]] = {}
    h2h: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])  # [n, wins_for_first]

    def _get_r(nkey: str) -> dict[str, Any]:
        rec = riders.get(nkey)
        if rec is None:
            rec = {
                'recent': [],          # list of (rdate, rno, rnk_str)
                'n': 0, 'w1': 0, 'w2': 0, 'w3': 0,
                'venue': defaultdict(lambda: [0, 0, 0]),  # vcode -> [n, w1, w3]
                'kima': defaultdict(int),                 # 逃/捲/差/マ
                'pace': [0, 0, 0],     # [n, w1, w3] when riding with B (front pace battle)
                'gk': [0, 0, 0],       # [n, w1, w3] giant-killing (pts rank >= 4)
                'solo': [0, 0, 0],     # [n, w1, w3] men's solo (line_size == 1)
                'bessen': [0, 0, 0],   # [n, w1, w3] rival-line & pts rank >= 3
                'himo': [0, 0],        # [n, w23] low-ranked (pts rank >= 4) finishing 2nd or 3rd
                'f7': [0, 0],          # [n, w3] 7-car field
                'f9': [0, 0],          # [n, w3] 9-car field
            }
            riders[nkey] = rec
        return rec

    for (rdate, vcode, rno), rlist in sorted(rows_by_race.items()):
        fsize = len(rlist)
        if fsize < 4:
            continue
        pts_vals = sorted([x[3] if x[3] is not None else -1.0 for x in rlist], reverse=True)
        rank3_thresh = pts_vals[2] if len(pts_vals) >= 3 else -1.0
        rank4_thresh = pts_vals[3] if len(pts_vals) >= 4 else -1.0
        top_row = max(rlist, key=lambda x: x[3] if x[3] is not None else -1.0)
        fav_line = top_row[9]

        finishers: list[tuple[str, int]] = []
        for kumi, nkey, rcls_s, pts_f, rnk_s, inc, sb, kima, is_g, lno, lsize in rlist:
            try:
                r_int = int(rnk_s)
            except Exception:
                r_int = 99
            rec = _get_r(nkey)
            rec['recent'].append((rdate, rno, rnk_s if rnk_s else ('落' if inc else '-')))
            w1 = 1 if r_int == 1 else 0
            w2 = 1 if r_int <= 2 else 0
            w3 = 1 if r_int <= 3 else 0
            w23 = 1 if r_int in (2, 3) else 0
            rec['n'] += 1; rec['w1'] += w1; rec['w2'] += w2; rec['w3'] += w3
            vs = rec['venue'][vcode]
            vs[0] += 1; vs[1] += w1; vs[2] += w3
            if w1 and kima:
                for kk in ('逃', '捲', '差', 'マ'):
                    if kk in kima:
                        rec['kima'][kk] += 1
                        break
            if 'B' in sb:
                rec['pace'][0] += 1; rec['pace'][1] += w1; rec['pace'][2] += w3
            if pts_f is not None and rank4_thresh > 0 and pts_f <= rank4_thresh:
                rec['gk'][0] += 1; rec['gk'][1] += w1; rec['gk'][2] += w3
                rec['himo'][0] += 1; rec['himo'][1] += w23
            is_mens = (is_g == 0) and (not rcls_s.startswith('L'))
            if is_mens and lsize == 1:
                rec['solo'][0] += 1; rec['solo'][1] += w1; rec['solo'][2] += w3
            if is_mens and lno is not None and fav_line is not None and lno != fav_line and (lsize or 0) >= 2 and pts_f is not None and rank3_thresh > 0 and pts_f <= rank3_thresh:
                rec['bessen'][0] += 1; rec['bessen'][1] += w1; rec['bessen'][2] += w3
            if fsize <= 7:
                rec['f7'][0] += 1; rec['f7'][1] += w3
            elif fsize >= 9:
                rec['f9'][0] += 1; rec['f9'][1] += w3
            if r_int < 99:
                finishers.append((nkey, r_int))

        # Record pairwise H2H among finishers in this race
        nf = len(finishers)
        for i in range(nf):
            na, ra = finishers[i]
            for j in range(i + 1, nf):
                nb, rb = finishers[j]
                if na == nb or ra == rb:
                    continue
                if na < nb:
                    st_pair = h2h[(na, nb)]
                    st_pair[0] += 1
                    if ra < rb:
                        st_pair[1] += 1
                else:
                    st_pair = h2h[(nb, na)]
                    st_pair[0] += 1
                    if rb < ra:
                        st_pair[1] += 1

    # Keep only last 7 finishes (newest first) per rider
    for rec in riders.values():
        rec['recent'].sort(key=lambda x: (x[0], x[1]), reverse=True)
        rec['recent'] = [x[2] for x in rec['recent'][:7]]

    return {
        'class_avg_pts': class_avg_pts,
        'riders': riders,
        'h2h': h2h,
    }


def compute_race_rider_charts(
    card: dict[str, Any],
    *,
    entries: list[Any],
    vcode: str,
    vname: str,
    tri_base: dict[tuple[int, int, int], float],
    line_bante_profiles: list[dict[str, Any]],
    comeback_diagnostics: list[dict[str, Any]],
    comments_by_car: dict[int, str],
    chart_index: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build per-rider full chart objects for every active car in a race."""
    riders_in_card = card.get('riders') or []
    active_cars = [int(r['car']) for r in riders_in_card]
    fsize = len(active_cars)
    if not fsize:
        return []

    # Entry metadata map by car
    entry_meta: dict[int, dict[str, Any]] = {}
    for e in (entries or []):
        c = int(e[4])
        entry_meta[c] = {
            'name': str(e[6] or '').strip(),
            'pref': str(e[8] or '').strip(),
            'age': int(e[9]) if e[9] is not None else None,
            'kyu': str(e[10] or '').strip(),
            'cls': str(e[11] or '').strip(),
            'styleJa': str(e[12] or '').strip(),
            'pts': float(e[14]) if e[14] is not None else None,
            'mark': str(e[18] or '').strip(),
        }

    # Exact v4.2 AI probabilities for 1st, 2nd, 3rd place per car from tri_base
    p_place = {c: [0.0, 0.0, 0.0] for c in active_cars}
    for (c1, c2, c3), p in (tri_base or {}).items():
        pf = float(p)
        if c1 in p_place: p_place[c1][0] += pf
        if c2 in p_place: p_place[c2][1] += pf
        if c3 in p_place: p_place[c3][2] += pf

    # Line role per car
    line_role: dict[int, str] = {}
    for g in (card.get('line_groups') or []):
        if len(g) == 1:
            line_role[int(g[0])] = '単騎'
        else:
            for idx_g, c_g in enumerate(g):
                line_role[int(c_g)] = '先行' if idx_g == 0 else ('番手' if idx_g == 1 else f'{idx_g + 1}番手')

    # Map bante diagnostics & comeback diagnostics by car
    bante_by_car: dict[int, dict[str, Any]] = {}
    for bp in (line_bante_profiles or []):
        bante_by_car[int(bp['banteCar'])] = bp
        for tr in (bp.get('trailing') or []):
            bante_by_car[int(tr['car'])] = tr
    comeback_by_car = {int(cb['car']): cb for cb in (comeback_diagnostics or [])}

    # Field average points & top-1 AI car (for H2H reference)
    pts_list = [float(r['points']) for r in riders_in_card if r.get('points') is not None]
    field_avg_pts = (sum(pts_list) / len(pts_list)) if pts_list else 0.0
    top1_car = max(active_cars, key=lambda c: p_place[c][0])
    top2_car = max([c for c in active_cars if c != top1_car], key=lambda c: p_place[c][0]) if fsize >= 2 else top1_car

    class_avg = chart_index.get('class_avg_pts') or {}
    r_idx = chart_index.get('riders') or {}
    h2h_map = chart_index.get('h2h') or {}

    charts: list[dict[str, Any]] = []
    for r in sorted(riders_in_card, key=lambda x: int(x['car'])):
        car = int(r['car'])
        em = entry_meta.get(car) or {}
        name = em.get('name') or f'{car}番'
        nkey = _norm_rider_key(name)
        hrec = r_idx.get(nkey) or {}
        cls_s = em.get('cls') or str(r.get('rider_class') or '')
        style_ja = em.get('styleJa') or ''
        pts = em.get('pts') if em.get('pts') is not None else r.get('points')
        b_cnt = int(r.get('b_count') or 0)
        role = line_role.get(car, '単騎')
        comment = comments_by_car.get(car, '')

        # 1st..Nth probability distribution (exact v4.2 for 1st/2nd/3rd, smooth tail for 4th..Nth)
        p1, p2_exact, p3_exact = p_place[car]
        p_top2 = min(0.999, p1 + p2_exact)
        p_top3 = min(0.999, p1 + p2_exact + p3_exact)
        rem_p = max(0.0, 1.0 - p_top3)
        tail_n = max(1, fsize - 3)
        # Weight tail gently toward 4th/5th for stronger riders, 6th/7th for weaker riders
        tail_weights = [max(0.2, 1.0 + (p_top3 - 0.35) * (0.6 - 0.3 * i)) for i in range(tail_n)]
        tw_sum = sum(tail_weights) or 1.0
        rank_dist = [round(p1 * 100, 1), round(p2_exact * 100, 1), round(p3_exact * 100, 1)]
        for tw in tail_weights:
            rank_dist.append(round(rem_p * (tw / tw_sum) * 100, 1))

        # Real historical metrics
        recent = list(hrec.get('recent') or [])
        v_arr = (hrec.get('venue') or {}).get(str(vcode)) or [0, 0, 0]
        v_n, v_w1, v_w3 = int(v_arr[0]), int(v_arr[1]), int(v_arr[2])
        v_top3_pct = round(v_w3 / v_n * 100, 1) if v_n > 0 else None

        kima = hrec.get('kima') or {}
        k_nige = int(kima.get('逃', 0))
        k_mak = int(kima.get('捲', 0))
        k_sashi = int(kima.get('差', 0))
        k_mark = int(kima.get('マ', 0))
        k_tot = k_nige + k_mak + k_sashi + k_mark

        # 6-axis radar (0..100, 100% real data)
        # [先行力, 捲り, 差し, 現在の調子, バンク相性, 戦術対応]
        sc_senko = min(98, max(18, int(22 + b_cnt * 4.5 + (k_nige / max(1, k_tot)) * 35 + (15 if style_ja == '逃' else 0))))
        sc_makuri = min(98, max(20, int(28 + (k_mak / max(1, k_tot)) * 55 + (18 if style_ja in ('逃', '両') else 0) + min(15, float(r.get('win_rate') or 0) * 0.3))))
        sc_sashi = min(98, max(20, int(28 + ((k_sashi + k_mark) / max(1, k_tot)) * 55 + (20 if style_ja == '追' else (10 if style_ja == '両' else 0)))))

        # Recent form from last 7 finishes
        recent_nums = []
        for rk_s in recent:
            try:
                recent_nums.append(int(rk_s))
            except Exception:
                recent_nums.append(fsize)
        if recent_nums:
            avg_rnk = sum(recent_nums) / len(recent_nums)
            sc_form = min(98, max(18, int(105 - avg_rnk * 12.5)))
        else:
            sc_form = min(95, max(25, int(35 + float(r.get('top3_rate') or 30) * 0.65)))

        sc_bank = min(98, max(22, int(25 + (v_top3_pct * 0.72)))) if (v_n >= 3 and v_top3_pct is not None) else min(90, max(35, int(42 + float(r.get('top3_rate') or 35) * 0.45)))

        bp = bante_by_car.get(car)
        if bp:
            sc_tactic = min(98, max(22, int(20 + float(bp.get('follow3Pct') or 55) * 0.8)))
        else:
            sc_tactic = min(95, max(30, int(40 + p_top3 * 55)))

        # Special Skill Tags (user's exact wishlist!)
        skills: list[dict[str, str]] = []
        # 1. 同級突出 (Class standout)
        c_avg = class_avg.get(cls_s)
        pts_vs_cls = (pts - c_avg) if (pts is not None and c_avg is not None) else None
        pts_vs_fld = (pts - field_avg_pts) if (pts is not None and field_avg_pts > 0) else None
        if pts_vs_cls is not None and pts_vs_cls >= 4.5:
            skills.append({'lbl': f'👑 同級突出(+{pts_vs_cls:.1f}点)', 'cls': 'ok'})
        elif pts_vs_fld is not None and pts_vs_fld >= 4.0:
            skills.append({'lbl': f'👑 格違い(平均+{pts_vs_fld:.1f}点)', 'cls': 'ok'})

        # 2. 踏み合い強い / 消耗型
        pace_n, pace_w1, pace_w3 = hrec.get('pace') or [0, 0, 0]
        if pace_n >= 4:
            p3_r = pace_w3 / pace_n * 100
            if p3_r >= 60:
                skills.append({'lbl': f'🔥 踏み合い強い(B時3連対{p3_r:.0f}%)', 'cls': 'ok'})
            elif p3_r <= 35:
                skills.append({'lbl': f'💧 踏み合い消耗(B時{p3_r:.0f}%)', 'cls': 'warn'})

        # 3. 千切れ耐性 & 突き抜け
        if bp:
            if bp.get('chaseLevel') == 'risk':
                skills.append({'lbl': f'⚠️ 千切れ注意(追走{bp.get("follow3Pct", 0):.0f}%)', 'cls': 'err'})
            elif bp.get('chaseLevel') == 'ok' and float(bp.get('follow3Pct') or 0) >= 72:
                skills.append({'lbl': f'🧲 鉄壁追走({bp.get("follow3Pct", 0):.0f}%)', 'cls': 'ok'})
            if bp.get('sashiAlert'):
                skills.append({'lbl': f'⚡ 番手差し逆転({bp.get("sashiWinPct", 0):.0f}%)', 'cls': 'purple'})
            if bp.get('tsukinukeAlert'):
                skills.append({'lbl': f'⚡ 3番手突抜警戒({bp.get("tsukinukeWinPct", 0):.0f}%)', 'cls': 'purple'})

        # 4. 自力突破型
        if (k_nige + k_mak) >= 3 and (k_nige + k_mak) / max(1, k_tot) >= 0.75:
            skills.append({'lbl': f'🚀 自力突破型(逃{k_nige}・捲{k_mak})', 'cls': 'primary'})
        elif role == '単騎' and style_ja in ('逃', '両') and p_top3 >= 0.25:
            skills.append({'lbl': '🎯 単騎自力一撃', 'cls': 'purple'})

        # 5. 格上食い (Giant-killing when pts rank >= 4th)
        gk_n, gk_w1, gk_w3 = hrec.get('gk') or [0, 0, 0]
        if gk_n >= 5:
            gk3 = gk_w3 / gk_n * 100
            if gk3 >= 38:
                skills.append({'lbl': f'💥 格上食い(下位評価3着内{gk3:.0f}%)', 'cls': 'purple'})

        # 5b. 単騎職人 / 別線キラー / ヒモ穴職人 (line-aware dark-horse specialists)
        is_girls_race = card.get('competition') == 'GIRLS'
        fav_line_cars: set[int] = set()
        for g in (card.get('line_groups') or []):
            if top1_car in [int(x) for x in g]:
                fav_line_cars = {int(x) for x in g}
                break
        is_bessen_today = (not is_girls_race) and (role != '単騎') and (car not in fav_line_cars)

        solo_n, solo_w1, solo_w3 = hrec.get('solo') or [0, 0, 0]
        bessen_n, bessen_w1, bessen_w3 = hrec.get('bessen') or [0, 0, 0]
        himo_n, himo_w23 = hrec.get('himo') or [0, 0]

        dh_alert: dict[str, Any] | None = None
        if (not is_girls_race) and solo_n >= 4 and (solo_w3 / solo_n) >= 0.42:
            s3 = solo_w3 / solo_n * 100
            s1 = solo_w1 / solo_n * 100
            skills.append({'lbl': f'🎯 単騎職人(3着内{s3:.0f}%・1着{s1:.0f}%)', 'cls': 'purple'})
            if role == '単騎':
                dh_alert = {
                    'tag': '🎯 単騎穴候補',
                    'detail': f'単騎{solo_n}走で1着{s1:.0f}%・3着内{s3:.0f}%（単騎でも残る職人）',
                    'score': round(s3 + s1 * 0.5, 1),
                }
        if (not is_girls_race) and bessen_n >= 5 and (bessen_w3 / bessen_n) >= 0.45:
            b3 = bessen_w3 / bessen_n * 100
            b1 = bessen_w1 / bessen_n * 100
            skills.append({'lbl': f'⚔️ 別線キラー(3着内{b3:.0f}%・1着{b1:.0f}%)', 'cls': 'purple'})
            if is_bessen_today and car != top1_car and (dh_alert is None or (b3 + b1 * 0.5) > dh_alert['score']):
                dh_alert = {
                    'tag': '⚔️ 別線穴候補',
                    'detail': f'本命別線{bessen_n}走で1着{b1:.0f}%・3着内{b3:.0f}%（別線から突っ込む）',
                    'score': round(b3 + b1 * 0.5, 1),
                }
        if himo_n >= 6 and (himo_w23 / himo_n) >= 0.32:
            h23 = himo_w23 / himo_n * 100
            skills.append({'lbl': f'🕳️ ヒモ穴職人(2・3着{h23:.0f}%)', 'cls': 'warn'})
            if car != top1_car and dh_alert is None and h23 >= 34:
                dh_alert = {
                    'tag': '🕳️ ヒモ穴候補',
                    'detail': f'下位評価{himo_n}走で2・3着{h23:.0f}%（3連単のヒモ注意）',
                    'score': round(h23, 1),
                }

        # 6. 7車立て巧者 (Midnight/7-car specialist)
        f7_n, f7_w3 = hrec.get('f7') or [0, 0]
        if fsize <= 7 and f7_n >= 8 and (f7_w3 / f7_n) >= 0.60:
            skills.append({'lbl': f'🌙 7車巧者({f7_w3/f7_n*100:.0f}%)', 'cls': 'primary'})

        # 7. Comeback / Crash recovery tag
        cb = comeback_by_car.get(car)
        if cb:
            skills.append({'lbl': cb['label'], 'cls': 'err' if cb['level'] == 'danger' else ('warn' if cb['level'] == 'warn' else 'ok')})

        # H2H vs top rival in this race
        rival_car = top2_car if car == top1_car else top1_car
        rival_name = (entry_meta.get(rival_car) or {}).get('name') or f'{rival_car}番'
        rival_key = _norm_rider_key(rival_name)
        h2h_str = ''
        if nkey and rival_key and nkey != rival_key:
            if nkey < rival_key:
                pn, pw = h2h_map.get((nkey, rival_key), [0, 0])
            else:
                pn, rw = h2h_map.get((rival_key, nkey), [0, 0])
                pw = pn - rw
            if pn >= 2:
                h2h_str = f'vs {rival_car}番 {rival_name}：{pw}勝{pn - pw}敗（{pn}戦）'

        # Concise auto-generated AI tactical analysis
        t_parts: list[str] = []
        t_parts.append(f'【{role}・{style_ja or "自在"}】AI評価は1着{p1*100:.0f}%・3着内{p_top3*100:.0f}%。')
        if v_n >= 3 and v_top3_pct is not None:
            t_parts.append(f'{vname}バンクは{v_w3}/{v_n}走で3連対{v_top3_pct:.0f}%。')
        if bp:
            t_parts.append(f'番手追走は{bp.get("chaseLabel", "")}({bp.get("follow3Pct", 0):.0f}%)。')
        elif b_cnt >= 6:
            t_parts.append(f'直近B{b_cnt}回と主導権意欲が高い。')
        if dh_alert:
            t_parts.append(f'{dh_alert["tag"]}：{dh_alert["detail"]}。')
        if h2h_str:
            t_parts.append(f'直接対決は{h2h_str}。')

        charts.append({
            'car': car,
            'name': name,
            'pref': em.get('pref') or '',
            'age': em.get('age'),
            'kyu': em.get('kyu') or '',
            'cls': cls_s,
            'style': style_ja or '両',
            'role': role,
            'pts': round(pts, 1) if pts is not None else None,
            'bCnt': b_cnt,
            'mark': em.get('mark') or '',
            'comment': comment,
            'radar': [sc_senko, sc_makuri, sc_sashi, sc_form, sc_bank, sc_tactic],
            'p1': round(p1 * 100, 1),
            'p2': round(p_top2 * 100, 1),
            'p3': round(p_top3 * 100, 1),
            'rankDist': rank_dist,
            'recent': recent,
            'vN': v_n,
            'vW3': v_w3,
            'vPct': v_top3_pct,
            'skills': skills[:6],
            'dhAlert': dh_alert,
            'h2h': h2h_str,
            'tactic': ''.join(t_parts),
        })
    return charts


def compute_upset_profile(
    card: dict[str, Any],
    tri_ranked: list[tuple[tuple[int, int, int], float]],
    *,
    models_agreed: bool,
    bante_type: str,
    car_to_name: dict[int, str],
    ml_p_mid: float | None = None,
    ml_p_big: float | None = None,
    upset_archetype: str | None = None,
    race_signals: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compute 100% odds-independent upset profile (using 29-feat ML probabilities when provided)."""
    riders = card.get('riders') or []
    line_groups = card.get('line_groups') or []
    is_girls = card.get('competition') == 'GIRLS'
    line_contested = bool(card.get('line_contested'))
    field_size = len(riders)
    top6_prob = fsum(p for _, p in tri_ranked[:6])

    multi_lines = [g for g in line_groups if len(g) >= 2]
    solo_cars = {g[0] for g in line_groups if len(g) == 1}
    car_style = {int(r['car']): r.get('style') for r in riders}
    car_bcount = {int(r['car']): int(r.get('b_count') or 0) for r in riders}
    solo_jiriki = {
        c for c in solo_cars
        if car_style.get(c) in ('NIGE', 'MAKURI', 'ALLROUND') or car_bcount.get(c, 0) >= 3
    }
    solo_oikomi = solo_cars - solo_jiriki
    car_line_idx: dict[int, int] = {}
    car_line_pos: dict[int, int] = {}
    for li, grp in enumerate(line_groups):
        for pos, c in enumerate(grp):
            car_line_idx[c] = li
            car_line_pos[c] = pos

    reasons: list[str] = []
    rs = race_signals or {}
    if top6_prob < 0.20:
        reasons.append(f'本命不在の大混戦（上位6点計 {top6_prob * 100:.1f}%）')
    elif top6_prob < 0.30:
        reasons.append(f'力関係拮抗の混戦（上位6点計 {top6_prob * 100:.1f}%）')
    if line_contested:
        reasons.append('番手競り発生（共倒れ・別線強襲リスク）')
    if rs.get('race_leader_b_clash', 0.0) >= 0.35:
        reasons.append('別線先行同士のB回数衝突（もがき合い共倒れ警戒）')
    if rs.get('race_fav_vulnerability', 0.0) >= 1.2:
        reasons.append('得点最上位選手に直近失速・落車明けリスク')
    if not models_agreed:
        reasons.append('AI 2モデルで1着見解が分裂（展開分岐）')
    if not is_girls:
        if len(multi_lines) >= 4:
            reasons.append(f'細切れ{len(multi_lines)}分戦')
        elif len(multi_lines) == 3:
            reasons.append('3分戦の踏み合い構図')
        if len(solo_cars) >= 2:
            reasons.append(f'単騎勢{len(solo_cars)}名の乱戦')
    if field_size >= 8:
        reasons.append(f'{field_size}車立て（中団捲り・スジ違い波乱域）')
    if bante_type == 'risk':
        reasons.append('軸ライン番手が共倒れ傾向')

    if ml_p_mid is not None:
        upset_score = int(round(min(100.0, max(0.0, ml_p_mid * 100.0))))
        big_upset_pct = int(round(min(100.0, max(0.0, (ml_p_big or 0.0) * 100.0))))
        if upset_score >= 83 or big_upset_pct >= 45:
            upset_level = '大荒れ警戒'
        elif upset_score >= 74:
            upset_level = '波乱含み'
        elif upset_score >= 60:
            upset_level = 'やや波乱'
        else:
            upset_level = '堅実寄り'
    else:
        score = min(58.0, max(0.0, (0.44 - top6_prob) / 0.32 * 58.0))
        if line_contested:
            score += 28.0
        if not models_agreed:
            score += 15.0
        if not is_girls:
            score += 14.0 if len(multi_lines) >= 4 else (8.0 if len(multi_lines) == 3 else 0.0)
            score += 6.0 if len(solo_cars) >= 2 else 0.0
        if field_size >= 8:
            score += 10.0
        if bante_type == 'risk':
            score += 6.0
        upset_score = int(round(min(100.0, max(0.0, score))))
        big_upset_pct = int(round(min(100.0, max(0.0, upset_score * 0.55))))
        upset_level = (
            '大荒れ警戒' if upset_score >= 68
            else ('波乱含み' if upset_score >= 52 else ('やや波乱' if upset_score >= 38 else '堅実寄り'))
        )

    if not reasons:
        reasons.append('軸の優位性が高く波乱要素少なめ')

    win_prob: dict[int, float] = {}
    top3_prob: dict[int, float] = {}
    for (c1, c2, c3), p in tri_ranked:
        win_prob[c1] = win_prob.get(c1, 0.0) + p
        top3_prob[c1] = top3_prob.get(c1, 0.0) + p
        top3_prob[c2] = top3_prob.get(c2, 0.0) + p
        top3_prob[c3] = top3_prob.get(c3, 0.0) + p

    by_pts = sorted(
        riders,
        key=lambda r: (-(float(r['points']) if r.get('points') is not None else -1.0), r['car']),
    )
    pts_rank = {int(r['car']): idx for idx, r in enumerate(by_pts, start=1)}
    chalk_car = int(by_pts[0]['car']) if by_pts else (tri_ranked[0][0][0] if tri_ranked else 1)

    dark_candidates: list[tuple[float, dict[str, Any]]] = []
    for r in riders:
        car = int(r['car'])
        prk = pts_rank.get(car, 1)
        wp = win_prob.get(car, 0.0)
        t3p = top3_prob.get(car, 0.0)
        if prk < 3 or (wp < 0.05 and t3p < 0.24):
            continue
        pos = car_line_pos.get(car)
        if not is_girls and car in solo_jiriki:
            tag = '単騎・自力捲り警戒（頭あり）'
        elif not is_girls and car in solo_oikomi:
            tag = '単騎・切替差し警戒（2・3着）'
        elif not is_girls and pos is not None and pos >= 2:
            tag = '3番手突き抜け候補'
        elif not is_girls and pos == 1:
            tag = '番手差し・切替警戒'
        elif not is_girls and pos == 0:
            tag = '別線先行・捲り強襲'
        else:
            tag = '伏兵浮上（近況・相性◎）'
        dark_candidates.append((
            wp * 2.2 + t3p * 0.6 + (prk - 2) * 0.02,
            {
                'car': car, 'name': car_to_name.get(car, ''), 'pts_rank': prk,
                'win_prob': round(wp, 4), 'top3_prob': round(t3p, 4), 'tag': tag,
            },
        ))
    dark_candidates.sort(key=lambda x: -x[0])
    dark_horses = [x[1] for x in dark_candidates[:3]]

    # Non-chalk upset trifecta picks (strictly excluding chalk top-3 & main-line 1-2 suji)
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
        if t in chalk_top3:
            continue
        if same_line_12 and (l1 in main_lines) and (p1 <= 1) and (p2 <= 1):
            continue

        is_cross_line = (not is_girls) and (not same_line_12)
        is_rival_line_sweep = (not is_girls) and same_line_12 and (l1 not in main_lines)
        is_third_break = (not is_girls) and (p1 >= 2 or (same_line_12 and p2 >= 2))
        is_solo_attack = (not is_girls) and (c1 in solo_cars or c2 in solo_cars)
        is_oikomi_3rd = (not is_girls) and (c3 in solo_oikomi)
        is_girls_upset = is_girls and (
            (c1 not in top2_pts_cars and c1 != v3_top1_car) or (c2 not in top2_pts_cars and idx >= 4)
        )
        if not (is_cross_line or is_rival_line_sweep or is_third_break or is_solo_attack or is_girls_upset):
            continue

        # Empirically validated on 2024 Q1 unseen OOS (2,857 solo races; AI>=74% ROI +5.1pt):
        # Jiriki solo (逃/両) wins from head (2.33%/ticket, ROI 95.4%), while Oikomi solo (追)
        # rarely wins 1st (0.73%/ticket) and excels as 2nd/3rd switcher (1.58% / 2.26%/ticket).
        if not is_girls and c1 in solo_jiriki:
            utag, boost = '単騎自力捲り', 1.25
        elif not is_girls and c1 in solo_oikomi:
            utag, boost = '単騎切替差し', 0.70
        elif not is_girls and c2 in solo_jiriki:
            utag, boost = '単騎自力捲り', 1.15
        elif not is_girls and c2 in solo_oikomi:
            utag, boost = '単騎切替差し', 1.25
        elif is_third_break:
            utag, boost = '3番手突抜', 1.25
        elif is_rival_line_sweep:
            utag, boost = '別線ワンツー', 1.22
        elif is_cross_line and c1 != v3_top1_car and c1 != chalk_car:
            utag, boost = '別線スジ違', 1.30
        elif is_cross_line:
            utag, boost = 'スジ違い', 1.12
        else:
            utag, boost = '伏兵一発', 1.15

        if is_oikomi_3rd and c1 not in solo_oikomi and c2 not in solo_oikomi:
            boost *= 1.15
            if utag == 'スジ違い':
                utag = '単騎切替ヒモ'

        upset_scored.append((p * boost, {'combo': f'{c1}-{c2}-{c3}', 'prob': round(p, 4), 'tag': utag, '_pair': (c1, c2)}))

    upset_scored.sort(key=lambda x: -x[0])
    upset_picks: list[dict[str, Any]] = []
    pair_counts: dict[tuple[int, int], int] = {}
    for _, item in upset_scored:
        pair = item['_pair']
        if pair_counts.get(pair, 0) >= 2:
            continue
        pair_counts[pair] = pair_counts.get(pair, 0) + 1
        upset_picks.append({'combo': item['combo'], 'prob': item['prob'], 'tag': item['tag']})
        if len(upset_picks) >= 6:
            break

    return {
        'upset_algo_v': SITE_ALGO_VERSION,
        'upset_ml_used': ml_p_mid is not None,
        'upset_score': upset_score,
        'big_upset_pct': big_upset_pct,
        'upset_level': upset_level,
        'upset_archetype': upset_archetype or '混戦・ヒモ荒れ型',
        'upset_reasons': reasons[:4],
        'upset_dark_horses': dark_horses,
        'upset_picks': upset_picks,
    }


def assign_reliability_tiers(races: list[dict[str, Any]]) -> None:
    """Assign 5 reliability tiers (SS+/SS / S / A / B / UPSET) verified on 26,207R."""
    solid_candidates = [
        r for r in races
        if r.get('field_size', 9) <= 7
        and not r.get('line_contested')
        and r.get('line_groups') is not None
        and r.get('models_agreed')
        and not (r.get('upset_ml_used') and int(r.get('upset_score', 0)) >= 74)
    ]
    solid_candidates.sort(key=lambda x: (-float(x.get('top8_prob', 0.0)), x.get('cutoff_jst') or '99:99'))
    solid_rank_map = {r['race_id']: idx for idx, r in enumerate(solid_candidates, start=1)}

    for r in races:
        rid = r['race_id']
        t8 = float(r.get('top8_prob', 0.0))
        us = int(r.get('upset_score', 0))
        ml_used = bool(r.get('upset_ml_used'))
        contested = bool(r.get('line_contested'))
        s_idx = solid_rank_map.get(rid)
        is_upset_ml = (us >= 74) if ml_used else (contested or us >= 52)

        is_ss_plus = False
        if s_idx is not None and t8 >= 0.82:
            tier = 'SS'
            is_ss_plus = True
        elif s_idx is not None and t8 >= 0.76:
            tier = 'SS'
        elif s_idx is not None and t8 >= 0.55:
            tier = 'S'
        elif is_upset_ml:
            tier = 'UPSET'
        elif (not contested) and t8 >= 0.36:
            tier = 'A'
        else:
            tier = 'B'

        r['rank_tier'] = tier
        r['is_ss_plus'] = is_ss_plus
        r['rank_badge'] = '💎 神厳選SS+' if is_ss_plus else TIER_LABELS[tier]
        r['solid_rank_order'] = s_idx if s_idx is not None else 999

    tier_prio = {t: i for i, t in enumerate(TIER_ORDER)}
    by_conf = sorted(
        races,
        key=lambda x: (
            0 if x.get('is_ss_plus') else 1,
            tier_prio.get(x['rank_tier'], 9),
            -float(x.get('top8_prob', 0.0)),
            x.get('cutoff_jst') or '99:99',
        ),
    )
    for i, r in enumerate(by_conf, start=1):
        r['confidence_order'] = i

    by_upset = sorted(
        races,
        key=lambda x: (-int(x.get('upset_score', 0)), -int(x.get('big_upset_pct', 0)), x.get('cutoff_jst') or '99:99'),
    )
    for i, r in enumerate(by_upset, start=1):
        r['upset_order'] = i


_JUSHO_BUDGETS: dict[int, tuple[int, ...]] = {
    3: (1, 4, 8, 12),
    5: (8, 16, 32),
    7: (16, 32, 64),
}


def _parse_ja_yen(text: str | None) -> int:
    """Parse Japanese yen expressions like '4720万50円', '12万9000円', '3525円' -> int yen."""
    if not text:
        return 0
    s = str(text).replace(',', '').replace(' ', '').replace('　', '').replace('円', '').strip()
    if not s or s == '-':
        return 0
    total = 0
    m_oku = re.search(r'(\d+)億', s)
    if m_oku:
        total += int(m_oku.group(1)) * 100_000_000
        s = s[m_oku.end():]
    m_man = re.search(r'(\d+)万', s)
    if m_man:
        total += int(m_man.group(1)) * 10_000
        s = s[m_man.end():]
    m_rem = re.search(r'(\d+)', s)
    if m_rem:
        total += int(m_rem.group(1))
    return total


def _short_venue_name(venue_name: str) -> str:
    s = str(venue_name or '').replace('レース詳細', '').replace('競輪場', '').replace('競輪', '').strip()
    return s


def fetch_jusho_carryovers(timeout: float = 10.0) -> dict[str, dict[str, Any]]:
    """Best-effort live fetch of Chariloto / Dokanto! / K3-K5 carryover & active sale status.

    Strictly post-prediction metadata for display only; returns empty dict on any network error.
    """
    meta: dict[str, dict[str, Any]] = {}

    def _ensure(v: str) -> dict[str, Any]:
        return meta.setdefault(v, {
            'providers': [],
            'chariloto_on_sale': False,
            'k3_on_sale': False,
            'k5_on_sale': False,
            'dokanto_on_sale': False,
            'co_select7': 0,
            'co_5': 0,
            'co_random7': 0,
            'co_4two': 0,
        })

    try:
        req = urllib.request.Request(
            'https://www.chariloto.com/keirin_jushous/carryover',
            headers={'User-Agent': 'Mozilla/5.0'},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            soup = BeautifulSoup(resp.read().decode('utf-8', 'ignore'), 'html.parser')
        tables = soup.find_all('table')
        if tables:
            for tr in tables[0].find_all('tr')[1:]:
                cols = [c.get_text(' ', strip=True) for c in tr.find_all(['th', 'td'])]
                if len(cols) < 4:
                    continue
                # Rows with group cell have 6 cols; continuation rows omit group cell (5 cols)
                if cols[0].startswith('グループ'):
                    vname, kuji, co_txt, sched = cols[1], cols[2], cols[3], cols[4] if len(cols) > 4 else ''
                else:
                    vname, kuji, co_txt, sched = cols[0], cols[1], cols[2], cols[3] if len(cols) > 3 else ''
                v = _short_venue_name(vname)
                if not v:
                    continue
                rec = _ensure(v)
                on_sale = '発売中' in sched
                co_val = _parse_ja_yen(co_txt)
                if on_sale:
                    rec['chariloto_on_sale'] = True
                    if 'チャリロト' not in rec['providers']:
                        rec['providers'].append('チャリロト')
                if 'セレクト' in kuji:
                    rec['co_select7'] = max(rec['co_select7'], co_val)
                elif '５' in kuji or '5' in kuji:
                    rec['co_5'] = max(rec['co_5'], co_val)
                elif 'チャリロト' in kuji:
                    rec['co_random7'] = max(rec['co_random7'], co_val)
        if len(tables) >= 2:
            for tr in tables[1].find_all('tr')[1:]:
                cols = [c.get_text(' ', strip=True) for c in tr.find_all(['th', 'td'])]
                if len(cols) < 4:
                    continue
                kuji, vname, co_txt, sched = cols[0], cols[1], cols[2], cols[3]
                v = _short_venue_name(vname)
                if not v:
                    continue
                rec = _ensure(v)
                co_val = _parse_ja_yen(co_txt)
                if '発売中' in sched:
                    rec['dokanto_on_sale'] = True
                    if 'Dokanto!' not in rec['providers']:
                        rec['providers'].append('Dokanto!')
                if '7' in kuji:
                    rec['co_random7'] = max(rec['co_random7'], co_val)
                elif '4' in kuji:
                    rec['co_4two'] = max(rec['co_4two'], co_val)
    except Exception:
        pass

    try:
        req = urllib.request.Request(
            'https://keirin.kdreams.jp/jusho/',
            headers={'User-Agent': 'Mozilla/5.0'},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            soup = BeautifulSoup(resp.read().decode('utf-8', 'ignore'), 'html.parser')
        page_txt = soup.get_text(' ', strip=True)
        # Parse active K5 banner: "K5 発売中 前橋 ... キャリーオーバー 0 円"
        for m in re.finditer(r'K5\s+発売中\s+([^\s]+).*?キャリーオーバー\s*([\d,万億\s]+円)', page_txt):
            v = _short_venue_name(m.group(1))
            if v:
                rec = _ensure(v)
                rec['k5_on_sale'] = True
                rec['co_5'] = max(rec['co_5'], _parse_ja_yen(m.group(2)))
                if 'K3・K5' not in rec['providers']:
                    rec['providers'].append('K3・K5')
        for tr in soup.select('table tr'):
            cols = [c.get_text(' ', strip=True) for c in tr.find_all(['th', 'td'])]
            if len(cols) >= 4 and '発売中' in cols[3]:
                v = _short_venue_name(cols[0])
                if v:
                    rec = _ensure(v)
                    rec['k3_on_sale'] = True
                    if 'K3・K5' not in rec['providers']:
                        rec['providers'].append('K3・K5')
    except Exception:
        pass

    return meta


def _extract_race_win_probs(race: dict[str, Any]) -> list[dict[str, Any]]:
    """Return sorted [{'car', 'name', 'prob'}] for 1st-place win probabilities (with snapshot fallback)."""
    wp = race.get('win_probs')
    if wp:
        return list(wp)
    # Fallback for older pre-race snapshots without explicit win_probs
    acc: dict[int, float] = defaultdict(float)
    for item in (race.get('exacta_top6') or race.get('exacta_top4') or []):
        parts = str(item.get('combo', '')).split('-')
        if parts and parts[0].isdigit():
            acc[int(parts[0])] += float(item.get('prob', 0.0))
    if not acc:
        for item in (race.get('trifecta_top12') or []):
            parts = str(item.get('combo', '')).split('-')
            if parts and parts[0].isdigit():
                acc[int(parts[0])] += float(item.get('prob', 0.0))
    if not acc and race.get('v3_top1_car'):
        acc[int(race['v3_top1_car'])] = 0.50
    tot = fsum(acc.values())
    scale = (1.0 / tot) if tot > 1.0 else 1.0
    top1_c = int(race.get('v3_top1_car') or 0)
    top1_n = str(race.get('v3_top1_name') or '')
    ranked = sorted(acc.items(), key=lambda kv: (-kv[1], kv[0]))
    return [
        {'car': c, 'name': top1_n if c == top1_c else '', 'prob': round(p * scale, 4)}
        for c, p in ranked
    ]


def optimal_jusho_allocation(races_k: list[dict[str, Any]], budget: int) -> dict[str, Any]:
    """Exact DP selecting 1st-place pick counts (c_1..c_K) with prod(c_i) <= budget maximizing joint hit prob."""
    race_wps = [_extract_race_win_probs(r) for r in races_k]
    dp: dict[int, tuple[float, tuple[int, ...]]] = {1: (1.0, ())}
    for wp in race_wps:
        cum = []
        s = 0.0
        for item in wp:
            s += float(item['prob'])
            cum.append(min(1.0, s))
        if not cum:
            cum = [0.20]
        ndp: dict[int, tuple[float, tuple[int, ...]]] = {}
        for cost, (bp, tup) in dp.items():
            for c in range(1, len(cum) + 1):
                nc = cost * c
                if nc > budget:
                    break
                np_ = bp * cum[c - 1]
                prev = ndp.get(nc)
                if prev is None or np_ > prev[0]:
                    ndp[nc] = (np_, tup + (c,))
        pruned: dict[int, tuple[float, tuple[int, ...]]] = {}
        best_so_far = -1.0
        for c_k in sorted(ndp):
            if ndp[c_k][0] > best_so_far + 1e-12:
                pruned[c_k] = ndp[c_k]
                best_so_far = ndp[c_k][0]
        dp = pruned or {1: (0.0, (1,) * len(races_k))}

    best_cost, (best_p, best_counts) = max(dp.items(), key=lambda kv: kv[1][0])

    legs = []
    passed = 0
    failed = 0
    settled_cnt = 0
    for r, wp, cnt in zip(races_k, race_wps, best_counts):
        chosen = wp[:cnt]
        chosen_cars = [int(x['car']) for x in chosen]
        pass_p = min(1.0, fsum(float(x['prob']) for x in chosen))
        st = r.get('settlement')
        winner_car = None
        leg_status = 'pending'
        if st and st.get('tri_combo'):
            parts = str(st['tri_combo']).split('-')
            if parts and parts[0].isdigit():
                winner_car = int(parts[0])
                settled_cnt += 1
                if winner_car in chosen_cars:
                    leg_status = 'pass'
                    passed += 1
                else:
                    leg_status = 'fail'
                    failed += 1
        legs.append({
            'rno': int(r['rno']),
            'cutoff': r.get('cutoff_jst') or '--:--',
            'count': int(cnt),
            'passPct': round(pass_p * 100.0, 1),
            'picks': [
                {'car': int(x['car']), 'name': x.get('name', ''), 'pct': round(float(x['prob']) * 100.0, 1)}
                for x in chosen
            ],
            'winnerCar': winner_car,
            'status': leg_status,
        })

    k_len = len(races_k)
    if failed > 0:
        overall = 'miss'
    elif passed == k_len and k_len > 0:
        overall = 'hit'
    elif passed > 0:
        overall = 'alive'
    else:
        overall = 'pending'

    yen = int(best_cost) * 100
    be_yen = int(round(yen / max(1e-6, best_p))) if best_p > 0 else 0
    return {
        'budget': int(budget),
        'cost': int(best_cost),
        'yen': yen,
        'predPct': round(best_p * 100.0, 1),
        'breakevenYen': be_yen,
        'status': overall,
        'passed': passed,
        'settled': settled_cnt,
        'totalLegs': k_len,
        'legs': legs,
    }


def build_jusho_meetings(
    all_races: list[dict[str, Any]],
    jusho_meta: dict[str, dict[str, Any]] | None = None,
    qui_full_by_rid: dict[str, list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Build per-venue 3/5/7-race multi-win (Chariloto / K3-K5 / Select) + Random Kuji guide."""
    jusho_meta = jusho_meta or {}
    qui_full_by_rid = qui_full_by_rid or {}
    by_venue: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in all_races:
        v = str(r.get('venue_name', '')).replace('レース詳細', '').strip()
        if v:
            by_venue[v].append(r)

    meetings: list[dict[str, Any]] = []
    for vname, rs in sorted(by_venue.items()):
        rs.sort(key=lambda x: int(x.get('rno', 0)))
        short_v = _short_venue_name(vname)
        meta = jusho_meta.get(short_v) or {}
        plans_by_k: dict[str, dict[str, Any]] = {}
        deadlines: dict[str, str] = {}
        for k_val, budgets in _JUSHO_BUDGETS.items():
            if len(rs) < k_val:
                continue
            tail = rs[-k_val:]
            rnos = [int(x['rno']) for x in tail]
            if rnos != list(range(rnos[0], rnos[0] + k_val)):
                continue
            deadlines[str(k_val)] = tail[0].get('cutoff_jst') or '--:--'
            plans_by_k[str(k_val)] = {
                str(b): optimal_jusho_allocation(tail, b) for b in budgets
            }
        if not plans_by_k:
            continue

        # Random 7-race guide (普通チャリロト & Dokanto!7): final 7 consecutive races
        random7_legs: list[dict[str, Any]] = []
        if len(rs) >= 7:
            tail7 = rs[-7:]
            rnos7 = [int(x['rno']) for x in tail7]
            if rnos7 == list(range(rnos7[0], rnos7[0] + 7)):
                for rx in tail7:
                    wps = _extract_race_win_probs(rx)
                    top1_pct = round(float(wps[0]['prob']) * 100.0, 1) if wps else 0.0
                    random7_legs.append({
                        'rno': int(rx['rno']),
                        'cutoff': rx.get('cutoff_jst') or '--:--',
                        'fieldSize': int(rx.get('field_size', 7)),
                        'isLock': top1_pct >= 45.0,
                        'probs': [
                            {'car': int(w['car']), 'name': w.get('name', ''), 'pct': round(float(w['prob']) * 100.0, 1)}
                            for w in wps
                        ],
                    })

        # Random 4-race 2-car quinella guide (Dokanto!4two): final 4 consecutive races
        dok4two_legs: list[dict[str, Any]] = []
        if len(rs) >= 4:
            tail4 = rs[-4:]
            rnos4 = [int(x['rno']) for x in tail4]
            if rnos4 == list(range(rnos4[0], rnos4[0] + 4)):
                deadlines['4two'] = tail4[0].get('cutoff_jst') or '--:--'
                for rx in tail4:
                    rid_x = str(rx.get('race_id') or '')
                    q_src = qui_full_by_rid.get(rid_x) or rx.get('quinella_top6') or []
                    pairs = [
                        {'combo': str(q['combo']), 'pct': round(float(q['prob']) * 100.0, 1)}
                        for q in q_src
                    ]
                    top1_q = pairs[0]['pct'] if pairs else 0.0
                    dok4two_legs.append({
                        'rno': int(rx['rno']),
                        'cutoff': rx.get('cutoff_jst') or '--:--',
                        'fieldSize': int(rx.get('field_size', 7)),
                        'isLock': top1_q >= 30.0,
                        'pairs': pairs,
                    })

        providers = list(meta.get('providers') or [])
        chari_on = bool(meta.get('chariloto_on_sale'))
        k3_on = bool(meta.get('k3_on_sale'))
        k5_on = bool(meta.get('k5_on_sale'))
        dok_on = bool(meta.get('dokanto_on_sale'))
        on_sale_any = chari_on or k3_on or k5_on or dok_on
        if chari_on:
            sale_label = '🎰 チャリロト発売中'
            sale_kind = 'chariloto'
        elif k3_on or k5_on:
            sale_label = '🟢 K3・K5発売中' if k5_on else '🟢 K3発売中'
            sale_kind = 'kdreams'
        elif dok_on:
            sale_label = '🟣 Dokanto!/OP対象'
            sale_kind = 'dokanto'
        else:
            sale_label = '📋 全場AI試算'
            sale_kind = 'other'

        meetings.append({
            'venue': vname,
            'shortVenue': short_v,
            'totalRaces': len(rs),
            'maxField': max(int(x.get('field_size', 7)) for x in rs),
            'grade': str(rs[-1].get('grade') or ''),
            'providers': providers,
            'saleLabel': sale_label,
            'saleKind': sale_kind,
            'onSaleAny': on_sale_any,
            'charilotoOnSale': chari_on,
            'dokantoOnSale': dok_on,
            'k3OnSale': k3_on,
            'k5OnSale': k5_on,
            'coSelect7': int(meta.get('co_select7', 0)),
            'co5': int(meta.get('co_5', 0)),
            'coRandom7': int(meta.get('co_random7', 0)),
            'co4two': int(meta.get('co_4two', 0)),
            'deadlines': deadlines,
            'plans': plans_by_k,
            'random7Legs': random7_legs,
            'dokanto4twoLegs': dok4two_legs,
        })

    return meetings


def summarize_results(all_races: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute real-time settled results & ROI breakdown overall and per reliability tier."""
    def _bucket(items: list[dict[str, Any]]) -> dict[str, Any]:
        settled = [r for r in items if r.get('settlement')]
        n = len(settled)
        hit2 = sum(1 for r in settled if r['settlement'].get('hit_2'))
        hit6 = sum(1 for r in settled if r['settlement'].get('hit_6'))
        hit10 = sum(1 for r in settled if r['settlement'].get('hit_10'))
        hit12 = sum(1 for r in settled if r['settlement'].get('hit_12'))
        hit_e3 = sum(1 for r in settled if r['settlement'].get('hit_exa3'))
        hit_e4 = sum(1 for r in settled if r['settlement'].get('hit_exa4'))
        hit_trio6 = sum(1 for r in settled if r['settlement'].get('hit_trio6'))
        hit_qui6 = sum(1 for r in settled if r['settlement'].get('hit_qui6'))
        hit_up = sum(1 for r in settled if r['settlement'].get('hit_upset'))
        big_up = sum(1 for r in settled if r['settlement'].get('is_big_upset'))
        mid_up = sum(1 for r in settled if r['settlement'].get('is_mid_upset'))

        priced = [r for r in settled if r['settlement'].get('merihari6_return') is not None]
        stake = sum(int(r['settlement'].get('merihari6_stake', 1000)) for r in priced)
        ret = sum(int(r['settlement'].get('merihari6_return', 0)) for r in priced)
        roi = round((ret / stake * 100.0), 1) if stake > 0 else 0.0

        p_qui = [r for r in settled if r['settlement'].get('qui6_return') is not None]
        qui_roi = round(sum(int(r['settlement']['qui6_return']) for r in p_qui) / (len(p_qui) * 600) * 100.0, 1) if p_qui else 0.0
        p_trio = [r for r in settled if r['settlement'].get('trio6_return') is not None]
        trio_roi = round(sum(int(r['settlement']['trio6_return']) for r in p_trio) / (len(p_trio) * 600) * 100.0, 1) if p_trio else 0.0
        return {
            'total': len(items),
            'settled': n,
            'upcoming': len(items) - n,
            'hit2': hit2,
            'hit6': hit6,
            'hit10': hit10,
            'hit12': hit12,
            'hit_exa3': hit_e3,
            'hit_exa4': hit_e4,
            'hit_trio6': hit_trio6,
            'hit_qui6': hit_qui6,
            'hit_upset': hit_up,
            'hit2_pct': round(hit2 / n * 100.0, 1) if n else 0.0,
            'hit6_pct': round(hit6 / n * 100.0, 1) if n else 0.0,
            'hit10_pct': round(hit10 / n * 100.0, 1) if n else 0.0,
            'hit12_pct': round(hit12 / n * 100.0, 1) if n else 0.0,
            'hit_exa3_pct': round(hit_e3 / n * 100.0, 1) if n else 0.0,
            'hit_exa4_pct': round(hit_e4 / n * 100.0, 1) if n else 0.0,
            'hit_trio6_pct': round(hit_trio6 / n * 100.0, 1) if n else 0.0,
            'hit_qui6_pct': round(hit_qui6 / n * 100.0, 1) if n else 0.0,
            'hit_upset_pct': round(hit_up / n * 100.0, 1) if n else 0.0,
            'trio6_roi_pct': trio_roi,
            'qui6_roi_pct': qui_roi,
            'big_upset_count': big_up,
            'mid_upset_count': mid_up,
            'mid_upset_pct': round(mid_up / n * 100.0, 1) if n else 0.0,
            'merihari6_stake': stake,
            'merihari6_return': ret,
            'merihari6_profit': ret - stake,
            'merihari6_roi_pct': roi,
        }

    by_tier = {t: _bucket([r for r in all_races if r.get('rank_tier') == t]) for t in TIER_ORDER}
    ss_s = _bucket([r for r in all_races if r.get('rank_tier') in ('SS', 'S')])
    return {'overall': _bucket(all_races), 'ss_s': ss_s, 'by_tier': by_tier}


def _load_prev_snapshots(prev_json_path: Path | None, today_ymd: str) -> dict[str, dict[str, Any]]:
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
            if rid.startswith(today_ymd) and rid not in out and item.get('trifecta_top12'):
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


def _cutoff_minutes(hm: str) -> int | None:
    m = re.match(r'^(\d{1,2}):(\d{2})$', (hm or '').strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh < 5:
        hh += 24
    return hh * 60 + mm


def build_live_payload(
    archive_paths: list[Path],
    *,
    threads: int = 4,
    cache_dir: Path | None = None,
    v4_manifest: Path | None = None,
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
    meeting_agari = v46_deep.build_meeting_agari_lookup(effective_archives, today_ymd)

    prev_snapshots = _load_prev_snapshots(prev_json_path, today_ymd)

    url_set: set[str] = set()
    try:
        html = bf._fetch_html('https://keirin.kdreams.jp/racecard/')
        soup = BeautifulSoup(html, 'html.parser')
        url_set = {
            (a['href'] if a['href'].startswith('http') else f"{bf.BASE_URL}{a['href']}").split('?')[0]
            for a in soup.find_all('a', href=True)
            if '/racedetail/' in a['href']
        }
    except Exception as exc:
        print(f'KDREAMS_RACECARD_ERR: {exc!r}', flush=True)
    for snap in prev_snapshots.values():
        if snap.get('url'):
            url_set.add(str(snap['url']).split('?')[0])
    urls = sorted(url_set)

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
            and (
                matched.get('upset_algo_v') == SITE_ALGO_VERSION
                or bool(matched.get('line_groups'))
                or bool(matched.get('line_contested'))
            )
        ):
            settled_by_url[u] = matched
        else:
            urls_to_fetch.append(u)

    def fetch_card(u: str):
        try:
            rhtml = bf._fetch_html(u)
            parsed = bf.parse_racedetail_html(rhtml, u, today_ymd)
            if not parsed or (not parsed['entries'] and not parsed.get('results') and not parsed.get('payouts')):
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
            return (u, rhtml, parsed, cutoff_str)
        except Exception as exc:
            print(f'FETCH_CARD_ERR {u}: {exc!r}', flush=True)
            return None

    fetched = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for res in pool.map(fetch_card, urls_to_fetch):
            if res is not None:
                fetched.append(res)

    # Full racecard fallback: if K-dreams returned 0 cards (e.g. DERUCA maintenance), fetch from WINTICKET
    if not fetched and not settled_by_url:
        print(f'KDREAMS_EMPTY_FALLBACK_TO_WINTICKET ymd={today_ymd}', flush=True)
        fetched = wt_provider.fetch_winticket_full_cards(today_ymd)

    vg = learned_v2.load_venue_geometry()
    hidx = learned_v3.RiderHistoryIndex.build_from_archives(effective_archives)
    comeback_index = build_rider_comeback_index(effective_archives, today_ymd)
    chart_index = build_rider_chart_index(effective_archives, today_ymd)

    use_v4 = bool(v4_manifest and v4_manifest.exists())
    v4_suite = load_pretrained_v4_suite(v4_manifest) if use_v4 else None
    is_v44_suite = bool(v4_suite and v4_suite.get('is_v44'))
    v44_idx = learned_v4.MeetAndDayBiasIndex.build_from_archives(effective_archives) if is_v44_suite else None
    if not use_v4:
        cache_model = (cache_dir / 'v39_cached_booster.txt') if cache_dir else None
        cache_meta = (cache_dir / 'v39_cached_meta.json') if cache_dir else None
        if pretrained_model and pretrained_manifest and pretrained_model.exists() and pretrained_manifest.exists():
            booster_v3, temp_v3, _ = _load_pretrained_v3(pretrained_model, pretrained_manifest)
        elif cache_model and cache_meta and cache_model.exists() and cache_meta.exists():
            booster_v3 = lgb.Booster(model_file=str(cache_model))
            temp_v3 = float(json.loads(cache_meta.read_text(encoding='utf-8'))['temperature'])
        else:
            raise ValueError('Either --v4-manifest or --pretrained-model/--pretrained-manifest is required')

    dt_scorer = stacking.DtR1CardScorer.from_repository()
    as_of_utc = now_jst.astimezone(timezone.utc).isoformat()
    now_hm = now_jst.strftime('%H:%M')

    all_races_map: dict[str, dict[str, Any]] = {}
    qui_full_by_rid: dict[str, list[dict[str, Any]]] = {}
    for s in settled_by_url.values():
        all_races_map[s['race_id']] = s

    # Collect live same-day completed race kimarite/agari priors for v4.4 bank bias
    live_day_priors_by_vc: dict[str, list[tuple[int, int, float]]] = defaultdict(list)
    if v44_idx is not None:
        for _u, _rhtml, _parsed, _cstr in fetched:
            _rr = _parsed['race']
            _vc = str(_rr[1]).zfill(2)
            _rno = int(_rr[4]) % 100
            _kim = str(_rr[11] or '')
            _ags = [float(x[9]) for x in (_parsed.get('results') or ()) if x[9] is not None and 7.0 < float(x[9]) < 25.0]
            if _kim or _ags:
                _kc = 1 if '逃' in _kim else (2 if '捲' in _kim else (3 if ('差' in _kim or 'マ' in _kim) else 0))
                _vmu = v44_idx.venue_avg_agari.get(_vc, v44_idx.global_avg_agari)
                _agd = (sum(_ags) / len(_ags) - _vmu) if _ags else float('nan')
                live_day_priors_by_vc[_vc].append((_rno, _kc, _agd))

    pending_items: list[dict[str, Any]] = []
    for u, rhtml, parsed, cutoff_str in fetched:
        race_row = parsed['race']
        vcode = str(race_row[1]).zfill(2)
        vname = str(race_row[3] or '').replace(' レース詳細', '').strip()
        rno = int(race_row[4]) % 100
        race_type, grade, is_girls = str(race_row[6] or ''), str(race_row[7] or ''), bool(race_row[8])
        wind_speed = race_row[10]
        w_str = str(race_row[9] or '')
        is_rain = 1.0 if ('雨' in w_str or '雪' in w_str) else (0.0 if w_str else None)
        rid = f'{today_ymd}{vcode}{rno:02d}'

        raw_settlement = extract_settlement(parsed, now_jst)

        frozen = prev_snapshots.get(rid)
        if frozen is not None and raw_settlement is not None:
            updated_race = dict(frozen)
            updated_race['settlement'] = reconcile_race_settlement(updated_race, raw_settlement)
            all_races_map[rid] = updated_race
            continue

        scratched_cars = detect_kdreams_scratches(rhtml)
        scratched_set = set(scratched_cars)

        riders = []
        car_to_name = {}
        sb_map = parsed.get('rider_sb') or {}
        for e in parsed['entries']:
            car = int(e[4])
            if car in scratched_set:
                continue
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
        if len(riders) < 4:
            continue
        cars_all = sorted(r['car'] for r in riders)
        raw_lp = parsed.get('line_predictions') or []
        if scratched_set and raw_lp:
            filtered_lp = []
            for row in raw_lp:
                lp_car = int(row.get('kumiban') or row.get('car') or 0) if isinstance(row, dict) else int(row[7])
                if lp_car not in scratched_set:
                    filtered_lp.append(row)
        else:
            filtered_lp = raw_lp
        line_groups, line_contested = learned_v3.parse_kdreams_line_predictions(
            filtered_lp, cars_all, is_girls=is_girls
        )
        contested_groups: list[list[int]] = []
        contested_cars: list[int] = []
        if line_contested and filtered_lp:
            by_lno: dict[int, list[tuple[int, int]]] = defaultdict(list)
            c_set: set[int] = set()
            for row in filtered_lp:
                if isinstance(row, dict):
                    lno = int(row.get('line_no') or 0)
                    pos = int(row.get('position_in_line') or 0)
                    cno = int(row.get('kumiban') or row.get('car') or 0)
                    role = str(row.get('role') or '')
                else:
                    lno, pos, cno = int(row[4]), int(row[5]), int(row[7])
                    role = str(row[8] or '') if len(row) > 8 else ''
                if lno > 0 and cno > 0:
                    by_lno[lno].append((pos, cno))
                    if '競' in role:
                        c_set.add(cno)
            contested_groups = [[c for _, c in sorted(v)] for _, v in sorted(by_lno.items())]
            contested_cars = sorted(c_set)

        comments_map = extract_kdreams_rider_comments(rhtml)
        need_nk_lines = (not is_girls) and (line_groups is None) and (not line_contested)
        need_nk_comments = len(comments_map) < max(2, len(cars_all) // 2)
        if need_nk_lines or need_nk_comments:
            nk = fetch_netkeirin_fallback(rid, cars_all, is_girls=is_girls)
            if need_nk_lines:
                if nk.get('line_contested'):
                    line_contested = True
                    contested_groups = nk.get('contested_groups') or []
                    contested_cars = nk.get('contested_cars') or []
                elif nk.get('line_groups'):
                    line_groups = nk['line_groups']
            for c_k, c_v in (nk.get('comments') or {}).items():
                if c_k not in comments_map and c_v:
                    comments_map[c_k] = c_v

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
        v44_extra = None
        if is_v44_suite and v44_idx is not None:
            live_mf = extract_kdreams_current_meet_form(rhtml)
            v44_extra = v44_idx.race_extra_matrix(
                rid, tuple(cars_all), car_to_name, card,
                live_meet_forms=live_mf,
                live_day_priors=live_day_priors_by_vc.get(vcode, []),
            )
        ctx = (
            learned_v4.context_v4(
                v3_card,
                venue_geometry=vg,
                include_v42=bool(v4_suite and v4_suite.get('is_v42')),
                include_v44=is_v44_suite,
                v44_extra=v44_extra,
                car_to_name=car_to_name,
            )
            if use_v4
            else learned_v3.context(v3_card, venue_geometry=vg)
        )
        pending_items.append({
            'u': u, 'rhtml': rhtml, 'rid': rid, 'vcode': vcode, 'vname': vname,
            'rno': rno, 'race_type': race_type, 'grade': grade, 'is_girls': is_girls,
            'cutoff_str': cutoff_str, 'card': card, 'ctx': ctx, 'cars_all': cars_all,
            'scratched_cars': scratched_cars,
            'entries': parsed['entries'],
            'comments': comments_map,
            'car_to_name': car_to_name, 'line_groups': line_groups,
            'raw_lp': raw_lp,
            'forecast_marks': {int(e[4]): str(e[18] or '').strip() for e in parsed['entries'] if e[4] is not None and len(e) > 18},
            'line_contested': bool(line_contested),
            'contested_groups': contested_groups,
            'contested_cars': contested_cars,
            'raw_settlement': raw_settlement,
            'frozen': frozen,
        })

    if pending_items:
        xgb_tris = [None] * len(pending_items)
        if use_v4 and v4_suite is not None:
            b_ord = v4_suite['boosters']['order']
            b_t2 = v4_suite['boosters']['top2']
            b_t3 = v4_suite['boosters']['top3']
            temp_use = v4_suite['temperature']
            pending_ctxs = [it['ctx'] for it in pending_items]
            joints = list(learned_v4.predict_v4_order(
                b_ord, pending_ctxs, temperature=temp_use, threads=threads
            ))
            if v4_suite.get('xgb_order') is not None:
                xgb_tris = learned_v4.predict_v4_xgb_order(
                    v4_suite['xgb_order'], pending_ctxs, temperature=v4_suite['xgb_temperature']
                )
            inc_probs = learned_v4.predict_inclusion_probs(
                b_t2, b_t3, pending_ctxs, threads=threads
            )
            if v4_suite.get('has_stage_specialists'):
                s1_list = learned_v4.predict_stage1_probs(
                    v4_suite['boosters']['stage1'], pending_ctxs,
                    temperature=v4_suite['stage1_temperature'], threads=threads,
                )
                s2_list = learned_v4.predict_stage2_conditionals(
                    v4_suite['boosters']['stage2'], pending_ctxs,
                    temperature=v4_suite['stage2_temperature'], threads=threads,
                )
                s3_list = learned_v4.predict_stage3_conditionals(
                    v4_suite['boosters']['stage3'], pending_ctxs,
                    temperature=v4_suite['stage3_temperature'], threads=threads,
                )
            else:
                s1_list = [None] * len(pending_items)
                s2_list = [None] * len(pending_items)
                s3_list = [None] * len(pending_items)
        else:
            joints = list(learned_v3.predict(
                booster_v3, [it['ctx'] for it in pending_items], temperature=temp_v3, threads=threads
            ))
            inc_probs = [(None, None)] * len(pending_items)
            s1_list = [None] * len(pending_items)
            s2_list = [None] * len(pending_items)
            s3_list = [None] * len(pending_items)

        w_xgb = float(v4_suite.get('xgb_order_weight', 0.45)) if (use_v4 and v4_suite is not None) else 0.0
        for it, joint, x_tri, (p2, p3), s1_p, s2_c, s3_c in zip(pending_items, joints, xgb_tris, inc_probs, s1_list, s2_list, s3_list):
            rid = it['rid']
            card = it['card']
            car_to_name = it['car_to_name']
            line_groups = it['line_groups']
            line_contested = it['line_contested']

            tri_base = joint.trifectas()
            if x_tri and w_xgb > 0.0:
                tri_base = {k: (1.0 - w_xgb) * p + w_xgb * float(x_tri.get(k, 0.0)) for k, p in tri_base.items()}
                s_tot = fsum(tri_base.values()) or 1.0
                tri_base = {k: p / s_tot for k, p in tri_base.items()}
            if use_v4 and v4_suite is not None and v4_suite.get('has_stage_specialists'):
                b3_cfg = v4_suite['stage3_blend']
                b2_cfg = v4_suite['stage2_blend']
                b1_cfg = v4_suite['stage1_blend']
                if s3_c and b3_cfg:
                    tri_base = learned_v4.blend_stage3_split(
                        it['ctx'], tri_base, s3_c,
                        w_same=float(b3_cfg.get('w_same', 0.35)),
                        w_cross=float(b3_cfg.get('w_cross', 0.60)),
                        mode=str(b3_cfg.get('mode', 'linear')),
                    )
                if s2_c and b2_cfg:
                    tri_base = learned_v4.blend_stage2_into_trifecta(
                        tri_base, s2_c,
                        w_s2=float(b2_cfg.get('w_s2', 0.25)),
                        mode=str(b2_cfg.get('mode', 'log')),
                    )
                if s1_p and b1_cfg:
                    tri_base = learned_v4.blend_stage1_into_trifecta(
                        tri_base, s1_p,
                        w_s1=float(b1_cfg.get('w_s1', 0.60)),
                        mode=str(b1_cfg.get('mode', 'linear')),
                    )
            dt_out = dt_scorer.score_card(card, as_of=as_of_utc)
            dt_law = dt_out.get('dt_r1')

            ml_p_mid = None
            ml_p_big = None
            archetype = None
            race_signals = None

            if use_v4 and v4_suite is not None:
                up_vec, fmap = learned_v4.extract_upset_features(it['ctx'], tri_base, dt_law)
                ml_p_mid = float(v4_suite['boosters']['upset_mid'].predict(up_vec.reshape(1, -1))[0])
                ml_p_big = float(v4_suite['boosters']['upset_big'].predict(up_vec.reshape(1, -1))[0])
                archetype = learned_v4.classify_upset_archetype_ja(fmap)
                race_signals = it['ctx'].race_signals
                is_chaos = ml_p_mid >= 0.65 or fmap['top6_prob'] < 0.28 or fmap['models_agreed'] < 0.5 or fmap['field_size'] >= 8
                w_use = v4_suite['weights_chaos'] if is_chaos else v4_suite['weights_solid']
                tri_stacked = learned_v4.stack_trifecta_distribution(tri_base, dt_law, p2, p3, **w_use)
                # Proven 26,207R hybrid: stacked for 3連単 & 2車単, v4.0 marginal for 3連複 & 2車複
                mk_ord = learned_v4.derive_markets_from_stacked(tri_stacked, gamma_trio=0.0, gamma_quinella=0.0)
                mk_unord = learned_v4.derive_markets_from_stacked(tri_base, gamma_trio=0.0, gamma_quinella=0.0)

                # v5.0 Core Feature Upgrade (47-feature S/B/Gear/Bank/Synergy/H2H/SameDay/MeetingAgari calibration on ALL races, 100% odds-free)
                enriched_v50_riders = []
                for rd in (card.get('riders') or []):
                    c_no = int(rd['car']) if rd.get('car') is not None else -1
                    nm_clean = str(car_to_name.get(c_no) or rd.get('name') or '').replace(' ', '').replace('\u3000', '').strip()
                    ag_info = meeting_agari.get(nm_clean) if nm_clean else None
                    if ag_info:
                        enriched_v50_riders.append({**rd, **ag_info})
                    else:
                        enriched_v50_riders.append(rd)
                v45_card = {
                    **card,
                    'riders': enriched_v50_riders,
                    'venue_name': it['vname'],
                    'race_type': it['race_type'],
                    'grade': it['grade'],
                    'cutoff_jst': it.get('cutoff_str', ''),
                    'wind_speed': it.get('wind_speed'),
                    'weather': it.get('weather'),
                    'line_predictions': it.get('raw_lp') or [],
                    'forecast_marks': it.get('forecast_marks') or {},
                }
                same_day_pool = list(prev_snapshots.values()) + list(all_races_map.values())
                same_day_bias = v46_deep.compute_same_day_venue_bias(same_day_pool, it['vname'], it['rno'])
                tri_v50 = v46_deep.apply_v50_core_calibration(
                    mk_ord['trifecta'],
                    v45_card,
                    car_to_name,
                    same_day_bias=same_day_bias,
                    alpha=0.75,
                )
                if tri_v50 is not mk_ord['trifecta']:
                    mk_ord = learned_v4.derive_markets_from_stacked(tri_v50, gamma_trio=0.0, gamma_quinella=0.0)
                    mk_unord = mk_ord

                # v4.5 All-5-Pillars Chaos Engine (diagnostics & dedicated chaos picks only — do NOT overwrite main v5.0 6pt/12pt picks!)
                v45_res = v45_chaos.enhance_race_with_v45_chaos(
                    ctx=it['ctx'],
                    base_tri=mk_ord['trifecta'],
                    card=v45_card,
                    comments_by_car=it.get('comments') or {},
                    odds_exa=None,
                )

                # v4.6 Deep Chaos (Pillars #2, #4, #5, #6, #7, #8 — 100% odds-free base pass)
                v46_res = v46_deep.enhance_race_with_v46_deep_chaos(
                    base_tri=mk_ord['trifecta'],
                    card=v45_card,
                    car_to_name=car_to_name,
                    v45_res=v45_res,
                    same_day_bias=same_day_bias,
                    odds_drop_alerts=[],
                )
                # Only apply light v4.6 NN blend on ultra-chaos (top6 < 22%, proven +0.8pt ROI on 8,504R OOS)
                top6_v50 = sum(sorted(mk_ord['trifecta'].values(), reverse=True)[:6])
                if top6_v50 < 0.22 and v46_res.get('refined_tri'):
                    mk_ord = learned_v4.derive_markets_from_stacked(v46_res['refined_tri'], gamma_trio=0.0, gamma_quinella=0.0)
                    mk_unord = mk_ord

                tri_ranked = sorted(mk_ord['trifecta'].items(), key=lambda kv: (-kv[1], kv[0]))
                exa_ranked = sorted(mk_ord['exacta'].items(), key=lambda kv: (-kv[1], kv[0]))
                trio_ranked = sorted(mk_unord['trio'].items(), key=lambda kv: (-kv[1], kv[0]))
                qui_ranked = sorted(mk_unord['quinella'].items(), key=lambda kv: (-kv[1], kv[0]))
            else:
                v45_res = {}
                v46_res = {}
                v45_card = card
                mk_all = learned_v4.derive_markets_from_stacked(tri_base, gamma_trio=0.0, gamma_quinella=0.0)
                tri_ranked = sorted(mk_all['trifecta'].items(), key=lambda kv: (-kv[1], kv[0]))
                exa_ranked = sorted(mk_all['exacta'].items(), key=lambda kv: (-kv[1], kv[0]))
                trio_ranked = sorted(mk_all['trio'].items(), key=lambda kv: (-kv[1], kv[0]))
                qui_ranked = sorted(mk_all['quinella'].items(), key=lambda kv: (-kv[1], kv[0]))

            v_top1 = tri_ranked[0][0][0]
            dt_top1 = max(dt_law.items(), key=lambda kv: kv[1])[0][0] if dt_law else None
            agreed = (v_top1 == dt_top1)

            line_bante_profiles = compute_line_bante_profiles(
                card,
                tri_ranked,
                exa_ranked,
                car_to_name=car_to_name,
                rider_hist_fn=lambda nm: hidx.rider_features(nm, today_ymd, it['vcode']),
            )
            pace_battle_profile = compute_pace_battle_profile(
                card,
                car_to_name=car_to_name,
                race_signals=race_signals,
            )
            comeback_diagnostics = compute_comeback_diagnostics(
                card,
                car_to_name=car_to_name,
                top1_car=v_top1,
                comeback_index=comeback_index,
                target_ymd=today_ymd,
            )
            rider_charts = compute_race_rider_charts(
                card,
                entries=it.get('entries') or [],
                vcode=it['vcode'],
                vname=it['vname'],
                tri_base=tri_base,
                line_bante_profiles=line_bante_profiles,
                comeback_diagnostics=comeback_diagnostics,
                comments_by_car=it.get('comments') or {},
                chart_index=chart_index,
            )
            bante_info = None
            bante_type = 'standard'
            for bp in line_bante_profiles:
                if bp['leadCar'] == v_top1:
                    bante_info = f"{bp['banteCar']}番 {bp['banteName']}（{bp['chaseLabel']}・追走率{bp['follow3Pct']:.0f}% / {bp['resFull']}）"
                    bante_type = (
                        'risk' if (bp['chaseLevel'] == 'risk' or bp['resType'] == 'risk')
                        else ('switcher' if bp['resType'] == 'switcher' else 'standard')
                    )
                    break

            plan6 = ev_alloc._model_dutch_stakes([(t, p ** 1.5) for t, p in tri_ranked[:6]], 1000)
            plan6_map = {t: s for t, s in plan6}
            plan2 = ev_alloc._model_dutch_stakes([(t, p ** 1.5) for t, p in tri_ranked[:2]], 1000)
            plan2_map = {t: s for t, s in plan2}

            # Fixed inverted dynamic squeeze: narrow SS+/SS/S (2-4pt anti-torigami), widen A/B/UPSET (6pt)
            # Validated on 50,737R OOS: raises hit rate 26.10% -> 35.21% (+9.11pt), B/chaos 11.18% -> 23.05% (2x+)
            dyn_k, _ = v46_deep.recommended_fusion_k(tri_base)
            dyn_items = tri_ranked[:max(2, min(6, dyn_k))]
            plan_dyn = ev_alloc._model_dutch_stakes([(t, p ** 1.5) for t, p in dyn_items], 1000)
            plan_dyn_map = {t: s for t, s in plan_dyn}

            upset_prof = compute_upset_profile(
                card,
                tri_ranked,
                models_agreed=agreed,
                bante_type=bante_type,
                car_to_name=car_to_name,
                ml_p_mid=ml_p_mid,
                ml_p_big=ml_p_big,
                upset_archetype=archetype,
                race_signals=race_signals,
            )

            trifecta_top12 = [
                {'combo': '-'.join(map(str, t)), 'prob': round(p, 4), 'stake_6pt_1000yen': plan6_map.get(t, 0)}
                for t, p in tri_ranked[:12]
            ]
            squeeze_2 = [
                {'combo': '-'.join(map(str, t)), 'prob': round(p, 4), 'stake': plan2_map.get(t, 500)}
                for t, p in tri_ranked[:2]
            ]
            dynamic_picks = [
                {'combo': '-'.join(map(str, t)), 'prob': round(p, 4), 'stake': plan_dyn_map.get(t, 200)}
                for t, p in dyn_items
            ]
            exacta_top6 = [{'combo': '-'.join(map(str, t)), 'prob': round(p, 4)} for t, p in exa_ranked[:6]]
            trio_top10 = [{'combo': '='.join(map(str, t)), 'prob': round(p, 4)} for t, p in trio_ranked[:10]]
            quinella_top6 = [{'combo': '='.join(map(str, t)), 'prob': round(p, 4)} for t, p in qui_ranked[:6]]
            qui_full_by_rid[rid] = [{'combo': '='.join(map(str, t)), 'prob': round(p, 4)} for t, p in qui_ranked]
            win_mass: dict[int, float] = defaultdict(float)
            for (c1, _, _), p in tri_base.items():
                win_mass[int(c1)] += float(p)
            win_probs = [
                {'car': c, 'name': car_to_name.get(c, ''), 'prob': round(p, 4)}
                for c, p in sorted(win_mass.items(), key=lambda kv: (-kv[1], kv[0]))
            ]

            # STRICTLY POST-PREDICTION: extract live odds (never used in model!) & compute torigami-free EV plan
            live_odds_snap: dict[str, Any] | None = None
            odds_history: list[dict[str, Any]] = []
            odds_drop_alerts: list[dict[str, Any]] = []
            ev_kelly: dict[str, Any] = {'available': False, 'ev_code': 'NO_ODDS', 'ev_verdict': '', 'basket_ev_pct': None, 'kelly_plan': []}
            fusion_plan: dict[str, Any] = {'available': False, 'picks': [], 'basket_ev_pct': None, 'verdict': ''}
            if it['raw_settlement'] is None:
                live_odds = extract_live_odds_post_prediction(it['rhtml'], it['cars_all'])
                live_odds_summary = build_torigami_free_ev_plan(
                    trifecta_top12, live_odds.get('3t') or {}, budget=1000, now_hm=now_hm,
                )
                # Step 1: Post-prediction EV race selection & fixed-ticket Kelly-tilt allocation
                if use_v4 and (live_odds.get('3t') or live_odds.get('2t')):
                    ev_kelly = v46_deep.compute_ev_selection_and_kelly_plan(
                        mk_ord['trifecta'],
                        odds_3t=live_odds.get('3t'),
                        odds_2t=live_odds.get('2t'),
                        k=12,
                        budget=2400,
                    )
                    fusion_plan = v46_deep.compute_post_odds_fusion_plan(
                        mk_ord['trifecta'],
                        odds_3t=live_odds.get('3t'),
                        odds_2t=live_odds.get('2t'),
                        w_mkt=0.45,
                        k=6,
                        budget=1000,
                        auto_k=True,
                    )
                # Pillar #3: Accumulate time-series odds snapshots (30m->15m->5m->cutoff) & detect smart-money drops
                prev_snap = prev_snapshots.get(rid) or {}
                cmin_b = _cutoff_minutes(it.get('cutoff_str') or '')
                now_min_b = now_jst.hour * 60 + now_jst.minute
                mins_left_b = (cmin_b - now_min_b) if cmin_b is not None else None
                odds_history, odds_drop_alerts = v46_deep.record_odds_timeseries_snapshot(
                    prev_snap.get('odds_history'),
                    hm=now_hm,
                    mins_to_cutoff=mins_left_b,
                    odds_2t=live_odds.get('2t'),
                    odds_3t=live_odds.get('3t'),
                )
                if not odds_drop_alerts:
                    prev_lo = prev_snap.get('live_odds_snapshot') or {}
                    odds_drop_alerts = v46_deep.track_live_odds_drops(
                        prev_lo.get('2t'), live_odds.get('2t'),
                        prev_lo.get('3t'), live_odds.get('3t'),
                    )
                if live_odds.get('2t') or live_odds.get('3t'):
                    live_odds_snap = {
                        'hm': now_hm,
                        '2t': dict(sorted((live_odds.get('2t') or {}).items(), key=lambda kv: kv[1])[:36]),
                        '3t': dict(sorted((live_odds.get('3t') or {}).items(), key=lambda kv: kv[1])[:40]),
                    }
                # Pillar 3 (v4.5): Post-prediction Smart-Money odds divergence & multi-bet calibration
                if use_v4 and v45_res and live_odds.get('2t'):
                    v45_post = v45_chaos.enhance_race_with_v45_chaos(
                        ctx=it['ctx'],
                        base_tri=v45_res.get('regime_tri') or mk_ord['trifecta'],
                        card=v45_card,
                        comments_by_car=it.get('comments') or {},
                        odds_exa=live_odds.get('2t'),
                    )
                    if v45_post:
                        v45_res['smart_money_alerts'] = v45_post.get('smart_money_alerts') or []
                        v45_res['multibet_trio6'] = v45_post.get('multibet_trio6') or v45_res.get('multibet_trio6') or []
                        v45_res['multibet_qui6'] = v45_post.get('multibet_qui6') or v45_res.get('multibet_qui6') or []
                        if v45_post.get('chigire6_picks'):
                            v45_res['chigire6_picks'] = v45_post['chigire6_picks']
            else:
                live_odds_summary = {
                    'available': False, 'source_hm': now_hm, 'verdict': 'SETTLED',
                    'verdict_ja': '', 'composite_odds': None, 'best_ev': None,
                    'recommended_count': 6, 'ev_plan': [],
                }

            v45_summary = {
                'active': bool(v45_res.get('v45_active')),
                'man_shaken_pct': v45_res.get('man_shaken_pct', 0.0),
                'fav_fade_pct': v45_res.get('fav_fade_pct', 0.0),
                'komagire_label': v45_res.get('komagire_label', ''),
                'regime_probs': v45_res.get('regime_probs') or {},
                'triggers': v45_res.get('triggers') or [],
                'smart_money_alerts': v45_res.get('smart_money_alerts') or [],
                'chigire6_picks': v45_res.get('chigire6_picks') or [],
                'cross12_picks': v45_res.get('cross12_picks') or [],
                'fav_fade12_picks': v45_res.get('fav_fade12_picks') or [],
                'multibet_trio6': v45_res.get('multibet_trio6') or [],
                'multibet_qui6': v45_res.get('multibet_qui6') or [],
                'comment_notes': (v45_res.get('comment_nlp') or {}).get('notes') or [],
            } if v45_res else None

            v46_summary = {
                'chaos_verdict': v46_res.get('chaos_verdict', ''),
                'verdict_code': v46_res.get('verdict_code', 'NORMAL'),
                'readable_pct': v46_res.get('readable_pct', 0.0),
                'nn_top1_car': v46_res.get('nn_top1_car'),
                'same_day_bias': v46_res.get('same_day_bias') or {},
                'odds_drop_alerts': odds_drop_alerts,
                'deep_tags': (
                    v46_deep.extract_comment_intent_tags(it.get('comments'), it.get('raw_lp'))
                    + [t for t in (v46_res.get('deep_tags') or []) if t]
                )[:6],
                'ev_kelly': ev_kelly,
                'fusion_plan': fusion_plan,
            } if v46_res else None

            frozen = it['frozen']
            snapshot_kind = '当日遡及照合' if (it['raw_settlement'] is not None and frozen is None) else '事前確定'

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
                'contested_groups': it.get('contested_groups') or [],
                'contested_cars': it.get('contested_cars') or [],
                'v3_top1_car': v_top1,
                'v3_top1_name': car_to_name.get(v_top1, ''),
                'win_probs': win_probs,
                'models_agreed': agreed,
                'bante_resilience': bante_info,
                'bante_type': bante_type,
                'line_bante_profiles': line_bante_profiles,
                'pace_battle': pace_battle_profile,
                'comeback_diagnostics': comeback_diagnostics,
                'rider_charts': rider_charts,
                'scratched_cars': it.get('scratched_cars') or [],
                'top2_prob': round(fsum(p for _, p in tri_ranked[:2]), 4),
                'dyn_prob': round(fsum(p for _, p in dyn_items), 4),
                'top6_prob': round(fsum(p for _, p in tri_ranked[:6]), 4),
                'top8_prob': round(fsum(p for _, p in tri_ranked[:8]), 4),
                'top10_prob': round(fsum(p for _, p in tri_ranked[:10]), 4),
                'top12_prob': round(fsum(p for _, p in tri_ranked[:12]), 4),
                'squeeze_2': squeeze_2,
                'dynamic_picks': dynamic_picks,
                'trifecta_top12': trifecta_top12,
                'exacta_top4': exacta_top6[:4],
                'exacta_top6': exacta_top6,
                'trio_top10': trio_top10,
                'quinella_top6': quinella_top6,
                'live_odds_summary': live_odds_summary,
                'live_odds_snapshot': live_odds_snap,
                'v45_chaos': v45_summary,
                'v46_deep': v46_summary,
                'snapshot_kind': snapshot_kind,
                'predicted_at_jst': (
                    frozen.get('predicted_at_jst')
                    if frozen and frozen.get('predicted_at_jst')
                    else now_jst.strftime('%Y-%m-%d %H:%M JST')
                ),
                'url': it['u'],
                'odds_history': odds_history if it['raw_settlement'] is None else (prev_snapshots.get(rid) or {}).get('odds_history', []),
                **upset_prof,
                'settlement': None,
            }
            if it['raw_settlement'] is not None:
                race_obj['settlement'] = reconcile_race_settlement(race_obj, it['raw_settlement'])

            all_races_map[rid] = race_obj

    for rid, snap in prev_snapshots.items():
        if rid not in all_races_map:
            all_races_map[rid] = snap

    all_races = list(all_races_map.values())
    canceled_keys = fetch_kdreams_harailist_cancellations(today_ymd)
    if canceled_keys:
        _apply_cancellations(all_races, canceled_keys)
    wt_provider.backfill_lines_and_comments_from_winticket(today_ymd, all_races)
    _backfill_missing_lines_from_netkeirin(all_races)
    assign_reliability_tiers(all_races)
    for r_m in all_races:
        if isinstance(r_m.get('v46_deep'), dict):
            r_m['v46_deep']['meta_router'] = v46_deep.compute_unified_bet_router(
                r_m['v46_deep'].get('fusion_plan'),
                tier=str(r_m.get('rank_tier') or 'B'),
                verdict_code=str(r_m['v46_deep'].get('verdict_code') or 'NORMAL'),
                odds_drop_alerts=r_m['v46_deep'].get('odds_drop_alerts') or [],
            )
    all_races.sort(key=lambda x: (x.get('confidence_order', 999), x.get('cutoff_jst') or '99:99'))

    contested_list = [
        {'venue_name': r['venue_name'], 'rno': r['rno'], 'cutoff_jst': r.get('cutoff_jst', ''), 'race_type': r.get('race_type', '')}
        for r in all_races if r.get('line_contested')
    ]
    ss_s_picks = [r for r in all_races if r.get('rank_tier') in ('SS', 'S')]
    ss_s_picks.sort(key=lambda x: (1 if x.get('settlement') else 0, x.get('confidence_order', 999)))

    upset_races = [r for r in all_races if r.get('rank_tier') == 'UPSET' or int(r.get('upset_score', 0)) >= 70]
    results_summary = summarize_results(all_races)
    history_days = _update_history_summary(history_json_path, today_ymd, day_label_ja, results_summary)
    jusho_meta = fetch_jusho_carryovers()
    jusho_meetings = build_jusho_meetings(all_races, jusho_meta, qui_full_by_rid=qui_full_by_rid)

    return {
        'model_suite': (
            'v5.4-78k-shukai-hybrid'
            if (use_v4 and v4_suite is not None and v46_deep.load_v50_core_bundle() is not None)
            else (v4_suite['model_version'] if (use_v4 and v4_suite is not None) else 'v3.9-50k')
        ),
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
        'jusho_meetings': jusho_meetings,
        'results_summary': results_summary,
        'history_days': history_days,
    }


def fast_refresh_payload(
    prev_json_path: Path | None,
    *,
    history_json_path: Path | None = None,
    top_n: int = 10,
) -> dict[str, Any] | None:
    """Ultra-fast (~10s) live odds, EV, carryover & settlement refresh for today's already-scored races.

    Returns ``None`` if full AI scoring is required (new day, missing prev_json, algorithm version change,
    or brand-new race URLs discovered on kdreams).
    """
    if prev_json_path is None or not prev_json_path.exists():
        return None
    try:
        prev = json.loads(prev_json_path.read_text(encoding='utf-8'))
    except Exception:
        return None

    now_jst = datetime.now(JST)
    today_ymd = now_jst.strftime('%Y%m%d')
    day_label_ja = _format_day_ja(now_jst)
    now_hm = now_jst.strftime('%H:%M')

    prev_ymd = str(prev.get('today_ymd', ''))
    yesterday_ymd = (now_jst - timedelta(days=1)).strftime('%Y%m%d')
    is_midnight_carryover = (now_jst.hour < 6) and (prev_ymd == yesterday_ymd)
    if is_midnight_carryover:
        today_ymd = prev_ymd
        day_label_ja = str(prev.get('day_label_ja') or _format_day_ja(now_jst - timedelta(days=1)))
    elif prev_ymd != today_ymd:
        return None
    prev_races = prev.get('all_races') or []
    if not prev_races:
        return None

    def _cutoff_minutes(hm: str) -> int | None:
        m = re.match(r'^(\d{1,2}):(\d{2})$', (hm or '').strip())
        if not m:
            return None
        hh, mm = int(m.group(1)), int(m.group(2))
        if hh < 5:
            hh += 24
        return hh * 60 + mm

    now_min = (now_jst.hour + (24 if now_jst.hour < 6 else 0)) * 60 + now_jst.minute

    # Only force full AI rebuild on algo bump for future upcoming races; never block settlement of finished races
    if not is_midnight_carryover and any(
        r.get('upset_algo_v') != SITE_ALGO_VERSION
        and not r.get('settlement')
        and (_cutoff_minutes(r.get('cutoff_jst') or '') or 0) > now_min + 5
        for r in prev_races
    ):
        return None

    known_urls = {str(r.get('url', '')).split('?')[0] for r in prev_races if r.get('url')}
    if not is_midnight_carryover:
        try:
            rc_html = bf._fetch_html('https://keirin.kdreams.jp/racecard/')
            rc_soup = BeautifulSoup(rc_html, 'html.parser')
            live_urls = {
                (a['href'] if a['href'].startswith('http') else f"{bf.BASE_URL}{a['href']}").split('?')[0]
                for a in rc_soup.find_all('a', href=True)
                if '/racedetail/' in a['href']
            }
            # If new races opened on kdreams that aren't scored yet, trigger full AI scoring
            if live_urls - known_urls:
                return None
        except Exception:
            pass

    # Preserve full 36-pair quinella tables from previous Dokanto!4two payload
    prev_qui_full_by_rid: dict[str, list[dict[str, Any]]] = {}
    rid_by_vr = {(str(r.get('venue_name', '')).replace(' レース詳細', '').strip(), int(r['rno'])): r['race_id'] for r in prev_races}
    for m in (prev.get('jusho_meetings') or []):
        v = str(m.get('venue', '')).strip()
        for lg in (m.get('dokanto4twoLegs') or []):
            rid = rid_by_vr.get((v, int(lg.get('rno', 0))))
            if rid and lg.get('pairs'):
                prev_qui_full_by_rid[rid] = [
                    {'combo': str(p['combo']), 'prob': float(p['pct']) / 100.0}
                    for p in lg['pairs']
                ]

    all_races = [dict(r) for r in prev_races]
    wt_provider.backfill_lines_and_comments_from_winticket(today_ymd, all_races)
    _backfill_missing_lines_from_netkeirin(all_races)
    pending = []
    for r in all_races:
        if not r.get('url'):
            continue
        if r.get('settlement') and r['settlement'].get('tri_payout') is not None:
            continue
        cmin = _cutoff_minutes(r.get('cutoff_jst') or '')
        has_odds = bool((r.get('live_odds_summary') or {}).get('available'))
        # Refresh if past cutoff (needs settlement), within next 90 min (live pre-cutoff odds), or missing odds
        if cmin is None or cmin <= now_min + 90 or not has_odds:
            pending.append((r, cmin))

    def _fetch_html_only(item: tuple[dict[str, Any], int | None]):
        r, cmin = item
        u = str(r['url']).split('?')[0]
        fetch_u = f'{u}?pageType=showResult' if (cmin is None or cmin <= now_min + 5) else u
        try:
            return (r['race_id'], u, cmin, bf._fetch_html(fetch_u))
        except Exception as exc:
            print(f'FAST_REFRESH_FETCH_ERR {r["race_id"]} {fetch_u}: {exc!r}', flush=True)
            return (r['race_id'], u, cmin, None)

    fetched_map: dict[str, tuple[str, int | None, str | None]] = {}
    if pending:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for rid, u, cmin, rhtml in pool.map(_fetch_html_only, pending):
                fetched_map[rid] = (u, cmin, rhtml)

    diag_printed = 0
    for r in all_races:
        rid = r['race_id']
        if rid not in fetched_map:
            continue
        u, cmin, rhtml = fetched_map[rid]
        if not rhtml:
            continue
        cars = [int(w['car']) for w in (r.get('win_probs') or [])]
        if not cars:
            cars = sorted({int(c) for g in (r.get('line_groups') or []) for c in g})

        # Only parse full settlement HTML when cutoff is near or passed (saves ~0.6s/race on future races)
        if cmin is None or cmin <= now_min + 5:
            parsed = bf.parse_racedetail_html(rhtml, u, today_ymd)
            if parsed:
                raw_settlement = extract_settlement(parsed, now_jst)
                if raw_settlement is not None:
                    r['settlement'] = reconcile_race_settlement(r, raw_settlement)
                    continue
                if diag_printed < 2:
                    t_m = re.search(r'<title[^>]*>(.*?)</title>', rhtml, re.S | re.I)
                    ttl = re.sub(r'\s+', ' ', t_m.group(1)).strip()[:60] if t_m else ''
                    print(
                        f'DIAG_UNSETTLED rid={rid} len={len(rhtml)} res={len(parsed.get("results") or [])} '
                        f'pay={len(parsed.get("payouts") or [])} has_refund={"refund_table" in rhtml} title={ttl!r}',
                        flush=True,
                    )
                    diag_printed += 1
                if not cars:
                    cars = [int(e[4]) for e in (parsed.get('entries') or [])]

        # Detect any new scratch/withdrawal (欠場・欠車) on unsettled races -> trigger full AI re-prediction!
        if not is_midnight_carryover:
            live_scratches = detect_kdreams_scratches(rhtml)
            prev_scratches = [int(c) for c in (r.get('scratched_cars') or [])]
            if set(live_scratches) != set(prev_scratches) or (set(live_scratches) & set(cars)):
                print(
                    f'[fast-refresh] Scratch detected in {rid} (prev={prev_scratches} -> live={live_scratches}); '
                    f'escalating to full AI re-prediction',
                    flush=True,
                )
                return None

        live_odds = extract_live_odds_post_prediction(rhtml, cars)
        if live_odds.get('3t'):
            r['live_odds_summary'] = build_torigami_free_ev_plan(
                r.get('trifecta_top12') or [],
                live_odds['3t'],
                budget=1000,
                now_hm=now_hm,
            )
        if (live_odds.get('3t') or live_odds.get('2t')) and isinstance(r.get('v46_deep'), dict):
            mins_left_f = (cmin - now_min) if cmin is not None else None
            r['odds_history'], drop_alerts = v46_deep.record_odds_timeseries_snapshot(
                r.get('odds_history'),
                hm=now_hm,
                mins_to_cutoff=mins_left_f,
                odds_2t=live_odds.get('2t'),
                odds_3t=live_odds.get('3t'),
            )
            if drop_alerts:
                r['v46_deep']['odds_drop_alerts'] = drop_alerts
            tri12_map = {}
            for item in (r.get('trifecta_top12') or []):
                parts = [int(x) for x in str(item.get('combo') or '').split('-') if x.isdigit()]
                if len(parts) == 3 and item.get('prob'):
                    tri12_map[(parts[0], parts[1], parts[2])] = float(item['prob'])
            if tri12_map:
                r['v46_deep']['ev_kelly'] = v46_deep.compute_ev_selection_and_kelly_plan(
                    tri12_map, odds_3t=live_odds.get('3t'), odds_2t=live_odds.get('2t'), k=12, budget=2400,
                )
                r['v46_deep']['fusion_plan'] = v46_deep.compute_post_odds_fusion_plan(
                    tri12_map, odds_3t=live_odds.get('3t'), odds_2t=live_odds.get('2t'),
                    w_mkt=0.45, k=6, budget=1000, auto_k=True, tier=r.get('rank_tier'),
                )
                r['v46_deep']['meta_router'] = v46_deep.compute_unified_bet_router(
                    r['v46_deep']['fusion_plan'],
                    tier=str(r.get('rank_tier') or 'B'),
                    verdict_code=str(r['v46_deep'].get('verdict_code') or 'NORMAL'),
                    odds_drop_alerts=r['v46_deep'].get('odds_drop_alerts') or [],
                )

    # Detect canceled/postponed meetings & races from kdreams /harailist/ first
    canceled_keys = fetch_kdreams_harailist_cancellations(today_ymd)
    if canceled_keys:
        canc_cnt = _apply_cancellations(all_races, canceled_keys)
        if canc_cnt:
            print(f'HARAILIST_CANCELED ymd={today_ymd} canceled_races={canc_cnt}/{len(all_races)}', flush=True)

    # Single-request fallback via kdreams /harailist/YYYY/MM/DD/ for any past-cutoff race still unsettled
    still_unsettled_past = [
        r for r in all_races
        if not r.get('is_canceled')
        and (not r.get('settlement') or r['settlement'].get('tri_payout') is None)
        and ((_cutoff_minutes(r.get('cutoff_jst') or '') or 0) <= now_min - 5)
    ]
    if still_unsettled_past:
        harai_map = fetch_kdreams_harailist_settlements(today_ymd, now_jst)
        settled_via_harai = 0
        for r in still_unsettled_past:
            key = (_short_venue_name(r.get('venue_name') or ''), int(r.get('rno') or 0))
            raw_s = harai_map.get(key)
            if raw_s is not None:
                r['settlement'] = reconcile_race_settlement(r, raw_s)
                settled_via_harai += 1
        print(
            f'HARAILIST_FALLBACK ymd={today_ymd} still_unsettled={len(still_unsettled_past)} '
            f'available={len(harai_map)} settled={settled_via_harai}',
            flush=True,
        )
        # Independent domain fallback 1: WINTICKET (survives K-dreams DERUCA maintenance)
        remaining_past = [
            r for r in still_unsettled_past
            if not r.get('settlement') or r['settlement'].get('tri_payout') is None
        ]
        if remaining_past:
            wt_map = wt_provider.fetch_winticket_settlements(today_ymd, remaining_past, now_jst)
            for r in remaining_past:
                raw_s = wt_map.get(str(r.get('race_id') or ''))
                if raw_s is not None:
                    r['settlement'] = reconcile_race_settlement(r, raw_s)

        # Independent domain fallback 2: OddsPark ALLRaceResult.do
        remaining_past = [
            r for r in still_unsettled_past
            if not r.get('settlement') or r['settlement'].get('tri_payout') is None
        ]
        if remaining_past:
            by_vc: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in remaining_past:
                rid_s = str(r.get('race_id') or '')
                vc = rid_s[8:10] if len(rid_s) >= 12 else str(r.get('venue_code') or '').zfill(2)
                if vc.isdigit():
                    by_vc[vc].append(r)
            settled_via_op = 0
            for vc, v_races in sorted(by_vc.items()):
                op_map = fetch_oddspark_venue_settlements(vc, today_ymd, now_jst)
                for r in v_races:
                    raw_s = op_map.get(int(r.get('rno') or 0))
                    if raw_s is not None:
                        r['settlement'] = reconcile_race_settlement(r, raw_s)
                        settled_via_op += 1
            print(
                f'ODDSPARK_SETTLED ymd={today_ymd} venues={len(by_vc)} settled={settled_via_op}/{len(remaining_past)}',
                flush=True,
            )

    assign_reliability_tiers(all_races)
    all_races.sort(key=lambda x: (x.get('confidence_order', 999), x.get('cutoff_jst') or '99:99'))
    ss_s_picks = [r for r in all_races if r.get('rank_tier') in ('SS', 'S')]
    ss_s_picks.sort(key=lambda x: (1 if x.get('settlement') else 0, x.get('confidence_order', 999)))
    upset_races = [r for r in all_races if r.get('rank_tier') == 'UPSET' or int(r.get('upset_score', 0)) >= 70]
    results_summary = summarize_results(all_races)
    history_days = _update_history_summary(history_json_path, today_ymd, day_label_ja, results_summary)
    jusho_meta = fetch_jusho_carryovers()
    jusho_meetings = build_jusho_meetings(all_races, jusho_meta, qui_full_by_rid=prev_qui_full_by_rid)

    return {
        **prev,
        'today_ymd': today_ymd,
        'generated_at_jst': now_jst.strftime('%Y-%m-%d %H:%M JST'),
        'day_label_ja': day_label_ja,
        'updated_hm': now_hm,
        'total_scored': len(all_races),
        'total_upcoming_clean': sum(1 for r in all_races if not r.get('settlement') and not r.get('line_contested')),
        'top5_ss_picks': ss_s_picks[:max(top_n, len(ss_s_picks))],
        'all_races': all_races,
        'upset_races_count': len(upset_races),
        'jusho_meetings': jusho_meetings,
        'results_summary': results_summary,
        'history_days': history_days,
    }


def compute_bet_type_recommendation(r: dict[str, Any]) -> dict[str, Any]:
    """Recommend optimal bet type (3連単 / 2車単 / 3連複 / 2車複) per race from v4.2 probs & live EV."""
    tier = str(r.get('rank_tier') or 'B')
    upset_score = int(r.get('upset_score', 0))
    contested = bool(r.get('line_contested'))
    agreed = bool(r.get('models_agreed', True))

    tri6 = float(r.get('top6_prob') or 0.0) * 100.0
    tri2 = float(r.get('top2_prob') or 0.0) * 100.0
    exa_list = r.get('exacta_top6') or r.get('exacta_top4') or []
    exa3 = sum(float(x.get('prob') or 0.0) for x in exa_list[:3]) * 100.0
    exa4 = sum(float(x.get('prob') or 0.0) for x in exa_list[:4]) * 100.0
    trio_list = r.get('trio_top10') or []
    trio4 = sum(float(x.get('prob') or 0.0) for x in trio_list[:4]) * 100.0
    trio6 = sum(float(x.get('prob') or 0.0) for x in trio_list[:6]) * 100.0
    qui_list = r.get('quinella_top6') or []
    qui6 = sum(float(x.get('prob') or 0.0) for x in qui_list[:6]) * 100.0

    lo = r.get('live_odds_summary') or {}
    lo_ev = lo.get('plan_ev') if (lo.get('available') and lo.get('verdict') == 'OK') else None

    top1_car = int(r.get('v3_top1_car') or 0)
    top1_bp = next((bp for bp in (r.get('line_bante_profiles') or []) if int(bp.get('leadCar', 0)) == top1_car), None)
    sashi_alert = bool(top1_bp and top1_bp.get('sashiAlert'))
    chase_risk = bool(top1_bp and top1_bp.get('chaseLevel') == 'risk')
    pace_lv = str((r.get('pace_battle') or {}).get('level') or '')
    top1_cb = next((cb for cb in (r.get('comeback_diagnostics') or []) if int(cb.get('car', 0)) == top1_car), None)
    axis_comeback_risk = bool(top1_cb and top1_cb.get('level') == 'risk')

    if axis_comeback_risk and not contested:
        cb_lbl = str(top1_cb.get('label') or '落車/長期明け')
        return {
            'kind': 'trio',
            'badge': '🛡️ 3連複6点 推奨（軸不安）',
            'short': '3連複6点',
            'reason': f'本命軸{top1_car}番が{cb_lbl} → 3連単は不安定、着順不問の3連複6点（{trio6:.0f}%・検証的中66%/ROI110%）が最適',
            'sub': f'次点: 2車複6点 {qui6:.0f}%（3連単軸固定は控えめ推奨）',
        }

    if tier == 'UPSET' or contested or upset_score >= 75:
        if trio6 >= 45.0 and not contested:
            return {
                'kind': 'trio',
                'badge': '🛡️ 3連複6点 推奨',
                'short': '3連複6点',
                'reason': f'波乱含み（荒れ{upset_score}%）だが上位圏は3連複6点{trio6:.0f}%でカバー可',
                'sub': f'次点: 2車複6点 {qui6:.0f}% / 穴3連単6点',
            }
        return {
            'kind': 'quinella',
            'badge': '🛡️ 2車複6点 or 穴6点 推奨',
            'short': '2車複6点',
            'reason': f'波乱警戒（荒れ{upset_score}%・着順乱れ大）→ 3連単本命は危険、2車複{qui6:.0f}%か穴狙い',
            'sub': f'参考: 3連複6点 {trio6:.0f}%（見送りも有効）',
        }

    if tier == 'SS' and not sashi_alert and not chase_risk:
        pts_lbl = '厚張り2点' if tri2 >= 42.0 else '厚張り2〜3点'
        ev_str = f'・EV {float(lo_ev):.2f}' if lo_ev is not None else ''
        return {
            'kind': 'trifecta',
            'badge': f'💎 3連単（{pts_lbl}・トリガミ防止）推奨',
            'short': f'3連単{pts_lbl}',
            'reason': f'SS帯は6点だと72%トリガミ → 厚張り2〜3点絞り（検証回収85.5%・トリガミ13〜18%{ev_str}）が最適',
            'sub': f'参考: 3連単6点的中率{tri6:.0f}%（買いすぎ注意・資金配分必須）',
        }

    if (lo_ev is not None and float(lo_ev) >= 1.0 and tri6 >= 42.0) or (
        tri6 >= 45.0 and not sashi_alert and not chase_risk
    ):
        pts_lbl = '絞り2〜4点（トリガミ防止）' if (tier == 'S' and tri2 >= 36.0) else ('絞り2点〜6点' if tri2 >= 36.0 else '6点')
        ev_str = f'・EV {float(lo_ev):.2f}' if lo_ev is not None else ''
        return {
            'kind': 'trifecta',
            'badge': f'💎 3連単（{pts_lbl}）推奨',
            'short': f'3連単{pts_lbl}',
            'reason': f'高信頼帯で軸・番手とも堅く着順まで絞れる（3連単6点{tri6:.0f}%{ev_str}・S帯は2〜4点絞りでトリガミ大幅減）',
            'sub': f'手堅く行くなら 2車単4点 {exa4:.0f}% / 3連複6点 {trio6:.0f}%',
        }

    if tri6 < 30.0:
        return {
            'kind': 'trio',
            'badge': '🛡️ 3連複6点 推奨',
            'short': '3連複6点',
            'reason': f'混戦レース（3連単6点{tri6:.0f}%）→ 着順不問の3連複6点（{trio6:.0f}%）が的中・ROIとも高効率',
            'sub': f'次点: 2車複6点 {qui6:.0f}% / 2車単4点 {exa4:.0f}%',
        }

    if (exa4 >= 50.0 or (tri6 >= 30.0 and tri6 < 45.0)) and not sashi_alert:
        return {
            'kind': 'exacta',
            'badge': '🎯 2車単（4点）推奨',
            'short': '2車単4点',
            'reason': f'中間信頼帯（2車単4点{exa4:.0f}% / 3連単6点{tri6:.0f}%）→ 3着抜けを防いで高効率に回収',
            'sub': f'広げるなら 3連複6点 {trio6:.0f}%',
        }

    if (trio6 >= 52.0 or trio4 >= 44.0) and (
        sashi_alert or pace_lv in ('warn', 'danger') or (trio6 - tri6) >= 16.0 or not agreed
    ):
        why = '番手差し逆転あり' if sashi_alert else ('踏み合い・着順入替あり' if pace_lv in ('warn', 'danger') else '着順入れ替わり警戒')
        return {
            'kind': 'trio',
            'badge': '🛡️ 3連複（4〜6点）推奨',
            'short': '3連複4〜6点',
            'reason': f'{why} → 着順不問の3連複（4点{trio4:.0f}% / 6点{trio6:.0f}%）が最も安定',
            'sub': f'次点: 2車単4点 {exa4:.0f}% / 3連単6点 {tri6:.0f}%',
        }

    if exa4 >= trio4 + 6.0 and exa4 >= 48.0:
        return {
            'kind': 'exacta',
            'badge': '🎯 2車単（4点）推奨',
            'short': '2車単4点',
            'reason': f'3着混戦のため2車単4点（{exa4:.0f}%）が3連単（{tri6:.0f}%）より高効率',
            'sub': f'参考: 3連複6点 {trio6:.0f}%',
        }

    return {
        'kind': 'trio' if trio6 >= 45.0 else 'caution',
        'badge': '🛡️ 3連複6点 推奨' if trio6 >= 45.0 else '📌 少額（3連複/2車単）or 見送り',
        'short': '3連複6点' if trio6 >= 45.0 else '様子見',
        'reason': f'力関係拮抗（3連単6点{tri6:.0f}%）→ 着順不問の3連複6点（{trio6:.0f}%）か見送り推奨',
        'sub': f'比較: 2車単4点 {exa4:.0f}% / 2車複6点 {qui6:.0f}%',
    }


def build_client_data(payload: dict[str, Any]) -> dict[str, Any]:
    """Build compact client-side DATA payload used by both embedded HTML and live client_data.json refresh."""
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
        if r.get('bante_resilience'):
            bante = r['bante_resilience']
        elif r.get('is_girls'):
            bante = 'ガールズ戦（ライン・番手なし）'
        elif not (r.get('line_groups') or []):
            bante = '並び予想未発表（番手診断なし）'
        else:
            bante = '本命軸が単騎（番手なし）'
        bante_type = r.get('bante_type') or (
            'switcher' if '自力切替型' in bante else ('risk' if '共倒れ' in bante else 'standard')
        )
        tier = r.get('rank_tier') or 'S'
        is_ss_plus = bool(r.get('is_ss_plus'))
        rank_badge = r.get('rank_badge') or ('💎 神厳選SS+' if is_ss_plus else TIER_LABELS.get(tier, '🔥 主力S'))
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
                'trioCombo': st.get('trio_combo') or '',
                'trioPayout': st.get('trio_payout'),
                'quiCombo': st.get('qui_combo') or '',
                'quiPayout': st.get('qui_payout'),
                'hit2': bool(st.get('hit_2')),
                'hitDyn': bool(st.get('hit_dyn')),
                'hit6': bool(st.get('hit_6')),
                'hit10': bool(st.get('hit_10')),
                'hit12': bool(st.get('hit_12')),
                'hitExa3': bool(st.get('hit_exa3')),
                'hitExa4': bool(st.get('hit_exa4')),
                'hitExa6': bool(st.get('hit_exa6')),
                'hitTrio6': bool(st.get('hit_trio6')),
                'hitQui6': bool(st.get('hit_qui6')),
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

        lo = r.get('live_odds_summary') or {'available': False, 'verdict': 'PENDING', 'verdict_ja': '', 'ev_plan': []}
        tri12 = r.get('trifecta_top12') or []
        sq2 = r.get('squeeze_2') or tri12[:2]
        dyn = r.get('dynamic_picks') or tri12[:4]

        races_js.append({
            'id': r['race_id'],
            'confOrder': int(r.get('confidence_order', idx + 1)),
            'solidOrder': int(r.get('solid_rank_order', 999)),
            'upsetOrder': int(r.get('upset_order', idx + 1)),
            'tier': tier,
            'isSsPlus': is_ss_plus,
            'badge': rank_badge,
            'venue': venue,
            'rno': int(r['rno']),
            'raceType': f"{r.get('race_type', '')}（{r.get('field_size', 7)}車）",
            'cutoff': r.get('cutoff_jst') or '--:--',
            'lines': r.get('line_groups') or [],
            'contested': bool(r.get('line_contested')),
            'contestedGroups': r.get('contested_groups') or [],
            'contestedCars': r.get('contested_cars') or [],
            'agreed': bool(r.get('models_agreed', True)),
            'top1Car': int(r.get('v3_top1_car', 1)),
            'top1Name': r.get('v3_top1_name') or '',
            'banteText': bante,
            'banteType': bante_type,
            'lineBante': r.get('line_bante_profiles') or [],
            'paceBattle': r.get('pace_battle') or None,
            'comeback': r.get('comeback_diagnostics') or [],
            'riderCharts': r.get('rider_charts') or [],
            'betRec': compute_bet_type_recommendation(r),
            'scratchedCars': [int(c) for c in (r.get('scratched_cars') or [])],
            'activeCars': sorted(int(w['car']) for w in (r.get('win_probs') or [])) or sorted({int(c) for g in (r.get('line_groups') or []) for c in g}),
            'snapshotKind': r.get('snapshot_kind') or '事前確定',
            'probs': {
                '2': round(float(r.get('top2_prob', sum(float(x.get('prob', 0)) for x in sq2[:2]))) * 100, 1),
                'dyn': round(float(r.get('dyn_prob', sum(float(x.get('prob', 0)) for x in dyn))) * 100, 1),
                '6': round(float(r.get('top6_prob', 0)) * 100, 1),
                '10': round(float(r.get('top10_prob', 0)) * 100, 1),
                '12': round(float(r.get('top12_prob', 0)) * 100, 1),
            },
            'upsetScore': int(r.get('upset_score', 0)),
            'bigUpsetPct': int(r.get('big_upset_pct', 0)),
            'upsetLevel': r.get('upset_level') or '堅実寄り',
            'upsetArchetype': r.get('upset_archetype') or '混戦・ヒモ荒れ型',
            'upsetReasons': r.get('upset_reasons') or [],
            'darkHorses': [
                {
                    'car': int(d['car']), 'name': d.get('name', ''), 'ptsRank': int(d.get('pts_rank', 0)),
                    'winPct': round(float(d.get('win_prob', 0)) * 100, 1),
                    'top3Pct': round(float(d.get('top3_prob', 0)) * 100, 1), 'tag': d.get('tag', ''),
                }
                for d in (r.get('upset_dark_horses') or [])
            ],
            'upsetPicks': [
                {'combo': u['combo'], 'prob': round(float(u['prob']) * 100, 1), 'tag': u.get('tag', '')}
                for u in (r.get('upset_picks') or [])
            ],
            'sq2': [
                {'combo': t['combo'], 'prob': round(float(t['prob']) * 100, 1), 'stake': int(t.get('stake', 500))}
                for t in sq2[:2]
            ],
            'dyn': [
                {'combo': t['combo'], 'prob': round(float(t['prob']) * 100, 1), 'stake': int(t.get('stake', 200))}
                for t in dyn
            ],
            'trifecta': [
                {'combo': t['combo'], 'prob': round(float(t['prob']) * 100, 1), 'base6': int(t.get('stake_6pt_1000yen', 0))}
                for t in tri12
            ],
            'exacta': [
                {'combo': e['combo'], 'prob': round(float(e['prob']) * 100, 1)}
                for e in (r.get('exacta_top6') or r.get('exacta_top4') or [])
            ],
            'trio': [
                {'combo': t['combo'], 'prob': round(float(t['prob']) * 100, 1)}
                for t in (r.get('trio_top10') or [])[:6]
            ],
            'quinella': [
                {'combo': q['combo'], 'prob': round(float(q['prob']) * 100, 1)}
                for q in (r.get('quinella_top6') or [])[:6]
            ],
            'liveOdds': lo,
            'v45Chaos': r.get('v45_chaos') or None,
            'v46Deep': r.get('v46_deep') or None,
            'isCanceled': bool(r.get('is_canceled')),
            'cancelReason': str(r.get('cancel_reason') or ''),
            'settlement': st_js,
            'url': r.get('url', 'https://keirin.kdreams.jp/racecard/'),
        })

    jusho_list = (
        payload.get('jusho_meetings')
        if payload.get('jusho_meetings') is not None
        else build_jusho_meetings(all_races)
    )
    canceled_races = [r for r in races_js if r.get('isCanceled')]
    canceled_venues = sorted({r['venue'] for r in canceled_races if r.get('venue')})
    return {
        'todayYmd': str(payload.get('today_ymd') or ''),
        'dayLabel': day_label,
        'updatedHm': updated_hm,
        'totalScored': len(races_js),
        'canceledCount': len(canceled_races),
        'canceledVenues': canceled_venues,
        'venues': sorted(venues_set),
        'races': races_js,
        'jusho': jusho_list,
        'summary': results_summary,
        'historyDays': history_days,
        'monthly': MONTHLY_VERIFIED,
    }


def render_standalone_html(payload: dict[str, Any]) -> str:
    """Render 100% standalone, zero-CDN, Safari/iPhone-ready 5-tab Japanese HTML web app."""
    client_data = build_client_data(payload)
    data_json = json.dumps(client_data, ensure_ascii=False).replace('</', '<\\/')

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
      --gold: #b45309;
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
        --gold: #fbbf24;
      }}
    }}
    * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
    html, body {{
      margin: 0; padding: 0;
      background: var(--bg); color: var(--fg);
      font-family: -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Hiragino Kaku Gothic ProN", "Yu Gothic", sans-serif;
      font-size: 14px; line-height: 1.5;
      overflow-x: clip;
    }}
    .shell {{ max-width: 480px; margin: 0 auto; padding-bottom: 84px; }}
    .header {{
      background: var(--card); border-bottom: 1px solid var(--border);
      padding: 10px 12px 8px;
    }}
    .sticky-dock {{
      position: sticky; top: 0; z-index: 30;
      background: var(--card); border-bottom: 1px solid var(--border);
      padding: 6px 12px 7px;
      box-shadow: 0 2px 8px rgba(15,23,42,0.06);
    }}
    .sticky-filter {{
      position: sticky; top: var(--ctrl-h, 74px); z-index: 25;
      background: var(--bg);
      margin: -4px -12px 0; padding: 6px 12px 7px;
      border-bottom: 1px solid var(--border);
      display: flex; flex-direction: column; gap: 6px;
    }}
    .row {{ display: flex; align-items: center; justify-content: space-between; gap: 6px; }}
    .badge {{
      display: inline-flex; align-items: center; padding: 2px 7px;
      border-radius: 999px; font-size: 11px; font-weight: 800;
      background: var(--primary); color: var(--primary-fg); white-space: nowrap;
    }}
    .badge-ssp {{ background: linear-gradient(135deg, #d97706, #dc2626); color: #fff; }}
    .badge-ss {{ background: var(--error); color: #fff; }}
    .badge-s {{ background: var(--primary); color: #fff; }}
    .badge-a {{ background: #0d9488; color: #fff; }}
    .badge-b {{ background: var(--muted); color: #fff; }}
    .badge-upset {{ background: var(--purple); color: #fff; }}
    .badge-hit {{ background: var(--success); color: #fff; }}
    .badge-refhit {{ background: rgba(37, 99, 235, 0.14); color: var(--primary); border: 1px solid rgba(37, 99, 235, 0.35); }}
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
    .ctrl-row {{ display: flex; align-items: center; gap: 5px; }}
    .ctrl-lbl {{ width: 38px; flex-shrink: 0; font-size: 11px; font-weight: 700; color: var(--muted); }}
    .btn-grp {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 5px; flex: 1; }}
    .budget-grp {{ display: grid; grid-template-columns: repeat(3, 1fr) 96px; gap: 4px; flex: 1; align-items: stretch; }}
    .budget-inp-wrap {{
      display: flex; align-items: center; gap: 2px;
      border: 1px solid var(--border); border-radius: 8px; background: var(--bg);
      padding: 0 5px;
    }}
    .budget-inp-wrap.custom-active {{ border-color: var(--primary); background: rgba(37, 99, 235, 0.08); }}
    .budget-inp {{
      width: 100%; min-width: 0; border: 0; background: transparent; color: var(--fg);
      font-size: 11.5px; font-weight: 800; text-align: right; outline: none;
      font-variant-numeric: tabular-nums; padding: 5px 0;
    }}
    .btn-grp-5 {{ display: grid; grid-template-columns: repeat(5, 1fr); gap: 4px; flex: 1; }}
    .btn-grp-4 {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 4px; flex: 1; }}
    .pill-wrap {{ display: flex; flex-wrap: wrap; gap: 5px; }}
    .pill-btn {{
      appearance: none; border: 1px solid var(--border); border-radius: 999px;
      background: var(--card); color: var(--fg); font-size: 11px; font-weight: 700;
      padding: 5px 9px; cursor: pointer;
    }}
    .pill-btn.active {{ background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }}
    .seg-btn {{
      appearance: none; border: 1px solid var(--border); border-radius: 8px;
      background: var(--bg); color: var(--fg); font-size: 11px; font-weight: 700;
      padding: 6px 2px; cursor: pointer; white-space: nowrap;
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
    .card-refhit {{ border-color: rgba(37, 99, 235, 0.45); }}
    .card-upset {{ border-color: var(--purple); }}
    .card-ssp {{ border-color: var(--warning); }}
    .subbox {{
      background: var(--bg); border: 1px solid var(--border);
      border-radius: 10px; padding: 9px;
      display: flex; flex-direction: column; gap: 7px;
    }}
    .res-banner {{
      border-radius: 10px; padding: 8px 10px;
      display: flex; flex-direction: column; gap: 3px; font-size: 12px;
    }}
    .res-banner.hit {{ background: var(--success-bg); border: 1px solid var(--success); }}
    .res-banner.refhit {{ background: rgba(37, 99, 235, 0.08); border: 1px solid rgba(37, 99, 235, 0.35); }}
    .res-banner.miss {{ background: var(--bg); border: 1px solid var(--border); }}
    .res-banner.upset-hit {{ background: var(--purple-bg); border: 1px solid var(--purple); }}
    .ev-banner {{
      border-radius: 9px; padding: 7px 9px; font-size: 12px; font-weight: 700;
    }}
    .ev-ok {{ background: var(--success-bg); border: 1px solid var(--success); color: var(--success); }}
    .ev-warn {{ background: var(--warning-bg); border: 1px solid var(--warning); color: var(--warning); }}
    .ev-skip {{ background: var(--error-bg); border: 1px solid var(--error); color: var(--error); }}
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
    .nav-inner {{ max-width: 480px; margin: 0 auto; display: grid; grid-template-columns: repeat(5, 1fr); }}
    .nav-btn {{
      appearance: none; background: transparent; border: 0;
      border-top: 2px solid transparent; padding: 10px 1px;
      font-size: 10.5px; font-weight: 700; color: var(--muted); cursor: pointer;
    }}
    .nav-btn.active {{ color: var(--primary); border-top-color: var(--primary); font-weight: 800; }}
    .co-banner {{
      padding: 7px 9px; border-radius: 9px; font-size: 12px; font-weight: 800;
      background: var(--warning-bg); color: var(--gold); border: 1px solid rgba(217,119,6,0.35);
      display: flex; justify-content: space-between; align-items: center; gap: 6px; flex-wrap: wrap;
    }}
    .jusho-leg {{
      display: flex; align-items: center; justify-content: space-between; gap: 6px;
      padding: 6px 8px; border-radius: 8px; background: var(--card); border: 1px solid var(--border);
      font-size: 12px;
    }}
    .jusho-leg.pass {{ border-color: var(--success); background: var(--success-bg); }}
    .jusho-leg.fail {{ border-color: var(--error); background: var(--error-bg); }}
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
          <span class="badge">ハイブリッド最強版</span>
          <span class="muted" id="day-lbl"></span>
          <h1 class="title">競輪AI 全レース予想＆結果速報</h1>
        </div>
        <div style="display:flex;align-items:center;gap:5px;flex-shrink:0;">
          <button type="button" class="chip-time" id="upd-lbl" style="cursor:pointer;" title="最新データを再読込"></button>
          <button type="button" class="chip-time" id="btn-sync-now" style="cursor:pointer;background:var(--primary);color:#fff;border-color:var(--primary);" title="最新オッズ＆結果照合を実行">⚡照合</button>
        </div>
      </div>
      <div class="row" style="margin-top:6px;">
        <div style="display:flex;align-items:center;gap:5px;font-size:11px;">
          <span class="muted" style="font-weight:700;">📅 日付切替</span>
          <select id="archive-day-sel" class="sel" style="padding:3px 7px;font-size:11px;">
            <option value="TODAY">本日（最新）</option>
          </select>
        </div>
        <button type="button" id="btn-back-today" class="pill-btn hidden" style="padding:3px 9px;font-size:11px;background:var(--primary);color:#fff;border-color:var(--primary);">今日に戻る ↩</button>
      </div>
      <div id="archive-banner" class="hidden" style="margin-top:6px;padding:6px 8px;border-radius:8px;background:var(--warning-bg);border:1px solid var(--warning);color:var(--gold);font-size:11px;font-weight:800;"></div>
      <div id="cancel-banner" class="hidden" style="margin-top:6px;padding:7px 10px;border-radius:8px;background:rgba(239,68,68,0.14);border:1px solid rgba(239,68,68,0.45);color:#fca5a5;font-size:12px;font-weight:800;line-height:1.45;"></div>
      <div class="kpi-grid">
        <div class="kpi-box"><div class="muted">全レース</div><div class="kpi-val" id="k-total">0R</div></div>
        <div class="kpi-box"><div class="muted">勝負SS/S</div><div class="kpi-val" style="color:var(--primary)" id="k-ss">0R</div></div>
        <div class="kpi-box"><div class="muted">AI波乱</div><div class="kpi-val" style="color:var(--purple)" id="k-upset">0R</div></div>
        <div class="kpi-box"><div class="muted">結果確定</div><div class="kpi-val" style="color:var(--success)" id="k-settled">0R</div></div>
      </div>
    </header>
    <div id="ctrl-dock" class="sticky-dock">
      <div id="ctrl-panel" class="ctrl-wrap" style="margin-top:0;">
        <div class="ctrl-row">
          <span class="ctrl-lbl">買い方</span>
          <div class="btn-grp-5">
            <button type="button" class="seg-btn" data-mode="2">絞り2点</button>
            <button type="button" class="seg-btn" data-mode="dyn">動的絞り</button>
            <button type="button" class="seg-btn active" data-mode="6">6点</button>
            <button type="button" class="seg-btn" data-mode="10">10点</button>
            <button type="button" class="seg-btn" data-mode="12">12点</button>
          </div>
        </div>
        <div class="ctrl-row">
          <span class="ctrl-lbl">1R予算</span>
          <div class="budget-grp">
            <button type="button" class="seg-btn active" data-budget="1000">1,000円</button>
            <button type="button" class="seg-btn" data-budget="3000">3,000円</button>
            <button type="button" class="seg-btn" data-budget="5000">5,000円</button>
            <label class="budget-inp-wrap" id="budget-inp-wrap" title="任意予算を100円単位で手入力">
              <input id="budget-custom-inp" class="budget-inp" type="number" inputmode="numeric" min="100" max="1000000" step="100" value="1000" aria-label="1R予算（円）" />
              <span class="muted" style="font-size:10.5px;font-weight:700;">円</span>
            </label>
          </div>
        </div>
        <div class="ctrl-row">
          <span class="ctrl-lbl">6点配分</span>
          <div class="btn-grp">
            <button type="button" class="seg-btn active" data-alloc="smart">SS/S厚・他均等</button>
            <button type="button" class="seg-btn" data-alloc="flat">全R均等</button>
            <button type="button" class="seg-btn" data-alloc="heavy">全R厚張り</button>
          </div>
        </div>
      </div>
    </div>

    <main class="main">
      <!-- TAB 1: 本日の勝負 (SS+ / SS / S) -->
      <section id="sec-picks" style="display:flex;flex-direction:column;gap:12px;">
        <div id="ev-radar-box" style="display:flex;flex-direction:column;gap:8px;"></div>
        <div>
          <div style="font-size:15px;font-weight:800;">本日の勝負レース（SS+・SS・S）</div>
          <div class="muted">7.8万R学習・v4.2融合・全レースは下の「📋 全R」タブで閲覧可能</div>
        </div>
        <div class="sticky-filter">
          <div class="pill-wrap">
            <button type="button" class="pill-btn active" data-prank="ALL">すべて (<span id="cnt-p-all">0</span>)</button>
            <button type="button" class="pill-btn" data-prank="GOLDEN">💎勝負厳選 (<span id="cnt-p-gold">0</span>)</button>
            <button type="button" class="pill-btn" data-prank="EV">✨EV1.0+ (<span id="cnt-p-ev">0</span>)</button>
            <button type="button" class="pill-btn" data-prank="SS">👑SS (<span id="cnt-p-ss">0</span>)</button>
            <button type="button" class="pill-btn" data-prank="S">🔥S (<span id="cnt-p-s">0</span>)</button>
          </div>
          <div class="grid3" style="text-align:left;">
            <select id="picks-venue" class="sel" style="width:100%"><option value="ALL">全開催場</option></select>
            <select id="picks-status" class="sel" style="width:100%">
              <option value="ALL">確定含む</option>
              <option value="UPCOMING">発走前のみ</option>
              <option value="SETTLED">結果確定</option>
            </select>
            <select id="picks-sort" class="sel" style="width:100%">
              <option value="rank">信頼度順</option>
              <option value="time">締切順</option>
              <option value="ev">期待値EV順</option>
            </select>
          </div>
        </div>
        <div id="cards-picks" style="display:flex;flex-direction:column;gap:12px;"></div>
        <div class="card muted">※ 毎日 07:13〜24:43 に約4分間隔の連続ライブ巡回で自動結果照合・オッズ更新・欠場再予想を行います。右上の「更新 🔄」をタップすると最新結果をすぐ再読込できます。予想本体は100%オッズ非依存です。</div>
      </section>

      <!-- TAB 2: 全レース (信頼度別・開催場別) -->
      <section id="sec-all" class="hidden" style="display:flex;flex-direction:column;gap:12px;">
        <div>
          <div style="font-size:15px;font-weight:800;">全レース予想（本日全会場・全R掲載）</div>
          <div class="muted">本日開催の全レースを会場ごと・締切順・信頼度別で絞込</div>
        </div>
        <div class="sticky-filter">
          <div class="pill-wrap">
            <button type="button" class="pill-btn active" data-atier="ALL">全件 (<span id="cnt-a-all">0</span>)</button>
            <button type="button" class="pill-btn" data-atier="GOLDEN">💎勝負厳選 (<span id="cnt-a-gold">0</span>)</button>
            <button type="button" class="pill-btn" data-atier="EV">✨EV1.0+ (<span id="cnt-a-ev">0</span>)</button>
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
              <option value="time">締切順</option>
              <option value="ev">期待値EV順</option>
              <option value="upset">AI荒れ確率順</option>
            </select>
          </div>
        </div>
        <div id="cards-all" style="display:flex;flex-direction:column;gap:10px;"></div>
      </section>

      <!-- TAB 3: 荒れ予想 (29特徴量AI荒れレーダー) -->
      <section id="sec-upset" class="hidden" style="display:flex;flex-direction:column;gap:12px;">
        <div>
          <div style="font-size:15px;font-weight:800;">💥 AI荒れ予想・波乱レーダー</div>
          <div class="muted">26,207R学習AIが「荒れ確率・万車券確率」を直接予測</div>
        </div>
        <div class="card subbox" style="gap:4px;">
          <div style="font-size:12px;font-weight:800;color:var(--purple);">年間26,207R検証済・荒れ戦の最適買い方</div>
          <div class="muted">荒れ確率83%以上（大荒れ特化）は<strong>荒れ率88〜91%・万車券率52〜56%</strong>。着順不問の<strong>2車複6点（的中56〜64%/ROI 80%）</strong>・<strong>3連複6点（的中39〜47%/ROI 79%）</strong>、高配当狙いなら<strong>2車単6点（ROI 83%）</strong>・<strong>3連単12点（ROI 82%）</strong>が最強です。</div>
          <div class="muted" style="font-size:11px;">※ 単騎は47,663R検証に基づき <strong>単騎自力捲り（逃/両＝頭狙い）</strong> と <strong>単騎切替差し（追＝2・3着ヒモ狙い）</strong> に自動分離しています。</div>
        </div>
        <div class="sticky-filter">
          <div class="pill-wrap">
            <button type="button" class="pill-btn active" data-ulvl="ALL">すべて (<span id="cnt-u-all">0</span>)</button>
            <button type="button" class="pill-btn" data-ulvl="BIG">🔴 大荒れ特化 (<span id="cnt-u-big">0</span>)</button>
            <button type="button" class="pill-btn" data-ulvl="MID">🟠 波乱含み (<span id="cnt-u-mid">0</span>)</button>
          </div>
          <div class="grid3" style="text-align:left;">
            <select id="upset-venue" class="sel" style="width:100%"><option value="ALL">全開催場</option></select>
            <select id="upset-status" class="sel" style="width:100%">
              <option value="ALL">確定含む</option>
              <option value="UPCOMING">発走前のみ</option>
              <option value="SETTLED">結果確定</option>
            </select>
            <select id="upset-sort" class="sel" style="width:100%">
              <option value="upset">AI荒れ順</option>
              <option value="time">締切順</option>
            </select>
          </div>
        </div>
        <div class="btn-grp-4">
          <button type="button" class="seg-btn active" data-umkt="qui6">2車複6点</button>
          <button type="button" class="seg-btn" data-umkt="trio6">3連複6点</button>
          <button type="button" class="seg-btn" data-umkt="exa6">2車単6点</button>
          <button type="button" class="seg-btn" data-umkt="tri">3連単穴/12</button>
        </div>
        <div id="cards-upset" style="display:flex;flex-direction:column;gap:12px;"></div>
      </section>

      <!-- TAB 4: 結果・収支 -->
      <section id="sec-results" class="hidden" style="display:flex;flex-direction:column;gap:12px;">
        <div class="card" style="border-color:var(--primary);">
          <div class="row">
            <div style="font-size:15px;font-weight:800;">⭐ AI推奨1本勝負のリアル成績（厳格採点）</div>
            <span class="badge" style="font-size:10px;">1R=推奨1券種のみ</span>
          </div>
          <div class="muted" style="font-size:11px;">各レースでAIが事前推奨した<strong>1券種だけ</strong>を買った時の正直な成績（他券種で当たっても不的中扱い・見送りRは0円）</div>
          <div id="res-rec-ledger" style="display:flex;flex-direction:column;gap:8px;"></div>
        </div>

        <div class="card">
          <div class="row">
            <div style="font-size:15px;font-weight:800;">全4券種 性能チェック（参考比較）</div>
            <span class="muted" id="res-settled-lbl">0/0R 確定</span>
          </div>
          <div class="grid2" id="res-kpi-cards"></div>
        </div>

        <div class="card">
          <div style="font-size:14px;font-weight:800;">信頼度ランク別 本日の成績</div>
          <table class="tbl">
            <thead>
              <tr><th>ランク</th><th>確定</th><th>6点</th><th>2車単3</th><th>2車複6</th><th>6点収支</th></tr>
            </thead>
            <tbody id="res-tier-tbody"></tbody>
          </table>
          <div class="muted" id="res-upset-note" style="font-size:11px;"></div>
        </div>

        <div class="card">
          <div class="row">
            <div style="font-size:14px;font-weight:800;">確定レース結果一覧</div>
            <select id="res-tier-filter" class="sel">
              <option value="ALL">全レース</option>
              <option value="REC_HIT">🟢 推奨的中のみ</option>
              <option value="REF_HIT">🔵 他券種のみ的中</option>
              <option value="MISS">⚪ 完全不的中</option>
              <option value="SS_S">SS・Sのみ</option>
              <option value="UPSET">💥波乱のみ</option>
            </select>
          </div>
          <div id="res-timeline" style="display:flex;flex-direction:column;gap:8px;"></div>
        </div>

        <div class="card" id="history-card">
          <div style="font-size:14px;font-weight:800;">日別 結果履歴</div>
          <div id="history-list" style="display:flex;flex-direction:column;gap:6px;"></div>
        </div>

        <div class="card">
          <div style="font-size:14px;font-weight:800;">年間26,207R検証実績（新ハイブリッド基準）</div>
          <div class="grid2" style="margin-bottom:4px;">
            <div class="subbox"><div class="muted">💎 神厳選SS+ (82%+)</div><div style="font-size:17px;font-weight:800;color:var(--warning)">6点 89.6%</div><div class="muted">ROI 86.4% / 2車複4点 99.3%</div></div>
            <div class="subbox"><div class="muted">👑 超厳選SS (76%+)</div><div style="font-size:17px;font-weight:800;color:var(--primary)">12点 89.7%</div><div class="muted">2車単3点 88.8% / ROI 86.8%</div></div>
            <div class="subbox"><div class="muted">🔴 大荒れ上位5%</div><div style="font-size:17px;font-weight:800;color:var(--purple)">荒れ 88.1%</div><div class="muted">2車単6点 ROI 82.6% / 2車複6点 56.5%</div></div>
            <div class="subbox"><div class="muted">🎯 絞り2点 (SS)</div><div style="font-size:17px;font-weight:800;color:var(--success)">的中 59.6%</div><div class="muted">ROI 85.5%（無駄目カット）</div></div>
          </div>
          <div id="monthly-box" style="display:flex;flex-direction:column;gap:6px;"></div>
        </div>
      </section>

      <!-- TAB 5: 重勝式（チャリロト・K3/K5・セレクト） -->
      <section id="sec-jusho" class="hidden" style="display:flex;flex-direction:column;gap:10px;">
        <div class="card" style="gap:8px;">
          <div class="row">
            <div>
              <div style="font-size:15px;font-weight:800;">🎰 重勝式（チャリロト / K3・K5 / セレクト）</div>
              <div class="muted">1着AI確率から各R難度別に最適点数配分（1口100円計算）</div>
            </div>
          </div>
          <div class="chip-bar">
            <button type="button" class="chip active" data-jkind="random">🎲 ランダム判定 (7R/4two)</button>
            <button type="button" class="chip" data-jkind="7">💎 セレクト7重勝</button>
            <button type="button" class="chip" data-jkind="5">🔥 5重勝</button>
            <button type="button" class="chip" data-jkind="3">🎯 3重勝</button>
          </div>
          <div id="jusho-budget-row" class="row" style="gap:6px;">
            <div id="jusho-budget-bar" class="chip-bar" style="flex:1;"></div>
            <select id="jusho-sale-filter" class="sel">
              <option value="ALL">発売中優先・全場</option>
              <option value="SALE">発売中のみ</option>
            </select>
          </div>
          <div class="muted" style="font-size:11px;line-height:1.5;">
            ※ <strong>7R全部当てないとハズレ！</strong> 全7Rそれぞれを <strong>🟢本命 / 🟡生存OK / ❌死に目NG</strong> に完全分類。<strong>7Rすべてに❌が0個（7/7R生存）</strong> か一目で分かり、複数口（5口等）も改行で一気に判定できます！
          </div>
        </div>
        <div id="jusho-list" style="display:flex;flex-direction:column;gap:10px;"></div>
      </section>
    </main>

    <nav class="nav">
      <div class="nav-inner">
        <button type="button" class="nav-btn active" data-tab="picks">🎯 勝負</button>
        <button type="button" class="nav-btn" data-tab="all">📋 全R</button>
        <button type="button" class="nav-btn" data-tab="upset">💥 荒れ</button>
        <button type="button" class="nav-btn" data-tab="jusho">🎰 重勝式</button>
        <button type="button" class="nav-btn" data-tab="results">📊 結果</button>
      </div>
    </nav>
  </div>

  <script>
    const DATA = {data_json};
    let state = {{
      tab: 'picks',
      mode: '6',
      budget: 1000,
      picksRank: 'ALL',
      picksVenue: 'ALL',
      picksSort: 'rank',
      picksStatus: 'ALL',
      allTier: 'ALL',
      allVenue: 'ALL',
      allStatus: 'ALL',
      allSort: 'conf',
      upsetVenue: 'ALL',
      upsetStatus: 'ALL',
      upsetSort: 'upset',
      upsetLevel: 'ALL',
      upsetMarket: 'qui6',
      jushoKind: 'random',
      jushoBudget: '16',
      jushoSale: 'ALL',
      resFilter: 'ALL',
      expanded: {{}},
      bought: {{}},
      manualScratch: {{}},
      allocMode: 'smart',
      chartOpen: {{}},
      chartRider: {{}},
    }};
    try {{ state.bought = JSON.parse(localStorage.getItem('keirin_v40_bought_' + DATA.dayLabel) || '{{}}'); }} catch (e) {{}}
    try {{
      const savedBud = parseInt(localStorage.getItem('keirin_v40_budget') || '', 10);
      if (isFinite(savedBud) && savedBud >= 100 && savedBud <= 1000000) {{
        state.budget = Math.floor(savedBud / 100) * 100;
      }}
      const savedAlloc = localStorage.getItem('keirin_v40_alloc');
      if (savedAlloc === 'smart' || savedAlloc === 'flat' || savedAlloc === 'heavy') {{
        state.allocMode = savedAlloc;
      }}
    }} catch (e) {{}}

    let ssRaces = [];
    let sRaces = [];
    let sssRaces = [];
    let upsetListAll = [];
    let settledAll = [];

    function cutoffSortKey(hm) {{
      const m = /^(\\d{{1,2}}):(\\d{{2}})$/.exec((hm || '').trim());
      if (!m) return 9999;
      let hh = parseInt(m[1], 10);
      const mm = parseInt(m[2], 10);
      if (hh < 5) hh += 24;
      return hh * 60 + mm;
    }}

    function racePlanEv(r) {{
      const lo = r.liveOdds || {{}};
      if (!lo.available || !lo.ev_plan || !lo.ev_plan.length || lo.verdict === 'SKIP') return null;
      if (typeof lo.plan_ev === 'number' && isFinite(lo.plan_ev)) return lo.plan_ev;
      const stk = lo.ev_plan.reduce((s, x) => s + (x.stake || 0), 0);
      if (stk <= 0) return null;
      const expRet = lo.ev_plan.reduce((s, x) => s + (x.prob || 0) * (x.payout || 0), 0);
      return Math.round((expRet / stk) * 100) / 100;
    }}

    function isEvOkRace(r) {{
      const ev = racePlanEv(r);
      return ev !== null && ev >= 1.0;
    }}

    function isGoldenPickRace(r) {{
      if (r.isCanceled) return false;
      const vd = r.v46Deep || {{}};
      if (vd.verdict_code === 'KEN') return false;
      if (r.liveOdds && r.liveOdds.verdict === 'SKIP') return false;
      const fp = vd.fusion_plan || {{}};
      if (fp.available && fp.exa4 && fp.exa4.available && typeof fp.exa4.ai_ev_pct === 'number' && fp.exa4.ai_ev_pct >= 115) return true;
      if (fp.available && fp.below_s_edge && typeof fp.basket_ev_pct === 'number' && fp.basket_ev_pct >= 115) return true;
      if (vd.ev_kelly && vd.ev_kelly.ev_code === 'EV_STRONG') return true;
      const ev = racePlanEv(r);
      return ev !== null && ev >= 1.10;
    }}

    function populateVenueSelect(selId, currentVal) {{
      const el = document.getElementById(selId);
      if (!el) return;
      el.innerHTML = '<option value="ALL">全開催場</option>';
      (DATA.venues || []).forEach(v => {{
        const opt = document.createElement('option');
        opt.value = v; opt.textContent = v;
        el.appendChild(opt);
      }});
      el.value = (DATA.venues || []).includes(currentVal) ? currentVal : 'ALL';
    }}

    function syncDataUI() {{
      ssRaces = DATA.races.filter(r => r.tier === 'SS');
      sRaces = DATA.races.filter(r => r.tier === 'S');
      sssRaces = DATA.races.filter(r => r.tier === 'SS' || r.tier === 'S');
      upsetListAll = DATA.races.filter(r => r.tier === 'UPSET' || r.upsetScore >= 70);
      settledAll = DATA.races.filter(r => Boolean(r.settlement));

      document.getElementById('day-lbl').textContent = ' ' + DATA.dayLabel;
      document.getElementById('upd-lbl').textContent = DATA.updatedHm + ' 更新 🔄';
      document.getElementById('k-total').textContent = DATA.totalScored + 'R';
      document.getElementById('k-ss').textContent = sssRaces.length + 'R';
      document.getElementById('k-upset').textContent = upsetListAll.length + 'R';
      const cancAll = DATA.races.filter(r => Boolean(r.isCanceled));
      const cancBanner = document.getElementById('cancel-banner');
      if (cancBanner) {{
        if (cancAll.length > 0) {{
          const cVenues = (DATA.canceledVenues && DATA.canceledVenues.length)
            ? DATA.canceledVenues
            : Array.from(new Set(cancAll.map(r => r.venue)));
          const isAllCanc = cancAll.length >= DATA.races.length && DATA.races.length > 0;
          cancBanner.textContent = isAllCanc
            ? '⛔ 本日は全会場 開催中止・順延（' + cVenues.join('・') + ' / 計' + cancAll.length + 'R）'
            : '⛔ 開催中止・順延あり：' + cVenues.join('・') + '（計' + cancAll.length + 'R中止）';
          cancBanner.classList.remove('hidden');
        }} else {{
          cancBanner.classList.add('hidden');
          cancBanner.textContent = '';
        }}
      }}
      document.getElementById('k-settled').textContent = cancAll.length >= DATA.races.length && DATA.races.length > 0
        ? '中止'
        : settledAll.length + 'R';

      document.getElementById('cnt-p-all').textContent = sssRaces.length;
      const pGoldEl = document.getElementById('cnt-p-gold');
      if (pGoldEl) pGoldEl.textContent = sssRaces.filter(r => !r.settlement && isGoldenPickRace(r)).length;
      document.getElementById('cnt-p-ev').textContent = sssRaces.filter(r => !r.settlement && !r.isCanceled && isEvOkRace(r)).length;
      document.getElementById('cnt-p-ss').textContent = ssRaces.length;
      document.getElementById('cnt-p-s').textContent = sRaces.length;
      document.getElementById('cnt-a-all').textContent = DATA.races.length;
      const aGoldEl = document.getElementById('cnt-a-gold');
      if (aGoldEl) aGoldEl.textContent = DATA.races.filter(r => !r.settlement && isGoldenPickRace(r)).length;
      document.getElementById('cnt-a-ev').textContent = DATA.races.filter(r => !r.settlement && !r.isCanceled && isEvOkRace(r)).length;
      document.getElementById('cnt-a-ss').textContent = ssRaces.length;
      document.getElementById('cnt-a-s').textContent = sRaces.length;
      document.getElementById('cnt-a-a').textContent = DATA.races.filter(r => r.tier === 'A').length;
      document.getElementById('cnt-a-b').textContent = DATA.races.filter(r => r.tier === 'B').length;
      document.getElementById('cnt-a-up').textContent = DATA.races.filter(r => r.tier === 'UPSET').length;
      document.getElementById('cnt-u-all').textContent = upsetListAll.length;
      document.getElementById('cnt-u-big').textContent = upsetListAll.filter(r => r.upsetScore >= 83 || r.bigUpsetPct >= 45).length;
      document.getElementById('cnt-u-mid').textContent = upsetListAll.filter(r => r.upsetScore < 83 && r.bigUpsetPct < 45).length;

      populateVenueSelect('picks-venue', state.picksVenue);
      populateVenueSelect('all-venue', state.allVenue);
      populateVenueSelect('upset-venue', state.upsetVenue);
    }}

    let refreshing = false;
    let updResetTimer = null;
    async function refreshLatestData(manual) {{
      if (refreshing || typeof fetch !== 'function') return;
      if (typeof location !== 'undefined' && location.protocol === 'file:') return;
      if (typeof viewingArchiveYmd !== 'undefined' && viewingArchiveYmd && !manual) return;
      if (typeof viewingArchiveYmd !== 'undefined' && viewingArchiveYmd && manual) {{
        viewingArchiveYmd = null;
        if (typeof updateArchiveBannerUI === 'function') updateArchiveBannerUI();
      }}
      refreshing = true;
      const updEl = document.getElementById('upd-lbl');
      if (updResetTimer) {{ clearTimeout(updResetTimer); updResetTimer = null; }}
      if (manual && updEl) updEl.textContent = '確認中…';
      let feedback = null;
      try {{
        const resp = await fetch('./client_data.json?t=' + Date.now(), {{ cache: 'no-store' }});
        if (resp.ok) {{
          const fresh = await resp.json();
          if (fresh && Array.isArray(fresh.races)) {{
            const prevKey = DATA.dayLabel + '|' + DATA.updatedHm + '|' + settledAll.length;
            const nextSettled = fresh.races.filter(r => Boolean(r.settlement)).length;
            const nextKey = fresh.dayLabel + '|' + fresh.updatedHm + '|' + nextSettled;
            const changed = nextKey !== prevKey;
            if (manual || changed) {{
              Object.assign(DATA, fresh);
              syncDataUI();
              renderActiveTab();
            }}
            if (manual) {{
              feedback = changed ? ('✅ ' + DATA.updatedHm + 'に更新!') : ('✓ 最新済 (' + DATA.updatedHm + ')');
            }}
          }}
        }} else if (manual) {{
          feedback = '⚠️ 取得失敗';
        }}
      }} catch (e) {{
        if (manual) feedback = '⚠️ 通信エラー';
      }} finally {{
        if (updEl) {{
          if (feedback) {{
            updEl.textContent = feedback;
            updResetTimer = setTimeout(() => {{
              updEl.textContent = DATA.updatedHm + ' 更新 🔄';
              updResetTimer = null;
            }}, 1800);
          }} else {{
            updEl.textContent = DATA.updatedHm + ' 更新 🔄';
          }}
        }}
        refreshing = false;
      }}
    }}

    const SYNC_WEBHOOK_URL = '';
    const SYNC_WEBHOOK_KEY = 'keirin_gas_webhook_v1';
    const GH_WORKFLOW_URL = 'https://github.com/haji84/RACE-AI/actions/workflows/keirin-v36-site-daily.yml';
    let syncRunning = false;
    (function initWebhookFromQuery() {{
      try {{
        if (typeof location !== 'undefined' && location.search) {{
          const params = new URLSearchParams(location.search);
          const wh = (params.get('webhook') || '').trim();
          if (wh.startsWith('https://script.google.com/macros/s/')) {{
            localStorage.setItem(SYNC_WEBHOOK_KEY, wh);
          }}
        }}
      }} catch (e) {{}}
    }})();
    function getSyncWebhookUrl() {{
      if (SYNC_WEBHOOK_URL) return SYNC_WEBHOOK_URL;
      try {{ return (localStorage.getItem(SYNC_WEBHOOK_KEY) || '').trim(); }} catch (e) {{ return ''; }}
    }}
    async function pollUntilFresh(btn, prevStamp) {{
      let updated = false;
      for (let step = 1; step <= 18; step++) {{
        if (btn) btn.textContent = '⚡集計 ' + (step * 5) + '秒';
        await new Promise(r => setTimeout(r, 5000));
        try {{
          const cresp = await fetch('./client_data.json?t=' + Date.now(), {{ cache: 'no-store' }});
          if (cresp.ok) {{
            const fresh = await cresp.json();
            if (fresh && Array.isArray(fresh.races)) {{
              const ns = fresh.races.filter(x => Boolean(x.settlement)).length;
              const nextStamp = fresh.dayLabel + '|' + fresh.updatedHm + '|' + ns;
              if (nextStamp !== prevStamp) {{
                Object.assign(DATA, fresh);
                syncDataUI();
                renderActiveTab();
                updated = true;
                break;
              }}
            }}
          }}
        }} catch (e) {{}}
      }}
      if (btn) {{
        btn.textContent = updated ? '✅完了!' : '⚡完了待ち';
        setTimeout(() => {{ btn.textContent = '⚡照合'; }}, 2500);
      }}
    }}
    async function triggerServerSync() {{
      if (syncRunning) return;
      const btn = document.getElementById('btn-sync-now');
      const webhookUrl = getSyncWebhookUrl();
      const prevStamp = DATA.dayLabel + '|' + DATA.updatedHm + '|' + settledAll.length;
      if (webhookUrl) {{
        syncRunning = true;
        if (btn) btn.textContent = '⚡実行中…';
        try {{
          await fetch(webhookUrl + (webhookUrl.includes('?') ? '&' : '?') + 't=' + Date.now(), {{ mode: 'no-cors', cache: 'no-store' }});
          await pollUntilFresh(btn, prevStamp);
        }} catch (e) {{
          if (btn) btn.textContent = '⚠️失敗';
          setTimeout(() => {{ if (btn) btn.textContent = '⚡照合'; }}, 2000);
        }} finally {{
          syncRunning = false;
        }}
        return;
      }}
      // Zero-token direct launch: open GitHub's Run workflow page (uses existing GitHub Safari login) & auto-poll
      try {{ window.open(GH_WORKFLOW_URL, '_blank', 'noopener,noreferrer'); }} catch (e) {{}}
      syncRunning = true;
      try {{
        await pollUntilFresh(btn, prevStamp);
      }} finally {{
        syncRunning = false;
      }}
    }}

    function renderPaceBattleHtml(race) {{
      const pb = race.paceBattle;
      if (!pb) return '';
      const borderCol = pb.level === 'danger' ? 'rgba(220,38,38,0.45)' : (pb.level === 'warn' ? 'rgba(217,119,6,0.4)' : (pb.level === 'calm' ? 'rgba(22,163,74,0.35)' : 'var(--border)'));
      const lblCls = pb.level === 'danger' ? 'err' : (pb.level === 'warn' ? 'warn' : (pb.level === 'calm' ? 'ok' : 'muted'));
      const runners = (pb.runners || []).map(rn =>
        '<span style="display:inline-flex;align-items:center;gap:2px;white-space:nowrap;">' +
          '<span class="car car-' + rn.car + '" style="width:16px;height:16px;font-size:9.5px;">' + rn.car + '</span>' +
          '<span>' + rn.name + '(B' + rn.bCount + ')</span>' +
        '</span>'
      ).join('<span class="muted" style="margin:0 2px;">vs</span>');
      return '<div style="padding:5px 7px;border-radius:8px;background:var(--card);border:1px solid ' + borderCol + ';font-size:11px;display:flex;flex-direction:column;gap:3px;">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">' +
          '<strong class="' + lblCls + '">🔥 先行展開：' + pb.label + '</strong>' +
          (pb.bClashPct > 0 ? '<span class="muted" style="font-size:10px;">衝突度' + pb.bClashPct + '%</span>' : '') +
        '</div>' +
        '<div class="muted" style="font-size:10px;">' + pb.summary + '</div>' +
        (runners ? '<div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;font-size:10.5px;">' + runners + '</div>' : '') +
      '</div>';
    }}

    function renderLineBanteHtml(race) {{
      const items = race.lineBante || [];
      if (!items.length) {{
        const bCls = race.banteType === 'switcher' ? 'bante switcher' : (race.banteType === 'risk' ? 'bante risk' : 'bante');
        return '<div class="' + bCls + '"><strong>番手診断：</strong>' + race.banteText + '</div>';
      }}
      const rows = items.map(bp => {{
        const isMain = bp.leadCar === race.top1Car;
        const cCls = bp.chaseLevel === 'ok' ? 'ok' : (bp.chaseLevel === 'risk' ? 'err' : 'warn');
        const rCls = bp.resType === 'switcher' ? 'ok' : (bp.resType === 'risk' ? 'err' : 'muted');
        const trailingRows = (bp.trailing || []).map(tr => {{
          const tcCls = tr.chaseLevel === 'ok' ? 'ok' : (tr.chaseLevel === 'risk' ? 'err' : 'warn');
          const tsukiPct = Number(tr.tsukiWinPct || 0);
          const tsukiStr = tsukiPct >= 3 ? ('・突抜1着' + tsukiPct.toFixed(0) + '%') : '';
          return '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;padding:3px 6px 2px 14px;border-top:1px dashed var(--border);font-size:10.5px;">' +
            '<div style="display:flex;align-items:center;gap:4px;min-width:0;flex-wrap:wrap;">' +
              '<span class="muted">└ ' + tr.pos + '番手</span>' +
              '<span class="car car-' + tr.car + '" style="width:16px;height:16px;font-size:9.5px;">' + tr.car + '</span>' +
              '<strong style="white-space:nowrap;">' + tr.name + '</strong>' +
              (tr.tsukiAlert ? '<span style="font-size:9px;padding:0 4px;border-radius:4px;background:rgba(124,58,237,0.14);color:var(--purple);font-weight:800;">⚡突抜警戒</span>' : '') +
            '</div>' +
            '<div style="text-align:right;flex-shrink:0;">' +
              '<div class="' + tcCls + '" style="font-size:10.5px;font-weight:800;">' + tr.chaseLabel + ' <span style="font-weight:700;">' + tr.follow3Pct.toFixed(0) + '%</span></div>' +
              '<div class="muted" style="font-size:9px;">2着' + tr.follow2Pct.toFixed(0) + '%' + tsukiStr + (tr.note ? '・' + tr.note : '') + '</div>' +
            '</div>' +
          '</div>';
        }}).join('');
        const sashiPct = Number(bp.sashiWinPct || 0);
        const sashiStr = sashiPct >= 5 ? ('・差し1着' + sashiPct.toFixed(0) + '%') : '';
        return '<div style="border-radius:7px;background:var(--card);border:1px solid ' + (bp.chaseLevel === 'risk' ? 'rgba(220,38,38,0.35)' : (bp.chaseLevel === 'ok' ? 'rgba(22,163,74,0.3)' : 'var(--border)')) + ';font-size:11px;overflow:hidden;">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;padding:4px 6px;">' +
            '<div style="display:flex;align-items:center;gap:4px;min-width:0;flex-wrap:wrap;">' +
              '<span class="car car-' + bp.leadCar + '" style="width:18px;height:18px;font-size:10px;">' + bp.leadCar + '</span>' +
              '<span class="muted">→</span>' +
              '<span class="car car-' + bp.banteCar + '" style="width:18px;height:18px;font-size:10px;">' + bp.banteCar + '</span>' +
              '<strong style="white-space:nowrap;">' + bp.banteName + '</strong>' +
              (isMain ? '<span class="badge badge-ss" style="font-size:9px;padding:0 4px;">軸</span>' : '') +
              (bp.sashiAlert ? '<span style="font-size:9px;padding:0 4px;border-radius:4px;background:rgba(124,58,237,0.14);color:var(--purple);font-weight:800;">⚡差し逆転</span>' : '') +
              '<span class="' + rCls + '" style="font-size:10px;">[' + bp.resLabel + ']</span>' +
            '</div>' +
            '<div style="text-align:right;flex-shrink:0;">' +
              '<div class="' + cCls + '" style="font-size:11px;font-weight:800;">' + bp.chaseLabel + ' <span style="font-weight:700;">' + bp.follow3Pct.toFixed(0) + '%</span></div>' +
              '<div class="muted" style="font-size:9.5px;">2着' + bp.follow2Pct.toFixed(0) + '%' + sashiStr + (bp.note ? '・' + bp.note : '') + '</div>' +
            '</div>' +
          '</div>' +
          trailingRows +
        '</div>';
      }}).join('');
      return '<div style="display:flex;flex-direction:column;gap:4px;border-top:1px solid var(--border);padding-top:6px;">' +
        '<div style="font-size:11px;font-weight:800;color:var(--muted);">🧲 各ライン番手・3番手の追走診断（千切れず追走できるか）</div>' +
        rows +
      '</div>';
    }}

    function renderComebackHtml(race) {{
      const list = race.comeback || [];
      if (!list.length) return '';
      const rows = list.map(cb => {{
        const bd = cb.level === 'danger'
          ? 'rgba(220,38,38,0.45)'
          : (cb.level === 'warn' ? 'rgba(217,119,6,0.4)' : 'rgba(22,163,74,0.35)');
        const bg = cb.level === 'danger'
          ? 'rgba(220,38,38,0.06)'
          : (cb.level === 'warn' ? 'rgba(217,119,6,0.06)' : 'rgba(22,163,74,0.05)');
        const colCls = cb.level === 'danger' ? 'err' : (cb.level === 'warn' ? 'warn' : 'ok');
        return '<div style="border-radius:7px;background:' + bg + ';border:1px solid ' + bd + ';padding:4px 6px;font-size:11px;display:flex;flex-direction:column;gap:2px;">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">' +
            '<span style="display:inline-flex;align-items:center;gap:4px;font-weight:800;">' +
              '<span class="car car-' + cb.car + '" style="width:18px;height:18px;font-size:10px;">' + cb.car + '</span>' +
              cb.name +
              (cb.isAxis ? ' <span class="badge badge-ss" style="font-size:9px;padding:0 4px;">軸</span>' : '') +
            '</span>' +
            '<strong class="' + colCls + '" style="font-size:10.5px;">' + cb.label + '</strong>' +
          '</div>' +
          '<div class="muted" style="font-size:10px;">' + cb.detail + '</div>' +
        '</div>';
      }}).join('');
      return '<div style="display:flex;flex-direction:column;gap:4px;border-top:1px solid var(--border);padding-top:6px;">' +
        '<div style="font-size:11px;font-weight:800;color:var(--muted);">🩹 復帰戦・落車明け 個人診断（過去5万R検証＋選手個人実績）</div>' +
        rows +
      '</div>';
    }}

    function renderDarkHorseAlertsHtml(race) {{
      const list = (race.riderCharts || []).filter(rc => rc.dhAlert);
      if (!list.length) return '';
      list.sort((a, b) => (b.dhAlert.score || 0) - (a.dhAlert.score || 0));
      const rows = list.slice(0, 3).map(rc => {{
        const dh = rc.dhAlert;
        const isHimo = String(dh.tag || '').includes('ヒモ');
        const bd = isHimo ? 'rgba(217,119,6,0.4)' : 'rgba(124,58,237,0.4)';
        const bg = isHimo ? 'rgba(217,119,6,0.06)' : 'rgba(124,58,237,0.06)';
        const colStyle = isHimo ? 'color:var(--gold);' : 'color:var(--purple);';
        return '<button type="button" data-chart-car="' + race.id + ':' + rc.car + '" style="width:100%;text-align:left;cursor:pointer;border-radius:7px;background:' + bg + ';border:1px solid ' + bd + ';padding:4px 6px;font-size:11px;display:flex;flex-direction:column;gap:2px;color:var(--fg);">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;width:100%;">' +
            '<span style="display:inline-flex;align-items:center;gap:4px;font-weight:800;">' +
              '<span class="car car-' + rc.car + '" style="width:18px;height:18px;font-size:10px;">' + rc.car + '</span>' +
              rc.name + ' <span class="muted" style="font-size:10px;">[' + rc.role + ']</span>' +
            '</span>' +
            '<strong style="font-size:10.5px;' + colStyle + '">' + dh.tag + ' ▸</strong>' +
          '</div>' +
          '<div class="muted" style="font-size:10px;">' + dh.detail + '</div>' +
        '</button>';
      }}).join('');
      return '<div style="display:flex;flex-direction:column;gap:4px;border-top:1px solid var(--border);padding-top:6px;">' +
        '<div style="font-size:11px;font-weight:800;color:var(--purple);">🕵️ 穴候補レーダー（単騎・別線・ヒモ穴／タップでカルテ）</div>' +
        rows +
      '</div>';
    }}

    function renderRadarSvg(scores) {{
      const labels = ['先行力', '捲り', '差し', '現在の調子', 'バンク相性', '戦術対応'];
      const vals = (scores && scores.length === 6) ? scores : [50, 50, 50, 50, 50, 50];
      const cx = 120, cy = 96, R = 64;
      const pt = (i, ratio) => {{
        const ang = (-Math.PI / 2) + (i * Math.PI / 3);
        return [cx + Math.cos(ang) * R * ratio, cy + Math.sin(ang) * R * ratio];
      }};
      const rings = [0.25, 0.5, 0.75, 1.0].map(r => {{
        const pts = [0, 1, 2, 3, 4, 5].map(i => pt(i, r).map(v => v.toFixed(1)).join(',')).join(' ');
        return '<polygon points="' + pts + '" fill="none" stroke="var(--border)" stroke-width="1"/>';
      }}).join('');
      const axes = [0, 1, 2, 3, 4, 5].map(i => {{
        const p = pt(i, 1.0);
        return '<line x1="' + cx + '" y1="' + cy + '" x2="' + p[0].toFixed(1) + '" y2="' + p[1].toFixed(1) + '" stroke="var(--border)" stroke-width="1"/>';
      }}).join('');
      const polyPts = vals.map((v, i) => pt(i, Math.max(0.15, Math.min(1.0, Number(v || 50) / 100))).map(x => x.toFixed(1)).join(',')).join(' ');
      const dots = vals.map((v, i) => {{
        const p = pt(i, Math.max(0.15, Math.min(1.0, Number(v || 50) / 100)));
        return '<circle cx="' + p[0].toFixed(1) + '" cy="' + p[1].toFixed(1) + '" r="3.2" fill="var(--primary)"/>';
      }}).join('');
      const lblOffsets = [
        [0, -10, 'middle'], [10, -2, 'start'], [10, 8, 'start'],
        [0, 14, 'middle'], [-10, 8, 'end'], [-10, -2, 'end'],
      ];
      const lbls = labels.map((lb, i) => {{
        const p = pt(i, 1.08);
        const o = lblOffsets[i];
        return '<text x="' + (p[0] + o[0]).toFixed(1) + '" y="' + (p[1] + o[1]).toFixed(1) + '" text-anchor="' + o[2] + '" font-size="10" font-weight="700" fill="var(--muted)">' + lb + '</text>';
      }}).join('');
      return '<svg viewBox="0 0 240 192" style="width:100%;max-width:240px;height:auto;display:block;margin:0 auto;">' +
        rings + axes +
        '<polygon points="' + polyPts + '" fill="rgba(37,99,235,0.20)" stroke="var(--primary)" stroke-width="2"/>' +
        dots + lbls +
      '</svg>';
    }}

    function renderRiderChartsHtml(race) {{
      const list = race.riderCharts || [];
      if (!list.length) return '';
      const isOpen = Boolean(state.chartOpen[race.id]);
      const toggleBtn = '<button type="button" class="expand-btn" data-chart-toggle="' + race.id + '" style="display:flex;justify-content:space-between;align-items:center;padding:7px 10px;background:var(--card);border-color:rgba(37,99,235,0.35);color:var(--primary);">' +
        '<span>📋 出走表・選手カルテ（全' + list.length + '車・コメント付）</span>' +
        '<span>' + (isOpen ? '閉じる ▲' : '開く ▾') + '</span>' +
      '</button>';
      if (!isOpen) return toggleBtn;

      const selCar = state.chartRider[race.id] || (list.find(x => x.car === race.top1Car) ? race.top1Car : list[0].car);
      const cur = list.find(x => x.car === selCar) || list[0];

      const listRows = list.map(rc => {{
        const active = rc.car === cur.car;
        const topSkill = (rc.skills && rc.skills.length) ? rc.skills[0].lbl : '';
        return '<button type="button" data-chart-car="' + race.id + ':' + rc.car + '" style="width:100%;text-align:left;cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:6px;padding:6px 8px;border-radius:8px;border:1px solid ' + (active ? 'var(--primary)' : 'var(--border)') + ';background:' + (active ? 'rgba(37,99,235,0.10)' : 'var(--card)') + ';color:var(--fg);">' +
          '<div style="display:flex;align-items:center;gap:6px;min-width:0;flex:1;">' +
            '<span class="car car-' + rc.car + '">' + rc.car + '</span>' +
            '<div style="min-width:0;flex:1;">' +
              '<div style="font-size:12.5px;font-weight:800;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' + rc.name + ' <span class="muted" style="font-size:10px;font-weight:700;">' + rc.cls + '・' + rc.style + '・' + rc.role + (rc.pts ? ' ' + rc.pts.toFixed(1) : '') + '</span></div>' +
              '<div class="muted" style="font-size:10px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' + (rc.comment ? '💬 ' + rc.comment : (topSkill || '直近B' + rc.bCnt)) + '</div>' +
            '</div>' +
          '</div>' +
          '<div style="text-align:right;flex-shrink:0;">' +
            '<div style="font-size:11.5px;font-weight:800;color:var(--primary);">1着 ' + rc.p1.toFixed(0) + '%</div>' +
            '<div class="muted" style="font-size:9.5px;">3着内 ' + rc.p3.toFixed(0) + '% ' + (active ? '▾' : '›') + '</div>' +
          '</div>' +
        '</button>';
      }}).join('');

      const skillChips = (cur.skills || []).map(sk => {{
        const bg = sk.cls === 'err' ? 'var(--error-bg)' : (sk.cls === 'warn' ? 'var(--warning-bg)' : (sk.cls === 'purple' ? 'var(--purple-bg)' : (sk.cls === 'ok' ? 'var(--success-bg)' : 'rgba(37,99,235,0.12)')));
        const fg = sk.cls === 'err' ? 'var(--error)' : (sk.cls === 'warn' ? 'var(--gold)' : (sk.cls === 'purple' ? 'var(--purple)' : (sk.cls === 'ok' ? 'var(--success)' : 'var(--primary)')));
        return '<span style="font-size:10.5px;font-weight:800;padding:2px 7px;border-radius:999px;background:' + bg + ';color:' + fg + ';">' + sk.lbl + '</span>';
      }}).join('');

      const recentHtml = (cur.recent && cur.recent.length)
        ? cur.recent.map(rk => {{
            const n = parseInt(rk, 10);
            const col = n === 1 ? 'var(--error)' : (n === 2 ? 'var(--primary)' : (n === 3 ? 'var(--success)' : (isNaN(n) ? 'var(--warning)' : 'var(--fg)')));
            return '<span style="font-weight:800;color:' + col + ';">' + rk + '</span>';
          }}).join(' <span class="muted">・</span> ')
        : '<span class="muted">過去データ集計中</span>';

      const maxBar = Math.max(20, ...((cur.rankDist || [20]).map(Number)));
      const barsHtml = (cur.rankDist || []).map((pct, idx) => {{
        const w = Math.max(4, Math.round((Number(pct) / maxBar) * 100));
        const bCol = idx === 0 ? 'var(--primary)' : (idx <= 2 ? 'var(--success)' : 'var(--muted)');
        return '<div style="display:flex;align-items:center;gap:6px;font-size:11px;">' +
          '<span class="muted" style="width:24px;font-weight:700;">' + (idx + 1) + '着</span>' +
          '<div style="flex:1;height:8px;border-radius:999px;background:var(--bg);border:1px solid var(--border);overflow:hidden;">' +
            '<div style="width:' + w + '%;height:100%;border-radius:999px;background:' + bCol + ';"></div>' +
          '</div>' +
          '<span style="width:34px;text-align:right;font-weight:800;font-variant-numeric:tabular-nums;">' + Number(pct).toFixed(0) + '%</span>' +
        '</div>';
      }}).join('');

      const detailCard =
        '<div style="background:var(--card);border:1px solid var(--primary);border-radius:12px;padding:10px;display:flex;flex-direction:column;gap:8px;">' +
          '<div class="row">' +
            '<div style="display:flex;align-items:center;gap:7px;">' +
              '<span class="car car-' + cur.car + '" style="width:26px;height:26px;font-size:13px;">' + cur.car + '</span>' +
              '<div>' +
                '<div style="font-size:15px;font-weight:800;">' + cur.name + ' <span class="muted" style="font-size:11px;">' + cur.pref + (cur.age ? '/' + cur.age + '歳' : '') + (cur.kyu ? '/' + cur.kyu + '期' : '') + '</span></div>' +
                '<div class="muted" style="font-size:11px;">' + cur.cls + '・' + cur.style + '・' + cur.role + (cur.pts ? '・得点 ' + cur.pts.toFixed(1) : '') + '・B' + cur.bCnt + '</div>' +
              '</div>' +
            '</div>' +
          '</div>' +
          (skillChips ? '<div style="display:flex;flex-wrap:wrap;gap:4px;">' + skillChips + '</div>' : '') +
          '<div style="border-top:1px solid var(--border);padding-top:6px;">' +
            '<div class="muted" style="font-size:10.5px;font-weight:700;margin-bottom:2px;">能力バランス（過去DB＆v4.2実データ）</div>' +
            renderRadarSvg(cur.radar) +
          '</div>' +
          '<div class="grid2">' +
            '<div class="subbox" style="padding:6px 8px;gap:2px;">' +
              '<div class="muted" style="font-size:10px;">' + race.venue + 'バンク3連対率</div>' +
              '<div style="font-size:16px;font-weight:800;color:var(--primary);">' + (cur.vPct !== null && cur.vPct !== undefined ? (cur.vPct.toFixed(1) + '%') : '---') + '</div>' +
              '<div class="muted" style="font-size:10px;">' + (cur.vN ? (cur.vW3 + '/' + cur.vN + '走') : '当場データなし') + '</div>' +
            '</div>' +
            '<div class="subbox" style="padding:6px 8px;gap:2px;">' +
              '<div class="muted" style="font-size:10px;">直近着順（新しい順）</div>' +
              '<div style="font-size:13px;letter-spacing:0.5px;margin-top:2px;">' + recentHtml + '</div>' +
              (cur.h2h ? '<div class="muted" style="font-size:9.5px;">⚔️ ' + cur.h2h + '</div>' : '') +
            '</div>' +
          '</div>' +
          '<div style="border-top:1px solid var(--border);padding-top:6px;display:flex;flex-direction:column;gap:4px;">' +
            '<div style="font-size:11.5px;font-weight:800;">今回のレースでの着順予測（v4.2 AI）</div>' +
            '<div class="grid3" style="margin-bottom:2px;">' +
              '<div class="subbox" style="padding:4px;"><div class="muted" style="font-size:10px;">1着確率</div><strong style="font-size:15px;color:var(--primary);">' + cur.p1.toFixed(0) + '%</strong></div>' +
              '<div class="subbox" style="padding:4px;"><div class="muted" style="font-size:10px;">2着以内</div><strong style="font-size:15px;">' + cur.p2.toFixed(0) + '%</strong></div>' +
              '<div class="subbox" style="padding:4px;"><div class="muted" style="font-size:10px;">3着以内</div><strong style="font-size:15px;color:var(--success);">' + cur.p3.toFixed(0) + '%</strong></div>' +
            '</div>' +
            barsHtml +
          '</div>' +
          (cur.comment ? '<div class="subbox" style="padding:6px 8px;gap:2px;"><div style="font-size:11px;font-weight:800;">💬 本人コメント（kdreams）</div><div style="font-size:12px;">' + cur.comment + '</div></div>' : '') +
          '<div class="subbox" style="padding:6px 8px;gap:2px;"><div style="font-size:11px;font-weight:800;">🧠 今回の戦術分析</div><div style="font-size:11.5px;line-height:1.5;">' + cur.tactic + '</div></div>' +
        '</div>';

      return '<div style="display:flex;flex-direction:column;gap:7px;">' +
        toggleBtn +
        '<div style="display:flex;flex-direction:column;gap:4px;">' + listRows + '</div>' +
        detailCard +
      '</div>';
    }}

    syncDataUI();

    function badgeCls(race) {{
      if (race.isSsPlus) return 'badge badge-ssp';
      if (race.tier === 'SS') return 'badge badge-ss';
      if (race.tier === 'S') return 'badge badge-s';
      if (race.tier === 'A') return 'badge badge-a';
      if (race.tier === 'UPSET') return 'badge badge-upset';
      return 'badge badge-b';
    }}

    function getManualScratchSet(raceId) {{
      return new Set((state.manualScratch[raceId] || []).map(Number));
    }}

    function comboHasScratch(combo, scSet) {{
      if (!scSet || !scSet.size) return false;
      const parts = String(combo || '').split(/[-=]/);
      for (let i = 0; i < parts.length; i++) {{
        if (scSet.has(parseInt(parts[i], 10))) return true;
      }}
      return false;
    }}

    function filterScratchCombos(list, scSet) {{
      const src = list || [];
      if (!scSet || !scSet.size) return src;
      const kept = src.filter(it => !comboHasScratch(it.combo, scSet));
      const origSum = src.reduce((s, it) => s + Number(it.prob || 0), 0);
      const keptSum = kept.reduce((s, it) => s + Number(it.prob || 0), 0);
      const scale = (origSum > 0 && keptSum > 0) ? Math.min(2.5, origSum / keptSum) : 1.0;
      return kept.map(it => Object.assign({{}}, it, {{ prob: Math.min(99.9, Number(it.prob || 0) * scale) }}));
    }}

    function renderBetRecHtml(race) {{
      const br = race.betRec;
      if (!br) return '';
      const bg = br.kind === 'trifecta'
        ? 'rgba(37,99,235,0.08)'
        : (br.kind === 'exacta'
          ? 'rgba(22,163,74,0.08)'
          : (br.kind === 'trio' ? 'rgba(124,58,237,0.08)' : (br.kind === 'quinella' ? 'rgba(217,119,6,0.09)' : 'var(--card)')));
      const bd = br.kind === 'trifecta'
        ? 'rgba(37,99,235,0.35)'
        : (br.kind === 'exacta'
          ? 'rgba(22,163,74,0.35)'
          : (br.kind === 'trio' ? 'rgba(124,58,237,0.35)' : (br.kind === 'quinella' ? 'rgba(217,119,6,0.4)' : 'var(--border)')));
      const cls = br.kind === 'trifecta' ? '' : (br.kind === 'exacta' ? 'ok' : (br.kind === 'quinella' ? 'warn' : ''));
      const colStyle = br.kind === 'trifecta' ? 'color:var(--primary);' : (br.kind === 'trio' ? 'color:var(--purple);' : '');
      return '<div style="padding:6px 8px;border-radius:8px;background:' + bg + ';border:1px solid ' + bd + ';font-size:11px;display:flex;flex-direction:column;gap:2px;">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">' +
          '<strong class="' + cls + '" style="' + colStyle + '">💡 おすすめ券種：' + br.badge + '</strong>' +
        '</div>' +
        '<div style="font-size:10.5px;">' + br.reason + '</div>' +
        (br.sub ? '<div class="muted" style="font-size:9.5px;">' + br.sub + '</div>' : '') +
      '</div>';
    }}

    function renderScratchBannerHtml(race) {{
      const autoSc = race.scratchedCars || [];
      const manSc = Array.from(getManualScratchSet(race.id)).sort((a, b) => a - b);
      let out = '';
      if (autoSc.length) {{
        out += '<div class="bante risk" style="border-color:rgba(220,38,38,0.5);background:rgba(220,38,38,0.06);"><strong>⚠️ 欠場反映済（' + autoSc.map(c => c + '番').join('・') + ' 欠車）：</strong>欠場車を除外してライン組み直し・v4.2 AI再予想済み</div>';
      }}
      if (manSc.length) {{
        out += '<div class="bante" style="border-color:var(--purple);color:var(--purple);background:rgba(124,58,237,0.06);"><strong>⚡ 手動欠場除外中（' + manSc.map(c => c + '番').join('・') + ' 抜き）：</strong>欠場車を含む買い目を即席除外・再配分して表示中</div>';
      }}
      return out;
    }}

    function renderManualScratchBar(race) {{
      if (race.settlement) return '';
      const activeCars = (race.activeCars && race.activeCars.length) ? race.activeCars : [1, 2, 3, 4, 5, 6, 7];
      const scSet = getManualScratchSet(race.id);
      const btns = activeCars.map(c => {{
        const on = scSet.has(c);
        return '<button type="button" data-mscratch="' + race.id + ':' + c + '" style="display:inline-flex;align-items:center;justify-content:center;width:24px;height:24px;border-radius:6px;border:1px solid ' + (on ? 'var(--danger)' : 'var(--border)') + ';background:' + (on ? 'rgba(220,38,38,0.16)' : 'var(--card)') + ';color:' + (on ? 'var(--danger)' : 'var(--fg)') + ';font-weight:800;font-size:11px;cursor:pointer;' + (on ? 'text-decoration:line-through;' : '') + '">' + c + '</button>';
      }}).join('');
      const resetBtn = scSet.size ? '<button type="button" data-mscratch-reset="' + race.id + '" style="padding:2px 7px;border-radius:6px;border:1px solid var(--border);background:var(--card);color:var(--muted);font-size:10px;font-weight:700;cursor:pointer;">戻す</button>' : '';
      return '<div style="display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:wrap;border-top:1px solid var(--border);padding-top:6px;">' +
        '<span class="muted" style="font-size:10.5px;font-weight:700;">🚫 急な欠場を即席除外</span>' +
        '<div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;">' + btns + resetBtn + '</div>' +
      '</div>';
    }}

    function allocateBudget100(weights, budget) {{
      const n = (weights || []).length;
      if (!n) return [];
      const bClean = Math.max(100, Math.floor((Number(budget) || 1000) / 100) * 100);
      const minUnits = n;
      const targetUnits = Math.max(minUnits, Math.floor(bClean / 100));
      const extraUnits = targetUnits - minUnits;
      const units = new Array(n).fill(1);
      if (extraUnits <= 0) return units.map(u => u * 100);
      const cleanW = weights.map(w => Math.max(0.0001, Number(w) || 0));
      const wSum = cleanW.reduce((s, w) => s + w, 0) || n;
      // Target total units proportional to weights, floored above minimum 1 unit per ticket
      const exact = cleanW.map(w => Math.max(1, targetUnits * (w / wSum)));
      let used = 0;
      const rems = exact.map((val, idx) => {{
        const fl = Math.max(1, Math.floor(val));
        units[idx] = fl;
        used += fl;
        return {{ idx, frac: val - fl, w: cleanW[idx] }};
      }});
      // If clamping to >=1 caused overshoot, trim from largest >1
      while (used > targetUnits) {{
        let best = -1;
        for (let i = 0; i < n; i++) {{
          if (units[i] > 1 && (best < 0 || units[i] > units[best])) best = i;
        }}
        if (best < 0) break;
        units[best] -= 1;
        used -= 1;
      }}
      // Distribute remaining units by largest fractional remainder (ties broken by higher weight then earlier index)
      if (used < targetUnits) {{
        rems.sort((a, b) => (b.frac - a.frac) || (b.w - a.w) || (a.idx - b.idx));
        let left = targetUnits - used;
        for (let i = 0; i < left; i++) {{
          units[rems[i % n].idx] += 1;
        }}
      }}
      return units.map(u => u * 100);
    }}

    function isWeighted6(race) {{
      if (state.allocMode === 'heavy') return true;
      if (state.allocMode === 'flat') return false;
      return Boolean(race && (race.tier === 'SS' || race.tier === 'S'));
    }}

    function calcStakes(race, mode, budget) {{
      const scSet = getManualScratchSet(race.id);
      const bClean = Math.max(100, Math.floor((Number(budget) || 1000) / 100) * 100);
      if (scSet.size) {{
        const n = mode === '2' ? 2 : (mode === 'dyn' ? 4 : parseInt(mode, 10));
        const pool = filterScratchCombos(race.trifecta, scSet).slice(0, n);
        if (!pool.length) return [];
        const weights = (n === 6 && !isWeighted6(race))
          ? pool.map(() => 1)
          : pool.map(it => Math.pow(Math.max(0.1, it.prob), 1.3));
        const stakes = allocateBudget100(weights, bClean);
        const mult = bClean / 1000;
        return pool.map((it, i) => Object.assign({{}}, it, {{ stake: stakes[i], base6: Math.round(stakes[i] / (mult || 1)) }}));
      }}
      if (mode === '2') {{
        const items = race.sq2 || [];
        const stakes = allocateBudget100(items.map(it => it.stake || 500), bClean);
        return items.map((it, i) => Object.assign({{}}, it, {{ stake: stakes[i], base6: it.stake }}));
      }}
      if (mode === 'dyn') {{
        const items = race.dyn || [];
        const stakes = allocateBudget100(items.map(it => it.stake || 200), bClean);
        return items.map((it, i) => Object.assign({{}}, it, {{ stake: stakes[i], base6: it.stake }}));
      }}
      const n = parseInt(mode, 10);
      const items = (race.trifecta || []).slice(0, n);
      if (n === 6 && isWeighted6(race)) {{
        const stakes = allocateBudget100(items.map(it => it.base6 || 100), bClean);
        return items.map((it, i) => Object.assign({{}}, it, {{ stake: stakes[i] }}));
      }}
      const stakes = allocateBudget100(items.map(() => 1), bClean);
      return items.map((it, i) => Object.assign({{}}, it, {{ stake: stakes[i] }}));
    }}

    function tierHtml(item, idx, mode, race) {{
      if (mode === '2') return idx === 0 ? '<span class="tier tier-hot">💎 本命1点</span>' : '<span class="tier tier-main">⭐ 対抗2点</span>';
      if (mode === 'dyn') return idx === 0 ? '<span class="tier tier-hot">🎯 絞り軸</span>' : '<span class="tier tier-main">📌 厳選</span>';
      if (mode !== '6' || !isWeighted6(race)) return idx === 0 ? '<span class="tier tier-main">本命</span>' : '<span class="tier tier-sub">均等</span>';
      if (item.base6 >= 300) return '<span class="tier tier-hot">🔥 厚張り</span>';
      if (item.base6 >= 200) return '<span class="tier tier-main">⭐ 本線</span>';
      return '<span class="tier tier-sub">📌 押さえ</span>';
    }}

    function linesHtml(lines, contested, contestedGroups, contestedCars) {{
      if (contested) {{
        const cSet = new Set((contestedCars || []).map(Number));
        const grps = (contestedGroups && contestedGroups.length) ? contestedGroups : (lines || []);
        if (grps.length) {{
          const rendered = grps.map(g => {{
            let out = '';
            let i = 0;
            while (i < g.length) {{
              if (cSet.has(Number(g[i]))) {{
                const run = [];
                while (i < g.length && cSet.has(Number(g[i]))) {{ run.push(g[i]); i++; }}
                out += '<span style="display:inline-flex;align-items:center;gap:2px;padding:1px 5px;border-radius:6px;background:rgba(220,38,38,0.14);border:1px solid rgba(220,38,38,0.45);font-size:10px;font-weight:800;color:#dc2626;">[' +
                  run.map(c => '<span class="car car-' + c + '">' + c + '</span>').join('⚔') + '競り]</span>';
              }} else {{
                out += '<span class="car car-' + g[i] + '">' + g[i] + '</span>';
                i++;
              }}
            }}
            return '<span class="line-pill">' + out + '</span>';
          }}).join('<span class="muted">・</span>');
          return '<div class="lines"><span class="muted" style="font-weight:800">←</span>' + rendered + '</div>';
        }}
        return '<div class="muted" style="color:#dc2626;font-weight:800;">⚠️ 競り発生（並び不確定）</div>';
      }}
      if (!lines || !lines.length) return '<div class="muted">並び予想なし</div>';
      return '<div class="lines"><span class="muted" style="font-weight:800">←</span>' +
        lines.map(g => '<span class="line-pill">' + g.map(c => '<span class="car car-' + c + '">' + c + '</span>').join('') + '</span>').join('<span class="muted">・</span>') +
        '</div>';
    }}

    function fmtYen(v) {{
      if (v === null || v === undefined) return '---';
      return (v > 0 ? '+' : '') + v.toLocaleString() + '円';
    }}

    function liveOddsBlockHtml(race) {{
      const lo = race.liveOdds;
      if (race.settlement || !lo) return '';
      if (!lo.available) {{
        return '';
      }}
      const cls = lo.verdict === 'OK' ? 'ev-banner ev-ok' : (lo.verdict === 'SKIP' ? 'ev-banner ev-skip' : 'ev-banner ev-warn');
      const plan = lo.ev_plan || [];
      const scaledStakes = allocateBudget100(plan.map(x => x.stake || 100), state.budget);
      const planTot = scaledStakes.reduce((s, v) => s + v, 0);
      const rows = plan.map((x, idx) => {{
        const stAmt = scaledStakes[idx] || 100;
        const payAmt = Math.round(stAmt * (Number(x.odds) || 0));
        return '<div class="pick-row"><div><span class="combo">' + x.combo + '</span><span class="muted">' + x.odds.toFixed(1) + '倍 / EV ' + x.ev.toFixed(2) + '</span></div><div class="stake">' + stAmt.toLocaleString() + '円 → ' + payAmt.toLocaleString() + '円</div></div>';
      }}).join('');
      return '<div class="' + cls + '">' + lo.verdict_ja + ' <span style="font-weight:400">(' + lo.source_hm + '取得)</span></div>' +
        (rows ? '<div class="subbox" style="padding:4px 9px;gap:0;"><div class="muted" style="font-weight:800;padding:4px 0;">💴 自動トリガミ回避配分（計 ' + planTot.toLocaleString() + '円）</div>' + rows + '</div>' : '');
    }}

    function calcUpsetStakes(race, mode, budget) {{
      const scSet = getManualScratchSet(race.id);
      const n = mode === '2' ? 2 : (mode === 'dyn' ? 4 : parseInt(mode, 10));
      const baseUpset = filterScratchCombos(race.upsetPicks, scSet);
      const seen = new Set(baseUpset.map(x => x.combo));
      const pool = baseUpset.slice();
      if (pool.length < n) {{
        filterScratchCombos(race.trifecta, scSet).forEach(t => {{
          if (pool.length < n && !seen.has(t.combo)) {{
            seen.add(t.combo);
            pool.push({{ combo: t.combo, prob: t.prob, tag: '本線補完' }});
          }}
        }});
      }}
      const items = pool.slice(0, n);
      if (!items.length) return [];
      const stakes = allocateBudget100(items.map(() => 1), budget);
      return items.map((it, idx) => Object.assign({{}}, it, {{ stake: stakes[idx] }}));
    }}

    function evaluateMarketBet(race, kind, budget) {{
      const st = race.settlement;
      if (!st) return null;
      const scSet = getManualScratchSet(race.id);
      if (kind === 'trifecta') {{
        const curPicks = race.tier === 'UPSET' ? calcUpsetStakes(race, state.mode, budget) : calcStakes(race, state.mode, budget);
        const stake = curPicks.reduce((s, p) => s + p.stake, 0);
        const hitPick = curPicks.find(p => p.combo === st.triCombo);
        const hit = Boolean(hitPick);
        const hitStake = hit ? hitPick.stake : 0;
        const ret = (hit && st.triPayout) ? Math.round((hitStake * st.triPayout) / 100) : 0;
        const lbl = race.tier === 'UPSET' ? ('穴3連単' + curPicks.length + '点') : modeLabel(state.mode, curPicks.length);
        return {{ kind: 'trifecta', label: lbl, skipped: false, hit, hitCombo: hit ? st.triCombo : '', hitStake, hitPayout: st.triPayout || 0, stake, ret, profit: ret - stake, hasPay: st.triPayout !== null && st.triPayout !== undefined }};
      }}
      if (kind === 'exacta') {{
        const exa4 = filterScratchCombos(race.exacta, scSet).slice(0, 4);
        const stakes = allocateBudget100(exa4.map(() => 1), budget);
        let stake = 0, ret = 0, hit = false, hitStake = 0;
        exa4.forEach((e, idx) => {{
          const s = stakes[idx] || 100;
          stake += s;
          if (st.exaCombo === e.combo) {{
            hit = true; hitStake = s;
            if (st.exaPayout) ret = Math.round((s * st.exaPayout) / 100);
          }}
        }});
        return {{ kind: 'exacta', label: '2車単' + Math.max(1, exa4.length) + '点', skipped: false, hit, hitCombo: hit ? st.exaCombo : '', hitStake, hitPayout: st.exaPayout || 0, stake, ret, profit: ret - stake, hasPay: st.exaPayout !== null && st.exaPayout !== undefined }};
      }}
      if (kind === 'trio') {{
        const trio6 = filterScratchCombos(race.trio, scSet).slice(0, 6);
        const stakes = allocateBudget100(trio6.map(() => 1), budget);
        let stake = 0, ret = 0, hit = false, hitStake = 0;
        trio6.forEach((t, idx) => {{
          const s = stakes[idx] || 100;
          stake += s;
          if (st.trioCombo === t.combo) {{
            hit = true; hitStake = s;
            if (st.trioPayout) ret = Math.round((s * st.trioPayout) / 100);
          }}
        }});
        return {{ kind: 'trio', label: '3連複' + Math.max(1, trio6.length) + '点', skipped: false, hit, hitCombo: hit ? st.trioCombo : '', hitStake, hitPayout: st.trioPayout || 0, stake, ret, profit: ret - stake, hasPay: st.trioPayout !== null && st.trioPayout !== undefined }};
      }}
      const qui6 = filterScratchCombos(race.quinella, scSet).slice(0, 6);
      const stakes = allocateBudget100(qui6.map(() => 1), budget);
      let stake = 0, ret = 0, hit = false, hitStake = 0;
      qui6.forEach((q, idx) => {{
        const s = stakes[idx] || 100;
        stake += s;
        if (st.quiCombo === q.combo) {{
          hit = true; hitStake = s;
          if (st.quiPayout) ret = Math.round((s * st.quiPayout) / 100);
        }}
      }});
      return {{ kind: 'quinella', label: '2車複' + Math.max(1, qui6.length) + '点', skipped: false, hit, hitCombo: hit ? st.quiCombo : '', hitStake, hitPayout: st.quiPayout || 0, stake, ret, profit: ret - stake, hasPay: st.quiPayout !== null && st.quiPayout !== undefined }};
    }}

    function evaluateRecBet(race, budget) {{
      const st = race.settlement;
      const br = race.betRec || {{ kind: 'trifecta', short: '3連単6点' }};
      const kind = br.kind || 'trifecta';
      if (!st) return null;
      if (kind === 'caution') {{
        return {{ kind: 'caution', label: '見送り推奨', skipped: true, hit: false, hitCombo: '', hitStake: 0, hitPayout: 0, stake: 0, ret: 0, profit: 0, hasPay: false }};
      }}
      return evaluateMarketBet(race, kind, budget);
    }}

    function getOtherMarketHits(race, ev) {{
      const st = race.settlement;
      if (!st || !ev) return [];
      const hits = [];
      const addRef = (kind, lblFallback) => {{
        const mEv = evaluateMarketBet(race, kind, state.budget);
        if (mEv && mEv.hit) {{
          const plTag = mEv.hasPay ? ('(' + fmtYen(mEv.profit) + ')') : '';
          hits.push(mEv.label + plTag);
        }} else if (lblFallback) {{
          hits.push(lblFallback);
        }}
      }};
      if (ev.kind !== 'trifecta') {{
        const triEv = evaluateMarketBet(race, 'trifecta', state.budget);
        if (triEv && triEv.hit) hits.push(triEv.label + (triEv.hasPay ? '(' + fmtYen(triEv.profit) + ')' : ''));
        else if (st.hit6) hits.push('3連単6点');
        else if (st.hit12) hits.push('3連単12点');
        if (st.hitUpset && !(triEv && triEv.hit && race.tier === 'UPSET')) hits.push('穴3連単6点');
      }}
      if (ev.kind !== 'exacta' && st.hitExa4) addRef('exacta', '2車単4点');
      if (ev.kind !== 'trio' && st.hitTrio6) addRef('trio', '3連複6点');
      if (ev.kind !== 'quinella' && st.hitQui6) addRef('quinella', '2車複6点');
      return hits;
    }}

    function classifySettlementStage(race, ev) {{
      const otherHits = getOtherMarketHits(race, ev);
      if (!ev) return {{ stage: 'pending', otherHits: [] }};
      if (ev.skipped) return {{ stage: 'skipped', otherHits }};
      if (ev.hit) return {{ stage: 'rec_hit', otherHits }};
      if (otherHits.length > 0) return {{ stage: 'ref_hit', otherHits }};
      return {{ stage: 'miss', otherHits: [] }};
    }}

    function settlementBannerHtml(race) {{
      const st = race.settlement;
      if (!st) return '';
      const ev = evaluateRecBet(race, state.budget);
      const clsInfo = classifySettlementStage(race, ev);
      const bCls = clsInfo.stage === 'rec_hit'
        ? 'res-banner hit'
        : (clsInfo.stage === 'ref_hit' ? 'res-banner refhit' : 'res-banner miss');
      const mainTitle = clsInfo.stage === 'skipped'
        ? '⏭️ 見送り推奨レース（投資0円）'
        : (clsInfo.stage === 'rec_hit'
          ? ('🎯 推奨的中！（' + ev.label + '）')
          : (clsInfo.stage === 'ref_hit'
            ? ('△ 他券種的中（推奨 ' + ev.label + ' はハズレ）')
            : ('❌ 不的中（推奨 ' + ev.label + ' ハズレ）')));
      const payStr = st.triPayout ? st.triPayout.toLocaleString() + '円' + (st.triPop ? '（' + st.triPop + '番人気）' : '') : '払戻集計中';
      const exaStr = st.exaCombo ? ('2車単 ' + st.exaCombo + (st.exaPayout ? ' ' + st.exaPayout.toLocaleString() + '円' : '')) : '';
      const unordStr = (st.trioCombo ? ('3連複 ' + st.trioCombo + (st.trioPayout ? ' ' + st.trioPayout.toLocaleString() + '円' : '')) : '') +
        (st.quiCombo ? (' / 2車複 ' + st.quiCombo + (st.quiPayout ? ' ' + st.quiPayout.toLocaleString() + '円' : '')) : '');

      const hitDetail = (ev.hit && ev.hasPay && ev.hitStake > 0 && ev.hitPayout > 0)
        ? ('<div style="font-size:11px;font-weight:700;">' + ev.label + ' 内訳：' + ev.hitCombo + ' に' + ev.hitStake.toLocaleString() + '円 × ' + (ev.hitPayout / 100).toFixed(1) + '倍 ＝ 払戻' + ev.ret.toLocaleString() + '円（投資' + ev.stake.toLocaleString() + '円 → <span class="' + (ev.profit >= 0 ? 'ok' : 'err') + '">' + fmtYen(ev.profit) + '</span>）</div>')
        : '';

      const plStr = ev.skipped
        ? '<span class="muted">収支対象外</span>'
        : (ev.hasPay
          ? (ev.label + '収支: <strong class="' + (ev.profit >= 0 ? 'ok' : 'err') + '">' + fmtYen(ev.profit) + '</strong>')
          : '');

      const refHtml = clsInfo.otherHits.length
        ? '<div style="font-size:10.5px;color:' + (clsInfo.stage === 'ref_hit' ? 'var(--primary)' : 'var(--muted)') + ';font-weight:' + (clsInfo.stage === 'ref_hit' ? '700' : '400') + ';">' + (clsInfo.stage === 'ref_hit' ? '🔵 参考（他券種的中・同予算）：' : '※参考（他券種も的中・同予算）：') + clsInfo.otherHits.join('・') + '</div>'
        : '';

      const upsetTag = st.isBigUpset ? ' <span class="badge badge-upset">万車券</span>' : (st.isMidUpset ? ' <span class="badge" style="background:var(--warning);color:#fff;">中穴</span>' : '');
      return '<div class="' + bCls + '">' +
        '<div class="row"><strong>' + mainTitle + upsetTag + '</strong><span class="muted">' + race.snapshotKind + '</span></div>' +
        '<div>結果：<strong>3連単 ' + st.triCombo + '</strong> ' + payStr + '</div>' +
        '<div class="row"><span class="muted">' + exaStr + '</span><span>' + plStr + '</span></div>' +
        hitDetail +
        (unordStr ? '<div class="muted" style="font-size:11px;">' + unordStr + '</div>' : '') +
        refHtml +
        '</div>';
    }}

    function modeLabel(mode, picksLen) {{
      if (mode === '2') return '厳選2点絞り';
      if (mode === 'dyn') return '動的絞り（' + picksLen + '点）';
      return '3連単 ' + mode + '点';
    }}

    function renderFullCard(race, collapsible) {{
      const scSet = getManualScratchSet(race.id);
      const picks = calcStakes(race, state.mode, state.budget);
      const total = picks.reduce((s, p) => s + p.stake, 0);
      const exaList = filterScratchCombos(race.exacta, scSet);
      const trioList = filterScratchCombos(race.trio, scSet);
      const quiList = filterScratchCombos(race.quinella, scSet);
      const exa4 = exaList.slice(0, 4);
      const trio6 = trioList.slice(0, 6);
      const qui6 = quiList.slice(0, 6);
      const exaStakes = allocateBudget100(exa4.map(() => 1), state.budget);
      const trioStakes = allocateBudget100(trio6.map(() => 1), state.budget);
      const quiStakes = allocateBudget100(qui6.map(() => 1), state.budget);
      const exaTot = exaStakes.reduce((s, v) => s + v, 0);
      const trioTot = trioStakes.reduce((s, v) => s + v, 0);
      const quiTot = quiStakes.reduce((s, v) => s + v, 0);
      const upsetStaked = calcUpsetStakes(race, state.mode, state.budget);
      const upsetTotal = upsetStaked.reduce((s, p) => s + p.stake, 0);
      const shownProb = scSet.size
        ? Math.min(99.9, picks.reduce((s, p) => s + Number(p.prob || 0), 0))
        : race.probs[state.mode];
      const isBought = Boolean(state.bought[race.id]);
      const st = race.settlement;
      const evRec = st ? evaluateRecBet(race, state.budget) : null;
      const stStage = st ? classifySettlementStage(race, evRec) : null;
      const recKind = (race.betRec && race.betRec.kind) || '';
      const recTag = k => recKind === k ? ' <span class="badge" style="font-size:9.5px;padding:1px 5px;background:var(--primary);color:#fff;">⭐ 本命推奨</span>' : '';
      const isExpanded = !collapsible || Boolean(state.expanded[race.id]);
      const bCls = race.banteType === 'switcher' ? 'bante switcher' : (race.banteType === 'risk' ? 'bante risk' : 'bante');
      const cardCls = 'card' + (stStage && stStage.stage === 'rec_hit'
        ? ' card-hit'
        : (stStage && stStage.stage === 'ref_hit'
          ? ' card-refhit'
          : (race.isSsPlus ? ' card-ssp' : (race.tier === 'UPSET' ? ' card-upset' : ''))));
      let statusPill = '<span class="chip-time">発走 ' + race.cutoff + '</span>';
      if (race.isCanceled) {{
        statusPill = '<span class="badge" style="background:rgba(239,68,68,0.16);color:#f87171;border:1px solid rgba(239,68,68,0.45);">⛔ ' + (race.cancelReason || '開催中止') + '</span>';
      }} else if (st && stStage) {{
        if (stStage.stage === 'rec_hit') {{
          statusPill = '<span class="badge badge-hit">🎯 推奨的中</span>';
        }} else if (stStage.stage === 'ref_hit') {{
          statusPill = '<span class="badge badge-refhit">△ ' + stStage.otherHits[0] + '的中</span>';
        }} else if (stStage.stage === 'skipped') {{
          statusPill = '<span class="badge badge-miss">⏭️ 見送り</span>';
        }} else {{
          statusPill = '<span class="badge badge-miss">❌ 不的中</span>';
        }}
      }}

      const mr = (race.v46Deep && race.v46Deep.meta_router && race.v46Deep.meta_router.badge) ? race.v46Deep.meta_router : null;
      const metaRouterHtml = mr
        ? '<div class="subbox" style="padding:5px 9px;margin-bottom:5px;border-color:' + (mr.action === 'KEN' ? 'rgba(248,113,113,0.45)' : 'rgba(250,204,21,0.55)') + ';background:' + (mr.action === 'KEN' ? 'rgba(248,113,113,0.08)' : 'rgba(250,204,21,0.08)') + ';">' +
            '<div style="font-size:11.5px;font-weight:800;color:' + (mr.action === 'KEN' ? '#fca5a5' : '#fde047') + ';">🧭 統合メタAI：' + mr.badge + '</div>' +
            '<div class="muted" style="font-size:10.5px;margin-top:2px;">' + (mr.reason || '') + '</div>' +
          '</div>'
        : '';
      const fp = (race.v46Deep && race.v46Deep.fusion_plan && race.v46Deep.fusion_plan.available && race.v46Deep.fusion_plan.picks && race.v46Deep.fusion_plan.picks.length)
        ? race.v46Deep.fusion_plan
        : null;
      const fusionPlanHtml = metaRouterHtml + (fp ? (() => {{
        const fStakes = allocateBudget100(fp.picks.map(x => Math.max(0.01, x.w || x.prob || 1)), state.budget);
        const fTot = fStakes.reduce((s, v) => s + v, 0);
        const edgeBanner = fp.below_s_edge
          ? '<div style="margin-bottom:4px;font-size:11px;font-weight:800;color:#fde68a;">🎯 S以下・中穴歪み勝負（融合EV ' + (fp.basket_ev_pct || 0).toFixed(0) + '%・検証回収89〜103%ゾーン／AI6点そのままも有効）</div>'
          : '';
        const e4 = (fp.exa4 && fp.exa4.available && fp.exa4.picks && fp.exa4.picks.length) ? fp.exa4 : null;
        const e4Stakes = e4 ? allocateBudget100(e4.picks.map(x => Math.max(0.01, x.w || x.prob || 1)), state.budget) : [];
        const e4Html = e4
          ? '<div style="margin-top:6px;padding-top:5px;border-top:1px dashed rgba(16,185,129,0.35);">' +
              '<div class="row" style="margin-bottom:3px;"><span style="font-size:11px;font-weight:800;color:' + ((e4.ai_ev_pct || 0) >= 115 ? '#fde68a' : '#6ee7b7') + ';">' + (e4.verdict || '2車単 融合最適4点') + '</span></div>' +
              '<div class="exa-wrap">' +
                e4.picks.map((ep, i) => '<span class="exa-chip' + (st && st.exaCombo === ep.combo ? ' hit-chip' : '') + '">' + ep.combo + ' <span class="muted">' + ep.prob.toFixed(0) + '%・' + ep.odds.toFixed(1) + '倍・' + (e4Stakes[i] || 100).toLocaleString() + '円</span></span>').join('') +
              '</div></div>'
          : '';
        return '<div class="subbox" style="padding:6px 9px;border-color:rgba(16,185,129,0.45);background:rgba(16,185,129,0.06);">' +
          edgeBanner +
          '<div class="row" style="margin-bottom:4px;"><span style="font-size:11.5px;font-weight:800;color:#34d399;">⚡ 直前オッズ融合 最適' + fp.picks.length + '点（' + (fp.mode_tag ? fp.mode_tag + '・' : '') + 'AI55%×市場45%・ケリー傾斜）</span><span style="font-size:11px;font-weight:800;color:#a7f3d0;">' + (fp.verdict || ('計 ' + fTot.toLocaleString() + '円')) + '</span></div>' +
          fp.picks.map((p, i) => {{
            const hitF = st && st.triCombo === p.combo;
            return '<div class="pick-row' + (hitF ? ' hit-row' : '') + '"><div><span class="tier ' + (i < 2 ? 'tier-hot' : 'tier-main') + '">' + (i + 1) + '位</span><span class="combo">' + p.combo + '</span><span class="muted">' + p.prob.toFixed(1) + '%' + (p.odds ? '・' + p.odds.toFixed(1) + '倍' : '') + '</span>' + (hitF ? ' <span class="ok">🎯</span>' : '') + '</div><div class="stake">' + (fStakes[i] || 100).toLocaleString() + '円</div></div>';
          }}).join('') +
          e4Html +
          '<div class="muted" style="font-size:10px;margin-top:3px;">※4,060R検証: 3連単6点回収80.4%(B/波乱83.5%)・2車単4点超厳選 的中60.4%/回収88.0%／計 ' + fTot.toLocaleString() + '円</div>' +
        '</div>';
      }})() : '');

      const isUpsetTier = race.tier === 'UPSET';
      const picksSectionHtml = isUpsetTier ? (
        fusionPlanHtml +
        '<div class="bante" style="border-color:var(--purple);color:var(--purple);"><strong>💥 AI波乱警戒（' + race.upsetArchetype + '）：</strong>荒れ確率 ' + race.upsetScore + '%・万車券確率 ' + race.bigUpsetPct + '%。着順不問（2車複・3連複）または穴狙い推奨。</div>' +
        '<div style="' + (recKind === 'quinella' ? 'padding:6px;border-radius:8px;border:1px solid var(--warning);background:rgba(217,119,6,0.06);' : '') + '"><div class="muted" style="font-weight:700;margin-bottom:4px;">🛡️ 2車複' + qui6.length + '点（計 ' + quiTot.toLocaleString() + '円 / 的中56〜64%）' + recTag('quinella') + '</div><div class="exa-wrap">' +
          qui6.map((q, i) => '<span class="exa-chip' + (st && st.quiCombo === q.combo ? ' hit-chip' : '') + '">' + q.combo + ' <span class="muted">' + q.prob.toFixed(0) + '%・' + (quiStakes[i] || 100).toLocaleString() + '円</span></span>').join('') +
        '</div></div>' +
        '<div style="' + (recKind === 'trio' ? 'padding:6px;border-radius:8px;border:1px solid var(--purple);background:rgba(124,58,237,0.05);' : '') + '"><div class="muted" style="font-weight:700;margin-bottom:4px;">🎯 3連複' + trio6.length + '点（計 ' + trioTot.toLocaleString() + '円 / 的中39〜47%）' + recTag('trio') + '</div><div class="exa-wrap">' +
          trio6.map((t, i) => '<span class="exa-chip' + (st && st.trioCombo === t.combo ? ' hit-chip' : '') + '">' + t.combo + ' <span class="muted">' + t.prob.toFixed(0) + '%・' + (trioStakes[i] || 100).toLocaleString() + '円</span></span>').join('') +
        '</div></div>' +
        '<div class="subbox" style="padding:4px 9px;gap:0;"><div class="muted" style="font-weight:800;padding:5px 0;color:var(--purple);">💥 3連単 AI穴狙い ' + upsetStaked.length + '点（計 ' + upsetTotal.toLocaleString() + '円）' + recTag('trifecta') + '</div>' +
          upsetStaked.map(p => {{
            const isWinCombo = st && st.triCombo === p.combo;
            return '<div class="pick-row' + (isWinCombo ? ' hit-row' : '') + '"><div><span class="tier tier-upset">' + p.tag + '</span><span class="combo">' + p.combo + '</span><span class="muted">' + p.prob.toFixed(1) + '%</span>' + (isWinCombo ? ' <span class="ok">💥的中!</span>' : '') + '</div><div class="stake">' + p.stake.toLocaleString() + '円</div></div>';
          }}).join('') +
        '</div>'
      ) : (
        liveOddsBlockHtml(race) +
        fusionPlanHtml +
        '<div class="row"><span class="muted" style="font-weight:700">' + modeLabel(state.mode, picks.length) + ' 推定的中率' + recTag('trifecta') + '</span><span style="font-size:13px;font-weight:800;color:var(--primary)">' + shownProb.toFixed(1) + '%（計 ' + total.toLocaleString() + '円）</span></div>' +
        '<div class="subbox" style="padding:4px 9px;gap:0;' + (recKind === 'trifecta' ? 'border-color:var(--primary);' : '') + '">' +
          picks.map((p, i) => {{
            const isWinCombo = st && st.triCombo === p.combo;
            return '<div class="pick-row' + (isWinCombo ? ' hit-row' : '') + '"><div>' + tierHtml(p, i, state.mode, race) + '<span class="combo">' + p.combo + '</span><span class="muted">' + p.prob.toFixed(1) + '%</span>' + (isWinCombo ? ' <span class="ok">🎯</span>' : '') + '</div><div class="stake">' + p.stake.toLocaleString() + '円</div></div>';
          }}).join('') +
        '</div>' +
        '<div style="' + (recKind === 'exacta' ? 'padding:6px;border-radius:8px;border:1px solid var(--success);background:rgba(22,163,74,0.05);' : '') + '"><div class="muted" style="font-weight:700;margin-bottom:4px;">2車単 厳選' + exa4.length + '点（計 ' + exaTot.toLocaleString() + '円）' + recTag('exacta') + '</div><div class="exa-wrap">' +
          exa4.map((e, i) => {{
            const isExaHit = st && st.exaCombo === e.combo;
            return '<span class="exa-chip' + (isExaHit ? ' hit-chip' : '') + '"' + (i === 3 ? ' style="opacity:0.7"' : '') + '>' + e.combo + ' <span class="muted">' + e.prob.toFixed(0) + '%・' + (exaStakes[i] || 100).toLocaleString() + '円</span>' + (isExaHit ? ' 🎯' : '') + '</span>';
          }}).join('') +
        '</div></div>' +
        '<div style="' + (recKind === 'trio' ? 'padding:6px;border-radius:8px;border:1px solid var(--purple);background:rgba(124,58,237,0.05);' : '') + '"><div class="muted" style="font-weight:700;margin-bottom:4px;">3連複 上位' + trio6.length + '点（計 ' + trioTot.toLocaleString() + '円）' + recTag('trio') + '</div><div class="exa-wrap">' +
          trio6.map((t, i) => {{
            const isTrioHit = st && st.trioCombo === t.combo;
            return '<span class="exa-chip' + (isTrioHit ? ' hit-chip' : '') + '"' + (i >= 4 ? ' style="opacity:0.7"' : '') + '>' + t.combo + ' <span class="muted">' + t.prob.toFixed(0) + '%・' + (trioStakes[i] || 100).toLocaleString() + '円</span>' + (isTrioHit ? ' 🎯' : '') + '</span>';
          }}).join('') +
        '</div></div>' +
        '<div style="' + (recKind === 'quinella' ? 'padding:6px;border-radius:8px;border:1px solid var(--warning);background:rgba(217,119,6,0.06);' : '') + '"><div class="muted" style="font-weight:700;margin-bottom:4px;">🛡️ 2車複 上位' + qui6.length + '点（計 ' + quiTot.toLocaleString() + '円）' + recTag('quinella') + '</div><div class="exa-wrap">' +
          qui6.map((q, i) => {{
            const isQuiHit = st && st.quiCombo === q.combo;
            return '<span class="exa-chip' + (isQuiHit ? ' hit-chip' : '') + '"' + (i >= 4 ? ' style="opacity:0.7"' : '') + '>' + q.combo + ' <span class="muted">' + q.prob.toFixed(0) + '%・' + (quiStakes[i] || 100).toLocaleString() + '円</span>' + (isQuiHit ? ' 🎯' : '') + '</span>';
          }}).join('') +
        '</div></div>' +
        (!st ? (
          '<div class="subbox"><div class="row"><label class="muted" style="font-weight:700" for="o-' + race.id + '">直前手動オッズ判定（1位 ' + (picks[0] ? picks[0].combo : '') + '）</label><div><input id="o-' + race.id + '" class="odds-inp" type="number" step="0.1" min="1.0" placeholder="3.5" data-id="' + race.id + '" data-p="' + (picks[0] ? picks[0].prob : 0) + '" data-s="' + (picks[0] ? picks[0].stake : 100) + '" data-t="' + total + '" /> <span class="muted">倍</span></div></div><div id="ev-' + race.id + '" class="muted">締切直前の1位オッズ入力で即トリガミ＆期待値判定</div></div>'
        ) : '')
      );

      const detailHtml = !isExpanded ? '' : (
        '<div class="subbox">' + linesHtml(race.lines, race.contested, race.contestedGroups, race.contestedCars) +
        '<div class="row" style="border-top:1px solid var(--border);padding-top:6px;"><span class="muted">AI本命軸' + (race.agreed ? '（2モデル一致）' : '（見解割れ）') + '</span><span style="font-weight:800;display:inline-flex;align-items:center;gap:5px;"><span class="car car-' + race.top1Car + '">' + race.top1Car + '</span>' + race.top1Name + '</span></div>' +
        renderPaceBattleHtml(race) +
        renderLineBanteHtml(race) +
        renderComebackHtml(race) +
        renderDarkHorseAlertsHtml(race) +
        (race.contested ? '<div class="bante risk"><strong>⚠️ 競り発生：</strong>番手競りあり' + ((race.contestedCars && race.contestedCars.length) ? '（' + race.contestedCars.join('・') + '番）' : '') + '</div>' : '') +
        renderManualScratchBar(race) +
        '</div>' +
        renderRiderChartsHtml(race) +
        picksSectionHtml +
        '<div class="act-grid"><button type="button" class="act-btn ' + (isBought ? 'bought' : '') + '" data-buy="' + race.id + '">' + (isBought ? '✅ 購入メモ済' : '☑️ 購入メモ') + '</button><a class="act-btn primary" href="' + race.url + '" target="_blank" rel="noopener noreferrer">Kドリームス ↗</a></div>' +
        (() => {{
          const sm = String(race.url || '').match(/kdreams\\.jp\\/([a-z]+)\\//i);
          const wtUrl = sm ? ('https://www.winticket.jp/keirin/' + sm[1] + '/predictions') : 'https://www.winticket.jp/keirin';
          const nkUrl = 'https://keirin.netkeiba.com/race/entry/?race_id=' + encodeURIComponent(race.id);
          return '<div class="act-grid" style="margin-top:6px;"><a class="act-btn" href="' + wtUrl + '" target="_blank" rel="noopener noreferrer">🗣️ WINTICKET(前検/後コメ) ↗</a><a class="act-btn" href="' + nkUrl + '" target="_blank" rel="noopener noreferrer">📋 netkeirin出走表 ↗</a></div>';
        }})()
      );

      const seriHeadBadge = race.contested
        ? ' <span class="badge" style="background:rgba(220,38,38,0.14);color:#dc2626;border:1px solid rgba(220,38,38,0.4);">⚠️ 競り' + ((race.contestedCars && race.contestedCars.length) ? ' ' + race.contestedCars.join('⚔') : '') + '</span>'
        : '';

      return '<article id="rc-' + race.id + '" class="' + cardCls + '">' +
        '<div class="row"><div><span class="' + badgeCls(race) + '">' + race.badge + '</span>' + seriHeadBadge + ' <span class="muted">' + race.raceType + '</span><div style="font-size:17px;font-weight:800;margin-top:3px;">' + race.venue + ' ' + race.rno + 'R</div></div><div style="text-align:right">' + statusPill + '<div class="muted" style="margin-top:3px;">AI荒れ ' + race.upsetScore + '%</div></div></div>' +
        renderBetRecHtml(race) +
        renderScratchBannerHtml(race) +
        settlementBannerHtml(race) +
        (collapsible && !isExpanded ? ('<div class="row muted"><span>' + (isUpsetTier ? ('💥 ' + race.upsetArchetype) : ('軸 ' + race.top1Car + '番 ' + race.top1Name)) + '</span><span>' + (isUpsetTier ? ('万車券確率 ' + race.bigUpsetPct + '%') : ('2点 ' + race.probs['2'].toFixed(0) + '% / 6点 ' + race.probs['6'].toFixed(0) + '%')) + '</span></div>') : '') +
        detailHtml +
        (collapsible ? ('<button type="button" class="expand-btn" data-exp="' + race.id + '">' + (isExpanded ? '閉じる ▲' : (isUpsetTier ? '💥 荒れ攻略買い目を見る ▼' : '買い目・詳細を見る ▼')) + '</button>') : '') +
        '</article>';
    }}

    function bindCardEvents(container) {{
      container.querySelectorAll('.odds-inp').forEach(inp => {{
        inp.addEventListener('input', () => {{
          const v = parseFloat(inp.value);
          const out = document.getElementById('ev-' + inp.dataset.id);
          if (!out) return;
          if (!v || v < 1.0) {{ out.className = 'muted'; out.textContent = '締切直前の1位オッズ入力で即トリガミ＆期待値判定'; return; }}
          const p = parseFloat(inp.dataset.p) / 100, s = parseFloat(inp.dataset.s), t = parseFloat(inp.dataset.t);
          const pay = Math.round(s * v), ev = p * v;
          if (pay < t) {{ out.className = 'err'; out.textContent = '🚫 トリガミ注意：払戻 ' + pay.toLocaleString() + '円 < 投資 ' + t.toLocaleString() + '円（「絞り2点」へ切替または見送り推奨）'; }}
          else if (ev >= 1.0) {{ out.className = 'ok'; out.textContent = '✅ 勝負OK！的中時 ' + pay.toLocaleString() + '円（+' + (pay - t).toLocaleString() + '円 / EV ' + ev.toFixed(2) + '）'; }}
          else {{ out.className = 'warn'; out.textContent = '⚠️ プラス払戻（' + pay.toLocaleString() + '円）だがEVやや低め（' + ev.toFixed(2) + '）'; }}
        }});
      }});
      container.querySelectorAll('[data-buy]').forEach(btn => {{
        btn.addEventListener('click', () => {{
          const id = btn.dataset.buy;
          state.bought[id] = !state.bought[id];
          try {{ localStorage.setItem('keirin_v40_bought_' + DATA.dayLabel, JSON.stringify(state.bought)); }} catch (e) {{}}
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
      container.querySelectorAll('[data-mscratch]').forEach(btn => {{
        btn.addEventListener('click', () => {{
          const parts = String(btn.dataset.mscratch || '').split(':');
          const id = parts[0], car = parseInt(parts[1], 10);
          if (!id || !car) return;
          const cur = new Set((state.manualScratch[id] || []).map(Number));
          if (cur.has(car)) cur.delete(car); else cur.add(car);
          state.manualScratch[id] = Array.from(cur).sort((a, b) => a - b);
          renderActiveTab();
        }});
      }});
      container.querySelectorAll('[data-mscratch-reset]').forEach(btn => {{
        btn.addEventListener('click', () => {{
          const id = btn.dataset.mscratchReset;
          if (id) delete state.manualScratch[id];
          renderActiveTab();
        }});
      }});
      container.querySelectorAll('[data-chart-toggle]').forEach(btn => {{
        btn.addEventListener('click', () => {{
          const id = btn.dataset.chartToggle;
          if (!id) return;
          state.chartOpen[id] = !state.chartOpen[id];
          renderActiveTab();
        }});
      }});
      container.querySelectorAll('[data-chart-car]').forEach(btn => {{
        btn.addEventListener('click', () => {{
          const parts = String(btn.dataset.chartCar || '').split(':');
          const id = parts[0], car = parseInt(parts[1], 10);
          if (!id || !car) return;
          state.chartRider[id] = car;
          state.chartOpen[id] = true;
          renderActiveTab();
        }});
      }});
    }}

    function syncStickyOffset() {{
      const dock = document.getElementById('ctrl-dock');
      const h = (dock && !dock.classList.contains('hidden')) ? dock.offsetHeight : 0;
      document.documentElement.style.setProperty('--ctrl-h', h + 'px');
    }}

    function switchToTab(tabName) {{
      state.tab = tabName;
      ['picks', 'all', 'upset', 'jusho', 'results'].forEach(k => document.getElementById('sec-' + k).classList.toggle('hidden', k !== state.tab));
      const dock = document.getElementById('ctrl-dock');
      if (dock) dock.classList.toggle('hidden', state.tab !== 'picks' && state.tab !== 'all' && state.tab !== 'upset');
      document.querySelectorAll('.nav-btn').forEach(x => x.classList.toggle('active', x.dataset.tab === state.tab));
      syncStickyOffset();
      renderActiveTab();
    }}

    function renderEvRadar() {{
      const box = document.getElementById('ev-radar-box');
      if (!box) return;
      const upcoming = DATA.races.filter(r => !r.settlement);
      const evSss = upcoming.filter(r => (r.tier === 'SS' || r.tier === 'S') && isEvOkRace(r))
        .sort((a, b) => cutoffSortKey(a.cutoff) - cutoffSortKey(b.cutoff));
      const evA = upcoming.filter(r => r.tier === 'A' && isEvOkRace(r))
        .sort((a, b) => cutoffSortKey(a.cutoff) - cutoffSortKey(b.cutoff));
      const evShow = evSss.concat(evA).slice(0, 6);

      const bigUpsets = upcoming
        .filter(r => r.upsetScore >= 83 || r.bigUpsetPct >= 45)
        .sort((a, b) => cutoffSortKey(a.cutoff) - cutoffSortKey(b.cutoff))
        .slice(0, 3);

      const bigCo = (DATA.jusho || [])
        .filter(m => (m.charilotoOnSale || m.dokantoOnSale) && ((m.coRandom7 || 0) >= 1000000 || (m.co4two || 0) >= 1000000))
        .sort((a, b) => Math.max(b.coRandom7 || 0, b.co4two || 0) - Math.max(a.coRandom7 || 0, a.co4two || 0))
        .slice(0, 2);

      const evRowsHtml = evShow.length
        ? evShow.map(r => {{
            const lo = r.liveOdds || {{}};
            const ev = racePlanEv(r);
            const thin = Boolean(lo.is_early_thin_pool || (ev !== null && ev >= 2.0) || ((lo.composite_odds || 0) >= 8.0));
            return '<button type="button" data-jumprace="' + r.id + '" style="width:100%;text-align:left;padding:7px 9px;border-radius:9px;border:1px solid var(--border);background:var(--card);cursor:pointer;display:flex;justify-content:space-between;align-items:center;gap:6px;">' +
              '<div><span class="' + badgeCls(r) + '" style="font-size:10px;padding:1px 5px;">' + (r.isSsPlus ? 'SS+' : r.tier) + '</span> <strong>' + r.venue + ' ' + r.rno + 'R</strong> <span class="muted" style="font-size:11px;">⏳' + r.cutoff + '</span>' +
              (thin ? ' <span class="warn" style="font-size:10px;">⚠️初期オッズ</span>' : '') + '</div>' +
              '<div style="text-align:right;font-size:11px;"><span class="ok">EV ' + ev.toFixed(2) + '</span> <span class="muted">(' + (lo.recommended_count || (lo.ev_plan || []).length) + '点/合成' + (lo.composite_odds ? lo.composite_odds.toFixed(2) : '-') + '倍)</span></div>' +
              '</button>';
          }}).join('')
        : '<div class="muted" style="font-size:11px;">現在、発走前の SS/S/A で EV≧1.00 の該当レースはありません（無理せず見送り推奨・締切直前のオッズ変動で浮上します）。</div>';

      const upsetRowsHtml = bigUpsets.length
        ? '<div class="subbox" style="gap:4px;"><div class="row"><div style="font-size:12px;font-weight:800;color:var(--purple);">🥈 荒れ高配当狙い（🔴大荒れ特化・3連複6点おすすめ）</div><button type="button" class="chip" data-jumptab="upset" style="font-size:10px;padding:2px 7px;">荒れタブへ ↗</button></div>' +
          bigUpsets.map(r => '<div class="row" style="font-size:11px;padding:3px 0;border-bottom:1px solid var(--border);"><span><strong>' + r.venue + ' ' + r.rno + 'R</strong> <span class="muted">(' + r.cutoff + ' / 荒れ' + r.upsetScore + '%)</span></span><span style="color:var(--purple);font-weight:700;">' + r.trio.slice(0, 3).map(x => x.combo).join('・') + '…</span></div>').join('') +
          '</div>'
        : '';

      const coRowsHtml = bigCo.length
        ? '<div class="co-banner" style="cursor:pointer;" data-jumptab="jusho"><span>🥉 大型CO重勝式チャンス（全R生存ランダム狙い）</span><span>' +
            bigCo.map(m => m.venue + ' ' + fmtCoYen(Math.max(m.coRandom7 || 0, m.co4two || 0))).join(' / ') + ' ↗</span></div>'
        : '';

      box.innerHTML =
        '<div class="card" style="border-color:var(--success);gap:8px;">' +
          '<div class="row"><div><div style="font-size:14px;font-weight:900;color:var(--success);">💎 今買える 高期待値（EV≧1.0）おすすめボード</div><div class="muted" style="font-size:11px;">発走前 × トリガミなし × 期待値プラスだけを締切順に自動抽出（タップで即表示）</div></div></div>' +
          '<div class="subbox" style="gap:5px;"><div style="font-size:12px;font-weight:800;">🥇 堅実EV勝負（SS/S優先・A含む / 締切順）</div>' + evRowsHtml + '</div>' +
          upsetRowsHtml +
          coRowsHtml +
        '</div>';

      box.querySelectorAll('[data-jumprace]').forEach(btn => btn.addEventListener('click', () => {{
        const rid = btn.dataset.jumprace;
        const r = DATA.races.find(x => x.id === rid);
        if (!r) return;
        if (r.tier === 'SS' || r.tier === 'S') {{
          state.picksRank = 'ALL';
          state.picksVenue = 'ALL';
          state.picksStatus = 'ALL';
          document.querySelectorAll('[data-prank]').forEach(x => x.classList.toggle('active', x.dataset.prank === 'ALL'));
          document.getElementById('picks-venue').value = 'ALL';
          document.getElementById('picks-status').value = 'ALL';
          renderPicksTab();
        }} else {{
          state.allTier = 'EV';
          state.allVenue = 'ALL';
          state.allStatus = 'UPCOMING';
          state.expanded[rid] = true;
          document.querySelectorAll('[data-atier]').forEach(x => x.classList.toggle('active', x.dataset.atier === 'EV'));
          document.getElementById('all-venue').value = 'ALL';
          document.getElementById('all-status').value = 'UPCOMING';
          switchToTab('all');
        }}
        const target = document.getElementById('rc-' + rid);
        if (target && typeof target.scrollIntoView === 'function') target.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
      }}));
      box.querySelectorAll('[data-jumptab]').forEach(el => el.addEventListener('click', () => {{
        const t = el.dataset.jumptab;
        if (t === 'upset') {{
          state.upsetMarket = 'trio6';
          document.querySelectorAll('[data-umkt]').forEach(x => x.classList.toggle('active', x.dataset.umkt === 'trio6'));
        }}
        switchToTab(t);
        window.scrollTo({{ top: 0, behavior: 'smooth' }});
      }}));
    }}

    function renderPicksTab() {{
      renderEvRadar();
      let list = sssRaces.filter(r => {{
        if (state.picksRank === 'ALL') return true;
        if (state.picksRank === 'GOLDEN') return !r.settlement && isGoldenPickRace(r);
        if (state.picksRank === 'EV') return !r.settlement && !r.isCanceled && isEvOkRace(r);
        return r.tier === state.picksRank;
      }});
      if (state.picksVenue !== 'ALL') list = list.filter(r => r.venue === state.picksVenue);
      if (state.picksStatus === 'UPCOMING') list = list.filter(r => !r.settlement && !r.isCanceled);
      if (state.picksStatus === 'SETTLED') list = list.filter(r => Boolean(r.settlement));
      list = list.slice().sort((a, b) => {{
        if (state.picksSort === 'time') return (cutoffSortKey(a.cutoff) - cutoffSortKey(b.cutoff)) || a.venue.localeCompare(b.venue) || (a.rno - b.rno);
        if (state.picksSort === 'ev') return (racePlanEv(b) || -1) - (racePlanEv(a) || -1);
        const sa = a.settlement ? 1 : 0, sb = b.settlement ? 1 : 0;
        if (sa !== sb) return sa - sb;
        return a.confOrder - b.confOrder;
      }});
      const wrap = document.getElementById('cards-picks');
      if (!list.length) {{
        wrap.innerHTML = '<div class="card"><div style="font-weight:800;">該当する勝負レースはありません</div><div class="muted">フィルタを「全開催場」や「確定含む」に切り替えるか、「📋 全R」タブをご覧ください。</div></div>';
        return;
      }}
      wrap.innerHTML = list.map(r => renderFullCard(r, false)).join('');
      bindCardEvents(wrap);
    }}

    function renderAllTab() {{
      let list = DATA.races.slice();
      if (state.allTier === 'GOLDEN') list = list.filter(r => !r.settlement && isGoldenPickRace(r));
      else if (state.allTier === 'EV') list = list.filter(r => !r.settlement && !r.isCanceled && isEvOkRace(r));
      else if (state.allTier !== 'ALL') list = list.filter(r => r.tier === state.allTier);
      if (state.allVenue !== 'ALL') list = list.filter(r => r.venue === state.allVenue);
      if (state.allStatus === 'UPCOMING') list = list.filter(r => !r.settlement && !r.isCanceled);
      if (state.allStatus === 'SETTLED') list = list.filter(r => Boolean(r.settlement));
      list.sort((a, b) => {{
        if (state.allSort === 'time') return (cutoffSortKey(a.cutoff) - cutoffSortKey(b.cutoff)) || a.venue.localeCompare(b.venue) || (a.rno - b.rno);
        if (state.allSort === 'ev') return (racePlanEv(b) || -1) - (racePlanEv(a) || -1);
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
      if (state.upsetLevel === 'BIG') list = list.filter(r => r.upsetScore >= 83 || r.bigUpsetPct >= 45);
      if (state.upsetLevel === 'MID') list = list.filter(r => r.upsetScore < 83 && r.bigUpsetPct < 45);
      if (state.upsetVenue !== 'ALL') list = list.filter(r => r.venue === state.upsetVenue);
      if (state.upsetStatus === 'UPCOMING') list = list.filter(r => !r.settlement);
      if (state.upsetStatus === 'SETTLED') list = list.filter(r => Boolean(r.settlement));
      list.sort((a, b) => {{
        if (state.upsetSort === 'time') return (cutoffSortKey(a.cutoff) - cutoffSortKey(b.cutoff)) || a.venue.localeCompare(b.venue) || (a.rno - b.rno);
        const sa = a.settlement ? 1 : 0, sb = b.settlement ? 1 : 0;
        if (sa !== sb) return sa - sb;
        return b.upsetScore - a.upsetScore;
      }});
      const wrap = document.getElementById('cards-upset');
      if (!list.length) {{
        wrap.innerHTML = '<div class="card"><div style="font-weight:800;">該当するAI波乱警戒レースはありません</div></div>';
        return;
      }}
      wrap.innerHTML = list.map(r => {{
        const st = r.settlement;
        const isBig = r.upsetScore >= 83 || r.bigUpsetPct >= 45;
        const barColor = isBig ? 'var(--error)' : 'var(--purple)';
        const lvlBadge = isBig ? '🔴 大荒れ警戒' : '🟠 波乱含み';
        const dhHtml = r.darkHorses.length
          ? r.darkHorses.map(d => '<div class="row" style="padding:4px 0;border-bottom:1px solid var(--border);"><span style="display:inline-flex;align-items:center;gap:5px;font-weight:800;"><span class="car car-' + d.car + '">' + d.car + '</span>' + d.name + ' <span class="muted">(得点' + d.ptsRank + '位)</span></span><span style="font-size:11px;font-weight:700;color:var(--purple);">' + d.tag + '・3着内' + d.top3Pct.toFixed(0) + '%</span></div>').join('')
          : '<div class="muted">突出した単独伏兵なし（ライン全体の混戦）</div>';

        const u6Stakes = allocateBudget100([1, 1, 1, 1, 1, 1], state.budget);
        const u6Tot = u6Stakes.reduce((s, v) => s + v, 0);
        const uStake = idx => (u6Stakes[idx] || 100).toLocaleString() + '円';
        let marketHtml = '';
        if (state.upsetMarket === 'qui6') {{
          marketHtml = '<div class="subbox" style="padding:4px 9px;gap:0;"><div class="muted" style="font-weight:800;padding:5px 0;color:var(--primary);">🛡️ 2車複 上位6点（計 ' + u6Tot.toLocaleString() + '円 / 的中56〜64%）</div>' +
            r.quinella.map((q, i) => {{
              const hit = st && st.quiCombo === q.combo;
              return '<div class="pick-row' + (hit ? ' hit-row' : '') + '"><div><span class="tier ' + (i < 4 ? 'tier-main' : 'tier-sub') + '">' + (i < 4 ? '上位4' : '押さえ') + '</span><span class="combo">' + q.combo + '</span><span class="muted">' + q.prob.toFixed(1) + '%</span>' + (hit ? ' <span class="ok">🎯的中!</span>' : '') + '</div><div class="stake">' + uStake(i) + '</div></div>';
            }}).join('') + '</div>';
        }} else if (state.upsetMarket === 'trio6') {{
          marketHtml = '<div class="subbox" style="padding:4px 9px;gap:0;"><div class="muted" style="font-weight:800;padding:5px 0;color:var(--primary);">🎯 3連複 上位6点（計 ' + u6Tot.toLocaleString() + '円 / 的中39〜47%）</div>' +
            r.trio.map((t, i) => {{
              const hit = st && st.trioCombo === t.combo;
              return '<div class="pick-row' + (hit ? ' hit-row' : '') + '"><div><span class="tier ' + (i < 4 ? 'tier-main' : 'tier-sub') + '">' + (i < 4 ? '上位4' : '押さえ') + '</span><span class="combo">' + t.combo + '</span><span class="muted">' + t.prob.toFixed(1) + '%</span>' + (hit ? ' <span class="ok">🎯的中!</span>' : '') + '</div><div class="stake">' + uStake(i) + '</div></div>';
            }}).join('') + '</div>';
        }} else if (state.upsetMarket === 'exa6') {{
          marketHtml = '<div class="subbox" style="padding:4px 9px;gap:0;"><div class="muted" style="font-weight:800;padding:5px 0;color:var(--warning);">⚡ 2車単 融合6点（計 ' + u6Tot.toLocaleString() + '円 / 大荒れROI 82.6%）</div>' +
            r.exacta.slice(0, 6).map((e, i) => {{
              const hit = st && st.exaCombo === e.combo;
              return '<div class="pick-row' + (hit ? ' hit-row' : '') + '"><div><span class="tier ' + (i < 3 ? 'tier-hot' : 'tier-sub') + '">' + (i + 1) + '位</span><span class="combo">' + e.combo + '</span><span class="muted">' + e.prob.toFixed(1) + '%</span>' + (hit ? ' <span class="ok">🎯的中!</span>' : '') + '</div><div class="stake">' + uStake(i) + '</div></div>';
            }}).join('') + '</div>';
        }} else {{
          const uPicks = calcUpsetStakes(r, state.mode, state.budget);
          const uTot = uPicks.reduce((s, p) => s + p.stake, 0);
          marketHtml = '<div class="subbox" style="padding:4px 9px;gap:0;"><div class="muted" style="font-weight:800;padding:5px 0;color:var(--purple);">💥 3連単 AI穴狙い ' + uPicks.length + '点（計 ' + uTot.toLocaleString() + '円）</div>' +
            uPicks.map(p => {{
              const hitU = st && st.triCombo === p.combo;
              return '<div class="pick-row' + (hitU ? ' hit-row' : '') + '"><div><span class="tier tier-upset">' + p.tag + '</span><span class="combo">' + p.combo + '</span><span class="muted">' + p.prob.toFixed(1) + '%</span>' + (hitU ? ' <span class="ok">💥的中!</span>' : '') + '</div><div class="stake">' + p.stake.toLocaleString() + '円</div></div>';
            }}).join('') + '</div>' +
            '<div class="muted" style="font-size:11px;">3連単融合上位6点（大荒れ時ROI 82%）: ' + r.trifecta.slice(0, 6).map(x => x.combo).join(' / ') + '</div>';
        }}

        let v45Html = '';
        if (r.v45Chaos || r.v46Deep) {{
          const vc = r.v45Chaos || {{}};
          const vd = r.v46Deep || {{}};
          const rp = vc.regime_probs || {{}};
          const verdictColor = vd.verdict_code === 'KEN' ? '#f87171' : (vd.verdict_code === 'PLAY' ? '#34d399' : '#fbbf24');
          const verdictHtml = vd.chaos_verdict
            ? '<div style="margin-top:3px;font-size:11px;font-weight:800;color:' + verdictColor + ';">' + vd.chaos_verdict + '（読解度 ' + (vd.readable_pct || 0) + '%・NN推し:' + (vd.nn_top1_car || '-') + '番）</div>'
            : '';
          const smHtml = (vc.smart_money_alerts && vc.smart_money_alerts.length)
            ? '<div style="margin-top:4px;font-size:11px;color:#fbbf24;font-weight:800;">💰 玄人買い穴馬: ' + vc.smart_money_alerts.map(a => a.label).join(' / ') + '</div>'
            : '';
          const dropHtml = (vd.odds_drop_alerts && vd.odds_drop_alerts.length)
            ? '<div style="margin-top:4px;font-size:11px;color:#fb923c;font-weight:800;">📉 大口急落: ' + vd.odds_drop_alerts.map(a => a.label).join(' / ') + '</div>'
            : '';
          const ek = vd.ev_kelly || {{}};
          const evCol = ek.ev_code === 'EV_STRONG' ? '#34d399' : (ek.ev_code === 'EV_OK' ? '#fbbf24' : '#94a3b8');
          const evKellyHtml = ek.available
            ? '<div style="margin-top:4px;font-size:11px;"><b style="color:' + evCol + ';">' + ek.ev_verdict + '</b>' +
              (ek.kelly_plan && ek.kelly_plan.length ? '<div class="muted" style="font-size:10.5px;margin-top:1px;">ケリー傾斜上位: ' + ek.kelly_plan.slice(0, 6).map(x => x.combo + '(' + x.stake + '円)').join(' / ') + '</div>' : '') +
              '</div>'
            : '';
          const allTrigs = (vc.triggers || []).concat(vd.deep_tags || []);
          const trigHtml = allTrigs.length
            ? '<div class="exa-wrap" style="margin-top:4px;">' + allTrigs.map(t => '<span class="reason-chip">🔥 ' + t + '</span>').join('') + '</div>'
            : '';
          const chigireHtml = (vc.chigire6_picks && vc.chigire6_picks.length)
            ? '<div style="margin-top:5px;font-size:11px;"><b style="color:#f472b6;">⚡ U2番手ちぎれ6点:</b> ' + vc.chigire6_picks.map(x => x.combo).join(' / ') + '</div>'
            : '';
          const ffHtml = (vc.fav_fade12_picks && vc.fav_fade12_picks.length)
            ? '<div style="margin-top:3px;font-size:11px;"><b style="color:#c084fc;">🎯 本命頭消し・差し頭:</b> ' + vc.fav_fade12_picks.slice(0, 6).map(x => x.combo).join(' / ') + '</div>'
            : '';
          const mbHtml = (vc.multibet_trio6 && vc.multibet_trio6.length)
            ? '<div style="margin-top:4px;font-size:11px;color:var(--ok);"><b>🛡️ 波乱的中重視:</b> 3連複6点 [' + vc.multibet_trio6.map(x => x.combo).join(' / ') + '] ・ 2車複6点 [' + (vc.multibet_qui6 || []).map(x => x.combo).join(' / ') + ']</div>'
            : '';
          v45Html = '<div class="subbox" style="border:1px solid rgba(244,114,182,.35);background:rgba(131,24,67,.12);">' +
            '<div style="font-size:12px;font-weight:800;color:#f472b6;">🔥 v4.6 波乱フル解析（万車危険 ' + (vc.man_shaken_pct || 0) + '% / 本命飛び ' + (vc.fav_fade_pct || 0) + '%）</div>' +
            verdictHtml + evKellyHtml +
            '<div class="muted" style="font-size:11px;margin-top:2px;">展開予測: スジ ' + (rp.suji || 0) + '% / ちぎれ ' + (rp.chigire || 0) + '% / 共倒れ差し ' + (rp.chaos_collapse || 0) + '%</div>' +
            trigHtml + smHtml + dropHtml + chigireHtml + ffHtml + mbHtml +
            '</div>';
        }}

        return '<article class="card card-upset">' +
          '<div class="row"><div><span class="badge badge-upset">' + lvlBadge + '</span>' + (r.isCanceled ? ' <span class="badge" style="background:rgba(239,68,68,0.16);color:#f87171;border:1px solid rgba(239,68,68,0.45);">⛔ ' + (r.cancelReason || '開催中止') + '</span>' : '') + ' <span class="muted">' + r.upsetArchetype + '</span><div style="font-size:17px;font-weight:800;margin-top:3px;">' + r.venue + ' ' + r.rno + 'R <span class="muted" style="font-size:12px">' + r.raceType + '</span></div></div><div style="text-align:right"><div style="font-size:15px;font-weight:800;color:' + barColor + '">荒れ ' + r.upsetScore + '%</div><div class="muted">万車券 ' + r.bigUpsetPct + '%・' + r.cutoff + '</div></div></div>' +
          '<div class="meter-bg"><div class="meter-fg" style="width:' + r.upsetScore + '%;background:' + barColor + '"></div></div>' +
          '<div class="exa-wrap">' + r.upsetReasons.map(x => '<span class="reason-chip">⚡ ' + x + '</span>').join('') + '</div>' +
          renderBetRecHtml(r) +
          renderScratchBannerHtml(r) +
          settlementBannerHtml(r) +
          v45Html +
          '<div class="subbox">' + linesHtml(r.lines) + renderPaceBattleHtml(r) + renderLineBanteHtml(r) + renderComebackHtml(r) + renderDarkHorseAlertsHtml(r) + '</div>' +
          renderRiderChartsHtml(r) +
          '<div class="subbox"><div style="font-size:12px;font-weight:800;">🕵️ 注目伏兵・穴候補</div>' + dhHtml + '</div>' +
          marketHtml +
          '<a class="act-btn primary" href="' + r.url + '" target="_blank" rel="noopener noreferrer">出走表・オッズ・結果 ↗</a>' +
          '</article>';
      }}).join('');
      bindCardEvents(wrap);
    }}

    function renderResultsTab() {{
      const s = DATA.summary;
      const ov = s.overall;
      const sss = s.ss_s;

      // Strict 1-bet-per-race AI Recommended Bet Ledger + 3-stage breakdown (honest real-betting P/L)
      const recStats = {{
        betRaces: 0, hitRaces: 0, refHitRaces: 0, missRaces: 0, skipped: 0, stake: 0, ret: 0,
        byKind: {{
          trifecta: {{ lbl: '💎 3連単推奨', n: 0, h: 0, st: 0, rt: 0 }},
          exacta: {{ lbl: '🎯 2車単推奨', n: 0, h: 0, st: 0, rt: 0 }},
          trio: {{ lbl: '🛡️ 3連複推奨', n: 0, h: 0, st: 0, rt: 0 }},
          quinella: {{ lbl: '🛡️ 2車複推奨', n: 0, h: 0, st: 0, rt: 0 }},
        }},
      }};
      // Dynamic P/L for current state.mode x state.budget across overall, SS+S, and per-tier
      const dynOv = {{ stake: 0, ret: 0, hits: 0, n: 0 }};
      const dynSss = {{ stake: 0, ret: 0, hits: 0, n: 0 }};
      const dynByTier = {{}};
      ['SS', 'S', 'A', 'B', 'UPSET'].forEach(k => {{ dynByTier[k] = {{ stake: 0, ret: 0, hits: 0, n: 0 }}; }});

      settledAll.forEach(r => {{
        const ev = evaluateRecBet(r, state.budget);
        if (ev) {{
          const stg = classifySettlementStage(r, ev);
          if (ev.skipped) {{
            recStats.skipped += 1;
          }} else {{
            recStats.betRaces += 1;
            if (stg.stage === 'rec_hit') recStats.hitRaces += 1;
            else if (stg.stage === 'ref_hit') recStats.refHitRaces += 1;
            else recStats.missRaces += 1;
            if (ev.hasPay) {{
              recStats.stake += ev.stake;
              recStats.ret += ev.ret;
            }}
            const bk = recStats.byKind[ev.kind];
            if (bk) {{
              bk.n += 1;
              if (ev.hit) bk.h += 1;
              if (ev.hasPay) {{ bk.st += ev.stake; bk.rt += ev.ret; }}
            }}
          }}
        }}
        const st = r.settlement;
        if (st && st.triPayout !== null && st.triPayout !== undefined) {{
          const picks = r.tier === 'UPSET' ? calcUpsetStakes(r, state.mode, state.budget) : calcStakes(r, state.mode, state.budget);
          const stk = picks.reduce((acc, p) => acc + p.stake, 0);
          const hitP = picks.find(p => p.combo === st.triCombo);
          const retAmt = hitP ? Math.round((hitP.stake * st.triPayout) / 100) : 0;
          dynOv.n += 1; dynOv.stake += stk; dynOv.ret += retAmt; if (hitP) dynOv.hits += 1;
          if (r.tier === 'SS' || r.tier === 'S') {{
            dynSss.n += 1; dynSss.stake += stk; dynSss.ret += retAmt; if (hitP) dynSss.hits += 1;
          }}
          if (dynByTier[r.tier]) {{
            dynByTier[r.tier].n += 1; dynByTier[r.tier].stake += stk; dynByTier[r.tier].ret += retAmt; if (hitP) dynByTier[r.tier].hits += 1;
          }}
        }}
      }});
      const recHitPct = recStats.betRaces ? (recStats.hitRaces / recStats.betRaces * 100.0) : 0.0;
      const recProfit = recStats.ret - recStats.stake;
      const recRoi = recStats.stake > 0 ? (recStats.ret / recStats.stake * 100.0) : 0.0;
      const recRowsHtml = Object.values(recStats.byKind).filter(b => b.n > 0).map(b => {{
        const hp = (b.h / b.n * 100.0).toFixed(0);
        const pf = b.rt - b.st;
        const roi = b.st > 0 ? (b.rt / b.st * 100.0).toFixed(0) : '0';
        return '<tr><td><strong>' + b.lbl + '</strong></td><td>' + b.h + '/' + b.n + 'R</td><td>' + hp + '%</td><td class="' + (pf >= 0 ? 'ok' : 'err') + '">' + fmtYen(pf) + '</td><td>' + roi + '%</td></tr>';
      }}).join('');
      const recBox = document.getElementById('res-rec-ledger');
      if (recBox) {{
        recBox.innerHTML =
          '<div class="grid2">' +
            '<div class="subbox"><div class="muted">推奨1本勝負 的中率</div><div style="font-size:18px;font-weight:800;color:var(--primary)">' + recStats.hitRaces + '/' + recStats.betRaces + 'R <span style="font-size:12px">(' + recHitPct.toFixed(1) + '%)</span></div><div class="muted">見送り除外: ' + recStats.skipped + 'R / 予算 ' + state.budget.toLocaleString() + '円基準</div></div>' +
            '<div class="subbox"><div class="muted">推奨1本勝負 実収支</div><div style="font-size:18px;font-weight:800;color:' + (recProfit >= 0 ? 'var(--success)' : 'var(--error)') + '">' + fmtYen(recProfit) + '</div><div class="muted">回収率 ' + recRoi.toFixed(1) + '%（投資 ' + recStats.stake.toLocaleString() + '円）</div></div>' +
          '</div>' +
          '<div class="grid3" style="font-size:11px;">' +
            '<div class="subbox" style="padding:5px;border-color:var(--success);background:var(--success-bg);"><div class="muted" style="font-size:10px;">🟢 推奨的中</div><strong class="ok">' + recStats.hitRaces + 'R</strong></div>' +
            '<div class="subbox" style="padding:5px;border-color:rgba(37,99,235,0.35);background:rgba(37,99,235,0.08);"><div class="muted" style="font-size:10px;">🔵 他券種のみ</div><strong style="color:var(--primary);">' + recStats.refHitRaces + 'R</strong></div>' +
            '<div class="subbox" style="padding:5px;"><div class="muted" style="font-size:10px;">⚪ 完全不的中</div><strong class="muted">' + recStats.missRaces + 'R</strong></div>' +
          '</div>' +
          (recRowsHtml
            ? '<table class="tbl"><thead><tr><th>推奨券種</th><th>的中</th><th>的中率</th><th>実収支</th><th>回収率</th></tr></thead><tbody>' + recRowsHtml + '</tbody></table>'
            : '<div class="muted" style="font-size:11px;">確定レースが出ると推奨券種別のリアル成績が集計されます。</div>');
      }}

      const sssDynProfit = dynSss.ret - dynSss.stake;
      const sssDynRoi = dynSss.stake > 0 ? (dynSss.ret / dynSss.stake * 100.0) : 0.0;
      const ovDynProfit = dynOv.ret - dynOv.stake;
      const ovDynRoi = dynOv.stake > 0 ? (dynOv.ret / dynOv.stake * 100.0) : 0.0;
      const mShort = state.mode === '2' ? '絞り2点' : (state.mode === 'dyn' ? '動的絞り' : (state.mode + '点'));

      document.getElementById('res-settled-lbl').textContent = ov.settled + ' / ' + ov.total + 'R 確定';
      document.getElementById('res-kpi-cards').innerHTML =
        '<div class="subbox"><div class="muted">勝負SS・S（' + mShort + '的中）</div><div style="font-size:18px;font-weight:800;color:var(--primary)">' + dynSss.hits + '/' + dynSss.n + 'R <span style="font-size:12px">(' + (dynSss.n ? (dynSss.hits / dynSss.n * 100).toFixed(1) : '0.0') + '%)</span></div><div class="muted">絞り2点 ' + sss.hit2_pct.toFixed(0) + '% / 2車単3点 ' + sss.hit_exa3_pct.toFixed(0) + '%</div></div>' +
        '<div class="subbox"><div class="muted">勝負SS・S ' + mShort + '収支（' + state.budget.toLocaleString() + '円）</div><div style="font-size:18px;font-weight:800;color:' + (sssDynProfit >= 0 ? 'var(--success)' : 'var(--error)') + '">' + fmtYen(sssDynProfit) + '</div><div class="muted">回収率 ' + sssDynRoi.toFixed(1) + '%</div></div>' +
        '<div class="subbox"><div class="muted">波乱警戒 2車複6点</div><div style="font-size:18px;font-weight:800;color:var(--purple)">' + (s.by_tier.UPSET ? s.by_tier.UPSET.hit_qui6_pct.toFixed(1) : '0.0') + '%</div><div class="muted">3連複6点 ' + (s.by_tier.UPSET ? s.by_tier.UPSET.hit_trio6_pct.toFixed(1) : '0.0') + '% / ROI ' + (s.by_tier.UPSET ? s.by_tier.UPSET.qui6_roi_pct.toFixed(0) : '0') + '%</div></div>' +
        '<div class="subbox"><div class="muted">全レース ' + mShort + '収支（' + state.budget.toLocaleString() + '円）</div><div style="font-size:18px;font-weight:800;color:' + (ovDynProfit >= 0 ? 'var(--success)' : 'var(--error)') + '">' + fmtYen(ovDynProfit) + '</div><div class="muted">回収率 ' + ovDynRoi.toFixed(1) + '%</div></div>';

      const tiers = [
        ['SS', '👑 超厳選SS'],
        ['S', '🔥 主力S'],
        ['A', '⭐ 準勝負A'],
        ['B', '📌 参考B'],
        ['UPSET', '💥 波乱警戒'],
      ];
      document.getElementById('res-tier-tbody').innerHTML = tiers.map(([k, lbl]) => {{
        const b = s.by_tier[k] || {{ settled: 0, hit6_pct: 0, hit_exa3_pct: 0, hit_qui6_pct: 0, merihari6_profit: 0 }};
        const dt = dynByTier[k] || {{ stake: 0, ret: 0 }};
        const pf = dt.ret - dt.stake;
        const pCls = pf >= 0 ? 'ok' : 'err';
        return '<tr><td><strong>' + lbl + '</strong></td><td>' + b.settled + 'R</td><td>' + b.hit6_pct.toFixed(0) + '%</td><td>' + b.hit_exa3_pct.toFixed(0) + '%</td><td>' + b.hit_qui6_pct.toFixed(0) + '%</td><td class="' + pCls + '">' + fmtYen(pf) + '</td></tr>';
      }}).join('');

      const upB = s.by_tier.UPSET || {{ settled: 0, mid_upset_count: 0, big_upset_count: 0, hit_qui6: 0, hit_trio6: 0 }};
      document.getElementById('res-upset-note').textContent =
        '💥 AI波乱警戒 確定 ' + upB.settled + 'R中：3,000円以上荒れ ' + upB.mid_upset_count + 'R（万車券 ' + upB.big_upset_count + 'R）／ 2車複6点的中 ' + upB.hit_qui6 + 'R・3連複6点的中 ' + upB.hit_trio6 + 'R';

      let settled = settledAll.slice();
      if (state.resFilter === 'SS_S') settled = settled.filter(r => r.tier === 'SS' || r.tier === 'S');
      if (state.resFilter === 'UPSET') settled = settled.filter(r => r.tier === 'UPSET' || r.upsetScore >= 70);
      if (state.resFilter === 'REC_HIT' || state.resFilter === 'HIT') settled = settled.filter(r => {{ const ev = evaluateRecBet(r, state.budget); return ev && !ev.skipped && ev.hit; }});
      if (state.resFilter === 'REF_HIT') settled = settled.filter(r => {{ const ev = evaluateRecBet(r, state.budget); const stg = classifySettlementStage(r, ev); return stg.stage === 'ref_hit'; }});
      if (state.resFilter === 'MISS') settled = settled.filter(r => {{ const ev = evaluateRecBet(r, state.budget); const stg = classifySettlementStage(r, ev); return stg.stage === 'miss'; }});
      settled.sort((a, b) => b.cutoff.localeCompare(a.cutoff) || a.venue.localeCompare(b.venue) || b.rno - a.rno);

      document.getElementById('res-timeline').innerHTML = settled.length
        ? settled.map(r => {{
            const st = r.settlement;
            const ev = evaluateRecBet(r, state.budget);
            const stg = classifySettlementStage(r, ev);
            const pay = st.triPayout ? st.triPayout.toLocaleString() + '円' : '---';
            const top3Pred = r.trifecta.slice(0, 3).map(x => x.combo).join(' / ');
            const leftCol = stg.stage === 'rec_hit'
              ? 'var(--success)'
              : (stg.stage === 'ref_hit' ? 'var(--primary)' : 'var(--border)');
            const recBadge = stg.stage === 'skipped'
              ? '<span class="badge badge-miss">⏭️ 見送り</span>'
              : (stg.stage === 'rec_hit'
                ? '<span class="badge badge-hit">🎯 推奨的中（' + ev.label + '）</span>'
                : (stg.stage === 'ref_hit'
                  ? '<span class="badge badge-refhit">△ 推奨ハズレ・他券種的中</span>'
                  : '<span class="badge badge-miss">❌ 不的中（' + ev.label + '）</span>'));
            const recPl = ev.skipped
              ? '<span class="muted">投資0円</span>'
              : (ev.hasPay ? ('<span class="muted" style="font-size:11px;">投資' + ev.stake.toLocaleString() + '円 → </span><strong class="' + (ev.profit >= 0 ? 'ok' : 'err') + '">' + fmtYen(ev.profit) + '</strong>') : '');
            const refLine = stg.otherHits.length
              ? '<div style="font-size:11px;color:' + (stg.stage === 'ref_hit' ? 'var(--primary)' : 'var(--muted)') + ';font-weight:' + (stg.stage === 'ref_hit' ? '700' : '400') + ';">' + (stg.stage === 'ref_hit' ? '🔵 参考（他券種的中）：' + stg.otherHits.join('・') + '（推奨 ' + ev.label + ' はハズレ）' : '※他券種も的中：' + stg.otherHits.join('・')) + '</div>'
              : '';
            return '<div class="subbox" style="gap:4px;border-left:4px solid ' + leftCol + ';">' +
              '<div class="row"><div><span class="' + badgeCls(r) + '">' + r.badge + '</span> <strong>' + r.venue + ' ' + r.rno + 'R</strong> <span class="muted">(' + r.cutoff + ')</span></div>' + recBadge + '</div>' +
              '<div class="row"><span>3連単 <strong>' + st.triCombo + '</strong> (' + pay + ')</span><span>' + recPl + '</span></div>' +
              refLine +
              '<div class="muted" style="font-size:11px;">AI上位: ' + top3Pred + ' ｜ 2車単: ' + st.exaCombo + ' (' + (st.exaPayout ? st.exaPayout.toLocaleString() + '円' : '---') + ')' + (st.trioCombo ? ' ｜ 3連複: ' + st.trioCombo + (st.trioPayout ? ' ' + st.trioPayout.toLocaleString() + '円' : '') : '') + '</div>' +
              '</div>';
          }}).join('')
        : '<div class="muted">該当する確定レースはまだありません。</div>';

      const histEl = document.getElementById('history-list');
      histEl.innerHTML = DATA.historyDays.length
        ? DATA.historyDays.map(d =>
            '<button type="button" data-archday="' + (d.ymd || '') + '" class="subbox" style="width:100%;text-align:left;cursor:pointer;gap:3px;color:var(--fg);">' +
              '<div class="row" style="width:100%;"><strong>' + d.day_label_ja + '</strong><span class="muted">確定 ' + d.settled + '/' + d.total + 'R ▸</span></div>' +
              '<div class="row" style="width:100%;font-size:12px;"><span>SS・S 6点 ' + d.ss_s_hit6 + '/' + d.ss_s_settled + 'R / 12点 ' + d.ss_s_hit12 + 'R</span><strong class="' + (d.ss_s_profit >= 0 ? 'ok' : 'err') + '">' + fmtYen(d.ss_s_profit) + ' (' + d.ss_s_roi_pct.toFixed(0) + '%)</strong></div>' +
            '</button>'
          ).join('')
        : '<div class="muted">本日より自動記録を開始しました。</div>';
      histEl.querySelectorAll('[data-archday]').forEach(btn => {{
        btn.addEventListener('click', () => {{
          const ymd = btn.dataset.archday;
          if (ymd) loadArchiveDay(ymd);
        }});
      }});

      document.getElementById('monthly-box').innerHTML = DATA.monthly.map(m =>
        '<div class="subbox"><div class="row"><strong style="font-size:12px">' + m.ym + '（SS ' + m.ss + 'R）</strong><span style="font-size:12px;font-weight:800;color:var(--primary)">2車単4点 ' + m.e4.toFixed(1) + '%</span></div>' +
        '<div class="grid3"><div style="background:var(--card);padding:4px;border-radius:7px;border:1px solid var(--border)"><div class="muted">6点</div><strong>' + m.t6.toFixed(1) + '%</strong></div>' +
        '<div style="background:var(--card);padding:4px;border-radius:7px;border:1px solid var(--border)"><div class="muted">10点</div><strong>' + m.t10.toFixed(1) + '%</strong></div>' +
        '<div style="background:var(--card);padding:4px;border-radius:7px;border:1px solid var(--border)"><div class="muted">12点</div><strong style="color:var(--success)">' + m.t12.toFixed(1) + '%</strong></div></div></div>'
      ).join('');
    }}

    const JUSHO_BUDGET_OPTS = {{
      '3': [['1', '1点(100円)'], ['4', '4点(400円)'], ['8', '8点(800円)'], ['12', '12点(1,200円)']],
      '5': [['8', '8点(800円)'], ['16', '16点(1,600円)'], ['32', '32点(3,200円)']],
      '7': [['16', '16点(1,600円)'], ['32', '32点(3,200円)'], ['64', '64点(6,400円)']],
    }};

    function fmtCoYen(n) {{
      if (!n || n <= 0) return '0円';
      if (n >= 10000) {{
        const man = Math.floor(n / 10000);
        const rem = n % 10000;
        return rem > 0 ? (man.toLocaleString() + '万' + rem.toLocaleString() + '円') : (man.toLocaleString() + '万円');
      }}
      return n.toLocaleString() + '円';
    }}

    function jushoTierBadge(kind, predPct) {{
      if (kind === '3') {{
        if (predPct >= 75) return ['👑 超狙い目', 'badge badge-ss'];
        if (predPct >= 60) return ['🔥 狙い目', 'badge badge-s'];
      }} else if (kind === '5') {{
        if (predPct >= 40) return ['👑 超狙い目', 'badge badge-ss'];
        if (predPct >= 25) return ['🔥 狙い目', 'badge badge-s'];
      }} else {{
        if (predPct >= 24) return ['👑 超狙い目', 'badge badge-ss'];
        if (predPct >= 14) return ['🔥 狙い目', 'badge badge-s'];
      }}
      return ['📌 参考', 'badge badge-b'];
    }}

    function renderJushoBudgetBar() {{
      const opts = JUSHO_BUDGET_OPTS[state.jushoKind] || JUSHO_BUDGET_OPTS['5'];
      if (!opts.some(([v]) => v === state.jushoBudget)) {{
        state.jushoBudget = opts[Math.min(1, opts.length - 1)][0];
      }}
      const bar = document.getElementById('jusho-budget-bar');
      bar.innerHTML = opts.map(([val, lbl]) =>
        '<button type="button" class="chip' + (state.jushoBudget === val ? ' active' : '') + '" data-jbud="' + val + '">' + lbl + '</button>'
      ).join('');
      bar.querySelectorAll('[data-jbud]').forEach(btn => btn.addEventListener('click', () => {{
        state.jushoBudget = btn.dataset.jbud;
        renderJushoTab();
      }}));
    }}

    function classifyWinZones(lg) {{
      const probs = lg.probs || [];
      const green = [];
      const yellow = [];
      const red = [];
      let cum = 0;
      probs.forEach((p, idx) => {{
        const rk = idx + 1;
        if (rk === 1 || (rk === 2 && p.pct >= 12.0)) {{
          green.push(p);
        }} else if ((rk <= 4 && (p.pct >= 7.0 || cum < 82.0)) || p.pct >= 10.0) {{
          yellow.push(p);
        }} else {{
          red.push(p);
        }}
        cum += p.pct;
      }});
      return {{ green, yellow, red }};
    }}

    function classifyQuiZones(lg) {{
      const pairs = lg.pairs || [];
      const green = pairs.slice(0, 3);
      const yellow = pairs.slice(3, 8).filter(p => p.pct >= 3.5);
      const aliveSet = new Set([...green, ...yellow].map(p => p.combo));
      return {{ green, yellow, aliveSet }};
    }}

    function evalRandom7Input(legs, rawText) {{
      const digits = (rawText || '').replace(/[^1-9]/g, '').split('').map(x => parseInt(x, 10));
      if (digits.length !== legs.length) {{
        return {{ error: legs.length + '桁の車番を入力してください（例: ' + legs.map(l => l.probs[0] ? l.probs[0].car : 1).join('') + '）' }};
      }}
      let pAi = 1.0;
      let pRand = 1.0;
      let greenHits = 0;
      let aliveHits = 0;
      let deadCount = 0;
      let lockTotal = 0;
      let lockHits = 0;
      const details = [];
      for (let i = 0; i < legs.length; i++) {{
        const lg = legs[i];
        const car = digits[i];
        const z = classifyWinZones(lg);
        const idx = lg.probs.findIndex(p => p.car === car);
        const pct = idx >= 0 ? lg.probs[idx].pct : 1.0;
        const rk = idx >= 0 ? (idx + 1) : lg.fieldSize;
        const isGreen = z.green.some(p => p.car === car);
        const isYellow = z.yellow.some(p => p.car === car);
        const zone = isGreen ? 'green' : (isYellow ? 'yellow' : 'red');
        pAi *= Math.max(0.005, pct / 100.0);
        pRand *= 1.0 / Math.max(5, lg.fieldSize || 7);
        if (isGreen) {{ greenHits++; aliveHits++; }}
        else if (isYellow) {{ aliveHits++; }}
        else {{ deadCount++; }}
        if (lg.isLock) {{
          lockTotal++;
          if (rk === 1) lockHits++;
        }}
        details.push({{ rno: lg.rno, car, rk, pct, zone, isLock: lg.isLock }});
      }}
      const ratio = pAi / Math.max(1e-12, pRand);
      let verdict = '❌ キャンセル推奨（死に目 ' + deadCount + 'Rあり → 全7R的中は厳しい）';
      let vCls = 'err';
      let tier = 0;
      if (deadCount === 0 && (greenHits >= 3 || ratio >= 10.0)) {{
        verdict = '🔥 買い推奨！（全7/7R生存・死に目ゼロ・神引き！）';
        vCls = 'ok';
        tier = 2;
      }} else if (deadCount === 0) {{
        verdict = '🟡 悪くない（全7/7R生存・死に目ゼロ！CO大きければ買い）';
        vCls = 'warn';
        tier = 1;
      }} else if (deadCount === 1 && greenHits >= 4 && ratio >= 8.0) {{
        verdict = '🟡 惜しい（6/7R生存・死に目1Rのみ → CO特大なら検討）';
        vCls = 'warn';
        tier = 1;
      }}
      return {{ ratio, greenHits, aliveHits, deadCount, lockTotal, lockHits, verdict, vCls, tier, details }};
    }}

    function evalDokanto4twoInput(legs, rawText) {{
      const tokens = (rawText || '').trim().split(/[\\s,\\/→]+/).filter(Boolean);
      const pairs = [];
      for (const tok of tokens) {{
        const ds = tok.replace(/[^1-9]/g, '');
        if (ds.length === 2) {{
          const a = parseInt(ds[0], 10);
          const b = parseInt(ds[1], 10);
          if (a !== b) pairs.push(Math.min(a, b) + '=' + Math.max(a, b));
        }}
      }}
      if (pairs.length !== legs.length) {{
        return {{ error: '4レース分の2車複ペアを入力してください（例: ' + legs.map(l => l.pairs[0] ? l.pairs[0].combo : '1=2').join(' ') + '）' }};
      }}
      let pAi = 1.0;
      let pRand = 1.0;
      let greenHits = 0;
      let aliveHits = 0;
      let deadCount = 0;
      const details = [];
      for (let i = 0; i < legs.length; i++) {{
        const lg = legs[i];
        const combo = pairs[i];
        const z = classifyQuiZones(lg);
        const idx = lg.pairs.findIndex(p => p.combo === combo);
        const pct = idx >= 0 ? lg.pairs[idx].pct : 0.8;
        const rk = idx >= 0 ? (idx + 1) : 99;
        const isGreen = z.green.some(p => p.combo === combo);
        const isAlive = z.aliveSet.has(combo);
        const zone = isGreen ? 'green' : (isAlive ? 'yellow' : 'red');
        const n = Math.max(5, lg.fieldSize || 9);
        pAi *= Math.max(0.002, pct / 100.0);
        pRand *= 1.0 / (n * (n - 1) / 2);
        if (isGreen) {{ greenHits++; aliveHits++; }}
        else if (isAlive) {{ aliveHits++; }}
        else {{ deadCount++; }}
        details.push({{ rno: lg.rno, combo, rk, pct, zone }});
      }}
      const ratio = pAi / Math.max(1e-12, pRand);
      let verdict = '❌ キャンセル推奨（死に目 ' + deadCount + 'Rあり）';
      let vCls = 'err';
      let tier = 0;
      if (deadCount === 0 && (greenHits >= 2 || ratio >= 20.0)) {{
        verdict = '🔥 買い推奨！（全4/4R生存・死に目ゼロ！）';
        vCls = 'ok';
        tier = 2;
      }} else if (deadCount <= 1 && greenHits >= 2 && ratio >= 8.0) {{
        verdict = '🟡 悪くない（' + aliveHits + '/4R生存・CO大きければ買いアリ）';
        vCls = 'warn';
        tier = 1;
      }}
      return {{ ratio, greenHits, aliveHits, deadCount, verdict, vCls, tier, details }};
    }}

    function renderRandomKujiTab() {{
      document.getElementById('jusho-budget-bar').innerHTML =
        '<span class="muted" style="font-size:11px;padding:4px 2px;">全7R（4twoは全4R）の 🟢本命 / 🟡OK / ❌即アウト を完全表示！</span>';

      let list = (DATA.jusho || []).filter(m => (m.random7Legs && m.random7Legs.length === 7) || (m.dokanto4twoLegs && m.dokanto4twoLegs.length === 4));
      if (state.jushoSale === 'SALE') {{
        list = list.filter(m => m.charilotoOnSale || m.dokantoOnSale);
      }}
      const cards = [];
      list.forEach(m => {{
        if (m.dokantoOnSale && m.dokanto4twoLegs && m.dokanto4twoLegs.length === 4) {{
          cards.push({{ kind: '4two', co: m.co4two || 0, onSale: true, m }});
        }}
        if (m.random7Legs && m.random7Legs.length === 7) {{
          cards.push({{ kind: 'rand7', co: m.coRandom7 || 0, onSale: Boolean(m.charilotoOnSale || m.dokantoOnSale), m }});
        }}
      }});
      cards.sort((a, b) => {{
        if (a.onSale !== b.onSale) return a.onSale ? -1 : 1;
        return b.co - a.co;
      }});

      const container = document.getElementById('jusho-list');
      if (!cards.length) {{
        container.innerHTML = '<div class="card"><div class="muted">対象開催がありません。</div></div>';
        return;
      }}

      container.innerHTML = cards.map((entry, idx) => {{
        const m = entry.m;
        if (entry.kind === '4two') {{
          const legs = m.dokanto4twoLegs;
          const rowsHtml = legs.map(l => {{
            const z = classifyQuiZones(l);
            const gStr = z.green.map(p => '<strong>' + p.combo + '</strong><span class="muted" style="font-size:10px">(' + p.pct.toFixed(0) + '%)</span>').join(' ');
            const yStr = z.yellow.length ? z.yellow.map(p => p.combo).join(' ') : 'なし';
            return '<div class="jusho-leg' + (l.isLock ? ' pass' : '') + '" style="flex-direction:column;align-items:stretch;gap:3px;">' +
              '<div class="row"><div><strong>' + l.rno + 'R</strong> <span class="muted" style="font-size:11px">' + l.cutoff + '</span>' + (l.isLock ? ' <span class="badge badge-ss" style="font-size:10px;padding:1px 4px">鉄板</span>' : '') + '</div><div class="ok">🟢 ' + gStr + '</div></div>' +
              '<div class="muted" style="font-size:11px;">🟡 生存OK: ' + yStr + ' ｜ <span class="err">❌ それ以外は死に目</span></div>' +
              '</div>';
          }}).join('');
          const ex1 = legs.map(l => l.pairs[0] ? l.pairs[0].combo : '1=2').join(' ');
          return '<article class="card">' +
            '<div class="row"><div><span class="badge badge-upset">🎲 Dokanto!4two (全4R)</span> <span class="badge">' + m.saleLabel + '</span></div><span class="muted">⏳ 締切 ' + ((m.deadlines && m.deadlines['4two']) || '--:--') + '</span></div>' +
            '<div class="row"><div style="font-size:17px;font-weight:900;">' + m.venue + ' <span class="muted" style="font-size:12px;">' + m.grade + ' / 後半4R 2車複</span></div></div>' +
            (m.co4two > 0 ? '<div class="co-banner"><span>🔥 Dokanto!4two CO</span><span>' + fmtCoYen(m.co4two) + '</span></div>' : '') +
            '<div class="subbox" style="gap:5px;">' +
              '<div style="font-size:12px;font-weight:800;">🎯 全4R 生存チェック表（4R全部が🟢or🟡＝死に目0個で買い！）</div>' +
              '<div style="display:flex;flex-direction:column;gap:4px;">' + rowsHtml + '</div>' +
            '</div>' +
            '<div class="subbox" style="gap:6px;">' +
              '<div style="font-size:12px;font-weight:800;">🔍 出たランダム組番を一発判定（複数口は改行で最大10口までOK！）</div>' +
              '<textarea class="odds-inp" rows="3" style="width:100%;text-align:left;padding:7px 9px;font-size:12px;font-family:inherit;" id="rk-inp-' + idx + '" placeholder="例（1行＝1口・最大10口）:&#10;' + ex1 + '"></textarea>' +
              '<button type="button" class="act-btn primary" data-rcheck="' + idx + '">🔍 全口まとめて判定する</button>' +
              '<div id="rk-out-' + idx + '" class="muted" style="font-size:11px;">例のように4ペアをスペース区切りで入力（5口なら5行）→ 全口まとめて買い/キャンセル判定します</div>' +
            '</div>' +
            '</article>';
        }}

        // Random 7-race card (普通チャリロト / Dokanto!7)
        const legs = m.random7Legs;
        const kujiName = (m.charilotoOnSale && m.dokantoOnSale)
          ? '🎲 普通チャリロト / Dokanto!7 (全7R)'
          : (m.charilotoOnSale ? '🎲 普通チャリロト (全7R)' : (m.dokantoOnSale ? '🎲 Dokanto!7 (全7R)' : '🎲 ランダム7重勝 AI基準'));
        const rowsHtml = legs.map(l => {{
          const z = classifyWinZones(l);
          const gStr = z.green.map(p => '<strong>' + p.car + '</strong><span class="muted" style="font-size:10px">(' + p.pct.toFixed(0) + '%)</span>').join('・');
          const yStr = z.yellow.length ? z.yellow.map(p => p.car + '<span class="muted" style="font-size:10px">(' + p.pct.toFixed(0) + '%)</span>').join('・') : 'なし';
          const rStr = z.red.length ? z.red.map(p => p.car).join(',') : 'なし';
          return '<div class="jusho-leg' + (l.isLock ? ' pass' : '') + '" style="flex-direction:column;align-items:stretch;gap:3px;">' +
            '<div class="row"><div><strong>' + l.rno + 'R</strong> <span class="muted" style="font-size:10px">' + l.cutoff + '</span>' + (l.isLock ? ' <span class="badge badge-ss" style="font-size:10px;padding:1px 4px">鉄板</span>' : '') + '</div><div class="ok">🟢本命: ' + gStr + '</div></div>' +
            '<div class="row" style="font-size:11px;"><span class="warn">🟡OK: ' + yStr + '</span><span class="err">❌NG: ' + rStr + '</span></div>' +
            '</div>';
        }}).join('');
        const ex1 = legs.map(l => l.probs[0] ? l.probs[0].car : 1).join('');
        return '<article class="card">' +
          '<div class="row"><div><span class="badge badge-ss">' + kujiName + '</span> <span class="badge">' + m.saleLabel + '</span></div><span class="muted">⏳ 締切 ' + ((m.deadlines && m.deadlines['7']) || '--:--') + '</span></div>' +
          '<div class="row"><div style="font-size:17px;font-weight:900;">' + m.venue + ' <span class="muted" style="font-size:12px;">' + m.grade + ' / ' + m.maxField + '車制（' + legs[0].rno + 'R〜' + legs[6].rno + 'R）</span></div></div>' +
          (m.coRandom7 > 0 ? '<div class="co-banner"><span>🔥 キャリーオーバー</span><span>' + fmtCoYen(m.coRandom7) + '</span></div>' : '') +
          '<div class="subbox" style="gap:5px;">' +
            '<div style="font-size:12px;font-weight:800;">🎯 全7R 生存チェック表（全7Rに❌NGが0個＝7/7R生存なら買い！）</div>' +
            '<div style="font-size:11px;color:var(--muted);">7レース中1つでも「❌NG（勝率7%未満の死に目）」が入ると全的中は激減。全7Rが🟢か🟡に入っている組番だけ買い！</div>' +
            '<div style="display:flex;flex-direction:column;gap:4px;">' + rowsHtml + '</div>' +
          '</div>' +
          '<div class="subbox" style="gap:6px;">' +
            '<div style="font-size:12px;font-weight:800;">🔍 出た7桁の組番を一発判定（改行やスペースで5口まとめてOK！）</div>' +
            '<textarea class="odds-inp" rows="3" style="width:100%;text-align:left;padding:7px 9px;font-size:12px;font-family:inherit;" id="rk-inp-' + idx + '" placeholder="例（1行＝1口・7桁）:&#10;' + ex1 + '"></textarea>' +
            '<button type="button" class="act-btn primary" data-rcheck="' + idx + '">🔍 全口まとめて判定する</button>' +
            '<div id="rk-out-' + idx + '" class="muted" style="font-size:11px;">7桁の数字を入力（5口なら改行またはスペース区切り）→ 7/7R生存している当たり口があるか即判定します！</div>' +
          '</div>' +
          '</article>';
      }}).join('');

      container.querySelectorAll('[data-rcheck]').forEach(btn => btn.addEventListener('click', () => {{
        const idx = parseInt(btn.dataset.rcheck, 10);
        const entry = cards[idx];
        const raw = document.getElementById('rk-inp-' + idx).value || '';
        const outEl = document.getElementById('rk-out-' + idx);
        const rawLines = raw.split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
        const lines = [];
        rawLines.forEach(ln => {{
          if (entry.kind !== '4two') {{
            const chunks = ln.split(/[\\s,、]+/).filter(Boolean);
            if (chunks.length > 1 && chunks.every(c => c.replace(/[^1-9]/g, '').length === entry.m.random7Legs.length)) {{
              chunks.forEach(c => lines.push(c));
              return;
            }}
          }}
          lines.push(ln);
        }});
        if (!lines.length) {{
          outEl.innerHTML = '<span class="err">組番を入力してください。</span>';
          return;
        }}
        const results = lines.slice(0, 10).map((ln, li) => {{
          const r = entry.kind === '4two'
            ? evalDokanto4twoInput(entry.m.dokanto4twoLegs, ln)
            : evalRandom7Input(entry.m.random7Legs, ln);
          return {{ li: li + 1, ln, r }};
        }});
        const valid = results.filter(x => !x.r.error);
        const buyCount = valid.filter(x => x.r.tier >= 2).length;
        const okCount = valid.filter(x => x.r.tier === 1).length;
        let summaryHtml = '';
        if (valid.length > 1) {{
          const sCls = buyCount > 0 ? 'ok' : (okCount > 0 ? 'warn' : 'err');
          const sTxt = buyCount > 0
            ? '🔥 ' + valid.length + '口中 ' + buyCount + '口が激アツ全R生存！購入価値あり！'
            : (okCount > 0 ? '🟡 ' + valid.length + '口中 ' + okCount + '口が惜しいライン（CO特大なら検討）' : '❌ 全' + valid.length + '口とも死に目あり → キャンセル推奨！');
          summaryHtml = '<div class="' + sCls + '" style="font-size:13px;padding:6px 8px;border-radius:8px;background:var(--card);border:1px solid var(--border);margin-bottom:6px;">' + sTxt + '</div>';
        }}
        const rowsOut = results.map(({{ li, r }}) => {{
          if (r.error) return '<div class="err">口' + li + ': ' + r.error + '</div>';
          if (entry.kind === '4two') {{
            const tags = r.details.map(d => {{
              const c = d.zone === 'green' ? 'ok' : (d.zone === 'yellow' ? 'warn' : 'err');
              const ic = d.zone === 'green' ? '🟢' : (d.zone === 'yellow' ? '🟡' : '❌');
              const pLbl = d.rk <= 36 ? (d.pct >= 1 ? d.pct.toFixed(0) + '%' : d.pct.toFixed(1) + '%') : '圏外';
              return '<span class="' + c + '">' + ic + d.rno + 'R:' + d.combo + '(' + pLbl + ')</span>';
            }}).join(' ');
            return '<div style="padding:5px 0;border-bottom:1px solid var(--border);"><div class="' + r.vCls + '" style="font-size:12px;"><strong>口' + li + '</strong> ' + r.verdict + '（生存 ' + r.aliveHits + '/4R・平均の' + r.ratio.toFixed(1) + '倍）</div><div style="font-size:11px;line-height:1.5;">' + tags + '</div></div>';
          }}
          const tags = r.details.map(d => {{
            const c = d.zone === 'green' ? 'ok' : (d.zone === 'yellow' ? 'warn' : 'err');
            const ic = d.zone === 'green' ? '🟢' : (d.zone === 'yellow' ? '🟡' : '❌');
            return '<span class="' + c + '">' + ic + d.rno + 'R:' + d.car + '(' + d.pct.toFixed(0) + '%)</span>';
          }}).join(' ');
          return '<div style="padding:5px 0;border-bottom:1px solid var(--border);"><div class="' + r.vCls + '" style="font-size:12px;"><strong>口' + li + '</strong> ' + r.verdict + '（生存 ' + r.aliveHits + '/7R・🟢' + r.greenHits + '・平均の' + r.ratio.toFixed(1) + '倍）</div><div style="font-size:11px;line-height:1.5;">' + tags + '</div></div>';
        }}).join('');
        outEl.innerHTML = summaryHtml + rowsOut;
      }}));
    }}

    function renderJushoTab() {{
      const k = state.jushoKind;
      if (k === 'random') {{
        renderRandomKujiTab();
        return;
      }}
      renderJushoBudgetBar();
      const b = state.jushoBudget;
      const kindTitle = k === '3' ? '3重勝（チャリロト3 / K3）' : (k === '5' ? '5重勝（チャリロト5 / K5）' : '7重勝（チャリロト・セレクト等）');

      let items = (DATA.jusho || []).filter(m => m.plans && m.plans[k] && m.plans[k][b]);
      if (state.jushoSale === 'SALE') {{
        items = items.filter(m => m.onSaleAny);
      }}
      items.sort((a, bItem) => {{
        const pa = a.plans[k][b];
        const pb = bItem.plans[k][b];
        if (a.onSaleAny !== bItem.onSaleAny) return a.onSaleAny ? -1 : 1;
        return pb.predPct - pa.predPct;
      }});

      const container = document.getElementById('jusho-list');
      if (!items.length) {{
        container.innerHTML = '<div class="card"><div class="muted">該当する開催場がありません（「発売中優先・全場」に切り替えてご確認ください）。</div></div>';
        return;
      }}

      container.innerHTML = items.map((m, idx) => {{
        const plan = m.plans[k][b];
        const [tLbl, tCls] = jushoTierBadge(k, plan.predPct);
        const dl = (m.deadlines && m.deadlines[k]) ? m.deadlines[k] : '--:--';
        let stTag = '<span class="muted">⏳ 締切 ' + dl + '</span>';
        if (plan.status === 'hit') stTag = '<span class="ok">🎯 全' + plan.totalLegs + 'R完全的中！</span>';
        else if (plan.status === 'miss') stTag = '<span class="err">❌ 脱落 (' + plan.passed + '/' + plan.settled + 'R突破)</span>';
        else if (plan.status === 'alive') stTag = '<span class="ok">🔥 進行中 (' + plan.passed + '/' + plan.totalLegs + 'R突破中!)</span>';

        const coParts = [];
        if (k === '7' && m.coSelect7 > 0) coParts.push('セレクト7 CO ' + fmtCoYen(m.coSelect7));
        if (k === '5' && m.co5 > 0) coParts.push('5重勝 CO ' + fmtCoYen(m.co5));
        if (m.coRandom7 > 0) coParts.push((m.charilotoOnSale ? '通常チャリロト' : 'Dokanto!7') + ' CO ' + fmtCoYen(m.coRandom7));
        if (m.co4two > 0) coParts.push('Dokanto!4two CO ' + fmtCoYen(m.co4two));
        const coHtml = coParts.length
          ? '<div class="co-banner"><span>🔥 キャリーオーバー</span><span>' + coParts.join(' ／ ') + '</span></div>'
          : '';

        const legsHtml = plan.legs.map(lg => {{
          const rowCls = lg.status === 'pass' ? 'jusho-leg pass' : (lg.status === 'fail' ? 'jusho-leg fail' : 'jusho-leg');
          const picksStr = lg.picks.map(p =>
            '<strong>' + p.car + '</strong>' + (p.name ? '<span class="muted" style="font-size:11px">' + p.name.slice(0, 3) + '</span>' : '') + '<span class="muted" style="font-size:10px">(' + p.pct.toFixed(0) + '%)</span>'
          ).join('・');
          const resStr = lg.status === 'pass'
            ? '<span class="ok">✅ 1着' + lg.winnerCar + '</span>'
            : (lg.status === 'fail'
              ? '<span class="err">💥 1着' + lg.winnerCar + '</span>'
              : '<span class="muted">' + lg.passPct.toFixed(0) + '%</span>');
          return '<div class="' + rowCls + '">' +
            '<div><strong>' + lg.rno + 'R</strong> <span class="muted" style="font-size:11px">' + lg.cutoff + '</span> <span class="badge" style="font-size:10px;padding:1px 5px">' + lg.count + '頭</span></div>' +
            '<div style="flex:1;text-align:center;">' + picksStr + '</div>' +
            '<div style="min-width:48px;text-align:right;font-size:11px;">' + resStr + '</div>' +
            '</div>';
        }}).join('');

        return '<article class="card">' +
          '<div class="row"><div><span class="' + tCls + '">' + tLbl + '</span> <span class="badge">' + m.saleLabel + '</span></div>' + stTag + '</div>' +
          '<div class="row"><div style="font-size:17px;font-weight:900;">' + m.venue + ' <span class="muted" style="font-size:12px;font-weight:700">' + m.grade + ' / ' + m.maxField + '車制</span></div><span class="muted" style="font-size:11px">' + kindTitle + '</span></div>' +
          coHtml +
          '<div class="grid3">' +
            '<div class="subbox"><div class="muted">AI突破確率</div><div style="font-size:16px;font-weight:900;color:var(--primary)">' + plan.predPct.toFixed(1) + '%</div></div>' +
            '<div class="subbox"><div class="muted">点数・金額</div><div style="font-size:15px;font-weight:900;">' + plan.cost + '点 / ' + plan.yen.toLocaleString() + '円</div></div>' +
            '<div class="subbox"><div class="muted">収支トントン</div><div style="font-size:14px;font-weight:900;color:var(--warning)">' + plan.breakevenYen.toLocaleString() + '円〜</div></div>' +
          '</div>' +
          '<div style="display:flex;flex-direction:column;gap:5px;">' + legsHtml + '</div>' +
          '<button type="button" class="act-btn primary" data-jcopy="' + idx + '">📋 このフォーメーションをコピー</button>' +
          '</article>';
      }}).join('');

      container.querySelectorAll('[data-jcopy]').forEach(btn => btn.addEventListener('click', () => {{
        const m = items[parseInt(btn.dataset.jcopy, 10)];
        const plan = m.plans[k][b];
        const line = '[' + m.shortVenue + ' ' + k + '重勝 ' + plan.cost + '点/' + plan.yen + '円 AI' + plan.predPct.toFixed(1) + '%] ' +
          plan.legs.map(lg => lg.rno + 'R:' + lg.picks.map(p => p.car).join(',')).join(' / ');
        if (navigator.clipboard && navigator.clipboard.writeText) {{
          navigator.clipboard.writeText(line).then(() => {{
            btn.textContent = '✅ コピーしました！';
            setTimeout(() => {{ btn.textContent = '📋 このフォーメーションをコピー'; }}, 1800);
          }}).catch(() => {{}});
        }}
      }}));
    }}

    function renderActiveTab() {{
      if (state.tab === 'picks') renderPicksTab();
      else if (state.tab === 'all') renderAllTab();
      else if (state.tab === 'upset') renderUpsetTab();
      else if (state.tab === 'jusho') renderJushoTab();
      else renderResultsTab();
    }}

    document.querySelectorAll('[data-mode]').forEach(b => b.addEventListener('click', () => {{
      state.mode = b.dataset.mode;
      document.querySelectorAll('[data-mode]').forEach(x => x.classList.toggle('active', x.dataset.mode === state.mode));
      renderActiveTab();
    }}));
    function syncAllocUI() {{
      document.querySelectorAll('[data-alloc]').forEach(x => x.classList.toggle('active', x.dataset.alloc === state.allocMode));
    }}
    document.querySelectorAll('[data-alloc]').forEach(b => b.addEventListener('click', () => {{
      state.allocMode = b.dataset.alloc;
      try {{ localStorage.setItem('keirin_v40_alloc', state.allocMode); }} catch (e) {{}}
      syncAllocUI();
      renderActiveTab();
    }}));
    syncAllocUI();
    function syncBudgetUI(syncInputVal) {{
      const presetVals = [];
      document.querySelectorAll('[data-budget]').forEach(x => {{
        const v = parseInt(x.dataset.budget, 10);
        presetVals.push(v);
        x.classList.toggle('active', v === state.budget);
      }});
      const inp = document.getElementById('budget-custom-inp');
      const wrap = document.getElementById('budget-inp-wrap');
      if (inp && syncInputVal) inp.value = String(state.budget);
      if (wrap) wrap.classList.toggle('custom-active', !presetVals.includes(state.budget));
    }}

    function applyBudget(rawVal, syncInputVal) {{
      const n = parseInt(String(rawVal || '').replace(/[^0-9]/g, ''), 10);
      if (!isFinite(n) || n < 100) return;
      const clamped = Math.min(1000000, Math.max(100, Math.floor(n / 100) * 100));
      state.budget = clamped;
      try {{ localStorage.setItem('keirin_v40_budget', String(clamped)); }} catch (e) {{}}
      syncBudgetUI(syncInputVal);
      renderActiveTab();
    }}

    document.querySelectorAll('[data-budget]').forEach(b => b.addEventListener('click', () => {{
      applyBudget(b.dataset.budget, true);
    }}));
    const budInpEl = document.getElementById('budget-custom-inp');
    if (budInpEl) {{
      budInpEl.addEventListener('input', e => {{
        applyBudget(e.target.value, false);
      }});
      budInpEl.addEventListener('change', e => {{
        const n = parseInt(String(e.target.value || '').replace(/[^0-9]/g, ''), 10);
        const norm = (!isFinite(n) || n < 100) ? 100 : Math.min(1000000, Math.floor(n / 100) * 100);
        applyBudget(norm, true);
      }});
    }}
    syncBudgetUI(true);
    document.querySelectorAll('[data-prank]').forEach(b => b.addEventListener('click', () => {{
      state.picksRank = b.dataset.prank;
      document.querySelectorAll('[data-prank]').forEach(x => x.classList.toggle('active', x.dataset.prank === state.picksRank));
      renderPicksTab();
    }}));
    document.getElementById('picks-venue').addEventListener('change', e => {{ state.picksVenue = e.target.value; renderPicksTab(); }});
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
    document.getElementById('upset-venue').addEventListener('change', e => {{ state.upsetVenue = e.target.value; renderUpsetTab(); }});
    document.getElementById('upset-status').addEventListener('change', e => {{ state.upsetStatus = e.target.value; renderUpsetTab(); }});
    document.getElementById('upset-sort').addEventListener('change', e => {{ state.upsetSort = e.target.value; renderUpsetTab(); }});
    document.querySelectorAll('[data-ulvl]').forEach(b => b.addEventListener('click', () => {{
      state.upsetLevel = b.dataset.ulvl;
      document.querySelectorAll('[data-ulvl]').forEach(x => x.classList.toggle('active', x.dataset.ulvl === state.upsetLevel));
      renderUpsetTab();
    }}));
    document.querySelectorAll('[data-umkt]').forEach(b => b.addEventListener('click', () => {{
      state.upsetMarket = b.dataset.umkt;
      document.querySelectorAll('[data-umkt]').forEach(x => x.classList.toggle('active', x.dataset.umkt === state.upsetMarket));
      renderUpsetTab();
    }}));
    document.querySelectorAll('[data-jkind]').forEach(b => b.addEventListener('click', () => {{
      state.jushoKind = b.dataset.jkind;
      document.querySelectorAll('[data-jkind]').forEach(x => x.classList.toggle('active', x.dataset.jkind === state.jushoKind));
      renderJushoTab();
    }}));
    document.getElementById('jusho-sale-filter').addEventListener('change', e => {{ state.jushoSale = e.target.value; renderJushoTab(); }});
    document.getElementById('res-tier-filter').addEventListener('change', e => {{ state.resFilter = e.target.value; renderResultsTab(); }});
    document.getElementById('upd-lbl').addEventListener('click', () => {{ refreshLatestData(true); }});
    document.getElementById('btn-sync-now').addEventListener('click', () => {{ triggerServerSync(); }});
    if (typeof document.addEventListener === 'function') {{
      document.addEventListener('visibilitychange', () => {{
        if (document.visibilityState === 'visible') refreshLatestData(false);
      }});
    }}

    document.querySelectorAll('.nav-btn').forEach(b => b.addEventListener('click', () => {{
      switchToTab(b.dataset.tab);
      window.scrollTo({{ top: 0, behavior: 'smooth' }});
    }}));
    window.addEventListener('resize', syncStickyOffset);

    let TODAY_DATA_SNAPSHOT = JSON.parse(JSON.stringify(DATA));
    let viewingArchiveYmd = null;

    function updateArchiveBannerUI() {{
      const banner = document.getElementById('archive-banner');
      const backBtn = document.getElementById('btn-back-today');
      const sel = document.getElementById('archive-day-sel');
      if (viewingArchiveYmd) {{
        if (banner) {{
          banner.textContent = '📅 過去アーカイブ表示中：' + DATA.dayLabel + '（全' + DATA.totalScored + 'Rの予想・結果）';
          banner.classList.remove('hidden');
        }}
        if (backBtn) backBtn.classList.remove('hidden');
        if (sel) sel.value = viewingArchiveYmd;
      }} else {{
        if (banner) banner.classList.add('hidden');
        if (backBtn) backBtn.classList.add('hidden');
        if (sel) sel.value = 'TODAY';
      }}
      syncStickyOffset();
    }}

    function returnToToday() {{
      viewingArchiveYmd = null;
      Object.assign(DATA, JSON.parse(JSON.stringify(TODAY_DATA_SNAPSHOT)));
      syncDataUI();
      updateArchiveBannerUI();
      renderActiveTab();
      refreshLatestData(false);
    }}

    async function loadArchiveDay(ymd) {{
      if (!ymd || ymd === 'TODAY' || ymd === TODAY_DATA_SNAPSHOT.todayYmd) {{
        returnToToday();
        return;
      }}
      if (typeof fetch !== 'function' || (typeof location !== 'undefined' && location.protocol === 'file:')) return;
      try {{
        const resp = await fetch('./archive/' + encodeURIComponent(ymd) + '.json?t=' + Date.now(), {{ cache: 'no-store' }});
        if (!resp.ok) {{
          alert('この日付（' + ymd + '）のアーカイブデータはまだ保存されていません。');
          return;
        }}
        const arch = await resp.json();
        if (arch && Array.isArray(arch.races)) {{
          viewingArchiveYmd = ymd;
          Object.assign(DATA, arch);
          syncDataUI();
          updateArchiveBannerUI();
          renderActiveTab();
          window.scrollTo({{ top: 0, behavior: 'smooth' }});
        }}
      }} catch (e) {{
        alert('過去アーカイブの読込に失敗しました。');
      }}
    }}

    async function loadArchiveIndex() {{
      if (typeof fetch !== 'function' || (typeof location !== 'undefined' && location.protocol === 'file:')) return;
      try {{
        const resp = await fetch('./archive/index.json?t=' + Date.now(), {{ cache: 'no-store' }});
        if (!resp.ok) return;
        const list = await resp.json();
        const sel = document.getElementById('archive-day-sel');
        if (!sel || !Array.isArray(list)) return;
        const todayYmd = TODAY_DATA_SNAPSHOT.todayYmd || '';
        sel.innerHTML = '<option value="TODAY">本日（' + (TODAY_DATA_SNAPSHOT.dayLabel || '最新') + '）</option>';
        list.forEach(item => {{
          if (!item || !item.ymd || item.ymd === todayYmd) return;
          const opt = document.createElement('option');
          opt.value = item.ymd;
          opt.textContent = (item.dayLabel || item.ymd) + '（' + (item.settled || 0) + '/' + (item.total || 0) + 'R）';
          sel.appendChild(opt);
        }});
        if (viewingArchiveYmd) sel.value = viewingArchiveYmd;
      }} catch (e) {{}}
    }}

    const archSelEl = document.getElementById('archive-day-sel');
    if (archSelEl) archSelEl.addEventListener('change', e => loadArchiveDay(e.target.value));
    const backTodayEl = document.getElementById('btn-back-today');
    if (backTodayEl) backTodayEl.addEventListener('click', returnToToday);

    syncStickyOffset();
    renderPicksTab();
    refreshLatestData(false).then(() => {{
      if (!viewingArchiveYmd) TODAY_DATA_SNAPSHOT = JSON.parse(JSON.stringify(DATA));
    }});
    loadArchiveIndex();
  </script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Build standalone Safari-ready daily Keirin v4.0 Hybrid site.')
    parser.add_argument('--archives', nargs='+', type=Path, default=None)
    parser.add_argument('--from-json', type=Path, default=None)
    parser.add_argument('--cache-dir', type=Path, default=None)
    parser.add_argument('--v4-manifest', type=Path, default=None)
    parser.add_argument('--pretrained-model', type=Path, default=None)
    parser.add_argument('--pretrained-manifest', type=Path, default=None)
    parser.add_argument('--recent-db', type=Path, default=None)
    parser.add_argument('--recent-days', type=int, default=3)
    parser.add_argument('--prev-json', type=Path, default=None)
    parser.add_argument('--history-json', type=Path, default=None)
    parser.add_argument('--out-dir', type=Path, required=True)
    parser.add_argument('--threads', type=int, default=4)
    parser.add_argument('--top-n', type=int, default=10)
    parser.add_argument('--fast-refresh-only', action='store_true')
    args = parser.parse_args(argv)

    if args.fast_refresh_only:
        payload = fast_refresh_payload(
            args.prev_json,
            history_json_path=args.history_json,
            top_n=args.top_n,
        )
        if payload is None:
            print('FAST_REFRESH_FALLBACK_REQUIRED')
            return 2
    elif args.from_json:
        payload = json.loads(args.from_json.read_text(encoding='utf-8'))
    elif args.archives:
        payload = build_live_payload(
            args.archives,
            threads=args.threads,
            cache_dir=args.cache_dir,
            v4_manifest=args.v4_manifest,
            pretrained_model=args.pretrained_model,
            pretrained_manifest=args.pretrained_manifest,
            recent_db=args.recent_db,
            recent_days=args.recent_days,
            top_n=args.top_n,
            prev_json_path=args.prev_json,
            history_json_path=args.history_json,
        )
    else:
        raise SystemExit('Either --fast-refresh-only, --from-json, or --archives is required')

    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / 'today_v36.json').write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    (args.out_dir / 'client_data.json').write_text(
        json.dumps(build_client_data(payload), ensure_ascii=False),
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
        f"BUILT_V40_SITE {args.out_dir / 'index.html'} "
        f"suite={payload.get('model_suite')} "
        f"all={len(payload.get('all_races', []))} "
        f"ss_s={len(payload.get('top5_ss_picks', []))} "
        f"settled={payload.get('results_summary', {}).get('overall', {}).get('settled', 0)}"
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
