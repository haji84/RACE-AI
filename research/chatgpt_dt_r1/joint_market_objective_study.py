"""Fit the same DT-R1 joint law to both trifecta and exacta outcomes."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from subprocess import check_output
from time import monotonic

import numpy as np
from scipy.optimize import minimize
from scipy.special import logsumexp

from scripts import keirin_dt_r1_future_shadow as frozen_source

from .data import PINNED_SOURCE_SHA256, SOURCE_COMMIT
from .frozen_followup import check
from .history_mix_study import METRICS, PROPER_METRICS, RANK_METRICS, _score, paired_difference
from .joint_trifecta_study import (COEFFICIENT_BOUND, COLUMNS, EVALUATE, FIT, RIDGE, _training,
                                    correct_joint, joint_features)
from .joint_trifecta_tree_study import _development_archive
from .model import MODEL_ID
from .order_only_future_candidate import MODEL_SHA, load_frozen
from .pipeline import _result_key, write_private_json
from .stage_mixture_study import _shared_predictions


PREREGISTRATION = 7287746920
FIT_SOURCE = ('2026-01-25', FIT[1])
EVALUATION_SOURCE = ('2026-04-24', EVALUATE[1])
FIT_COUNTS = dict(registered=6773, held=91, common=6682, known_lines=6049)
EVALUATION_COUNTS = dict(registered=2312, held=20, common=2292, known_lines=2051)
PRIOR_FIT_SHA = '259c76d29a587eca264554c3c0b05a448d3bee2f7a91ecb6afcabf808f40537b'
ARMS = ('frozen_462', 'fixed_106', 'joint_likelihood', 'joint_two_markets')
RANKS = (*RANK_METRICS, 'tri9', 'tri12')
FIT_FILENAME = 'fitted-model.json'
AGGREGATE_FILENAME = 'aggregate.json'


def market_objective(examples):
    """Use adjacent third places for each prefix in the sorted, complete triples."""
    by_support = defaultdict(list)
    thirds = {n * (n - 1) * (n - 2): n - 2 for n in range(3, 10)}
    check(examples, 'MARKET_EMPTY_TRAINING')
    for probabilities, features, target in examples:
        check(len(probabilities) in thirds and np.min(probabilities) > 0 and
              features.shape == (len(probabilities), len(COLUMNS)) and
              0 <= target < len(probabilities), 'MARKET_TRAINING_SUPPORT')
        by_support[len(probabilities)].append((probabilities, features, target))

    batches = []
    for size, group in by_support.items():
        probabilities, features, targets = map(np.asarray, zip(*group))
        rows = np.arange(len(targets))
        width = thirds[size]
        prefix = ((targets // width) * width)[:, None] + np.arange(width)
        prefix_features = features[rows[:, None], prefix]
        observed = features[rows, targets].sum(axis=0)
        batches.append((np.log(probabilities), features, rows, targets, prefix, prefix_features, observed))

    def objective(coefficients):
        total_loss, gradient = 0., np.zeros(len(COLUMNS))
        for log_base, features, rows, targets, prefix, prefix_features, observed in batches:
            logits = log_base + features @ coefficients
            normalizer = logsumexp(logits, axis=1)
            prefix_logits = logits[rows[:, None], prefix]
            prefix_normalizer = logsumexp(prefix_logits, axis=1)
            total_loss += (normalizer - .5 * (logits[rows, targets] + prefix_normalizer)).sum()
            joint_probabilities = np.exp(logits - normalizer[:, None])
            prefix_probabilities = np.exp(prefix_logits - prefix_normalizer[:, None])
            expected = np.einsum('ij,ijk->k', joint_probabilities, features)
            prefix_expected = np.einsum('ij,ijk->k', prefix_probabilities, prefix_features)
            gradient += expected - .5 * (observed + prefix_expected)
        return float(total_loss / len(examples)), gradient / len(examples)

    return objective


def fit_markets(examples):
    loss_and_gradient = market_objective(examples)

    def penalized(coefficients):
        loss, gradient = loss_and_gradient(coefficients)
        return loss + RIDGE * float(coefficients @ coefficients) / 2, gradient + RIDGE * coefficients

    start = np.zeros(len(COLUMNS))
    fit = minimize(penalized, start, jac=True, method='L-BFGS-B',
                   bounds=[(-COEFFICIENT_BOUND, COEFFICIENT_BOUND)] * len(COLUMNS),
                   options={'gtol': 1e-8, 'maxiter': 100})
    check(fit.success and np.isfinite(fit.x).all(), 'MARKET_OPTIMIZER')
    return dict(coefficients=fit.x.tolist(), iterations=int(fit.nit),
                baseline_loss=loss_and_gradient(start)[0], fitted_loss=loss_and_gradient(fit.x)[0])


def _spec():
    return dict(schema='DT_R1_JOINT_MARKET_FIT_V1', model_id=MODEL_ID, preregistration=PREREGISTRATION,
                source_commit=SOURCE_COMMIT, archive_sha256=PINNED_SOURCE_SHA256['keirin.db'],
                fixed_106_sha256=MODEL_SHA, frozen_462_sha256=frozen_source.MODEL_SHA,
                prior_fit_sha256=PRIOR_FIT_SHA, input_columns=list(COLUMNS), history_jst_days=7,
                objective_weights=dict(trifecta_log_loss=.5, exacta_log_loss=.5),
                ridge=RIDGE, coefficient_bound=COEFFICIENT_BOUND, training_period=list(FIT))


def _code_commit(repo):
    return check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()


def fit(repo, archive, output):
    start = monotonic()
    check(not output.exists(), 'MARKET_OUTPUT_ALREADY_EXISTS')
    model = load_frozen(repo)
    records, source = _development_archive(archive, day_range=FIT_SOURCE)
    examples, coverage = _training(model, records)
    check(coverage == FIT_COUNTS, 'MARKET_FIT_DENOMINATOR')
    learned = fit_markets(examples)
    frozen = dict(_spec(), code_commit=_code_commit(repo), training=coverage, dataset=source,
                  frozen_at=datetime.now(timezone.utc).isoformat(), learned=learned,
                  elapsed_seconds=round(monotonic() - start, 6))
    return write_private_json(output / FIT_FILENAME, frozen)


def _read_frozen(path, expected, reason):
    check(path.is_file() and not path.is_symlink(), reason)
    raw = path.read_bytes()
    check(sha256(raw).hexdigest() == expected, reason)
    return json.loads(raw)


def _evaluate(records, frozen, smaller, venues, at, control, candidate):
    days, coverage = {}, Counter()
    for day, rows, cards, shared in _shared_predictions(records, 'calibrate', frozen, smaller, venues, at):
        coverage['registered'] += len(rows)
        laws = {}
        for slot, (base, wide) in shared.items():
            base = dict(sorted(base.items()))
            card = cards[slot]
            check(base.keys() == wide.keys(), 'MARKET_COMMON_SUPPORT')
            features = joint_features(base, card['line_groups'] if card['lines_known'] else [])
            laws[slot] = (wide, base, correct_joint(base, features, control), correct_joint(base, features, candidate))

        daily = {arm: Counter() for arm in ARMS}
        for slot, row in enumerate(rows):
            truth = _result_key(row)
            if truth is None or slot not in laws:
                coverage['held'] += 1
                continue
            coverage.update(common=1, known_lines=int(cards[slot]['lines_known']))
            for arm, law in zip(ARMS, laws[slot], strict=True):
                daily[arm].update(_score(law, truth))
                rank = sorted(law, key=lambda ticket: (-law[ticket], ticket))
                daily[arm].update(n=1, tri9=int(truth in rank[:9]), tri12=int(truth in rank[:12]))
        if daily['fixed_106']['n']:
            days[day.isoformat()] = daily

    check(coverage == EVALUATION_COUNTS, 'MARKET_EVALUATION_DENOMINATOR')
    totals = {arm: sum((day[arm] for day in days.values()), Counter()) for arm in ARMS}
    metrics = {arm: dict(hits={key: score[key] for key in RANKS},
                         proper={key: score[key] / coverage['common'] for key in PROPER_METRICS})
               for arm, score in totals.items()}
    check(tuple(metrics[arm]['hits'][key] for arm in ARMS[1:3] for key in ('tri1', 'ex1')) ==
          (268, 522, 266, 524), 'MARKET_PRIOR_CONTROL_SCORES')

    trial = metrics[ARMS[-1]]
    gates = dict(trifecta_one=trial['hits']['tri1'] > max(metrics[arm]['hits']['tri1'] for arm in ARMS[:-1]),
                 exacta_one=trial['hits']['ex1'] >= max(metrics[arm]['hits']['ex1'] for arm in ARMS[:-1]),
                 proper=all(trial['proper'][key] <= metrics['fixed_106']['proper'][key] for key in PROPER_METRICS))
    return dict(coverage=dict(coverage), arms=metrics, gates=gates, advance=all(gates.values()),
                paired={arm: paired_difference(days, ARMS[-1], arm, metrics=(*METRICS, 'tri9', 'tri12'))
                        for arm in ARMS[:-1]})


def evaluate(repo, archive, output, prior_coefficients, expected_fit_sha):
    started = monotonic()
    saved = output / AGGREGATE_FILENAME
    check(not saved.exists(), 'MARKET_EVALUATION_ALREADY_SAVED')
    fixed = _read_frozen(output / FIT_FILENAME, expected_fit_sha, 'MARKET_FIT_SHA')
    check(all(fixed.get(key) == value for key, value in _spec().items()) and fixed['training'] == FIT_COUNTS
          and fixed['code_commit'] == _code_commit(repo), 'MARKET_FIT_SPEC')
    prior = _read_frozen(prior_coefficients, PRIOR_FIT_SHA, 'MARKET_PRIOR_FIT_SHA')
    control = prior['arms']['joint_likelihood']['coefficients']
    frozen, venues = frozen_source.load_frozen(repo)
    smaller = load_frozen(repo)
    records, source = _development_archive(archive, day_range=EVALUATION_SOURCE)
    score = _evaluate(records, frozen, smaller, venues, fixed['frozen_at'], control, fixed['learned']['coefficients'])
    report = dict(schema='DT_R1_JOINT_MARKET_DEVELOPMENT_V1', scope='REUSED_DEVELOPMENT_ARCHIVE',
                  study=_spec(), code_commit=fixed['code_commit'], frozen_fit_sha256=expected_fit_sha,
                  frozen_at=fixed['frozen_at'], fit_query=list(FIT_SOURCE), fit_dataset=fixed['dataset'],
                  training=fixed['training'], fit_seconds=fixed['elapsed_seconds'],
                  evaluation_query=list(EVALUATION_SOURCE), evaluation_period=list(EVALUATE),
                  evaluation_dataset=source, evaluation=score,
                  evaluation_seconds=round(monotonic() - started, 6),
                  official_registration_and_precutoff_verified=False, independent_future_races=0,
                  production_promoted=False)
    return write_private_json(saved, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--score-fit-sha')
    parser.add_argument('--prior-coefficients', type=Path)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[2]
    output = args.output.resolve()
    check(repo not in output.parents and output != repo and args.archive.name == 'keirin.db',
          'MARKET_PRIVATE_OUTPUT_AND_PINNED_ARCHIVE')
    if args.score_fit_sha:
        check(args.prior_coefficients is not None, 'MARKET_PRIOR_FIT_REQUIRED')
        result = evaluate(repo, args.archive, output, args.prior_coefficients, args.score_fit_sha)
    else:
        check(args.prior_coefficients is None, 'MARKET_PRIOR_FIT_USED_ONLY_FOR_EVALUATION')
        result = fit(repo, args.archive, output)
    print(json.dumps(dict(file=result.name, sha256=sha256(result.read_bytes()).hexdigest())), flush=True)


if __name__ == '__main__':
    main()
