"""Build a source-attributed account from one matched KEIRIN card and result."""

from collections import Counter, defaultdict
from datetime import date
import re


METHODS = {'逃', '捲', '差', 'マ'}
MOVEMENT_PHASES = ('INITIAL', 'BELL', 'FINAL_HOME', 'FINAL_BACK', 'FOURTH_CORNER', 'GOAL')
_PHASE_ORDER = {phase: index / 5 for index, phase in enumerate(MOVEMENT_PHASES)}
_PHASE_ORDER.update(RED_BOARD=.1, FINAL_CORNER=_PHASE_ORDER['FOURTH_CORNER'])
_ATTACKS = ('KAMASHI', 'TSUPPARI')
_REPORT_MOVES = {*_ATTACKS, 'MAKURI', 'BANTE_MAKURI', 'TOBITSUKI', 'OSAE'}
_RESPONSES = ('resisted', 'yielded', 'countered')
_RESPONSE_TRIGGERS = ('KAMASHI', 'TSUPPARI', 'MAKURI', 'OSAE', 'OTHER')
_FOLLOW_TIMINGS = ('follow_held_phase', 'follow_lost_phase')
_POSITION_KEYS = tuple(f'{phase.lower()}_position' for phase in MOVEMENT_PHASES)
_CHANGE_KEYS = tuple(f'{phase.lower()}_position_change' for phase in MOVEMENT_PHASES[1:])
_TIMING_KEYS = tuple(f'{kind.lower()}_timing' for kind in _ATTACKS)
MOVEMENT_FEATURES = (
    *(f'motion_{key}{suffix}' for key in (*_POSITION_KEYS, *_CHANGE_KEYS) for suffix in ('', '_support')),
    'motion_documented_kamashi', 'motion_documented_tsuppari', 'motion_documented_action_support',
    *(f'motion_{key}{suffix}' for key in _TIMING_KEYS for suffix in ('', '_support')),
    'motion_follow_role', 'motion_follow_role_support', 'motion_follow_predecessor',
    'motion_follow_predecessor_support',
    *(f'motion_{key}{suffix}' for key in _FOLLOW_TIMINGS for suffix in ('', '_support')),
    *(f'motion_response_{outcome}' for outcome in _RESPONSES), 'motion_response_support',
    'motion_response_rival_retained', 'motion_response_rival_support',
    'motion_response_phase', 'motion_response_phase_support',
    *(f'motion_response_to_{kind.lower()}{suffix}' for kind in _RESPONSE_TRIGGERS for suffix in ('', '_support')),
)


def _checkpoint(cars, source):
    if not cars:
        return {'state': 'unobserved', 'cars': [], 'source': None}
    return {'state': 'observed', 'cars': list(cars), 'source': source}


