"""Marginalize explicitly disputed lineup positions in archived DT-R1 races."""
from argparse import ArgumentParser
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from itertools import groupby
import json
from pathlib import Path
import subprocess
from time import monotonic

import numpy as np
from scipy.optimize import minimize_scalar
from scipy.special import expit

from scripts.keirin_dt_r1_future_shadow import MODEL_SHA, load_frozen

from .data import PINNED_SOURCE_SHA256, SOURCE_COMMIT, input_digest
from .features import FeatureBuilder
from .frozen_followup import check
from .history_mix_study import PROPER_METRICS, RANK_METRICS, _score, paired_difference
from .pipeline import _result_key, write_private_json
from .site_missing_line_study import _joint, _records, _wider, site_card


FIT_DATES = ('2026-08-01', '2026-09-29')
SCORE_DATES = ('2026-10-01', '2026-11-22')
FIT_FILE = 'fitted-contest-weight.json'
SCORE_FILE = 'aggregate.json'
SCHEMA = 'DT_R1_ARCHIVED_CONTEST_LINEUP_MIXTURE_V1'
ARMS = ('direct', 'uniform_scenarios', 'weighted_scenarios')
PENALTY = .02
BOUNDS = (-3., 3.)


def contest_hypotheses(record):
    if record['line_status'] != 'CONTESTED' or not record['lines_applicable']:
        return None
    groups = record['published_line_groups']
    cars = {rider['car'] for rider in record['riders']}
    flat = [car for group in groups for car in group]
    flags = {rider['car'] for rider in record['riders'] if rider.get('published_line_role') == '競り'}
    if len(flags) != 2 or len(flat) != len(cars) or set(flat) != cars or not all(groups):
        return None
    matching = [i for i, group in enumerate(groups) if len(group) >= 3 and set(group[1:3]) == flags]
    if len(matching) != 1:
        return None
    position, = matching
    group = groups[position]
    first, second = group[1:3]
    layouts = []
    for occupant, other in ((first, second), (second, first)):
        scenario = [list(line) for line in groups]
        scenario[position] = [group[0], occupant, *group[3:]]
        scenario.append([other])
        layouts.append(scenario)
    return (first, second), tuple(layouts)


def scenario_weight(margin, coefficient):
    return float(.10 + .80 * expit(coefficient * margin))


def blend(first, second, weight):
    check(first.keys() == second.keys(), 'CONTEST_MIX_SUPPORT_CHANGED')
    return {bet: weight * first[bet] + (1. - weight) * second[bet] for bet in first}


def _distributions(builder, model, geometry, record, hypotheses):
    rivals, layouts = hypotheses
    direct = site_card(record, keep_lines=False)
    direct['line_status'] = 'CONTESTED'
    points = {rider['car']: rider['competition_points'] for rider in direct['riders']}
    p0, p1 = (points[car] for car in rivals)
    margin = float(np.clip((p0 - p1) / 10, -2, 2)) if p0 is not None and p1 is not None else 0.
    variants = [direct, *(dict(direct, lines_known=True, line_status='KNOWN', line_groups=groups,
                               published_line_groups=groups) for groups in layouts)]
    cards = []
    for preview in variants:
        preview['input_sha256'] = input_digest(preview)
        cards.append(builder.transform(preview))
    if not all(card['feature_status'] == 'READY' for card in cards):
        return None
    check([card['lines_known'] for card in cards] == [False, True, True], 'CONTEST_LINE_STATE')
    laws = tuple(_joint(model, _wider(card, geometry)) for card in cards)
    check(all(law.keys() == laws[0].keys() for law in laws), 'CONTEST_EQUAL_SUPPORT')
    return margin, laws


def _days(records, model, geometry, counters, *, coefficient=None):
    builder = FeatureBuilder()
    counters['registered'] = len(records)
    for day, entries in groupby(records, key=lambda row: row['day']):
        predictions = []
        for row in entries:
            if row['line_status'] != 'CONTESTED':
                counters['no_contest_marker'] += 1
                continue
            hypotheses = contest_hypotheses(row)
            if hypotheses is None:
                counters['contest_not_unambiguous_pair'] += 1
                continue
            prediction = _distributions(builder, model, geometry, row, hypotheses)
            if prediction is None:
                counters['input_held'] += 1
                continue
            margin, (direct, first, second) = prediction
            if coefficient is not None:
                prediction = (margin, (direct, blend(first, second, .5),
                                        blend(first, second, scenario_weight(margin, coefficient))))
            predictions.append((row, *prediction))
        ready = []
        for row, margin, laws in predictions:
            truth = _result_key(row)
            if truth is None:
                counters['result_held'] += 1
                continue
            counters['common'] += 1
            ready.append((truth, margin, laws))
        if ready:
            yield day, ready
    check(sum(value for key, value in counters.items() if key != 'registered') == counters['registered'],
          'CONTEST_COHORT_PARTITION')


def _contract(repo):
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
    return dict(schema=SCHEMA, code_commit=commit, source_commit=SOURCE_COMMIT,
                deployed_model_sha256=MODEL_SHA, archive_sha256=PINNED_SOURCE_SHA256,
                calibration_days=list(FIT_DATES), comparison_days=list(SCORE_DATES),
                weights_regularization=PENALTY, coefficient_bounds=list(BOUNDS))


