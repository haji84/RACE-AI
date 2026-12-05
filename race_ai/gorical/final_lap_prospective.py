"""Preserve new final-lap telemetry against unchanged, authenticated P1 inputs."""

from base64 import b64decode, b64encode
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isclose
import os
import re

import numpy as np

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_github_origin_evidence import COMMIT, MAX_REPORT_BYTES, OriginPolicy, _bundle, _json_report
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import check_race_day, checked_day, checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from .freeze import (ADAPTIVE_P1_CONFIG, _ADAPTIVE_MODEL_SUFFIX, _check_card,
                     checked_baseline_early_half_lap_times, checked_baseline_final_lap_times,
                     checked_baseline_half_lap_times)
from .model import SimulationConfig, predict
from .official import T15, _source_bundle
from .pace_trial import _without_telemetry, check_early_half_lap_times, check_final_lap_times
from .replay import JST
from .settlement import _verified_payload
from .shadow_archive import PREFIX, verify_day_records


SCHEMA = 'GORICAL_PROSPECTIVE_FINAL_LAP_V1'
SCOPE = 'PRIVATE_FINAL_HOME_TO_GOAL_TIMING_RESEARCH'
WORKFLOW = '.github/workflows/keirin-gorical-final-lap-study.yml'
DEFAULT_POLICY = OriginPolicy()
MANIFEST, SEALED, READBACK = 'producer.json', 'final-lap.sealed.json', 'readback.json'
JOBS = {'produce': 'producer', 'readback': 'independent-readback'}
MAX_JOINT_FINISH_CASES = 4
_STUDY_COUNTS = ('early_half_lap_cases', 'joint_finish_interval_cases')
_JOINT_FINISH_COMMITMENT = 'joint_finish_samples_sha256'


class FinalLapStudyError(ValueError):
    """A stable public hold reason without private payload data."""


def _require(ok, reason):
    if not ok:
        raise FinalLapStudyError('GORICAL_FINAL_LAP_' + reason)


def _now():
    return datetime.now(timezone.utc)


def checked_selection(day, origin_sha, slots):
    checked_day(day)
    slots = slots.split(',')
    _require(1 <= len(slots) <= 8 and len(slots) == len(set(slots)) and COMMIT.fullmatch(origin_sha), 'SELECTION')
    return dict(day_jst=day, origin_sha=origin_sha, slots=sorted(checked_sha(slot) for slot in slots))


def checked_run(run_id, attempt, code_sha):
    _require(re.fullmatch(r'[1-9][0-9]{0,16}', run_id) and type(attempt) is int
             and 1 <= attempt < 10**9 and COMMIT.fullmatch(code_sha), 'RUN_IDENTITY')
    return dict(run_id=run_id, attempt=attempt, code_sha=code_sha)


def trusted_run(repo, role, env):
    policy = DEFAULT_POLICY
    _require(env.get('GITHUB_ACTIONS') == 'true' and env.get('GITHUB_REPOSITORY') == policy.repository_full_name
             and env.get('GITHUB_REPOSITORY_ID') == str(policy.repository_id)
             and env.get('GITHUB_REF') == policy.allowed_ref and env.get('GITHUB_REF_PROTECTED') == 'true'
             and env.get('GITHUB_WORKFLOW_REF') == f'{policy.repository_full_name}/{WORKFLOW}@{policy.allowed_ref}'
             and env.get('GITHUB_EVENT_NAME') == 'workflow_dispatch' and env.get('GITHUB_JOB') == JOBS[role],
             'PROTECTED_RUNTIME_REQUIRED')
    run = checked_run(env.get('GITHUB_RUN_ID', ''), int(env.get('GITHUB_RUN_ATTEMPT', '0')), env.get('GITHUB_SHA', ''))
    _require(archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1] == run['code_sha'],
             'CHECKOUT_CHANGED')
    return run


def _close_motion(left, right):
    return (left.keys() == right.keys()
            and all(values.keys() == right[car].keys()
                    and all(isclose(value, right[car][name], rel_tol=0, abs_tol=1e-9)
                            for name, value in values.items()) for car, values in left.items()))


