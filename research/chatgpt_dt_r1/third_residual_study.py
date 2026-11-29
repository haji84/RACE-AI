"""Evaluate one third-place correction while keeping the ordered exacta law frozen."""
import argparse
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import subprocess
from time import monotonic
from typing import NamedTuple

import numpy as np

from research.chatgpt_dt_r1 import boosted_first_study as base
from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256, SOURCE_COMMIT, load_archives
from research.chatgpt_dt_r1.features import retired_timing_feature
from research.chatgpt_dt_r1.frozen_followup import OLD_DATASET, ROOT, check
from research.chatgpt_dt_r1.historical_replay import digest_file
from research.chatgpt_dt_r1.history_mix_study import paired_difference
from research.chatgpt_dt_r1.model import PAIR_NAMES
from research.chatgpt_dt_r1.pipeline import write_private_json
from research.chatgpt_dt_r1.policy import digest
from scripts.keirin_dt_r1_future_shadow import MODEL_FILE_SHA, MODEL_SHA, load_frozen


ARM = 'third_residual'
EXACTA_TOLERANCE = 1e-12
EXACTA_METRICS = ('ex1', 'ex2', 'ex_log_loss', 'ex_brier')


class ThirdGroup(NamedTuple):
    pair: tuple[int, int]
    thirds: tuple[int, ...]
    offsets: np.ndarray
    features: np.ndarray


def _third_groups(frozen, row, keep, *, observed_pair=None):
    cars, utilities, pairs = frozen._prepared(row)
    if observed_pair is None:
        positions = [(first, second) for first in range(len(cars))
                     for second in range(len(cars)) if first != second]
    else:
        check(len(set(observed_pair)) == 2 and set(observed_pair) <= set(cars), 'OBSERVED_PAIR_OUTSIDE_ROSTER')
        positions = [tuple(cars.index(car) for car in observed_pair)]
    retained = row['features'][:, keep]
    choices = {}
    groups = []
    for first, second in positions:
        mask = (1 << first) | (1 << second)
        if mask not in choices:
            remaining, probability = frozen._choice(utilities, pairs, mask)
            choices[mask] = remaining, np.log(probability)
        remaining, offsets = choices[mask]
        features = np.column_stack((retained[remaining], pairs[remaining, first],
                                    pairs[remaining, second])).astype(np.float32)
        groups.append(ThirdGroup((cars[first], cars[second]), tuple(cars[i] for i in remaining), offsets, features))
    return groups


def _correct_joint(joint, groups, corrections):
    sizes = [len(group.thirds) for group in groups]
    check(corrections.shape == (sum(sizes),) and np.isfinite(corrections).all(), 'FINITE_THIRD_RESIDUAL')
    aligned = np.split(corrections, np.cumsum(sizes)[:-1])
    frozen_exactas = base.marginal(joint, count=2)
    corrected = {}
    for group, values in zip(groups, aligned, strict=True):
        probabilities = base.softmax(group.offsets + values, 1.)
        corrected.update({(*group.pair, car): float(frozen_exactas[group.pair] * probability)
                          for car, probability in zip(group.thirds, probabilities, strict=True)})
    check(corrected.keys() == joint.keys(), 'FROZEN_THIRD_SUPPORT')
    exactas = base.marginal(corrected, count=2)
    error = max(abs(exactas[pair] - mass) for pair, mass in frozen_exactas.items())
    check(error <= EXACTA_TOLERANCE, 'FROZEN_EXACTA_MASS_CHANGED')
    return corrected, error


