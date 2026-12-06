"""Schedule and retain the registered pre-race older-history comparison."""

from hashlib import sha256
import re

from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import API
from race_ai.keirin_github_origin_evidence import MAX_ARCHIVE_BYTES, _report
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .certified_history_future import _read_scope
from .freeze import _git_pin, _utc
from .joint_finish_auto import archive_ancestor
from .score_privacy import CERTIFIED_HISTORY_OUTCOMES_SCOPE, open_score_metrics
from .weather_trial_receipts import _id, _inventory, _matches_job, _named, _step


DAY = '2026-12-06'
LAST_CUTOFF = '2026-12-06T16:52:00+09:00'
REGISTRATION_SHA = 'a1104ae3b36b8c983d65f25aed1941a2de8eed051125360eebf4cda91f061431'
TARGET_ARCHIVE = 'b930fef87722b4d3bad09e2770f89595939e8026'
CAPTURE_RUN = '47602335136'
CAPTURE_CODE = 'f5b50ae45ada90e7e6859c9428d598300ae2926a'
CAPTURE_EVIDENCE = '0f5b6f88f083cca93f056e2d99a888ae018eef606182bb8806710be259f538ab'
JOB = 'certified-history-registered-score'
WORKFLOW = '.github/workflows/keirin-gorical-score.yml'
EVENTS = ('repository_dispatch', 'workflow_run', 'schedule')
SCHEMA = 'GORICAL_REGISTERED_OLDER_HISTORY_RECEIPT_V1'
ARTIFACT_PREFIX = 'gorical-registered-history-'
RECEIPT = 'score.json'
METRICS = 'score.sealed.json'
_SCORE_STEP = 'Score the registered older-history forecasts'
_UPLOAD_STEP = 'Upload registered older-history evidence'
_REQUEST = {'result_archive_commit', 'as_of', 'ready_races', 'result_set_sha256'}
_MISS = (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError)


def plan_registered_history_score(repo, index_commit, *, at):
    at = _utc(at)
    if at <= clock(LAST_CUTOFF):
        return None
    plan, registration, original, selected, _ = _read_scope(repo, TARGET_ARCHIVE, fetch_index=False)
    if (plan['day'], registration, max(clock(row['cutoff_at']) for row in selected.values())) != (
            DAY, REGISTRATION_SHA, clock(LAST_CUTOFF)):
        raise ValueError('GORICAL_AUTO_HISTORY_REGISTRATION')
    if not archive_ancestor(original.repo, TARGET_ARCHIVE, index_commit):
        raise ValueError('GORICAL_AUTO_HISTORY_ARCHIVE_LINEAGE')
    store = records.RecordStore(repo, DAY, index_commit=index_commit, reuse_owner_key=True)
    originals, results = store.index['originals'], store.index['results']
    available, changes = {}, {}
    for race, frozen in selected.items():
        current = originals.get(race)
        if current != frozen:
            changes[race] = current
            continue
        versions = results.get(race)
        if versions and clock(frozen['cutoff_at']) < clock(versions[0]['observed_at']) and (
                clock(versions[-1]['observed_at']) < at):
            available[race] = versions
    if not available:
        return None
    scope = digest(dict(capture_evidence_sha256=CAPTURE_EVIDENCE, official_results=available,
                        changed_originals=changes))
    return dict(result_archive_commit=index_commit, as_of=at.isoformat(), ready_races=len(available),
                result_set_sha256=scope)


def checked_history_request(repo, request, *, archive_tip, now):
    if type(request) is not dict or request.keys() != _REQUEST or type(request['ready_races']) is not int:
        raise ValueError('GORICAL_AUTO_HISTORY_OFFICIAL_REQUEST')
    pin = _git_pin(request['result_archive_commit'])
    checked_sha(request['result_set_sha256'])
    now, at = _utc(now), clock(request['as_of'])
    if (at > now or plan_registered_history_score(repo, pin, at=at) != request
            or not archive_ancestor(repo, pin, archive_tip)):
        raise ValueError('GORICAL_AUTO_HISTORY_OFFICIAL_REQUEST')
    latest = request if pin == archive_tip else plan_registered_history_score(repo, archive_tip, at=now)
    if latest is None:
        raise ValueError('GORICAL_AUTO_HISTORY_RESULT_SET_UNAVAILABLE')
    return latest