def _forecast_disagreement(original, replayed):
    """Describe an exact replay hold using only predetermined component names."""
    if original.keys() != replayed.keys():
        return 'SCHEMA'
    changed = {key for key, value in original.items() if digest(value) != digest(replayed[key])}
    groups = [name for name, fields in (
        ('INPUT', {'input_sha256'}),
        ('TRAINING', {'training_sha256'}),
        ('FIELD_OR_ORDER', {'scratch_cars', 'order', 'marginals', 'trifecta', 'exacta'}),
        ('RIDER_STATE', {'rider_state'}),
        ('COVERAGE', {'coverage'}),
        ('SIMULATION', {'simulation'}),
    ) if changed.intersection(fields)]
    if 'phases' in changed:
        before, after = original['phases'], replayed['phases']
        if before.keys() == after.keys() and all(
            digest({key: value for key, value in phase.items() if key != 'simulated_means'})
            == digest({key: value for key, value in after[name].items() if key != 'simulated_means'})
            for name, phase in before.items()
        ):
            close = all(_close_motion(phase['simulated_means'], after[name]['simulated_means'])
                        for name, phase in before.items())
            groups.append('MOTION_ROUNDOFF' if close else 'MOTION')
        else:
            groups.append('PHASE_LAW')
    return '_'.join(groups) or 'METADATA'


def reproduce_final_lap(original, source):
    """Reproduce the full lap supported by the original final-lap study."""
    return reproduce_lap_times(original, source, include_early=False)['final_lap_times']


def reproduce_lap_times(original, source, *, include_early, include_joint_finish=False):
    """Reproduce timing from the exact frozen seed, inputs and output law."""
    _check_card(source.card, source.history, original['race_id'], original['day_jst'],
                clock(original['input_at']), clock(original['cutoff_at']))
    _require(digest(source.comparison_args['original_meta']) == original['source_record_sha256'],
             'OFFICIAL_SOURCE_CHANGED')
    frozen = original['forecast']
    half_lap = checked_baseline_half_lap_times(original)
    _require(half_lap is not None and digest(frozen) == original['forecast_sha256'], 'COMPLETE_ORIGINAL_REQUIRED')
    config = SimulationConfig(**frozen['config'])
    sampling = {'_include_joint_finish_samples': True} if include_joint_finish else {}
    replayed = predict(source.card, source.history, seed=frozen['seed'], config=config,
                       include_half_lap_times=True, include_final_lap_times=True, include_early_half_lap_times=include_early,
                       **sampling)
    if config == ADAPTIVE_P1_CONFIG:
        replayed['model_version'] += _ADAPTIVE_MODEL_SUFFIX
    final_lap = replayed.pop('final_lap_times')
    early = replayed.pop('early_half_lap_times', None)
    samples = replayed.pop('_joint_finish_samples', None)
    official_forecast, replay_forecast = _without_telemetry(frozen), _without_telemetry(replayed)
    if digest(replay_forecast) != digest(official_forecast):
        raise FinalLapStudyError('GORICAL_FINAL_LAP_ORIGINAL_FORECAST_CHANGED_' +
                                 _forecast_disagreement(official_forecast, replay_forecast))
    _require(digest(replayed['half_lap_times']) == digest(half_lap), 'ORIGINAL_HALF_LAP_CHANGED')
    check_final_lap_times(final_lap, half_lap)
    recorded_full = checked_baseline_final_lap_times(original)
    _require(recorded_full is None or digest(recorded_full) == digest(final_lap), 'ORIGINAL_FULL_LAP_CHANGED')
    timings = dict(final_lap_times=final_lap)
    if include_early:
        check_early_half_lap_times(early, final_lap, half_lap)
        if 'baseline_early_half_lap_times' in original:
            _require(digest(original['baseline_early_half_lap_times']) == digest(early), 'ORIGINAL_EARLY_HALF_LAP_CHANGED')
        timings['early_half_lap_times'] = early
    if include_joint_finish:
        _require(samples is not None and len(samples[1]) == replayed['simulation']['trials'], 'JOINT_FINISH_SAMPLES')
        timings['joint_finish_samples'] = samples
    return timings


