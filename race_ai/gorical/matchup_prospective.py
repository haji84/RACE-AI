"""Bounded prospective MATCHUP admission and independent reproduction."""

from dataclasses import replace
from hashlib import sha256
from secrets import token_hex
import re

from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_github_origin_evidence import _bundle, _json_report
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import check_race_day, checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from . import final_lap_prospective as host
from .matchup_trial import build_prospective_matchup_trial
from .official import T15, _source_bundle
from .settlement import _verified_payload
from .shadow_archive import verify_day_records


SCHEMA = 'GORICAL_PROSPECTIVE_MATCHUP_V1'
SEALED = 'matchup.sealed.json'
SCOPE = 'PRIVATE_MATCHUP_SHADOW_RESEARCH'
MAX_SCREENED_SLOTS = 4
_now = host._now


def _need(ok, reason):
    if not ok:
        raise host.FinalLapStudyError('GORICAL_MATCHUP_PROSPECTIVE_' + reason)


def check_slot_budget(selection):
    _need(1 <= len(selection['slots']) <= MAX_SCREENED_SLOTS, 'SLOT_BUDGET')


def _gate(case):
    return clock(case['cutoff_at']) - T15


def _load_cases(repo, selection, private_pem):
    check_slot_budget(selection)
    day, pin, slots = (selection[key] for key in ('day_jst', 'origin_sha', 'slots'))
    records._check_archive_commit(repo, pin)
    results = sorted(verify_day_records(repo, pin, day, slots=slots),
                     key=lambda entry: (clock(entry[0]['cutoff_at']), entry[0]['slot_sha256']))
    _need(sorted(row['slot_sha256'] for row, _, _ in results) == sorted(slots), 'ORIGINAL_NOT_VERIFIED')
    client, cache, venues = GitHubEvidenceClient(), {}, VenueStore.load()
    pinned_readers = {}
    for row, raw, proof in results:
        case = dict(slot_sha256=row['slot_sha256'], cutoff_at=row['cutoff_at'],
                    origin_evidence_sha256=proof['evidence_sha256'],
                    origin_verified_at=proof['latest_server_evidence_at'])
        _need(clock(case['origin_verified_at']) <= _now() < _gate(case), 'ORIGIN_CLOCK')
        _, champion = _verified_payload(row, raw, proof, day, private_pem)
        source_pin = champion['archive_commit']
        if source_pin not in pinned_readers:
            store = records.RecordStore(repo, day, index_commit=source_pin, reuse_owner_key=True)
            _need(store.head == source_pin, 'SOURCE_PIN')
            reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
            pinned_readers[source_pin] = store, reader
        store, reader = pinned_readers[source_pin]
        source = _source_bundle(store, champion['race_id'], private_pem=private_pem, client=client,
                                cache=cache, reader=reader, venues=venues, at=champion['input_at'])
        yield case, champion, source


def _load(repo, selection, private_pem):
    chosen, = _load_cases(repo, selection, private_pem)
    return chosen


def _private(selection, run, case, trial, nonce):
    day = selection['day_jst']
    return dict(schema=SCHEMA, day_jst=day, selection=selection, run=run, case=case, trial=trial,
                private_nonce=nonce, safe_report=dict(day_jst=day, scope=SCOPE))


def _candidate(loaded, prediction_at):
    _, champion, source = loaded
    return build_prospective_matchup_trial(champion, source, source_archive_commit=champion['archive_commit'],
                                          prediction_at=prediction_at)


def produce(repo, selection, run, output, private_pem, owner_public_pem):
    check_slot_budget(selection)
    candidates = ((_load(repo, selection, private_pem),) if len(selection['slots']) == 1
                  else _load_cases(repo, selection, private_pem))
    for screened, loaded in enumerate(candidates, start=1):
        case = loaded[0]
        prediction_at = _now()
        _need(clock(case['origin_verified_at']) <= prediction_at < _gate(case), 'PRODUCER_CLOCK')
        trial = _candidate(loaded, prediction_at.isoformat())
        if trial is not None:
            break
    else:
        raise host.FinalLapStudyError('GORICAL_MATCHUP_PROSPECTIVE_NO_SUPPORT')
    sealed = _now()
    _need(prediction_at <= sealed < _gate(case), 'SEAL_AFTER_T15')
    payload = _private(selection, run, case, trial, token_hex(16))
    raw = codec.seal_evidence(payload, owner_public_pem, selection['day_jst'], sealed.isoformat())
    _need(sealed <= _now() < _gate(case), 'SEAL_AFTER_T15')
    manifest = dict(schema=SCHEMA + '_PRODUCER', selection=selection, run=run, case=case,
                    prediction_at=prediction_at.isoformat(), sealed_at=sealed.isoformat(),
                    cipher_sha256=sha256(raw).hexdigest(), trial_sha256=trial['trial_sha256'])
    host._write(output / SEALED, raw)
    host._write(output / host.MANIFEST, host.json_bytes(manifest))
    return dict(state='SEALED_PENDING_INDEPENDENT_READBACK', cases=1, screened=screened, cipher_sha256=manifest['cipher_sha256'],
                trial_sha256=manifest['trial_sha256'])


