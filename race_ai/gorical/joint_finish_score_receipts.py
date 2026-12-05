"""Reuse a complete protected score of the same prospective timing study and results."""

from hashlib import sha256
import json
import re

from race_ai.keirin_github_evidence_client import API, _server_time
from race_ai.keirin_github_origin_evidence import COMMIT, MAX_ARCHIVE_BYTES, _report
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from .final_lap_prospective import MAX_JOINT_FINISH_CASES
from .joint_finish_prospective_score import SCHEMA, SCOPE
from .score_privacy import JOINT_FINISH_PROSPECTIVE_METRICS_SCOPE, open_score_metrics
from .weather_trial_receipts import _id, _inventory, _matches_job, _named, _step, _window


_PREFIX = 'gorical-joint-finish-result-'
_WORKFLOW = '.github/workflows/keirin-gorical-score.yml'
_EVENTS = ('repository_dispatch', 'workflow_run', 'schedule')
_REPO_ID = 1416489937
_SCORE = 'score.json'
_METRICS = 'joint-finish-interval-score.sealed.json'
_OUTER = {'evidence_sha256', 'metrics_cipher_sha256', 'result_set_sha256', 'code_sha', 'run_id', 'run_attempt'}
_REPORT = {
    'schema', 'scope', 'state', 'day_jst', 'official_index_commit', 'observed_archive_commit',
    'attestation_sha256', 'selected_races', 'paired_races', 'held_races', 'operational_model_changed',
}
_MISS = (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError)


def _require(valid):
    if not valid:
        raise ValueError('GORICAL_JOINT_FINISH_SCORE_RECEIPT_INVALID')


def _verified_jobs(client, run_id, attempt, code_sha, sealed_at, created):
    route = f'/actions/runs/{run_id}/attempts/{attempt}'
    run = client.json(route)
    _require(type(run['id']) is int and run['id'] == run_id
             and type(run['run_attempt']) is int and run['run_attempt'] == attempt
             and run['head_sha'] == code_sha and run['head_branch'] == 'main'
             and run['url'] == f'{API}/actions/runs/{run_id}'
             and run['path'] == _WORKFLOW and run['event'] in _EVENTS
             and all(run[key]['id'] == _REPO_ID and run[key]['full_name'] == 'haji84/RACE-AI'
                     for key in ('repository', 'head_repository')))
    jobs = _inventory(client, route + '/jobs?per_page=100', 'jobs')
    official = _named(jobs, 'official-score')
    score = _named(jobs, 'joint-finish-interval-score')
    _require(all(job['head_branch'] == 'main' and _matches_job(job, run, attempt) for job in (official, score)))
    _, official_end = _step(official, 'Score exact GORICAL originals against the retained official result revision')
    score_start, score_end = _step(score, 'Score the registered joint finish intervals')
    upload_start, upload_end = _step(score, 'Upload encrypted joint finish interval evidence')
    _require(official_end <= _window(official)[1] <= _window(score)[0] <= score_start
             <= sealed_at <= score_end <= upload_start <= created <= upload_end)


def _retained(client, artifact, day, result_set_sha256, attestation_sha256, required_count, owner_private_pem):
    artifact_id, lineage = artifact['id'], artifact['workflow_run']
    run_id, code_sha = lineage['id'], lineage['head_sha']
    path = f'/actions/artifacts/{artifact_id}'
    _require(_id(artifact_id) and _id(run_id) and COMMIT.fullmatch(code_sha)
             and artifact['name'] == _PREFIX + result_set_sha256 and artifact['expired'] is False
             and lineage['head_branch'] == 'main' and lineage['repository_id'] == lineage['head_repository_id'] == _REPO_ID
             and type(artifact['size_in_bytes']) is int and 0 < artifact['size_in_bytes'] <= MAX_ARCHIVE_BYTES
             and artifact['url'] == API + path and artifact['archive_download_url'] == API + path + '/zip')
    created = _server_time(artifact['created_at'])
    _require(created < _server_time(artifact['expires_at']))
    wire = client._read(path + '/zip', archive=True)
    _require(len(wire) == artifact['size_in_bytes'])
    report, files = _report(wire, _SCORE, artifact['digest'], (_SCORE, _METRICS))
    sealed = files[_METRICS]
    _require(type(report) is dict and report.keys() == _REPORT | _OUTER
             and (report['schema'], report['scope'], report['state'], report['day_jst'])
             == (SCHEMA, SCOPE, 'SCORED_RESEARCH_ONLY', day)
             and report['attestation_sha256'] == attestation_sha256 and report['result_set_sha256'] == result_set_sha256
             and all(type(report[key]) is int for key in ('selected_races', 'paired_races', 'held_races'))
             and report['selected_races'] == report['paired_races'] == required_count and report['held_races'] == 0
             and report['operational_model_changed'] is False
             and all(COMMIT.fullmatch(report[key]) for key in ('official_index_commit', 'observed_archive_commit'))
             and report['code_sha'] == code_sha and report['run_id'] == str(run_id)
             and re.fullmatch(r'[1-9][0-9]{0,8}', report['run_attempt'])
             and report['metrics_cipher_sha256'] == sha256(sealed).hexdigest())
    public = {key: value for key, value in report.items() if key in _REPORT}
    proof = digest(public)
    _require(proof == report['evidence_sha256'])
    sealed_at = clock(json.loads(sealed)['observed_at']).replace(microsecond=0)
    _verified_jobs(client, run_id, int(report['run_attempt']), code_sha, sealed_at, created)
    private = open_score_metrics(sealed, owner_private_pem, day, report_ref=proof,
                                 scope=JOINT_FINISH_PROSPECTIVE_METRICS_SCOPE)
    _require(private['report'] == dict(public, evidence_sha256=proof)
             and private['automatic_result_set_sha256'] == result_set_sha256)
    return dict(artifact_id=artifact_id, run_id=run_id, archive_commit=report['official_index_commit'],
                proof_sha256=proof, artifact_zip_sha256=artifact['digest'][7:])


def find_retained_joint_finish_score(client, *, day, result_set_sha256, attestation_sha256, required_count,
                                     owner_private_pem):
    """Return safe metadata for a complete matching artifact, allowing incomplete ones to retry."""
    try:
        checked_day(day)
        checked_sha(result_set_sha256)
        checked_sha(attestation_sha256)
        _require(owner_private_pem and type(required_count) is int and required_count == MAX_JOINT_FINISH_CASES)
        artifacts = _inventory(client, '/actions/artifacts?per_page=100&name=' + _PREFIX + result_set_sha256, 'artifacts')
    except _MISS:
        return None
    for candidate in sorted(artifacts, key=lambda row: row['id']):
        try:
            return _retained(client, candidate, day, result_set_sha256, attestation_sha256, required_count,
                             owner_private_pem)
        except _MISS:
            continue
    return None
