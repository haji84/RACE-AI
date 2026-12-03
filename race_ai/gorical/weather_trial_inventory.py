"""Find retained native humidity-trial pairs without downloading artifacts."""

from datetime import datetime, time, timedelta, timezone
import re
from urllib.parse import quote

from race_ai.keirin_github_evidence_client import API, GitHubEvidenceError, _server_time, need, only_named
from research.chatgpt_dt_r1.policy import checked_day

from .weather_capture import JST, POLICY

LOCAL_BRANCH = POLICY.allowed_ref.removeprefix('refs/heads/')
_ARTIFACT_NAMES = ('gorical-weather-trial-{run_id}', 'gorical-weather-trial-readback-{run_id}')


def _workflow_runs_path(day):
    start = datetime.combine(day, time.min, JST)
    end = start + timedelta(days=1, seconds=-1)
    created = '..'.join(quote(value.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
                        for value in (start, end))
    workflow = POLICY.producer_workflow_path.rsplit('/', 1)[-1]
    return f'/actions/workflows/{workflow}/runs?per_page=100&branch={LOCAL_BRANCH}&status=success&created={created}'


def _inventory(client, path, label):
    page = client.json(path)
    rows, count = page.get(label), page.get('total_count')
    need(type(rows) is list and type(count) is int and 0 <= count <= 100 and count == len(rows)
         and all(type(row) is dict for row in rows), 'GITHUB_EVIDENCE_PAGINATION_INCOMPLETE')
    return rows


def _positive_id(value):
    return type(value) is int and 0 < value < 10**18


def _same_repository(repository):
    return (type(repository) is dict and repository.get('id') == POLICY.repository_id
            and repository.get('full_name') == POLICY.repository_full_name)


def _eligible_run(row, day):
    try:
        created = _server_time(row.get('created_at'))
    except GitHubEvidenceError:
        return False
    run_id, attempt, head = row.get('id'), row.get('run_attempt'), row.get('head_sha')
    return (created.astimezone(JST).date() == day and _positive_id(run_id)
            and type(attempt) is int and attempt == 1 and type(head) is str and re.fullmatch('[a-f0-9]{40}', head)
            and row.get('path') == POLICY.producer_workflow_path and row.get('head_branch') == LOCAL_BRANCH
            and row.get('url') == f'{API}/actions/runs/{run_id}' and row.get('event') in POLICY.allowed_events
            and row.get('status') == 'completed' and row.get('conclusion') == 'success'
            and all(_same_repository(row.get(field)) for field in ('repository', 'head_repository')))


def _matches_artifact(artifact, row):
    artifact_id, lineage = artifact.get('id'), artifact.get('workflow_run')
    url = f'{API}/actions/artifacts/{artifact_id}'
    digest = artifact.get('digest')
    return (_positive_id(artifact_id) and artifact.get('expired') is False
            and type(digest) is str and re.fullmatch(r'sha256:[0-9a-f]{64}', digest)
            and artifact.get('url') == url and artifact.get('archive_download_url') == url + '/zip'
            and type(lineage) is dict and lineage.get('id') == row['id']
            and lineage.get('repository_id') == lineage.get('head_repository_id') == POLICY.repository_id
            and lineage.get('head_sha') == row['head_sha'] and lineage.get('head_branch') == LOCAL_BRANCH)


def _has_pair(client, row):
    run_id = row['id']
    artifacts = _inventory(client, f'/actions/runs/{run_id}/artifacts?per_page=100', 'artifacts')
    try:
        pair = [only_named(artifacts, template.format(run_id=run_id)) for template in _ARTIFACT_NAMES]
    except GitHubEvidenceError:
        return False
    return (all(_matches_artifact(artifact, row) for artifact in pair)
            and all(sum(item.get('id') == artifact['id'] for item in artifacts) == 1 for artifact in pair))


def find_candidate_runs(client, *, day) -> tuple[str, ...]:
    """Return stable run IDs for independent verification of complete native artifact pairs."""
    day = checked_day(day)
    rows = _inventory(client, _workflow_runs_path(day), 'workflow_runs')
    eligible = [row for row in rows if _eligible_run(row, day)]
    need(len({row['id'] for row in eligible}) == len(eligible), 'GORICAL_WEATHER_TRIAL_RUN_INVENTORY_AMBIGUOUS')
    return tuple(str(row['id']) for row in sorted(eligible, key=lambda row: row['id']) if _has_pair(client, row))
