"""Retrospective DT-R1 line winner study using the pinned January–October replay."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
from hashlib import file_digest
from itertools import permutations
import json
from math import log
import os
from pathlib import Path
import subprocess
from time import monotonic

import numpy as np
from scipy.optimize import minimize
from scipy.special import logsumexp


REPLAY_REVISION = 'ce970cbfc678fab6c7e14d17daea0c2b5e1b62d2'
FIT_MONTHS = ('2026-07', '2026-08')
SCORE_MONTHS = ('2026-09', '2026-10')
EXPECTED_TRI1 = {'2026-09': (2155, 166), '2026-10': (1834, 219)}
IDENTITY = np.array([1., 0., 1.])
RIDGE = .01
METRICS = ('winner_hit', 'tri1', 'tri4', 'winner_log_loss', 'tri_log_loss')
ARMS = ('baseline', 'line_winner')


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(path):
    with path.open('rb') as source:
        return file_digest(source, 'sha256').hexdigest()


def log_softmax(scores):
    return scores - logsumexp(scores, axis=0)


class WinnerLaw:
    def __init__(self, orders, probabilities, groups):
        cars = set(order[0] for order in orders)
        require(len(orders) == len(set(orders)) and set(orders) == set(permutations(cars, 3)) and
                all(type(car) is int and 1 <= car <= 9 for car in cars), 'Incomplete trifecta law')
        require(probabilities.shape == (len(orders),) and np.isfinite(probabilities).all() and
                np.all(probabilities > 0.) and abs(probabilities.sum() - 1.) <= 1e-9,
                'Invalid trifecta mass')
        self.first = np.array([order[0] for order in orders])
        self.probabilities = probabilities
        self.base_winners = np.bincount(self.first, weights=probabilities, minlength=10)
        members = [car for group in groups for car in group]
        partition = (len(members) == len(cars) and set(members) == cars and all(groups) and
                     any(len(group) > 1 for group in groups))
        self.groups = tuple(np.array(group) for group in groups) if partition else ()
        self.group_design = np.array([(log(self.base_winners[group].sum()), log(len(group)))
                                      for group in self.groups])

    def training_sample(self, winner):
        for index, group in enumerate(self.groups):
            if winner in group:
                individual = np.log(self.base_winners[group])
                return (self.group_design, index, individual, int(np.flatnonzero(group == winner)[0]))
        raise ValueError('Winner outside a verified group')

    def factors(self, weights):
        factors = np.ones(10)
        if self.groups:
            lines = np.exp(log_softmax(self.group_design @ weights[:2]))
            for group, line_mass in zip(self.groups, lines, strict=True):
                old = self.base_winners[group]
                factors[group] = line_mass * np.exp(log_softmax(weights[2] * np.log(old))) / old
        return factors

    def project(self, weights):
        return self.probabilities * self.factors(weights)[self.first]


def fit_weights(samples):
    require(samples, 'No matched races with a verified cooperating line')
    # A padded design keeps each race's alternatives in its own softmax.
    line_design = np.zeros((len(samples), 9, 2))
    line_valid = np.zeros((len(samples), 9), dtype=bool)
    individual = np.zeros((len(samples), 9))
    individual_valid = np.zeros((len(samples), 9), dtype=bool)
    line_targets, rider_targets = [], []
    for i, (design, line, within, rider) in enumerate(samples):
        line_design[i, :len(design)] = design
        line_valid[i, :len(design)] = True
        individual[i, :len(within)] = within
        individual_valid[i, :len(within)] = True
        line_targets.append(line)
        rider_targets.append(rider)
    rows = np.arange(len(samples))
    observed = np.column_stack((line_design[rows, line_targets], individual[rows, rider_targets]))

    def loss(weights):
        line_log = np.where(line_valid, line_design @ weights[:2], -np.inf)
        rider_log = np.where(individual_valid, individual * weights[2], -np.inf)
        line_log -= logsumexp(line_log, axis=1, keepdims=True)
        rider_log -= logsumexp(rider_log, axis=1, keepdims=True)
        predicted = np.column_stack((np.einsum('ij,ijk->ik', np.exp(line_log), line_design),
                                     (np.exp(rider_log) * individual).sum(axis=1)))
        difference = weights - IDENTITY
        objective = -np.mean(line_log[rows, line_targets] + rider_log[rows, rider_targets])
        return objective + RIDGE * (difference @ difference) / 2., (
            (predicted - observed).mean(axis=0) + RIDGE * difference)

    fitted = minimize(loss, IDENTITY, jac=True, method='BFGS', options={'gtol': 1e-7})
    require(fitted.success and np.isfinite(fitted.x).all(), 'Line and rider fit failed to converge')
    return fitted.x


def forecast_rows(root, month, pinned, cards, model_sha):
    path = root / f'{month}.predictions.private.jsonl.gz'
    require(sha(path) == pinned['sha256'], 'Frozen DT-R1 forecast SHA mismatch')
    seen = set()
    with gzip.open(path, 'rt') as stream:
        for line in stream:
            forecast = json.loads(line)
            race_id = forecast['race_id']
            require(race_id in cards and race_id not in seen and forecast['day'][:7] == month and
                    forecast['model_sha256'] == model_sha, 'Wrong frozen forecast cohort')
            seen.add(race_id)
            orders = [tuple(row['cars']) for row in forecast['trifectas']]
            base = np.array([row['probability'] for row in forecast['trifectas']])
            roster, groups = cards[race_id]
            require(roster == {order[0] for order in orders}, 'Frozen roster mismatch')
            yield race_id, orders, WinnerLaw(orders, base, groups)
    require(seen == cards.keys() and len(seen) == pinned['count'], 'Frozen forecast coverage mismatch')


def score(orders, probabilities, truth):
    ranking = np.lexsort((orders[:, 2], orders[:, 1], orders[:, 0], -probabilities))
    winners = np.bincount(orders[:, 0], weights=probabilities, minlength=10)
    matches = np.all(orders == truth, axis=1)
    require(matches.sum() == 1, 'Matched result outside forecast support')
    return {
        'n': 1,
        'winner_hit': int(winners.argmax() == truth[0]),
        'tri1': int(matches[ranking[0]]),
        'tri4': int(matches[ranking[:4]].any()),
        'winner_log_loss': -log(winners[truth[0]]),
        'tri_log_loss': -log(probabilities[matches][0]),
    }


def rollup(day_counts, paired_difference):
    total = {arm: sum((day[arm] for day in day_counts.values()), Counter()) for arm in ARMS}
    return {
        'arms': {arm: {**t, **{key: t[key] / t['n'] for key in METRICS if key.endswith('loss')}}
                 for arm, t in total.items()},
        'paired': paired_difference(day_counts, 'line_winner', 'baseline', metrics=METRICS),
    }


def run(private, forecasts, archives):
    from research.chatgpt_dt_r1.data import load_archives
    from research.chatgpt_dt_r1.historical_replay import public_matches, read_public_reference
    from research.chatgpt_dt_r1.history_mix_study import paired_difference
    from research.chatgpt_dt_r1.pipeline import write_private_json

    started = monotonic()
    require(subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip() == REPLAY_REVISION,
            'Run from the pinned January–October replay code checkout')
    original = json.loads(subprocess.check_output([
        'git', 'show', f'{REPLAY_REVISION}:research/chatgpt_dt_r1/evidence/20261128-jan-oct/aggregate.json',
    ]))
    pinned = {month: {'sha256': original['forecast_sha256_by_month'][month],
                      'count': original['by_month'][month]['coverage']['archived_cards']}
              for month in FIT_MONTHS + SCORE_MONTHS}
    model_sha = original['model']['model_sha256']
    contract = {
        'study_code_sha256': sha(Path(__file__)), 'replay_revision': REPLAY_REVISION,
        'registered_at': datetime.now(timezone.utc).isoformat(),
        'fit_months': FIT_MONTHS, 'score_months': SCORE_MONTHS, 'candidate_count': 1,
        'ridge': RIDGE, 'penalty_center': IDENTITY.tolist(),
        'weights': ['log original line mass', 'log line size', 'within-line rider log probability'],
        'primary': 'Trifecta hit@1 on all matched races, including identity-fallback races',
        'gate': ('Positive hit@1 delta in each month, positive pooled day-bootstrap 95% lower bound, '
                 'and no increase in pooled winner or trifecta log loss'),
        'scope': 'retrospective_reused_archive', 'odds_used': False,
        'fixed_model_sha256': model_sha, 'forecast_files': pinned,
    }
    write_private_json(private / 'contract.json', contract)
    records, archive_audit = load_archives(archives)
    require(archive_audit['dataset_sha256'] == original['source']['archive_dataset_sha256'],
            'Pinned start-list archive changed')
    reference, result_audit = read_public_reference()
    monthly = {month: [r for r in records if r['day'][:7] == month] for month in pinned}
    cards = {month: {
        r['race_id']: ({rider['car'] for rider in r['riders']},
                       r['line_groups'] if r['lines_known'] else ())
        for r in rows} for month, rows in monthly.items()}
    del records

    samples, training = [], {}
    for month in FIT_MONTHS:
        matched, holds = public_matches(monthly[month], reference)
        truth = {r['race_id']: r['top3'][0] for r in matched}
        before = len(samples)
        for race_id, _, law in forecast_rows(forecasts, month, pinned[month], cards[month], model_sha):
            if race_id in truth and law.groups:
                samples.append(law.training_sample(truth[race_id]))
        training[month] = {'matched': len(truth), 'used': len(samples) - before, 'holds': holds}
    weights = fit_weights(samples)
    frozen = private / 'fit.json'
    write_private_json(frozen, {'parameters': weights.tolist(), 'contract_sha256': sha(private / 'contract.json'),
                               'races': training, 'training_samples': len(samples)})
    print(f'FIXED_FIT {len(samples)} {sha(frozen)}', flush=True)

    # Rank factors are enough to reproduce the entire adjusted law. Freeze both months before scoring.
    factors_path = private / 'winner-factors.private.jsonl'
    with factors_path.open('x', encoding='utf-8') as stream:
        for month in SCORE_MONTHS:
            for race_id, _, law in forecast_rows(forecasts, month, pinned[month], cards[month], model_sha):
                stream.write(json.dumps([race_id, bool(law.groups), law.factors(weights).tolist()]) + '\n')
    freeze_sha = sha(factors_path)
    require(sha(factors_path) == freeze_sha, 'Rank factors changed after freeze')
    with factors_path.open(encoding='utf-8') as stream:
        factors_by_race = {rid: (used, np.array(factors)) for rid, used, factors in map(json.loads, stream)}

    day_counts, by_month, reason_rollup = {}, {}, {}
    for month in SCORE_MONTHS:
        matched, holds = public_matches(monthly[month], reference)
        truth = {r['race_id']: tuple(r['top3']) for r in matched}
        counts = defaultdict(lambda: {arm: Counter() for arm in ARMS})
        used = 0
        reasons = Counter()
        for race_id, orders, law in forecast_rows(forecasts, month, pinned[month], cards[month], model_sha):
            if race_id not in truth:
                continue
            applied, factors = factors_by_race[race_id]
            used += applied
            adjusted = law.probabilities * factors[law.first]
            require(abs(adjusted.sum() - 1.) <= 1e-9 and (adjusted > 0).all(), 'Adjusted mass changed')
            orders = np.array(orders)
            actual = truth[race_id]
            day = race_id[:8]
            scores = [score(orders, p, actual) for p in (law.probabilities, adjusted)]
            for arm, metrics in zip(ARMS, scores, strict=True):
                counts[day][arm].update(metrics)
            reasons['only_candidate_hit'] += int(scores[1]['tri1'] and not scores[0]['tri1'])
            reasons['only_baseline_hit'] += int(scores[0]['tri1'] and not scores[1]['tri1'])
        result = rollup(counts, paired_difference)
        baseline = result['arms']['baseline']
        require((baseline['n'], baseline['tri1']) == EXPECTED_TRI1[month], 'Baseline replay mismatch')
        by_month[month] = {**result, 'applied': used, 'forecast_rows': len(cards[month]), 'holds': holds}
        day_counts.update(counts)
        reason_rollup[month] = dict(reasons)
    combined = rollup(day_counts, paired_difference)
    paired = combined['paired']
    passed = (all(by_month[m]['paired']['tri1']['delta'] > 0 for m in SCORE_MONTHS) and
              paired['tri1']['ci95'][0] > 0 and paired['winner_log_loss']['delta'] <= 0 and
              paired['tri_log_loss']['delta'] <= 0)
    receipt = {
        'schema': 'DT_R1_LINE_WINNER_STUDY_V1', 'contract': contract,
        'contract_sha256': sha(private / 'contract.json'), 'weights': weights.tolist(),
        'fitted_sha256': sha(frozen), 'forecast_factors_sha256': freeze_sha,
        'archive_dataset_sha256': archive_audit['dataset_sha256'], 'result_source': result_audit,
        'training': training, 'score': by_month, 'combined': combined, 'changed_hits': reason_rollup,
        'eligible_for_prospective_validation': passed, 'production_promoted': False,
        'runtime_seconds': round(monotonic() - started, 3),
    }
    write_private_json(private / 'aggregate.json', receipt)
    print(f'SCORED {combined["arms"]["baseline"]["n"]} gate={passed}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('private', type=Path)
    parser.add_argument('forecasts', type=Path)
    parser.add_argument('archives', type=Path, nargs=2)
    args = parser.parse_args()
    private = args.private.resolve()
    os.umask(0o077)
    require(private.is_dir() and not any(private.iterdir()) and not private.stat().st_mode & 0o077 and
            not any((parent / '.git').exists() for parent in (private, *private.parents)), 'Private runner path')
    run(private, args.forecasts, args.archives)


if __name__ == '__main__':
    main()
