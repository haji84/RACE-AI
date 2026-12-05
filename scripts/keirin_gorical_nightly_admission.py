"""Wake GORICAL's scheduled reconciliation on an authenticated overnight notice."""

from datetime import datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys

from race_ai.gorical.origin import (
    DISPATCH_ACTOR, DISPATCH_ACTOR_ID, SOURCE_READY_NOTICE, _source_repository,
    checked_official_source_notice, verify_official_source_ready,
)
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient, GitHubEvidenceError, _job_for_artifact
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, clock

WORKFLOW = '.github/workflows/keirin-gorical-score.yml'
SCORE_RUNTIME = {
    'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'haji84/RACE-AI', 'GITHUB_REPOSITORY_ID': '1416489937',
    'GITHUB_REF': 'refs/heads/main', 'GITHUB_REF_PROTECTED': 'true',
    'GITHUB_WORKFLOW_REF': f'haji84/RACE-AI/{WORKFLOW}@refs/heads/main',
}
NIGHTLY_SOURCE = 'GORICAL_NIGHTLY_SOURCE_ADMITTED_AT'
NIGHTLY_RIDER_RESULT = 'GORICAL_NIGHTLY_RIDER_RESULT_ADMITTED_AT'
_RESULT_READY_NOTICE = 'keirin-official-sp-result-ready'
MAX_QUEUE_AGE = timedelta(hours=2)
RIDER_AUDIT_JOB = 'nightly-rider-state'
TICKET_REVIEW_JOB = 'comparison-period'


def rider_audit_artifact_name(day):
    return f'gorical-nightly-rider-state-{checked_day(day).isoformat()}'


def ticket_review_artifact_name(day):
    return f'gorical-nightly-ticket-review-{checked_day(day).isoformat()}'


def _complete_items(inventory, key):
    rows = inventory.get(key)
    if (type(rows) is not list or type(inventory.get('total_count')) is not int
            or inventory['total_count'] != len(rows) or len(rows) > 100
            or not all(type(row) is dict for row in rows)):
        raise ValueError('GORICAL_NIGHTLY_RETENTION_INCOMPLETE_INVENTORY')
    return rows


def has_verified_rider_audit(day, code_sha, *, client=None):
    """Find the closed day's encrypted proof from a successful protected audit job."""
    return _has_verified_nightly_artifact(rider_audit_artifact_name(day), RIDER_AUDIT_JOB, code_sha, client=client)


def has_verified_ticket_review(day, code_sha, *, client=None):
    """Find the closed day's encrypted research result from the protected comparison job."""
    return _has_verified_nightly_artifact(ticket_review_artifact_name(day), TICKET_REVIEW_JOB, code_sha, client=client)


def _has_verified_nightly_artifact(name, job_name, code_sha, *, client=None):
    if not re.fullmatch(r'[a-f0-9]{40}', code_sha):
        raise ValueError('GORICAL_NIGHTLY_RETENTION_CODE')
    client = GitHubEvidenceClient() if client is None else client
    repo_id = int(SCORE_RUNTIME['GITHUB_REPOSITORY_ID'])
    artifacts = _complete_items(client.json(f'/actions/artifacts?per_page=100&name={name}'), 'artifacts')
    for artifact in artifacts:
        origin = artifact.get('workflow_run')
        checksum = artifact.get('digest')
        if (artifact.get('name') != name or artifact.get('expired') is not False
                or type(artifact.get('id')) is not int or artifact['id'] <= 0
                or type(artifact.get('size_in_bytes')) is not int or artifact['size_in_bytes'] <= 0
                or type(checksum) is not str or not re.fullmatch(r'sha256:[a-f0-9]{64}', checksum)
                or type(origin) is not dict or origin.get('repository_id') != repo_id
                or origin.get('head_repository_id') != repo_id or origin.get('head_branch') != 'main'
                or origin.get('head_sha') != code_sha):
            continue
        run_id = origin.get('id')
        if type(run_id) is not int or not 0 < run_id < 10**18:
            continue
        path = f'/actions/runs/{run_id}'
        run = client.json(path)
        actor = run.get('actor')
        is_bot_dispatch = (run.get('event') == 'repository_dispatch' and type(actor) is dict
                           and actor.get('id') == DISPATCH_ACTOR_ID and actor.get('login') == DISPATCH_ACTOR
                           and actor.get('type') == 'Bot')
        is_source = is_bot_dispatch and run.get('display_title') == SOURCE_READY_NOTICE
        attempt, status = run.get('run_attempt'), run.get('status')
        is_late_result = (job_name == RIDER_AUDIT_JOB and is_bot_dispatch and run.get('display_title') == _RESULT_READY_NOTICE
                          and type(attempt) is int and attempt >= 1)
        # A later rerun can be queued while the first attempt's artifact remains valid.
        retained_run = (status in ('in_progress', 'completed') or
                        (is_late_result and attempt > 1 and status in ('queued', 'requested', 'pending', 'waiting')))
        if (run.get('id') != run_id or run.get('head_sha') != code_sha or run.get('head_branch') != 'main'
                or run.get('path') != WORKFLOW or not retained_run
                or not (run.get('event') == 'schedule' or is_source or is_late_result)
                or not all(_source_repository(run.get(field)) for field in ('repository', 'head_repository'))):
            continue
        jobs = _complete_items(client.json(path + '/jobs?per_page=100&filter=all'), 'jobs')
        try:
            job = _job_for_artifact(jobs, job_name, artifact)
        except GitHubEvidenceError:
            continue
        if (job.get('run_id') == run_id and job.get('head_sha') == code_sha
                and (not is_late_result or type(job.get('run_attempt')) is int and job['run_attempt'] == 1)):
            return True
    return False