def reproduce_joint_finish_samples(original, source):
    """Recover the paired samples from an exact, already frozen forecast."""
    return reproduce_lap_times(original, source, include_early=False, include_joint_finish=True)['joint_finish_samples']


def joint_finish_samples_sha256(samples):
    """Commit to the ordered draw pairs without retaining the raw samples."""
    cars, top_two, seconds = samples
    _require(type(cars) is tuple and 3 <= len(cars) <= 9
             and all(type(car) is int and 1 <= car <= 9 for car in cars) and len(set(cars)) == len(cars)
             and isinstance(top_two, np.ndarray) and top_two.ndim == 2 and top_two.shape[1] == 2
             and top_two.dtype.kind in 'iu' and 1 <= len(top_two) <= 1_000_000
             and isinstance(seconds, np.ndarray) and seconds.shape == (len(top_two), len(cars))
             and seconds.dtype.kind == 'f' and np.isfinite(seconds).all() and (seconds > 0).all()
             and np.isin(top_two, cars).all() and (top_two[:, 0] != top_two[:, 1]).all(), 'JOINT_FINISH_SAMPLES')
    commitment = sha256(b'GORICAL_JOINT_FINISH_SAMPLES_V1\0')
    commitment.update(bytes((len(cars), *cars)))
    commitment.update(len(top_two).to_bytes(4, 'big'))
    commitment.update(top_two.astype('u1', copy=False).tobytes())
    commitment.update(seconds.astype('<f8', copy=False).tobytes())
    return commitment.hexdigest()


def _reproduce_cases(repo, selection, private_pem, *, include_early, include_joint_finish=False):
    day, pin, slots = (selection[key] for key in ('day_jst', 'origin_sha', 'slots'))
    records._check_archive_commit(repo, pin)
    sources = sorted(verify_day_records(repo, pin, day, slots=slots), key=lambda row: row[0]['slot_sha256'])
    _require([row['slot_sha256'] for row, _, _ in sources] == slots, 'INDEPENDENT_ORIGINALS_MISSING')
    case_metadata, private_cases = [], []
    client, cache, venues = GitHubEvidenceClient(), {}, VenueStore.load()
    origin_stores = {}
    for row, raw, proof in sources:
        _require(clock(proof['latest_server_evidence_at']) <= _now() <= clock(row['cutoff_at']) - T15,
                 'OUTSIDE_ORIGIN_TO_T15_WINDOW')
        _, original = _verified_payload(row, raw, proof, day, private_pem)
        source_pin = original['archive_commit']
        if source_pin not in origin_stores:
            store = records.RecordStore(repo, day, index_commit=source_pin, reuse_owner_key=True)
            reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
            origin_stores[source_pin] = store, reader
        store, reader = origin_stores[source_pin]
        source = _source_bundle(store, original['race_id'], private_pem=private_pem, client=client,
                                cache=cache, reader=reader, venues=venues, at=original['input_at'])
        timings = reproduce_lap_times(original, source, include_early=include_early,
                                      include_joint_finish=include_joint_finish)
        if include_joint_finish:
            timings[_JOINT_FINISH_COMMITMENT] = joint_finish_samples_sha256(timings.pop('joint_finish_samples'))
        case = dict(slot_sha256=row['slot_sha256'], cutoff_at=row['cutoff_at'],
                    origin_evidence_sha256=proof['evidence_sha256'])
        case_metadata.append(case)
        private_cases.append(dict(case, **timings, **{key: original[key] for key in
            ('race_id', 'input_at', 'forecast_sha256', 'archive_commit', 'code_commit', 'source_record_sha256')}))
    return case_metadata, private_cases


def _gate(cases):
    return min(clock(case['cutoff_at']) for case in cases) - T15


def _within_study_gate(at, gate, include_early):
    return at < gate if include_early else at <= gate


def _payload(selection, run, sealed_at, cases, nonce):
    day = selection['day_jst']
    return dict(schema=SCHEMA, day_jst=day, scope=SCOPE, selection=selection, run=run, sealed_at=sealed_at,
                cases=cases, private_nonce=nonce, safe_report=dict(day_jst=day, scope=SCOPE))


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, allow_nan=False) + '\n').encode()


