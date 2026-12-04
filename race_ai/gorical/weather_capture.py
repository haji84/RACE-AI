"""Capture and independently verify one off-track AMeDAS research observation."""

import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import sleep
from urllib.error import URLError
from urllib.request import Request, build_opener

from race_ai.keirin_github_evidence_client import GitHubEvidenceClient, GitHubEvidenceError, NoRedirect
from race_ai.keirin_github_origin_evidence import COMMIT, SHA, OriginPolicy, _bundle, _json_report
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE as JST, check_race_day, clock, digest

from .origin import WORKFLOW as P1_WORKFLOW


JMA = 'https://www.jma.go.jp/bosai/amedas/data'
POINTER = 'latest_time.txt'
STATION_DATA = 'station.json'
RECEIPT = 'weather-observation.json'
READBACK = 'weather-readback.json'
MAX_PACKET = 64 * 1024
MAX_EVENT = 256 * 1024
NEAR_T15 = timedelta(minutes=60)
HUMIDITY_STUDY_FIRST_DAY = '2026-12-03'
HUMIDITY_STUDY_LAST_DAY = '2026-12-09'
_STUDY_RESERVE = timedelta(minutes=12)
_STUDY_SELECTION_RULE = 'prefer_12_min_before_t15_v1'
_MAPPED_VENUE_FALLBACK_V1 = 'mapped_venue_fallback_v1'
_MAPPED_VENUE_FALLBACK_RULE = 'mapped_venue_fallback_v2'
_LEGACY_VENUE_STATIONS = {'28': '44116'}  # Tachikawa: Fuchu.
_MAPPED_VENUE_STATIONS_V1 = _LEGACY_VENUE_STATIONS | {
    '26': '43266',  # Seibuen: Tokorozawa.
    '34': '46106',  # Kawasaki: Yokohama.
    '38': '50331',  # Shizuoka: Shizuoka.
    '74': '74182',  # Kochi: Kochi.
    '86': '83121',  # Beppu: Kitsuki.
}
VENUE_STATIONS = _MAPPED_VENUE_STATIONS_V1 | {
    '23': '45061',  # Toride: Abiko.
    '55': '65042',  # Wakayama: Wakayama.
    '61': '66501',  # Tamano: Tamano.
}
_FALLBACK_STATIONS = {
    _MAPPED_VENUE_FALLBACK_V1: _MAPPED_VENUE_STATIONS_V1,
    _MAPPED_VENUE_FALLBACK_RULE: VENUE_STATIONS,
}
WEATHER_FIELDS = {
    'temp': ('temperature_c', -80, 65), 'humidity': ('humidity_pct', 0, 100),
    'wind': ('wind_mps', 0, 100), 'windDirection': ('wind_direction_code', 0, 16),
    'precipitation10m': ('rain_10m_mm', 0, 1000), 'precipitation1h': ('rain_1h_mm', 0, 1000),
}
WORKFLOW = '.github/workflows/keirin-gorical-research.yml'
POLICY = OriginPolicy(
    allowed_events=('workflow_dispatch', 'workflow_run'), producer_workflow_path=WORKFLOW, readback_workflow_path=WORKFLOW,
    producer_job_name='weather-observation', readback_job_name='weather-readback',
    producer_artifact_name='gorical-weather-observation-{run_id}',
    readback_artifact_name='gorical-weather-readback-{run_id}',
    producer_report_member=RECEIPT, readback_report_member=READBACK,
    producer_archive_members=(POINTER, STATION_DATA, RECEIPT), minimum_margin_seconds=900,
)
JOB_NAMES = {'capture': POLICY.producer_job_name, 'readback': POLICY.readback_job_name, 'attest': 'weather-attest'}


def _require(match, error):
    if not match:
        raise ValueError(error)


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def _gate(cutoff_at):
    return clock(cutoff_at) - timedelta(seconds=POLICY.minimum_margin_seconds)