def analyze_race(card, result, starter_names, *, registered=None, recorded_s=None, recorded_b=None,
                 visual_back=None, corner_pair=(), deciding_method=None, report=None):
    """Use settled results and reviewed phase facts for retrospective explanation."""
    race, day, fingerprint = (card[k] for k in ('race_id', 'day', 'input_sha256'))
    if (race, day, fingerprint) != (result['race_id'], result['day'], result['input_sha256']):
        raise ValueError('RACE_INPUT_MISMATCH')
    if not re.fullmatch(r'[0-9]{12}', race) or date.fromisoformat(day).strftime('%Y%m%d') != race[:8]:
        raise ValueError('RACE_DATE_MISMATCH')
    cars = [row['car'] for row in card['riders']]
    field = set(cars)
    if (not 3 <= len(cars) <= 9 or len(field) != len(cars) or field != set(starter_names)
            or any(type(car) is not int or not 1 <= car <= 9 for car in cars)):
        raise ValueError('RACE_CARD_ROSTER')
    registered = registered or {}
    if (not registered.keys() <= field or any(not isinstance(k, str) or not re.fullmatch(r'[0-9]{6}', k)
                                               or k == '000000' for k in registered.values())
            or len(set(registered.values())) != len(registered)):
        raise ValueError('RACE_REGISTERED_IDENTITY')
    outcomes = {row['car']: row for row in result['result_rows']}
    if len(outcomes) != len(result['result_rows']) or not outcomes.keys() <= field:
        raise ValueError('RACE_RESULT_ROSTER')

    riders = []
    active = set()
    nonstarters = set()
    winners = []
    for car in sorted(cars):
        outcome = outcomes.get(car)
        rank = None if outcome is None else outcome.get('rank')
        inactive = bool(outcome and (outcome.get('absent') or outcome.get('absence') or outcome.get('cancelled')))
        if rank is not None and (type(rank) is not int or not 1 <= rank <= 9 or inactive):
            raise ValueError('RACE_FINISH_RANK')
        incident = bool(outcome and outcome.get('incident'))
        started = False if inactive else True if rank is not None or incident else None
        if started:
            active.add(car)
        if started is False:
            nonstarters.add(car)
        if rank == 1:
            winners.append(car)
        riders.append(dict(car=car, name=starter_names[car], registration=registered.get(car),
                           started=started, finish_rank=rank, result_incident=incident))

    reported = tuple(car for car in (recorded_s, recorded_b, visual_back) if car is not None)
    phase_cars = reported + tuple(corner_pair)
    if (len(set(corner_pair)) != len(corner_pair)
            or any(type(car) is not int or car not in field - nonstarters for car in phase_cars)):
        raise ValueError('RACE_OBSERVATION_CARS')
    finish = tuple(result.get('finish') or ())
    official_places = sorted((row['finish_rank'], row['car']) for row in riders
                             if row['finish_rank'] is not None)
    ranks = [rank for rank, _ in official_places]
    ordered_finish = tuple(car for _, car in official_places)
    finish_conflict = bool(finish and (len(set(ranks)) != len(ranks) or finish != ordered_finish))
    checkpoints = {
        'INITIAL': _checkpoint((recorded_s,) if recorded_s is not None else (), 'result_S_marker'),
        'BELL': _checkpoint((), None),
        'FINAL_HOME': _checkpoint((), None),
        'FINAL_BACK': _checkpoint((), None),
        'FOURTH_CORNER': _checkpoint(corner_pair, 'reviewed_video'),
        'GOAL': (_checkpoint(finish, 'matched_archive_result') if not finish_conflict else
                 {'state': 'conflicting', 'cars': [], 'source': 'matched_archive_result'}),
    }
    if visual_back is not None and recorded_b is not None and recorded_b != visual_back:
        checkpoints['FINAL_BACK'] = {'state': 'conflicting', 'cars': [],
                                     'source': 'result_B_marker_and_reviewed_video'}
    elif visual_back is not None:
        checkpoints['FINAL_BACK'] = _checkpoint((visual_back,), 'reviewed_video')
    elif recorded_b is not None:
        checkpoints['FINAL_BACK'] = _checkpoint((recorded_b,), 'result_B_marker')

    events = []
    if corner_pair and checkpoints['FINAL_BACK']['state'] == 'observed' and visual_back is not None:
        if corner_pair[0] == visual_back:
            events.append(dict(kind='BACK_LEAD_RETAINED_AT_CORNER', cars=[visual_back], source='reviewed_video'))
        else:
            events.append(dict(kind='LEAD_CHANGED_BY_CORNER', cars=[visual_back, corner_pair[0]], source='reviewed_video'))
        if len(winners) == 1 and corner_pair[0] != winners[0]:
            events.append(dict(kind='WINNER_DIFFERED_FROM_CORNER_LEADER', cars=[corner_pair[0], winners[0]],
                               source='reviewed_video_and_result'))
    if report is not None and (report.get('race_id'), report.get('day')) != (race, day):
        raise ValueError('RACE_REPORT_MISMATCH')
    report_actions = [] if report is None else report['events']
    if any(type(action['car']) is not int or action['car'] not in active for action in report_actions):
        raise ValueError('RACE_REPORT_ROSTER')
    if outcomes and all(row.get('cancelled') for row in outcomes.values()):
        result_state = 'cancelled'
    elif not finish_conflict and (finish or (winners and all(rider['started'] is not None for rider in riders))):
        result_state = 'resolved'
    else:
        result_state = 'partially_observed' if active else 'unobserved'
    return dict(
        race_id=race, race_date=day, result_state=result_state, riders=riders, winners=winners,
        meeting_grade=card.get('meeting_grade'), race_type=card.get('race_type'),
        published_line_groups=card['line_groups'] if card.get('lines_known') else None,
        deciding_method=deciding_method if len(winners) == 1 and deciding_method in METHODS else None,
        checkpoints=checkpoints, pace_events=events, report_actions=report_actions,
        report_source=None if report is None else {
            'url': report['source_url'], 'sha256': report['source_sha256']
        }, archived_card_sha256=fingerprint,
    )


