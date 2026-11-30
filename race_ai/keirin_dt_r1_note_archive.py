"""First-write-only owner ciphertext for DT-R1's source-only research forecasts."""
from datetime import datetime
import re
from urllib.parse import urlsplit

from research.chatgpt_dt_r1 import public_shortlists
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, checked_sha, clock
from research.chatgpt_dt_r1.contest_site_shadow import T15_MARGIN, checked_contest_comparison
from research.chatgpt_dt_r1.public_card_replay import SCOPE, _project

from . import keirin_official_run_history as codec
from . import keirin_public_forecasts as public
from .keirin_public_two_source_normalizer import _url_role


SCHEMA = 'RACE_AI_KEIRIN_DT_R1_NOTE_ORIGINAL_V1'
_LANE = 'dt-r1-note-origins'
_SUFFIX = '.sealed.json'
_COMMIT = re.compile('[a-f0-9]{40}')
_RECORD_FIELDS = {'forecast', 'selection', 'evidence', 'source_note_commit', 'source_note_cipher_sha256'}
_FORECAST_FIELDS = {
    'race_id', 'day', 'model_id', 'model_sha256', 'input_sha256', 'feature_input_sha256',
    'dataset_sha256', 'status', 'cohort', 'prediction_at', 'cutoff_at', 'field_size',
    'class', 'venue', 'confidence', 'source_attestation_sha256', 'scope', 'trifectas',
    'exactas', 'distribution_condition', 'starters',
}
_EVIDENCE_FIELDS = {
    'scope', 'calculated_at', 'observed_at', 'published_cutoff_at', 'source_url',
    'source_sha256', 'line_status', 'lines_known', 'history_status', 'history_races',
    'registered_riders',
}


def _need(condition, reason):
    if not condition:
        raise ValueError('DT_R1_NOTE_ARCHIVE_' + reason)


def _head(value):
    _need(type(value) is str and _COMMIT.fullmatch(value), 'COMMIT')
    return value


def _prefix(day):
    checked_day(day)
    return f'{_LANE}/{day}/'


def _path(day, race_id):
    prefix = _prefix(day)
    _need(type(race_id) is str and re.fullmatch(day.replace('-', '') + r'[0-9]{2}(?:0[1-9]|1[0-2])', race_id),
          'RACE_ID')
    path = prefix + race_id + _SUFFIX
    _need(public.PATH.fullmatch(path), 'PATH')
    return path


def _listed_ids(store, head, day):
    prefix = _prefix(day)
    rows = store.run(['ls-tree', '-r', '--format=%(objectmode)%x09%(path)', head, '--', prefix]).decode().splitlines()
    _need(len(rows) <= public_shortlists.MAX_RACES, 'RACE_COUNT')
    race_ids = set()
    for row in rows:
        mode, _, path = row.partition('\t')
        _need(mode == '100644' and path.startswith(prefix) and path.endswith(_SUFFIX), 'GIT_ENTRY')
        race_id = path[len(prefix):-len(_SUFFIX)]
        _need(path == _path(day, race_id) and race_id not in race_ids, 'GIT_ENTRY')
        race_ids.add(race_id)
    return race_ids


def saved_ids(store, *, day):
    """List first-origin slots from the current Git tree without anyone's private key."""
    _prefix(day)
    head = _head(store.head())
    store.fetch(head)
    race_ids = _listed_ids(store, head, day)
    for race_id in sorted(race_ids):
        _checked_cipher(store.read_previous(head, _path(day, race_id)), day, race_id)
    return race_ids


def starter_input_timely(day, evidence, frozen_at):
    """Allow optional starter-input retention only within the same race-day T−15 margin."""
    observed, calculated, frozen, cutoff = (clock(value) for value in
        (evidence['observed_at'], evidence['calculated_at'], frozen_at, evidence['published_cutoff_at']))
    return (all(at.astimezone(RACE_TIMEZONE).date().isoformat() == day for at in
                (observed, calculated, frozen, cutoff)) and observed <= calculated <= frozen <= cutoff - T15_MARGIN)


