"""Project the Draft #485 line formulas from authenticated prior official cards."""

from collections import Counter, defaultdict
from datetime import timedelta
from itertools import combinations, pairwise
import re

import numpy as np

from research.chatgpt_dt_r1 import official_inputs, order_only_future_candidate
from research.chatgpt_dt_r1.features import FEATURE_NAMES, _bind_feature_input
from research.chatgpt_dt_r1.model import _cars, _verify_feature_binding
from research.chatgpt_dt_r1.official_history import LOOKBACK_DAYS
from research.chatgpt_dt_r1.pipeline import validate_prediction_inputs
from research.chatgpt_dt_r1.policy import checked_day, clock, digest


LINE_RELATIONSHIP_SCOPE = 'OFFICIAL_REGISTRATION_PRIOR_7_JST_DAYS_LINE_HISTORY_V1'
LINE_RELATIONSHIP_NAMES = (
    'line_relationship_role_support', 'line_relationship_role_win_lift',
    'line_relationship_role_top3_lift', 'line_relationship_team_support',
    'line_relationship_team_top3_lift', 'line_relationship_adjacent_support',
    'line_relationship_adjacent_ahead_edge',
)
PRIOR_STARTS = 8


def _need(ok):
    if not ok:
        raise ValueError('DT_R1_OFFICIAL_LINE_RELATIONSHIP_UNVERIFIED')


def _groups(row, cars):
    if row.get('lines_known') is not True or row.get('lines_applicable') is not True:
        return ()
    groups = row['line_groups']
    flattened = [car for group in groups for car in group]
    _need(bool(groups) and all(groups) and len(flattened) == len(cars) and
          all(type(car) is int for car in flattened) and set(flattened) == set(cars) and
          groups == row['published_line_groups'])
    return groups


def _role(index, group):
    return 'solo' if len(group) == 1 else ('leader', 'second', 'rear')[min(index, 2)]


def _weight(n):
    return n / (n + PRIOR_STARTS)


def _rate(stats, outcome):
    return stats[outcome] / stats['starts'] if stats['starts'] else 0.


def _pair(left, right):
    return tuple(sorted((left, right)))


class _LineHistory:
    def __init__(self):
        self.riders = defaultdict(Counter)
        self.roles = defaultdict(Counter)
        self.teammates = defaultdict(Counter)
        self.adjacent = defaultdict(Counter)

    def add(self, groups, ranks):
        for group in groups:
            for index, registration in enumerate(group):
                rank = ranks[registration]
                counts = dict(starts=1, win=int(rank == 1), top3=int(rank <= 3))
                self.riders[registration].update(counts)
                self.roles[registration, _role(index, group)].update(counts)
            for left, right in combinations(group, 2):
                self.teammates[_pair(left, right)].update(
                    starts=1, both_top3=int(ranks[left] <= 3 and ranks[right] <= 3))
            for front, rear in pairwise(group):
                self.adjacent[front, rear].update(starts=1, leader_ahead=int(ranks[front] < ranks[rear]))

    def features(self, group, index):
        registration = group[index]
        personal, role = self.riders[registration], self.roles[registration, _role(index, group)]
        role_starts = role['starts']
        role_support = _weight(role_starts)
        teammate_support = teammate_lift = adjacent_support = adjacent_edge = 0.
        teammate_starts = adjacent_starts = neighbors = 0
        for position, partner in enumerate(group):
            if position == index:
                continue
            pair = self.teammates[_pair(registration, partner)]
            n = pair['starts']
            teammate_starts += n
            teammate_support += _weight(n)
            expected = _rate(personal, 'top3') * _rate(self.riders[partner], 'top3')
            teammate_lift += _weight(n) * (_rate(pair, 'both_top3') - expected)
            if abs(position - index) == 1:
                before = index < position
                front, rear = (registration, partner) if before else (partner, registration)
                adjacent = self.adjacent[front, rear]
                n = adjacent['starts']
                adjacent_starts += n
                adjacent_support += _weight(n)
                adjacent_edge += (1 if before else -1) * _weight(n) * (2 * _rate(adjacent, 'leader_ahead') - 1)
                neighbors += 1
        teammate_count = max(1, len(group) - 1)
        adjacent_count = max(1, neighbors)
        values = (role_support,
                  role_support * (_rate(role, 'win') - _rate(personal, 'win')),
                  role_support * (_rate(role, 'top3') - _rate(personal, 'top3')),
                  teammate_support / teammate_count, teammate_lift / teammate_count,
                  adjacent_support / adjacent_count, adjacent_edge / adjacent_count)
        return values, dict(role=role_starts, teammate=teammate_starts, adjacent=adjacent_starts)