def _station_for(race_id):
    _require(isinstance(race_id, str) and re.fullmatch(r'20[0-9]{10}', race_id)
             and race_id[8:10] in VENUE_STATIONS, 'GORICAL_WEATHER_RACE_UNMAPPED')
    return VENUE_STATIONS[race_id[8:10]]


def station_url(station, latest_at):
    _require(station in VENUE_STATIONS.values(), 'GORICAL_WEATHER_STATION_UNMAPPED')
    local = clock(latest_at.isoformat()).astimezone(JST)
    block = local.hour // 3 * 3
    return f'{JMA}/point/{station}/{local:%Y%m%d}_{block:02d}.json'


def _latest_clock(pointer):
    _require(type(pointer) is bytes and 0 < len(pointer) <= 80, 'GORICAL_WEATHER_POINTER_INVALID')
    return clock(pointer.decode('ascii').strip())


def _values(row):
    if type(row) is not dict:
        return None
    values = {}
    for key, (name, lower, upper) in WEATHER_FIELDS.items():
        entry = row.get(key)
        if (type(entry) is not list or len(entry) != 2 or type(entry[1]) is not int or entry[1] != 0
                or type(entry[0]) not in (int, float)
                or (key == 'windDirection' and type(entry[0]) is not int)):
            return None
        if not lower <= entry[0] <= upper:
            return None
        values[name] = entry[0]
    return values


def _observation(raw, station, latest, fetched):
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_PACKET, 'GORICAL_WEATHER_BYTES_INVALID')
    document = _json_report(raw)
    _require(0 < len(document) <= 18, 'GORICAL_WEATHER_PACKET_LENGTH')
    choices = []
    for key, row in document.items():
        _require(re.fullmatch(r'20[0-9]{10}00', key) is not None, 'GORICAL_WEATHER_OBSERVATION_CLOCK')
        observed = datetime.strptime(key, '%Y%m%d%H%M%S').replace(tzinfo=JST)
        _require(observed.minute % 10 == 0 and station_url(station, observed) == station_url(station, latest)
                 and observed <= fetched, 'GORICAL_WEATHER_OBSERVATION_CLOCK')
        values = _values(row)
        if observed <= latest and values is not None:
            choices.append((observed, values))
    _require(choices, 'GORICAL_WEATHER_COMPLETE_OBSERVATION_MISSING')
    observed, values = max(choices)
    return observed, dict(values, observed_at=observed.isoformat(), source_kind='OFF_TRACK_OBSERVATION')


def capture_receipt(race, pointer, station_data, captured_at, *, selection=None):
    """Bind the qualified field values and two exact public response bodies to the official cutoff."""
    race_fields = {'race_id', 'archive_commit', 'original_sha256', 'official_observed_at', 'cutoff_at', 'station'}
    _require(type(race) is dict and set(race) == race_fields and race['station'] == _station_for(race['race_id'])
             and COMMIT.fullmatch(race['archive_commit']) and SHA.fullmatch(race['original_sha256']),
             'GORICAL_WEATHER_OFFICIAL_BINDING_INVALID')
    day = datetime.strptime(race['race_id'][:8], '%Y%m%d').date().isoformat()
    check_race_day(day, race['cutoff_at'])
    fetched = clock(captured_at)
    latest = _latest_clock(pointer)
    gate = _gate(race['cutoff_at'])
    _require(latest <= fetched <= gate and latest.astimezone(JST).date().isoformat() == day
             and clock(race['official_observed_at']) <= fetched, 'GORICAL_WEATHER_CAPTURE_CLOCK')
    observed, observation = _observation(station_data, race['station'], latest, fetched)
    receipt = {
        'schema': 'GORICAL_OFF_TRACK_WEATHER_CAPTURE_V1', 'race': race, 'observation': observation,
        'pointer_url': f'{JMA}/{POINTER}', 'station_url': station_url(race['station'], latest),
        'pointer_sha256': sha256(pointer).hexdigest(), 'station_data_sha256': sha256(station_data).hexdigest(),
        'latest_reported_at': latest.astimezone(JST).isoformat(), 'captured_at': fetched.astimezone(JST).isoformat(),
        'seconds_observed_to_retrieved': int((fetched - observed).total_seconds()),
        'seconds_before_t15': int((gate - fetched).total_seconds()),
    }
    if selection is not None:
        selected, _ = _checked_selection(selection)
        _require(clock(selection['p1']['created_at']) <= selected <= fetched and
                 timedelta(0) < gate - selected <= NEAR_T15 and
                 selected.astimezone(JST).date().isoformat() == day, 'GORICAL_WEATHER_AUTOMATIC_SELECTION_CLOCK')
        receipt['p1_selection'] = selection
    return receipt


