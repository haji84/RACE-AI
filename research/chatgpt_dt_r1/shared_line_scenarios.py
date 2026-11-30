"""Evaluate race-wide latent line advantages on two disjoint real-data periods."""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from itertools import permutations
import json
from pathlib import Path
import sqlite3
from subprocess import check_output
from time import monotonic

import numpy as np
from scipy.optimize import minimize_scalar
from scipy.special import softmax

from scripts.keirin_dt_r1_future_shadow import MODEL_SHA, load_frozen

from .abilities import augment_abilities
from .agari import augment_agari
from .context import augment_features
from .data import PINNED_SOURCE_SHA256, SOURCE_COMMIT, _key, _normalize, _outcomes, _verify_file, input_digest
from .features import FeatureBuilder
from .frozen_followup import blind_target, check
from .history_mix_study import PROPER_METRICS, RANK_METRICS, _score, paired_difference
from .pipeline import _result_key, write_private_json


PERIODS = {'fit': ('keirin.db', '2026-08-01', '2026-09-29'),
           'evaluate': ('keirin_2026q4.db', '2026-10-01', '2026-11-22')}
ARMS = ('frozen_462', 'redrawn_line', 'shared_line')
BOUNDS = (0., 1.5)
RIDGE = .002
GEOMETRY_AT = '2026-11-30T15:00:00+00:00'
SCHEMA = 'DT_R1_SHARED_LINE_SCENARIO_STUDY_V1'


def rank_choices(model, card):
    """Vectorized frozen top-three conditionals, with ineligible indices masked."""
    cars, base, pair = model._prepared(card)
    excluded = np.eye(len(cars), dtype=bool)
    second = base[:, 1] + (pair @ model.pair_weights[1]).T
    prior = (pair @ model.pair_weights[2]).T
    third = base[:, 2] + (prior[:, None, :] + prior[None, :, :])
    return cars, (
        softmax(base[:, 0] / model.temperature),
        softmax(np.where(excluded, -np.inf, second) / model.temperature, axis=-1),
        softmax(np.where(excluded[:, None, :] | excluded[None, :, :], -np.inf, third) / model.temperature, axis=-1),
    )


def joint_from_choices(choices):
    first, second, third = choices
    return (first[:, None] * second)[:, :, None] * third


def line_membership(card, cars):
    if not card['lines_known'] or not card['lines_applicable']:
        return None
    groups = card['line_groups']
    if len(groups) < 2 or all(len(line) == 1 for line in groups):
        return None
    members = np.asarray([[car in line for car in cars] for line in groups])
    check(np.all(members.sum(axis=0) == 1), 'SHARED_LINE_CAR_PARTITION')
    return members


def scenario_laws(choices, groups, shift):
    if groups is None or shift == 0.:
        joint = joint_from_choices(choices)
        return joint, joint

    multipliers = 1. + np.expm1(shift) * groups
    tilted = []
    for probs in choices:
        shape = (len(groups),) + (1,) * (probs.ndim - 1) + (probs.shape[-1],)
        scenario = probs * multipliers.reshape(shape)
        tilted.append(scenario / scenario.sum(axis=-1, keepdims=True))
    shared = np.mean([joint_from_choices(components) for components in zip(*tilted, strict=True)], axis=0)
    redrawn = joint_from_choices([probs.mean(axis=0) for probs in tilted])
    return shared, redrawn


def truth_path(choices, groups, truth):
    first, second, third = choices
    a, b, _ = truth
    path = np.stack((first, second[a], third[a, b]))
    # For every hypothesized line and finish stage, store its base mass and the
    # observed finisher's membership. Strip all other individual scores.
    compact = np.stack((groups @ path.T, groups[:, truth], np.ones((len(groups), 3))), axis=-1)
    return np.pad(compact, ((0, 9 - len(groups)), (0, 0), (0, 0)))


def mixture_objective(sample, shift, *, base_losses):
    mass, hit, valid = np.moveaxis(sample, -1, 0)
    multiplier = np.expm1(shift)
    ratios = ((1. + multiplier * hit) / (1. + multiplier * mass)).prod(axis=-1)
    valid = valid[:, :, 0]
    mixed_ratio = (ratios * valid).sum(axis=-1) / valid.sum(axis=-1)
    return float(np.mean(base_losses - np.log(mixed_ratio)) + RIDGE * shift ** 2)


def archive_path(path, phase):
    name, low, high = PERIODS[phase]
    check(path.name == name, 'SHARED_LINE_ARCHIVE_NAME')
    verified, pin, _ = _verify_file(path, PINNED_SOURCE_SHA256)
    return verified, pin, (low.replace('-', ''), high.replace('-', ''))


def archive_reader(path, tables):
    db = sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    db.execute('PRAGMA trusted_schema=OFF')
    db.set_authorizer(lambda action, table, *_:
        sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table not in tables else sqlite3.SQLITE_OK)
    return db


