"""Earlier-day rider and teammate finish evidence for DT-R1 archive research."""
from __future__ import annotations

from collections import Counter, defaultdict
from itertools import combinations, pairwise

import numpy as np

from .features import FEATURE_NAMES, _bind_feature_input, _digest, _valid_day
from .netkeirin_archive_lineup import PREFECTURES, _card_name

LINE_RELATIONSHIP_SCOPE = 'RETROSPECTIVE_NAME_PERIOD_PREFECTURE_LINE_HISTORY_V1'
LINE_RELATIONSHIP_NAMES = (
    'line_relationship_role_support', 'line_relationship_role_win_lift',
    'line_relationship_role_top3_lift', 'line_relationship_team_support',
    'line_relationship_team_top3_lift', 'line_relationship_adjacent_support',
    'line_relationship_adjacent_ahead_edge',
)
PRIOR_STARTS = 8


def bind_archive_line_identities(record, card):
    """Restore the archive composite without changing the base history identity."""
    if record.get('cohort') != 'retrospective' or record.get('pre_cutoff_authenticated'):
        raise ValueError('RETROSPECTIVE_LINE_IDENTITIES_REQUIRED')
    cars = {rider['car'] for rider in record['riders']}
    if (record['race_id'] != card['race_id'] or len(cars) != len(record['riders'])
            or len(cars) != len(card['riders']) or cars != {rider['car'] for rider in card['riders']}):
        raise ValueError('LINE_IDENTITY_CARD_MISMATCH')
    keys = {}
    for rider in card['riders']:
        name, prefecture = _card_name(rider, card['source'])
        term = str(rider.get('term') or '')
        if name and term.isascii() and term.isdecimal() and 1 <= int(term) <= 199 and prefecture in PREFECTURES:
            keys[rider['car']] = _digest([LINE_RELATIONSHIP_SCOPE, name, term, prefecture])
    counts = Counter(keys.values())
    return dict(record, line_relationship_scope=LINE_RELATIONSHIP_SCOPE, riders=[
        dict(rider, line_relationship_identity=key if (key := keys.get(rider['car'])) and counts[key] == 1 else None)
        for rider in record['riders']
    ])


def _identities(record):
    if (record.get('cohort') != 'retrospective' or record.get('pre_cutoff_authenticated') or
            record.get('line_relationship_scope') != LINE_RELATIONSHIP_SCOPE):
        raise ValueError('RETROSPECTIVE_LINE_IDENTITIES_REQUIRED')
    keys = {rider['car']: rider.get('line_relationship_identity') for rider in record['riders']}
    counts = Counter(key for key in keys.values() if key)
    return {car: key if key and counts[key] == 1 else None for car, key in keys.items()}


def _groups(record, keys):
    if record.get('lines_known') is not True or record.get('lines_applicable') is False:
        return ()
    groups = record.get('line_groups', ())
    flattened = [car for group in groups for car in group]
    if not all(groups) or len(flattened) != len(keys) or set(flattened) != keys.keys():
        raise ValueError('LINE_HISTORY_GROUPS_MUST_PARTITION_ROSTER')
    return groups


def _role(position, size):
    return 'solo' if size == 1 else ('leader', 'second', 'rear')[min(position, 2)]


def _uncertainty_weight(samples):
    return samples / (samples + PRIOR_STARTS)


def _record_finish(stats, rank):
    stats.update(starts=1, win=int(rank == 1), top3=int(rank <= 3))


def _rate(stats, name):
    return stats.get(name, 0) / stats['starts'] if stats.get('starts') else 0.0


def _pair_key(left, right):
    return tuple(sorted((left, right)))