def verify_server_clocks(*, captured_at, official_cutoff_at, producer_started_at,
                         producer_completed_at, producer_artifact_at, readback_started_at,
                         readback_completed_at, readback_artifact_at):
    gate = _gate(official_cutoff_at)
    (
        start, captured, uploaded, completed, read_started, read_uploaded, read_completed,
    ) = (
        clock(value) for value in (producer_started_at, captured_at, producer_artifact_at, producer_completed_at,
                                    readback_started_at, readback_artifact_at, readback_completed_at)
    )
    _require(start <= captured <= uploaded <= completed <= read_started <= read_uploaded <= read_completed <= gate,
             'GORICAL_WEATHER_GITHUB_CAPTURE_OR_READBACK_AFTER_GATE')
    return {
        'producer_artifact_created_at': uploaded.isoformat(),
        'readback_completed_at': read_completed.isoformat(),
        'readback_seconds_before_t15': int((gate - read_completed).total_seconds()),
    }


def _http_read(url, limit):
    request = Request(url, headers={'User-Agent': 'RACE-AI weather research/1.0'}, method='GET')
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            _require(response.status == 200 and response.url == url, 'GORICAL_WEATHER_UNEXPECTED_RESPONSE')
            data = response.read(limit + 1)
    except (URLError, OSError, HTTPException):
        raise ValueError('GORICAL_WEATHER_OFFICIAL_SOURCE_UNAVAILABLE') from None
    _require(0 < len(data) <= limit, 'GORICAL_WEATHER_BYTES_INVALID')
    return data


def _official_store(repo, day, pin=None):
    from race_ai.keirin_official_nationwide_records import RecordStore, fetch_partial_head

    tip = fetch_partial_head(repo, with_ancestry=True)
    return RecordStore(repo, day, index_commit=pin if pin is not None else tip)


def _race_day(race_id):
    _station_for(race_id)
    return datetime.strptime(race_id[:8], '%Y%m%d').date().isoformat()


def _is_humidity_study_race(race_id):
    return (race_id[8:10] == '28' and 1 <= int(race_id[10:]) <= 12
            and HUMIDITY_STUDY_FIRST_DAY <= _race_day(race_id) <= HUMIDITY_STUDY_LAST_DAY)


def _bound_race(store, race_id):
    station = _station_for(race_id)
    record = store.index['originals'].get(race_id)
    _require(record is not None, 'GORICAL_WEATHER_OFFICIAL_ORIGINAL_NOT_RETAINED')
    _require(clock(record['observed_at']) <= _gate(record['cutoff_at']), 'GORICAL_WEATHER_OFFICIAL_CUTOFF_NOT_TIMELY')
    store.read_cipher(record)
    return dict(race_id=race_id, archive_commit=store.head, original_sha256=record['evidence_sha256'],
                official_observed_at=record['observed_at'], cutoff_at=record['cutoff_at'], station=station)


def _official_race(repo, race_id, pin=None):
    return _bound_race(_official_store(repo, _race_day(race_id), pin), race_id)


def _selection_rule(selected_at):
    day = selected_at.astimezone(JST).date().isoformat()
    return _STUDY_SELECTION_RULE if HUMIDITY_STUDY_FIRST_DAY <= day <= HUMIDITY_STUDY_LAST_DAY else None


