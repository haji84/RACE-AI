"""Evaluate a final-back adjustment to third place on the archived development data."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
from subprocess import check_output

import numpy as np
from scipy.special import softmax

from .back_auxiliary_prospective import MODEL_SHA256, card_features
from .back_finish_transition import FIT, RIDGE, _cards, auxiliary_probabilities, fit_transition, transition_features
from .back_phase_study import back_label
from .data import PINNED_SOURCE_SHA256, load_archives
from .frozen_followup import check
from .history_mix_study import _score, _summary, exacta_marginal, paired_difference
from .model import RankModel
from .order_only_future_candidate import MODEL_SHA, load_frozen
from .pipeline import _result_key, write_private_json


EVALUATION = ('2026-06-01', '2026-06-30')
ARMS = ('fixed_106', 'uniform_back', 'predicted_back')
TOLERANCE = 1e-12


def adjust_thirds(joint, cars, offsets, back):
    """Mix conditional third places while preserving every ordered first/second mass."""
    car_index = {car: index for index, car in enumerate(cars)}
    num_riders = len(cars)
    check(back.shape == (num_riders,) and np.isfinite(back).all() and (back >= 0.).all() and
          abs(back.sum() - 1.) <= TOLERANCE, 'BACK_THIRD_LEADER_PROBABILITIES')
    check(offsets.shape == (num_riders, num_riders) and np.isfinite(offsets).all(), 'BACK_THIRD_OFFSETS')

    grouped = defaultdict(list)
    for ticket, mass in joint.items():
        grouped[ticket[:2]].append((ticket, mass))
    tickets = [[ticket for ticket, _ in entries] for entries in grouped.values()]
    choices = np.array([[car_index[ticket[2]] for ticket in row] for row in tickets])
    masses = np.array([[mass for _, mass in entries] for entries in grouped.values()])
    check(masses.shape == (num_riders * (num_riders - 1), num_riders - 2) and
          np.isfinite(masses).all() and (masses > 0.).all() and abs(masses.sum() - 1.) <= TOLERANCE,
          'BACK_THIRD_JOINT_MASS')
    conditional = softmax(np.log(masses)[None, :, :] + offsets[:, choices], axis=-1)
    pair_mass = masses.sum(axis=-1)[:, None]
    uniform = conditional.mean(axis=0) * pair_mass
    predicted = np.einsum('b,bpc->pc', back, conditional) * pair_mass
    return tuple({ticket: float(mass) for row, values in zip(tickets, joint_values, strict=True)
                  for ticket, mass in zip(row, values, strict=True)} for joint_values in (uniform, predicted))


def _training_rows(records, ranker):
    examples, coverage = [], Counter()
    for _, cards in _cards(records, FIT):
        for original, row in cards:
            coverage['registered'] += 1
            finish = _result_key(original)
            leader, _ = back_label(original)
            if row['feature_status'] != 'READY' or finish is None or leader is None:
                coverage['held'] += 1
                continue
            cars, base, pairs = ranker._prepared(row)
            first, second, third = (cars.index(car) for car in finish)
            candidates, probabilities = ranker._choice(base, pairs, (1 << first) | (1 << second))
            features = transition_features(row, card_features(row))[cars.index(leader), candidates]
            examples.append((probabilities, features, candidates.index(third)))
    coverage['with_back_and_top3'] = len(examples)
    check(len(examples) >= 100 and len(examples) + coverage['held'] == coverage['registered'],
          'BACK_THIRD_FIT_DENOMINATOR')
    return examples, dict(coverage)


def _predict(ranker, auxiliary, row, coefficients):
    distribution = ranker.distribution(row)
    joint = {tuple(ticket['cars']): ticket['probability'] for ticket in distribution['trifectas']}
    cars = [rider['car'] for rider in row['riders']]
    card = card_features(row)
    offsets = transition_features(row, card)[:, :, :len(coefficients)] @ coefficients
    return dict(zip(ARMS, (joint, *adjust_thirds(joint, cars, offsets,
                                               auxiliary_probabilities(auxiliary, card))), strict=True))


def _top(joint):
    return min(joint, key=lambda ticket: (-joint[ticket], ticket))


def _evaluate(records, ranker, auxiliary, coefficients):
    coverage, days, changes = Counter(), {}, Counter()
    max_delta = 0.
    for day, cards in _cards(records, EVALUATION):
        coverage['registered'] += len(cards)
        predictions = [(original, _predict(ranker, auxiliary, row, coefficients)) for original, row in cards
                       if row['feature_status'] == 'READY']
        coverage['input_held'] += len(cards) - len(predictions)
        by_arm = {arm: Counter() for arm in ARMS}
        for original, laws in predictions:
            fixed = exacta_marginal(laws['fixed_106'])
            for arm in ARMS[1:]:
                marginal = exacta_marginal(laws[arm])
                max_delta = max(max_delta, max(abs(fixed[pair] - marginal[pair]) for pair in fixed))
            check(max_delta <= TOLERANCE, 'BACK_THIRD_EXACTA_CHANGED')
            truth = _result_key(original)
            if truth is None:
                coverage['finish_held'] += 1
                continue
            coverage['common'] += 1
            fixed_score = _score(laws['fixed_106'], truth)
            # Score every arm against the frozen exacta marginal. Re-summing
            # the adjusted third probabilities can change floating-point ties.
            exacta_scores = {key: value for key, value in fixed_score.items() if key.startswith('ex')}
            for arm, law in laws.items():
                scores = fixed_score if arm == 'fixed_106' else _score(law, truth) | exacta_scores
                by_arm[arm].update(scores)
                by_arm[arm]['n'] += 1
            changed = _top(laws['predicted_back'])
            for arm in ARMS[:2]:
                changes[arm] += int(changed != _top(laws[arm]))
        if by_arm['fixed_106']['n']:
            days[day.isoformat()] = by_arm
    check(coverage['common'] > 0 and
          coverage['registered'] == coverage['common'] + coverage['input_held'] + coverage['finish_held'],
          'BACK_THIRD_EVALUATION_DENOMINATOR')
    return dict(coverage=dict(coverage), arms=_summary(days), trifecta_one_changed=dict(changes),
                maximum_exacta_mass_difference=max_delta,
                paired={arm: paired_difference(days, 'predicted_back', arm) for arm in ARMS[:2]})


def advances(arms):
    candidate = arms['predicted_back']
    return all(candidate['hits']['tri1'] > arms[control]['hits']['tri1'] and
               all(candidate['proper'][key] <= arms[control]['proper'][key]
                   for key in ('tri_log_loss', 'tri_brier'))
               for control in ARMS[:2])


def run(archive, auxiliary_weights, output):
    repo = Path(__file__).resolve().parents[2]
    check(archive.name == 'keirin.db', 'BACK_THIRD_REGISTERED_ARCHIVE_REQUIRED')
    check(repo not in (output.resolve(), *output.resolve().parents), 'BACK_THIRD_OUTPUT_OUTSIDE_REPOSITORY')
    auxiliary = RankModel.from_dict(json.loads(auxiliary_weights.read_bytes()))
    check(auxiliary.to_dict()['model_sha256'] == MODEL_SHA256['back_auxiliary'], 'BACK_THIRD_AUXILIARY_PIN')
    ranker = load_frozen(repo)
    records, source = load_archives([archive])
    examples, coverage = _training_rows(records, ranker)
    learned = fit_transition(examples, columns=3)
    del examples
    pins = dict(code_commit=check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip(),
                archive_sha256=PINNED_SOURCE_SHA256['keirin.db'], archive_dataset_sha256=source['dataset_sha256'],
                fixed_106_sha256=MODEL_SHA, auxiliary_sha256=MODEL_SHA256['back_auxiliary'])
    output.mkdir(mode=0o700, exist_ok=False)
    frozen = write_private_json(output / 'coefficients.json', dict(schema='DT_R1_BACK_THIRD_FIT_V1', **pins,
        dates=list(FIT), ridge=RIDGE, coverage=coverage, input_columns=['b_leader', 'b_teammate', 'b_immediate_follower'],
        **{key: value for key, value in learned.items() if key != 'input_columns'}))
    print(f"Frozen third-place coefficients on {coverage['with_back_and_top3']} archived races.", flush=True)
    evaluation = _evaluate(records, ranker, auxiliary, np.asarray(learned['coefficients']))
    report = dict(schema='DT_R1_BACK_THIRD_TRANSITION_DEVELOPMENT_V1', **pins,
        scope='REUSED_DEVELOPMENT_ARCHIVE', coefficient_sha256=sha256(frozen.read_bytes()).hexdigest(),
        fit=list(FIT), evaluate=list(EVALUATION), training=coverage, evaluation=evaluation,
        preregistration_comment=7263956122, advance=advances(evaluation['arms']),
        independent_future_races=0, production_promoted=False)
    write_private_json(output / 'aggregate.json', report)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--auxiliary-weights', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = run(args.archive, args.auxiliary_weights, args.output)
    print(json.dumps(result, sort_keys=True))
