"""Latest v3.2 specialized ensemble + heavy-emphasis (厚張り/本線/押さえ) ROI backtest.

100% odds-independent prediction (v3.2 specialized: rider history, agari, chigire risk,
kimarite win rates, wind/rain, and regime-specialized boosters) paired with:
  - Ultra-solid Top 1% (ガチガチ 1..2pt focus)
  - SS Top 3% (multi-model top1 agreement, 6/8/10/12pt flat vs 厚張り merihari)
  - SS+S Top 5% (4/6/8/10pt flat vs 厚張り merihari)
  - Hybrid adaptive portfolio (ガチガチ1%=2pt厚張り + 残りSS3%=10pt厚張り)

Works on any SQLite archive(s) matching keirin.db schema (including backfilled 2023 data).
"""
from __future__ import annotations

import argparse
import json
from math import fsum
from pathlib import Path

from race_ai import keirin_ev_allocator as ev_alloc
from race_ai import keirin_learned_order_v2 as learned_v2
from race_ai import keirin_learned_order_v3 as learned_v3
from race_ai import keirin_stacking_ensemble as stacking
from scripts import keirin_learned_order_v2_study as v2_study
from scripts import keirin_learned_order_v3_study as v3s


def _eval_group(name: str, sub: list[dict], budgets: tuple[int, ...], *, race_budget_yen: int = 1500) -> dict:
    sub_c = sorted(sub, key=lambda x: x['rid'])
    n = len(sub_c)
    out = {'name': name, 'races': n, 'by_budget': {}}
    if not n:
        return out
    for k in budgets:
        flat_ev, dutch_ev, heavy_ev = [], [], []
        b_yen = max(race_budget_yen, k * 100)
        for x in sub_c:
            picks = x['tri_ranked'][:k]
            actual = x['tri_actual']
            flat_ev.append(ev_alloc._score_ticket_plan(picks, actual, dutch=False))
            dutch_ev.append(ev_alloc._score_ticket_plan(picks, actual, dutch=True, budget_yen=b_yen))
            picks_pow = [(t, p ** 1.5) for t, p in picks]
            heavy_ev.append(ev_alloc._score_ticket_plan(picks_pow, actual, dutch=True, budget_yen=b_yen))
        fs = ev_alloc._summarize_bet_stream(flat_ev)
        ds = ev_alloc._summarize_bet_stream(dutch_ev)
        hs = ev_alloc._summarize_bet_stream(heavy_ev)
        out['by_budget'][f'top{k}'] = {
            'hit_rate': fs['hit_rate'],
            'hits': fs['hits'],
            'races': n,
            'max_losing_streak': fs['max_losing_streak'],
            'flat_roi': fs['roi'],
            'merihari_roi': ds['roi'],
            'heavy_p15_roi': hs['roi'],
        }
    return out