def _checked_selection(selection):
    basic = {'p1', 'selected_at'}
    _require(type(selection) is dict and set(selection) in (basic, basic | {'rule'}),
             'GORICAL_WEATHER_P1_SELECTION_MISMATCH')
    selected = clock(selection['selected_at'])
    rule = selection.get('rule')
    if 'rule' in selection:
        _require(type(rule) is str and
                 (rule in _FALLBACK_STATIONS or rule == _STUDY_SELECTION_RULE == _selection_rule(selected)),
                 'GORICAL_WEATHER_P1_SELECTION_MISMATCH')
    return selected, rule


def _nearby_race(originals, selected_at, *, rule=None):
    day = selected_at.astimezone(JST).strftime('%Y%m%d')
    stations = _FALLBACK_STATIONS.get(rule, _LEGACY_VENUE_STATIONS)
    nearby = []
    for race_id, original in originals.items():
        if not race_id.startswith(day) or race_id[8:10] not in stations:
            continue
        gate = _gate(original['cutoff_at'])
        if clock(original['observed_at']) <= selected_at and timedelta(0) < gate - selected_at <= NEAR_T15:
            nearby.append((gate, race_id))
    if rule == _STUDY_SELECTION_RULE:
        preferred = [row for row in nearby if row[0] - selected_at >= _STUDY_RESERVE]
        nearby = preferred or nearby
    if rule in _FALLBACK_STATIONS and any(
            race_id[8:10] in _LEGACY_VENUE_STATIONS for _, race_id in nearby):
        return None
    return min(nearby)[1] if nearby else None


def _p1_identity(run, head):
    _require(type(run) is dict and type(run.get('id')) is int and 0 < run['id'] < 10**17
             and run.get('head_sha') == head and run.get('head_branch') == 'main'
             and run.get('path') == P1_WORKFLOW, 'GORICAL_WEATHER_P1_EVENT')
    for key in ('repository', 'head_repository'):
        repo = run.get(key)
        _require(type(repo) is dict and repo.get('id') == POLICY.repository_id and
                 repo.get('full_name') == POLICY.repository_full_name, 'GORICAL_WEATHER_P1_REPOSITORY')
    return {'run_id': run['id'], 'head_sha': head, 'event': run.get('event')}


def _p1_binding(run, head, action):
    binding = _p1_identity(run, head)
    _require(type(run.get('run_attempt')) is int and run['run_attempt'] == 1, 'GORICAL_WEATHER_P1_EVENT')
    if action == 'in_progress':
        _require(run.get('event') == 'schedule' and run.get('status') in ('in_progress', 'completed'),
                 'GORICAL_WEATHER_P1_EVENT')
    else:
        _require(action == 'completed' and run.get('event') == 'workflow_run'
                 and run.get('status') == 'completed' and run.get('conclusion') == 'success',
                 'GORICAL_WEATHER_P1_EVENT')
    return dict(binding, action=action, created_at=clock(run.get('created_at')).isoformat())


def _p1_trigger(path, head):
    with Path(path).open('rb') as stream:
        raw = stream.read(MAX_EVENT + 1)
    _require(0 < len(raw) <= MAX_EVENT, 'GORICAL_WEATHER_EVENT_BYTES')
    event = _json_report(raw)
    _require(type(event) is dict, 'GORICAL_WEATHER_P1_EVENT')
    action, run = event.get('action'), event.get('workflow_run')
    _require(type(run) is dict and run.get('status') == action, 'GORICAL_WEATHER_P1_EVENT')
    return _p1_binding(run, head, action)