def _complete_ranks(row):
    """Require a unique complete normal finish. Retrospective partials are held."""
    outcomes = row['result_rows']
    n = len(row['riders'])
    if len(outcomes) != n:
        return None
    if any(result['status'] != 'FINISHED' or type(result['rank']) is not int or
           any(result.get(flag) for flag in ('absence', 'cancelled', 'incident')) for result in outcomes):
        return None
    if {result['rank'] for result in outcomes} != set(range(1, n + 1)):
        return None
    return {result['car']: result['rank'] for result in outcomes}


def _target(row, prediction_at):
    order_only_future_candidate._check_projection(row)
    _verify_feature_binding(row, required=True)
    validate_prediction_inputs(row, prediction_at=prediction_at)
    _need(clock(row['available_at']) <= clock(row['source_verified_at']) <=
          clock(row['context_as_of']) == clock(prediction_at))
    cars = _cars(row)
    _need(row['identity_scope'] == official_inputs.IDENTITY_NAMESPACE and
          row['field_size'] == len(cars) and np.isfinite(row['features']).all())
    ids = {}
    for rider in row['riders']:
        registration = rider['official_registration_id']
        _need(type(registration) is str and re.fullmatch(r'(?!000000)[0-9]{6}', registration) is not None and
              rider['identity_status'] == 'OFFICIAL_REGISTRATION_SOURCE_BOUND' and rider['identity_usable'] is True and
              rider['identity_key'] == digest(dict(namespace=official_inputs.IDENTITY_NAMESPACE,
                                                  registration=registration)))
        ids[rider['car']] = registration
    _need(len(set(ids.values())) == len(cars))
    return ids


def augment(base_row, *, prediction_at, history_records, history_verifier):
    """Append seven bound features from an independently admitted seven-day packet.

    This keeps the Draft's formulas but uses only official IDs and complete,
    unique normal finishes from the seven prior JST dates. The original Draft
    population was historical and cumulative. This narrower scope is recorded
    in the bound feature evidence.
    """
    try:
        return _augment(base_row, prediction_at, history_records, history_verifier)
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        raise ValueError('DT_R1_OFFICIAL_LINE_RELATIONSHIP_UNVERIFIED') from None


def _augment(base, prediction_at, history_records, history_verifier):
    target_ids = _target(base, prediction_at)
    day = checked_day(base['day'])
    _need(isinstance(history_records, (tuple, list)) and
          all(day - timedelta(days=LOOKBACK_DAYS) <= checked_day(row['day']) < day for row in history_records))
    history, support = official_inputs._history(history_records, base, prediction_at, history_verifier)
    _need(support == base['history_evidence']['official_support'])
    line_history = _LineHistory()
    eligible_races, latest = 0, None
    for prior in history:
        _need(prior['cohort'] == 'prospective' and prior['pre_cutoff_authenticated'] is True and
              prior['identity_scope'] == official_inputs.IDENTITY_NAMESPACE)
        ids = {rider['car']: rider['official_registration_id'] for rider in prior['riders']}
        _need(not set(target_ids.values()).isdisjoint(ids.values()))
        groups, ranks = _groups(prior, ids), _complete_ranks(prior)
        if groups and ranks:
            line_history.add(([ids[car] for car in group] for group in groups),
                             {ids[car]: rank for car, rank in ranks.items()})
            eligible_races += 1
            latest = prior['day']

    groups = _groups(base, target_ids)
    features = np.zeros((len(target_ids), len(LINE_RELATIONSHIP_NAMES)))
    indexes = {rider['car']: i for i, rider in enumerate(base['riders'])}
    samples = {}
    for group in groups:
        registrations = [target_ids[car] for car in group]
        for index, car in enumerate(group):
            values, samples[str(car)] = line_history.features(registrations, index)
            features[indexes[car]] = values
    provenance = dict(scope=LINE_RELATIONSHIP_SCOPE, latest_earlier_day=latest,
                      eligible_history_races=eligible_races, target_lines_known=bool(groups),
                      per_car_samples=samples)
    return _bind_feature_input(dict(base, features=np.column_stack((base['features'], features)),
        feature_names=FEATURE_NAMES + LINE_RELATIONSHIP_NAMES,
        history_evidence=dict(base['history_evidence'], line_relationship=provenance)))