class LineRelationshipHistory:
    """Update completed days once, and derive research features for later cards."""

    def __init__(self):
        self.latest_day = None
        self.roles = defaultdict(Counter)
        self.riders = defaultdict(Counter)
        self.teammates = defaultdict(Counter)
        self.adjacent = defaultdict(Counter)

    def update_day(self, records):
        rows = list(records)
        if not rows:
            return
        day = _valid_day(rows[0]['day'])
        if self.latest_day is not None and day <= self.latest_day:
            raise ValueError('LINE_HISTORY_DAY_ORDER_REQUIRED')
        ids = {row['race_id'] for row in rows}
        if len(ids) != len(rows) or {row['day'] for row in rows} != {day.isoformat()}:
            raise ValueError('LINE_HISTORY_COMPLETED_DAY_REQUIRED')
        completed = []
        for row in rows:
            keys = _identities(row)
            groups = _groups(row, keys)
            outcomes = row.get('result_rows', ())
            if len({out['car'] for out in outcomes}) != len(outcomes):
                raise ValueError('LINE_HISTORY_DUPLICATE_RESULT_CAR')
            ranks = {
                out['car']: out['rank'] for out in outcomes
                if type(out.get('rank')) is int and 1 <= out['rank'] <= len(keys)
                and not (out.get('absence') or out.get('absent') or out.get('cancelled') or out.get('incident'))
            }
            completed.append((keys, groups, ranks))
        for keys, groups, ranks in completed:
            for group in groups:
                for position, car in enumerate(group):
                    key, rank = keys[car], ranks.get(car)
                    if key and rank is not None:
                        _record_finish(self.riders[key], rank)
                        _record_finish(self.roles[key, _role(position, len(group))], rank)
                for left, right in combinations(group, 2):
                    a, b = keys[left], keys[right]
                    first, second = ranks.get(left), ranks.get(right)
                    if a and b and first is not None and second is not None and first != second:
                        self.teammates[_pair_key(a, b)].update(starts=1, both_top3=int(first <= 3 and second <= 3))
                for left, right in pairwise(group):
                    a, b = keys[left], keys[right]
                    first, second = ranks.get(left), ranks.get(right)
                    if a and b and first is not None and second is not None and first != second:
                        self.adjacent[a, b].update(starts=1, leader_ahead=int(first < second))
        self.latest_day = day

    def _features(self, group, index, keys):
        key = keys[group[index]]
        if not key:
            return np.zeros(len(LINE_RELATIONSHIP_NAMES)), (0, 0, 0)
        role = self.roles.get((key, _role(index, len(group))), {})
        personal = self.riders.get(key, {})
        role_starts = role.get('starts', 0)
        role_weight = _uncertainty_weight(role_starts)
        pair_support, joint_lift, pair_starts = 0.0, 0.0, 0
        edge_support, edge, edge_starts, neighbors = 0.0, 0.0, 0, 0
        for place, car in enumerate(group):
            partner = keys[car]
            if place == index or not partner:
                continue
            pair = self.teammates.get(_pair_key(key, partner), {})
            n = pair.get('starts', 0)
            weight = _uncertainty_weight(n)
            expected = _rate(personal, 'top3') * _rate(self.riders.get(partner, {}), 'top3')
            pair_support += weight
            joint_lift += weight * (_rate(pair, 'both_top3') - expected)
            pair_starts += n
            if abs(place - index) == 1:
                leader, follower = (key, partner) if index < place else (partner, key)
                ahead = self.adjacent.get((leader, follower), {})
                n = ahead.get('starts', 0)
                weight = _uncertainty_weight(n)
                edge_support += weight
                direction = 1 if index < place else -1
                edge += direction * weight * (2 * _rate(ahead, 'leader_ahead') - 1)
                edge_starts += n
                neighbors += 1
        teammates = max(1, len(group) - 1)
        adjacent = max(1, neighbors)
        values = [role_weight,
                  role_weight * (_rate(role, 'win') - _rate(personal, 'win')),
                  role_weight * (_rate(role, 'top3') - _rate(personal, 'top3')),
                  pair_support / teammates, joint_lift / teammates, edge_support / adjacent, edge / adjacent]
        return values, (role_starts, pair_starts, edge_starts)

    def augment(self, row):
        keys = _identities(row)
        day = _valid_day(row['day'])
        if self.latest_day is not None and self.latest_day >= day:
            raise ValueError('LINE_HISTORY_MUST_PRECEDE_TARGET_DAY')
        if tuple(row.get('feature_names', ())) != FEATURE_NAMES:
            raise ValueError('LINE_HISTORY_CORE_FEATURES_REQUIRED')
        indexes = {rider['car']: index for index, rider in enumerate(row['riders'])}
        features = np.zeros((len(keys), len(LINE_RELATIONSHIP_NAMES)))
        samples = {}
        for group in _groups(row, keys):
            for index, car in enumerate(group):
                values, counts = self._features(group, index, keys)
                features[indexes[car]] = values
                samples[str(car)] = dict(zip(('role', 'teammate', 'adjacent'), counts, strict=True))
        evidence = dict(row['history_evidence'], line_relationship={
            'scope': LINE_RELATIONSHIP_SCOPE,
            'latest_earlier_day': self.latest_day.isoformat() if self.latest_day else None,
            'per_car_samples': samples,
        })
        return _bind_feature_input(dict(row, features=np.column_stack([row['features'], features]),
                                        feature_names=FEATURE_NAMES + LINE_RELATIONSHIP_NAMES,
                                        history_evidence=evidence))
