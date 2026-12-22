"""Additional DT-R1 rider information from matched, strictly earlier archive days."""
from collections import defaultdict, deque
from itertools import groupby
from math import fsum, log1p

import numpy as np

from .abilities import CORE, PREFIX as ABILITY_PREFIX, augment_abilities
from .agari import AGARI_NAMES, CONTEXT_PREFIX, augment_agari
from .data import PINNED_SOURCE_SHA256
from .features import FEATURE_INDEX, FEATURE_NAMES, FeatureBuilder, _bind_feature_input, _history_key, _valid_day
from .model import _verify_feature_binding
from .rider_line_history import LINE_RELATIONSHIP_NAMES, LineRelationshipHistory, _groups


PROFILE_WINDOWS = (90, 365, 1095)
PROFILE_MARKS = ('s_rate', 's_count', 'b_rate', 'b_count', 'escape_wins', 'makuri_wins',
                 'sashi_wins', 'mark_wins', 'tactic_count')
PROFILE_NAMES = tuple('history_profile_' + name for name in (
    *(f'{stat}_{days}d' for days in PROFILE_WINDOWS for stat in ('form', 'top3', 'count')),
    'opponent_strength', 'opponent_strength_vs_field',
    'teammate_strength_vs_field', 'predecessor_strength_gap', *PROFILE_MARKS,
))
RELATIONSHIP_LAYOUT = FEATURE_NAMES + LINE_RELATIONSHIP_NAMES
ARCHIVE_PROFILE_LAYOUT = (RELATIONSHIP_LAYOUT + tuple(n for n in AGARI_NAMES if not n.startswith(CONTEXT_PREFIX))
                          + tuple(ABILITY_PREFIX + n for n in CORE) + PROFILE_NAMES)


