"""Learn the change from the final-back leader to the winner of the race."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from math import log
from pathlib import Path
from subprocess import check_output

import numpy as np
from scipy.optimize import minimize
from scipy.special import logsumexp, softmax

from .archive_line_order_only_study import build_history, mask_roles
from .archive_order_prefix_rule_study import rules
from .back_auxiliary_prospective import MODEL_SHA256, card_features
from .back_phase_study import back_label
from .boosted_first_study import marginal, reweight_joint, week_groups
from .data import PINNED_SOURCE_SHA256, load_archives
from .frozen_followup import blind_target, check
from .history_mix_study import _score, _summary, paired_difference
from .model import RankModel
from .order_only_future_candidate import MODEL_SHA, load_frozen
from .pipeline import _result_key, write_private_json
from .policy import digest


FIT = ('2026-02-01', '2026-04-30')
EVALUATION = ('2026-05-01', '2026-05-31')
RIDGE = .05
MODEL_NAMES = ('fixed_106', 'line_transition', 'context_transition')
COLUMNS = ('leader_retains', 'teammate_wins', 'immediate_following_rider_wins',
           'retains_times_relative_points', 'retains_times_rival_front_gap',
           'immediate_following_rider_wins_times_rival_front_gap')


def auxiliary_probabilities(model, card):
    residual = np.asarray(model.fit_meta['back_leader_auxiliary']['residual_weights'], dtype=float)
    check(residual.shape == model.weights[0].shape and np.isfinite(residual).all(), 'AUXILIARY_BACK_WEIGHTS')
    _, base, _ = model._prepared(card)
    standardized = np.clip((card['features'] - model.mean) / model.scale, -12., 12.)
    scores = base[:, 0] + standardized @ residual
    return np.exp(scores - logsumexp(scores))


def transition_features(row, eight_columns):
    """First axis is a possible B leader, second is a possible winner."""
    cars = [rider['car'] for rider in row['riders']]
    retains = np.eye(len(cars), dtype=bool)
    same_line = np.zeros_like(retains)
    follows = np.zeros_like(retains)
    if row['lines_known']:
        lines = {car: (line, pos) for line, group in enumerate(row['line_groups']) for pos, car in enumerate(group)}
        check(set(lines) == set(cars), 'TRANSITION_LINE_PARTITION')
        groups, positions = np.asarray([lines[car] for car in cars]).T
        same_line = (groups[:, None] == groups) & ~retains
        follows = same_line & (positions - positions[:, None] == 1)
    points = eight_columns['features'][:, 0, None]
    rival_gap = eight_columns['features'][:, -1, None]
    return np.stack((retains, same_line, follows, retains * points, retains * rival_gap, follows * rival_gap), axis=-1)


def conditional_winners(winners, features, coefficients):
    return softmax(np.log(winners) + features[..., :len(coefficients)] @ coefficients, axis=-1)


def fit_transition(examples, *, columns):
    check(examples and 0 < columns <= len(COLUMNS), 'TRANSITION_FIT_SUPPORT')
    batches = defaultdict(list)
    for item in examples:
        batches[len(item[0])].append(item)
    grouped = []
    for batch in batches.values():
        probs, features, labels = zip(*batch)
        x = np.asarray(features)[:, :, :columns]
        indices = (np.arange(len(batch)), np.asarray(labels))
        grouped.append((np.log(probs), x, indices, x[indices].sum(axis=0)))

    def unpenalized(beta):
        loss = 0.
        gradient = np.zeros(columns)
        for offset, x, selected, observed in grouped:
            logits = offset + x @ beta
            normal = logsumexp(logits, axis=1)
            loss += np.sum(normal - logits[selected])
            weights = np.exp(logits - normal[:, None])
            gradient += np.einsum('ij,ijk->k', weights, x) - observed
        return float(loss) / len(examples), gradient / len(examples)

    def objective(beta):
        loss, gradient = unpenalized(beta)
        return loss + RIDGE * float(beta @ beta) / 2, gradient + RIDGE * beta

    start = np.zeros(columns)
    fit = minimize(objective, start, jac=True, method='L-BFGS-B', options={'gtol': 1e-8, 'maxiter': 100})
    check(fit.success and np.isfinite(fit.x).all(), 'TRANSITION_OPTIMIZER')
    return dict(coefficients=fit.x.tolist(), input_columns=list(COLUMNS[:columns]),
                baseline_conditional_loss=unpenalized(start)[0], fitted_conditional_loss=unpenalized(fit.x)[0])


def _cards(records, period):
    for day, rows, prior in week_groups(records, *period):
        builder = build_history(prior)
        cards = [(record, builder.transform(blind_target(mask_roles(record)))) for record in rows]
        yield day, cards


def _fit_rows(records, ranker):
    examples, support = [], Counter()
    for _, cards in _cards(records, FIT):
        for original, row in cards:
            support['registered'] += 1
            truth = _result_key(original)
            leader, _ = back_label(original)
            if row['feature_status'] != 'READY' or truth is None or leader is None:
                support['held'] += 1
                continue
            cars, base, pairs = ranker._prepared(row)
            indices, winners = ranker._choice(base, pairs, 0)
            check(indices == list(range(len(cars))), 'TRANSITION_WINNER_ORDER')
            features = transition_features(row, card_features(row))
            examples.append((winners, features[cars.index(leader)], cars.index(truth[0])))
            support['with_known_lines'] += int(row['lines_known'])
    support['common_B_and_winner'] = len(examples)
    check(len(examples) >= 100 and len(examples) + support['held'] == support['registered'], 'TRANSITION_FIT_DENOMINATOR')
    return examples, dict(support)


def _forecast(ranker, auxiliary, row, learned):
    base = ranker.distribution(row)
    joint = {tuple(ticket['cars']): ticket['probability'] for ticket in base['trifectas']}
    win_prob = marginal(joint, count=1)
    cars = [rider['car'] for rider in row['riders']]
    winners = np.array([win_prob[car,] for car in cars])
    card = card_features(row)
    leader_prob = auxiliary_probabilities(auxiliary, card)
    features = transition_features(row, card)
    matrices = {'fixed_106': np.broadcast_to(winners, (len(cars), len(cars)))}
    for name, fit in learned.items():
        matrices[name] = conditional_winners(winners, features, np.asarray(fit['coefficients']))
    laws = {'fixed_106': joint}
    for name in learned:
        first = dict(zip(cars, leader_prob @ matrices[name], strict=True))
        laws[name] = reweight_joint(joint, first)
    return cars, laws, matrices, leader_prob, rules(base)[1]


def _evaluate(records, ranker, auxiliary, learned):
    coverage, days, prefix = Counter(), {}, Counter()
    diagnostic = {name: Counter() for name in MODEL_NAMES}
    for day, cards in _cards(records, EVALUATION):
        coverage['registered'] += len(cards)
        day_scores = {name: Counter() for name in MODEL_NAMES}
        predictions = [(original, _forecast(ranker, auxiliary, row, learned)) for original, row in cards
                       if row['feature_status'] == 'READY']
        coverage['input_held'] += len(cards) - len(predictions)
        for original, (cars, laws, matrices, leaders, alternative) in predictions:
            truth = _result_key(original)
            if truth is None:
                coverage['finish_held'] += 1
                continue
            coverage['common'] += 1
            prefix['tri1'] += int(alternative == truth)
            for name in MODEL_NAMES:
                day_scores[name].update(n=1, **_score(laws[name], truth))
            observed_B, _ = back_label(original)
            if observed_B is None:
                continue
            coverage['common_B_and_winner'] += 1
            b, winner = cars.index(observed_B), cars.index(truth[0])
            for name, matrix in matrices.items():
                holds = float(leaders @ np.diag(matrix))
                diagnostic[name].update(joint_log_loss=-log(leaders[b] * matrix[b, winner]),
                    escape_brier=(holds - int(b == winner)) ** 2, retained=int(b == winner), expected_retained=holds)
        if day_scores['fixed_106']['n']:
            days[day.isoformat()] = day_scores
    common = coverage['common']
    check(common > 0 and coverage['common_B_and_winner'] > 0 and
          coverage['registered'] == common + coverage['input_held'] + coverage['finish_held'], 'TRANSITION_EVAL_DENOMINATOR')
    n = coverage['common_B_and_winner']
    for scores in diagnostic.values():
        scores['joint_log_loss'] /= n
        scores['escape_brier'] /= n
    return dict(coverage=dict(coverage), arms=_summary(days), exacta_first_tri1=prefix['tri1'],
                back_and_win_diagnostic=diagnostic,
                paired_differences={name: paired_difference(days, name, 'fixed_106') for name in learned})


def run(archive, auxiliary_weights, output):
    repo = Path(__file__).resolve().parents[2]
    check(archive.name == 'keirin.db', 'TRANSITION_REGISTERED_ARCHIVE_REQUIRED')
    check(repo not in output.resolve().parents and output.resolve() != repo, 'TRANSITION_OUTPUT_OUTSIDE_REPOSITORY')
    auxiliary_artifact = json.loads(auxiliary_weights.read_bytes())
    auxiliary = RankModel.from_dict(auxiliary_artifact)
    check(auxiliary.to_dict()['model_sha256'] == MODEL_SHA256['back_auxiliary'], 'TRANSITION_AUXILIARY_PIN')
    ranker = load_frozen(repo)
    records, source = load_archives([archive])
    examples, coverage = _fit_rows(records, ranker)
    learned = {name: fit_transition(examples, columns=columns)
               for name, columns in zip(MODEL_NAMES[1:], (3, 6), strict=True)}
    del examples
    fixed = dict(schema='DT_R1_BACK_FINISH_TRANSITION_FIT_V1', fit=list(FIT), ridge=RIDGE, arms=learned,
                 source_sha256=PINNED_SOURCE_SHA256['keirin.db'], fixed_106_sha256=MODEL_SHA,
                 auxiliary_sha256=MODEL_SHA256['back_auxiliary'], coverage=coverage,
                 code_commit=check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip())
    output.mkdir(mode=0o700, exist_ok=False)
    fitted = output / 'frozen-coefficients.json'
    write_private_json(fitted, fixed)
    print(f"Frozen B-to-finish transition coefficients for {coverage['common_B_and_winner']} real races.", flush=True)
    evaluation = _evaluate(records, ranker, auxiliary, learned)
    baseline, candidate = (evaluation['arms'][name] for name in ('fixed_106', 'context_transition'))
    passes = (candidate['hits']['tri1'] > baseline['hits']['tri1'] and
              candidate['hits']['tri1'] >= evaluation['exacta_first_tri1'] and
              candidate['hits']['ex1'] >= baseline['hits']['ex1'] and
              candidate['proper']['tri_log_loss'] <= baseline['proper']['tri_log_loss'])
    report = dict(schema='DT_R1_BACK_FINISH_TRANSITION_DEVELOPMENT_V1', scope='REUSED_DEVELOPMENT_ARCHIVE',
        code_commit=fixed['code_commit'], fit_sha256=sha256(fitted.read_bytes()).hexdigest(), fit_digest=digest(fixed),
        archive_sha256=PINNED_SOURCE_SHA256['keirin.db'], archive_dataset_sha256=source['dataset_sha256'],
        fixed_106_sha256=MODEL_SHA, auxiliary_sha256=MODEL_SHA256['back_auxiliary'],
        preregistration_comment=7262965564, fit=list(FIT), evaluate=list(EVALUATION), training=coverage,
        evaluation=evaluation, advance=passes, independent_future_races=0, production_promoted=False)
    write_private_json(output / 'aggregate.json', report)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--auxiliary-weights', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = run(args.archive, args.auxiliary_weights, args.output)
    print(json.dumps(dict(training=result['training'], coverage=result['evaluation']['coverage'],
                          arms=result['evaluation']['arms'], advance=result['advance']), sort_keys=True))