def _verify_trigger(trigger, *, allow_source_not_ready=False, client=None, legacy_attempt_clock=False):
    client = GitHubEvidenceClient() if client is None else client
    run_path = f"/actions/runs/{trigger['run_id']}"
    attempt_path = run_path + '/attempts/1'
    parent = client.json(attempt_path)
    attempt = _p1_binding(parent, trigger['head_sha'], trigger['action'])
    if legacy_attempt_clock:
        _require(attempt == trigger, 'GORICAL_WEATHER_P1_SERVER_MISMATCH')
    else:
        # The webhook uses the run creation time. GitHub can create attempt 1 a second later.
        run = client.json(run_path)
        identity = _p1_identity(run, trigger['head_sha'])
        created_at = clock(run.get('created_at')).isoformat()
        _require(dict(identity, action=trigger['action'], created_at=created_at) == trigger
                 and dict(attempt, created_at=created_at) == trigger, 'GORICAL_WEATHER_P1_SERVER_MISMATCH')
    if trigger['action'] != 'completed':
        return True
    inventory = client.json(attempt_path + '/jobs?per_page=100')
    jobs, total = inventory.get('jobs'), inventory.get('total_count')
    _require(type(jobs) is list and type(total) is int and 0 < len(jobs) == total <= 100
             and all(type(job) is dict for job in jobs), 'GORICAL_WEATHER_P1_JOB_INVENTORY')
    matching = [job for job in jobs if job.get('name') == 'freeze']
    _require(len(matching) == 1, 'GORICAL_WEATHER_P1_FREEZE_NOT_VERIFIED')
    (freeze,) = matching
    steps = freeze.get('steps')
    _require(type(freeze.get('run_id')) is int and freeze['run_id'] == trigger['run_id']
             and type(freeze.get('run_attempt')) is int and freeze['run_attempt'] == 1
             and freeze.get('head_sha') == trigger['head_sha'] and freeze.get('status') == 'completed'
             and freeze.get('conclusion') == 'success'
             and type(steps) is list and all(type(step) is dict for step in steps),
             'GORICAL_WEATHER_P1_FREEZE_NOT_VERIFIED')

    def completed_step(name):
        matching = [step for step in steps if step.get('name') == name]
        return matching[0].get('conclusion') if len(matching) == 1 and matching[0].get('status') == 'completed' else None

    conclusion = completed_step('Freeze the earliest eligible GORICAL shadow cases')
    if (allow_source_not_ready and conclusion == 'skipped'
            and completed_step('Confirm the triggering official capture job completed successfully') == 'success'):
        return False
    _require(conclusion == 'success', 'GORICAL_WEATHER_P1_FREEZE_NOT_VERIFIED')
    return True


def _trusted_job(operation, env, *, jobs=JOB_NAMES):
    run_id = env.get('GITHUB_RUN_ID', '')
    head = env.get('GITHUB_SHA', '')
    _require(env.get('GITHUB_ACTIONS') == 'true' and env.get('GITHUB_REPOSITORY') == POLICY.repository_full_name
             and env.get('GITHUB_REPOSITORY_ID') == str(POLICY.repository_id)
             and env.get('GITHUB_REF') == POLICY.allowed_ref and env.get('GITHUB_REF_PROTECTED') == 'true'
             and env.get('GITHUB_WORKFLOW_REF') == f'{POLICY.repository_full_name}/{WORKFLOW}@{POLICY.allowed_ref}'
             and env.get('GITHUB_EVENT_NAME') in POLICY.allowed_events
             and env.get('GITHUB_JOB') == jobs[operation] and env.get('GITHUB_RUN_ATTEMPT') == '1'
             and re.fullmatch(r'[1-9][0-9]{0,16}', run_id) and COMMIT.fullmatch(head),
             'GORICAL_WEATHER_UNTRUSTED_RUNTIME')
    return run_id, head


def _write(output, name, raw):
    output.mkdir(parents=True, exist_ok=True)
    with (output / name).open('xb') as stream:
        stream.write(raw)


def _read(folder, name):
    with (folder / name).open('rb') as stream:
        raw = stream.read(MAX_PACKET + 1)
    _require(0 < len(raw) <= MAX_PACKET, 'GORICAL_WEATHER_BYTES_INVALID')
    return raw


def _json_bytes(document):
    return (json.dumps(document, sort_keys=True, allow_nan=False) + '\n').encode()