def _fit(records, frozen, venues, at, keep, names):
    import lightgbm
    from research.chatgpt_dt_r1.winner_residual_study import ROUNDS, TREE, _frames, _group_objective

    features, offsets, sizes, labels = [], [], [], []
    for _, rows, truths in _frames(records, 'fit', frozen, venues, at):
        for row, truth in zip(rows, truths, strict=True):
            group, = _third_groups(frozen, row, keep, observed_pair=truth[:2])
            target = np.zeros(len(group.thirds), dtype=np.float32)
            target[group.thirds.index(truth[2])] = 1.
            features.append(group.features)
            offsets.append(group.offsets)
            sizes.append(len(target))
            labels.append(target)
    check(len(sizes) == 6857, 'FIT_COMMON_DENOMINATOR')
    offsets, labels = np.concatenate(offsets), np.concatenate(labels)
    starts = np.r_[0, np.cumsum(sizes)[:-1]]
    check(np.all(np.add.reduceat(labels, starts) == 1.) and
          np.allclose(np.add.reduceat(np.exp(offsets), starts), 1.), 'RACE_THIRD_BINDING')

    def objective(scores, dataset):
        return _group_objective(scores, dataset.get_label(), offsets, starts, sizes)

    train = lightgbm.Dataset(np.concatenate(features), label=labels, feature_name=names)
    fitted = lightgbm.train(dict(TREE, objective=objective), train, num_boost_round=ROUNDS)
    check(fitted.current_iteration() == ROUNDS, 'FIXED_TREE_BUDGET')
    return fitted, len(sizes), len(labels)


def _evaluate(records, period, frozen, venues, at, booster, keep):
    from research.chatgpt_dt_r1.winner_residual_study import TREE, _frames

    days = {}
    max_exacta_error, max_score_error = 0., 0.
    for day, rows, truths in _frames(records, period, frozen, venues, at):
        groups = [_third_groups(frozen, row, keep) for row in rows]
        sizes = [sum(len(group.thirds) for group in race) for race in groups]
        scores = booster.predict(np.concatenate([group.features for race in groups for group in race]),
                                 raw_score=True, num_threads=TREE['num_threads'])
        check(scores.shape == (sum(sizes),) and np.isfinite(scores).all(), 'FINITE_THIRD_BATCH')
        aligned = np.split(scores, np.cumsum(sizes)[:-1])
        counts = {arm: Counter(n=len(rows)) for arm in ('frozen', ARM)}
        for row, truth, race, correction in zip(rows, truths, groups, aligned, strict=True):
            joint = base._joint(frozen, row)
            adjusted, error = _correct_joint(joint, race, correction)
            baseline = dict(zip(base.METRICS, base._score(joint, truth), strict=True))
            candidate = dict(zip(base.METRICS, base._score(adjusted, truth), strict=True))
            score_error = max(abs(candidate[key] - baseline[key]) for key in EXACTA_METRICS)
            check(score_error <= EXACTA_TOLERANCE, 'FROZEN_EXACTA_SCORE_CHANGED')
            max_exacta_error = max(max_exacta_error, error)
            max_score_error = max(max_score_error, score_error)
            counts['frozen'].update(baseline)
            counts[ARM].update(candidate)
        days[day] = counts
    totals = {arm: sum((row[arm] for row in days.values()), Counter()) for arm in ('frozen', ARM)}
    expected = 2244 if period == 'june' else base.EXPECTED_JULY
    check(all(t['n'] == expected for t in totals.values()), 'HELD_PERIOD_COMMON_DENOMINATOR')
    report = {arm: dict(n=expected, hits={key: int(counts[key]) for key in base.HITS},
        proper={key: float(counts[key] / expected) for key in base.PROPER}) for arm, counts in totals.items()}
    differences = paired_difference(days, ARM, 'frozen', metrics=base.METRICS)
    passing = (differences['tri1']['delta'] > 0 and differences['tri_log_loss']['delta'] <= 0 and
               differences['tri_brier']['delta'] <= 0)
    return dict(metrics=report, differences=differences, gate_passed=passing,
                max_exacta_probability_error=max_exacta_error, max_exacta_score_error=max_score_error)