def _write(path, raw):
    with path.open('xb') as stream:
        stream.write(raw)


def _read(path):
    with path.open('rb') as stream:
        raw = stream.read(MAX_REPORT_BYTES + 1)
    _require(0 < len(raw) <= MAX_REPORT_BYTES, 'ARTIFACT_SIZE')
    return raw


def produce(repo, selection, run, output, private_pem, owner_public_pem, *, include_joint_finish=False):
    _require(not include_joint_finish or len(selection['slots']) <= MAX_JOINT_FINISH_CASES, 'JOINT_FINISH_SLOT_BUDGET')
    cases, private_cases = _reproduce_cases(repo, selection, private_pem, include_early=True,
                                            include_joint_finish=include_joint_finish)
    sealed_at = _now().isoformat()
    data = _payload(selection, run, sealed_at, private_cases, os.urandom(16).hex())
    raw = codec.seal_evidence(data, owner_public_pem, selection['day_jst'], sealed_at)
    _require(_now() < _gate(cases), 'SEAL_AFTER_T15')
    manifest = dict(schema=SCHEMA + '_PRODUCER', selection=selection, run=run, cases=cases,
                    sealed_at=sealed_at, cipher_sha256=sha256(raw).hexdigest(), early_half_lap_cases=len(cases))
    if include_joint_finish:
        manifest['joint_finish_interval_cases'] = len(cases)
    _write(output / SEALED, raw)
    _write(output / MANIFEST, json_bytes(manifest))
    return dict(state='SEALED_PENDING_INDEPENDENT_READBACK', cases=len(cases), cipher_sha256=manifest['cipher_sha256'],
                **{name: manifest[name] for name in _STUDY_COUNTS if name in manifest})


def _verify_manifest(manifest, raw, selection, run):
    header = codec._checked_cipher(raw)
    fields = {'schema', 'selection', 'run', 'cases', 'sealed_at', 'cipher_sha256'}
    _require(fields <= manifest.keys() <= fields.union(_STUDY_COUNTS)
             and manifest['schema'] == SCHEMA + '_PRODUCER' and manifest['selection'] == selection
             and manifest['run'] == run and header['day_jst'] == selection['day_jst']
             and header['observed_at'] == manifest['sealed_at']
             and manifest['cipher_sha256'] == sha256(raw).hexdigest(), 'MANIFEST_BINDING')
    cases = manifest['cases']
    _require(type(cases) is list and [case['slot_sha256'] for case in cases] == selection['slots'], 'CASE_SET_CHANGED')
    if 'early_half_lap_cases' in manifest:
        count = manifest['early_half_lap_cases']
        _require(type(count) is int and count == len(cases), 'EARLY_HALF_LAP_COVERAGE')
    if 'joint_finish_interval_cases' in manifest:
        count = manifest['joint_finish_interval_cases']
        _require(type(count) is int and 1 <= count == len(cases) <= MAX_JOINT_FINISH_CASES
                 and 'early_half_lap_cases' in manifest, 'JOINT_FINISH_INTERVAL_COVERAGE')
    for case in cases:
        _require(case.keys() == {'slot_sha256', 'cutoff_at', 'origin_evidence_sha256'}, 'CASE_METADATA')
        check_race_day(selection['day_jst'], case['cutoff_at'])
        checked_sha(case['origin_evidence_sha256'])


def readback_receipt(manifest):
    return dict(schema=SCHEMA + '_INDEPENDENT_READBACK', producer_manifest_sha256=digest(manifest),
                cipher_sha256=manifest['cipher_sha256'], cases=len(manifest['cases']),
                **{name: manifest[name] for name in _STUDY_COUNTS if name in manifest})


