"""Admit reviewed physical first-home crossings for witnessed research trials."""

from datetime import datetime
from pathlib import Path
import re

from research.chatgpt_dt_r1.policy import check_race_day, checked_day, checked_sha, clock, digest

from . import checkpoint_annotations
from .first_home_trial import checked_first_home_trial
from .official import T15
from .pairing import _complete_market
from .replay import race_metrics


_SCHEMA = 'GORICAL_FIRST_HOME_OBSERVATIONS_V1'
_FIELDS = {'schema', 'day_jst', 'frozen_at', 'annotations', 'evidence_sha256'}
_PHASE = 'FIRST_HOME_CROSSING'
OBSERVATION_ROOT = 'docs/evidence/gorical-611/first-home'


def _need(condition):
    if not condition:
        raise ValueError('GORICAL_FIRST_HOME_OBSERVATION_INVALID')


def _checked_clock(at):
    return clock(at.isoformat() if isinstance(at, datetime) else at)


def _check_observation(row, day, at):
    _need(type(row) is dict and row.keys() == checkpoint_annotations._ANNOTATION_FIELDS | {'cutoff_at'})
    race = row['race_id']
    _need(type(race) is str and re.fullmatch(r'20[0-9]{10}', race)
          and race.startswith(day.replace('-', '')) and row['source'] == 'reviewed_video')
    check_race_day(day, row['cutoff_at'])
    label = {key: value for key, value in row.items() if key != 'cutoff_at'}
    case = dict(cutoff_at=row['cutoff_at'], official_original_sha256=checked_sha(row['official_original_sha256']))
    checkpoint_annotations._checked_row(label, {race: case}, {_PHASE}, at)
    return race


def load_observations(repo, day, *, as_of):
    """Load a bounded exact-day packet from the existing independent review allowlists."""
    day = checked_day(day).isoformat()
    path = Path(repo).resolve() / OBSERVATION_ROOT / f'{day}.observations.json'
    try:
        packet = checkpoint_annotations._read_packet(path, fields=_FIELDS)
    except OSError:
        raise ValueError('GORICAL_FIRST_HOME_OBSERVATION_READ') from None
    if packet is None:
        return None, ()
    _need(packet['schema'] == _SCHEMA and packet['day_jst'] == day)
    evidence = checked_sha(packet['evidence_sha256'])
    _need(evidence == digest({key: value for key, value in packet.items() if key != 'evidence_sha256'})
          and evidence in checkpoint_annotations._REVIEWED_PACKET_DIGESTS)
    frozen = clock(packet['frozen_at'])
    rows = packet['annotations']
    _need(frozen <= _checked_clock(as_of) and type(rows) is list)
    races = {_check_observation(row, day, frozen) for row in rows}
    _need(len(races) == len(rows))
    return evidence, tuple(rows)


def evaluate_trial(payload, proof, admitted, observation, *, at):
    """Score a verified physical checkpoint against one approved observation and uniform."""
    try:
        at = _checked_clock(at)
        trial = checked_first_home_trial(payload)
        cutoff = clock(payload['cutoff_at'])
        verified = clock(proof['latest_server_evidence_at'])
        if (trial is None or checked_sha(proof['first_home_trial_sha256']) != trial['trial_sha256']
                or not clock(payload['seal_started_at']) <= verified < cutoff - T15 or verified > at):
            return 'trial_unverified', None
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return 'trial_unverified', None
    if admitted is None:
        return 'result_pending', None
    try:
        truth, result, original = admitted
        if clock(result['result_at']) >= at:
            return 'result_pending', None
        if observation is None:
            return 'observation_missing', None
        race = payload['race_id']
        field = truth['finish']
        registrations = {row['car']: row['official_registration_id'] for row in result['riders']}
        _need(_check_observation(observation, payload['day_jst'], at) == race
              and race == result['race_id'] == original['race_id']
              and payload['day_jst'] == result['day']
              and cutoff == clock(observation['cutoff_at']) == clock(result['cutoff_at']) < clock(result['result_at'])
              and digest(original) == payload['source_record_sha256']
              and observation['official_original_sha256'] == original['evidence_sha256']
              == result['source_original_evidence_sha256']
              and observation['result_revision_sha256'] == result['result_revision_evidence_sha256']
              and observation['registration_id'] == registrations.get(observation['car'])
              and len(field) == len(registrations) == len(result['riders'])
              and set(field) == registrations.keys())
        keys = tuple(map(str, sorted(field)))
        _need(_complete_market(trial['leader'], set(keys)))
        uniform = dict.fromkeys(keys, 1 / len(keys))
        leader = [observation['car']]
        return 'scored', (race_metrics(trial['leader'], leader), race_metrics(uniform, leader))
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return 'observation_held', None
