"""Attribute the fixed September input-only history gap by feature family and stage."""
from argparse import ArgumentParser
from collections import Counter
from hashlib import sha256
import json
from math import comb
from pathlib import Path
from subprocess import check_output
from time import monotonic

import numpy as np
from scipy.special import softmax

from scripts.keirin_dt_r1_future_shadow import MODEL_SHA, load_frozen

from .data import PINNED_SOURCE_SHA256, _verify_file
from .features import CURRENT_FEATURES
from .frozen_followup import check
from .history_mix_study import BOOTSTRAP_N, BOOTSTRAP_SEED, PROPER_METRICS, paired_difference
from .pipeline import write_private_json
from .recent_venue_form import PERIODS, chronological_archive, cohort, feature_inputs, summarize, validate_cohort
from .shared_line_scenarios import joint_from_choices, rank_choices, score_market


FAMILIES = ('base_history', 'agari', 'five_abilities_core_and_video', 'discovery', 'external_context')
STAGES = ('winner', 'second_given_winner', 'third_given_first_second')
SUBSETS = (np.arange(1 << len(FAMILIES))[:, None] >> np.arange(len(FAMILIES))) & 1
FULL = len(SUBSETS) - 1
ARMS = ('no_prior_history', 'frozen_462', *(('without_' + name) for name in FAMILIES))
PROBE_MASKS = (0, FULL, *(FULL ^ (1 << i) for i in range(len(FAMILIES))))
PRIOR_SHA = '7e4365b523bf07fc28165fc92bf6c8f062527918b443c502f413fbe23cc6f236'
TOL = 1e-11


def partition(names):
    static = []
    groups = [[] for _ in FAMILIES]
    for i, name in enumerate(names):
        if name in CURRENT_FEATURES:
            static.append(i)
        elif name.startswith(('history_agari_', 'history_half_lap_', 'history_venue_half_lap_',
                              'history_final_lap_', 'history_venue_final_lap_')):
            groups[1].append(i)
        elif name.startswith('history_dt_discovery_'):
            groups[3].append(i)
        elif name.startswith('history_dt_'):
            groups[2].append(i)
        elif name.startswith(('context_', 'history_observed_')):
            groups[4].append(i)
        elif name.startswith('history_'):
            groups[0].append(i)
        else:
            raise ValueError('HISTORY_FAMILY_COLUMN_UNCLASSIFIED')
    return static, groups


def projection(model, cold, warm, groups):
    cars, base, pairs = model._prepared(cold)
    warm_cars, warm_base, warm_pairs = model._prepared(warm)
    check(cars == warm_cars and np.array_equal(pairs, warm_pairs), 'HISTORY_FAMILY_CHANGED_PAIR_INPUT')
    cold_raw = (cold['features'] - model.mean) / model.scale
    warm_raw = (warm['features'] - model.mean) / model.scale
    delta = np.clip(warm_raw, -12., 12.) - np.clip(cold_raw, -12., 12.)
    static, masks = groups
    check(not np.any(delta[:, static]), 'HISTORY_FAMILY_CURRENT_CARD_CHANGED')
    weights = model.weights[:3].T
    offsets = np.stack([delta[:, mask] @ weights[mask] for mask in masks])
    logits = base[:, :3] + (SUBSETS @ offsets.reshape(len(FAMILIES), -1)).reshape(len(SUBSETS), len(cars), 3)
    reconstruction = float(np.max(np.abs(logits[FULL] - warm_base[:, :3])))
    check(reconstruction <= TOL, 'HISTORY_FAMILY_LOGIT_RECONSTRUCTION')
    logits[FULL] = warm_base[:, :3]  # Preserve the native accumulated logits at both endpoints.
    first = softmax(logits[:, :, 0] / model.temperature, axis=-1)
    previous_2 = (pairs @ model.pair_weights[1]).T
    previous_3 = (pairs @ model.pair_weights[2]).T
    eligible = ~np.eye(len(cars), dtype=bool)
    second = softmax(np.where(eligible, logits[:, None, :, 1] + previous_2, -np.inf) / model.temperature, axis=-1)
    third_logits = logits[:, None, None, :, 2] + (previous_3[:, None, :] + previous_3[None, :, :])
    third = softmax(np.where(eligible[:, None, :] & eligible[None, :, :], third_logits, -np.inf)
                    / model.temperature, axis=-1)
    calculated = (first, second, third)
    extremes = []
    for position, card in ((0, cold), (FULL, warm)):
        _, native = rank_choices(model, card)
        extremes.append(max(float(np.max(np.abs(cube[position] - control)))
                            for cube, control in zip(calculated, native, strict=True)))
    check(max(extremes) <= TOL, 'HISTORY_FAMILY_FROZEN_PARITY')
    centered = delta - delta.mean(axis=0)
    active = np.any(weights != 0, axis=1)
    by_column = np.square(centered)[:, :, None] * np.square(weights)
    return cars, dict(choices=calculated, logit_reconstruction=reconstruction, endpoint_parity=max(extremes),
        feature_shift_squared=by_column.sum(axis=0), affected_columns=np.any(np.abs(centered) > 1e-12, axis=0) & active,
        clipping=np.stack((((np.abs(cold_raw) > 12.) & active).sum(axis=0),
                           ((np.abs(warm_raw) > 12.) & active).sum(axis=0))))


