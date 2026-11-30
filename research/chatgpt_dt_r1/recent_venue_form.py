"""Test opponent-adjusted recent form at the same track on separate real-data periods."""
from argparse import ArgumentParser
from collections import Counter, deque
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from itertools import groupby
import json
from pathlib import Path
from subprocess import check_output
from time import monotonic

import numpy as np
from scipy.optimize import minimize_scalar

from scripts.keirin_dt_r1_future_shadow import MODEL_SHA, load_frozen

from .abilities import augment_abilities
from .agari import augment_agari
from .context import augment_features
from .data import PINNED_SOURCE_SHA256, SOURCE_COMMIT, _key, _normalize, _outcomes, _verify_file
from .features import FeatureBuilder, _history_key
from .frozen_followup import blind_target, check
from .history_mix_study import PROPER_METRICS, RANK_METRICS, paired_difference
from .pipeline import _result_key, write_private_json
from .shared_line_scenarios import (
    GEOMETRY_AT, archive_reader, dated_rows, indexed_rows, joint_from_choices, rank_choices, score_market,
)


ARMS = ('frozen_462', 'raw_form', 'opponent_adjusted_form')
PERIODS = {'fit': ('2026-08-01', '2026-08-31'), 'score': ('2026-09-01', '2026-09-29')}
HISTORY_DAYS = 7
VENUE_DAYS = 3
WEIGHTS = (1., .5, .25)
PRIOR = 2.
RIDGE = .005
BOUNDS = (-3., 3.)
SCHEMA = 'DT_R1_RECENT_VENUE_FORM_STUDY_V1'
FIT_FILE = 'frozen-coefficients.json'


def expected_finish_share(first):
    # A paired probability implied by the frozen 1st-stage logits. It is a
    # strength proxy, never a claim that the frozen model uses this finish law.
    head_to_head = first[:, None] / (first[:, None] + first[None, :])
    return (head_to_head.sum(axis=1) - .5) / (len(first) - 1)


def venue_features(riders, venue, current, history):
    features = np.zeros((2, len(riders)))
    support = np.zeros(len(riders), dtype=int)
    for idx, rider in enumerate(riders):
        identity = _history_key(rider)
        if identity is None:
            continue
        weight = 0.
        for day, prior in history:
            gap = (current - day).days
            if 1 <= gap <= VENUE_DAYS and (venue, identity) in prior:
                multiplier = WEIGHTS[gap - 1]
                features[:, idx] += multiplier * np.asarray(prior[venue, identity])
                weight += multiplier
                support[idx] += 1
        features[:, idx] /= PRIOR + weight
    return features, support


def tilt(probs, feature, beta):
    if beta == 0. or not np.any(feature):
        return probs
    values = probs * np.exp(beta * feature)
    return values / values.sum(axis=-1, keepdims=True)


def adjust_choices(choices, feature, coefficients):
    first, second, third = choices
    return tilt(first, feature, coefficients[0]), tilt(second, feature, coefficients[1]), third


def offset_loss(probs, features, truth, beta):
    changed = tilt(probs, features, beta)
    values = changed[np.arange(len(truth)), truth]
    return float(-np.log(values).mean() + RIDGE * beta ** 2)


def feature_inputs(builder, record, geometry):
    card = builder.transform(blind_target(record))
    if card['feature_status'] != 'READY':
        return None
    context = augment_features([card], venue_store=geometry, as_of=GEOMETRY_AT,
                               allow_current_geometry_assumption=False)
    return augment_abilities(augment_agari(context))[0]


def feature_choices(builder, record, model, geometry):
    card = feature_inputs(builder, record, geometry)
    return rank_choices(model, card) if card is not None else None