def readback(repo, selection, run, input_dir, output, private_pem, *, include_joint_finish=False):
    manifest = _json_report(_read(input_dir / MANIFEST))
    raw = _read(input_dir / SEALED)
    _verify_manifest(manifest, raw, selection, run)
    _require(include_joint_finish == ('joint_finish_interval_cases' in manifest), 'JOINT_FINISH_INTERVAL_MODE')
    gate = _gate(manifest['cases'])
    include_early = 'early_half_lap_cases' in manifest
    started_at = _now()
    _require(clock(manifest['sealed_at']) <= started_at
             and _within_study_gate(started_at, gate, include_early), 'READBACK_CLOCK')
    private = codec.decrypt_evidence(raw, private_pem)
    cases, private_cases = _reproduce_cases(repo, selection, private_pem, include_early=include_early,
                                            include_joint_finish=include_joint_finish)
    nonce = private['private_nonce']
    expected = _payload(selection, run, manifest['sealed_at'], private_cases, nonce)
    _require(re.fullmatch(r'[0-9a-f]{32}', nonce) and cases == manifest['cases'] and digest(private) == digest(expected),
             'INDEPENDENT_REPRODUCTION_CHANGED')
    _require(_within_study_gate(_now(), gate, include_early), 'READBACK_AFTER_T15')
    receipt = readback_receipt(manifest)
    _write(output / READBACK, json_bytes(receipt))
    return dict(receipt, state='REPRODUCED_PENDING_GITHUB_SERVER_CLOCKS')


def attempt_policy(attempt):
    return OriginPolicy(allowed_events=('workflow_dispatch',), producer_workflow_path=WORKFLOW,
                        readback_workflow_path=WORKFLOW, producer_job_name=JOBS['produce'],
                        readback_job_name=JOBS['readback'],
                        producer_artifact_name='gorical-final-lap-producer-{run_id}-' + str(attempt),
                        readback_artifact_name='gorical-final-lap-readback-{run_id}-' + str(attempt),
                        producer_report_member=MANIFEST, readback_report_member=READBACK,
                        producer_archive_members=(MANIFEST, SEALED))


def verify_completed_run(packets, selection, run):
    """Bind exact encrypted bytes to separate GitHub jobs and the first race gate."""
    policy = attempt_policy(run['attempt'])
    first, second = (_bundle(packets[role], role=role, policy=policy) for role in ('producer', 'readback'))
    for role, job in (('producer', first), ('readback', second)):
        packet = packets[role]
        _require(job['commit'] == run['code_sha'] and job['run_id'] == int(run['run_id'])
                 and packet['run']['run_attempt'] == packet['job']['run_attempt'] == run['attempt'], 'SERVER_RUN_CHANGED')
    _require(all(type(job['runner_id']) is int and job['runner_id'] > 0 for job in (first, second))
             and first['runner_id'] != second['runner_id'], 'INDEPENDENT_RUNNER_REQUIRED')
    manifest = first['report']
    _verify_manifest(manifest, first['members'][SEALED], selection, run)
    _require(second['report'] == readback_receipt(manifest), 'SERVER_READBACK_CHANGED')
    sealed, gate = clock(manifest['sealed_at']), _gate(manifest['cases'])
    uploaded = clock(packets['producer']['artifact']['created_at'])
    _require(first['started_at'] <= sealed <= uploaded <= first['completed_at'] <= second['started_at'],
             'SERVER_CLOCK_ORDER')
    _require(_within_study_gate(second['completed_at'], gate, 'early_half_lap_cases' in manifest),
             'SERVER_READBACK_AFTER_T15')
    proof = dict(schema=SCHEMA + '_GITHUB_ATTESTATION', selection=selection, run=run, cases=manifest['cases'],
                 ciphertext_sha256=manifest['cipher_sha256'], readback_completed_at=second['completed_at'].isoformat(),
                 seconds_before_earliest_t15=int((gate - second['completed_at']).total_seconds()),
                 job_ids=[first['job_id'], second['job_id']], artifact_ids=[first['artifact_id'], second['artifact_id']],
                 artifact_zip_sha256=[first['archive_sha256'], second['archive_sha256']])
    proof.update({name: manifest[name] for name in _STUDY_COUNTS if name in manifest})
    return dict(proof, evidence_sha256=digest(proof))


