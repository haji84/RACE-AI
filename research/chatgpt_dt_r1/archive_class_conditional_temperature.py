"""Evaluate three pooled conditional temperatures on the frozen 106-feature DT-R1."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import permutations
from math import fsum, isfinite
from pathlib import Path
from time import monotonic

import numpy as np
from scipy.optimize import brentq
from scipy.special import softmax

from .archive_line_order_only_study import build_history, mask_roles
from .archive_order_history_extension import file_sha
from .archive_order_third_temperature import BOUNDS
from .boosted_first_study import week_groups
from .data import PINNED_SOURCE_SHA256, load_archives
from .frozen_followup import blind_target, check
from .history_mix_study import PROPER_METRICS, RANK_METRICS, _score, paired_difference
from .order_only_future_candidate import MODEL_SHA, load_frozen
from .pipeline import _result_key, write_private_json


FIT = ('2026-02-01', '2026-04-30')
EVAL = (('2026-05-01', '2026-05-31'), ('2026-06-01', '2026-06-30'))
EVAL_COHORTS = ((2312, 2292, 20), (2274, 2244, 30))
CLASSES = ('S', 'A12', 'A3', 'L1')
ARMS = ('fixed_106', 'common', 'class_pooled')
STAGES = ('first', 'second_given_first', 'third_given_first_second')
POOL_WEIGHT = 200
GATE_TOLERANCE = 1e-12
GATE_METRICS = ('tri1', 'ex1', 'tri_log_loss', 'tri_brier')


@dataclass(frozen=True)
class ConditionalRace:
    tickets: tuple
    logs: tuple

    @classmethod
    def from_joint(cls, joint):
        cars = sorted({car for ticket in joint for car in ticket})
        count = len(cars)
        tickets = tuple(permutations(cars, 3))
        check(count >= 3 and joint.keys() == set(tickets), 'CLASS_TEMP_JOINT_SUPPORT')
        check(all(isfinite(p) and p > 0 for p in joint.values())
              and abs(fsum(joint.values()) - 1.) <= 1e-12, 'CLASS_TEMP_JOINT_MASS')
        third = np.asarray([joint[ticket] for ticket in tickets]).reshape(count, count - 1, count - 2)
        second = np.sum(third, axis=2)
        first = np.sum(second, axis=1)
        logs = (np.log(first), np.log(second / first[:, None]), np.log(third / second[:, :, None]))
        return cls(tickets, logs)

    def observed(self, truth):
        first, second, third = self.logs
        prefix, k = divmod(self.tickets.index(truth), third.shape[2])
        i, j = divmod(prefix, second.shape[1])
        return (first, i), (second[i], j), (third[i, j], k)

    def adjusted_exactas(self, temperatures):
        first, second, _ = self.logs
        return softmax(temperatures[0] * first)[:, None] * softmax(temperatures[1] * second, axis=1)

    def adjust(self, temperatures):
        check(len(temperatures) == 3 and all(BOUNDS[0] <= t <= BOUNDS[1] for t in temperatures),
              'CLASS_TEMP_TEMPERATURES')
        exactas = self.adjusted_exactas(temperatures)
        joint = exactas[:, :, None] * softmax(temperatures[2] * self.logs[2], axis=2)
        check(abs(float(joint.sum()) - 1.) <= 1e-12 and
              np.allclose(joint.sum(axis=2), exactas, rtol=0., atol=1e-13), 'CLASS_TEMP_ADJUSTED_MASS')
        return dict(zip(self.tickets, joint.ravel().tolist(), strict=True))


def _fit_stage(examples, *, center=None):
    """Minimize sum NLL plus (200/2) * (t - center)^2 when partially pooled."""
    grouped = defaultdict(list)
    for logs, chosen in examples:
        grouped[len(logs)].append((logs, chosen))
    matrices = []
    for group in grouped.values():
        rows, chosen = zip(*group, strict=True)
        values = np.stack(rows)
        matrices.append((values, values[np.arange(len(values)), chosen]))

    def derivative(t):
        loss_slope = fsum(float(((softmax(t * values, axis=1) * values).sum(axis=1) - chosen).sum())
                           for values, chosen in matrices)
        return loss_slope if center is None else loss_slope + POOL_WEIGHT * (t - center)

    low, high = BOUNDS
    if derivative(low) >= 0:
        return low
    if derivative(high) <= 0:
        return high
    return float(brentq(derivative, low, high, xtol=1e-12))


def fit_temperatures(examples):
    check(bool(examples), 'CLASS_TEMP_NO_TRAINING')
    grouped = defaultdict(list)
    for grade, stages in examples:
        if grade in CLASSES:
            grouped[grade].append(stages)
    common = tuple(_fit_stage(stage) for stage in zip(*(stages for _, stages in examples), strict=True))
    by_class = {grade: tuple(_fit_stage(stage, center=center)
                             for stage, center in zip(zip(*rows, strict=True), common, strict=True))
                for grade, rows in sorted(grouped.items())}
    return common, by_class


def class_temperatures(grade, common, by_class):
    return by_class.get(grade, common)


def _prediction_days(records, model, period, coverage):
    for day, rows, prior in week_groups(records, *period):
        builder = build_history(prior)
        predicted = []
        for row in rows:
            coverage['registered'] += 1
            card = builder.transform(blind_target(mask_roles(row)))
            if card['feature_status'] != 'READY':
                coverage['input_held'] += 1
                continue
            joint = {tuple(ticket['cars']): ticket['probability']
                     for ticket in model.distribution(card)['trifectas']}
            grade = card.get('race_class')
            predicted.append((row, grade if grade in CLASSES else 'UNKNOWN', joint,
                              ConditionalRace.from_joint(joint)))
        yield day, predicted


def _coverage(counts):
    report = {key: counts[key] for key in ('registered', 'common', 'input_held', 'result_held')}
    check(report['registered'] == report['common'] + report['input_held'] + report['result_held']
          and report['common'] > 0, 'CLASS_TEMP_COHORT')
    return report


def train(records, model):
    counts, classes = Counter(), Counter()
    examples = []
    for _, predictions in _prediction_days(records, model, FIT, counts):
        for row, grade, _, race in predictions:
            truth = _result_key(row)
            if truth is None:
                counts['result_held'] += 1
                continue
            counts['common'] += 1
            classes[grade] += 1
            examples.append((grade, race.observed(truth)))
    common, by_class = fit_temperatures(examples)
    return common, by_class, dict(coverage=_coverage(counts), race_classes=dict(classes),
                                 inverse_temperatures_common=dict(zip(STAGES, common, strict=True)),
                                 inverse_temperatures_by_class={grade: dict(zip(STAGES, fit, strict=True))
                                                                for grade, fit in by_class.items()})


def _scores(totals, n):
    check(n > 0 and all(total['n'] == n for total in totals.values()), 'CLASS_TEMP_COEVAL_COUNT')
    return {name: {**{key: total[key] for key in RANK_METRICS},
                   **{key: total[key] / n for key in PROPER_METRICS}} for name, total in totals.items()}


def evaluate(records, model, period, common, by_class):
    counts, classes = Counter(), Counter()
    days = {}
    class_totals = defaultdict(lambda: {name: Counter() for name in ARMS})
    for day, predictions in _prediction_days(records, model, period, counts):
        # Freeze all arm predictions for this day before reading its target outcomes.
        arms = [(row, grade, (base, race.adjust(common),
                             race.adjust(class_temperatures(grade, common, by_class))))
                for row, grade, base, race in predictions]
        daily = {name: Counter() for name in ARMS}
        for row, grade, joints in arms:
            truth = _result_key(row)
            if truth is None:
                counts['result_held'] += 1
                continue
            counts['common'] += 1
            classes[grade] += 1
            for name, joint in zip(ARMS, joints, strict=True):
                score = _score(joint, truth)
                daily[name].update(score, n=1)
                class_totals[grade][name].update(score, n=1)
        if daily[ARMS[0]]['n']:
            days[day.isoformat()] = daily
    coverage = _coverage(counts)
    totals = {name: sum((day[name] for day in days.values()), Counter()) for name in ARMS}
    return dict(window=period, coverage=coverage, race_classes=dict(classes),
                common_fallback_races=sum(count for grade, count in classes.items() if grade not in by_class),
                scores=_scores(totals, coverage['common']),
                class_scores={grade: _scores(group, classes[grade]) for grade, group in sorted(class_totals.items())},
                paired_vs_controls={arm: paired_difference(days, 'class_pooled', arm, metrics=GATE_METRICS)
                                    for arm in ARMS[:-1]})


def continuation_gate(monthly):
    check(monthly.keys() == {period[0][:7] for period in EVAL}, 'CLASS_TEMP_GATE_WINDOWS')
    checks = {
        month: {arm: dict(
            tri1=scores['class_pooled']['tri1'] > scores[arm]['tri1'],
            ex1=scores['class_pooled']['ex1'] >= scores[arm]['ex1'],
            **{metric: scores['class_pooled'][metric] <= scores[arm][metric] + GATE_TOLERANCE
               for metric in GATE_METRICS[2:]}) for arm in ARMS[:-1]}
        for month, scores in monthly.items()
    }
    passed = all(all(flags.values()) for month in checks.values() for flags in month.values())
    return dict(passed=passed, by_month=checks, next_step='FUTURE_REVIEW' if passed else 'STOP_HYPOTHESIS')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    started = monotonic()
    check(args.archive.name == 'keirin.db', 'CLASS_TEMP_ARCHIVE_NAME')
    records, audit = load_archives((args.archive,))
    model = load_frozen(Path.cwd())
    common, by_class, fit = train(records, model)
    evaluated = {}
    for period, (registered, common_count, result_held) in zip(EVAL, EVAL_COHORTS, strict=True):
        result = evaluate(records, model, period, common, by_class)
        check(result['coverage'] == dict(registered=registered, common=common_count, input_held=0,
                                        result_held=result_held), 'CLASS_TEMP_FROZEN_EVAL_POPULATION')
        evaluated[period[0][:7]] = result
    gate = continuation_gate({month: result['scores'] for month, result in evaluated.items()})
    report = dict(schema='DT_R1_FIXED_106_CLASS_CONDITIONAL_TEMPERATURE_V1',
        code_sha256=file_sha(Path(__file__)), source_archive_sha256=PINNED_SOURCE_SHA256['keirin.db'],
        dataset_sha256=audit['dataset_sha256'], fixed_model_sha256=MODEL_SHA, training_window=FIT,
        fit_bounds=BOUNDS, class_source_field='race_class', class_categories=CLASSES,
        class_pool_weight=POOL_WEIGHT, class_pool_objective='sum_conditional_nll + (200/2) * (t - t_global)^2',
        common_objective='sum_conditional_nll', stages=STAGES, proper_score_gate_tolerance=GATE_TOLERANCE,
        history_days=7, fit=fit, evaluation=evaluated, gate=gate,
        evaluation_scope='DEVELOPMENT_REUSED_NOT_FINAL_HOLDOUT', production_promoted=False,
        elapsed_seconds=round(monotonic() - started, 3))
    write_private_json(args.output, report)
    print({month: result['coverage']['common'] for month, result in evaluated.items()}, gate['next_step'])


if __name__ == '__main__':
    main()