def chronological_archive(archive, phase, model, geometry, coefficients=None, *, audit_cold=False, audit_inputs=None):
    path, source_sha = archive
    start, end = map(date.fromisoformat, PERIODS[phase])
    warm = start - timedelta(days=HISTORY_DAYS + VENUE_DAYS)
    dates = (warm.strftime('%Y%m%d'), end.strftime('%Y%m%d'))
    with closing(archive_reader(path, ('races', 'entries', 'line_predictions'))) as db:
        participants = indexed_rows(db, 'entries', dates)
        lines = indexed_rows(db, 'line_predictions', dates)
        races = sorted(map(dict, dated_rows(db, 'races', dates, columns=
            'race_date, venue_code, rno, race_type, grade, fetched_at')), key=_key)
    check(races and {start.strftime('%Y%m%d'), end.strftime('%Y%m%d')} <= {r['race_date'] for r in races},
          'RECENT_VENUE_DATE_RANGE')
    old_outcomes, previous_venue = deque(), deque()
    cold = FeatureBuilder()
    for encoded, day_races in groupby(races, key=lambda row: row['race_date']):
        records = []
        for race in day_races:
            key = _key(race)
            records.append((key, _normalize(race, participants[key], lines[key], [], source_sha)))
        day = date.fromisoformat(records[0][1]['day'])
        check(len(records) == len({record['race_id'] for _, record in records}), 'RECENT_VENUE_RACE_KEY')
        while old_outcomes and (day - old_outcomes[0][0]).days > HISTORY_DAYS:
            old_outcomes.popleft()
        while previous_venue and (day - previous_venue[0][0]).days > VENUE_DAYS:
            previous_venue.popleft()
        builder = FeatureBuilder()
        for _, prior in old_outcomes:
            builder.update_day(prior)

        # Multiple appearances of one archive identity on one day cannot be
        # attributed safely for the new feature, even across different venues.
        identity_count = Counter(_history_key(rider) for _, record in records for rider in record['riders'])
        scored = {}
        for key, record in records:
            prepared = feature_choices(builder, record, model, geometry)
            if prepared is None:
                continue
            cars, choices = prepared
            check(cars == [rider['car'] for rider in record['riders']], 'RECENT_VENUE_RIDER_ALIGNMENT')
            features, support = venue_features(record['riders'], record['venue_code'], day, previous_venue)
            if audit_inputs is not None and day >= start:
                laws = audit_inputs(builder, cold, record, cars)
            elif audit_cold and day >= start:
                cold_roster, cold_choices = feature_choices(cold, record, model, geometry)
                check(cold_roster == cars, 'RECENT_VENUE_AUDIT_ROSTER')
                laws = [joint_from_choices(choices), joint_from_choices(cold_choices)]
            elif coefficients is None or day < start:
                laws = None
            else:
                laws = [joint_from_choices(choices)]
                laws.extend(joint_from_choices(adjust_choices(choices, features[i], coefficients[arm]))
                            for i, arm in enumerate(ARMS[1:]))
            scored[key] = (cars, choices, features, support, laws)

        # Open the result connection only after this entire date's inputs and
        # predictions are computed. These observations can feed later days only.
        with closing(archive_reader(path, ('results',))) as db:
            result_rows = indexed_rows(db, 'results', (encoded, encoded))
        complete = []
        venue_observations = {}
        for key, record in records:
            record.update(_outcomes(result_rows[key], {rider['car'] for rider in record['riders']}))
            complete.append(record)
            if key not in scored or record['finish'] is None:
                continue
            cars, choices, *_ = scored[key]
            expectations = dict(zip(cars, expected_finish_share(choices[0]), strict=True))
            finishes = {car: rank for rank, car in enumerate(record['finish'])}
            for rider in record['riders']:
                identity, car = _history_key(rider), rider['car']
                if identity is not None and identity_count[identity] == 1:
                    share = 1. - finishes[car] / (len(cars) - 1)
                    venue_observations[record['venue_code'], identity] = (share - .5, share - expectations[car])
        old_outcomes.append((day, complete))
        previous_venue.append((day, venue_observations))
        if day >= start:
            yield day.isoformat(), [(record, scored.get(key)) for key, record in records]


def cohort(day_rows, counts):
    for record, forecast in day_rows:
        counts['registered'] += 1
        if forecast is None:
            counts['input_held'] += 1
            continue
        counts['predicted'] += 1
        truth = _result_key(record)
        if truth is None:
            counts['result_held'] += 1
            continue
        counts['common'] += 1
        present = int(np.count_nonzero(forecast[3]))
        counts['supported_races'] += int(present > 0)
        counts['supported_riders'] += present
        counts['riders'] += len(forecast[0])
        yield tuple(truth), forecast