def retain_server_packets(packets, proof):
    """Keep the verifiable ZIP bytes and only metadata used by the certificate."""
    fields = {'run': ('id', 'url', 'repository', 'head_repository', 'head_branch', 'head_sha', 'event',
                      'path', 'created_at', 'run_attempt'),
              'job': ('id', 'url', 'run_id', 'run_url', 'head_sha', 'head_branch', 'name', 'status',
                      'conclusion', 'run_attempt', 'runner_id', 'started_at', 'completed_at'),
              'artifact': ('id', 'url', 'archive_download_url', 'name', 'created_at', 'digest', 'workflow_run')}
    saved = {}
    for role in ('producer', 'readback'):
        packet = packets[role]
        kept = {group: {field: packet[group][field] for field in names if field in packet[group]}
                for group, names in fields.items()}
        for key in ('repository', 'head_repository'):
            kept['run'][key] = {field: packet['run'][key][field] for field in ('id', 'full_name')}
        kept['archive_base64'] = b64encode(packet['archive_bytes']).decode('ascii')
        saved[role] = kept
    return dict(schema=SCHEMA + '_STORED_GITHUB_EVIDENCE', attestation=proof, packets=saved)


def restore_server_packets(retained):
    """Verify the retained certificate after GitHub's temporary artifacts expire."""
    _require(retained['schema'] == SCHEMA + '_STORED_GITHUB_EVIDENCE', 'ARCHIVE_SCHEMA')
    proof = retained['attestation']
    selected = proof['selection']
    selection = checked_selection(selected['day_jst'], selected['origin_sha'], ','.join(selected['slots']))
    run = checked_run(**proof['run'])
    packets = {}
    for role in ('producer', 'readback'):
        packet = dict(retained['packets'][role])
        wire = packet.pop('archive_base64')
        _require(type(wire) is str and len(wire) <= MAX_REPORT_BYTES, 'ARCHIVED_ARTIFACT_SIZE')
        packet['archive_bytes'] = b64decode(wire, validate=True)
        packets[role] = packet
    _require(verify_completed_run(packets, selection, run) == proof, 'ARCHIVED_CERTIFICATE_CHANGED')
    return packets


def _study_path(day, run_id, attempt):
    checked_day(day)
    _require(type(run_id) is str and re.fullmatch(r'[1-9][0-9]{0,16}', run_id)
             and type(attempt) is int and 1 <= attempt < 10**9, 'RUN_IDENTITY')
    return f'{PREFIX}/research/final-lap/{day}/{run_id}-{attempt}.github-origin.json'


def _read_verified_case(private, certified, original, origin, *, include_early, include_joint_finish, sealed_at):
    metadata = {key: original[key] for key in ('race_id', 'input_at', 'forecast_sha256', 'archive_commit',
                                               'code_commit', 'source_record_sha256')}
    timing_fields = {'final_lap_times', 'early_half_lap_times'} if include_early else {'final_lap_times'}
    if include_joint_finish:
        timing_fields.add(_JOINT_FINISH_COMMITMENT)
    _require(private.keys() == certified.keys() | metadata.keys() | timing_fields
             and all(private[key] == value for key, value in dict(certified, **metadata).items())
             and original['cutoff_at'] == certified['cutoff_at']
             and origin['evidence_sha256'] == certified['origin_evidence_sha256']
             and clock(original['input_at']) <= clock(origin['latest_server_evidence_at']) <= sealed_at,
             'ARCHIVED_CASE_BINDING')

    late = checked_baseline_half_lap_times(original)
    final, early = private['final_lap_times'], private.get('early_half_lap_times')
    check_final_lap_times(final, late)
    recorded_full = checked_baseline_final_lap_times(original)
    _require(recorded_full is None or digest(recorded_full) == digest(final), 'ORIGINAL_FULL_LAP_CHANGED')
    if include_early:
        check_early_half_lap_times(early, final, late)
        recorded_early = checked_baseline_early_half_lap_times(original)
        _require(recorded_early is None or digest(recorded_early) == digest(early), 'ORIGINAL_EARLY_HALF_LAP_CHANGED')
    result = dict(payload=original, origin=origin, late=late, final=final, early=early)
    if include_joint_finish:
        result[_JOINT_FINISH_COMMITMENT] = checked_sha(private[_JOINT_FINISH_COMMITMENT])
    return result