def fit(repo, archive, output):
    start = monotonic()
    records, dataset = _records(archive, 'keirin.db', FIT_DATES)
    model, geometry = load_frozen(repo)
    counters = Counter()
    samples = [(margin, laws[1][truth], laws[2][truth])
               for _, rows in _days(records, model, geometry, counters) for truth, margin, laws in rows]
    check(len(samples) == counters['common'] and len(samples) >= 20, 'CONTEST_FIT_TOO_FEW_EXPLICIT_CASES')
    d, p0, p1 = np.asarray(samples).T

    def objective(coefficient):
        mixture = .10 + .80 * expit(coefficient * d)
        loss = -np.log(np.maximum(mixture * p0 + (1 - mixture) * p1, 1e-300)).mean()
        return float(loss + PENALTY * coefficient**2)

    solution = minimize_scalar(objective, method='bounded', bounds=BOUNDS,
                               options=dict(xatol=1e-9, maxiter=80))
    check(solution.success and BOUNDS[0] <= solution.x <= BOUNDS[1], 'CONTEST_FIT_DID_NOT_CONVERGE')
    result = dict(_contract(repo), training_data_sha256=dataset, training_counts=dict(counters),
                  coefficient=float(solution.x), loss_uniform=objective(0), loss_fitted=float(solution.fun),
                  last_fit_at=datetime.now(timezone.utc).isoformat(), fit_seconds=round(monotonic()-start, 3))
    path = output / FIT_FILE
    write_private_json(path, result)
    return dict(result, fit_file_sha256=sha256(path.read_bytes()).hexdigest())


def _gate(delta):
    return dict(trifecta_one=delta['tri1']['delta'] > 0, exacta_one=delta['ex1']['delta'] >= 0,
                proper_scores=all(delta[name]['delta'] <= 0 for name in PROPER_METRICS))


def evaluate(repo, archive, output, fit_sha):
    start = monotonic()
    raw = (output / FIT_FILE).read_bytes()
    check(sha256(raw).hexdigest() == fit_sha, 'CONTEST_FIT_FILE_PIN')
    fitted = json.loads(raw)
    contract = _contract(repo)
    check(all(fitted[key] == value for key, value in contract.items()) and
          BOUNDS[0] <= fitted['coefficient'] <= BOUNDS[1], 'CONTEST_FIT_CONTRACT')
    records, dataset = _records(archive, 'keirin_2026q4.db', SCORE_DATES)
    model, geometry = load_frozen(repo)
    counters, daily = Counter(), {}
    for day, rows in _days(records, model, geometry, counters, coefficient=fitted['coefficient']):
        scores = {arm: Counter() for arm in ARMS}
        for truth, _, predicted in rows:
            for arm, law in zip(ARMS, predicted, strict=True):
                scores[arm].update(_score(law, truth))
                scores[arm]['n'] += 1
        daily[day] = scores
    check(daily and counters['common'] > 0, 'CONTEST_NO_COMMON_EVALUATION')
    n = counters['common']
    metrics = {}
    for arm in ARMS:
        totals = sum((scores[arm] for scores in daily.values()), Counter())
        check(totals['n'] == n, 'CONTEST_COMMON_DENOMINATOR')
        metrics[arm] = dict(n=n, hits={name: totals[name] for name in RANK_METRICS},
                            proper={name: totals[name] / n for name in PROPER_METRICS})
    paired = {
        'uniform_vs_direct': paired_difference(daily, ARMS[1], ARMS[0]),
        'weighted_vs_direct': paired_difference(daily, ARMS[2], ARMS[0]),
        'weighted_vs_uniform': paired_difference(daily, ARMS[2], ARMS[1]),
    }
    gates = {name: _gate(delta) for name, delta in paired.items()}
    outcome = dict(contract, training_counts=fitted['training_counts'], training_data_sha256=fitted['training_data_sha256'],
                   evaluation_counts=dict(counters), evaluation_data_sha256=dataset, frozen_fit_sha256=fit_sha,
                   coefficient=fitted['coefficient'], fit_seconds=fitted['fit_seconds'],
                   evaluation_seconds=round(monotonic() - start, 3), last_fit_at=fitted['last_fit_at'],
                   metrics=metrics, paired_differences=paired, gates=gates,
                   advance_uniform=all(gates['uniform_vs_direct'].values()),
                   advance_weighted=all(gates['weighted_vs_direct'].values()) and
                                    all(gates['weighted_vs_uniform'].values()),
                   historical_only=True, independent_future_races=0, observed_contest_winner_labels=0,
                   production_promoted=False)
    write_private_json(output / SCORE_FILE, outcome)
    return {key: outcome[key] for key in ('coefficient', 'evaluation_counts', 'evaluation_seconds',
                                         'metrics', 'gates', 'advance_uniform', 'advance_weighted')}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--score-fit-sha')
    opts = parser.parse_args()
    repo = Path(__file__).resolve().parents[2]
    output = opts.output.resolve()
    check(repo not in (output, *output.parents) and output.is_dir() and output.stat().st_mode & 0o077 == 0,
          'CONTEST_PRIVATE_OUTPUT_REQUIRED')
    report = (evaluate(repo, opts.archive, output, opts.score_fit_sha) if opts.score_fit_sha
              else fit(repo, opts.archive, output))
    print(json.dumps(report, sort_keys=True, allow_nan=False))


if __name__ == '__main__':
    main()
