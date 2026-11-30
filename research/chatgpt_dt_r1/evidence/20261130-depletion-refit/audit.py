"""Matched retrospective refits with and without the existing depletion feature family."""

import argparse
from datetime import datetime, timezone
import json
from math import fsum
from pathlib import Path
from time import monotonic

import numpy as np

from research.chatgpt_dt_r1.ability_ablation_study import DIRECT, DISC_NAMES, DISC_PAIRS, _matches
from research.chatgpt_dt_r1.boosted_first_study import _features, _joint, week_groups
from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256, load_archives
from research.chatgpt_dt_r1.frozen_followup import FeatureBuilder, ROOT, check
from research.chatgpt_dt_r1.historical_replay import digest_file
from research.chatgpt_dt_r1.history_mix_study import METRICS, PROPER_METRICS, _score, paired_difference
from research.chatgpt_dt_r1.model import RankModel, fit_ranker
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json
from research.chatgpt_dt_r1.policy import digest
from scripts.keirin_dt_r1_future_shadow import MODEL_SHA, load_frozen


FIT = {'before': '2026-06-01', 'ridge': .01, 'use_pairs': True, 'max_iter': 160}
TRAINING = ('2026-03-01', '2026-05-31')
EVALUATION = {'june': ('2026-06-01', '2026-06-30'), 'july': ('2026-07-01', '2026-07-31')}


def frames(records, dates, frozen, venues, at):
    for day, rows, earlier in week_groups(records, *dates):
        eligible = [(row, truth) for row in rows if (truth := _result_key(row)) is not None]
        if not eligible:
            yield day.isoformat(), len(rows), ()
            continue
        history = FeatureBuilder()
        for _, prior in earlier:
            history.update_day(prior)
        cards, _ = zip(*eligible, strict=True)
        blind = _features(cards, history, frozen, venues, at)
        yield day.isoformat(), len(rows), tuple(zip(eligible, blind, strict=True))


def score_month(records, dates, frozen, venues, at, models):
    daily, held, cohort = {}, 0, []
    for day, registered, targets in frames(records, dates, frozen, venues, at):
        sums = {name: {metric: [] for metric in METRICS} for name in models}
        races = len(targets)
        held += registered - races
        for (row, truth), inputs in targets:
            cohort.append((row['race_id'], inputs['feature_input_sha256']))
            for name, model in models.items():
                for metric, value in _score(_joint(model, inputs), truth).items():
                    sums[name][metric].append(value)
        if races:
            daily[day] = {name: dict(n=races, **{m: fsum(values) for m, values in scores.items()})
                          for name, scores in sums.items()}
    check(daily and len({race for race, _ in cohort}) == len(cohort), 'COMMON_DEVELOPMENT_COHORT')
    totals = {name: {m: fsum(day[name][m] for day in daily.values()) for m in (*METRICS, 'n')}
              for name in models}
    for total in totals.values():
        for metric in PROPER_METRICS:
            total[metric] /= total['n']
        for metric in (set(METRICS) - set(PROPER_METRICS)) | {'n'}:
            total[metric] = int(total[metric])
    return dict(registered=len(cohort) + held, result_hold=held, dates=len(daily), metrics=totals,
                cohort_sha256=digest(cohort),
                relative_to_full=paired_difference(daily, 'without_depletion', 'full_refit'),
                relative_to_frozen=paired_difference(daily, 'without_depletion', 'frozen'))