def in_recovery_window(at):
    return time(0, 19) <= at.astimezone(RACE_TIMEZONE).time() < time(8)


def admit_source(client, env, *, now):
    if env.get('GITHUB_EVENT_NAME') != 'repository_dispatch':
        raise ValueError('GORICAL_NIGHTLY_SOURCE_EVENT')
    if env.get('GITHUB_RUN_ATTEMPT') != '1' or not in_recovery_window(now):
        return None
    return now, verify_official_source_ready(client, env, now=now)


def has_admitted_source(env, *, now):
    if not (stamp := env.get(NIGHTLY_SOURCE)):
        return False
    admitted = clock(stamp)
    # A queued job can use a fresh admission after the window ends.
    if (env.get('GITHUB_EVENT_NAME') != 'repository_dispatch' or env.get('GITHUB_RUN_ATTEMPT') != '1'
            or not in_recovery_window(admitted) or not timedelta() <= now - admitted <= MAX_QUEUE_AGE):
        raise ValueError('GORICAL_NIGHTLY_SOURCE_UNTRUSTED_ADMISSION')
    checked_official_source_notice(env, now=now)
    return True


def has_admitted_late_rider_result(env, notice, *, now):
    """Accept the preceding day's result notice only in its admitted nightly audit window."""
    stamp = env.get(NIGHTLY_RIDER_RESULT)
    if stamp in (None, ''):
        return False
    admitted = clock(stamp)
    previous = admitted.astimezone(RACE_TIMEZONE).date() - timedelta(days=1)
    # The scorer separately authenticates the GitHub event and the pinned result write.
    if (env.get('GITHUB_EVENT_NAME') != 'repository_dispatch' or env.get('GITHUB_RUN_ATTEMPT') != '1'
            or env.get('GITHUB_ACTOR') != DISPATCH_ACTOR or env.get('GITHUB_ACTOR_ID') != str(DISPATCH_ACTOR_ID)
            or not in_recovery_window(admitted) or not timedelta() <= now - admitted <= MAX_QUEUE_AGE
            or type(notice) is not dict
            or set(notice) != {'archive_commit', 'day', 'head_sha', 'result_sha256', 'run_attempt', 'run_id'}
            or checked_day(notice['day']) != previous
            or not all(type(notice[key]) is str and re.fullmatch(f'[a-f0-9]{{{size}}}', notice[key])
                       for key, size in (('archive_commit', 40), ('head_sha', 40), ('result_sha256', 64)))
            or type(notice['run_id']) is not int or not 1 <= notice['run_id'] < 10**15
            or type(notice['run_attempt']) is not int or not 1 <= notice['run_attempt'] <= 999):
        raise ValueError('GORICAL_NIGHTLY_RIDER_RESULT_UNTRUSTED_ADMISSION')
    return True


def main():
    try:
        runtime = SCORE_RUNTIME | {'GITHUB_JOB': 'signal', 'GITHUB_SERVER_URL': 'https://github.com',
                                   'RUNNER_ENVIRONMENT': 'github-hosted'}
        if not all(os.getenv(key) == value for key, value in runtime.items()) or not os.getenv('GITHUB_TOKEN'):
            raise ValueError('GORICAL_NIGHTLY_SOURCE_RUNTIME')
        result = admit_source(GitHubEvidenceClient(), os.environ, now=datetime.now(timezone.utc))
        if result is None:
            print('GORICAL_NIGHTLY_SOURCE_NOT_DUE')
            return 0
        admitted, proof = result
        with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
            print('ready=true', file=output)
            print(f'nightly_source={admitted.isoformat()}', file=output)
        print(json.dumps(dict(state='GORICAL_NIGHTLY_SOURCE_ADMITTED', admitted_at=admitted.isoformat(),
                              source=proof), sort_keys=True))
    except (KeyError, OSError, TypeError, ValueError) as error:
        print(f'GORICAL_NIGHTLY_SOURCE_HELD {type(error).__name__}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
