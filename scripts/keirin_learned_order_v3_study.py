"""Chronological paired study comparing odds-independent v2 vs v3 (rider history + line synergy).

Strictly 100% odds-independent: odds are NEVER read or passed into v2 or v3.
Supports both standard holdout (TRAIN -> CALIBRATE -> EVALUATE) and custom date windows
for multi-year (e.g., 2023-2026) archive validation.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from math import fsum, log
from pathlib import Path
import sqlite3

from race_ai import keirin_learned_order_v2 as learned_v2
from race_ai import keirin_learned_order_v3 as learned_v3
from race_ai import keirin_selection_filter as sel_filter
from race_ai import keirin_stacking_ensemble as stacking
from scripts import keirin_learned_order_v2_study as v2_study

FLOOR = 1e-15


def _load_car_names(paths: list[Path], window: tuple[str, str]) -> dict[str, dict[int, str]]:
    """Map race_id -> {car: racer_name} from entries table for history enrichment."""
    lo, hi = window
    out: dict[str, dict[int, str]] = defaultdict(dict)
    for path in paths:
        con = sqlite3.connect(f'file:{Path(path)}?mode=ro', uri=True)
        try:
            rows = con.execute(
                'SELECT race_date, venue_code, rno, kumiban, racer_name FROM entries '
                'WHERE race_date BETWEEN ? AND ?',
                (lo, hi),
            ).fetchall()
            for ymd, vcode, rno, car, name in rows:
                if ymd and name:
                    rid = f"{ymd}{str(vcode).zfill(2)}{int(rno):02d}"
                    out[rid][int(car)] = str(name)
        finally:
            con.close()
    return out


def _enrich_v3_contexts(
    v2_cards: dict[str, dict | None],
    history_idx: learned_v3.RiderHistoryIndex,
    car_names: dict[str, dict[int, str]],
    venue_geometry: dict,
) -> dict[str, learned_v3.ContextV3]:
    out = {}
    for rid, card in sorted(v2_cards.items()):
        if card is None:
            continue
        v3_card = history_idx.enrich_card(card, car_to_name=car_names.get(rid, {}))
        out[rid] = learned_v3.context(v3_card, venue_geometry=venue_geometry)
    return out


def _score_pair(
    v2_joints: dict[str, object],
    v3_joints: dict[str, object],
    eval_payouts: dict,
    *,
    market: str = 'trifecta',
    budgets: tuple[int, ...] = (1, 2, 4, 6, 8, 10, 12),
) -> dict:
    places = 3 if market == 'trifecta' else 2
    query = '3連単' if market == 'trifecta' else '2車単'
    n = 0
    v2_ll = 0.0
    v3_ll = 0.0
    v2_brier = 0.0
    v3_brier = 0.0
    v2_hits = Counter()
    v3_hits = Counter()
    day_ll_deltas = defaultdict(lambda: [0.0, 0])
    day_hit_deltas = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))

    for rid in sorted(set(v2_joints) & set(v3_joints)):
        actual = eval_payouts.get((rid, query))
        if not actual:
            continue
        day = rid[:8]
        j2 = v2_joints[rid]
        j3 = v3_joints[rid]
        m2 = j2.trifectas() if places == 3 else j2.exactas()
        m3 = j3.trifectas() if places == 3 else j3.exactas()
        s2 = sorted(m2, key=lambda t: (-m2[t], t))
        s3 = sorted(m3, key=lambda t: (-m3[t], t))

        l2 = -log(max(FLOOR, fsum(m2.get(t, 0.0) for t in actual)))
        l3 = -log(max(FLOOR, fsum(m3.get(t, 0.0) for t in actual)))
        b2 = fsum((p - (1.0 if t in actual else 0.0)) ** 2 for t, p in m2.items())
        b3 = fsum((p - (1.0 if t in actual else 0.0)) ** 2 for t, p in m3.items())

        n += 1
        v2_ll += l2
        v3_ll += l3
        v2_brier += b2
        v3_brier += b3
        day_ll_deltas[day][0] += (l3 - l2)
        day_ll_deltas[day][1] += 1

        for k in budgets:
            if len(s2) >= k and len(s3) >= k:
                h2 = int(any(t in actual for t in s2[:k]))
                h3 = int(any(t in actual for t in s3[:k]))
                v2_hits[k] += h2
                v3_hits[k] += h3
                day_hit_deltas[k][day][0] += float(h3 - h2)
                day_hit_deltas[k][day][1] += 1

    return {
        'races': n,
        'v2_mean_log_loss': v2_ll / n if n else None,
        'v3_mean_log_loss': v3_ll / n if n else None,
        'log_loss_diff_v3_minus_v2': (v3_ll - v2_ll) / n if n else None,
        'log_loss_diff_ci95': v2_study._day_bootstrap_ci({d: (v[0], v[1]) for d, v in day_ll_deltas.items()}),
        'v2_mean_brier': v2_brier / n if n else None,
        'v3_mean_brier': v3_brier / n if n else None,
        'hit_rates': {
            f'Hit@{k}': {
                'v2_hits': v2_hits[k],
                'v3_hits': v3_hits[k],
                'v2_rate': v2_hits[k] / n if n else None,
                'v3_rate': v3_hits[k] / n if n else None,
                'diff_v3_minus_v2': (v3_hits[k] - v2_hits[k]) / n if n else None,
                'diff_ci95': v2_study._day_bootstrap_ci(
                    {d: (v[0], v[1]) for d, v in day_hit_deltas[k].items()}
                ),
            }
            for k in budgets
        },
    }


def _evaluate_ss_zones(
    v3_joints: dict[str, object],
    v3_contexts: dict[str, learned_v3.ContextV3],
    eval_cards: dict[str, dict | None],
    eval_payouts: dict,
    dt_scorer: stacking.DtR1CardScorer,
) -> dict:
    """Measure SS-rank (7-car, known lines, v3 + DT-R1 top1 agreement) hit rate & ROI across top 3%/5%/10%."""
    rows = []
    for rid, j3 in sorted(v3_joints.items()):
        tri_actual = eval_payouts.get((rid, '3連単'))
        exa_actual = eval_payouts.get((rid, '2車単'))
        if not tri_actual or not exa_actual:
            continue
        ctx = v3_contexts[rid]
        card = eval_cards.get(rid)
        if not card:
            continue
        if len(ctx.cars) > 7 or not ctx.meta.get('lines_known') or ctx.meta.get('line_contested'):
            continue
        tri_law = j3.trifectas()
        tri_ranked = sorted(tri_law.items(), key=lambda kv: (-kv[1], kv[0]))
        v3_top1 = tri_ranked[0][0][0]
        dt_out = dt_scorer.score_card(card, as_of='2026-11-01T00:00:00+00:00')
        dt_law = dt_out.get('dt_r1')
        agreed = False
        if dt_law:
            dt_top1 = max(dt_law.items(), key=lambda kv: kv[1])[0][0]
            agreed = (v3_top1 == dt_top1)
        if not agreed:
            continue
        rows.append({
            'rid': rid,
            'tri_ranked': tri_ranked,
            'exa_ranked': sorted(j3.exactas().items(), key=lambda kv: (-kv[1], kv[0])),
            'tri_actual': tri_actual,
            'exa_actual': exa_actual,
            'top8_p': fsum(p for _, p in tri_ranked[:8]),
        })

    rows.sort(key=lambda x: -x['top8_p'])
    total_settled = sum(1 for rid in v3_joints if eval_payouts.get((rid, '3連単')))
    out = {'eligible_agreed_7car': len(rows), 'total_settled': total_settled, 'tiers': {}}
    for pct in (3, 5, 10):
        n_sel = max(1, int(round(total_settled * (pct / 100.0))))
        sub = sorted(rows[:n_sel], key=lambda x: x['rid'])
        n = len(sub)
        if not n:
            continue
        tri_res = {}
        for k in (6, 8, 10, 12):
            hits = sum(any(t in x['tri_actual'] for t, _ in x['tri_ranked'][:k]) for x in sub)
            pay = sum(sum(x['tri_actual'].get(t, 0) for t, _ in x['tri_ranked'][:k]) for x in sub)
            tri_res[f'top{k}'] = {
                'hit_rate': round(hits / n, 4),
                'hits': hits,
                'races': n,
                'flat_roi': round(pay / (n * k * 100), 4),
            }
        exa_res = {}
        for k in (2, 3, 4):
            hits = sum(any(t in x['exa_actual'] for t, _ in x['exa_ranked'][:k]) for x in sub)
            pay = sum(sum(x['exa_actual'].get(t, 0) for t, _ in x['exa_ranked'][:k]) for x in sub)
            exa_res[f'top{k}'] = {
                'hit_rate': round(hits / n, 4),
                'hits': hits,
                'races': n,
                'flat_roi': round(pay / (n * k * 100), 4),
            }
        out['tiers'][f'top_{pct}pct'] = {'races': n, 'trifecta': tri_res, 'exacta': exa_res}
    return out


def run(
    archive_paths: list[Path],
    *,
    train_window: tuple[str, str] = v2_study.TRAIN,
    calibrate_window: tuple[str, str] = v2_study.CALIBRATE,
    evaluate_window: tuple[str, str] = v2_study.EVALUATE,
    num_rounds: int = learned_v3.NUM_ROUNDS,
    min_data_in_leaf: int = 160,
    threads: int = 4,
) -> dict:
    venue_geometry = learned_v2.load_venue_geometry()
    history_idx = learned_v3.RiderHistoryIndex.build_from_archives(archive_paths)

    _, train_cards = v2_study._cards_v1_v2(archive_paths, train_window, venue_geometry=venue_geometry)
    _, cal_cards = v2_study._cards_v1_v2(archive_paths, calibrate_window, venue_geometry=venue_geometry)
    _, eval_cards = v2_study._cards_v1_v2(archive_paths, evaluate_window, venue_geometry=venue_geometry)

    train_names = _load_car_names(archive_paths, train_window)
    cal_names = _load_car_names(archive_paths, calibrate_window)
    eval_names = _load_car_names(archive_paths, evaluate_window)

    train_payouts = v2_study._settlements(archive_paths, train_window)
    cal_payouts = v2_study._settlements(archive_paths, calibrate_window)
    eval_payouts = v2_study._settlements(archive_paths, evaluate_window)

    # Build v2 & v3 contexts
    train_ctx_v2 = {rid: learned_v2.context(c, venue_geometry=venue_geometry) for rid, c in train_cards.items() if c}
    cal_ctx_v2 = {rid: learned_v2.context(c, venue_geometry=venue_geometry) for rid, c in cal_cards.items() if c}
    eval_ctx_v2 = {rid: learned_v2.context(c, venue_geometry=venue_geometry) for rid, c in eval_cards.items() if c}

    train_ctx_v3 = _enrich_v3_contexts(train_cards, history_idx, train_names, venue_geometry)
    cal_ctx_v3 = _enrich_v3_contexts(cal_cards, history_idx, cal_names, venue_geometry)
    eval_ctx_v3 = _enrich_v3_contexts(eval_cards, history_idx, eval_names, venue_geometry)

    train_ex_v2 = list(v2_study._labels([train_ctx_v2[r] for r in sorted(train_ctx_v2)], train_payouts))
    cal_ex_v2 = list(v2_study._labels([cal_ctx_v2[r] for r in sorted(cal_ctx_v2)], cal_payouts))
    train_ex_v3 = list(v2_study._labels([train_ctx_v3[r] for r in sorted(train_ctx_v3)], train_payouts))
    cal_ex_v3 = list(v2_study._labels([cal_ctx_v3[r] for r in sorted(cal_ctx_v3)], cal_payouts))

    # Fit v2 and v3 identically (100% odds-independent)
    v2_trained = learned_v2.fit(
        train_ex_v2,
        train_through=train_window[1],
        num_boost_round=num_rounds,
        min_data_in_leaf=min_data_in_leaf,
        threads=threads,
    )
    booster_v2 = v2_trained[0] if isinstance(v2_trained, tuple) else v2_trained
    cal_v2 = learned_v2.calibrate_temperature(booster_v2, cal_ex_v2, threads=threads)
    temp_v2 = float(cal_v2['temperature'] if isinstance(cal_v2, dict) else cal_v2)

    booster_v3, manifest_v3, _ = learned_v3.fit(
        train_ex_v3,
        num_rounds=num_rounds,
        learning_rate=0.04,
        l2=5.0,
        feature_fraction=0.85,
        min_data_in_leaf=min_data_in_leaf,
        threads=threads,
    )
    cal_v3 = learned_v3.calibrate_temperature(booster_v3, cal_ex_v3, threads=threads)
    temp_v3 = float(cal_v3['temperature'] if isinstance(cal_v3, dict) else cal_v3)

    eval_ids = sorted(set(eval_ctx_v2) & set(eval_ctx_v3))
    preds_v2 = dict(zip(eval_ids, learned_v2.predict(booster_v2, [eval_ctx_v2[r] for r in eval_ids], temperature=temp_v2, threads=threads), strict=True))
    preds_v3 = dict(zip(eval_ids, learned_v3.predict(booster_v3, [eval_ctx_v3[r] for r in eval_ids], temperature=temp_v3, threads=threads), strict=True))

    trifecta_cmp = _score_pair(preds_v2, preds_v3, eval_payouts, market='trifecta')
    exacta_cmp = _score_pair(preds_v2, preds_v3, eval_payouts, market='exacta', budgets=(1, 2, 3, 4))

    # Top feature importances by gain in v3
    gains = booster_v3.feature_importance(importance_type='gain')
    top_features = sorted(
        [(name, round(float(g), 1)) for name, g in zip(learned_v3.FEATURES, gains, strict=True)],
        key=lambda kv: -kv[1],
    )[:20]

    dt_scorer = stacking.DtR1CardScorer.from_repository()
    ss_zones = _evaluate_ss_zones(preds_v3, eval_ctx_v3, eval_cards, eval_payouts, dt_scorer)

    return {
        'windows': {
            'train': list(train_window),
            'calibrate': list(calibrate_window),
            'evaluate': list(evaluate_window),
        },
        'train_races': len(train_ex_v3),
        'calibrate_races': len(cal_ex_v3),
        'v2_temperature': round(float(temp_v2), 4),
        'v3_temperature': round(float(temp_v3), 4),
        'v3_feature_count': len(learned_v3.FEATURES),
        'v2_vs_v3_trifecta': trifecta_cmp,
        'v2_vs_v3_exacta': exacta_cmp,
        'v3_ss_agreed_zones': ss_zones,
        'v3_top20_features_by_gain': top_features,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archives', nargs='+', type=Path, required=True)
    parser.add_argument('--train-start', default=v2_study.TRAIN[0])
    parser.add_argument('--train-end', default=v2_study.TRAIN[1])
    parser.add_argument('--cal-start', default=v2_study.CALIBRATE[0])
    parser.add_argument('--cal-end', default=v2_study.CALIBRATE[1])
    parser.add_argument('--eval-start', default=v2_study.EVALUATE[0])
    parser.add_argument('--eval-end', default=v2_study.EVALUATE[1])
    parser.add_argument('--threads', type=int, default=4)
    parser.add_argument('--out', type=Path, default=None)
    args = parser.parse_args(argv)

    report = run(
        args.archives,
        train_window=(args.train_start, args.train_end),
        calibrate_window=(args.cal_start, args.cal_end),
        evaluate_window=(args.eval_start, args.eval_end),
        threads=args.threads,
    )
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + '\n', encoding='utf-8')
    print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