def attribute(losses):
    n = len(FAMILIES)
    all_masks = np.arange(len(SUBSETS))
    attribution = np.zeros((n, len(STAGES)))
    for i in range(n):
        absent = all_masks[SUBSETS[:, i] == 0]
        width = SUBSETS[absent].sum(axis=1)
        weighs = np.array([1. / (n * comb(n - 1, int(k))) for k in width])
        attribution[i] = weighs @ (losses[absent | (1 << i)] - losses[absent])
    return attribution


def interval_rows(values, counts):
    samples = np.random.default_rng(BOOTSTRAP_SEED).integers(0, len(counts), (BOOTSTRAP_N, len(counts)))
    n = counts[samples].sum(axis=1)
    boot = values[samples].sum(axis=1)
    scale = n.reshape((len(n),) + (1,) * (boot.ndim - 1))
    return np.quantile(boot / scale, [.025, .975], axis=0)


def run(repo, archive, prior, output):
    started = monotonic()
    prior_bytes = prior.read_bytes()
    check(sha256(prior_bytes).hexdigest() == PRIOR_SHA, 'HISTORY_FAMILY_PRIOR_DIAGNOSIS_PIN')
    existing = json.loads(prior_bytes)
    check(existing['frozen_model_sha256'] == MODEL_SHA and existing['periods']['score'] == list(PERIODS['score']),
          'HISTORY_FAMILY_PRIOR_DIAGNOSIS_SCOPE')
    path, source_sha, _ = _verify_file(archive, PINNED_SOURCE_SHA256)
    model, geometry = load_frozen(repo)
    groups = partition(model.feature_names)

    def pre_score(warm_builder, cold_builder, record, cars):
        ordered, result = projection(model, feature_inputs(cold_builder, record, geometry),
                                     feature_inputs(warm_builder, record, geometry), groups)
        check(cars == ordered, 'HISTORY_FAMILY_ROSTER')
        return result

    counts = Counter()
    market = {}
    effects, gap_by_day = {}, {}
    squared = np.zeros((len(model.feature_names), len(STAGES)))
    affected = np.zeros(len(model.feature_names), dtype=bool)
    clipping = np.zeros((2, len(model.feature_names)), dtype=int)
    max_reconstruction = max_endpoint = max_sum_error = 0.
    for day, rows in chronological_archive((path, source_sha), 'score', model, geometry, audit_inputs=pre_score):
        for truth, (cars, _, _, _, audit) in cohort(rows, counts):
            a, b, c = [cars.index(car) for car in truth]
            first, second, third = audit['choices']
            stage_loss = -np.log(np.column_stack((first[:, a], second[:, a, b], third[:, a, b, c])))
            gap = stage_loss[FULL] - stage_loss[0]
            contribution = attribute(stage_loss)
            max_sum_error = max(max_sum_error, float(np.max(np.abs(contribution.sum(axis=0) - gap))))
            effects.setdefault(day, np.zeros_like(contribution))[:] += contribution
            gap_by_day.setdefault(day, np.zeros_like(gap))[:] += gap

            masses = [joint_from_choices((first[mask], second[mask], third[mask])) for mask in PROBE_MASKS]
            group = market.setdefault(day, {arm: Counter() for arm in ARMS})
            for arm, scores in zip(ARMS, score_market(cars, masses, truth), strict=True):
                group[arm].update(dict(scores, n=1))

            squared += audit['feature_shift_squared']
            affected |= audit['affected_columns']
            clipping += audit['clipping']
            max_reconstruction = max(max_reconstruction, audit['logit_reconstruction'])
            max_endpoint = max(max_endpoint, audit['endpoint_parity'])

    validate_cohort(counts)
    metrics = summarize(market, ARMS)
    check(dict(counts) == existing['scoring'] and max_sum_error < TOL, 'HISTORY_FAMILY_DENOMINATOR_OR_DECOMPOSITION')
    for arm in ARMS[:2]:
        new, old = metrics[arm], existing['metrics'][arm]
        check(new['hits'] == old['hits'] and new['n'] == old['n'] and
              all(abs(new['proper'][key] - old['proper'][key]) < TOL for key in PROPER_METRICS),
              'HISTORY_FAMILY_PRIOR_MARKET_PARITY')

    order = sorted(market)
    day_n = np.asarray([market[day][ARMS[0]]['n'] for day in order])
    contributions = np.stack([effects[day] for day in order])
    gaps = np.stack([gap_by_day[day] for day in order])
    ci = interval_rows(contributions, day_n)
    avg = contributions.sum(axis=0) / counts['common']
    gap_avg = gaps.sum(axis=0) / counts['common']
    gap_ci = interval_rows(gaps, day_n)
    feature_rms = np.sqrt(squared / counts['riders'])
    report_groups = {}
    for i, family in enumerate(FAMILIES):
        indices = groups[1][i]
        leaders = sorted((j for j in indices if affected[j]),
                         key=lambda j: (-float(np.linalg.norm(feature_rms[j, :2])), model.feature_names[j]))[:5]
        report_groups[family] = dict(
            columns=len(indices), within_race_changed_and_used=int(affected[indices].sum()),
            clipped_used_column_rider_cells=dict(cold=int(clipping[0, indices].sum()), warm=int(clipping[1, indices].sum())),
            loss_contribution={stage: dict(delta=float(avg[i, j]), ci95=ci[:, i, j].tolist())
                               for j, stage in enumerate(STAGES)},
            largest_first_second_logit_movements=[dict(name=model.feature_names[j],
                rms_per_stage=feature_rms[j].tolist(), clipped_rider_cells=clipping[:, j].tolist()) for j in leaders])
    report = dict(schema='DT_R1_HISTORY_FAMILY_AUDIT_V1', mode='POST_HOC_NO_TRAINING_OR_SELECTION',
                  code_sha=check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip(),
                  prior_sha256=PRIOR_SHA, archive_sha256=source_sha, model_sha256=MODEL_SHA,
                  days=list(PERIODS['score']), subset_count=len(SUBSETS), coverage=dict(counts), markets=metrics,
                  stage_loss_gaps={stage: dict(delta=float(gap_avg[j]), ci95=gap_ci[:, j].tolist())
                                   for j, stage in enumerate(STAGES)},
                  families=report_groups, one_family_out_against_full={
                      arm: paired_difference(market, arm, 'frozen_462') for arm in ARMS[2:]},
                  parity=dict(logit_reconstruction_max_error=max_reconstruction,
                              endpoint_conditionals_max_error=max_endpoint, attribution_sum_max_error=max_sum_error),
                  independent_future_races=0, seconds=round(monotonic() - started, 3))
    write_private_json(output, report)
    return report


def main():
    p = ArgumentParser(description=__doc__)
    p.add_argument('--archive', type=Path, required=True)
    p.add_argument('--prior-audit', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args()
    args.output = args.output.resolve()
    repo = Path(__file__).resolve().parents[2]
    check(args.archive.name == 'keirin.db' and repo not in args.output.parents and
          args.output.parent.stat().st_mode & 0o077 == 0, 'HISTORY_FAMILY_PRIVATE_PATH')
    audit = run(repo, args.archive, args.prior_audit, args.output)
    print(json.dumps({key: audit[key] for key in ('coverage', 'stage_loss_gaps', 'parity', 'seconds')}, sort_keys=True))


if __name__ == '__main__':
    main()