def _checked_starter_input(value, day, race_id, forecast, evidence, frozen_at):
    _need(type(value) is dict and set(value) == {'card', 'name_sha256_by_car'}, 'STARTER_INPUT')
    _need(starter_input_timely(day, evidence, frozen_at), 'STARTER_INPUT_CLOCK')
    card, names = value['card'], value['name_sha256_by_car']
    _need(type(card) is dict and card.get('race_id') == race_id and card.get('competition') is None and
          all(card.get(key) == evidence[key] for key in
              ('source_url', 'source_sha256', 'observed_at', 'published_cutoff_at')), 'STARTER_INPUT_SOURCE')
    projected = _project(card, evidence['calculated_at'])
    cars = [rider['car'] for rider in projected['riders']]
    _need(cars == forecast['starters'] and all('registration' not in rider for rider in card['riders']),
          'STARTER_INPUT_CARS')
    _need(type(names) is dict and names.keys() == {str(car) for car in cars} and all(
          type(name_digest) is str and re.fullmatch(r'[a-f0-9]{64}', name_digest) for name_digest in names.values()),
          'STARTER_INPUT_NAME_DIGESTS')
    _need(projected['input_sha256'] == forecast['input_sha256'] and
          projected['race_type'] == card['round_stage'] and projected['line_status'] == evidence['line_status'] and projected['lines_known'] == evidence['lines_known'],
          'STARTER_INPUT_FORECAST_BINDING')


def _checked_record(record, day, race_id, frozen_at):
    _need(type(record) is dict and _RECORD_FIELDS <= record.keys() <= _RECORD_FIELDS | {'starter_input', 'contest_comparison'}, 'RECORD')
    _head(record['source_note_commit'])
    checked_sha(record['source_note_cipher_sha256'])
    forecast, selection, evidence = (record[name] for name in ('forecast', 'selection', 'evidence'))
    _need(type(forecast) is dict and set(forecast) == _FORECAST_FIELDS and
          forecast['scope'] == SCOPE and forecast['day'] == day and forecast['race_id'] == race_id and
          forecast['cohort'] == 'retrospective' and forecast['status'] == 'READY' and
          forecast['class'] in ('UNKNOWN', 'L1', 'S', 'A12', 'A3', 'MIXED') and forecast['venue'] == race_id[8:10] and
          forecast['prediction_at'] is None and forecast['cutoff_at'] is None and
          forecast['source_attestation_sha256'] is None and
          forecast['confidence'] == {'label': 'HOLD', 'reason': 'NO_AUDITED_ACTUAL_SELECTION_POLICY'} and
          forecast['distribution_condition'] == 'ordered_numeric_finish_without_ties; incidents not separately modelled',
          'RESEARCH_FORECAST')
    for name in ('dataset_sha256', 'feature_input_sha256'):
        if forecast[name] is not None:
            checked_sha(forecast[name])
    for market in ('trifectas', 'exactas'):
        _need(type(forecast[market]) is list and
              all(type(ticket) is dict and set(ticket) == {'cars', 'probability'} for ticket in forecast[market]),
              'PREDICTION_DISTRIBUTION')
    _need(type(evidence) is dict and set(evidence) == _EVIDENCE_FIELDS and evidence['scope'] == SCOPE and
          evidence['history_status'] == 'MISSING_HISTORY' and type(evidence['history_races']) is int and
          evidence['history_races'] == 0 and type(evidence['registered_riders']) is int and
          evidence['registered_riders'] == 0 and type(evidence['lines_known']) is bool and
          evidence['line_status'] in ('KNOWN', 'MISSING', 'CONTESTED', 'PARTIAL_OR_INVALID'), 'SOURCE_EVIDENCE')
    checked_sha(evidence['source_sha256'])
    url = evidence['source_url']
    _url_role(url, 'k', race_id)
    _need(not urlsplit(url).query, 'SOURCE_RACECARD')
    published, observed, calculated = (evidence[name] for name in
                                       ('published_cutoff_at', 'observed_at', 'calculated_at'))
    _need(clock(calculated) <= clock(frozen_at), 'FREEZE_CLOCK')
    rebuilt = public_shortlists.select(forecast, cutoff_at=published, source_at=observed, selected_at=calculated)
    _need(selection == rebuilt and forecast['starters'] == rebuilt['starter_cars'] and
          len(rebuilt['starter_cars']) >= 5, 'SELECTION')
    if 'starter_input' in record:
        _checked_starter_input(record['starter_input'], day, race_id, forecast, evidence, frozen_at)
    if 'contest_comparison' in record:
        _need('starter_input' in record, 'CONTEST_STARTER_INPUT_REQUIRED')
        checked_contest_comparison(record)
    return record