def dated_rows(db, table, dates, *, columns='*'):
    return db.execute(f'SELECT {columns} FROM {table} WHERE race_date BETWEEN ? AND ?', dates)


def indexed_rows(db, table, dates):
    result = defaultdict(list)
    for row in dated_rows(db, table, dates):
        result[_key(row)].append(dict(row))
    return result


def prepared_cards(path, pin, dates, geometry):
    """Forecast connection has no authorization to read result values."""
    with closing(archive_reader(path, ('races', 'entries', 'line_predictions'))) as db:
        entries = indexed_rows(db, 'entries', dates)
        lines = indexed_rows(db, 'line_predictions', dates)
        races = sorted(map(dict, dated_rows(db, 'races', dates, columns=
            'race_date, venue_code, rno, race_type, grade, fetched_at')), key=_key)
    builder = FeatureBuilder()
    for race in races:
        key = _key(race)
        record = blind_target(_normalize(race, entries[key], lines[key], [], pin))
        for rider in record['riders']:
            rider.update(identity_key=None, identity_usable=False, official_registration_id=None,
                         identity_collision=False, identity_collision_risk=True,
                         identity_status='UNRESOLVED_RACE_SCOPED')
            rider.pop('published_line_role', None)
        record['input_sha256'] = input_digest(record)
        row = builder.transform(record)
        if row['feature_status'] != 'READY':
            yield key, record['day'], None
            continue
        context = augment_features([row], venue_store=geometry, as_of=GEOMETRY_AT,
                                   allow_current_geometry_assumption=False)
        yield key, record['day'], augment_abilities(augment_agari(context))[0]


def outcomes(path, dates, predictions):
    with closing(archive_reader(path, ('results',))) as db:
        by_race = indexed_rows(db, 'results', dates)
    for key, cars in predictions.items():
        truth = _result_key(_outcomes(by_race[key], set(cars)))
        yield key, None if truth is None else tuple(truth)


def contract(repo):
    return dict(schema=SCHEMA, code_sha=check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip(),
                frozen_model_sha256=MODEL_SHA, source_commit=SOURCE_COMMIT, archive_sha256=PINNED_SOURCE_SHA256,
                periods={phase: list(period) for phase, period in PERIODS.items()},
                bounds=list(BOUNDS), ridge=RIDGE, geometry_at=GEOMETRY_AT)


def fit(repo, archive, output):
    start = monotonic()
    path, pin, dates = archive_path(archive, 'fit')
    model, geometry = load_frozen(repo)
    cards = {}
    counts = Counter()
    for key, _, card in prepared_cards(path, pin, dates, geometry):
        counts['registered'] += 1
        if card is None:
            counts['input_held'] += 1
            continue
        cars, choices = rank_choices(model, card)
        groups = line_membership(card, cars)
        if groups is None:
            counts['ineligible_line'] += 1
            continue
        cards[key] = (cars, choices, groups)
    paths, losses = [], []
    for key, truth in outcomes(path, dates, {key: cars for key, (cars, _, _) in cards.items()}):
        if truth is None:
            counts['result_held'] += 1
            continue
        cars, choices, groups = cards[key]
        ordered = tuple(cars.index(car) for car in truth)
        a, b, c = ordered
        paths.append(truth_path(choices, groups, ordered))
        losses.append(-np.log(choices[0][a] * choices[1][a, b] * choices[2][a, b,c]))
    counts['common'] = len(paths)
    check(counts['common'] >= 100 and sum(counts.values()) == 2 * counts['registered'], 'SHARED_LINE_FIT_COUNTS')
    samples = np.stack(paths)
    base_losses = np.asarray(losses)

    def objective(shift):
        return mixture_objective(samples, shift, base_losses=base_losses)

    fitted = minimize_scalar(objective, method='bounded', bounds=BOUNDS, options={'xatol': 1e-8})
    check(fitted.success and np.isfinite(fitted.fun), 'SHARED_LINE_FIT_OPTIMIZATION')
    selected = min((*BOUNDS, float(fitted.x)), key=lambda shift: (objective(shift), shift))
    result = dict(contract(repo), training=dict(counts), log_odds_shift=selected,
                  penalized_objective=objective(selected), frozen_utc=datetime.now(timezone.utc).isoformat(),
                  fit_seconds=round(monotonic() - start, 3))
    target = output / 'frozen-coefficient.json'
    check(not target.exists(), 'SHARED_LINE_FIT_ALREADY_EXISTS')
    write_private_json(target, result)
    return dict(fit_sha256=sha256(target.read_bytes()).hexdigest(), training=dict(counts), seconds=result['fit_seconds'])


def score_market(cars, laws, truth):
    tickets = [(bet, tuple(cars.index(car) for car in bet)) for bet in permutations(cars, 3)]
    return [_score({bet: float(probability[index]) for bet, index in tickets}, truth) for probability in laws]