def read_verified_lap_study(repo, day, index_commit, run_id, attempt, private_pem):
    """Read private clocks bound to the retained native certificate and exact P1 set."""
    try:
        _require(private_pem, 'OWNER_KEY_REQUIRED')
        path = _study_path(day, run_id, attempt)
        records._check_archive_commit(repo, index_commit)
        raw = archive.read_blob_bytes(repo, index_commit, path, max_bytes=MAX_REPORT_BYTES)
        _require(raw is not None, 'ARCHIVED_STUDY_MISSING')
        retained = _json_report(raw)
        packets = restore_server_packets(retained)
        proof = retained['attestation']
        selection, run = proof['selection'], proof['run']
        _require(selection['day_jst'] == day and run['run_id'] == run_id and run['attempt'] == attempt,
                 'ARCHIVED_STUDY_IDENTITY')
        pin = selection['origin_sha']
        status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, index_commit,
                                 okay=True)
        _require(status == 0, 'ARCHIVED_ORIGIN_ANCESTRY')
        originals = sorted(verify_day_records(repo, pin, day, slots=selection['slots']),
                           key=lambda record: record[0]['slot_sha256'])
        _require([row['slot_sha256'] for row, _, _ in originals] == selection['slots'],
                 'INDEPENDENT_ORIGINALS_MISSING')

        producer = _bundle(packets['producer'], role='producer', policy=attempt_policy(attempt))
        manifest = producer['report']
        private = codec.decrypt_evidence(producer['members'][SEALED], private_pem)
        saved, nonce = private['cases'], private['private_nonce']
        _require(type(saved) is list and len(saved) == len(originals)
                 and re.fullmatch(r'[0-9a-f]{32}', nonce)
                 and private == _payload(selection, run, manifest['sealed_at'], saved, nonce),
                 'ARCHIVED_PRIVATE_HEADER')
        sealed_at = clock(manifest['sealed_at'])
        include_early = 'early_half_lap_cases' in proof
        include_joint_finish = 'joint_finish_interval_cases' in proof
        cases = []
        for actual, certified, (row, ciphertext, origin) in zip(saved, proof['cases'], originals, strict=True):
            _, original = _verified_payload(row, ciphertext, origin, day, private_pem)
            cases.append(_read_verified_case(actual, certified, original, origin, include_early=include_early,
                                             include_joint_finish=include_joint_finish, sealed_at=sealed_at))
        return proof, cases
    except (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError):
        raise FinalLapStudyError('GORICAL_FINAL_LAP_ARCHIVED_STUDY_UNVERIFIED') from None


def append_verified_study(repo, retained):
    """Create an immutable research record without touching P1 originals or scores."""
    restore_server_packets(retained)
    proof = retained['attestation']
    selection, run = proof['selection'], proof['run']
    path = _study_path(selection['day_jst'], run['run_id'], run['attempt'])
    content = json_bytes(retained)
    for _ in range(3):
        head = records.fetch_partial_head(repo, with_ancestry=True)
        records._check_archive_commit(repo, selection['origin_sha'])
        existing = archive.read_blob_bytes(repo, head, path, max_bytes=MAX_REPORT_BYTES)
        if existing is not None:
            _require(existing == content, 'ARCHIVE_CREATE_ONLY_CONFLICT')
            return dict(archive_commit=head, archive_path=path, retained_sha256=sha256(content).hexdigest())
        status, commit = archive._push_archive_files(repo, head, {path: content}, 'Retain GORICAL final-lap prospective study')
        if status == 0:
            retained_head = records.fetch_partial_head(repo, with_ancestry=True)
            records._check_archive_commit(repo, commit)
            _require(archive.read_blob_bytes(repo, retained_head, path, max_bytes=MAX_REPORT_BYTES) == content,
                     'ARCHIVE_READBACK_CHANGED')
            return dict(archive_commit=commit, archive_path=path, retained_sha256=sha256(content).hexdigest())
    raise FinalLapStudyError('GORICAL_FINAL_LAP_ARCHIVE_PUSH_HELD')