def run(
    archives: list[Path],
    *,
    train_window: tuple[str, str] = v2_study.TRAIN,
    calibrate_window: tuple[str, str] = v2_study.CALIBRATE,
    evaluate_window: tuple[str, str] = v2_study.EVALUATE,
    race_budget_yen: int = 1500,
    threads: int = 4,
) -> dict:
    vg = learned_v2.load_venue_geometry()
    hidx = learned_v3.RiderHistoryIndex.build_from_archives(archives)

    _, tr_c = v2_study._cards_v1_v2(archives, train_window, venue_geometry=vg)
    _, ca_c = v2_study._cards_v1_v2(archives, calibrate_window, venue_geometry=vg)
    _, ev_c = v2_study._cards_v1_v2(archives, evaluate_window, venue_geometry=vg)

    tr_n = v3s._load_car_names(archives, train_window)
    ca_n = v3s._load_car_names(archives, calibrate_window)
    ev_n = v3s._load_car_names(archives, evaluate_window)

    tr_p = v2_study._settlements(archives, train_window)
    ca_p = v2_study._settlements(archives, calibrate_window)
    ev_p = v2_study._settlements(archives, evaluate_window)

    tr_ctx = v3s._enrich_v3_contexts(tr_c, hidx, tr_n, vg)
    ca_ctx = v3s._enrich_v3_contexts(ca_c, hidx, ca_n, vg)
    ev_ctx = v3s._enrich_v3_contexts(ev_c, hidx, ev_n, vg)

    tr_ex = list(v2_study._labels([tr_ctx[r] for r in sorted(tr_ctx)], tr_p))
    ca_ex = list(v2_study._labels([ca_ctx[r] for r in sorted(ca_ctx)], ca_p))

    ens = learned_v3.fit_specialized_ensemble(tr_ex, ca_ex, threads=threads)
    ev_ids = sorted(ev_ctx)
    preds = dict(zip(ev_ids, learned_v3.predict_specialized(ens, [ev_ctx[r] for r in ev_ids], threads=threads), strict=True))
    dt_scorer = stacking.DtR1CardScorer.from_repository()

    rows = []
    for rid in ev_ids:
        tri_actual = ev_p.get((rid, '3連単'))
        exa_actual = ev_p.get((rid, '2車単'))
        if not tri_actual:
            continue
        ctx = ev_ctx[rid]
        card = ev_c.get(rid)
        if not card:
            continue
        j = preds[rid]
        tri_law = j.trifectas()
        tri_ranked = sorted(tri_law.items(), key=lambda kv: (-kv[1], kv[0]))
        v3_top1 = tri_ranked[0][0][0]
        dt_out = dt_scorer.score_card(card, as_of='2026-11-01T00:00:00+00:00')
        dt_law = dt_out.get('dt_r1')
        agreed = (v3_top1 == max(dt_law.items(), key=lambda kv: kv[1])[0][0]) if dt_law else False
        rows.append({
            'rid': rid,
            'field_size': len(ctx.cars),
            'lines_known': bool(ctx.meta.get('lines_known')),
            'line_contested': bool(ctx.meta.get('line_contested')),
            'agreed': agreed,
            'tri_ranked': tri_ranked,
            'tri_actual': tri_actual,
            'top4_p': fsum(p for _, p in tri_ranked[:4]),
            'top8_p': fsum(p for _, p in tri_ranked[:8]),
        })

    total_n = len(rows)
    agreed7 = [
        x for x in rows
        if x['field_size'] <= 7 and x['lines_known'] and not x['line_contested'] and x['agreed']
    ]
    n1 = max(1, int(round(total_n * 0.01)))
    n3 = max(1, int(round(total_n * 0.03)))
    n5 = max(1, int(round(total_n * 0.05)))

    by_top4 = sorted(agreed7, key=lambda x: -x['top4_p'])
    by_top8 = sorted(agreed7, key=lambda x: -x['top8_p'])

    return {
        'windows': {'train': list(train_window), 'calibrate': list(calibrate_window), 'evaluate': list(evaluate_window)},
        'total_evaluated_races': total_n,
        'race_budget_yen': race_budget_yen,
        'gachigachi_top1pct': _eval_group('ガチガチ最上位1%（モデル一致）', by_top4[:n1], (1, 2, 4, 6), race_budget_yen=race_budget_yen),
        'ss_top3pct': _eval_group('SS 上位3%（モデル一致）', by_top8[:n3], (4, 6, 8, 10, 12), race_budget_yen=race_budget_yen),
        'ss_s_top5pct': _eval_group('SS+S 上位5%（モデル一致）', by_top8[:n5], (4, 6, 8, 10, 12), race_budget_yen=race_budget_yen),
        'all_races': _eval_group('全レース', rows, (4, 6, 8, 10), race_budget_yen=race_budget_yen),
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
    parser.add_argument('--budget-yen', type=int, default=1500)
    parser.add_argument('--threads', type=int, default=4)
    parser.add_argument('--out', type=Path, default=None)
    args = parser.parse_args(argv)

    rep = run(
        args.archives,
        train_window=(args.train_start, args.train_end),
        calibrate_window=(args.cal_start, args.cal_end),
        evaluate_window=(args.eval_start, args.eval_end),
        race_budget_yen=args.budget_yen,
        threads=args.threads,
    )
    txt = json.dumps(rep, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(txt + '\n', encoding='utf-8')
    print(txt)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
