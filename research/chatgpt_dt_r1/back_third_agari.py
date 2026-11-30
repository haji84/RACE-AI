"""Test historical final half-lap time in B-conditioned third-place predictions."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from subprocess import check_output

import numpy as np
from scipy.special import softmax

from .back_auxiliary_prospective import MODEL_SHA256, card_features
from .back_finish_transition import RIDGE, _cards, auxiliary_probabilities, fit_transition, transition_features
from .back_phase_study import back_label
from .back_third_transition import TOLERANCE, adjust_thirds
from .back_third_trial import COEFFICIENT_SHA256
from .data import PINNED_SOURCE_SHA256, load_archives
from .features import FEATURE_INDEX
from .frozen_followup import check
from .half_lap_head_study import past_timing
from .history_mix_study import _score, _summary, exacta_marginal, paired_difference
from .model import RankModel
from .order_only_future_candidate import MODEL_SHA, load_frozen
from .pipeline import _result_key, write_private_json


FIT = ('2026-05-01', '2026-05-31')
EVALUATION = ('2026-07-01', '2026-07-31')
ARMS = ('back_third', 'past_half_lap', 'past_half_lap_by_back')
INTERACTIONS = ('time_x_b_leader', 'time_x_b_teammate', 'time_x_b_immediate_follower')


def timing_design(row, relations):
    """Apply the prior-race timing residual to each hypothesized B leader."""
    times = past_timing(row)
    rows = row['features']
    observed = int(np.count_nonzero(rows[:, FEATURE_INDEX['history_half_lap_missing']] == 0.))
    design = np.concatenate((np.ones((*relations.shape[:2], 1)), relations[:, :, :3]), axis=-1)
    return design * times[None, :, None], observed


def predict_laws(joint, cars, base_offsets, design, back, main, interaction):
    main_offsets = base_offsets + design[:, :, :1] @ main
    scenario_offsets = main_offsets + design[:, :, 1:] @ interaction
    return {arm: adjust_thirds(joint, cars, offsets, back)[1]
            for arm, offsets in zip(ARMS, (base_offsets, main_offsets, scenario_offsets), strict=True)}


def _training_rows(records, ranker, third):
    examples, coverage = [], Counter()
    for _, cards in _cards(records, FIT):
        for original, row in cards:
            coverage['registered'] += 1
            truth = _result_key(original)
            leader, _ = back_label(original)
            if row['feature_status'] != 'READY' or truth is None or leader is None:
                coverage['held'] += 1
                continue
            cars, base, pairs = ranker._prepared(row)
            first, second, last = (cars.index(car) for car in truth)
            candidates, probabilities = ranker._choice(base, pairs, (1 << first) | (1 << second))
            relations = transition_features(row, card_features(row))
            design, observed = timing_design(row, relations)
            index = cars.index(leader)
            offsets = relations[index, candidates, :len(third)] @ third
            existing = softmax(np.log(probabilities) + offsets)
            examples.append((existing, design[index, candidates], candidates.index(last)))
            coverage['races_with_past_timing'] += int(observed > 0)
            coverage['rider_rows_with_past_timing'] += observed
            coverage['rider_rows'] += len(cars)
    coverage['with_back_and_top3'] = len(examples)
    check(len(examples) >= 100 and len(examples) + coverage['held'] == coverage['registered'],
          'BACK_THIRD_AGARI_FIT_DENOMINATOR')
    return examples, dict(coverage)


def _fit(examples):
    timing = fit_transition(examples, columns=1)
    timing['input_columns'] = ['past_relative_half_lap_seconds']
    weight = timing['coefficients'][0]
    conditioned = [(softmax(np.log(probabilities) + design[:, 0] * weight), design[:, 1:], label)
                   for probabilities, design, label in examples]
    interaction = fit_transition(conditioned, columns=len(INTERACTIONS))
    interaction['input_columns'] = list(INTERACTIONS)
    return timing, interaction


def _predict(ranker, auxiliary, row, third, main, interaction):
    distribution = ranker.distribution(row)
    joint = {tuple(ticket['cars']): ticket['probability'] for ticket in distribution['trifectas']}
    cars = [rider['car'] for rider in row['riders']]
    card = card_features(row)
    relations = transition_features(row, card)
    offsets = relations[:, :, :len(third)] @ third
    design, observed = timing_design(row, relations)
    laws = predict_laws(joint, cars, offsets, design, auxiliary_probabilities(auxiliary, card), main, interaction)
    return joint, laws, observed, len(cars)


def _top(joint):
    return min(joint, key=lambda ticket: (-joint[ticket], ticket))


def _evaluate(records, ranker, auxiliary, third, main, interaction):
    coverage, days, changes = Counter(), {}, Counter()
    max_difference = 0.
    for day, cards in _cards(records, EVALUATION):
        coverage['registered'] += len(cards)
        predictions = [(original, _predict(ranker, auxiliary, row, third, main, interaction)) for original, row in cards
                       if row['feature_status'] == 'READY']
        coverage['input_held'] += len(cards) - len(predictions)
        scores = {arm: Counter() for arm in ARMS}
        for original, (base, laws, observed, num_riders) in predictions:
            exactas = exacta_marginal(base)
            for law in laws.values():
                computed = exacta_marginal(law)
                max_difference = max(max_difference, max(abs(computed[key] - p) for key, p in exactas.items()))
            check(max_difference <= TOLERANCE, 'BACK_THIRD_AGARI_EXACTA_CHANGED')
            truth = _result_key(original)
            if truth is None:
                coverage['finish_held'] += 1
                continue
            coverage['common'] += 1
            coverage['races_with_past_timing'] += int(observed > 0)
            coverage['rider_rows_with_past_timing'] += observed
            coverage['rider_rows'] += num_riders
            stable = {key: value for key, value in _score(base, truth).items() if key.startswith('ex')}
            baseline_pick = _top(laws['back_third'])
            for arm, law in laws.items():
                scores[arm].update(_score(law, truth) | stable)
                scores[arm]['n'] += 1
            for arm in ARMS[1:]:
                changes[arm] += int(_top(laws[arm]) != baseline_pick)
        if scores[ARMS[0]]['n']:
            days[day.isoformat()] = scores
    check(coverage['common'] > 0 and
          coverage['registered'] == coverage['common'] + coverage['input_held'] + coverage['finish_held'],
          'BACK_THIRD_AGARI_EVAL_DENOMINATOR')
    comparisons = [('past_half_lap', 'back_third'), ('past_half_lap_by_back', 'back_third'),
                   ('past_half_lap_by_back', 'past_half_lap')]
    return dict(coverage=dict(coverage), arms=_summary(days), top1_changes_vs_back=dict(changes),
                max_exacta_mass_difference=max_difference,
                paired={f'{candidate}_minus_{baseline}': paired_difference(days, candidate, baseline)
                        for candidate, baseline in comparisons})


def select(arms):
    def improves(candidate, baseline):
        return (candidate['hits']['tri1'] > baseline['hits']['tri1'] and
                all(candidate['proper'][key] <= baseline['proper'][key]
                    for key in ('tri_log_loss', 'tri_brier')))

    previous, main, combined = (arms[arm] for arm in ARMS)
    if improves(combined, previous) and improves(combined, main):
        return ARMS[2]
    if improves(main, previous):
        return ARMS[1]
    return None


def run(archive, auxiliary_weights, third_weights, output):
    repo = Path(__file__).resolve().parents[2]
    check(archive.name == 'keirin.db' and repo not in (output.resolve(), *output.resolve().parents),
          'BACK_THIRD_AGARI_PRIVATE_OUTPUT_OR_ARCHIVE')
    third_raw = third_weights.read_bytes()
    check(sha256(third_raw).hexdigest() == COEFFICIENT_SHA256, 'BACK_THIRD_AGARI_THIRD_FIT_PIN')
    third = np.asarray(json.loads(third_raw)['coefficients'])
    auxiliary = RankModel.from_dict(json.loads(auxiliary_weights.read_bytes()))
    check(auxiliary.to_dict()['model_sha256'] == MODEL_SHA256['back_auxiliary'], 'BACK_THIRD_AGARI_AUXILIARY_PIN')
    ranker = load_frozen(repo)
    records, source = load_archives([archive])
    examples, training = _training_rows(records, ranker, third)
    timing, interaction = _fit(examples)
    del examples
    pins = dict(code_commit=check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip(),
                archive_sha256=PINNED_SOURCE_SHA256['keirin.db'], archive_dataset_sha256=source['dataset_sha256'],
                fixed_106_sha256=MODEL_SHA, auxiliary_sha256=MODEL_SHA256['back_auxiliary'],
                third_coefficient_sha256=COEFFICIENT_SHA256)
    output.mkdir(mode=0o700, exist_ok=False)
    path = write_private_json(output / 'agari-coefficients.json', dict(schema='DT_R1_BACK_THIRD_AGARI_FIT_V1', **pins,
        fit=list(FIT), training=training, ridge=RIDGE, timing=timing, interaction=interaction))
    print(f"Frozen half-lap effects on {training['with_back_and_top3']} archived races.", flush=True)
    evaluation = _evaluate(records, ranker, auxiliary, third, np.asarray(timing['coefficients']),
                           np.asarray(interaction['coefficients']))
    report = dict(schema='DT_R1_BACK_THIRD_AGARI_DEVELOPMENT_V1', **pins, scope='REUSED_DEVELOPMENT_ARCHIVE',
        coefficient_sha256=sha256(path.read_bytes()).hexdigest(), fit=list(FIT), evaluate=list(EVALUATION),
        training=training, evaluation=evaluation, preregistration_comment=7263956122, next_candidate=select(evaluation['arms']),
        independent_future_races=0, production_promoted=False)
    write_private_json(output / 'aggregate.json', report)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--auxiliary-weights', type=Path, required=True)
    parser.add_argument('--third-weights', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.archive, args.auxiliary_weights, args.third_weights, args.output), sort_keys=True))