def run(paths, private):
    import lightgbm
    from research.chatgpt_dt_r1.winner_residual_study import PERIODS, ROUNDS, TREE

    started = monotonic()
    at = datetime.now(timezone.utc).isoformat()
    spec = dict(periods=PERIODS, history_days=7, rounds=ROUNDS, lightgbm_version=base.LGB_VERSION,
        tree={**TREE, 'objective': 'grouped third log loss with frozen conditional logit offset and diagonal Hessian'},
        correction_strength=1., candidate_budget=1, frozen_factor='ordered exacta joint law',
        third_features=['443 non-retired rider features', *[f'{p} predecessor {name}'
                         for p in ('first', 'second') for name in PAIR_NAMES]],
        exacta_absolute_tolerance=EXACTA_TOLERANCE, official_registration_authentication=False,
        pre_cutoff_time_verified=False, august_onward_used=False,
        gate='both months strictly improve trifecta top1 and do not worsen trifecta Log Loss or Brier')
    code_sha = digest_file(Path(__file__))
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    write_private_json(private / 'contract.json', dict(spec=spec, spec_sha256=digest(spec), code_sha256=code_sha,
                                                       base_commit=revision, started_at=at))
    check(lightgbm.__version__ == base.LGB_VERSION, 'LIGHTGBM_VERSION_PIN')
    records, audit = load_archives(paths)
    check({path.name for path in paths} == PINNED_SOURCE_SHA256.keys() and
          audit['dataset_sha256'] == OLD_DATASET, 'PINNED_ARCHIVE_MISMATCH')
    july_end = PERIODS['july'][1]
    records = [record for record in records if record['day'] <= july_end]
    frozen, venues = load_frozen(ROOT.parents[1])
    check(frozen is not None, 'FROZEN_MODEL_UNAVAILABLE')
    keep = [index for index, name in enumerate(frozen.feature_names) if not retired_timing_feature(name)]
    names = [frozen.feature_names[index] for index in keep]
    names.extend(f'selected_{p}_pair_{name}' for p in ('first', 'second') for name in PAIR_NAMES)
    check(len(keep) == 443 and len(set(names)) == len(names) == 455, 'THIRD_FEATURE_CONTRACT')
    fitted, races, third_rows = _fit(records, frozen, venues, at, keep, names)
    weights = fitted.model_to_string()
    weights_sha = digest(weights)
    write_private_json(private / 'candidate.private.json', dict(weights=weights, sha256=weights_sha))
    print('FIXED_THIRD_RESIDUAL_TRAINED', races, third_rows, flush=True)
    june = _evaluate(records, 'june', frozen, venues, at, fitted, keep)
    july = _evaluate(records, 'july', frozen, venues, at, fitted, keep)
    check(july['metrics']['frozen']['hits']['tri1'] == 252 and july['metrics']['frozen']['hits']['ex1'] == 522,
          'FROZEN_BASELINE_REPLAY')
    used = {name: int(count) for name, count in zip(names, fitted.feature_importance(), strict=True) if count}
    return dict(schema='DT_R1_THIRD_RESIDUAL_STUDY_V1', specification=spec, specification_sha256=digest(spec),
        scope='RETROSPECTIVE_DEVELOPMENTAL', code_sha256=code_sha, base_commit=revision, started_at=at,
        archive=dict(commit=SOURCE_COMMIT, files=PINNED_SOURCE_SHA256, dataset_sha256=OLD_DATASET),
        model_sha256=MODEL_SHA, model_file_sha256=MODEL_FILE_SHA, learned_weights_sha256=weights_sha,
        feature_candidates=len(names), split_features=used, training=dict(races=races, third_rows=third_rows),
        selected_for_independent_validation=june['gate_passed'] and july['gate_passed'], june=june, july=july,
        elapsed_seconds=round(monotonic() - started, 3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('private', type=Path)
    parser.add_argument('archives', type=Path, nargs=2)
    args = parser.parse_args()
    output = args.private.resolve()
    check(output.is_dir() and not any(output.iterdir()) and not output.stat().st_mode & 0o077 and
          not any((path / '.git').exists() for path in (output, *output.parents)), 'PRIVATE_WORKSPACE_REQUIRED')
    write_private_json(output / 'aggregate.json', run(args.archives, output))


if __name__ == '__main__':
    main()