def validate_cohort(counts):
    check(counts['registered'] == counts['predicted'] + counts['input_held'] and
          counts['predicted'] == counts['common'] + counts['result_held'] and
          0 < counts['supported_races'] <= counts['common'], 'RECENT_VENUE_COHORT')


def contract(repo):
    return dict(schema=SCHEMA, code_sha=check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip(),
                frozen_model_sha256=MODEL_SHA, source_commit=SOURCE_COMMIT,
                archive_sha256=PINNED_SOURCE_SHA256['keirin.db'],
                periods={key: list(period) for key, period in PERIODS.items()},
                prior=PRIOR, venue_weights=list(WEIGHTS), history_days=HISTORY_DAYS,
                ridge=RIDGE, bounds=list(BOUNDS))


def fit(repo, archive, output):
    start = monotonic()
    count = Counter()
    samples = []
    model, geometry = load_frozen(repo)
    for _, rows in chronological_archive(archive, 'fit', model, geometry):
        for truth, (cars, choices, features, _, _) in cohort(rows, count):
            a, b = (cars.index(car) for car in truth[:2])
            padding = ((0, 0), (0, 9 - len(cars)))
            samples.append((np.pad(np.stack((choices[0], choices[1][a])), padding),
                            np.pad(features, padding), (a, b)))
    validate_cohort(count)
    probs, features, truth = (np.stack(column) for column in zip(*samples, strict=True))
    learned = {}
    for index, arm in enumerate(ARMS[1:]):
        learned[arm] = []
        for rank in range(2):
            def objective(beta):
                return offset_loss(probs[:, rank], features[:, index], truth[:, rank], beta)
            optimum = minimize_scalar(objective, method='bounded', bounds=BOUNDS, options={'xatol': 1e-8})
            check(optimum.success and np.isfinite(optimum.fun), 'RECENT_VENUE_FIT')
            learned[arm].append(min((0., *BOUNDS, float(optimum.x)), key=lambda beta: (objective(beta), abs(beta))))
    result = dict(contract(repo), fit=dict(count), coefficients=learned,
                  frozen_utc=datetime.now(timezone.utc).isoformat(), fit_seconds=round(monotonic() - start, 3))
    path = write_private_json(output / FIT_FILE, result)
    return dict(fit_sha256=sha256(path.read_bytes()).hexdigest(), counts=result['fit'], seconds=result['fit_seconds'])


def summarize(days, arms=ARMS):
    out = {}
    for arm in arms:
        total = sum((day[arm] for day in days.values()), Counter())
        n = total['n']
        out[arm] = dict(n=n, hits={key: total[key] for key in RANK_METRICS},
                        proper={key: total[key] / n for key in PROPER_METRICS})
    return out


def evaluate(repo, archive, output, fit_sha):
    start = monotonic()
    frozen = (output / FIT_FILE).read_bytes()
    check(sha256(frozen).hexdigest() == fit_sha, 'RECENT_VENUE_FIT_SHA')
    fitted = json.loads(frozen)
    configuration = contract(repo)
    check(all(fitted[key] == value for key, value in configuration.items()), 'RECENT_VENUE_FIT_CONTRACT')
    coefficients = fitted['coefficients']
    check(set(coefficients) == set(ARMS[1:]) and all(
        len(values) == 2 and all(type(value) in (int, float) and BOUNDS[0] <= value <= BOUNDS[1] for value in values)
        for values in coefficients.values()), 'RECENT_VENUE_FIT_COEFFICIENTS')
    model, geometry = load_frozen(repo)
    counts = Counter()
    daily = {}
    for day, rows in chronological_archive(archive, 'score', model, geometry, coefficients):
        for truth, (cars, _, _, _, laws) in cohort(rows, counts):
            sums = daily.setdefault(day, {arm: Counter() for arm in ARMS})
            for arm, scores in zip(ARMS, score_market(cars, laws, truth), strict=True):
                sums[arm].update(dict(scores, n=1))
    validate_cohort(counts)
    candidate = ARMS[-1]
    differences = {arm: paired_difference(daily, candidate, arm) for arm in ARMS[:2]}
    gate = dict(trifecta_one=all(diff['tri1']['delta'] > 0 for diff in differences.values()),
                exacta_one=all(diff['ex1']['delta'] >= 0 for diff in differences.values()),
                proper=all(differences['frozen_462'][key]['delta'] <= 0 for key in PROPER_METRICS),
                opponent_adjustment_value=differences['raw_form']['tri_log_loss']['delta'] <= 0)
    result = dict(configuration, scope='RETROSPECTIVE_DEVELOPMENT', fit_sha256=fit_sha, fit=fitted['fit'],
                  fit_seconds=fitted['fit_seconds'], scoring=dict(counts), metrics=summarize(daily),
                  differences=differences, gate=gate, advance=all(gate.values()),
                  independent_future_races=0, production_promoted=False, score_seconds=round(monotonic() - start, 3))
    write_private_json(output / 'aggregate.json', result)
    return {key: result[key] for key in ('scoring', 'metrics', 'gate', 'advance', 'score_seconds')}


