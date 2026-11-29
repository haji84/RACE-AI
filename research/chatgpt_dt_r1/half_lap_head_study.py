"""Learn a final half-lap time estimate and test its contribution to finish predictions."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
from subprocess import check_output

import numpy as np

from .archive_order_prefix_rule_study import rules
from .back_finish_transition import _cards
from .data import PINNED_SOURCE_SHA256, load_archives
from .features import FEATURE_INDEX, FEATURE_NAMES
from .frozen_followup import check
from .history_mix_study import _score, _summary, paired_difference
from .official_back_residual import adjust_numeric_joint, fit_numeric_coefficient
from .order_only_future_candidate import MODEL_SHA, load_frozen
from .pipeline import _result_key, write_private_json


TIME_FIT = ('2025-10-01', '2025-12-31')
FINISH_FIT = ('2026-01-01', '2026-02-28')
EVALUATION = ('2026-03-01', '2026-03-31')
ARMS = ('fixed_106', 'past_half_lap', 'predicted_half_lap')
LIBRARY_VERSION = '4.6.0'
ROUNDS = 60
TREE = dict(objective='regression_l1', num_leaves=15, max_depth=4, min_data_in_leaf=150,
            learning_rate=.06, seed=462, num_threads=1, deterministic=True, force_col_wise=True, verbosity=-1)


def half_lap_labels(record):
    cars = [rider['car'] for rider in record['riders']]
    rows = record.get('result_rows', ())
    results = {row['car']: row for row in rows}
    if not (3 <= len(cars) == len(set(cars)) == len(rows) == len(results) <= 9 and set(cars) == results.keys()):
        return None
    ranks = [row.get('rank') for row in rows]
    if not (all(type(rank) is int for rank in ranks) and sorted(ranks) == list(range(1, len(cars) + 1))):
        return None
    if any(row.get(key) for row in rows for key in ('absence', 'cancelled', 'incident')):
        return None
    seconds = [results[car].get('half_lap_seconds') for car in cars]
    if not all(type(value) in (float, int) and isfinite(value) and value > 0 for value in seconds):
        return None
    values = np.asarray(seconds, dtype=float)
    return values - np.median(values)


def past_timing(row):
    x = row['features']
    observed = x[:, FEATURE_INDEX['history_half_lap_missing']] == 0.
    times = x[:, FEATURE_INDEX['history_half_lap_mean']] * 20
    return np.where(observed, times - np.median(times[observed]), 0.) if observed.any() else np.zeros(len(times))


def _train_timing(records, engine):
    matrices, labels = [], []
    counts = Counter()
    for _, cards in _cards(records, TIME_FIT):
        for record, row in cards:
            counts['registered'] += 1
            observed = half_lap_labels(record)
            if observed is None or row['feature_status'] != 'READY':
                counts['held'] += 1
                continue
            matrices.append(row['features'])
            labels.append(observed)
    counts['full_time_races'] = len(labels)
    counts['riders'] = sum(map(len, labels))
    check(len(labels) >= 100 and len(labels) + counts['held'] == counts['registered'], 'HALF_LAP_TRAINING_SUPPORT')
    training = engine.Dataset(np.concatenate(matrices), label=np.concatenate(labels), feature_name=list(FEATURE_NAMES))
    return engine.train(TREE, training, num_boost_round=ROUNDS), dict(counts)


def _forecasts(records, period, ranker, timing):
    for day, cards in _cards(records, period):
        ready = [(record, row) for record, row in cards if row['feature_status'] == 'READY']
        if not ready:
            yield day, len(cards), []
            continue
        cut = np.cumsum([len(row['riders']) for _, row in ready])
        predicted = timing.predict(np.concatenate([row['features'] for _, row in ready]), num_threads=1)
        pieces = np.split(predicted, cut[:-1])
        forecasts = []
        for (record, row), times in zip(ready, pieces, strict=True):
            cars = [rider['car'] for rider in row['riders']]
            duration = dict(past_half_lap=past_timing(row), predicted_half_lap=times - np.median(times))
            signals = {arm: dict(zip(cars, -np.clip(values, -1., 1.), strict=True)) for arm, values in duration.items()}
            forecasts.append((record, ranker.distribution(row), signals, duration))
        yield day, len(cards), forecasts


def _joint(distribution):
    return {tuple(t['cars']): t['probability'] for t in distribution['trifectas']}


def _fit_finish(records, ranker, timing):
    cases = {arm: [] for arm in ARMS[1:]}
    coverage = Counter()
    for day, count, forecasts in _forecasts(records, FINISH_FIT, ranker, timing):
        coverage['registered'] += count
        coverage['input_held'] += count - len(forecasts)
        for record, distribution, signals, _ in forecasts:
            truth = _result_key(record)
            if truth is None:
                coverage['finish_held'] += 1
                continue
            common = dict(day=day.isoformat(), race_id=record['race_id'], joint=_joint(distribution), winner=truth[0])
            for arm in cases:
                cases[arm].append(dict(common, features=signals[arm]))
    coefficients = {arm: fit_numeric_coefficient(rows, before=EVALUATION[0]) for arm, rows in cases.items()}
    coverage['common'] = len(cases[ARMS[1]])
    check(coverage['common'] + coverage['input_held'] + coverage['finish_held'] == coverage['registered'],
          'HALF_LAP_FINISH_FIT_DENOMINATOR')
    return coefficients, dict(coverage)


def _evaluate(records, ranker, timing, coefficients):
    coverage, days, deviations = Counter(), {}, Counter()
    exacta_first_hits = 0
    for day, count, forecasts in _forecasts(records, EVALUATION, ranker, timing):
        scores = {arm: Counter() for arm in ARMS}
        coverage['registered'] += count
        coverage['input_held'] += count - len(forecasts)
        for record, distribution, signals, duration in forecasts:
            truth = _result_key(record)
            if truth is None:
                coverage['finish_held'] += 1
                continue
            coverage['common'] += 1
            exacta_first_hits += rules(distribution)[1] == truth
            baseline = _joint(distribution)
            scores['fixed_106'].update(n=1, **_score(baseline, truth))
            for arm, coefficient in coefficients.items():
                scores[arm].update(n=1, **_score(adjust_numeric_joint(baseline, signals[arm], coefficient), truth))
            observed = half_lap_labels(record)
            if observed is not None:
                coverage['full_time_races'] += 1
                coverage['full_time_riders'] += len(observed)
                deviations['zero'] += float(np.abs(observed).sum())
                for arm, values in duration.items():
                    deviations[arm] += float(np.abs(observed - values).sum())
        if scores['fixed_106']['n']:
            days[day.isoformat()] = scores
    check(coverage['common'] > 0 and coverage['full_time_riders'] > 0 and
          coverage['common'] + coverage['input_held'] + coverage['finish_held'] == coverage['registered'],
          'HALF_LAP_EVAL_DENOMINATOR')
    return dict(coverage=dict(coverage), arms=_summary(days), exacta_first_tri1=exacta_first_hits,
                timing_mae_seconds={name: total / coverage['full_time_riders'] for name, total in deviations.items()},
                paired_differences={arm: paired_difference(days, arm, 'fixed_106') for arm in coefficients})


def run(archive, output, engine):
    repo = Path(__file__).resolve().parents[2]
    check(output.resolve() != repo and repo not in output.resolve().parents and archive.name == 'keirin.db',
          'HALF_LAP_ARCHIVE_OR_PRIVATE_OUTPUT')
    check(engine.__version__ == LIBRARY_VERSION, 'HALF_LAP_LIGHTGBM_PIN')
    ranker = load_frozen(repo)
    records, audit = load_archives([archive])
    timing, time_counts = _train_timing(records, engine)
    print(f"Learned the half-lap time target from {time_counts['full_time_races']} races.", flush=True)
    coefficients, finish_counts = _fit_finish(records, ranker, timing)
    output.mkdir(mode=0o700, exist_ok=False)
    code = check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
    fixed = dict(schema='DT_R1_HALF_LAP_HEAD_FIT_V1', feature_names=list(FEATURE_NAMES), time_fit=list(TIME_FIT),
                 finish_fit=list(FINISH_FIT), training_parameters=TREE, rounds=ROUNDS, library=LIBRARY_VERSION,
                 fixed_106_sha256=MODEL_SHA, coefficients=coefficients, archive_sha256=PINNED_SOURCE_SHA256['keirin.db'],
                 archive_dataset_sha256=audit['dataset_sha256'], time_coverage=time_counts, finish_coverage=finish_counts,
                 model_text=timing.model_to_string(), code_commit=code)
    fit_path = output / 'frozen-model.json'
    write_private_json(fit_path, fixed)
    print(f"Fixed the half-lap and winner fits; evaluating without tuning on {EVALUATION}.", flush=True)
    report = _evaluate(records, ranker, timing, coefficients)
    base, prior, candidate = (report['arms'][arm] for arm in ARMS)
    timing_mae = report['timing_mae_seconds']
    passed = (candidate['hits']['tri1'] > max(base['hits']['tri1'], prior['hits']['tri1']) and
              candidate['hits']['ex1'] >= base['hits']['ex1'] and
              candidate['proper']['tri_log_loss'] <= base['proper']['tri_log_loss'] and
              timing_mae['predicted_half_lap'] < timing_mae['past_half_lap'])
    result = dict(schema='DT_R1_HALF_LAP_HEAD_DEVELOPMENT_V1', scope='REUSED_DEVELOPMENT_ARCHIVE',
        preregistration_comment=7263086663, code_commit=code, fixed_106_sha256=MODEL_SHA,
        archive_sha256=fixed['archive_sha256'], archive_dataset_sha256=fixed['archive_dataset_sha256'],
        fit_sha256=sha256(fit_path.read_bytes()).hexdigest(), time_fit=list(TIME_FIT), finish_fit=list(FINISH_FIT),
        evaluate=list(EVALUATION), time_coverage=time_counts, finish_coverage=finish_counts,
        evaluation=report, advance=passed, independent_future_races=0, production_promoted=False)
    write_private_json(output / 'aggregate.json', result)
    return result


if __name__ == '__main__':
    import lightgbm

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = run(args.archive, args.output, lightgbm)
    report = result['evaluation']
    print(json.dumps(dict(coverage=report['coverage'], arms=report['arms'], timing_mae_seconds=report['timing_mae_seconds'],
                          advance=result['advance']), sort_keys=True))