class RiderLeadOutcomes:
    """Track the two observed lead-to-win rates by stable historical rider identity."""

    def __init__(self):
        self._by_identity = (defaultdict(Counter), defaultdict(Counter))
        self._population = (Counter(), Counter())
        self.last_day = ''

    def features(self, day, identity):
        if day <= self.last_day:
            raise ValueError('lead-outcome features require prior race days')
        values = []
        for season, population in zip(self._by_identity, self._population, strict=True):
            record = season.get(identity)
            if not record:
                values.append(0.0)
                continue
            prior = (1 + population['wins']) / (2 + population['leads'])
            values.append((record['wins'] - record['leads'] * prior) / (4 + record['leads']))
        return tuple(values)

    def counts(self):
        return tuple(dict(total, riders=len(riders)) for total, riders in
                     zip(self._population, self._by_identity, strict=True))

    def update_day(self, day, races):
        if day <= self.last_day:
            raise ValueError('lead-outcome results require a new race day')
        for back_identity, corner_identity, winner_identity in races:
            if not winner_identity:
                continue
            for identity, riders, population in zip((back_identity, corner_identity),
                    self._by_identity, self._population, strict=True):
                if not identity:
                    continue
                won = int(identity == winner_identity)
                riders[identity].update(leads=1, wins=won)
                population.update(leads=1, wins=won)
        self.last_day = day


def _line_slots(lines):
    return {car: (group, role, line[role - 1] if role else None)
            for group, line in enumerate(lines or ()) for role, car in enumerate(line)}


def _positions(account):
    # An official S flag does not identify the full initial order.
    return {phase: {car: index for index, car in enumerate(point['cars'], 1)}
            for phase, point in account['checkpoints'].items()
            if point['state'] == 'observed' and point['source'] != 'result_S_marker'}


def _checked_positions(account, review, active, known):
    if (review['race_id'], review['day']) != (account['race_id'], account['race_date']):
        raise ValueError('MOVEMENT_RACE_MISMATCH')
    bound = {int(car): registration for car, registration in review['registrations'].items()}
    registered = {rider['car']: rider.get('registration_reference', rider['registration'])
                  for rider in account['riders']}
    if any(car not in active or reg is None or reg != registered.get(car) for car, reg in bound.items()):
        raise ValueError('MOVEMENT_ROSTER_MISMATCH')
    positions = {phase: dict(ranks) for phase, ranks in known.items()}
    for phase, values in review['positions'].items():
        if phase not in MOVEMENT_PHASES or account['checkpoints'][phase]['state'] == 'conflicting':
            raise ValueError('MOVEMENT_PHASE_CONFLICT')
        observed = {int(car): rank for car, rank in values.items()}
        prior = positions.get(phase, {})
        combined = {**prior, **observed}
        if (not observed.keys() <= bound.keys() or len(combined) != len(set(combined.values()))
                or any(type(rank) is not int or not 1 <= rank <= len(active)
                       or car in prior and rank != prior[car] for car, rank in observed.items())):
            raise ValueError('MOVEMENT_POSITION_CONFLICT')
        positions[phase] = combined
    for key, peer in (('contacts', 'target'), ('responses', 'opponent')):
        for row in review[key]:
            if (type(row['car']) is not int or type(row[peer]) is not int or row['car'] == row[peer]
                    or not {row['car'], row[peer]} <= bound.keys()
                    or row['phase'] is not None and row['phase'] not in _PHASE_ORDER):
                raise ValueError('MOVEMENT_EPISODE_UNBOUND')
            if key == 'contacts' and 'line_at_event' in row:
                line = row['line_at_event']
                if (not isinstance(line, list) or len(line) not in (2, 3)
                        or any(type(car) is not int or car not in bound for car in line)
                        or len(set(line)) != len(line) or line[-2:] != [row['target'], row['car']]):
                    raise ValueError('MOVEMENT_CONTACT_LINE_UNBOUND')
    return positions