def _capture(repo, race_id, output, trigger=None):
    selection = None
    if trigger is None:
        race = _official_race(repo, race_id)
    else:
        store = _official_store(repo, _now().astimezone(JST).date().isoformat())
        selected_at = _now()
        created = clock(trigger['created_at'])
        _require(created <= selected_at and created.astimezone(JST).date() == selected_at.astimezone(JST).date(),
                 'GORICAL_WEATHER_P1_START_CLOCK')
        rule = _selection_rule(selected_at)
        race_id = _nearby_race(store.index['originals'], selected_at, rule=rule)
        if race_id is None:
            rule = _MAPPED_VENUE_FALLBACK_RULE
            race_id = _nearby_race(store.index['originals'], selected_at, rule=rule)
        if race_id is None:
            return {'state': 'GORICAL_WEATHER_NO_NEARBY_OFFICIAL_RACE', 'p1': trigger}
        race = _bound_race(store, race_id)
        selection = {'p1': trigger, 'selected_at': selected_at.isoformat()}
        if rule is not None:
            selection['rule'] = rule
    _require(_now() <= _gate(race['cutoff_at']), 'GORICAL_WEATHER_RACE_ALREADY_DUE')
    pointer = _http_read(f'{JMA}/{POINTER}', 80)
    _require(_now() <= _gate(race['cutoff_at']), 'GORICAL_WEATHER_RACE_ALREADY_DUE')
    station_data = _http_read(station_url(race['station'], _latest_clock(pointer)), MAX_PACKET)
    receipt = capture_receipt(race, pointer, station_data, _now().isoformat(), selection=selection)
    for name, data in ((POINTER, pointer), (STATION_DATA, station_data), (RECEIPT, _json_bytes(receipt))):
        _write(output, name, data)
    return receipt


def _verify_readback(repo, race_id, producer_report, pointer, station_data, trigger=None):
    pinned = producer_report['race']['archive_commit']
    selection = producer_report.get('p1_selection')
    if trigger is None:
        _require(selection is None, 'GORICAL_WEATHER_UNEXPECTED_AUTOMATIC_SELECTION')
        race = _official_race(repo, race_id, pinned)
    else:
        selected, rule = _checked_selection(selection)
        _require(selection['p1'] == trigger, 'GORICAL_WEATHER_P1_SELECTION_MISMATCH')
        store = _official_store(repo, _race_day(race_id), pinned)
        _require(_nearby_race(store.index['originals'], selected, rule=rule) == race_id,
                 'GORICAL_WEATHER_RACE_SELECTION_MISMATCH')
        race = _bound_race(store, race_id)
    expected = capture_receipt(race, pointer, station_data, producer_report['captured_at'], selection=selection)
    _require(expected == producer_report, 'GORICAL_WEATHER_CAPTURE_REPRODUCTION_MISMATCH')
    return {'schema': 'GORICAL_OFF_TRACK_WEATHER_READBACK_V1', 'race': race, 'capture_sha256': digest(expected)}


def _server_packets(run_id):
    # A workflow dependency can finish before its metadata is visible in the Actions API.
    delays = (0, 5, 12)
    for delay in delays:
        if delay:
            sleep(delay)
        try:
            return GitHubEvidenceClient().read_run_bundle(run_id, policy=POLICY, attempt=1)
        except GitHubEvidenceError as error:
            if delay == delays[-1] or str(error) != 'GITHUB_EVIDENCE_NAMED_OBJECT_MISSING_OR_AMBIGUOUS':
                raise


def _attest(repo, race_id, run_id, head, trigger=None):
    return _attest_packets(repo, race_id, run_id, head, trigger, _server_packets(run_id))