def summarize(by_day):
    out = {}
    for arm in ARMS:
        total = sum((day[arm] for day in by_day.values()), Counter())
        count = total['n']
        out[arm] = dict(n=count, hits={key: total[key] for key in RANK_METRICS},
                        proper={key: total[key] / count for key in PROPER_METRICS})
    return out


def evaluate(repo, archive, output, expected_fit):
    start = monotonic()
    raw = (output / 'frozen-coefficient.json').read_bytes()
    check(sha256(raw).hexdigest() == expected_fit, 'SHARED_LINE_FIT_SHA')
    fitted = json.loads(raw)
    configuration = contract(repo)
    check(all(fitted[key] == value for key, value in configuration.items()), 'SHARED_LINE_FIT_CONTRACT')
    shift = fitted['log_odds_shift']
    check(type(shift) in (float, int) and BOUNDS[0] <= shift <= BOUNDS[1], 'SHARED_LINE_SHIFT')
    path, pin, dates = archive_path(archive, 'evaluate')
    model, geometry = load_frozen(repo)
    predictions = {}
    counts = Counter()
    for key, day, card in prepared_cards(path, pin, dates, geometry):
        counts['registered'] += 1
        if card is None:
            counts['input_held'] += 1
            continue
        cars, choices = rank_choices(model, card)
        groups = line_membership(card, cars)
        base = joint_from_choices(choices)
        shared, redrawn = scenario_laws(choices, groups, shift)
        predictions[key] = (day, cars, (base, redrawn, shared), groups)
        counts['predicted'] += 1
    # The only result access starts after the entire evaluation-period prediction pass.
    by_day, by_eligible_day = {}, {}
    line_brier = np.zeros(len(ARMS))
    for key, truth in outcomes(path, dates, {key: value[1] for key, value in predictions.items()}):
        day, cars, laws, groups = predictions.pop(key)
        if truth is None:
            counts['result_held'] += 1
            continue
        counts['common'] += 1
        by = by_day.setdefault(day, {arm: Counter() for arm in ARMS})
        scored = score_market(cars, laws, truth)
        for arm, scores in zip(ARMS, scored, strict=True):
            by[arm].update(dict(scores, n=1))
        if groups is not None:
            counts['eligible_common'] += 1
            eligible = by_eligible_day.setdefault(day, {arm: Counter() for arm in ARMS})
            same = groups.T @ groups
            event = same[:, :, None] | same[:, None, :] | same[None, :, :]
            target = event[tuple(cars.index(car) for car in truth)]
            line_brier += [(float(law[event].sum()) - target) ** 2 for law in laws]
            for arm, scores in zip(ARMS, scored, strict=True):
                eligible[arm].update(dict(scores, n=1))
    check(counts['registered'] == counts['predicted'] + counts['input_held'] and
          counts['predicted'] == counts['common'] + counts['result_held'] and
          counts['eligible_common'] > 0 and not predictions, 'SHARED_LINE_EVALUATION_COUNTS')
    differences = {other: paired_difference(by_day, 'shared_line', other) for other in ARMS[:2]}
    gate = dict(trifecta_one=all(diff['tri1']['delta'] > 0 for diff in differences.values()),
                exacta_one=all(diff['ex1']['delta'] >= 0 for diff in differences.values()),
                proper=all(differences['frozen_462'][key]['delta'] <= 0 for key in PROPER_METRICS),
                shared_state_value=differences['redrawn_line']['tri_log_loss']['delta'] < 0)
    result = dict(configuration, score_scope='REUSED_ARCHIVE_NOT_PROSPECTIVE', fit_sha256=expected_fit,
                  training=fitted['training'], evaluation=dict(counts), fit_seconds=fitted['fit_seconds'],
                  seconds=round(monotonic() - start, 3), metrics=summarize(by_day), eligible_metrics=summarize(by_eligible_day),
                  paired_differences=differences, advance=all(gate.values()), gate=gate,
                  line_pair_brier=dict(zip(ARMS, (line_brier / counts['eligible_common']).tolist(), strict=True)),
                  independent_future_races=0, production_promoted=False)
    target = output / 'aggregate.json'
    check(not target.exists(), 'SHARED_LINE_SCORE_ALREADY_EXISTS')
    write_private_json(target, result)
    return {key: result[key] for key in ('evaluation', 'metrics', 'gate', 'advance', 'seconds')}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--score-fit-sha')
    args = parser.parse_args()
    output = args.output.resolve()
    repo = Path(__file__).resolve().parents[2]
    check(repo not in (output, *output.parents) and output.is_dir() and output.stat().st_mode & 0o077 == 0,
          'SHARED_LINE_PRIVATE_OUTPUT_REQUIRED')
    result = (evaluate(repo, args.archive, output, args.score_fit_sha) if args.score_fit_sha
              else fit(repo, args.archive, output))
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