def _check_manifest(manifest, raw, selection, run):
    check_slot_budget(selection)
    _need(type(manifest) is dict and manifest.keys() == {
        'schema', 'selection', 'run', 'case', 'prediction_at', 'sealed_at', 'cipher_sha256', 'trial_sha256',
    } and manifest['schema'] == SCHEMA + '_PRODUCER' and manifest['selection'] == selection and manifest['run'] == run,
        'MANIFEST_BINDING')
    case = manifest['case']
    _need(type(case) is dict and case.keys() == {
        'slot_sha256', 'cutoff_at', 'origin_evidence_sha256', 'origin_verified_at',
    } and case['slot_sha256'] in selection['slots'], 'CASE_BINDING')
    check_race_day(selection['day_jst'], case['cutoff_at'])
    checked_sha(case['origin_evidence_sha256'])
    checked_sha(manifest['trial_sha256'])
    _need(clock(case['origin_verified_at']) <= clock(manifest['prediction_at'])
          <= clock(manifest['sealed_at']) < _gate(case), 'PRODUCER_CLOCK')
    cipher = codec._checked_cipher(raw)
    _need(cipher['day_jst'] == selection['day_jst'] and cipher['observed_at'] == manifest['sealed_at']
          and sha256(raw).hexdigest() == manifest['cipher_sha256'], 'CIPHER_CHANGED')


def _receipt(manifest):
    return dict(schema=SCHEMA + '_INDEPENDENT_READBACK', cases=1, producer_manifest_sha256=digest(manifest),
                cipher_sha256=manifest['cipher_sha256'], trial_sha256=manifest['trial_sha256'])


def readback(repo, selection, run, input_dir, output, private_pem):
    manifest = _json_report(host._read(input_dir / host.MANIFEST))
    raw = host._read(input_dir / SEALED)
    _check_manifest(manifest, raw, selection, run)
    started, gate = _now(), _gate(manifest['case'])
    _need(clock(manifest['sealed_at']) <= started < gate, 'READBACK_CLOCK')
    payload = codec.decrypt_evidence(raw, private_pem)
    loaded = _load(repo, dict(selection, slots=[manifest['case']['slot_sha256']]), private_pem)
    _need(started <= _now() < gate, 'READBACK_CLOCK')
    trial = _candidate(loaded, manifest['prediction_at'])
    _need(trial is not None, 'NO_SUPPORT')
    nonce = payload['private_nonce']
    _need(type(nonce) is str and re.fullmatch('[0-9a-f]{32}', nonce) and loaded[0] == manifest['case']
          and trial['trial_sha256'] == manifest['trial_sha256']
          and digest(payload) == digest(_private(selection, run, loaded[0], trial, nonce)), 'REPRODUCTION_CHANGED')
    _need(started <= _now() < gate, 'READBACK_AFTER_T15')
    receipt = _receipt(manifest)
    host._write(output / host.READBACK, host.json_bytes(receipt))
    return dict(receipt, state='REPRODUCED_PENDING_GITHUB_SERVER_CLOCKS')


def attempt_policy(attempt):
    return replace(host.attempt_policy(attempt),
                   producer_artifact_name='gorical-matchup-producer-{run_id}-' + str(attempt),
                   readback_artifact_name='gorical-matchup-readback-{run_id}-' + str(attempt),
                   producer_archive_members=(host.MANIFEST, SEALED))


def verify_completed_run(packets, selection, run):
    policy = attempt_policy(run['attempt'])
    first, second = (_bundle(packets[role], role=role, policy=policy) for role in ('producer', 'readback'))
    for role, job in zip(('producer', 'readback'), (first, second), strict=True):
        packet = packets[role]
        _need(job['commit'] == run['code_sha'] and job['run_id'] == int(run['run_id'])
              and packet['run']['run_attempt'] == packet['job']['run_attempt'] == run['attempt'], 'SERVER_RUN_CHANGED')
    _need(all(type(job['runner_id']) is int and job['runner_id'] > 0 for job in (first, second))
          and first['runner_id'] != second['runner_id'] and first['job_id'] != second['job_id']
          and first['artifact_id'] != second['artifact_id'], 'INDEPENDENT_RUNNER_REQUIRED')
    manifest = first['report']
    _check_manifest(manifest, first['members'][SEALED], selection, run)
    _need(second['report'] == _receipt(manifest), 'SERVER_READBACK_CHANGED')
    start, seal = (clock(manifest[field]) for field in ('prediction_at', 'sealed_at'))
    uploaded = clock(packets['producer']['artifact']['created_at'])
    _need(first['started_at'] <= start <= seal <= uploaded <= first['completed_at'] <= second['started_at'],
          'SERVER_CLOCK_ORDER')
    gate = _gate(manifest['case'])
    _need(second['completed_at'] < gate, 'SERVER_READBACK_AFTER_T15')
    proof = dict(schema=SCHEMA + '_GITHUB_ATTESTATION', cases=1, trial_sha256=manifest['trial_sha256'],
                 cipher_sha256=manifest['cipher_sha256'], producer_manifest_sha256=digest(manifest),
                 code_sha=run['code_sha'], seconds_before_t15=int((gate - second['completed_at']).total_seconds()),
                 readback_completed_at=second['completed_at'].isoformat(),
                 artifact_zip_sha256=[first['archive_sha256'], second['archive_sha256']])
    return dict(proof, evidence_sha256=digest(proof))