def _attest_packets(repo, race_id, run_id, head, trigger, packets):
    event = 'workflow_run' if trigger is not None else 'workflow_dispatch'
    _require(all(packet['run']['event'] == event for packet in packets.values()), 'GORICAL_WEATHER_SERVER_EVENT_MISMATCH')
    producer = _bundle(packets['producer'], role='producer', policy=POLICY)
    reader = _bundle(packets['readback'], role='readback', policy=POLICY)
    _require(producer['commit'] == reader['commit'] == head and
             all(type(bundle['runner_id']) is int and bundle['runner_id'] > 0 for bundle in (producer, reader))
             and producer['runner_id'] != reader['runner_id'], 'GORICAL_WEATHER_INDEPENDENT_RUNNER_REQUIRED')
    report = producer['report']
    expected = _verify_readback(repo, race_id, report, producer['members'][POINTER], producer['members'][STATION_DATA],
                                trigger)
    _require(expected == reader['report'], 'GORICAL_WEATHER_READBACK_REPRODUCTION_MISMATCH')
    clocks = verify_server_clocks(
        captured_at=report['captured_at'], official_cutoff_at=report['race']['cutoff_at'],
        producer_started_at=producer['started_at'].isoformat(), producer_completed_at=producer['completed_at'].isoformat(),
        producer_artifact_at=packets['producer']['artifact']['created_at'],
        readback_started_at=reader['started_at'].isoformat(), readback_completed_at=reader['completed_at'].isoformat(),
        readback_artifact_at=packets['readback']['artifact']['created_at'],
    )
    if trigger is not None:
        selection = report['p1_selection']
        _require(producer['started_at'] <= clock(selection['selected_at']), 'GORICAL_WEATHER_P1_SELECTION_BEFORE_JOB')
        expected['p1_selection'] = selection
    return dict(expected, scope='GORICAL_OFF_TRACK_WEATHER_RESEARCH_ATTESTATION_V1', run_id=run_id, code_sha=head,
                observation=report['observation'], seconds_observed_to_retrieved=report['seconds_observed_to_retrieved'],
                producer_job_id=producer['job_id'], readback_job_id=reader['job_id'],
                producer_archive_sha256=producer['archive_sha256'], readback_archive_sha256=reader['archive_sha256'],
                forecast_admitted=False, **clocks)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=tuple(JOB_NAMES))
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--race-id', required=True)
    parser.add_argument('--input', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    try:
        run_id, head = _trusted_job(args.operation, os.environ)
        checkout_head = subprocess.check_output(
            ['git', '--no-replace-objects', 'rev-parse', '--verify', 'HEAD'], cwd=args.repo, text=True,
        ).strip()
        _require(checkout_head == head, 'GORICAL_WEATHER_CHECKOUT_SHA_MISMATCH')
        _require((args.output is not None) == (args.operation != 'attest') and
                 (args.input is not None) == (args.operation == 'readback'), 'GORICAL_WEATHER_OPERATION_PATHS')
        trigger = None
        source_ready = True
        if os.environ['GITHUB_EVENT_NAME'] == 'workflow_run':
            trigger = _p1_trigger(os.environ['GITHUB_EVENT_PATH'], head)
            if args.operation != 'readback':
                source_ready = _verify_trigger(trigger, allow_source_not_ready=args.operation == 'capture')
        if args.operation == 'capture':
            _require(bool(args.race_id) == (trigger is None), 'GORICAL_WEATHER_MANUAL_OR_AUTOMATIC_RACE')
            result = (_capture(args.repo, args.race_id, args.output, trigger) if source_ready
                      else {'state': 'GORICAL_WEATHER_P1_SOURCE_NOT_READY'})
            if 'race' in result:
                race_id = result['race']['race_id']
                with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                    print('ready=true', 'race_id=' + race_id, file=output, sep='\n')
                    if _is_humidity_study_race(race_id):
                        print('humidity_study=true', file=output)
        elif args.operation == 'readback':
            result = _verify_readback(args.repo, args.race_id, _json_report(_read(args.input, RECEIPT)),
                                      _read(args.input, POINTER), _read(args.input, STATION_DATA), trigger)
            _write(args.output, READBACK, _json_bytes(result))
        else:
            result = _attest(args.repo, args.race_id, run_id, head, trigger)
    except (OSError, subprocess.CalledProcessError, TypeError, KeyError, ValueError) as error:
        code = str(error)
        if not re.fullmatch(r'[A-Z][A-Z0-9_]+', code):
            code = 'GORICAL_WEATHER_EVIDENCE_UNAVAILABLE'
        print(json.dumps({'state': 'GORICAL_WEATHER_HELD', 'reason': code}), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
