"""Bind older-history research forecasts to distinct pre-cutoff GitHub runners."""

from datetime import timedelta
from hashlib import sha256
import json
import re

from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_origin_evidence import OriginPolicy, _bundle
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .certified_history_future import SCHEMA, _REGISTRATION, _read_scope
from .model import MODEL_VERSION


WORKFLOW = '.github/workflows/keirin-gorical-rider-training-admission.yml'
_POLICY = OriginPolicy(
    allowed_events=('workflow_dispatch',),
    producer_workflow_path=WORKFLOW, readback_workflow_path=WORKFLOW,
    producer_job_name='certified-rider-learning', readback_job_name='certified-history-independent-readback',
    producer_artifact_name='gorical-certified-history-capture-{run_id}',
    readback_artifact_name='gorical-certified-history-readback-{run_id}',
    producer_report_member='certified-history.json', readback_report_member='certified-history-readback.json',
    producer_archive_members=('certified-history.json', 'certified-history.sealed.json'),
)


def _need(condition, label):
    if not condition:
        raise ValueError('GORICAL_CERTIFIED_CAPTURE_ATTESTATION_' + label)


def _require_current_run(client, run_id, code_sha):
    _need(isinstance(run_id, str) and re.fullmatch(r'[1-9][0-9]{0,17}', run_id) is not None, 'CURRENT_RUN')
    run = client.json('/actions/runs/' + run_id)
    repository = (run.get('repository'), run.get('head_repository'))
    _need(run.get('id') == int(run_id) and run.get('head_sha') == code_sha and run.get('run_attempt') == 1
          and run.get('head_branch') == 'main' and run.get('path') == WORKFLOW
          and run.get('event') == 'workflow_dispatch' and run.get('status') == 'completed'
          and run.get('conclusion') == 'success'
          and all(isinstance(row, dict) and row.get('id') == _POLICY.repository_id
                  and row.get('full_name') == _POLICY.repository_full_name for row in repository), 'CURRENT_RUN')


def _verified_jobs(packets, run_id, code_sha, deadline):
    producer, readback = (_bundle(packets[role], role=role, policy=_POLICY) for role in ('producer', 'readback'))
    for role, item in (('producer', producer), ('readback', readback)):
        packet = packets[role]
        _need(item['run_id'] == int(run_id) and item['commit'] == code_sha
              and packet['run']['run_attempt'] == packet['job']['run_attempt'] == 1
              and packet['run']['status'] == 'completed' and packet['run']['conclusion'] == 'success', 'CODE')
    for field in ('job_id','runner_id','artifact_id'):
        first, second = producer[field], readback[field]
        _need(type(first) is int and type(second) is int and min(first, second) > 0 and first != second, 'INDEPENDENCE')
    _need(producer['completed_at'] <= readback['started_at'] <= readback['completed_at'] < deadline, 'SERVER_CLOCK')
    return producer, readback


def verify_completed_capture(repo, client, run_id, code_sha, target_commit=None):
    if re.fullmatch(r'[0-9a-f]{40}', code_sha or '') is None:
        raise ValueError('GORICAL_CERTIFIED_CAPTURE_ATTESTATION_CODE')
    _require_current_run(client, run_id, code_sha)
    if target_commit is None:
        target_commit = json.loads((repo / _REGISTRATION).read_bytes())['target_archive_commit']
    plan, registration, _, selected, deadline = _read_scope(repo, target_commit)
    packets = client.read_run_bundle(run_id, policy=_POLICY, attempt=1)
    producer, reader = _verified_jobs(packets, run_id, code_sha, deadline)
    report, readback = producer['report'], reader['report']
    raw = producer['members']['certified-history.sealed.json']
    capture_ref, frozen_ref = (checked_sha(report[key]) for key in ('evidence_sha256','frozen_cases_sha256'))
    cipher_hash = sha256(raw).hexdigest()
    fields = {key: value for key, value in report.items() if key not in ('evidence_sha256', 'metrics_cipher_sha256')}
    start, seal, independent_at = (clock(value) for value in (
        report['started_at'], report['sealed_at'], readback['readback_at']))
    # Artifact API timestamps use whole seconds. The job deadline check above remains strict.
    second = timedelta(seconds=1)
    _need(producer['started_at'] <= start <= seal < clock(packets['producer']['artifact']['created_at']) + second
          and reader['started_at'] <= independent_at < clock(packets['readback']['artifact']['created_at']) + second,
          'RECEIPT_CLOCK')
    _need(digest(fields) == capture_ref and report['metrics_cipher_sha256'] == cipher_hash
          and codec._checked_cipher(raw)['observed_at'] == report['sealed_at'], 'CIPHER')
    counts = report['counts']
    gathered = counts['captured']
    _need(report['schema'] == SCHEMA and report['registration_sha256'] == registration
          and report.get('variant') == plan.get('variant')
          and report['source_scope_sha256'] == plan['target_scope_sha256']
          and report['training_archive_commit'] == plan['training_archive_commit']
          and report['day'] == plan['day'] and report['model_version'] == MODEL_VERSION
          and report['target_archive_commit'] == target_commit
          and report['input_at'] == plan['input_at'] and report['trials'] == plan['trials']
          and clock(report['readback_deadline']) == deadline
          and counts['registered'] == len(selected) == gathered + counts['source_held']
          and 0 < gathered <= len(selected)
          and 0 <= counts['ability_changed'] <= counts['with_added_history'] <= gathered
          and 0 <= counts['trifecta_distribution_changed'] <= counts['with_added_history'], 'REGISTRATION')
    _need(readback == dict(schema=SCHEMA + '_INDEPENDENT_READBACK', capture_evidence_sha256=capture_ref,
                           metrics_cipher_sha256=cipher_hash, cases=gathered, frozen_cases_sha256=frozen_ref,
                           readback_at=readback['readback_at'], target_archive_commit=target_commit), 'READBACK')
    proof = dict(schema=SCHEMA + '_SERVER_ATTESTATION', run_id=int(run_id), code_sha=code_sha,
                 registration_sha256=registration, target_archive_commit=target_commit, counts=counts,
                 captured_evidence_sha256=capture_ref, frozen_cases_sha256=frozen_ref, cipher_sha256=cipher_hash,
                 readback_complete_at=reader['completed_at'].isoformat(), deadline=deadline.isoformat(),
                 seconds_before_t15=int((deadline-reader['completed_at']).total_seconds()),
                 jobs=[producer['job_id'], reader['job_id']], runners=[producer['runner_id'], reader['runner_id']],
                 artifacts=[producer['artifact_id'], reader['artifact_id']],
                 artifact_zip_sha256=[producer['archive_sha256'], reader['archive_sha256']],
                 producer_wall_seconds=int((producer['completed_at']-producer['started_at']).total_seconds()))
    return dict(proof, evidence_sha256=digest(proof)), report, raw