def _retained_history_receipt(client, artifact, request, private):
    artifact_id, lineage = artifact['id'], artifact['workflow_run']
    run_id, head = lineage['id'], lineage['head_sha']
    scope = request['result_set_sha256']
    if (not all(_id(value) for value in (artifact_id, run_id)) or not re.fullmatch(r'[a-f0-9]{40}', head)
            or (lineage['head_branch'], lineage['repository_id'], lineage['head_repository_id'])
            != ('main', 1416489937, 1416489937)
            or artifact['expired'] is not False or artifact['name'] != ARTIFACT_PREFIX + scope
            or not 0 < artifact['size_in_bytes'] <= MAX_ARCHIVE_BYTES):
        return None
    route = f'/actions/runs/{run_id}/attempts/1'
    run = client.json(route)
    if (run['id'], run['head_sha'], run['head_branch'], run['path'], run['run_attempt'], run['url']) != (
            run_id, head, 'main', WORKFLOW, 1, f'{API}/actions/runs/{run_id}'):
        return None
    if run['status'] not in ('in_progress', 'completed') or run['event'] not in EVENTS:
        return None
    if any((run[key]['id'], run[key]['full_name']) != (1416489937, 'haji84/RACE-AI')
           for key in ('repository', 'head_repository')):
        return None
    job = _named(_inventory(client, route + '/jobs?per_page=100', 'jobs'), JOB)
    if not _matches_job(job, run, 1) or (job['head_branch'], job['status'], job['conclusion']) != (
            'main', 'completed', 'success'):
        return None
    _, scored_at = _step(job, _SCORE_STEP)
    uploaded_at, upload_complete = _step(job, _UPLOAD_STEP)
    if not scored_at <= uploaded_at <= clock(artifact['created_at']) <= upload_complete:
        return None
    wire = client._read(f'/actions/artifacts/{artifact_id}/zip', archive=True)
    if len(wire) != artifact['size_in_bytes']:
        return None
    receipt, files = _report(wire, RECEIPT, artifact['digest'], (RECEIPT, METRICS))
    ciphertext = files[METRICS]
    public = {key: value for key, value in receipt.items()
              if key not in ('evidence_sha256', 'metrics_cipher_sha256')}
    proof = digest(public)
    if (receipt['schema'], receipt['day'], receipt['capture_evidence_sha256'], receipt['result_set_sha256'],
        receipt['run_id'], receipt['code_sha'], receipt['evidence_sha256'], receipt['metrics_cipher_sha256']) != (
            SCHEMA, DAY, CAPTURE_EVIDENCE, scope, str(run_id), head, proof, sha256(ciphertext).hexdigest()):
        return None
    exact = open_score_metrics(ciphertext, private, DAY, report_ref=proof, scope=CERTIFIED_HISTORY_OUTCOMES_SCOPE)
    outcome_digest = digest({key: value for key, value in exact.items() if key != 'evidence_sha256'})
    counts = exact['counts']
    scored, nonnormal = counts['scored'], counts.get('result_nonnormal_held', 0)
    if (exact['capture_evidence_sha256'] != CAPTURE_EVIDENCE
            or not outcome_digest == exact['evidence_sha256'] == receipt['outcomes_sha256']
            or exact['result_archive_commit'] != receipt['result_archive_commit']
            or counts != receipt['counts']
            or type(scored) is not int or type(nonnormal) is not int
            or scored < 0 or nonnormal < 0 or scored + nonnormal != request['ready_races']
            or (nonnormal and (counts.get('result_unverified_held', 0) or counts.get('original_unverified_held', 0)))):
        return None
    return dict(retained_run_id=run_id, retained_artifact_id=artifact_id,
                retained_result_archive_commit=exact['result_archive_commit'], retained_evidence_sha256=proof)


def find_retained_history_score(client, request, private):
    name = ARTIFACT_PREFIX + request['result_set_sha256']
    try:
        artifacts = _inventory(client, '/actions/artifacts?per_page=100&name=' + name, 'artifacts')
    except _MISS:
        return None
    for artifact in artifacts:
        try:
            matching = _retained_history_receipt(client, artifact, request, private)
            if matching is not None:
                return matching
        except _MISS:
            continue
    return None
