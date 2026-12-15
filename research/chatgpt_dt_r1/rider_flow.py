"""Rider-level observation and result projection for the existing DT-R1 archive."""
from collections import defaultdict
import re
from urllib.parse import urlsplit

from .data import PINNED_SOURCE_SHA256
from .model import digest
from .tactics_report import KINDS, WINDOWS


_PHASE_ORDER = ('INITIAL', 'RED_BOARD', 'BELL', 'FINAL_HOME', 'FINAL_BACK', 'FINAL_CORNER')
_VALID_VIDEO_TASKS = {
    'attack': {'inside', 'outside', 'yes', 'none', 'unknown'},
    'follow': {'held', 'lost', 'unknown'},
    'tactic': {*KINDS, 'unknown'},
}


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise ValueError('MOVEMENT_SOURCE_SHA_REQUIRED')
    return value


def _check_actor(car, roster):
    if type(car) is not int or car not in roster:
        raise ValueError('MOVEMENT_ACTOR_OUTSIDE_ROSTER')


def project(card, result, *, report=None, reviewed=(), cancelled=False):
    """Join a declared roster to post-race facts without filling unseen movements."""
    keys = ('race_id','day','input_sha256')
    if tuple(card[k] for k in keys) != tuple(result[k] for k in keys):
        raise ValueError('MOVEMENT_RESULT_CARD_MISMATCH')
    roster = {rider['car']:rider for rider in card['riders']}
    if len(roster) != len(card['riders']):
        raise ValueError('MOVEMENT_DUPLICATE_STARTER')
    outcomes = {item['car']:item for item in result['result_rows']}
    if len(outcomes) != len(result['result_rows']) or not outcomes.keys() <= roster.keys():
        raise ValueError('MOVEMENT_RESULT_ROSTER_MISMATCH')
    events = defaultdict(list)
    if report is not None:
        if (report['race_id'],report['day']) != (card['race_id'],card['day']):
            raise ValueError('MOVEMENT_REPORT_CARD_MISMATCH')
        source = urlsplit(report['source_url'])
        if source.scheme != 'https' or source.hostname not in ('keirin.jp','www.keirin.jp'):
            raise ValueError('MOVEMENT_UNEXPECTED_REPORT_SOURCE')
        pin = _sha(report['source_sha256'])
        for move in report['events']:
            car, kind, phase = move['car'],move['kind'],move['phase']
            _check_actor(car,roster)
            if kind not in KINDS or (phase is not None and phase not in WINDOWS):
                raise ValueError('MOVEMENT_INVALID_REPORTED_TACTIC')
            events[car].append(dict(kind=kind,phase=phase,source='official_report',source_sha256=pin))
    checkpoint = result.get('archive_personal_result')
    if checkpoint:
        pin = _sha(checkpoint['source_sha256'])
        if pin not in PINNED_SOURCE_SHA256.values():
            raise ValueError('MOVEMENT_UNEXPECTED_CHECKPOINT_SOURCE')
        for phase, field in (('INITIAL','s_car'),('FINAL_BACK','b_car')):
            car = checkpoint[field]
            if car is not None:
                _check_actor(car,roster)
                events[car].append(dict(kind='LEADS_AT_CHECKPOINT',phase=phase,
                                         source='official_result_checkpoint',source_sha256=pin))
    for clip in reviewed:
        car, target = clip['car'],clip.get('target_car')
        _check_actor(car,roster)
        if target is not None:
            _check_actor(target,roster)
            if target == car:
                raise ValueError('MOVEMENT_INVALID_REVIEWED_TARGET')
        if (clip['race_id'] != card['race_id'] or clip['scope'] != 'clip'
            or clip['task'] not in _VALID_VIDEO_TASKS or clip['value'] not in _VALID_VIDEO_TASKS[clip['task']]
            or type(clip['start_ms']) is not int or type(clip['end_ms']) is not int
            or not 0 <= clip['start_ms'] < clip['end_ms']):
            raise ValueError('MOVEMENT_INVALID_REVIEWED_CLIP')
        if clip['value'] == 'unknown':
            continue
        kind = clip['value'] if clip['task']=='tactic' else clip['task']
        phase = clip.get('observed_phase') if clip['task']=='tactic' else None
        if phase is not None and phase not in WINDOWS:
            raise ValueError('MOVEMENT_INVALID_REVIEWED_PHASE')
        events[car].append(dict(kind=kind,value=clip['value'],target_car=target,
          phase=phase,interval_ms=[clip['start_ms'],clip['end_ms']],window=clip.get('window_level'),
          source='reviewed_video',source_sha256=_sha(clip['media_sha256']),
          review_sha256=_sha(clip['review_sha256'])))
    if cancelled and (events or any(type(item.get('rank')) is int for item in outcomes.values())):
        raise ValueError('MOVEMENT_CANCELLED_RACE_HAS_FACTS')
    positions = {car:(group[0],position+1) for group in card.get('line_groups',())
                 for position,car in enumerate(group)} if card.get('lines_known') else {}
    riders = []
    for car, person in roster.items():
        outcome = outcomes.get(car,{})
        place = outcome.get('rank')
        if place is not None and (type(place) is not int or not 1 <= place <= len(roster)):
            raise ValueError('MOVEMENT_INVALID_FINISH_RANK')
        if cancelled or outcome.get('cancelled'):
            status = 'CANCELLED'
        elif outcome.get('absence') or outcome.get('absent'):
            status = 'ABSENT'
        elif outcome.get('incident'):
            status = 'INCIDENT'
        elif place is not None:
            status = 'FINISHED'
        else:
            status = 'UNRESOLVED'
        ordered = sorted(events[car],key=lambda e:(
            _PHASE_ORDER.index(e['phase']) if e['phase'] in _PHASE_ORDER else len(_PHASE_ORDER),
            e.get('interval_ms',[-1])[0]))
        lead, role = positions.get(car,(None,None))
        riders.append(dict(car=car, identity=person.get('identity_key'), declared_lead_car=lead,
                           declared_line_position=role, placement=place, result_status=status,
                           movement_coverage='OBSERVED_PARTIAL' if ordered else 'UNOBSERVED', events=ordered))
    projected = dict(schema='dt-r1-rider-flow-v1', race_id=card['race_id'], day=card['day'],
                     card_sha256=card['input_sha256'], source_scope='POSTRACE_OBSERVED_EVIDENCE',
                     result_evidence_sha256=digest(result['result_rows']),
                     riders=riders, cancelled=cancelled)
    return projected


def labelled_events(flow):
    """Return observed movement/outcome pairs for downstream supervised studies."""
    for rider in flow['riders']:
        if rider['result_status'] not in ('FINISHED','INCIDENT'):
            continue
        for event in rider['events']:
            yield dict(race_id=flow['race_id'], day=flow['day'], car=rider['car'],
                       placement=rider['placement'], result_status=rider['result_status'],
                       observation=event, result_evidence_sha256=flow['result_evidence_sha256'])
