"""Build a source-attributed account from one matched KEIRIN card and result."""

from collections import Counter, defaultdict
from datetime import date
import re


METHODS = {'逃', '捲', '差', 'マ'}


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
