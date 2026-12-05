"""Retain one native line-hold origin through the existing protected archive writer."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient, LINE_HOLD_WORKFLOW_RUNS
from research.chatgpt_dt_r1.policy import clock
from scripts.keirin_gorical_line_hold_shadow import WORKFLOW as SOURCE_WORKFLOW, trusted_run_event
from scripts.keirin_gorical_nightly_admission import has_admitted_source
from scripts.keirin_gorical_score import GENUINE_RUNTIME, OFFICIAL_NOTICE, _github_event, _verify_event as _verify_score_event


_REPOSITORY = {'id': int(GENUINE_RUNTIME['GITHUB_REPOSITORY_ID']), 'full_name': GENUINE_RUNTIME['GITHUB_REPOSITORY']}
_RECOVERY_DAYS = timedelta(days=7)
_MAX_JOB_CHECKS = 8
_MAX_ORIGIN_CHECKS = 4


def _is_source(run, run_id, source_sha):
    required = dict(id=int(run_id), path=SOURCE_WORKFLOW, head_branch='main', head_sha=source_sha,
                    status='completed', conclusion='success', run_attempt=1)
    return (type(run) is dict and all(run.get(key) == value for key, value in required.items())
            and type(run['id']) is int and type(run['run_attempt']) is int
            and trusted_run_event(run)
            and all(type(run.get(field)) is dict
                    and all(run[field].get(key) == value for key, value in _REPOSITORY.items())
                    for field in ('repository', 'head_repository')))


def _verify_event(run_id, source_sha):
    event = os.getenv('GITHUB_EVENT_NAME')
    if event == 'workflow_dispatch':
        return
    if event != 'workflow_run':
        raise ValueError('GORICAL_LINE_HOLD_RETAIN_EVENT_BINDING')
    with Path(os.environ['GITHUB_EVENT_PATH']).open('rb') as source:
        raw = source.read(262_145)
    if len(raw) > 262_144:
        raise ValueError('GORICAL_LINE_HOLD_RETAIN_EVENT_BINDING')
    packet = json.loads(raw)
    if packet.get('action') != 'completed' or not _is_source(packet['workflow_run'], run_id, source_sha):
        raise ValueError('GORICAL_LINE_HOLD_RETAIN_EVENT_BINDING')


def _verify_recovery_event(repo, now):
    event = os.getenv('GITHUB_EVENT_NAME')
    if (repo.resolve() != Path(os.environ['GITHUB_WORKSPACE']).resolve()
            or os.getenv('GITHUB_RUN_ATTEMPT') != '1'
            or os.getenv('RUNNER_ENVIRONMENT') != 'github-hosted'):
        raise ValueError('GORICAL_LINE_HOLD_RETAIN_RECOVERY_RUNTIME')
    if (event != 'schedule' and not has_admitted_source(os.environ, now=now)
            and (event != 'repository_dispatch' or _github_event().get('action') != OFFICIAL_NOTICE)):
        raise ValueError('GORICAL_LINE_HOLD_RETAIN_RECOVERY_EVENT')
    _verify_score_event(now)


def _recent_runs(client, now):
    inventory = client.json(LINE_HOLD_WORKFLOW_RUNS)
    rows, total = inventory.get('workflow_runs'), inventory.get('total_count')
    if type(rows) is not list or type(total) is not int or len(rows) != min(total, 100):
        raise ValueError('GORICAL_LINE_HOLD_RETAIN_RECOVERY_INVENTORY')
    candidates = {}
    for run in rows:
        try:
            run_id, source_sha = str(run['id']), run['head_sha']
            if not archive.RUN.fullmatch(run_id) or not archive.COMMIT.fullmatch(source_sha):
                continue
            if (not _is_source(run, run_id, source_sha)
                    or not now - _RECOVERY_DAYS <= clock(run['created_at']) <= clock(run['updated_at']) <= now):
                continue
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        candidates[run_id] = source_sha
    return candidates


def _attested(client, run_id, source_sha):
    inventory = client.json(f'/actions/runs/{run_id}/attempts/1/jobs?per_page=100')
    jobs = inventory.get('jobs')
    if type(jobs) is not list or len(jobs) != inventory.get('total_count') or len(jobs) > 100:
        raise ValueError('GORICAL_LINE_HOLD_RETAIN_RECOVERY_JOBS')
    attest = [job for job in jobs if job.get('name') == 'attest']
    expected = dict(run_id=int(run_id), run_attempt=1, head_sha=source_sha,
                    status='completed', conclusion='success')
    return len(attest) == 1 and all(attest[0].get(key) == value for key, value in expected.items())


def recover_recent(repo, code_sha, client, *, now):
    from race_ai.gorical import line_hold_archive as keeper

    candidates = _recent_runs(client, now)
    result = dict(state='GORICAL_LINE_HOLD_ORIGIN_RECONCILED', candidates=len(candidates),
                  inspected=0, checked=0, new_origins=0, retained_slots=0, held=0)
    if not candidates:
        return result
    tip = official.fetch_partial_head(repo, with_ancestry=True)
    manifests = {f'{keeper.PREFIX}/runs/{run_id}/manifest.json': (run_id, sha)
                 for run_id, sha in candidates.items()}
    _, retained = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only',
                               tip, '--', *manifests)
    known = set(retained.splitlines())
    pending = [candidate for path, candidate in manifests.items() if path not in known]
    for run_id, source_sha in pending[:_MAX_JOB_CHECKS]:
        if client.stopped_reason or result['checked'] >= _MAX_ORIGIN_CHECKS:
            break
        result['inspected'] += 1
        try:
            if not _attested(client, run_id, source_sha):
                continue
            if (source_sha != code_sha and archive._cmd(
                    repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                    source_sha, code_sha, okay=True)[0]):
                continue
            result['checked'] += 1
            saved = keeper.retain_prospective_origin(repo, run_id, expected_code_sha=source_sha, client=client)
            if saved['state'] != 'RETAINED_PROSPECTIVE_LINE_HOLD_ORIGIN':
                result['held'] += 1
            elif saved['written']:
                result['new_origins'] += 1
                result['retained_slots'] += saved['accepted_slots']
        except (KeyError, OSError, TypeError, ValueError):
            result['held'] += 1
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--run', default='')
    parser.add_argument('--source-sha', default='')
    parser.add_argument('--reconcile-recent', action='store_true')
    args = parser.parse_args()
    try:
        if any(os.getenv(key) != value for key, value in GENUINE_RUNTIME.items()):
            raise ValueError('GORICAL_LINE_HOLD_RETAIN_UNTRUSTED_RUNTIME')
        if args.reconcile_recent and (args.run or args.source_sha):
            raise ValueError('GORICAL_LINE_HOLD_RETAIN_RECOVERY_INPUTS')
        if not args.reconcile_recent and not (archive.COMMIT.fullmatch(args.source_sha) and archive.RUN.fullmatch(args.run)):
            raise ValueError('GORICAL_LINE_HOLD_RETAIN_INPUTS')
        code = os.getenv('GITHUB_SHA', '')
        if not archive.COMMIT.fullmatch(code) or archive._cmd(args.repo, 'rev-parse', '--verify', 'HEAD')[1] != code:
            raise ValueError('GORICAL_LINE_HOLD_RETAIN_CHECKOUT')
        if args.reconcile_recent:
            now = datetime.now(timezone.utc)
            _verify_recovery_event(args.repo, now)
            report = recover_recent(args.repo, code, GitHubEvidenceClient(), now=now)
            print(json.dumps(report, sort_keys=True, allow_nan=False))
            return 0
        _verify_event(args.run, args.source_sha)
        if archive._cmd(args.repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                        args.source_sha, code, okay=True)[0]:
            raise ValueError('GORICAL_LINE_HOLD_RETAIN_SOURCE_ANCESTRY')
        from race_ai.gorical.line_hold_archive import retain_prospective_origin

        report = retain_prospective_origin(args.repo, args.run, expected_code_sha=args.source_sha)
        print(json.dumps(report, sort_keys=True, allow_nan=False))
        return 0
    except (KeyError, OSError, TypeError, ValueError) as error:
        label = str(error) if type(error) is ValueError and str(error).startswith('GORICAL_LINE_HOLD_RETAIN_') else (
            type(error).__name__)
        print(json.dumps(dict(state='GORICAL_LINE_HOLD_RETENTION_HELD', error=label)))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
