"""Retain aggregate pace evidence from a verified GitHub Actions completion."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical import pace_archive
from race_ai.gorical.pace_archive import append_pace_evidence, checked_signal, is_repository, read_pace_evidence
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient, PACE_WORKFLOW_RUNS
from race_ai.keirin_github_origin_evidence import _json_report
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE as JST, clock


RUNTIME = {
    'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'haji84/RACE-AI', 'GITHUB_REPOSITORY_ID': '1416489937',
    'GITHUB_REF': 'refs/heads/main', 'GITHUB_REF_PROTECTED': 'true', 'GITHUB_JOB': 'official-score',
    'GITHUB_WORKFLOW_REF': 'haji84/RACE-AI/.github/workflows/keirin-gorical-score.yml@refs/heads/main',
}
_RESULT_NOTICES = {'keirin-official-sp-settled', 'keirin-official-sp-result-ready'}
_RESULT_WORKFLOWS = {
    '.github/workflows/keirin-nationwide-ab-auto.yml': ('workflow_dispatch',),
    '.github/workflows/keirin-result-live.yml': ('schedule', 'workflow_dispatch'),
}
_RECENT = timedelta(days=3)
_MAX_RUN_CHECKS_PER_NOTICE = 8
_MAX_ARTIFACT_CHECKS_PER_NOTICE = 2
_HELD_ERRORS = (ValueError, TypeError, KeyError, IndexError, OSError, OverflowError)


def _check_recovery_notice(name, event):
    if name == 'repository_dispatch':
        return (event.get('action') in _RESULT_NOTICES and pace_archive._is_actions_bot(event.get('sender'))
                and os.getenv('GITHUB_ACTOR') == 'github-actions[bot]' and os.getenv('GITHUB_ACTOR_ID') == '41898282')
    if name == 'workflow_run' and event.get('action') == 'completed':
        run = event.get('workflow_run')
        return (type(run) is dict and run.get('status') == 'completed' and run.get('head_branch') == 'main'
                and all(is_repository(run.get(field)) for field in ('repository', 'head_repository'))
                and run.get('event') in _RESULT_WORKFLOWS.get(run.get('path'), ()))
    return False


def _runtime(args, *, reconcile_recent=False):
    if any(os.getenv(key) != value for key, value in RUNTIME.items()):
        raise ValueError('GORICAL_PACE_RETENTION_RUNTIME')
    repo = Path(args.repo).resolve()
    sha = os.environ.get('GITHUB_SHA', '')
    if (repo != Path(os.environ['GITHUB_WORKSPACE']).resolve() or not archive.COMMIT.fullmatch(sha)
            or archive._cmd(repo, 'rev-parse', '--verify', 'HEAD')[1] != sha):
        raise ValueError('GORICAL_PACE_RETENTION_CHECKOUT')
    with Path(os.environ['GITHUB_EVENT_PATH']).open('rb') as source:
        raw = source.read(262_145)
    if not 0 < len(raw) <= 262_144:
        raise ValueError('GORICAL_PACE_RETENTION_EVENT_SIZE')
    event = _json_report(raw)
    name = os.getenv('GITHUB_EVENT_NAME')
    if type(event) is not dict or not is_repository(event.get('repository')):
        raise ValueError('GORICAL_PACE_RETENTION_EVENT')
    if reconcile_recent:
        if not _check_recovery_notice(name, event):
            raise ValueError('GORICAL_PACE_RETENTION_RECOVERY_NOTICE')
    else:
        if name != 'workflow_run' or event.get('action') != 'completed':
            raise ValueError('GORICAL_PACE_RETENTION_EVENT')
        checked_signal(event.get('workflow_run'), args.upstream_run, args.upstream_attempt, args.upstream_sha)
    return repo


def _recent_attempts(client, now):
    inventory = client.json(PACE_WORKFLOW_RUNS)
    rows, total = inventory.get('workflow_runs'), inventory.get('total_count')
    if type(rows) is not list or type(total) is not int or len(rows) != min(total, 100):
        raise ValueError('GORICAL_PACE_RECOVERY_INVENTORY')
    candidates = {}
    for row in rows:
        if (type(row) is not dict or row.get('event') != 'repository_dispatch'
                or row.get('conclusion') != 'success'):
            continue
        try:
            run, attempt, code = row['id'], row['run_attempt'], row['head_sha']
            checked_signal(row, str(run), str(attempt), code)
            started, completed = clock(row['created_at']), clock(row['updated_at'])
            local_start, local_end = started.astimezone(JST), completed.astimezone(JST)
            night_possible = local_start.date() != local_end.date() or (local_start.hour < 8 and local_end.hour >= 1)
            if now - _RECENT <= started <= completed <= now and night_possible:
                candidates[(run, attempt, code)] = started
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(candidates.items(), key=lambda entry: (entry[1], entry[0]), reverse=True)


def _retained_attempts(repo, fit_days):
    head = official.fetch_partial_head(repo, with_ancestry=True)
    folders = [f'{pace_archive.PREFIX}/{day}/' for day in sorted(fit_days)]
    _, listing = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', head, '--', *folders)
    found = set()
    for path in listing.splitlines():
        try:
            raw = archive.read_blob_bytes(repo, head, path, max_bytes=pace_archive.MAX_RETAINED)
            record = json.loads(raw)
            report, _, expected_path = pace_archive._archive_record(record)
            if path == expected_path and not _pending_verdict(report):
                source = record['source']
                found.add((source['upstream_run_id'], source['upstream_run_attempt'], source['upstream_sha']))
        except (KeyError, TypeError, ValueError):
            continue
    return found


def _pending_verdict(report):
    return report['kind'] == 'preflight' and report['state'] == 'READY_FOR_AUTHENTICATED_FIT'


def _retain(repo, client, run, attempt, head, *, require_closed=False):
    summary = dict(upstream_run_id=run, upstream_attempt=int(attempt))
    retained = read_pace_evidence(client, run, attempt, head)
    if retained is None:
        return dict(summary, state='HELD_PACE_EVIDENCE_UNAVAILABLE', written=False)
    report = retained['report']
    if require_closed and _pending_verdict(report):
        return dict(summary, state='HELD_PACE_VERDICT_UNAVAILABLE', written=False)
    return dict(summary, state=report['state'], kind=report['kind'], counts=report['counts'],
                report_evidence_sha256=report['report_evidence_sha256'], **append_pace_evidence(repo, retained))


def _completed_calibration(client, run, attempt, head):
    rows = client.json(f'/actions/runs/{run}/jobs?per_page=100&filter=all')
    for job in pace_archive._proof_list(rows, 'jobs'):
        if (job.get('run_id'), job.get('run_attempt'), job.get('head_sha'),
                job.get('status'), job.get('conclusion')) != (run, attempt, head, 'completed', 'success'):
            continue
        if job.get('name') == 'aggregate':
            return True
        if job.get('name') == 'fit' and any(
            step.get('name') == 'Fit a bounded pace coefficient on earlier official results'
            and step.get('conclusion') == 'success' for step in job.get('steps', ())
        ):
            return True
    return False


def reconcile_recent(repo, client, *, now):
    candidates = _recent_attempts(client, now)
    today = now.astimezone(JST).date()
    fit_days = {today - timedelta(days=5 + offset) for offset in range(_RECENT.days + 1)}
    known = _retained_attempts(repo, fit_days) if candidates else set()
    pending = [identity for identity, _ in candidates if identity not in known]
    retained, failed, unavailable, examined = [], 0, 0, 0
    for run, attempt, head in pending[:_MAX_RUN_CHECKS_PER_NOTICE]:
        try:
            if not _completed_calibration(client, run, attempt, head):
                continue
            examined += 1
            summary = _retain(repo, client, str(run), str(attempt), head, require_closed=True)
        except _HELD_ERRORS:
            failed += 1
            if client.stopped_reason or examined == _MAX_ARTIFACT_CHECKS_PER_NOTICE:
                break
            continue
        if summary.get('kind') is None:
            unavailable += 1
        else:
            retained.append(summary)
        if examined == _MAX_ARTIFACT_CHECKS_PER_NOTICE:
            break
    return dict(state='GORICAL_PACE_RECONCILIATION', candidates=len(candidates), pending=len(pending),
                examined=examined, failed=failed, unavailable=unavailable, retained=retained)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True)
    parser.add_argument('--reconcile-recent', action='store_true')
    for key in ('run', 'attempt', 'sha'):
        parser.add_argument('--upstream-' + key)
    args = parser.parse_args(argv)
    try:
        upstream = (args.upstream_run, args.upstream_attempt, args.upstream_sha)
        if (args.reconcile_recent and any(value is not None for value in upstream)
                or not args.reconcile_recent and not all(upstream)):
            raise ValueError('GORICAL_PACE_RETENTION_ARGUMENTS')
        repo = _runtime(args, reconcile_recent=args.reconcile_recent)
        client = GitHubEvidenceClient()
        if args.reconcile_recent:
            summary = reconcile_recent(repo, client, now=datetime.now(timezone.utc))
        else:
            summary = _retain(repo, client, *upstream)
        print(json.dumps(summary, sort_keys=True, allow_nan=False), flush=True)
        return 0
    except _HELD_ERRORS:
        print('GORICAL_PACE_RETENTION_FAILED', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