class ArchiveRiderProfile:
    def __init__(self):
        from .rider_strength_study import PairStrength

        self.opponents = PairStrength()
        self.markers = defaultdict(lambda: deque(maxlen=30))

    def update_day(self, day, records):
        """Use result-side evidence only after the full race day was forecast."""
        day = _valid_day(day)
        for row in records:
            if row['day'] != day.isoformat() or row.get('cohort') != 'retrospective':
                raise ValueError('ARCHIVE_PROFILE_REQUIRES_MATCHED_EARLIER_DAY')
        additions = []
        for row in records:
            receipt = row.get('archive_personal_result')
            if not receipt:
                continue
            cars = {r['car'] for r in row['riders']}
            if receipt['source_sha256'] not in PINNED_SOURCE_SHA256.values():
                raise ValueError('ARCHIVE_PROFILE_UNEXPECTED_RESULT_SOURCE')
            s_car, b_car = receipt['s_car'], receipt['b_car']
            tactic = receipt['winner_tactic']
            if ((s_car is not None and s_car not in cars) or (b_car is not None and b_car not in cars)
                or (tactic is not None and (not row.get('top3') or type(tactic) is not int or not 0 <= tactic < 4))):
                raise ValueError('ARCHIVE_PROFILE_RESULT_ROSTER_MISMATCH')
            observed = {o['car'] for o in row.get('result_rows', ())
                        if not (o.get('absence') or o.get('cancelled'))
                        and (o.get('rank') is not None or o.get('incident'))}
            if any(car is not None and car not in observed for car in (s_car, b_car)):
                raise ValueError('ARCHIVE_PROFILE_MARKER_NOT_FROM_STARTER')
            for rider in row['riders']:
                key, car = _history_key(rider), rider['car']
                if key and car in observed:
                    additions.append((key, (None if s_car is None else int(car == s_car),
                                            None if b_car is None else int(car == b_car),
                                            None if tactic is None else tactic if car == row['top3'][0] else -1)))
        self.opponents.update_day(day, records)
        for key, marks in additions:
            self.markers[key].append(marks)

    def augment(self, row, earlier_races):
        if tuple(row['feature_names']) != RELATIONSHIP_LAYOUT or row.get('cohort') != 'retrospective':
            raise ValueError('ARCHIVE_PROFILE_REQUIRES_RELATIONSHIP_FEATURES')
        day = _valid_day(row['day'])
        if self.opponents.last_day is not None and self.opponents.last_day >= day:
            raise ValueError('ARCHIVE_PROFILE_HISTORY_MUST_PRECEDE_RACE_DAY')
        _verify_feature_binding(row, required=True)
        keys = [_history_key(r) for r in row['riders']]
        indexes = {r['car']: index for index, r in enumerate(row['riders'])}
        individual = [self.opponents.strength(key, day) for key in keys]
        average = fsum(individual) / max(1, len(individual))
        extra = []
        history_columns = row['features'].copy()
        for i, key in enumerate(keys):
            past = [(int((day - r['date']).days), r['form'], r['rank'])
                    for r in earlier_races.get(key, ()) if r['rank'] is not None and r['date'] < day]
            features = []
            for window in PROFILE_WINDOWS:
                observed = [(form, rank) for age, form, rank in past if age <= window]
                count = len(observed)
                features.extend((fsum(form for form, _ in observed) / max(1, count),
                                 sum(rank <= 3 for _, rank in observed) / max(1, count), log1p(count)))
            s_marks, b_marks, tactics = ([], [], [])
            for s, b, tactic in self.markers.get(key, ()):
                for values, item in ((s_marks, s), (b_marks, b), (tactics, tactic)):
                    if item is not None:
                        values.append(item)
            s_rate = sum(s_marks) / max(1, len(s_marks))
            b_rate = sum(b_marks) / max(1, len(b_marks))
            if b_marks:
                history_columns[i, FEATURE_INDEX['history_b_rate']] = b_rate
                history_columns[i, FEATURE_INDEX['history_sb_missing']] = 0.
            if s_marks:
                history_columns[i, FEATURE_INDEX['history_s_rate']] = s_rate
            features.extend((individual[i], individual[i] - average, 0., 0., s_rate, log1p(len(s_marks)),
                             b_rate, log1p(len(b_marks)), *(tactics.count(t) / max(1, len(tactics))
                             for t in range(4)), log1p(len(tactics))))
            extra.append(features)
        offset = len(PROFILE_WINDOWS) * 3 + 2
        for group in _groups(row, indexes):
            members = [indexes[car] for car in group]
            for position, rider in enumerate(members):
                if len(members) > 1:
                    extra[rider][offset] = fsum(individual[p] for p in members if p != rider) / (len(members)-1) - average
                if position:
                    extra[rider][offset + 1] = individual[rider] - individual[members[position-1]]
        prepared = _bind_feature_input(dict(row, features=history_columns))
        with_abilities = augment_abilities(augment_agari([prepared]))[0]
        lookups = {name: i for i, name in enumerate(with_abilities['feature_names'])}
        keep = [lookups[name] for name in ARCHIVE_PROFILE_LAYOUT[:-len(PROFILE_NAMES)]]
        values = np.asarray(extra, dtype=float).reshape(len(keys), len(PROFILE_NAMES))
        return _bind_feature_input(dict(with_abilities,
            features=np.column_stack((with_abilities['features'][:, keep], values)),
            feature_names=ARCHIVE_PROFILE_LAYOUT,
            feature_version=with_abilities['feature_version'] + '+archive-personal-v1'))


def archived_profile_target(row, history):
    """Rebuild an archived target without materializing prior feature matrices."""
    base, lines, profile = FeatureBuilder(), LineRelationshipHistory(), ArchiveRiderProfile()
    ordered = sorted(history, key=lambda race: (race['day'], race['race_id']))
    for day, races in groupby(ordered, key=lambda race: race['day']):
        if day >= row['day']:
            raise ValueError('ARCHIVE_PROFILE_HISTORY_MUST_PRECEDE_RACE_DAY')
        completed = list(races)
        base.update_day(completed)
        if any(race.get('line_relationship_scope') or race.get('lines_known') for race in completed):
            lines.update_day(completed)
        profile.update_day(day, completed)
    return profile.augment(lines.augment(base.transform(row)), base.history)
