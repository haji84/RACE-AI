"""Calibrate final-back scenarios for each possible exacta on a fixed development split."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from math import log
from pathlib import Path
from subprocess import check_output

import numpy as np
from scipy.special import softmax

from .back_auxiliary_prospective import MODEL_SHA256, card_features
from .back_finish_transition import RIDGE, _cards, auxiliary_probabilities, fit_transition, transition_features
from .back_phase_study import back_label
from .back_third_transition import TOLERANCE
from .back_third_trial import COEFFICIENT_SHA256
from .data import PINNED_SOURCE_SHA256, load_archives
from .frozen_followup import check
from .history_mix_study import _score, _summary, exacta_marginal, paired_difference
from .model import RankModel
from .order_only_future_candidate import MODEL_SHA, load_frozen
from .pipeline import _result_key, write_private_json


FIT = ('2026-05-01', '2026-05-31')
EVALUATION = ('2026-07-01', '2026-07-31')
ARMS = ('fixed_106', 'unconditional_back', 'conditioned_back')
COLUMNS = tuple(f'{place}_{relation}' for place in ('first', 'second')
                for relation in ('is_back_leader', 'is_back_teammate', 'follows_back_leader'))


def _pair_design(relations, pair_indices):
    first, second = np.asarray(pair_indices).T
    return np.concatenate((relations[:, first, :3], relations[:, second, :3]), axis=-1)


def adjust(joint, cars, relations, prior, third_weights, back_weights):
    """Return both trifecta laws and the B-leader probabilities for every exacta."""
    by_car = {car: index for index, car in enumerate(cars)}
    groups = defaultdict(list)
    for ticket, probability in joint.items():
        groups[ticket[:2]].append((ticket, probability))
    tickets = [[ticket for ticket, _ in group] for group in groups.values()]
    pair_indices = [[by_car[car] for car in pair] for pair in groups]
    third_indices = np.asarray([[by_car[ticket[2]] for ticket in group] for group in tickets])
    masses = np.asarray([[p for _, p in group] for group in groups.values()])
    design = _pair_design(relations, pair_indices)
    posterior = softmax(np.log(prior)[:, None] + design @ back_weights, axis=0)
    third_offsets = relations[:, :, :len(third_weights)] @ third_weights
    conditional = softmax(np.log(masses)[None, :, :] + third_offsets[:, third_indices], axis=-1)
    pair_masses = masses.sum(axis=1)[:, None]
    before = np.einsum('b,bpc->pc', prior, conditional) * pair_masses
    after = np.einsum('bp,bpc->pc', posterior, conditional) * pair_masses
    check(np.isfinite(before).all() and np.isfinite(after).all(), 'BACK_POSTERIOR_PROBABILITY')
    existing, updated = ({ticket: float(p) for group, row in zip(tickets, probabilities, strict=True)
                          for ticket, p in zip(group, row, strict=True)} for probabilities in (before, after))
    return existing, updated, dict(zip(groups, posterior.T, strict=True))


def _training_rows(records, auxiliary):
    examples, coverage = [], Counter()
    for _, cards in _cards(records, FIT):
        for original, row in cards:
            coverage['registered'] += 1
            truth = _result_key(original)
            leader, _ = back_label(original)
            if row['feature_status'] != 'READY' or truth is None or leader is None:
                coverage['held'] += 1
                continue
            cars = {rider['car']: index for index, rider in enumerate(row['riders'])}
            pair = (cars[truth[0]], cars[truth[1]])
            card = card_features(row)
            design = _pair_design(transition_features(row, card), [pair])[:, 0, :]
            examples.append((auxiliary_probabilities(auxiliary, card), design, cars[leader]))
    coverage['with_back_and_top3'] = len(examples)
    check(len(examples) >= 100 and len(examples) + coverage['held'] == coverage['registered'],
          'BACK_POSTERIOR_FIT_DENOMINATOR')
    return examples, dict(coverage)


def _predict(ranker, auxiliary, row, third_weights, back_weights):
    distribution = ranker.distribution(row)
    joint = {tuple(ticket['cars']): ticket['probability'] for ticket in distribution['trifectas']}
    cars = [rider['car'] for rider in row['riders']]
    card = card_features(row)
    prior = auxiliary_probabilities(auxiliary, card)
    unconditional, conditioned, posterior = adjust(joint, cars, transition_features(row, card), prior,
                                                    third_weights, back_weights)
    return dict(zip(ARMS, (joint, unconditional, conditioned), strict=True)), posterior, prior


def _best(joint):
    return min(joint, key=lambda ticket: (-joint[ticket], ticket))


def _evaluate(records, ranker, auxiliary, third_weights, back_weights):
    coverage, days, changes = Counter(), {}, Counter()
    back_scores = {arm: Counter() for arm in ARMS[1:]}
    max_delta = 0.
    for day, cards in _cards(records, EVALUATION):
        coverage['registered'] += len(cards)
        predictions = [(original, row['riders'], _predict(ranker, auxiliary, row, third_weights, back_weights))
                       for original, row in cards if row['feature_status'] == 'READY']
        coverage['input_held'] += len(cards) - len(predictions)
        day_scores = {arm: Counter() for arm in ARMS}
        for original, riders, (laws, posterior, prior) in predictions:
            base_exacta = exacta_marginal(laws['fixed_106'])
            for arm in ARMS[1:]:
                marginal = exacta_marginal(laws[arm])
                max_delta = max(max_delta, max(abs(marginal[pair] - p) for pair, p in base_exacta.items()))
            check(max_delta <= TOLERANCE, 'BACK_POSTERIOR_EXACTA_CHANGED')
            truth = _result_key(original)
            if truth is None:
                coverage['finish_held'] += 1
                continue
            coverage['common'] += 1
            base_scores = _score(laws['fixed_106'], truth)
            exacta_scores = {metric: value for metric, value in base_scores.items() if metric.startswith('ex')}
            for arm in ARMS:
                day_scores[arm].update(base_scores if arm == 'fixed_106' else _score(laws[arm], truth) | exacta_scores)
                day_scores[arm]['n'] += 1
            candidate = _best(laws['conditioned_back'])
            for arm in ARMS[:2]:
                changes[arm] += int(candidate != _best(laws[arm]))

            leader, _ = back_label(original)
            if leader is None:
                coverage['back_held'] += 1
                continue
            coverage['with_back'] += 1
            index = next(i for i, rider in enumerate(riders) if rider['car'] == leader)
            for arm, probabilities in zip(ARMS[1:], (prior, posterior[truth[:2]]), strict=True):
                back_scores[arm].update(log_loss=-log(probabilities[index]),
                    brier=float(1. - 2. * probabilities[index] + probabilities @ probabilities))
        if day_scores['fixed_106']['n']:
            days[day.isoformat()] = day_scores
    count = coverage['with_back']
    check(count > 0 and count + coverage['back_held'] == coverage['common'] and coverage['registered'] ==
          coverage['common'] + coverage['input_held'] + coverage['finish_held'], 'BACK_POSTERIOR_EVALUATION_DENOMINATOR')
    return dict(coverage=dict(coverage), arms=_summary(days), top1_changed=dict(changes),
                max_exacta_mass_difference=max_delta,
                conditional_back_scores={arm: {key: float(value) / count for key, value in scores.items()}
                                         for arm, scores in back_scores.items()},
                paired={arm: paired_difference(days, 'conditioned_back', arm) for arm in ARMS[:2]})


def advances(arms):
    candidate = arms['conditioned_back']
    return all(candidate['hits']['tri1'] > arms[control]['hits']['tri1'] and
               all(candidate['proper'][key] <= arms[control]['proper'][key] for key in ('tri_log_loss', 'tri_brier'))
               for control in ARMS[:2])


def run(archive, auxiliary_weights, third_weights, output):
    repo = Path(__file__).resolve().parents[2]
    check(archive.name == 'keirin.db' and repo not in (output.resolve(), *output.resolve().parents),
          'BACK_POSTERIOR_PRIVATE_OUTPUT_OR_ARCHIVE')
    raw = third_weights.read_bytes()
    check(sha256(raw).hexdigest() == COEFFICIENT_SHA256, 'BACK_POSTERIOR_THIRD_FIT_PIN')
    third = np.asarray(json.loads(raw)['coefficients'])
    auxiliary = RankModel.from_dict(json.loads(auxiliary_weights.read_bytes()))
    check(auxiliary.to_dict()['model_sha256'] == MODEL_SHA256['back_auxiliary'], 'BACK_POSTERIOR_AUXILIARY_PIN')
    ranker = load_frozen(repo)
    records, source = load_archives([archive])
    examples, training = _training_rows(records, auxiliary)
    learned = fit_transition(examples, columns=len(COLUMNS))
    del examples
    learned['input_columns'] = list(COLUMNS)
    pins = dict(code_commit=check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip(),
                archive_sha256=PINNED_SOURCE_SHA256['keirin.db'], archive_dataset_sha256=source['dataset_sha256'],
                fixed_106_sha256=MODEL_SHA, auxiliary_sha256=MODEL_SHA256['back_auxiliary'],
                third_coefficient_sha256=COEFFICIENT_SHA256)
    output.mkdir(mode=0o700, exist_ok=False)
    path = write_private_json(output / 'posterior-coefficients.json', dict(
        schema='DT_R1_BACK_EXACTA_CONDITIONAL_FIT_V1', **pins, fit=list(FIT), training=training, ridge=RIDGE, **learned))
    print(f"Frozen final-back calibration on {training['with_back_and_top3']} archived races.", flush=True)
    evaluation = _evaluate(records, ranker, auxiliary, third, np.asarray(learned['coefficients']))
    report = dict(schema='DT_R1_BACK_EXACTA_CONDITIONAL_DEVELOPMENT_V1', **pins,
        scope='REUSED_DEVELOPMENT_ARCHIVE', coefficient_sha256=sha256(path.read_bytes()).hexdigest(), fit=list(FIT),
        evaluate=list(EVALUATION), training=training, evaluation=evaluation, preregistration_comment=7263956122,
        advance=advances(evaluation['arms']), independent_future_races=0, production_promoted=False)
    write_private_json(output / 'aggregate.json', report)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--auxiliary-weights', type=Path, required=True)
    parser.add_argument('--third-weights', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = run(args.archive, args.auxiliary_weights, args.third_weights, args.output)
    print(json.dumps(report, sort_keys=True))
