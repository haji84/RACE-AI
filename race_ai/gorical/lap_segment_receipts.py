"""Recognize a protected audit of the exact registered study and official results."""

from hashlib import sha256
import json
import re

from race_ai.keirin_github_evidence_client import API, _server_time
from race_ai.keirin_github_origin_evidence import COMMIT, MAX_ARCHIVE_BYTES, _report
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .lap_segment_audit import PUBLIC_SCHEMA
from .score_privacy import LAP_SEGMENT_METRICS_SCOPE, check_score_metrics
from .weather_trial_receipts import _id, _inventory, _matches_job, _named, _step, _window


PREFIX = 'gorical-lap-segment-result-'
RECEIPT = 'lap-segment-receipt.json'
METRICS = 'gorical-lap-segment.metrics.sealed.json'
EVENTS = ('repository_dispatch', 'workflow_run', 'schedule', 'push')
WORKFLOW = '.github/workflows/keirin-gorical-score.yml'
CALLABLE = '.github/workflows/keirin-gorical-lap-segment-audit.yml'
REUSED_SCHEMA = 'GORICAL_PROSPECTIVE_LAP_SEGMENT_REUSED_V1'
VIDEO_HELD_SCHEMA = 'GORICAL_PROSPECTIVE_LAP_VIDEO_HELD_V1'
_OUTER = {'code_sha', 'run_id', 'run_attempt', 'evidence_sha256', 'metrics_cipher_sha256'}
_REPO_ID = 1416489937
_MISS = (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError)


def _require(valid):
    if not valid:
        raise ValueError('GORICAL_LAP_SEGMENT_RECEIPT_INVALID')


def lap_scope(report, code_sha):
    """Keep other result updates and later observation clocks out of the score identity."""
    scope = dict(code_sha=code_sha, day=report['day'], study=report['study_evidence_sha256'],
                 official_results=report['result_set_sha256'])
    if 'video_review_set_sha256' in report:
        scope['video_reviews'] = checked_sha(report['video_review_set_sha256'])
    return digest(scope)


def _has_completed_segment(report):
    return report['state'] == 'SCORED_OFFICIAL_LATE_SEGMENT' or (
        'video_review_set_sha256' in report and any(
            segment['state'] == 'SCORED_INDEPENDENT_VIDEO_SEGMENT'
            for segment in report.get('segments', {}).values()
        )
    )


def _retained(client, artifact, report, code_sha, scope):
    artifact_id, lineage = artifact['id'], artifact['workflow_run']
    path = f'/actions/artifacts/{artifact_id}'
    _require(_id(artifact_id) and _id(lineage['id']) and artifact['expired'] is False
             and artifact['name'] == PREFIX + scope and lineage['head_sha'] == code_sha
             and lineage['head_branch'] == 'main'
             and lineage['repository_id'] == lineage['head_repository_id'] == _REPO_ID
             and type(artifact['size_in_bytes']) is int and 0 < artifact['size_in_bytes'] <= MAX_ARCHIVE_BYTES
             and artifact['url'] == API + path and artifact['archive_download_url'] == API + path + '/zip')
    created = _server_time(artifact['created_at'])
    _require(created < _server_time(artifact['expires_at']))
    wire = client._read(path + '/zip', archive=True)
    _require(len(wire) == artifact['size_in_bytes'])
    previous, files = _report(wire, RECEIPT, artifact['digest'], (RECEIPT, METRICS))
    sealed, run_id = files[METRICS], lineage['id']
    observed = clock(previous['as_of'])
    _require(previous.keys() == report.keys() | _OUTER
             and previous['schema'] == PUBLIC_SCHEMA
             and previous['state'] == report['state'] and _has_completed_segment(previous)
             and previous['code_sha'] == code_sha and previous['run_id'] == str(run_id)
             and re.fullmatch(r'[1-9][0-9]{0,8}', previous['run_attempt'])
             and COMMIT.fullmatch(previous['archive_commit'])
             and previous['lap_scope_sha256'] == lap_scope(previous, code_sha) == scope
             and observed <= clock(report['as_of'])
             and all(previous[key] == report[key] for key in report.keys() - {'archive_commit', 'binding_sha256', 'as_of'})
             and previous['metrics_cipher_sha256'] == sha256(sealed).hexdigest())
    proof = digest({key: value for key, value in previous.items() if key not in _OUTER})
    _require(proof == previous['evidence_sha256'])
    check_score_metrics(sealed, report['day'], report_ref=proof, scope=LAP_SEGMENT_METRICS_SCOPE)

    attempt = int(previous['run_attempt'])
    attempt_path = f'/actions/runs/{run_id}/attempts/{attempt}'
    run = client.json(attempt_path)
    _require(run['id'] == run_id and run['run_attempt'] == attempt and run['head_sha'] == code_sha
             and run['url'] == f'{API}/actions/runs/{run_id}' and run['head_branch'] == 'main'
             and run['path'] == WORKFLOW and run['event'] in EVENTS
             and all(run[key]['id'] == _REPO_ID and run[key]['full_name'] == 'haji84/RACE-AI'
                     for key in ('repository', 'head_repository')))
    callee = f'haji84/RACE-AI/{CALLABLE}@'
    callees = [row for row in run['referenced_workflows'] if row['path'].startswith(callee)]
    _require(callees and all(row['path'] == callee + code_sha and row['sha'] == code_sha
                             and row['ref'] == 'refs/heads/main' for row in callees))
    jobs = _inventory(client, attempt_path + '/jobs?per_page=100', 'jobs')
    upstream = _named(jobs, 'official-score')
    if any(row.get('name', '').startswith('lap-segment-audit [') for row in jobs):
        audit = _named(jobs, f"lap-segment-audit [{report['day']}] / audit")
    else:
        audit = _named(jobs, 'lap-segment-audit / audit')
    _require(_matches_job(upstream, run, attempt) and _matches_job(audit, run, attempt))
    upstream_start, upstream_end = _step(upstream, 'Score exact GORICAL originals against the retained official result revision')
    audit_start, audit_end = _step(audit, 'Compare the verified lap study with the fixed official snapshot')
    upload_start, upload_end = _step(audit, 'Upload encrypted lap audit evidence')
    sealed_at = clock(json.loads(sealed)['observed_at']).replace(microsecond=0)
    _require(upstream_start <= observed.replace(microsecond=0) <= upstream_end
             <= _window(upstream)[1] <= _window(audit)[0] <= audit_start
             <= sealed_at <= audit_end <= upload_start <= created <= upload_end)
    return dict(artifact_id=artifact_id, run_id=run_id, archive_commit=previous['archive_commit'],
                proof_sha256=proof, artifact_zip_sha256=artifact['digest'][7:])


def find_retained_lap_score(client, report, code_sha):
    if not _has_completed_segment(report):
        return None
    scope = lap_scope(report, code_sha)
    try:
        artifacts = _inventory(client, '/actions/artifacts?per_page=100&name=' + PREFIX + scope, 'artifacts')
    except _MISS:
        return None
    for candidate in sorted(artifacts, key=lambda row: row['id']):
        try:
            return _retained(client, candidate, report, code_sha, scope)
        except _MISS:
            continue
    return None
