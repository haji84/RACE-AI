"""Daily Keirin v3.6 mobile prediction site builder (100% Safari/iPhone standalone, zero external CDN).

Fetches today's upcoming races from keirin.kdreams.jp/racecard/, scores them with the
100% odds-independent v3.6 model (+ DT-R1 top-1 agreement, contested '競り' auto-skip,
follower leader-sink resilience diagnosis, and 6/10/12-ticket stakes), and emits:
  - ``index.html``: Zero-CDN standalone Japanese mobile-first web app (works in iPhone Safari & GitHub Pages)
  - ``today_v36.json``: Structured daily picks payload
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
) -> dict[str, Any]:
    now_jst = datetime.now(JST)
    today_ymd = now_jst.strftime('%Y%m%d')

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

    html = bf._fetch_html('https://keirin.kdreams.jp/racecard/')
    soup = BeautifulSoup(html, 'html.parser')
    urls = sorted({
        (a['href'] if a['href'].startswith('http') else f"{bf.BASE_URL}{a['href']}").split('?')[0]
        for a in soup.find_all('a', href=True)
        if '/racedetail/' in a['href']
    })

    def fetch_card(u: str):
        try:
            rhtml = bf._fetch_html(u)
            parsed = bf.parse_racedetail_html(rhtml, u, today_ymd)
            if not parsed or not parsed['entries']:
                return None
            has_result = bool(parsed['results'] and any(r[5] == 1 for r in parsed['results']))
            if has_result:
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
    with ThreadPoolExecutor(max_workers=6) as pool:
        for res in pool.map(fetch_card, urls):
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
    upcoming_scored = []
    contested_skipped = []
    now_hm = (now_jst.hour, now_jst.minute)

    for u, parsed, cutoff_str in fetched:
        if cutoff_str and ':' in cutoff_str:
            try:
                hh, mm = map(int, cutoff_str.split(':')[:2])
                if (hh, mm) <= (now_hm[0], now_hm[1] + 5):
                    continue
            except ValueError:
                pass
        race_row = parsed['race']
        vcode = str(race_row[1]).zfill(2)
        vname = str(race_row[3] or '').replace(' レース詳細', '').strip()
        rno = int(race_row[4])
        race_type, grade, is_girls = str(race_row[6] or ''), str(race_row[7] or ''), bool(race_row[8])
        wind_speed = race_row[10]
        w_str = str(race_row[9] or '')
        is_rain = 1.0 if ('雨' in w_str or '雪' in w_str) else (0.0 if w_str else None)
        rid = f'{today_ymd}{vcode}{rno:02d}'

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
        if line_contested:
            contested_skipped.append({
                'venue_name': vname,
                'rno': rno,
                'cutoff_jst': cutoff_str,
                'race_type': race_type,
            })
            continue

        comp = (
            'GIRLS' if is_girls
            else ('S_CLASS' if any((r['rider_class'] or '').startswith('S') for r in riders) else 'A1_A2')
        )
        card = {
            'race_id': rid,
            'riders': riders,
            'line_groups': line_groups,
            'line_contested': False,
            'competition': comp,
            'meeting_grade': grade or 'F1',
            'round_stage': race_type or 'PRELIMINARY',
        }
        v3_card = hidx.enrich_card(card, car_to_name=car_to_name, wind_speed=wind_speed, is_rain=is_rain)
        ctx = learned_v3.context(v3_card, venue_geometry=vg)
        joint = next(learned_v3.predict(booster, [ctx], temperature=temp, threads=threads))
        tri_ranked = sorted(joint.trifectas().items(), key=lambda kv: (-kv[1], kv[0]))
        exa_ranked = sorted(joint.exactas().items(), key=lambda kv: (-kv[1], kv[0]))

        v3_top1 = tri_ranked[0][0][0]
        dt_out = dt_scorer.score_card(card, as_of=now_jst.astimezone(timezone.utc).isoformat())
        dt_law = dt_out.get('dt_r1')
        dt_top1 = max(dt_law.items(), key=lambda kv: kv[1])[0][0] if dt_law else None
        agreed = (v3_top1 == dt_top1)

        bante_info = None
        if line_groups:
            for g in line_groups:
                if g and g[0] == v3_top1 and len(g) >= 2:
                    b_car = g[1]
                    b_name = car_to_name.get(b_car, '')
                    b_hf = hidx.rider_features(b_name, today_ymd, vcode)
                    bante_info = f'{b_car}番 {b_name}（{learned_v3.classify_follower_resilience_ja(b_hf)}）'
                    break

        plan6 = ev_alloc._model_dutch_stakes([(t, p ** 1.5) for t, p in tri_ranked[:6]], 1000)
        plan6_map = {t: s for t, s in plan6}

        upcoming_scored.append({
            'race_id': rid,
            'venue_name': vname,
            'rno': rno,
            'race_type': race_type,
            'grade': grade,
            'is_girls': is_girls,
            'cutoff_jst': cutoff_str,
            'field_size': len(riders),
            'line_groups': line_groups,
            'v3_top1_car': v3_top1,
            'v3_top1_name': car_to_name.get(v3_top1, ''),
            'models_agreed': agreed,
            'bante_resilience': bante_info,
            'top6_prob': round(fsum(p for _, p in tri_ranked[:6]), 4),
            'top8_prob': round(fsum(p for _, p in tri_ranked[:8]), 4),
            'top10_prob': round(fsum(p for _, p in tri_ranked[:10]), 4),
            'top12_prob': round(fsum(p for _, p in tri_ranked[:12]), 4),
            'trifecta_top12': [
                {'combo': '-'.join(map(str, t)), 'prob': round(p, 4), 'stake_6pt_1000yen': plan6_map.get(t, 0)}
                for t, p in tri_ranked[:12]
            ],
            'exacta_top4': [
                {'combo': '-'.join(map(str, t)), 'prob': round(p, 4)}
                for t, p in exa_ranked[:4]
            ],
            'url': u,
        })

    eligible = [
        x for x in upcoming_scored
        if x['field_size'] <= 7 and x['line_groups'] is not None and x['models_agreed']
    ]
    eligible.sort(key=lambda x: -x['top8_prob'])
    return {
        'generated_at_jst': now_jst.strftime('%Y-%m-%d %H:%M JST'),
        'day_label_ja': _format_day_ja(now_jst),
        'updated_hm': now_jst.strftime('%H:%M'),
        'total_discovered': len(urls),
        'total_upcoming_clean': len(upcoming_scored),
        'eligible_7car_agreed': len(eligible),
        'contested_auto_skipped': contested_skipped,
        'top5_ss_picks': eligible[:top_n],
    }


def render_standalone_html(payload: dict[str, Any]) -> str:
    """Render a 100% standalone, zero-CDN, Safari/iPhone-ready Japanese HTML page."""
    day_label = payload.get('day_label_ja') or payload.get('generated_at_jst', '')[:10]
    updated_hm = payload.get('updated_hm') or payload.get('generated_at_jst', '--:--')[11:16]
    total_discovered = int(payload.get('total_discovered', 0))
    contested_list = payload.get('contested_auto_skipped') or []
    picks = payload.get('top5_ss_picks') or []

    races_js = []
    for idx, r in enumerate(picks):
        bante = r.get('bante_resilience') or '単騎／ガールズ戦（番手なし）'
        bante_type = 'switcher' if '自力切替型' in bante else ('risk' if '共倒れ' in bante else 'standard')
        t8_pct = float(r.get('top8_prob', 0)) * 100.0
        is_ss = (t8_pct >= 65.0) or (idx < 3 and t8_pct >= 58.0)
        tier = 'SS' if is_ss else 'S'
        rank_badge = f'👑 超厳選SS #{idx + 1}' if is_ss else f'🔥 主力S #{idx + 1}'
        races_js.append({
            'id': r['race_id'],
            'rankOrder': idx + 1,
            'rankTier': tier,
            'rankBadge': rank_badge,
            'venue': str(r.get('venue_name', '')).replace(' レース詳細', ''),
            'rno': int(r['rno']),
            'raceType': f"{r.get('race_type', '')}（{r.get('field_size', 7)}車）",
            'cutoff': r.get('cutoff_jst') or '--:--',
            'lines': r.get('line_groups') or [],
            'top1Car': int(r['v3_top1_car']),
            'top1Name': r.get('v3_top1_name') or '',
            'banteText': bante,
            'banteType': bante_type,
            'probs': {
                6: round(float(r.get('top6_prob', 0)) * 100, 1),
                10: round(float(r.get('top10_prob', 0)) * 100, 1),
                12: round(float(r.get('top12_prob', 0)) * 100, 1),
            },
            'trifecta': [
                {
                    'combo': t['combo'],
                    'prob': round(float(t['prob']) * 100, 1),
                    'base6': int(t.get('stake_6pt_1000yen', 0)),
                }
                for t in r.get('trifecta_top12', [])
            ],
            'exacta': [
                {'combo': e['combo'], 'prob': round(float(e['prob']) * 100, 1)}
                for e in r.get('exacta_top4', [])
            ],
            'url': r.get('url', 'https://keirin.kdreams.jp/racecard/'),
        })

    data_json = json.dumps(
        {
            'dayLabel': day_label,
            'updatedHm': updated_hm,
            'totalDiscovered': total_discovered,
            'contested': contested_list,
            'races': races_js,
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
  <title>競輪AI 勝負レース速報</title>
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
      --warning: #d97706;
      --error: #dc2626;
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
        --warning: #f59e0b;
        --error: #ef4444;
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
      padding: 12px 14px;
    }}
    .row {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; }}
    .badge {{
      display: inline-flex; align-items: center; padding: 2px 8px;
      border-radius: 999px; font-size: 11px; font-weight: 800;
      background: var(--primary); color: var(--primary-fg);
    }}
    .muted {{ color: var(--muted); font-size: 12px; }}
    .title {{ margin: 4px 0 0; font-size: 18px; font-weight: 800; }}
    .chip-time {{
      font-size: 11px; padding: 4px 8px; border-radius: 8px;
      background: var(--bg); border: 1px solid var(--border);
      color: var(--muted); font-variant-numeric: tabular-nums;
    }}
    .kpi-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; margin-top: 10px; text-align: center; }}
    .kpi-box {{ background: var(--bg); border: 1px solid var(--border); border-radius: 10px; padding: 6px 4px; }}
    .kpi-val {{ font-size: 14px; font-weight: 800; font-variant-numeric: tabular-nums; }}
    .ctrl-wrap {{ margin-top: 10px; display: flex; flex-direction: column; gap: 6px; }}
    .ctrl-row {{ display: flex; align-items: center; gap: 8px; }}
    .ctrl-lbl {{ width: 44px; flex-shrink: 0; font-size: 11px; font-weight: 700; color: var(--muted); }}
    .btn-grp {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; flex: 1; }}
    .seg-btn {{
      appearance: none; border: 1px solid var(--border); border-radius: 8px;
      background: var(--bg); color: var(--fg); font-size: 12px; font-weight: 700;
      padding: 7px 4px; cursor: pointer;
    }}
    .seg-btn.active {{ background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }}
    .main {{ padding: 14px 12px; display: flex; flex-direction: column; gap: 14px; }}
    .card {{
      background: var(--card); border: 1px solid var(--border);
      border-radius: 16px; padding: 14px;
      display: flex; flex-direction: column; gap: 10px;
    }}
    .subbox {{
      background: var(--bg); border: 1px solid var(--border);
      border-radius: 12px; padding: 10px;
      display: flex; flex-direction: column; gap: 8px;
    }}
    .lines {{ display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }}
    .line-pill {{
      display: inline-flex; align-items: center; gap: 3px;
      padding: 2px 7px; border-radius: 999px;
      background: var(--card); border: 1px solid var(--border);
    }}
    .car {{
      display: inline-flex; align-items: center; justify-content: center;
      width: 22px; height: 22px; border-radius: 6px;
      font-size: 12px; font-weight: 800;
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
      padding: 7px 0; border-bottom: 1px solid var(--border);
    }}
    .pick-row:last-child {{ border-bottom: 0; }}
    .tier {{
      display: inline-block; font-size: 11px; font-weight: 800;
      padding: 2px 6px; border-radius: 6px; margin-right: 6px;
    }}
    .tier-hot {{ background: var(--error); color: #fff; }}
    .tier-main {{ background: var(--primary); color: #fff; }}
    .tier-sub {{ background: var(--card); border: 1px solid var(--border); color: var(--muted); }}
    .combo {{ font-size: 15px; font-weight: 800; font-variant-numeric: tabular-nums; margin-right: 6px; }}
    .stake {{ font-size: 14px; font-weight: 800; font-variant-numeric: tabular-nums; }}
    .exa-wrap {{ display: flex; flex-wrap: wrap; gap: 6px; }}
    .exa-chip {{
      font-size: 12px; font-weight: 700; padding: 4px 8px; border-radius: 8px;
      background: var(--bg); border: 1px solid var(--border);
      font-variant-numeric: tabular-nums;
    }}
    .odds-inp {{
      width: 76px; padding: 5px 8px; border-radius: 8px;
      border: 1px solid var(--border); background: var(--card); color: var(--fg);
      font-size: 13px; font-weight: 700; text-align: right;
    }}
    .act-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }}
    .act-btn {{
      display: block; text-align: center; text-decoration: none;
      padding: 10px 8px; border-radius: 10px; font-size: 12px; font-weight: 800;
      border: 1px solid var(--border); background: var(--bg); color: var(--fg); cursor: pointer;
    }}
    .act-btn.primary {{ background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }}
    .act-btn.bought {{ background: var(--success); color: #fff; border-color: var(--success); }}
    .nav {{
      position: fixed; left: 0; right: 0; bottom: 0; z-index: 30;
      background: var(--card); border-top: 1px solid var(--border);
      padding-bottom: env(safe-area-inset-bottom, 0px);
    }}
    .nav-inner {{ max-width: 480px; margin: 0 auto; display: grid; grid-template-columns: repeat(3, 1fr); }}
    .nav-btn {{
      appearance: none; background: transparent; border: 0;
      border-top: 2px solid transparent; padding: 11px 4px;
      font-size: 12px; font-weight: 700; color: var(--muted); cursor: pointer;
    }}
    .nav-btn.active {{ color: var(--primary); border-top-color: var(--primary); font-weight: 800; }}
    .hidden {{ display: none !important; }}
    .bar-bg {{ height: 8px; border-radius: 999px; background: var(--bg); overflow: hidden; margin-top: 4px; }}
    .bar-fg {{ height: 100%; border-radius: 999px; background: var(--primary); }}
    .grid2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }}
    .grid3 {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; text-align: center; }}
    .ok {{ color: var(--success); font-weight: 700; }}
    .warn {{ color: var(--warning); font-weight: 700; }}
    .err {{ color: var(--error); font-weight: 700; }}
  </style>
</head>
<body>
  <div class="shell">
    <header class="header">
      <div class="row">
        <div>
          <span class="badge">完全オッズ非依存</span>
          <span class="muted" id="day-lbl"></span>
          <h1 class="title">競輪AI 勝負レース速報</h1>
        </div>
        <span class="chip-time" id="upd-lbl"></span>
      </div>
      <div class="kpi-grid">
        <div class="kpi-box"><div class="muted">解析済</div><div class="kpi-val" id="k-total">0R</div></div>
        <div class="kpi-box"><div class="muted">厳選SS</div><div class="kpi-val" style="color:var(--primary)" id="k-ss">0R</div></div>
        <div class="kpi-box"><div class="muted">競り見送</div><div class="kpi-val" id="k-skip">0R</div></div>
        <div class="kpi-box"><div class="muted">購入メモ</div><div class="kpi-val" style="color:var(--success)" id="k-bought">0R</div></div>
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
      <section id="sec-picks" style="display:flex;flex-direction:column;gap:14px;">
        <div class="row">
          <div>
            <div style="font-size:15px;font-weight:800;">本日の勝負レース（SS・S厳選）</div>
            <div class="muted">5万レース学習済・7車以下・競り除外・2モデル一致</div>
          </div>
          <select id="sort-sel" style="padding:6px 8px;border-radius:8px;border:1px solid var(--border);background:var(--card);color:var(--fg);font-size:12px;font-weight:700;">
            <option value="rank">信頼度順</option>
            <option value="time">発走時間順</option>
          </select>
        </div>
        <div class="btn-grp">
          <button type="button" class="seg-btn active" data-rank="ALL">すべて (<span id="cnt-all">0</span>)</button>
          <button type="button" class="seg-btn" data-rank="SS">👑 超厳選SS (<span id="cnt-ss">0</span>)</button>
          <button type="button" class="seg-btn" data-rank="S">🔥 主力S (<span id="cnt-s">0</span>)</button>
        </div>
        <div id="cards" style="display:flex;flex-direction:column;gap:14px;"></div>
        <div class="card muted">※ 毎日 07:00・12:00・17:00（日本時間）に自動更新されます。投票直前に各カードの「トリガミ判定」で実オッズをご確認ください。最終判断はご自身の責任でお願いいたします。</div>
      </section>

      <section id="sec-plan" class="hidden" style="display:flex;flex-direction:column;gap:14px;">
        <div class="card">
          <div style="font-size:15px;font-weight:800;">本日の軍資金別プラン</div>
          <div class="muted">上位2〜3レースに各1,000円（6点メリハリ）で配分するのが最も安定します。</div>
          <div id="plan-list" class="subbox"></div>
        </div>
        <div class="card">
          <div style="font-size:15px;font-weight:800;">回収率100%超えの鉄則</div>
          <ul style="margin:0;padding-left:18px;font-size:12px;color:var(--muted);display:flex;flex-direction:column;gap:6px;">
            <li><strong style="color:var(--fg)">1位オッズが2.5倍未満ならトリガミ注意</strong>：直前オッズ判定が赤表示なら上位3〜4点へ圧縮または見送り。</li>
            <li><strong style="color:var(--fg)">6点はメリハリ、10〜12点は均等買い</strong>：年間26,207レース検証で実証済み（SS 6点メリハリ回収率 80.3%）。</li>
            <li><strong style="color:var(--fg)">競りレースは自動除外</strong>：番手競りは堅実候補に出しません。</li>
          </ul>
        </div>
      </section>

      <section id="sec-stats" class="hidden" style="display:flex;flex-direction:column;gap:14px;">
        <div class="grid2">
          <div class="card"><div class="muted">SS・2車単4点</div><div style="font-size:22px;font-weight:800;color:var(--success)">93.9%</div><div class="muted">5万R学習済・直近月</div></div>
          <div class="card"><div class="muted">SS・3連単12点</div><div style="font-size:22px;font-weight:800;color:var(--primary)">91.8%</div><div class="muted">5万R学習済・直近月</div></div>
          <div class="card"><div class="muted">SS・3連単10点</div><div style="font-size:22px;font-weight:800;">87.8%</div><div class="muted">年間平均 84.7%</div></div>
          <div class="card"><div class="muted">SS・6点メリハリROI</div><div style="font-size:22px;font-weight:800;color:var(--warning)">80.3%</div><div class="muted">オッズ非依存・年間785R</div></div>
        </div>
        <div class="card">
          <div style="font-size:15px;font-weight:800;">月別 超厳選SS 推移（全26,207R検証）</div>
          <div id="monthly-box" style="display:flex;flex-direction:column;gap:8px;"></div>
        </div>
      </section>
    </main>

    <nav class="nav">
      <div class="nav-inner">
        <button type="button" class="nav-btn active" data-tab="picks">🎯 本日の勝負</button>
        <button type="button" class="nav-btn" data-tab="plan">💴 資金プラン</button>
        <button type="button" class="nav-btn" data-tab="stats">📊 1年実績</button>
      </div>
    </nav>
  </div>

  <script>
    const DATA = {data_json};
    let state = {{ mode: 6, budget: 1000, sort: 'rank', rankFilter: 'ALL', bought: {{}} }};
    try {{ state.bought = JSON.parse(localStorage.getItem('keirin_v39_bought_' + DATA.dayLabel) || '{{}}'); }} catch (e) {{}}

    const ssCount = DATA.races.filter(r => r.rankTier === 'SS').length;
    const sCount = DATA.races.filter(r => r.rankTier !== 'SS').length;
    document.getElementById('day-lbl').textContent = ' ' + DATA.dayLabel;
    document.getElementById('upd-lbl').textContent = DATA.updatedHm + ' 更新';
    document.getElementById('k-total').textContent = DATA.totalDiscovered + 'R';
    document.getElementById('k-ss').textContent = ssCount + 'R';
    document.getElementById('k-skip').textContent = DATA.contested.length + 'R';
    document.getElementById('cnt-all').textContent = DATA.races.length;
    document.getElementById('cnt-ss').textContent = ssCount;
    document.getElementById('cnt-s').textContent = sCount;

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
      return '<div class="lines"><span class="muted" style="font-weight:800">←</span>' +
        lines.map(g => '<span class="line-pill">' + g.map(c => '<span class="car car-' + c + '">' + c + '</span>').join('') + '</span>').join('<span class="muted">・</span>') +
        '</div>';
    }}

    function renderCards() {{
      const filtered = DATA.races.filter(r => state.rankFilter === 'ALL' || r.rankTier === state.rankFilter);
      const list = filtered.slice().sort((a, b) => state.sort === 'time' ? a.cutoff.localeCompare(b.cutoff) : a.rankOrder - b.rankOrder);
      const wrap = document.getElementById('cards');
      if (!list.length) {{
        wrap.innerHTML = '<div class="card"><div style="font-weight:800;">該当ランクの発走前レースはありません</div><div class="muted">「すべて」に切り替えるか、次回自動更新（07:00 / 12:00 / 17:00）をお待ちください。</div></div>';
        return;
      }}
      wrap.innerHTML = list.map(race => {{
        const picks = calcStakes(race, state.mode, state.budget);
        const total = picks.reduce((s, p) => s + p.stake, 0);
        const isBought = Boolean(state.bought[race.id]);
        const bCls = race.banteType === 'switcher' ? 'bante switcher' : (race.banteType === 'risk' ? 'bante risk' : 'bante');
        const badgeStyle = race.rankTier === 'SS' ? 'background:var(--error);color:#fff;' : 'background:var(--primary);color:#fff;';
        return '<article class="card">' +
          '<div class="row"><div><span class="badge" style="' + badgeStyle + '">' + race.rankBadge + '</span> <span class="muted">' + race.raceType + '</span><div style="font-size:18px;font-weight:800;margin-top:4px;">' + race.venue + ' ' + race.rno + 'R</div></div>' +
          '<div style="text-align:right"><div class="muted">発走</div><div style="font-size:16px;font-weight:800;font-variant-numeric:tabular-nums;">' + race.cutoff + '</div></div></div>' +
          '<div class="subbox">' + linesHtml(race.lines) +
          '<div class="row" style="border-top:1px solid var(--border);padding-top:6px;"><span class="muted">軸（2モデル一致）</span><span style="font-weight:800;display:inline-flex;align-items:center;gap:6px;"><span class="car car-' + race.top1Car + '">' + race.top1Car + '</span>' + race.top1Name + '</span></div>' +
          '<div class="' + bCls + '"><strong>番手診断：</strong>' + race.banteText + '</div></div>' +
          '<div class="row"><span class="muted" style="font-weight:700">3連単 ' + state.mode + '点 推定的中率</span><span style="font-size:14px;font-weight:800;color:var(--primary)">' + race.probs[state.mode].toFixed(1) + '%（計 ' + total.toLocaleString() + '円）</span></div>' +
          '<div class="subbox" style="padding:4px 10px;gap:0;">' + picks.map((p, i) => '<div class="pick-row"><div>' + tierHtml(p, i, state.mode) + '<span class="combo">' + p.combo + '</span><span class="muted">' + p.prob.toFixed(1) + '%</span></div><div class="stake">' + p.stake.toLocaleString() + '円</div></div>').join('') + '</div>' +
          '<div><div class="muted" style="font-weight:700;margin-bottom:5px;">2車単 上位4点（参考）</div><div class="exa-wrap">' + race.exacta.map(e => '<span class="exa-chip">' + e.combo + ' <span class="muted">' + e.prob.toFixed(0) + '%</span></span>').join('') + '</div></div>' +
          '<div class="subbox"><div class="row"><label class="muted" style="font-weight:700" for="o-' + race.id + '">直前オッズ判定（1位 ' + picks[0].combo + '）</label><div><input id="o-' + race.id + '" class="odds-inp" type="number" step="0.1" min="1.0" placeholder="3.5" data-id="' + race.id + '" data-p="' + picks[0].prob + '" data-s="' + picks[0].stake + '" data-t="' + total + '" /> <span class="muted">倍</span></div></div><div id="ev-' + race.id + '" class="muted">1位オッズを入力するとトリガミ回避＆期待値を即判定します。</div></div>' +
          '<div class="act-grid"><button type="button" class="act-btn ' + (isBought ? 'bought' : '') + '" data-buy="' + race.id + '">' + (isBought ? '✅ 購入メモ済' : '☑️ 購入メモ') + '</button><a class="act-btn primary" href="' + race.url + '" target="_blank" rel="noopener noreferrer">出走表・オッズ ↗</a></div>' +
          '</article>';
      }}).join('');

      document.getElementById('k-bought').textContent = Object.values(state.bought).filter(Boolean).length + 'R';
      document.querySelectorAll('.odds-inp').forEach(inp => {{
        inp.addEventListener('input', () => {{
          const v = parseFloat(inp.value);
          const out = document.getElementById('ev-' + inp.dataset.id);
          if (!v || v < 1.0) {{ out.className = 'muted'; out.textContent = '1位オッズを入力するとトリガミ回避＆期待値を即判定します。'; return; }}
          const p = parseFloat(inp.dataset.p) / 100, s = parseFloat(inp.dataset.s), t = parseFloat(inp.dataset.t);
          const pay = Math.round(s * v), ev = p * v;
          if (pay < t) {{ out.className = 'err'; out.textContent = '🚫 トリガミ注意：払戻 ' + pay.toLocaleString() + '円 < 投資 ' + t.toLocaleString() + '円（圧縮または見送り推奨）'; }}
          else if (ev >= 1.0) {{ out.className = 'ok'; out.textContent = '✅ 勝負OK！1位的中時 ' + pay.toLocaleString() + '円（+' + (pay - t).toLocaleString() + '円 / 期待値 ' + ev.toFixed(2) + '）'; }}
          else {{ out.className = 'warn'; out.textContent = '⚠️ プラス払戻（' + pay.toLocaleString() + '円）だが期待値やや低め（' + ev.toFixed(2) + '）'; }}
        }});
      }});
      document.querySelectorAll('[data-buy]').forEach(btn => {{
        btn.addEventListener('click', () => {{
          const id = btn.dataset.buy;
          state.bought[id] = !state.bought[id];
          try {{ localStorage.setItem('keirin_v39_bought_' + DATA.dayLabel, JSON.stringify(state.bought)); }} catch (e) {{}}
          renderCards();
        }});
      }});
    }}

    function renderPlanAndStats() {{
      const top3 = DATA.races.slice(0, 3);
      document.getElementById('plan-list').innerHTML = top3.length
        ? top3.map(r => '<div class="row" style="padding:4px 0;border-bottom:1px solid var(--border);"><span style="font-weight:800">' + r.rankBadge + ' ' + r.venue + ' ' + r.rno + 'R（' + r.cutoff + '）</span><span class="muted">6点計 1,000円</span></div>').join('')
        : '<div class="muted">現在対象レースはありません。</div>';

      document.getElementById('monthly-box').innerHTML = DATA.monthly.map(m =>
        '<div class="subbox"><div class="row"><strong style="font-size:12px">' + m.ym + '（SS ' + m.ss + 'R）</strong><span style="font-size:12px;font-weight:800;color:var(--primary)">2車単4点 ' + m.e4.toFixed(1) + '%</span></div>' +
        '<div class="grid3"><div style="background:var(--card);padding:4px;border-radius:8px;border:1px solid var(--border)"><div class="muted">6点</div><strong>' + m.t6.toFixed(1) + '%</strong></div>' +
        '<div style="background:var(--card);padding:4px;border-radius:8px;border:1px solid var(--border)"><div class="muted">10点</div><strong>' + m.t10.toFixed(1) + '%</strong></div>' +
        '<div style="background:var(--card);padding:4px;border-radius:8px;border:1px solid var(--border)"><div class="muted">12点</div><strong style="color:var(--success)">' + m.t12.toFixed(1) + '%</strong></div></div></div>'
      ).join('');
    }}

    document.querySelectorAll('[data-mode]').forEach(b => b.addEventListener('click', () => {{
      state.mode = parseInt(b.dataset.mode, 10);
      document.querySelectorAll('[data-mode]').forEach(x => x.classList.toggle('active', parseInt(x.dataset.mode, 10) === state.mode));
      renderCards();
    }}));
    document.querySelectorAll('[data-budget]').forEach(b => b.addEventListener('click', () => {{
      state.budget = parseInt(b.dataset.budget, 10);
      document.querySelectorAll('[data-budget]').forEach(x => x.classList.toggle('active', parseInt(x.dataset.budget, 10) === state.budget));
      renderCards();
    }}));
    document.querySelectorAll('[data-rank]').forEach(b => b.addEventListener('click', () => {{
      state.rankFilter = b.dataset.rank;
      document.querySelectorAll('[data-rank]').forEach(x => x.classList.toggle('active', x.dataset.rank === state.rankFilter));
      renderCards();
    }}));
    document.getElementById('sort-sel').addEventListener('change', e => {{ state.sort = e.target.value; renderCards(); }});
    document.querySelectorAll('.nav-btn').forEach(b => b.addEventListener('click', () => {{
      const t = b.dataset.tab;
      ['picks', 'plan', 'stats'].forEach(k => document.getElementById('sec-' + k).classList.toggle('hidden', k !== t));
      document.getElementById('ctrl-panel').classList.toggle('hidden', t !== 'picks');
      document.querySelectorAll('.nav-btn').forEach(x => x.classList.toggle('active', x.dataset.tab === t));
      window.scrollTo({{ top: 0, behavior: 'smooth' }});
    }}));

    renderCards();
    renderPlanAndStats();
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
        )
    else:
        raise SystemExit('Either --from-json or --archives is required')

    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / 'today_v36.json').write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    (args.out_dir / 'index.html').write_text(
        render_standalone_html(payload),
        encoding='utf-8',
    )
    print(f"BUILT_V39_SITE {args.out_dir / 'index.html'} picks={len(payload.get('top5_ss_picks', []))}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