def audit_history_input(repo, archive, output, score_sha):
    """Diagnose the frozen baseline only. Do not train or revisit candidate selection."""
    start = monotonic()
    prior_raw = (output / 'aggregate.json').read_bytes()
    check(sha256(prior_raw).hexdigest() == score_sha, 'RECENT_VENUE_AUDIT_SCORE_SHA')
    prior = json.loads(prior_raw)
    configuration = contract(repo)
    check(all(prior[key] == value for key, value in configuration.items() if key != 'code_sha'),
          'RECENT_VENUE_AUDIT_CONTRACT')
    arms = ('frozen_462', 'no_prior_history')
    model, geometry = load_frozen(repo)
    counts = Counter()
    daily = {}
    strata = {'recent_same_venue': {}, 'without_recent_same_venue': {}}
    for day, rows in chronological_archive(archive, 'score', model, geometry, audit_cold=True):
        for truth, (cars, _, _, support, laws) in cohort(rows, counts):
            sums = daily.setdefault(day, {arm: Counter() for arm in arms})
            key = 'recent_same_venue' if np.any(support) else 'without_recent_same_venue'
            subgroup = strata[key].setdefault(day, {arm: Counter() for arm in arms})
            for arm, scores in zip(arms, score_market(cars, laws, truth), strict=True):
                sums[arm].update(dict(scores, n=1))
                subgroup[arm].update(dict(scores, n=1))
    metrics = summarize(daily, arms)
    check(dict(counts) == prior['scoring'] and metrics['frozen_462'] == prior['metrics']['frozen_462'],
          'RECENT_VENUE_AUDIT_REPLAY_DRIFT')
    result = dict(configuration, scope='POST_HOC_MATCHED_HISTORY_INPUT_DIAGNOSIS', previous_score_sha256=score_sha,
                  previous_score_code_sha=prior['code_sha'], scoring=dict(counts), metrics=metrics,
                  strata={key: summarize(value, arms) for key, value in strata.items()},
                  paired=paired_difference(daily, 'frozen_462', 'no_prior_history'),
                  model_weights_updated=False, candidate_reselected=False, independent_future_races=0,
                  seconds=round(monotonic() - start, 3))
    write_private_json(output / 'history-input-audit.json', result)
    return {key: result[key] for key in ('scoring', 'metrics', 'seconds')}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--score-fit-sha')
    mode.add_argument('--audit-score-sha')
    args = parser.parse_args()
    output = args.output.resolve()
    repo = Path(__file__).resolve().parents[2]
    check(args.archive.name == 'keirin.db', 'RECENT_VENUE_CONTRACT_ARCHIVE')
    path, pin, _ = _verify_file(args.archive, PINNED_SOURCE_SHA256)
    check(repo not in (output, *output.parents) and output.is_dir() and output.stat().st_mode & 0o077 == 0,
          'RECENT_VENUE_PRIVATE_OUTPUT_REQUIRED')
    archive = (path, pin)
    if args.audit_score_sha:
        result = audit_history_input(repo, archive, output, args.audit_score_sha)
    elif args.score_fit_sha:
        result = evaluate(repo, archive, output, args.score_fit_sha)
    else:
        result = fit(repo, archive, output)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