def run(source, output):
    started = monotonic()
    at = datetime.now(timezone.utc).isoformat()
    check(source.name == 'keirin.db', 'FIXED_ARCHIVE_FILENAME')
    records, archive = load_archives([source])
    frozen, venues = load_frozen(ROOT.parents[1])
    full = np.asarray(frozen.fit_meta['feature_mask'], dtype=bool)
    rule = DIRECT['depletion']
    names = {name for name in frozen.feature_names if _matches(name, rule)}
    names.update(name for name, terms in zip(DISC_NAMES, DISC_PAIRS, strict=True)
                 if any(_matches(term, rule) for term in terms))
    depleted = np.array([name in names for name in frozen.feature_names])
    masks = {'full_refit': full, 'without_depletion': full & ~depleted}
    check(np.any(full & depleted) and len(full) == 462, 'DEPLETION_MASK_NONEMPTY')
    contract = dict(schema='DT_R1_DEPLETION_REFIT_V1', input_sha256=PINNED_SOURCE_SHA256[source.name],
                    dataset_sha256=archive['dataset_sha256'], frozen_sha256=MODEL_SHA, fit=FIT,
                    training=TRAINING, evaluation=EVALUATION, history_days=7, refit_temperature=1.,
                    feature_masks={name: mask.tolist() for name, mask in masks.items()},
                    depletion_family=sorted(names), runner_sha256=digest_file(Path(__file__)),
                    scope='REUSED_DEVELOPMENT_NO_OFFICIAL_ID_OR_ARCHIVE_AVAILABILITY_ATTESTATION')
    write_private_json(output / 'contract.json', dict(contract=contract, started_at=at))
    training, training_registered = [], 0
    for _, registered, targets in frames(records, TRAINING, frozen, venues, at):
        training_registered += registered
        for (row, truth), inputs in targets:
            training.append(dict(inputs, top3=list(truth), finish=row.get('finish')))
    print('TRAINING_ASSEMBLED', len(training), 'OF', training_registered, flush=True)
    models, fitted = {'frozen': frozen}, {}
    for name, mask in masks.items():
        fit_start = monotonic()
        print('FITTING', name, int(mask.sum()), flush=True)
        model = fit_ranker(training, feature_mask=mask, **FIT)
        artifact = model.to_dict()
        path = write_private_json(output / f'{name}-model.json', artifact)
        models[name] = RankModel.from_dict(json.loads(path.read_text()))
        fitted[name] = dict(model_sha256=artifact['model_sha256'], file_sha256=digest_file(path),
                            elapsed_seconds=round(monotonic() - fit_start, 2), **model.fit_meta)
        print('FITTED', name, model.fit_meta['training_races'], model.fit_meta['iterations'],
              model.fit_meta['optimizer_converged'], flush=True)
    del training
    baseline, ablated = models['full_refit'], models['without_depletion']
    check(baseline.fit_meta['training_fingerprint'] == ablated.fit_meta['training_fingerprint'] and
          np.array_equal(baseline.mean, ablated.mean) and np.array_equal(baseline.scale, ablated.scale) and
          np.count_nonzero(ablated.weights[:, depleted]) == 0 and
          baseline.temperature == ablated.temperature == 1., 'MATCHED_REFIT')
    months = {}
    for month, dates in EVALUATION.items():
        months[month] = score_month(records, dates, frozen, venues, at, models)
        print('SCORED', month, months[month]['metrics']['frozen']['n'], flush=True)
    monthly = [month['metrics'] for month in months.values()]
    failures = []
    if not all(m['without_depletion']['tri1'] > m['full_refit']['tri1'] for m in monthly):
        failures.append('TRIFECTA_ONE_IMPROVEMENT_BOTH_MONTHS')
    for metric in ('ex1', 'tri_log_loss', 'ex_log_loss'):
        weight = lambda m: m['full_refit']['n'] if metric in PROPER_METRICS else 1
        delta = fsum((m['without_depletion'][metric] - m['full_refit'][metric]) * weight(m) for m in monthly)
        if (metric == 'ex1' and delta < 0) or (metric != 'ex1' and delta > 0):
            failures.append(metric)
    if sum(m['without_depletion']['tri1'] - m['frozen']['tri1'] for m in monthly) < 0:
        failures.append('TRIFECTA_ONE_AGAINST_FROZEN')
    write_private_json(output / 'aggregate.json',
                       dict(contract=contract, contract_sha256=digest(contract), fitted=fitted, months=months,
                            training_registered=training_registered,
                            development_gate_passed=not failures, development_gate_failures=failures,
                            elapsed_seconds=round(monotonic() - started, 2), started_at=at))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    run(args.source, args.output)
