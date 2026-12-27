"""Read-only paired study of shared and venue-specific opening priors at 500 m."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from hashlib import file_digest, sha256
import json
from math import fsum, log
from pathlib import Path
import re
import sqlite3
from statistics import mean
from subprocess import check_output
from time import perf_counter

import numpy as np

from race_ai.gorical import model, replay


CODE = '12c43853b48fc9241d519f512da633d96a367eb5'
CODE_TREE = '100bba854edd21f55ff24183fcf453e3c99290ba'
INPUT_SHA256 = (
    '1bdad22b9744c9c5563f7bb1af31875170a3e6b7f4b0dd73fba8f98d645d8fc4',
    'd915560877493816b90df8bcd5e7bdef45557f57100b4cd40a3d017cd959334d',
)
WINDOWS = {'fit': ('20251001', '20260630'), 'tune': ('20260701', '20260922'),
           'evaluation': ('20260925', '20261122')}
VENUES = {'24': 'Utsunomiya', '25': 'Omiya'}
SEEDS = {'registered': 0, 'sensitivity': 0x6A09E667F3BCC909}
ARMS = ('current_opening', 'pooled_500m', 'venue_only', 'venue_shrunk')
SHRINKAGE_GRID = (8, 24, 64)
TICKET = re.compile(r'([1-9])\s*[-－–→]\s*([1-9])\s*[-－–→]\s*([1-9])')
RANK = re.compile(r'[1-9]')


@dataclass(frozen=True)
class Race:
    day: date
    venue: str
    number: int
    cars: tuple
    finish: tuple
    s_marker: int | None

    @property
    def race_id(self):
        return f'{self.day:%Y%m%d}{self.venue}{self.number:02}'


def digest_file(path):
    with path.open('rb') as file:
        return file_digest(file, 'sha256').hexdigest()


def grouped(connection, sql, bounds):
    grouped_rows = defaultdict(list)
    for day, venue, number, *row in connection.execute(sql, bounds):
        grouped_rows[day, venue, number].append(row)
    return grouped_rows


def cohort(path, window):
    """Read only registered fields and reject uncertain finish or payout evidence."""
    bounds = WINDOWS[window]
    selector = "WHERE venue_code IN ('24','25') AND race_date BETWEEN ? AND ?"
    standings = Counter()
    races = []
    uri = path.resolve().as_uri() + '?mode=ro&immutable=1'
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute('PRAGMA query_only=ON')
        keys = connection.execute('SELECT race_date, venue_code, rno FROM races ' + selector +
                                  ' AND is_girls = 0 ORDER BY race_date, venue_code, rno', bounds).fetchall()
        entries = grouped(connection, 'SELECT race_date, venue_code, rno, kumiban FROM entries ' + selector, bounds)
        results = grouped(connection, 'SELECT race_date, venue_code, rno, kumiban, rank, is_incident, sb_mark '
                          'FROM results ' + selector, bounds)
        payouts = grouped(connection, 'SELECT race_date, venue_code, rno, combination, payout FROM payouts ' +
                          selector + " AND bet_type = '3連単'", bounds)
    if len(set(keys)) != len(keys):
        raise ValueError('Duplicate venue/date/race keys')
    for key in keys:
        roster = tuple(sorted(car for car, in entries[key]))
        expected = set(roster)
        if len(roster) not in (7, 9) or len(expected) != len(roster) or min(roster) < 1 or max(roster) > 9:
            standings['unsupported_roster'] += 1
            continue
        result = results[key]
        if len(result) != len(roster) or {row[0] for row in result} != expected:
            standings['result_roster_disagreement'] += 1
            continue
        if any(incident != 0 or type(rank) is not str or not RANK.fullmatch(rank.strip())
               for _, rank, incident, _ in result):
            standings['incident_or_unordered_finish'] += 1
            continue
        ordered = sorted((int(rank), car) for car, rank, _, _ in result)
        if [rank for rank, _ in ordered] != list(range(1, len(roster) + 1)):
            standings['incident_or_unordered_finish'] += 1
            continue
        finish = tuple(car for _, car in ordered)
        paid = payouts[key]
        if len(paid) != 1 or type(paid[0][1]) is not int or paid[0][1] <= 0:
            standings['payout_unavailable_or_ambiguous'] += 1
            continue
        combination = paid[0][0]
        match = TICKET.fullmatch(combination.strip()) if type(combination) is str else None
        if not match or tuple(map(int, match.groups())) != finish[:3]:
            standings['payout_disagreement'] += 1
            continue
        markers = [car for car, _, _, mark in result if (mark or '').strip().upper() in ('S', 'SB')]
        label = markers[0] if len(markers) == 1 else None
        standings['s_marker_eligible' if label else 's_marker_missing_or_ambiguous'] += 1
        day, venue, number = key
        races.append(Race(date.fromisoformat(day), venue, number, roster, finish, label))
    assert len(races) == standings['s_marker_eligible'] + standings['s_marker_missing_or_ambiguous']
    assert sum(standings.values()) == len(keys)
    return races, dict(standings)


class Priors:
    """Opening-mark probabilities, smoothed against uniform-opportunity exposure."""

    def __init__(self, fit):
        self.exposure = defaultdict(Counter)
        self.marked = Counter()
        self.hits = defaultdict(Counter)
        for race in fit:
            if race.s_marker is None:
                continue
            field = len(race.cars)
            for key in ((race.venue, field), ('ALL', field)):
                self.marked[key] += 1
                self.hits[key][race.s_marker] += 1
                self.exposure[key].update(race.cars)

    def distribution(self, venue, cars):
        key = (venue, len(cars))
        prior = np.array([(self.hits[key][car] + .5) /
                          (self.exposure[key][car] / len(cars) + .5) for car in cars])
        return prior / prior.sum()

    def shrink(self, race, amount):
        other, = VENUES.keys() - {race.venue}
        local = self.distribution(race.venue, race.cars)
        shared = self.distribution(other, race.cars)
        support = self.marked[race.venue, len(race.cars)]
        return (support * local + amount * shared) / (support + amount)

    def select_amount(self, tune):
        marked = [race for race in tune if race.s_marker is not None]
        if not marked:
            raise ValueError('The tuning cohort has no usable S marks')
        losses = {amount: fsum(-log(self.shrink(race, amount)[race.cars.index(race.s_marker)])
                              for race in marked) / len(marked) for amount in SHRINKAGE_GRID}
        return min(losses, key=lambda amount: (losses[amount], amount)), losses


def measure(race, priors, amount, config):
    """Build the same car-only card for all arms; the outcome is only for scoring."""
    card, clock = model._card(dict(race_id=race.race_id, scope='SECONDARY_ARCHIVE_OPENING_TRANSFER',
        cutoff_at=replay._boundary(race.day), context=dict(venue=race.venue, lap_m=500),
        entrants=[dict(number=car, rider_id=f'race:{race.race_id}:{car}') for car in race.cars]))
    state = model._rider_state(card, [], clock, config)
    prior_tables = dict(pooled_500m=priors.distribution('ALL', race.cars),
                        venue_only=priors.distribution(race.venue, race.cars), venue_shrunk=priors.shrink(race, amount))
    tendency = np.array([state[car]['early_tendency'] for car in race.cars])
    offsets = {'current_opening': None}
    for arm, prior in prior_tables.items():
        assert len(prior) == len(race.cars) and np.all(prior > 0) and np.isclose(prior.sum(), 1)
        offsets[arm] = np.log(prior) - 2 * tendency
    seed = replay.seed_for(race.race_id)
    measured = {}
    for name, salt in SEEDS.items():
        arms = {}
        for arm, offset in offsets.items():
            orders, *_ = model._motion_batch(card, state, config, np.random.default_rng(seed ^ salt),
                                             config.trials, initial_logit_offsets=offset)
            finish = orders[-1]
            scores = dict(trifecta=replay.race_metrics(model._distribution(finish, race.cars, 3), race.finish[:3]),
                          winner=replay.race_metrics(model._probability_table(finish, race.cars)['leader'], race.finish[:1]))
            if race.s_marker is not None:
                table = model._probability_table(orders[0], race.cars)['leader']
                scores['s_marker'] = replay.race_metrics(table, (race.s_marker,))
            arms[arm] = scores
        measured[name] = arms
    assert tuple(measured) == tuple(SEEDS) and all(tuple(arms) == ARMS for arms in measured.values())
    return measured


def aggregate(evaluation, priors, amount, config):
    scores = defaultdict(list)
    paired = defaultdict(lambda: defaultdict(list))
    admitted = Counter()
    contrasts = ((arm, 'current_opening') for arm in ARMS[1:])
    contrasts = tuple(contrasts) + (('venue_shrunk', 'pooled_500m'), ('venue_shrunk', 'venue_only'))
    for race in evaluation:
        try:
            races = measure(race, priors, amount, config)
        except ValueError as error:
            if str(error) != 'GORICAL_MOTION_CHECKPOINT_UNREACHABLE_WITHIN_STEP_BUDGET':
                raise
            admitted['model_crossing_held'] += 1
            continue
        admitted['races'] += 1
        admitted[f'venue_{race.venue}'] += 1
        admitted['s_marker'] += race.s_marker is not None
        for seed, arms in races.items():
            for arm, metrics in arms.items():
                for label, values in metrics.items():
                    for venue in ('ALL', race.venue):
                        scores[seed, arm, venue, label].append(values)
        for left, right in contrasts:
            for label in ('trifecta', 'winner', 's_marker'):
                if label == 's_marker' and race.s_marker is None:
                    continue
                for metric in ('hit1', 'hit4', 'log_loss', 'brier'):
                    delta = mean(arms[left][label][metric] - arms[right][label][metric] for arms in races.values())
                    paired[left, right, label, metric][race.day].append((delta, 0))
    if not admitted['races']:
        raise ValueError('No complete paired evaluation cases')
    assert len(evaluation) == admitted['races'] + admitted['model_crossing_held']
    for venue, n in (('ALL', admitted['races']), *((v, admitted[f'venue_{v}']) for v in VENUES)):
        assert all(len(scores[seed, arm, venue, 'trifecta']) == n for seed in SEEDS for arm in ARMS)
    by_seed = defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))
    for (seed, arm, venue, label), rows in scores.items():
        if rows:
            by_seed[seed][arm][venue][label] = replay._summarize(rows)
    intervals = {}
    for (left, right, label, metric), days in paired.items():
        intervals[f'{left}_minus_{right}.{label}.{metric}'] = dict(
            mean=mean(step[0] for values in days.values() for step in values),
            day_block_ci95=replay.paired_day_interval(days), days=len(days))
    return dict(admitted), by_seed, intervals


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--train-archive', required=True, type=Path)
    parser.add_argument('--evaluation-archive', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    start = perf_counter()
    tree = check_output(['git', 'rev-parse', 'HEAD^{tree}'], text=True).strip()
    if tree != CODE_TREE:
        raise ValueError('The study requires the registered GORICAL engine tree')
    ids = tuple(map(digest_file, (args.train_archive, args.evaluation_archive)))
    if ids != INPUT_SHA256:
        raise ValueError('The two archives must match the preregistered digests')
    fit, fit_coverage = cohort(args.train_archive, 'fit')
    tune, tune_coverage = cohort(args.train_archive, 'tune')
    evaluation, evaluation_coverage = cohort(args.evaluation_archive, 'evaluation')
    assert (len(fit), len(tune), len(evaluation)) == (778, 183, 217)
    assert (fit_coverage['s_marker_eligible'], tune_coverage['s_marker_eligible'],
            evaluation_coverage['s_marker_eligible']) == (760, 183, 216)
    assert max(r.day for r in fit) < min(r.day for r in tune) < max(r.day for r in tune) < min(r.day for r in evaluation)
    assert not ({r.race_id for r in fit + tune} & {r.race_id for r in evaluation})
    priors = Priors(fit)
    amount, losses = priors.select_amount(tune)
    config = model.SimulationConfig(trials=1000, max_trials=1000)
    admitted, by_seed, intervals = aggregate(evaluation, priors, amount, config)
    report = dict(schema='GORICAL_500M_CROSS_VENUE_OPENING_RETROSPECTIVE_V1', code_commit=CODE,
                  code_tree=tree, script_sha256=digest_file(Path(__file__)), archive_sha256=ids,
                  windows=WINDOWS, venues=VENUES, lap_m=500, scope='SECONDARY_ARCHIVE_RETROSPECTIVE',
                  prospective_evaluation_races=0, identified_rider_history_inputs=0, race_day_cutoff_verified=False,
                  kochi_races=0, operational_model_changed=False, registered_primary='trifecta.hit1',
                  fit_coverage=fit_coverage, tune_coverage=tune_coverage, evaluation_coverage=evaluation_coverage,
                  study_races=dict(fit=len(fit), tune=len(tune), evaluation=len(evaluation)),
                  field_sizes={name: dict(Counter(len(r.cars) for r in rows))
                               for name, rows in (('fit', fit), ('tune', tune), ('evaluation', evaluation))},
                  evaluation_days=len(set(r.day for r in evaluation)), seed_recipe=SEEDS,
                  shrinkage_tuning_log_loss=losses, shrinkage_selected=amount, trials=config.trials,
                  paired_evaluation=admitted, by_seed=by_seed, day_block_differences=intervals,
                  elapsed_seconds=round(perf_counter() - start, 3))
    raw = (json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + '\n').encode()
    with args.output.open('xb') as output:
        output.write(raw)
    print(json.dumps(dict(report_sha256=sha256(raw).hexdigest(), races=admitted['races'],
                          days=report['evaluation_days'], shrinkage=amount, elapsed_seconds=report['elapsed_seconds']),
                     sort_keys=True))


if __name__ == '__main__':
    main()