def _receipt(commit, new, existing):
    return dict(state='DT_R1_NOTE_ARCHIVE_SAVED' if new else 'DT_R1_NOTE_ARCHIVE_UNCHANGED',
                archive_commit=commit, new_forecasts=new, already_retained=existing)


def _report(day, race_id):
    return {'day_jst': day, 'race_id': race_id}


def _checked_cipher(raw, day, race_id):
    header = codec._checked_cipher(raw)
    expected = codec._sha(codec._report_bytes(_report(day, race_id), day))
    _need(header['day_jst'] == day and header['report_sha256'] == expected, 'CIPHER_SLOT_BINDING')
    return header


def retain(store, *, day, records, owner_public_pem, frozen_at):
    """Append missing originals via normal Git CAS, preserving bytes on partial retries."""
    _prefix(day)
    at = frozen_at.isoformat() if isinstance(frozen_at, datetime) else frozen_at
    clock(at)
    _need(type(records) is dict and len(records) <= public_shortlists.MAX_RACES, 'RECORDS')
    paths = {race_id: _path(day, race_id) for race_id in records}
    for race_id, record in records.items():
        _checked_record(record, day, race_id, at)
    proposed = {}
    for _ in range(3):
        parent = _head(store.head())
        store.fetch(parent)
        present = _listed_ids(store, parent, day)
        _need(len(present | records.keys()) <= public_shortlists.MAX_RACES, 'RACE_COUNT')
        retained = present & records.keys()
        for race_id in retained:
            path = paths[race_id]
            saved = store.read_previous(parent, path)
            _checked_cipher(saved, day, race_id)

        additions = {}
        for race_id in sorted(records.keys() - retained):
            path = paths[race_id]
            if path not in proposed:
                packet = dict(schema=SCHEMA, day_jst=day, race_id=race_id, frozen_at=at,
                              original=records[race_id], safe_report=_report(day, race_id))
                raw = codec.seal_evidence(packet, owner_public_pem, day, at)
                _need(len(raw) <= public.MAX_BYTES, 'CIPHER_SIZE')
                proposed[path] = raw
            additions[path] = proposed[path]
        if not additions:
            return _receipt(parent, 0, len(retained))

        commit = _head(store.commit(additions, parent))
        changes = store.run(['diff-tree', '--no-commit-id', '--name-only', '-r', parent, commit]).decode().splitlines()
        _need(changes == sorted(additions), 'ONLY_CIPHERTEXT')
        try:
            store.push(commit, parent)
        except ValueError as error:
            if str(error) not in ('KEIRIN_NOTE_FEED_CONCURRENT_UPDATE', 'KEIRIN_NOTE_FEED_REMOTE_READBACK',
                                  'KEIRIN_NOTE_FEED_GIT_OPERATION_FAILED'):
                raise
            newer = _head(store.head())
            if newer == parent:
                raise
            store.fetch(newer)
            merge_base = store.run(['merge-base', commit, newer]).decode().strip()
            if merge_base != commit:
                continue
            _need(all(store.read_previous(newer, path) == raw for path, raw in additions.items()), 'READBACK')
        _need(all(store.read_previous(commit, path) == raw for path, raw in additions.items()), 'READBACK')
        return _receipt(commit, len(additions), len(retained))
    raise ValueError('DT_R1_NOTE_ARCHIVE_RETRY_EXHAUSTED')


def read_one(store, *, head, day, race_id, owner_private_pem):
    """Authenticate one pinned private research forecast in memory without reading results."""
    path = _path(day, race_id)
    store.fetch(_head(head))
    raw = store.read_previous(head, path)
    _need(raw is not None, 'NOT_FOUND')
    return decode_original(raw, day=day, race_id=race_id, owner_private_pem=owner_private_pem)


def decode_original(raw, *, day, race_id, owner_private_pem=None, decrypt=None):
    """Verify a fetched slot using the owner key or the trusted batch evidence reader."""
    _path(day, race_id)
    header = _checked_cipher(raw, day, race_id)
    packet = codec.decrypt_evidence(raw, owner_private_pem) if decrypt is None else decrypt(raw)
    _need(set(packet) == {'schema', 'day_jst', 'race_id', 'frozen_at', 'original', 'safe_report'} and
          packet['schema'] == SCHEMA and packet['day_jst'] == day and packet['race_id'] == race_id and
          packet['frozen_at'] == header['observed_at'] and packet['safe_report'] == _report(day, race_id),
          'CIPHER_SLOT_BINDING')
    return _checked_record(packet['original'], day, race_id, packet['frozen_at'])
