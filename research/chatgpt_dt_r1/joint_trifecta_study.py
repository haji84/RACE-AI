"""Fit joint trifecta interactions and a hard-negative top-one objective."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
from subprocess import check_output

import numpy as np
from scipy.optimize import minimize
from scipy.special import expit, logsumexp, softmax

from .back_finish_transition import _cards
from .data import PINNED_SOURCE_SHA256, load_archives
from .frozen_followup import check
from .history_mix_study import PROPER_METRICS, RANK_METRICS, _score, paired_difference
from .order_only_future_candidate import MODEL_SHA, load_frozen
from .pipeline import _result_key, write_private_json


FIT = ('2026-02-01', '2026-04-30')
EVALUATE = ('2026-05-01', '2026-05-31')
RIDGE, TOP_WEIGHT, NEGATIVES, COEFFICIENT_BOUND = .05, .5, 3, 2.
PAIRS = ((0, 1), (0, 2), (1, 2))
COLUMNS = tuple(f'{left + 1}_{right + 1}_{relation}' for left, right in PAIRS
                for relation in ('same_line', 'immediately_follows', 'immediately_leads'))
ARMS = ('fixed_106', 'joint_likelihood', 'joint_top_one')


def joint_features(tickets, line_groups):
    if not line_groups:
        return np.zeros((len(tickets), len(COLUMNS)))
    positions = {car: (line, offset) for line, group in enumerate(line_groups)
                 for offset, car in enumerate(group)}
    check(len(positions) == sum(map(len, line_groups)) and
          positions.keys() == {car for ticket in tickets for car in ticket}, 'JOINT_LINE_PARTITION')
    entries = np.asarray([[positions[car] for car in ticket] for ticket in tickets])
    columns = []
    for left, right in PAIRS:
        same_line = entries[:, left, 0] == entries[:, right, 0]
        distance = entries[:, right, 1] - entries[:, left, 1]
        columns.extend((same_line, same_line & (distance == 1), same_line & (distance == -1)))
    return np.asarray(columns, dtype=float).T


def correct_joint(base, features, coefficients):
    if not np.any(features) or not np.any(coefficients):
        return dict(base)
    probability = softmax(np.log(list(base.values())) + features @ coefficients)
    return dict(zip(base, probability.tolist(), strict=True))


def fit_joint(examples, *, top_weight):
    check(examples and top_weight in (0., TOP_WEIGHT), 'JOINT_TRAINING_OBJECTIVE')
    buckets = defaultdict(list)
    for probabilities, features, target in examples:
        buckets[len(probabilities)].append((probabilities, features, target))

    prepared = []
    for batch in buckets.values():
        probabilities, features, targets = zip(*batch)
        p, x = np.asarray(probabilities), np.asarray(features)
        selected = (np.arange(len(batch)), np.asarray(targets))
        observed = x[selected]
        negatives = differences = None
        if top_weight:
            alternatives = p.copy()
            alternatives[selected] = -1.
            hardest = np.argsort(-alternatives, kind='stable', axis=1)[:, :NEGATIVES]
            negatives = (selected[0][:, None], hardest)
            differences = x[negatives] - observed[:, None, :]
        prepared.append((np.log(p), x, selected, observed.sum(axis=0), negatives, differences))

    def unregularized(coefficients):
        total_loss, gradient = 0., np.zeros(len(COLUMNS))
        for log_base, features, selected, observed, negatives, differences in prepared:
            logits = log_base + features @ coefficients
            normalizer = logsumexp(logits, axis=1)
            truth = logits[selected]
            total_loss += np.sum(normalizer - truth)
            normalized = np.exp(logits - normalizer[:, None])
            gradient += np.einsum('ij,ijk->k', normalized, features) - observed
            if negatives is not None:
                margins = logits[negatives] - truth[:, None]
                scale = top_weight / NEGATIVES
                total_loss += scale * np.logaddexp(0., margins).sum()
                gradient += scale * np.einsum('ij,ijk->k', expit(margins), differences)
        return float(total_loss / len(examples)), gradient / len(examples)

    def objective(coefficients):
        loss, gradient = unregularized(coefficients)
        return loss + RIDGE * float(coefficients @ coefficients) / 2, gradient + RIDGE * coefficients

    start = np.zeros(len(COLUMNS))
    fit = minimize(objective, start, jac=True, method='L-BFGS-B',
                   bounds=[(-COEFFICIENT_BOUND, COEFFICIENT_BOUND)] * len(COLUMNS),
                   options={'gtol': 1e-8, 'maxiter': 100})
    check(fit.success and np.isfinite(fit.x).all(), 'JOINT_OPTIMIZER')
    return dict(coefficients=fit.x.tolist(), top_weight=top_weight, iterations=int(fit.nit),
                baseline_loss=unregularized(start)[0], fitted_loss=unregularized(fit.x)[0])


def _inputs(model, row):
    distribution = model.distribution(row)
    base = dict(sorted((tuple(ticket['cars']), ticket['probability']) for ticket in distribution['trifectas']))
    features = joint_features(base, row['line_groups'] if row['lines_known'] else [])
    return base, features


def _training(model, records):
    examples, coverage = [], Counter()
    for _, cards in _cards(records, FIT):
        coverage['registered'] += len(cards)
        for original, row in cards:
            truth = _result_key(original)
            if truth is None or row['feature_status'] != 'READY':
                coverage['held'] += 1
                continue
            base, features = _inputs(model, row)
            examples.append((np.asarray(list(base.values())), features, list(base).index(truth)))
            coverage['known_lines'] += int(row['lines_known'])
    coverage['common'] = len(examples)
    check(coverage['common'] >= 100 and coverage['common'] + coverage['held'] == coverage['registered'],
          'JOINT_TRAINING_DENOMINATOR')
    return examples, dict(coverage)


def _evaluate(model, records, candidates):
    days, coverage = {}, Counter()
    for day, cards in _cards(records, EVALUATE):
        coverage['registered'] += len(cards)
        daily = {arm: Counter() for arm in ARMS}
        forecasts = []
        for original, row in cards:
            if row['feature_status'] != 'READY':
                coverage['held'] += 1
                continue
            base, features = _inputs(model, row)
            forecasts.append((original, row['lines_known'], dict(fixed_106=base, **{
                arm: correct_joint(base, features, coefficients) for arm, coefficients in candidates.items()})))
        for original, has_lines, laws in forecasts:
            truth = _result_key(original)
            if truth is None:
                coverage['held'] += 1
                continue
            coverage['common'] += 1
            coverage['known_lines'] += int(has_lines)
            for arm, law in laws.items():
                daily[arm].update(_score(law, truth))
                ordered = sorted(law, key=lambda ticket: (-law[ticket], ticket))
                daily[arm].update(n=1, tri9=int(truth in ordered[:9]), tri12=int(truth in ordered[:12]))
        if daily['fixed_106']['n']:
            days[day] = daily
    common = coverage['common']
    check(common > 0 and common + coverage['held'] == coverage['registered'], 'JOINT_EVALUATION_DENOMINATOR')
    totals = {arm: sum((row[arm] for row in days.values()), Counter()) for arm in ARMS}
    arms = {arm: dict(hits={metric: total[metric] for metric in (*RANK_METRICS, 'tri9', 'tri12')},
                      proper={metric: total[metric] / common for metric in PROPER_METRICS})
            for arm, total in totals.items()}
    comparisons = {f'{left}_minus_{right}': paired_difference(days, left, right)
                   for left, right in ((ARMS[1], ARMS[0]), (ARMS[2], ARMS[0]), (ARMS[2], ARMS[1]))}
    return dict(coverage=dict(coverage), arms=arms, paired=comparisons)


def run(archive, output, *, resume_fit_sha=None):
    repo = Path(__file__).resolve().parents[2]
    check(archive.name == 'keirin.db', 'JOINT_REGISTERED_ARCHIVE_REQUIRED')
    check(repo not in output.resolve().parents and output.resolve() != repo, 'JOINT_OUTPUT_OUTSIDE_REPOSITORY')
    code = check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
    model = load_frozen(repo)
    records, source = load_archives([archive])
    weights = output / 'frozen-coefficients.json'
    fixed_spec = dict(schema='DT_R1_JOINT_TRIFECTA_FIT_V1', fixed_106_sha256=MODEL_SHA,
                      archive_sha256=PINNED_SOURCE_SHA256['keirin.db'], training_dates=list(FIT),
                      input_columns=list(COLUMNS), ridge=RIDGE, hard_negatives=NEGATIVES,
                      coefficient_bound=COEFFICIENT_BOUND)
    if resume_fit_sha is None:
        examples, training = _training(model, records)
        fits = {arm: fit_joint(examples, top_weight=weight)
                for arm, weight in zip(ARMS[1:], (0., TOP_WEIGHT), strict=True)}
        del examples
        fixed = dict(fixed_spec, code_commit=code, training=training, arms=fits)
        output.mkdir(mode=0o700, exist_ok=False)
        write_private_json(weights, fixed)
        print(f"Froze the joint trifecta coefficients for {training['common']} races.", flush=True)
    else:
        check(weights.is_file() and not weights.is_symlink() and not (output / 'aggregate.json').exists(),
              'JOINT_RESUME_REQUIRES_UNSCORED_FIT')
        raw = weights.read_bytes()
        check(sha256(raw).hexdigest() == resume_fit_sha, 'JOINT_RESUME_FIT_SHA')
        fixed = json.loads(raw)
        check(all(fixed.get(key) == value for key, value in fixed_spec.items()), 'JOINT_RESUME_FIT_SPEC')
        fits, training = fixed['arms'], fixed['training']
        check(fits.keys() == set(ARMS[1:]) and all(
            entry['top_weight'] == weight and len(entry['coefficients']) == len(COLUMNS) and
            all(-COEFFICIENT_BOUND <= value <= COEFFICIENT_BOUND for value in entry['coefficients'])
            for entry, weight in zip((fits[arm] for arm in ARMS[1:]), (0., TOP_WEIGHT), strict=True)),
            'JOINT_RESUME_COEFFICIENTS')
    evaluation = _evaluate(model, records, {arm: fit['coefficients'] for arm, fit in fits.items()})
    baseline, likelihood, candidate = (evaluation['arms'][arm] for arm in ARMS)
    advance = (candidate['hits']['tri1'] > max(baseline['hits']['tri1'], likelihood['hits']['tri1']) and
               candidate['hits']['ex1'] >= baseline['hits']['ex1'] and
               candidate['proper']['tri_log_loss'] <= baseline['proper']['tri_log_loss'])
    report = dict(schema='DT_R1_JOINT_TRIFECTA_DEVELOPMENT_V1', scope='REUSED_DEVELOPMENT_ARCHIVE',
                  code_commit=code, fit_code_commit=fixed['code_commit'], fixed_106_sha256=MODEL_SHA,
                  fit_sha256=sha256(weights.read_bytes()).hexdigest(), input_columns=list(COLUMNS),
                  archive_sha256=PINNED_SOURCE_SHA256['keirin.db'], archive_dataset_sha256=source['dataset_sha256'],
                  training_dates=list(FIT), evaluation_dates=list(EVALUATE), training=training,
                  evaluation=evaluation, advance=advance, independent_future_races=0, production_promoted=False)
    write_private_json(output / 'aggregate.json', report)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--resume-fit-sha', help='Score the already-frozen coefficient file in the output directory')
    args = parser.parse_args()
    report = run(args.archive, args.output, resume_fit_sha=args.resume_fit_sha)
    print(json.dumps({key: report[key] for key in ('training', 'evaluation', 'advance')}, sort_keys=True))
