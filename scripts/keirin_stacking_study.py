"""Chronological OOF stacking study comparing single arms (v2, DT-R1) vs stacking ensemble.

Workflow:
1. Train ``keirin-conditional-order-trees-v2`` on TRAIN window (2025-10-01 .. 2026-09-29)
   and load frozen ``chatgpt-dt-r1`` (plus optional owner-decrypted ``gorione``) + tactical B arms.
2. Score all base arms on CALIBRATE window (2026-10-01 .. 2026-10-29).
   - Fit v2 temperature scalar on CALIBRATE.
   - Use chronological k-fold OOF inside CALIBRATE to generate leak-free stacking predictions
     for fitting Isotonic S/A/B/C/D selection filter policies, then fit the final
     ``StackingMetaModel`` on full CALIBRATE.
3. Freeze all EVALUATE-window (2026-11-01 .. 2026-11-22) predictions for ``trees_v2``,
   ``dt_r1``, and ``stacking`` BEFORE opening evaluation payouts.
4. Score Log Loss, Multiclass Brier, Hit@1/2/4/6/8/9/12, day-level Paired Bootstrap CIs,
   and S/A/B/C/D rank performance including ``SOLID_SUJI`` vs ``TACTICAL_UPSET`` regimes.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
import json
from math import fsum, log
import os
from pathlib import Path

from race_ai import keirin_ev_allocator as ev_alloc
from race_ai import keirin_learned_order_v2 as learned_v2
from race_ai import keirin_nationwide_auto_generator as core
from race_ai import keirin_selection_filter as sel_filter
from race_ai import keirin_stacking_ensemble as stacking
from race_ai.keirin_joint_finish import JointFinish
from scripts import keirin_learned_order_v2_study as v2_study
from scripts.keirin_capture_official_form_history import _private_directory, _save_once

SCHEMA = 'RACE_AI_KEIRIN_STACKING_STUDY_V1'
FLOOR = 1e-15


def _collect_arm_laws_for_cards(
    cards_by_id: dict[str, dict | None],
    *,
    trained_v2,
    v2_temp: float,
    dt_scorer: stacking.DtR1CardScorer,
    venue_geometry: dict,
    threads: int = 2,
):
    """Infer base-arm trifecta distributions for every valid card in ``cards_by_id``."""
    valid_ids = [rid for rid, c in cards_by_id.items() if c is not None]
    v2_contexts = [learned_v2.context(cards_by_id[rid], venue_geometry=venue_geometry) for rid in valid_ids]
    v2_joints = list(learned_v2.predict(trained_v2, v2_contexts, temperature=v2_temp, threads=threads))

    as_of = datetime.now(timezone.utc).isoformat()
    out = {}
    for rid, ctx, j_v2 in zip(valid_ids, v2_contexts, v2_joints, strict=True):
        card = cards_by_id[rid]
        arm_laws = {'trees_v2': j_v2.trifectas()}
        arm_laws.update(dt_scorer.score_card(card, as_of=as_of))
        arm_laws.update(stacking.infer_tactical_b_distributions(card))
        out[rid] = (card, ctx, arm_laws)
    return out


def _chronological_oof_stacking(cal_items, *, k_folds=3, l2_penalty=2.0, venue_geometry=None):
    """Generate leak-free k-fold OOF ``(JointFinish, meta, hit_map)`` across calibration races."""
    n = len(cal_items)
    if n < max(8, k_folds * 3):
        meta_model = stacking.StackingMetaModel.fit(
            [(card, arms, winners) for _, card, arms, winners in cal_items],
            l2_penalty=l2_penalty,
        )
        oof_preds = {}
        for rid, card, arms, _ in cal_items:
            oof_preds[rid] = meta_model.predict_race(card, arms, venue_geometry=venue_geometry)
        return oof_preds

    fold_size = (n + k_folds - 1) // k_folds
    oof_preds = {}
    for fold in range(k_folds):
        lo = fold * fold_size
        hi = min(n, (fold + 1) * fold_size)
        val_slice = cal_items[lo:hi]
        train_slice = cal_items[:lo] + cal_items[hi:]
        if len(train_slice) < 4 or not val_slice:
            continue
        fold_model = stacking.StackingMetaModel.fit(
            [(card, arms, winners) for _, card, arms, winners in train_slice],
            l2_penalty=l2_penalty,
        )
        for rid, card, arms, _ in val_slice:
            oof_preds[rid] = fold_model.predict_race(card, arms, venue_geometry=venue_geometry)
    return oof_preds


def _fit_stacking_filter_policies(oof_preds, cal_payouts):
    policies = {}
    for market, points in v2_study.FILTER_SERIES:
        _, query, _ = v2_study.MARKETS[market]
        rows = []
        for rid, (joint, meta) in sorted(oof_preds.items()):
            actual = cal_payouts.get((rid, query))
            if not actual:
                continue
            law = joint.trifectas() if market == 'trifecta' else joint.exactas()
            ranked = sorted(law, key=lambda o: (-law[o], o))
            if len(ranked) < points:
                continue
            hit = any(t in actual for t in ranked[:points])
            rows.append((joint, meta, hit))
        if rows:
            cfg = sel_filter.FilterConfig(market=market, points=points, prefer_seven_car=True)
            policies[f'{market}_top{points}'] = sel_filter.SelectionFilterPolicy.fit(rows, config=cfg)
    return policies


def _freeze_forecasts(path: Path, eval_bundle: dict):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'wb') as file:
        with gzip.GzipFile(fileobj=file, mode='wb', mtime=0) as out:
            for rid in sorted(eval_bundle):
                item = eval_bundle[rid]
                record = {
                    'race_id': rid,
                    'cars': item['cars'],
                    'meta': item['meta'],
                    'distributions': {
                        name: [[*t, p] for t, p in sorted(law.items()) if p > 0]
                        for name, law in item['laws'].items()
                    },
                }
                out.write(core.canonical(record) + b'\n')
        file.flush()
        os.fsync(file.fileno())
    return v2_study._sha(path)


def _score_frozen(path: Path, expected_sha: str, eval_payouts: dict, policies: dict):
    if v2_study._sha(path) != expected_sha:
        raise ValueError('STACKING_STUDY_FROZEN_FORECAST_MISMATCH')

    compared_arms = (learned_v2.MODEL_ID, 'chatgpt-dt-r1', stacking.MODEL_ID)
    totals = defaultdict(Counter)
    day_hit_deltas_vs_v2 = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    day_hit_deltas_vs_dt = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    day_ll_deltas_vs_v2 = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    rank_records = defaultdict(list)
    style_records = defaultdict(lambda: defaultdict(list))
    roi_sim_rows = []
    coverage = Counter()

    with gzip.open(path, 'rt') as handle:
        for line in handle:
            row = json.loads(line)
            rid = row['race_id']
            day = rid[:8]
            cars = tuple(row['cars'])
            meta = row['meta']
            coverage['evaluated_forecasts'] += 1

            raw_laws = {
                arm: {tuple(x[:3]): float(x[3]) for x in items}
                for arm, items in row['distributions'].items()
            }
            stack_joint = JointFinish(cars, raw_laws[stacking.MODEL_ID], tail=(0.0, 0.0))

            for market, (places, query, budgets) in v2_study.MARKETS.items():
                actual = eval_payouts.get((rid, query))
                if not actual:
                    continue
                coverage[f'{market}_settled'] += 1

                present = [a for a in compared_arms if a in raw_laws]
                selections, losses, briers = {}, {}, {}
                for arm in present:
                    m_mass = defaultdict(float)
                    for order, p in raw_laws[arm].items():
                        m_mass[order[:places]] += p
                    selections[arm] = sorted(m_mass, key=lambda t: (-m_mass[t], t))
                    win_mass = fsum(m_mass.get(t, 0.0) for t in actual)
                    losses[arm] = -log(max(FLOOR, win_mass))
                    briers[arm] = fsum(
                        (p - (1.0 if t in actual else 0.0)) ** 2 for t, p in m_mass.items()
                    )

                bucket = totals[market]
                bucket['races'] += 1
                for arm in present:
                    bucket[f'{arm}:n'] += 1
                    bucket[f'{arm}:log_loss_sum'] += losses[arm]
                    bucket[f'{arm}:brier_sum'] += briers[arm]
                    for size in budgets:
                        if len(selections[arm]) >= size:
                            hit = int(any(t in actual for t in selections[arm][:size]))
                            bucket[f'{arm}:Hit@{size}'] += hit
                            bucket[f'{arm}:Hit@{size}_n'] += 1

                if learned_v2.MODEL_ID in losses and stacking.MODEL_ID in losses:
                    day_ll_deltas_vs_v2[market][day][0] += (
                        losses[stacking.MODEL_ID] - losses[learned_v2.MODEL_ID]
                    )
                    day_ll_deltas_vs_v2[market][day][1] += 1
                    for size in budgets:
                        if (len(selections[learned_v2.MODEL_ID]) >= size
                                and len(selections[stacking.MODEL_ID]) >= size):
                            hv2 = int(any(t in actual for t in selections[learned_v2.MODEL_ID][:size]))
                            hst = int(any(t in actual for t in selections[stacking.MODEL_ID][:size]))
                            day_hit_deltas_vs_v2[f'{market}_top{size}'][day][0] += float(hst - hv2)
                            day_hit_deltas_vs_v2[f'{market}_top{size}'][day][1] += 1

                if 'chatgpt-dt-r1' in losses and stacking.MODEL_ID in losses:
                    for size in budgets:
                        if (len(selections['chatgpt-dt-r1']) >= size
                                and len(selections[stacking.MODEL_ID]) >= size):
                            hdt = int(any(t in actual for t in selections['chatgpt-dt-r1'][:size]))
                            hst = int(any(t in actual for t in selections[stacking.MODEL_ID][:size]))
                            day_hit_deltas_vs_dt[f'{market}_top{size}'][day][0] += float(hst - hdt)
                            day_hit_deltas_vs_dt[f'{market}_top{size}'][day][1] += 1

                for size in budgets:
                    s_key = f'{market}_top{size}'
                    policy = policies.get(s_key)
                    if policy is None or len(selections[stacking.MODEL_ID]) < size:
                        continue
                    decision = policy.evaluate_race(stack_joint, meta)
                    shortlist_tuples = [tuple(t) for t in decision['shortlist']]
                    hit = any(t in actual for t in shortlist_tuples)
                    payout_yen = sum(actual.get(t, 0) for t in shortlist_tuples)
                    rec = {
                        'race_id': rid,
                        'rank': decision['rank'],
                        'play_style': decision['play_style'],
                        'raw_set_prob': decision['raw_set_prob'],
                        'calibrated_set_prob': decision['calibrated_set_prob'],
                        'points': size,
                        'hit': hit,
                        'payout_yen': payout_yen,
                    }
                    rank_records[s_key].append(rec)
                    style_records[s_key][decision['play_style']].append(rec)
                    if s_key == 'trifecta_top6':
                        stack_trifecta_law = raw_laws[stacking.MODEL_ID]
                        ranked_top12 = [
                            (t, stack_trifecta_law[t])
                            for t in selections[stacking.MODEL_ID][:12]
                        ]
                        roi_sim_rows.append({
                            'race_id': rid,
                            'rank': decision['rank'],
                            'play_style': decision['play_style'],
                            'ranked_trifectas': ranked_top12,
                            'actual_payouts': dict(actual),
                        })

    comparison = {}
    for market, (_, _, budgets) in v2_study.MARKETS.items():
        b = totals[market]
        arms_out = {}
        for arm in compared_arms:
            n_arm = b[f'{arm}:n']
            if not n_arm:
                continue
            arms_out[arm] = {
                'races': n_arm,
                'mean_log_loss': b[f'{arm}:log_loss_sum'] / n_arm,
                'mean_multiclass_brier': b[f'{arm}:brier_sum'] / n_arm,
                'hit_rates': {
                    f'Hit@{size}': {
                        'hits': b[f'{arm}:Hit@{size}'],
                        'races': b[f'{arm}:Hit@{size}_n'],
                        'rate': (
                            b[f'{arm}:Hit@{size}'] / b[f'{arm}:Hit@{size}_n']
                            if b[f'{arm}:Hit@{size}_n'] else None
                        ),
                    }
                    for size in budgets
                },
            }
        comparison[market] = {
            'arms': arms_out,
            'stacking_minus_v2_log_loss_ci95': v2_study._day_bootstrap_ci(
                {d: (v[0], v[1]) for d, v in day_ll_deltas_vs_v2[market].items()}
            ),
            'stacking_minus_v2_hit_ci95': {
                f'Hit@{size}': v2_study._day_bootstrap_ci(
                    {d: (v[0], v[1]) for d, v in day_hit_deltas_vs_v2[f'{market}_top{size}'].items()}
                )
                for size in budgets
            },
            'stacking_minus_dt_r1_hit_ci95': {
                f'Hit@{size}': v2_study._day_bootstrap_ci(
                    {d: (v[0], v[1]) for d, v in day_hit_deltas_vs_dt[f'{market}_top{size}'].items()}
                )
                for size in budgets
            },
        }

    rank_summary = {
        key: sel_filter.summarize_rank_performance(rows)
        for key, rows in sorted(rank_records.items())
    }
    play_style_summary = {
        key: {
            style: {
                'races': len(s_rows),
                'hits': sum(bool(r['hit']) for r in s_rows),
                'hit_rate': sum(bool(r['hit']) for r in s_rows) / len(s_rows) if s_rows else None,
            }
            for style, s_rows in sorted(by_style.items())
        }
        for key, by_style in sorted(style_records.items())
    }
    roi_sim = ev_alloc.simulate_stacking_roi_strategies(roi_sim_rows)
    return {
        'coverage': dict(coverage),
        'model_comparison': comparison,
        'rank_selection': rank_summary,
        'play_style_breakdown': play_style_summary,
        'roi_allocation_simulation': roi_sim,
    }


def run(
    paths,
    root,
    *,
    repo: Path | None = None,
    owner_private_pem: Path | None = None,
    threads=2,
    allow_unpinned=False,
    train_window=v2_study.TRAIN,
    calibrate_window=v2_study.CALIBRATE,
    evaluate_window=v2_study.EVALUATE,
    train_results_before=v2_study.TRAIN_RESULTS_BEFORE,
    calibration_results_before=v2_study.CALIBRATION_RESULTS_BEFORE,
    v2_num_rounds=learned_v2.NUM_ROUNDS,
    min_data_in_leaf=160,
    l2_penalty=2.0,
):
    root = _private_directory(root)
    if (root / 'report-stacking.json').exists():
        raise ValueError('STACKING_STUDY_ALREADY_EXISTS')
    paths = tuple(Path(p) for p in paths)
    shas = tuple(v2_study._sha(p) for p in paths)
    if not allow_unpinned and shas != v2_study.ARCHIVE_SHAS:
        raise ValueError('STACKING_STUDY_ARCHIVE_PIN')

    venue_geometry = learned_v2.load_venue_geometry()
    dt_scorer = stacking.DtR1CardScorer.from_repository(
        repo=repo,
        owner_private_pem=owner_private_pem,
    )

    # 1. Fit v2 on TRAIN window
    _, v2_train_cards = v2_study._cards_v1_v2(paths, train_window, venue_geometry=venue_geometry)
    train_payouts = v2_study._settlements(paths, train_window, before=train_results_before)
    v2_train_examples = list(v2_study._labels(
        (learned_v2.context(c, venue_geometry=venue_geometry) for c in v2_train_cards.values() if c is not None),
        train_payouts,
    ))
    trained_v2 = learned_v2.fit(
        v2_train_examples,
        train_through=train_window[1],
        threads=threads,
        num_boost_round=v2_num_rounds,
        min_data_in_leaf=min_data_in_leaf,
    )

    # 2. Calibrate v2 temperature + fit OOF stacking meta-learner & filter policies on CALIBRATE window
    _, v2_cal_cards = v2_study._cards_v1_v2(paths, calibrate_window, venue_geometry=venue_geometry)
    cal_payouts = v2_study._settlements(paths, calibrate_window, before=calibration_results_before)
    v2_cal_contexts = [
        learned_v2.context(c, venue_geometry=venue_geometry)
        for c in v2_cal_cards.values() if c is not None
    ]
    v2_cal_temp = learned_v2.calibrate_temperature(
        trained_v2,
        list(v2_study._labels(v2_cal_contexts, cal_payouts)),
        threads=threads,
    )

    cal_arms_by_id = _collect_arm_laws_for_cards(
        v2_cal_cards,
        trained_v2=trained_v2,
        v2_temp=v2_cal_temp['temperature'],
        dt_scorer=dt_scorer,
        venue_geometry=venue_geometry,
        threads=threads,
    )
    cal_items = []
    for rid, (card, _, arm_laws) in sorted(cal_arms_by_id.items()):
        winners = cal_payouts.get((rid, '3連単'))
        if winners:
            cal_items.append((rid, card, arm_laws, winners))

    oof_preds = _chronological_oof_stacking(
        cal_items,
        k_folds=3,
        l2_penalty=l2_penalty,
        venue_geometry=venue_geometry,
    )
    filter_policies = _fit_stacking_filter_policies(oof_preds, cal_payouts)

    meta_model = stacking.StackingMetaModel.fit(
        [(card, arms, winners) for _, card, arms, winners in cal_items],
        l2_penalty=l2_penalty,
    )
    _save_once(root / 'stacking-meta-model.json', core.canonical(meta_model.to_dict()))

    # 3. Freeze all EVALUATE predictions before reading evaluation payouts
    _, v2_eval_cards = v2_study._cards_v1_v2(paths, evaluate_window, venue_geometry=venue_geometry)
    eval_arms_by_id = _collect_arm_laws_for_cards(
        v2_eval_cards,
        trained_v2=trained_v2,
        v2_temp=v2_cal_temp['temperature'],
        dt_scorer=dt_scorer,
        venue_geometry=venue_geometry,
        threads=threads,
    )

    eval_bundle = {}
    for rid, (card, _, arm_laws) in sorted(eval_arms_by_id.items()):
        stack_joint, stack_meta = meta_model.predict_race(card, arm_laws, venue_geometry=venue_geometry)
        laws_to_save = {
            learned_v2.MODEL_ID: arm_laws['trees_v2'],
            stacking.MODEL_ID: stack_joint.trifectas(),
        }
        if 'dt_r1' in arm_laws:
            laws_to_save['chatgpt-dt-r1'] = arm_laws['dt_r1']
        eval_bundle[rid] = {
            'cars': sorted(r['car'] for r in card['riders']),
            'meta': stack_meta,
            'laws': laws_to_save,
        }

    frozen_path = root / 'test-forecasts-stacking.jsonl.gz'
    frozen_sha = _freeze_forecasts(frozen_path, eval_bundle)

    # 4. Score against EVALUATE payouts
    eval_payouts = v2_study._settlements(paths, evaluate_window)
    scored = _score_frozen(frozen_path, frozen_sha, eval_payouts, filter_policies)

    report = {
        'schema': SCHEMA,
        'scope': 'RETROSPECTIVE_ARCHIVE_NO_PRE_CUTOFF_ATTESTATION',
        'archive_sha256': list(shas),
        'v2_temperature': v2_cal_temp,
        'stacking_meta_model': meta_model.to_dict(),
        'selection_policies': {k: p.to_dict() for k, p in filter_policies.items()},
        'test_forecasts_sha256': frozen_sha,
        'scored_at': v2_study._clock(),
        **scored,
    }
    _save_once(root / 'report-stacking.json', core.canonical(report))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archives', nargs='+', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--repo', type=Path, default=None)
    parser.add_argument('--owner-private-pem', type=Path, default=None)
    parser.add_argument('--threads', type=int, default=2)
    parser.add_argument('--allow-unpinned', action='store_true')
    args = parser.parse_args(argv)
    os.umask(0o077)
    result = run(
        args.archives,
        args.private_root,
        repo=args.repo,
        owner_private_pem=args.owner_private_pem,
        threads=args.threads,
        allow_unpinned=args.allow_unpinned,
    )
    roi_sim = result.get('roi_allocation_simulation') or {}
    grid = roi_sim.get('rank_budget_grid') or {}
    print(json.dumps({
        'private_root': str(args.private_root),
        'coverage': result['coverage'],
        'stacking_weights': result['stacking_meta_model']['fit_meta'].get('weights_by_feature'),
        'model_comparison': result['model_comparison'],
        'rank_selection_trifecta_top2': result['rank_selection'].get('trifecta_top2'),
        'rank_selection_trifecta_top4': result['rank_selection'].get('trifecta_top4'),
        'rank_selection_trifecta_top6': result['rank_selection'].get('trifecta_top6'),
        'play_style_trifecta_top6': result['play_style_breakdown'].get('trifecta_top6'),
        'roi_rank_S_grid': grid.get('S'),
        'roi_rank_A_grid': grid.get('A'),
        'roi_portfolio_strategies': roi_sim.get('portfolio_strategies'),
        'roi_probability_bands': roi_sim.get('probability_band_ticket_roi'),
        'roi_top_strategies': roi_sim.get('top_strategies_by_roi'),
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