class RiderMovementHistory:
    """Record actual position and tactical evidence, then query an earlier-day history."""

    def __init__(self):
        self.last_day = ''
        self.counts = defaultdict(Counter)
        self._stats = defaultdict(Counter)

    def _record(self, rider, feature, value):
        stat = self._stats[rider]
        stat[feature, 'n'] += 1
        stat[feature, 'sum'] += value

    def _estimate(self, rider, feature):
        stat = self._stats.get(rider, {})
        n = stat.get((feature, 'n'), 0)
        return stat.get((feature, 'sum'), 0) / (n + 4), n / (n + 4)

    def _documented_actions(self, actions, identities, counts):
        distinct = {(row['car'], row['kind'], row['phase']) for row in actions if row['kind'] in _REPORT_MOVES}
        for car, kind, phase in sorted(distinct, key=lambda event: (event[0], event[1], event[2] or '')):
            rider = identities.get(car)
            if rider is None:
                continue
            self._record(rider, 'documented_kamashi', int(kind == 'KAMASHI'))
            self._record(rider, 'documented_tsuppari', int(kind == 'TSUPPARI'))
            if kind in _ATTACKS:
                counts[f'documented_{kind}'] += 1
                if phase in _PHASE_ORDER:
                    self._record(rider, f'{kind.lower()}_timing', _PHASE_ORDER[phase])
                    counts[f'timed_{kind}'] += 1

    def _contacts(self, events, identities, slots, counts):
        observed = defaultdict(set)
        event_lines = defaultdict(set)
        for row in events:
            key = row['car'], row['target'], row['phase']
            observed[key].add(row['outcome'])
            if 'line_at_event' in row:
                event_lines[key].add(tuple(row['line_at_event']))
        for key, outcomes in sorted(observed.items(), key=lambda item: repr(item[0])):
            car, target, phase = key
            witnessed = event_lines.get(key, ())
            if len(outcomes) != 1 or len(witnessed) > 1:
                counts['held_following_conflicts'] += 1
                continue
            result, = outcomes
            _, role, predecessor = slots.get(car, (None, None, None))
            if witnessed:
                line, = witnessed
                role, predecessor = len(line) - 1, line[-2]
            rider, leader = identities.get(car), identities.get(target)
            if (role not in (1, 2) or predecessor != target or not rider or not leader
                    or result not in ('held', 'lost')):
                counts['held_following_observations'] += 1
                continue
            value = 1 if result == 'held' else -1
            self._record(rider, ('follow_role', role), value)
            self._record(rider, ('follow_predecessor', role, leader), value)
            counts[f'following_role_{role + 1}_{result}'] += 1
            counts['following_with_observed_line'] += bool(witnessed)
            if phase is not None:
                self._record(rider, (f'follow_{result}_phase', role), _PHASE_ORDER[phase])
                counts[f'following_phase_{phase}'] += 1

    def _responses(self, events, identities, slots, counts):
        observed = defaultdict(set)
        for row in events:
            observed[row['car'], row['opponent'], row['trigger'], row['phase']].add(row['outcome'])
        for (car, other, trigger, phase), outcomes in sorted(observed.items(), key=lambda item: repr(item[0])):
            if len(outcomes) != 1:
                counts['held_response_conflicts'] += 1
                continue
            result, = outcomes
            rider, opponent = identities.get(car), identities.get(other)
            if (car not in slots or other not in slots or slots[car][0] == slots[other][0]
                    or not rider or not opponent or result not in _RESPONSES
                    or trigger not in _RESPONSE_TRIGGERS):
                counts['held_response_observations'] += 1
                continue
            for outcome in _RESPONSES:
                self._record(rider, ('response', outcome), int(result == outcome))
            self._record(rider, ('rival', opponent), int(result != 'yielded'))
            self._record(rider, ('response_to', trigger), int(result != 'yielded'))
            if phase in _PHASE_ORDER:
                self._record(rider, 'response_phase', _PHASE_ORDER[phase])
            counts[f'response_{result}'] += 1
            counts[f'response_to_{trigger}'] += 1

    def update_day(self, day, races):
        if day <= self.last_day:
            raise ValueError('Movement observations require a new race day.')
        counts = self.counts[day[:4]]
        for account, identities, review in races:
            if account['race_date'] != day:
                raise ValueError('Movement race day differs from its batch.')
            active = {rider['car'] for rider in account['riders'] if rider['started'] is True}
            if len(active) < 2 or account['result_state'] == 'cancelled':
                continue
            known = _positions(account)
            if review is not None:
                try:
                    known = _checked_positions(account, review, active, known)
                except (ValueError, KeyError, TypeError):
                    counts['held_movement_races'] += 1
                    review = None
            span = len(active) - 1
            previous = {}
            for phase, pos_key in zip(MOVEMENT_PHASES, _POSITION_KEYS, strict=True):
                ranks = {car: rank for car, rank in known.get(phase, {}).items()
                         if car in active and identities.get(car)}
                counts[f'riders_at_{phase}'] += len(ranks)
                counts[f'races_at_{phase}'] += bool(ranks)
                for car, rank in ranks.items():
                    self._record(identities[car], pos_key, 1 - 2 * (rank - 1) / span)
                    if car in previous:
                        self._record(identities[car], f'{pos_key}_change', (previous[car] - rank) / span)
                        counts[f'changes_to_{phase}'] += 1
                previous = ranks
            counts['races_with_all_six_phases_observed'] += all(known.get(phase) for phase in MOVEMENT_PHASES)
            if all(set(known.get(phase, {})) == active for phase in MOVEMENT_PHASES):
                counts['full_six_phase_races'] += 1
            self._documented_actions(account['report_actions'], identities, counts)
            if review is not None:
                slots = _line_slots(account['published_line_groups'])
                self._contacts(review['contacts'], identities, slots, counts)
                self._responses(review['responses'], identities, slots, counts)
                counts['admitted_movement_races'] += 1
        self.last_day = day

    def features(self, card):
        if card['day'] <= self.last_day:
            raise ValueError('Movement features require earlier race days.')
        identities = {rider['car']: rider.get('line_relationship_identity') for rider in card['riders']}
        slots = _line_slots(card['line_groups'] if card['lines_known'] else None)
        matrix = []
        for car, rider in identities.items():
            position = [value for key in (*_POSITION_KEYS, *_CHANGE_KEYS) for value in self._estimate(rider, key)]
            kamashi, action_support = self._estimate(rider, 'documented_kamashi')
            tsuppari, _ = self._estimate(rider, 'documented_tsuppari')
            timing = [value for key in _TIMING_KEYS for value in self._estimate(rider, key)]
            group, role, predecessor = slots.get(car, (None, None, None))
            following = (*self._estimate(rider, ('follow_role', role)),
                         *self._estimate(rider, ('follow_predecessor', role, identities.get(predecessor))))
            follow_timing = tuple(value for key in _FOLLOW_TIMINGS for value in self._estimate(rider, (key, role)))
            response = [self._estimate(rider, ('response', outcome)) for outcome in _RESPONSES]
            triggers = tuple(value for kind in _RESPONSE_TRIGGERS for value in self._estimate(rider, ('response_to', kind)))
            stats = self._stats.get(rider, {})
            rivals = [identities[other] for other, slot in slots.items() if group is not None and slot[0] != group]
            trials = sum(stats.get((('rival', rival), 'n'), 0) for rival in rivals)
            retained = sum(stats.get((('rival', rival), 'sum'), 0) for rival in rivals)
            matrix.append((*position, kamashi, tsuppari, action_support, *timing, *following, *follow_timing,
                           *(rate for rate, _ in response), response[0][1],
                           retained / (trials + 4), trials / (trials + 4),
                           *self._estimate(rider, 'response_phase'), *triggers))
        return matrix
