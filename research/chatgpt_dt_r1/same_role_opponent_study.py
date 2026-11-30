"""Measure opponent-adjusted rider form in the same published line position."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from math import exp, fsum, isfinite
from pathlib import Path
from subprocess import check_output
from time import monotonic
from typing import NamedTuple

from scripts import keirin_dt_r1_future_shadow as frozen_source

from .archive_line_order_only_study import build_history, mask_roles
from .archive_order_role_form_study import PRIOR_STARTS, _published_roles, _usable_identities
from .archive_prefix_role_residual_study import (_adjust, _conditional_shift, build_prefix_tables,
                                                fit_stage, reweight_prefix, training_examples)
from .boosted_first_study import _features, week_groups
from .data import PINNED_SOURCE_SHA256, SOURCE_COMMIT
from .frozen_followup import blind_target, check
from .history_mix_study import PROPER_METRICS, RANK_METRICS, _score, paired_difference
from .joint_trifecta_tree_study import _control_law, _development_archive
from .model import MODEL_ID, _cars
from .official_back_residual import BETA_BOUNDS, RIDGE
from .official_opponent_form import POINT_SCALE, SHRINK_STARTS
from .order_only_future_candidate import MODEL_SHA, load_frozen
from .pipeline import _result_key, write_private_json


PREREGISTRATION = 7287746920
FIT = ('2026-03-01', '2026-04-30')
EVALUATE = ('2026-05-01', '2026-05-31')
FIT_SOURCE = ('2026-02-22', FIT[1])
EVALUATION_SOURCE = ('2026-04-24', EVALUATE[1])
ARMS = ('frozen_462', 'fixed_106', 'role_free_adjusted', 'same_role_raw', 'same_role_adjusted')
RANKS = (*RANK_METRICS, 'tri9', 'tri12')
FIT_FILE = 'fitted-model.json'
REPORT_FILE = 'aggregate.json'


class Start(NamedTuple):
    identity: str
    role: str
    raw: float
    adjusted: float
    opponents: int


class PriorRace(NamedTuple):
    observations: tuple[Start, ...]
    missing_points: int | None
    exclusion: str | None


def prior_observations(row):
    """Use the same completed pair comparisons for observed and adjusted form."""
    if not row.get('field_supported', True):
        return PriorRace((), None, 'field_unsupported')
    roles = _published_roles(row)
    if not roles:
        return PriorRace((), None, 'published_order_unavailable')
    cars = set(roles)
    results = row['result_rows']
    if (len(results) != len(cars) or {r['car'] for r in results} != cars or
            any(type(r.get('rank')) is not int or r.get('status', 'FINISHED') != 'FINISHED' or
                any(r.get(flag) for flag in ('incident', 'absence', 'cancelled')) for r in results) or
            {r['rank'] for r in results} != set(range(1, len(cars) + 1))):
        return PriorRace((), None, 'normal_finish_unavailable')
    rank = {r['car']: r['rank'] for r in results}
    points = {r['car']: r['competition_points'] for r in row['riders']
              if type(r.get('competition_points')) in (int, float) and isfinite(r['competition_points'])
              and 0 < r['competition_points'] <= 150}
    missing = len(cars) - len(points)
    if len(points) < 2:
        return PriorRace((), missing, 'insufficient_opponent_points')
    ids = _usable_identities(row)
    observations = []
    for car, identity in ids.items():
        if car not in points:
            continue
        rivals = [other for other in points if other != car]
        observed = sum(rank[car] < rank[other] for other in rivals) / len(rivals)
        expected = fsum(1 / (1 + exp((points[other] - points[car]) / POINT_SCALE))
                        for other in rivals) / len(rivals)
        observations.append(Start(identity, roles[car], observed - .5, observed - expected, len(rivals)))
    return PriorRace(tuple(observations), missing, None)


def role_totals(earlier, target_day, previous):
    groups = defaultdict(list)
    seen = set()
    prior_day = None
    earliest = target_day - timedelta(days=7)
    for day, races in earlier:
        check(earliest <= day < target_day and (prior_day is None or prior_day < day), 'ROLE_OPPONENT_PAST_WINDOW')
        prior_day = day
        for row in races:
            rid = row['race_id']
            check(row['day'] == day.isoformat() and rid not in seen, 'ROLE_OPPONENT_PAST_SOURCE')
            seen.add(rid)
            if rid not in previous:
                previous[rid] = prior_observations(row)
            for start in previous[rid].observations:
                groups[start.identity, None].append(start)
                groups[start.identity, start.role].append(start)
    return {key: (len(group), fsum(r.raw for r in group), fsum(r.adjusted for r in group))
            for key, group in groups.items()}


def prediction_columns(row, totals):
    check(not row.get('result_rows') and row.get('result_status') in (None, 'PENDING') and
          row.get('top3') is None and row.get('finish') is None, 'ROLE_OPPONENT_BLIND_TARGET')
    cars, identities, roles = _cars(row), _usable_identities(row), _published_roles(row)
    free, same_raw, same_adjusted = (dict.fromkeys(cars, 0.) for _ in range(3))
    support = Counter(rider_rows=len(cars), role_available_rider_rows=len(roles),
                      role_unavailable_races=int(not roles), free_rider_rows=0, same_role_rider_rows=0)
    for car, identity in identities.items():
        count, raw_total, adjusted_total = totals.get((identity, None), (0, 0., 0.))
        if count == 0:
            continue
        support['free_rider_rows'] += 1
        free[car] = adjusted_total / (count + SHRINK_STARTS)
        role = roles.get(car)
        if role is None or (identity, role) not in totals:
            continue
        n, raw, adjusted = totals[identity, role]
        support.update(same_role_rider_rows=1, **{'same_role_' + role: 1})
        same_raw[car] = (raw - n * raw_total / (count + SHRINK_STARTS)) / (n + PRIOR_STARTS)
        same_adjusted[car] = (adjusted - n * free[car]) / (n + PRIOR_STARTS)
    support.update(free_supported_races=int(support['free_rider_rows'] > 0),
                   same_role_supported_races=int(support['same_role_rider_rows'] > 0))
    return free, same_raw, same_adjusted, support


def prefix_laws(base, columns, coefficients):
    free, raw, adjusted = columns
    shared, raw_weights, adjusted_weights = coefficients
    free_law = reweight_prefix(base, build_prefix_tables(base), free, shared)
    tables = build_prefix_tables(free_law)
    return dict(role_free_adjusted=free_law, same_role_raw=reweight_prefix(free_law, tables, raw, raw_weights),
                same_role_adjusted=reweight_prefix(free_law, tables, adjusted, adjusted_weights))


def _days(records, period, smaller, prior, wider=None, venues=None, as_of=None):
    for day, rows, earlier in week_groups(records, *period):
        builder = build_history(earlier)
        state = role_totals(earlier, day, prior)
        masked = [mask_roles(row) for row in rows]
        cards = [builder.transform(blind_target(row)) for row in masked]
        ready = [i for i, row in enumerate(cards) if row['feature_status'] == 'READY']
        wide_laws = {}
        if wider is not None:
            extended = _features([masked[i] for i in ready], builder, wider, venues, as_of)
            wide_laws = {i: _control_law(wider, row) for i, row in zip(ready, extended, strict=True)}
        prepared = {}
        for i in ready:
            free, raw, adjusted, support = prediction_columns(cards[i], state)
            prepared[i] = (_control_law(smaller, cards[i]), wide_laws.get(i), (free, raw, adjusted), support)
        yield day, rows, prepared


def _fit_offsets(rows):
    by_race = [training_examples(tables, values, truth) for tables, values, truth in rows]
    return [fit_stage(stage) for stage in zip(*by_race, strict=True)]


def _weights(stages):
    return tuple(stage['coefficient'] for stage in stages)


def _learn(records, smaller, prior):
    rows, coverage = [], Counter()
    for _, originals, prepared in _days(records, FIT, smaller, prior):
        coverage.update(registered=len(originals), input_held=len(originals) - len(prepared))
        for i, (base, _, columns, support) in prepared.items():
            truth = _result_key(originals[i])
            if truth is None:
                coverage['result_held'] += 1
                continue
            coverage.update(support)
            rows.append((build_prefix_tables(base), columns, truth))
    check(len(rows) == 4565 and coverage['registered'] == len(rows) + coverage['input_held'] + coverage['result_held'],
          'ROLE_OPPONENT_FIT_DENOMINATOR')
    coverage['common'] = len(rows)

    free = _fit_offsets((tables, columns[0], truth) for tables, columns, truth in rows)
    first_weight, second_weight = _weights(free)
    offsets = []
    for (first, seconds), (column, raw, adjusted), truth in rows:
        conditioned = _adjust(first, column, first_weight), {truth[0]: _adjust(seconds[truth[0]], column, second_weight)}
        offsets.append((conditioned, raw, adjusted, truth))
    raw = _fit_offsets((tables, raw, truth) for tables, raw, _, truth in offsets)
    adjusted = _fit_offsets((tables, adjusted, truth) for tables, _, adjusted, truth in offsets)
    return dict(zip(ARMS[2:], (free, raw, adjusted), strict=True)), dict(coverage)


def _support(prior):
    return dict(distinct_prior_races=len(prior),
                complete_normal_prior_races_with_published_order=sum(item.missing_points is not None
                                                                     for item in prior.values()),
                prior_races_without_published_order=sum(item.exclusion == 'published_order_unavailable'
                                                      for item in prior.values()),
                prior_races_with_missing_opponent_points=sum((item.missing_points or 0) > 0 for item in prior.values()),
                prior_riders_missing_points=sum(item.missing_points or 0 for item in prior.values()),
                prior_pair_comparisons=sum(r.opponents for item in prior.values() for r in item.observations))


def _evaluate(records, smaller, wider, venues, at, coefficients, prior):
    days, coverage, max_third_shift = {}, Counter(), 0.
    for day, originals, prepared in _days(records, EVALUATE, smaller, prior, wider, venues, at):
        coverage.update(registered=len(originals), input_held=len(originals) - len(prepared))
        projections = {}
        for i, (base, wide, columns, support) in prepared.items():
            check(base.keys() == wide.keys(), 'ROLE_OPPONENT_COMMON_SUPPORT')
            laws = prefix_laws(base, columns, coefficients)
            max_third_shift = max(max_third_shift, *(_conditional_shift(base, law) for law in laws.values()))
            projections[i] = (dict(frozen_462=wide, fixed_106=base, **laws), support)
        scores = {arm: Counter() for arm in ARMS}
        for i, (laws, support) in projections.items():
            truth = _result_key(originals[i])
            if truth is None:
                coverage['result_held'] += 1
                continue
            coverage.update(support, common=1)
            for arm, law in laws.items():
                scores[arm].update(_score(law, truth), n=1)
                ordered = sorted(law, key=lambda ticket: (-law[ticket], ticket))
                scores[arm].update(tri9=int(truth in ordered[:9]), tri12=int(truth in ordered[:12]))
        if scores['fixed_106']['n']:
            days[day.isoformat()] = scores

    overall = {arm: sum((day[arm] for day in days.values()), Counter()) for arm in ARMS}
    n = coverage['common']
    check((n, coverage['registered'], coverage['result_held'], coverage['input_held']) == (2292, 2312, 20, 0)
          and all(scores['n'] == n for scores in overall.values()), 'ROLE_OPPONENT_MAY_DENOMINATOR')
    check(tuple(overall[arm][key] for arm in ARMS[:2] for key in ('tri1', 'ex1')) == (260, 530, 268, 522)
          and max_third_shift < 1e-12, 'ROLE_OPPONENT_BASE_AND_THIRD_BINDING')
    arms = {arm: dict(hits={metric: scores[metric] for metric in RANKS},
                      proper={metric: scores[metric] / n for metric in PROPER_METRICS})
            for arm, scores in overall.items()}
    trial = arms[ARMS[-1]]
    gates = dict(trifecta_one=trial['hits']['tri1'] > max(arms[arm]['hits']['tri1'] for arm in ARMS[:-1]),
                 exacta_one=trial['hits']['ex1'] >= max(arms[arm]['hits']['ex1'] for arm in ARMS[:-1]),
                 proper=all(trial['proper'][key] <= arms['fixed_106']['proper'][key] for key in PROPER_METRICS))
    return dict(arms=arms, coverage=dict(coverage), max_third_given_first_two_shift=max_third_shift,
                gates=gates, advance=all(gates.values()),
                paired={arm: paired_difference(days, ARMS[-1], arm, metrics=(*RANKS, *PROPER_METRICS))
                        for arm in ARMS[:-1]})


def _contract():
    return dict(schema='DT_R1_ROLE_OPPONENT_FIT_V1', model_id=MODEL_ID, preregistration=PREREGISTRATION,
                source_commit=SOURCE_COMMIT, archive_sha256=PINNED_SOURCE_SHA256['keirin.db'],
                fixed_106_sha256=MODEL_SHA, frozen_462_sha256=frozen_source.MODEL_SHA,
                history_jst_days=7, points_scale=POINT_SCALE, role_prior_starts=PRIOR_STARTS,
                free_prior_starts=SHRINK_STARTS, ridge=RIDGE, coefficient_bounds=list(BETA_BOUNDS),
                training_period=list(FIT), training_query=list(FIT_SOURCE))


def _commit(repo):
    return check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()


def fit_run(repo, archive, output):
    start = monotonic()
    check(not output.exists(), 'ROLE_OPPONENT_OUTPUT_EXISTS')
    smaller = load_frozen(repo)
    records, source = _development_archive(archive, day_range=FIT_SOURCE)
    prior = {}
    coefficients, coverage = _learn(records, smaller, prior)
    return write_private_json(output / FIT_FILE, dict(_contract(), code_commit=_commit(repo),
        frozen_at=datetime.now(timezone.utc).isoformat(), fit_seconds=round(monotonic() - start, 6),
        dataset=source, training=coverage, historical_support=_support(prior), coefficients=coefficients))


def score_run(repo, archive, output, fit_sha):
    start = monotonic()
    fitted, report = output / FIT_FILE, output / REPORT_FILE
    check(fitted.is_file() and not fitted.is_symlink() and not report.exists(), 'ROLE_OPPONENT_FROZEN_FILE')
    raw = fitted.read_bytes()
    check(sha256(raw).hexdigest() == fit_sha, 'ROLE_OPPONENT_FIT_SHA')
    artifact = json.loads(raw)
    check(all(artifact.get(key) == value for key, value in _contract().items())
          and artifact['code_commit'] == _commit(repo), 'ROLE_OPPONENT_FIT_CONTRACT')
    coefficients = tuple(_weights(artifact['coefficients'][arm]) for arm in ARMS[2:])
    check(all(len(values) == 2 and all(BETA_BOUNDS[0] <= value <= BETA_BOUNDS[1] for value in values)
              for values in coefficients), 'ROLE_OPPONENT_COEFFICIENTS')
    smaller = load_frozen(repo)
    wider, venues = frozen_source.load_frozen(repo)
    records, source = _development_archive(archive, day_range=EVALUATION_SOURCE)
    prior = {}
    score = _evaluate(records, smaller, wider, venues, artifact['frozen_at'], coefficients, prior)
    return write_private_json(report, dict(schema='DT_R1_ROLE_OPPONENT_DEVELOPMENT_V1',
        study=_contract(), scope='REUSED_DEVELOPMENT_ARCHIVE', code_commit=artifact['code_commit'],
        frozen_fit_sha256=fit_sha, frozen_at=artifact['frozen_at'], fit_seconds=artifact['fit_seconds'],
        training=artifact['training'], fit_dataset=artifact['dataset'], training_history=artifact['historical_support'],
        evaluation_query=list(EVALUATION_SOURCE), evaluation_period=list(EVALUATE),
        evaluation_dataset=source, evaluation_history=_support(prior), evaluation=score,
        evaluation_seconds=round(monotonic() - start, 6), production_promoted=False,
        official_registration_and_precutoff_verified=False, independent_future_races=0))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--score-fit-sha')
    args = parser.parse_args()
    repo, output = Path(__file__).resolve().parents[2], args.output.resolve()
    check(repo not in output.parents and output != repo and args.archive.name == 'keirin.db',
          'ROLE_OPPONENT_PRIVATE_OUTPUT_AND_PINNED_ARCHIVE')
    if args.score_fit_sha:
        result = score_run(repo, args.archive, output, args.score_fit_sha)
    else:
        result = fit_run(repo, args.archive, output)
    print(json.dumps(dict(file=result.name, sha256=sha256(result.read_bytes()).hexdigest())), flush=True)


if __name__ == '__main__':
    main()
