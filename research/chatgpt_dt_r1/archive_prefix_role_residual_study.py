"""Test archived role form at first and second, holding the third stage fixed."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
from itertools import permutations
from math import fsum, isclose, isfinite
from pathlib import Path
from subprocess import check_output
from time import monotonic

import numpy as np
from scipy.optimize import brentq
from scipy.special import logsumexp, softmax

from .archive_line_order_only_study import build_history, mask_roles
from .archive_order_history_extension import file_sha
from .archive_order_prefix_rule_study import EVALUATION, rules
from .archive_order_role_form_study import JST, PRIOR_STARTS, build_role_form, role_form_features
from .boosted_first_study import week_groups
from .data import PINNED_SOURCE_SHA256, load_archives
from .frozen_followup import blind_target, check
from .history_mix_study import METRICS, PROPER_METRICS, RANK_METRICS, _score, exacta_marginal, paired_difference
from .official_back_residual import BETA_BOUNDS, MIN_CASES, RIDGE
from .order_only_future_candidate import MODEL_SHA, load_frozen
from .pipeline import _result_key, write_private_json
from .policy import digest


FIT = ('2026-03-01', '2026-04-30')
ARMS = ('fixed_106', 'role_free_prefix', 'same_role_prefix')
STAGES = ('first', 'second_given_first')
REFERENCE = 'fixed_exacta_first'
PREREGISTRATION = 7244060730


def build_prefix_tables(joint):
    cars = sorted({car for triple in joint for car in triple})
    check(len(cars) >= 3 and set(permutations(cars, 3)) == joint.keys(), 'PREFIX_ROLE_SUPPORT')
    check(all(isfinite(mass) and mass > 0 for mass in joint.values()) and
          isclose(fsum(joint.values()), 1., rel_tol=0, abs_tol=1e-12), 'PREFIX_ROLE_JOINT_MASS')
    pairs = exacta_marginal(joint)
    by_first = {a: {b: pairs[a, b] for b in cars if b != a} for a in cars}
    return {a: fsum(seconds.values()) for a, seconds in by_first.items()}, by_first


def _choices(masses, values, winner):
    total = fsum(masses.values())
    return (tuple(mass / total for mass in masses.values()), tuple(values[car] for car in masses),
            tuple(masses).index(winner))


def training_examples(tables, values, truth):
    first, seconds = tables
    return _choices(first, values, truth[0]), _choices(seconds[truth[0]], values, truth[1])


def fit_stage(examples):
    check(len(examples) >= MIN_CASES, 'PREFIX_ROLE_TRAINING_SUPPORT')
    batches = defaultdict(list)
    for row in examples:
        batches[len(row[0])].append(row)
    data = []
    for batch in batches.values():
        probabilities, features, labels = zip(*batch)
        features = np.asarray(features, dtype=float)
        chosen = np.arange(len(batch)), np.asarray(labels)
        data.append((np.log(probabilities), features, chosen, features[chosen]))

    def derivative(beta):
        differences = ((softmax(base + beta * features, axis=1) * features).sum(axis=1) - truth
                       for base, features, _, truth in data)
        return fsum(part.sum() for part in differences) / len(examples) + RIDGE * beta

    def loss(beta):
        def terms(base, features, chosen):
            scores = base + beta * features
            return logsumexp(scores, axis=1) - scores[chosen]

        return fsum(terms(base, features, chosen).sum() for base, features, chosen, _ in data) / len(examples)

    low, high = BETA_BOUNDS
    if derivative(0.) == 0:
        coefficient = 0.
    elif derivative(low) >= 0:
        coefficient = low
    elif derivative(high) <= 0:
        coefficient = high
    else:
        coefficient = brentq(derivative, low, high)
    return dict(coefficient=coefficient, base_log_loss=loss(0.), adjusted_log_loss=loss(coefficient),
                training_races=len(examples))


def _adjust(masses, values, coefficient):
    scores = np.log(tuple(masses.values())) + coefficient * np.asarray([values[car] for car in masses])
    return dict(zip(masses, softmax(scores).tolist(), strict=True))


def reweight_prefix(joint, tables, values, coefficients):
    first, seconds = tables
    first_beta, second_beta = coefficients
    if (first_beta == second_beta == 0.) or not any(values.values()):
        return joint
    first_adjusted = _adjust(first, values, first_beta)
    ratios = {}
    for a, base_seconds in seconds.items():
        adjusted_seconds = _adjust(base_seconds, values, second_beta)
        for b, conditional in adjusted_seconds.items():
            ratios[a, b] = first_adjusted[a] * conditional / base_seconds[b]
    return {triple: mass * ratios[triple[:2]] for triple, mass in joint.items()}


def _prediction_days(records, model, window, counts):
    for day, rows, earlier in week_groups(records, *window):
        builder, history = build_history(earlier), build_role_form(earlier, day)
        predicted = []
        for raw in rows:
            counts['registered'] += 1
            base = builder.transform(blind_target(mask_roles(raw)))
            if base['feature_status'] != 'READY':
                counts['input_held'] += 1
                continue
            distribution = model.distribution(base)
            joint = {tuple(ticket['cars']): ticket['probability'] for ticket in distribution['trifectas']}
            free, specific, support = role_form_features(base, history)
            cars = [rider['car'] for rider in base['riders']]
            columns = {name: dict(zip(cars, column.tolist(), strict=True))
                       for name, column in zip(ARMS[1:], (free, specific), strict=True)}
            predicted.append((raw, distribution, joint, build_prefix_tables(joint), columns, support))
        yield day, predicted


def _truth(raw, support, counts):
    truth = _result_key(raw)
    if truth is None:
        counts['result_held'] += 1
    else:
        counts.update(common=1, rider_rows=len(raw['riders']), supported_races=int(support > 0),
                      supported_rider_rows=support)
    return truth


def train(records, model):
    counts = Counter()
    examples = {name: {stage: [] for stage in STAGES} for name in ARMS[1:]}
    for _, predictions in _prediction_days(records, model, FIT, counts):
        for raw, _, _, tables, columns, support in predictions:
            truth = _truth(raw, support, counts)
            if truth is None:
                continue
            for name, column in columns.items():
                for stage, example in zip(STAGES, training_examples(tables, column, truth), strict=True):
                    examples[name][stage].append(example)
    check(counts['registered'] == counts['common'] + counts['result_held'] + counts['input_held'],
          'PREFIX_ROLE_TRAIN_MATCHED_DENOMINATOR')
    return {name: {stage: fit_stage(rows) for stage, rows in stages.items()}
            for name, stages in examples.items()}, dict(counts)


def _conditional_shift(base, adjusted):
    check(base.keys() == adjusted.keys() and isclose(fsum(adjusted.values()), 1., rel_tol=0, abs_tol=1e-12),
          'PREFIX_ROLE_ADJUSTED_SUPPORT')
    before, after = exacta_marginal(base), exacta_marginal(adjusted)
    return max(abs(mass / before[triple[:2]] - adjusted[triple] / after[triple[:2]])
               for triple, mass in base.items())


def evaluate(records, model, coefficients):
    counts, days = Counter(), {}
    hashes = {name: sha256() for name in ARMS}
    paired_hits = {name: Counter() for name in (*ARMS[:-1], REFERENCE)}
    max_third_shift, max_loss_shift, reference_hits = 0., 0., 0
    for day, predictions in _prediction_days(records, model, EVALUATION, counts):
        # Each complete distribution is computed and fingerprinted before accessing the target labels.
        full = []
        for raw, distribution, base, tables, columns, support in predictions:
            joints = {ARMS[0]: base, **{name: reweight_prefix(base, tables, column, coefficients[name])
                                      for name, column in columns.items()}}
            _, ticket, _ = rules(distribution)
            for name, joint in joints.items():
                hashes[name].update(bytes.fromhex(digest([raw['race_id'], sorted(joint.items())])))
                if name != ARMS[0]:
                    max_third_shift = max(max_third_shift, _conditional_shift(base, joint))
            full.append((raw, support, joints, ticket))
        daily = {name: Counter() for name in (*ARMS, REFERENCE)}
        for raw, support, joints, ticket in full:
            truth = _truth(raw, support, counts)
            if truth is None:
                continue
            scores = {name: _score(joint, truth) for name, joint in joints.items()}
            fixed = scores[ARMS[0]]
            exacta_first_hit = int(truth == ticket)
            reference_hits += exacta_first_hit
            scores[REFERENCE] = dict(fixed, tri1=exacta_first_hit)
            for name, score in scores.items():
                daily[name].update(score, n=1)
                if name in ARMS[1:]:
                    shift = (score['tri_log_loss'] - fixed['tri_log_loss']) - (score['ex_log_loss'] - fixed['ex_log_loss'])
                    max_loss_shift = max(max_loss_shift, abs(shift))
            for name, comparison in paired_hits.items():
                for metric in ('tri1', 'ex1'):
                    delta = scores[ARMS[-1]][metric] - scores[name][metric]
                    comparison.update({metric + '_gained': int(delta > 0), metric + '_lost': int(delta < 0)})
        if daily[ARMS[0]]['n']:
            days[day.isoformat()] = daily

    n = counts['common']
    totals = {name: sum((daily[name] for daily in days.values()), Counter()) for name in ARMS}
    check((n, counts['registered'], counts['result_held'], counts['input_held']) == (2244, 2274, 30, 0) and
          all(total['n'] == n for total in totals.values()), 'PREFIX_ROLE_JUNE_DENOMINATOR')
    check((totals[ARMS[0]]['tri1'], totals[ARMS[0]]['ex1'], reference_hits) == (216, 511, 224),
          'PREFIX_ROLE_FIXED_CONTROLS')
    check(max_third_shift < 1e-12 and max_loss_shift < 1e-12, 'PREFIX_ROLE_CONDITIONAL_THIRD_CHANGED')
    metrics = {name: dict(n=n, hits={key: total[key] for key in RANK_METRICS},
                          proper={key: total[key] / n for key in PROPER_METRICS}) for name, total in totals.items()}
    differences = {name: paired_difference(days, ARMS[-1], name, metrics=METRICS) for name in ARMS[:-1]}
    differences[REFERENCE] = paired_difference(days, ARMS[-1], REFERENCE, metrics=('tri1', 'ex1', 'tri_log_loss'))
    return dict(metrics=metrics, support=dict(counts), fixed_exacta_first_tri1=reference_hits,
                forecast_sha256={name: h.hexdigest() for name, h in hashes.items()}, paired_differences=differences,
                paired_one_point_hits={name: dict(values) for name, values in paired_hits.items()},
                max_conditional_third_probability_change=max_third_shift, max_log_loss_chain_error=max_loss_shift)


def continuation_gate(diffs, role_hits, prefix_reference_hits):
    flags = {name: dict(tri1_strictly_better=diffs[name]['tri1']['delta'] > 0,
                        ex1_non_worse=diffs[name]['ex1']['delta'] >= 0,
                        tri_log_loss_non_worse=diffs[name]['tri_log_loss']['delta'] <= 0) for name in ARMS[:-1]}
    flags[REFERENCE] = dict(flags[ARMS[0]], tri1_strictly_better=role_hits > prefix_reference_hits)
    return flags


def run(archive, output):
    started_at, started = datetime.now(JST).isoformat(), monotonic()
    check(archive.name == 'keirin.db', 'PREFIX_ROLE_ARCHIVE_NAME')
    model = load_frozen(Path.cwd())
    records, audit = load_archives((archive,))
    fitted, fit_support = train(records, model)
    freeze = dict(schema='DT_R1_ARCHIVE_PREFIX_ROLE_FREEZE_V1', execution_head=check_output(
        ['git', 'rev-parse', 'HEAD'], text=True).strip(), code_sha256=file_sha(Path(__file__)),
        fitted_at_jst=datetime.now(JST).isoformat(), archive_sha256=PINNED_SOURCE_SHA256[archive.name],
        baseline_model_sha256=MODEL_SHA, dataset_sha256=audit['dataset_sha256'], training_window=FIT,
        evaluation_window=EVALUATION, ridge=RIDGE, coefficient_bounds=BETA_BOUNDS, fitted=fitted,
        prior_starts=PRIOR_STARTS, history_days=7, preregistered_issue_comment=PREREGISTRATION)
    write_private_json(output / 'freeze.json', freeze)
    print('Froze the four role coefficients before evaluating June.', flush=True)
    coefficients = {name: tuple(fitted[name][stage]['coefficient'] for stage in STAGES) for name in ARMS[1:]}
    result = evaluate(records, model, coefficients)
    gate = continuation_gate(result['paired_differences'], result['metrics'][ARMS[-1]]['hits']['tri1'],
                             result['fixed_exacta_first_tri1'])
    passed = all(all(conditions.values()) for conditions in gate.values())
    return dict(schema='DT_R1_ARCHIVE_PREFIX_ROLE_V1', freeze=freeze, freeze_sha256=file_sha(output / 'freeze.json'),
                train_support=fit_support, cohort='RETROSPECTIVE_DEVELOPMENT_REUSED', production_promoted=False,
                history_identity='SQLITE_UNRESOLVED_NAME_TERM_PREFECTURE_HASH', pre_cutoff_authenticated=False,
                archive_history_time_authenticated=False, started_at_jst=started_at,
                finished_at_jst=datetime.now(JST).isoformat(), elapsed_seconds=round(monotonic() - started, 3),
                preregistered_gate=gate, passed=passed,
                disposition='ELIGIBLE_TO_REVIEW_OFFICIAL_RESEARCH' if passed else 'RETAIN_FIXED_106_NO_CONTINUATION',
                **result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('private_output', type=Path)
    args = parser.parse_args()
    report = run(args.archive, args.private_output)
    write_private_json(args.private_output / 'aggregate.json', report)
    print(report['support'], report['preregistered_gate'], flush=True)


if __name__ == '__main__':
    main()
