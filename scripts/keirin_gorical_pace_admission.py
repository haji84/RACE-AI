"""Admit one automatic rolling calibration for the same closed official inputs."""

from datetime import datetime, timedelta, timezone
from itertools import islice
import os
from pathlib import Path
import re
import sys

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical.origin import require_source_ready_dispatch
from race_ai.gorical.pace_archive import EVENTS, WORKFLOW, is_repository, read_pace_evidence
from race_ai.gorical.replay import JST
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient, PACE_WORKFLOW_RUNS
from research.chatgpt_dt_r1.official_history import LOOKBACK_DAYS
from research.chatgpt_dt_r1.policy import clock


RUNS = PACE_WORKFLOW_RUNS
SOURCE_WORKFLOW = '.github/workflows/keirin-nationwide-ab-auto.yml'
RUNTIME = {
    'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'haji84/RACE-AI',
    'GITHUB_REPOSITORY_ID': '1416489937', 'GITHUB_REF': 'refs/heads/main',
    'GITHUB_REF_PROTECTED': 'true', 'GITHUB_JOB': 'fit',
    'GITHUB_WORKFLOW_REF': f'haji84/RACE-AI/{WORKFLOW}@refs/heads/main',
}
READY = 'READY_CLOSED_PACE_WINDOW'
READY_UNVERIFIED = 'READY_CLOSED_PACE_WINDOW_HISTORY_UNVERIFIED'
MAX_PRIOR_PROOFS = 8


def _need(condition, reason):
    if not condition:
        raise ValueError(reason)


def _verify_source(client, env, now):
    notice = require_source_ready_dispatch(env)
    payload = notice.get('client_payload')
    _need(is_repository(notice.get('repository')) and type(payload) is dict
          and payload.keys() == {'run_id', 'run_attempt', 'head_sha', 'day'}, 'GORICAL_PACE_SOURCE_EVENT')
    run_id, attempt, head, day = (payload[key] for key in ('run_id', 'run_attempt', 'head_sha', 'day'))
    _need(type(run_id) is int and 0 < run_id < 10**18 and type(attempt) is int and 0 < attempt < 10**9
          and type(head) is str and archive.COMMIT.fullmatch(head)
          and day == now.date().isoformat(), 'GORICAL_PACE_SOURCE_IDENTITY')
    source = client.json(f'/actions/runs/{run_id}/attempts/{attempt}')
    _need(source.get('id') == run_id and source.get('run_attempt') == attempt and source.get('head_sha') == head
          and source.get('path') == SOURCE_WORKFLOW and source.get('head_branch') == 'main'
          and source.get('status') in ('in_progress', 'completed')
          and source.get('event') in ('schedule', 'workflow_dispatch')
          and all(is_repository(source.get(field)) for field in ('repository', 'head_repository')),
          'GORICAL_PACE_SOURCE_RUN')
    inventory = client.json(f'/actions/runs/{run_id}/jobs?per_page=100&filter=all')
    rows = inventory.get('jobs')
    _need(type(rows) is list and type(inventory.get('total_count')) is int
          and inventory['total_count'] == len(rows) <= 100 and all(type(row) is dict for row in rows),
          'GORICAL_PACE_SOURCE_JOB_LIST')
    jobs = []
    for name in ('official-sp-capture', 'official-sp-independent-readback'):
        matches = [row for row in rows if row.get('name') == name
                   and type(row.get('run_attempt')) is int and row['run_attempt'] == attempt]
        _need(len(matches) == 1, 'GORICAL_PACE_SOURCE_JOB')
        job, = matches
        _need(type(job.get('id')) is int and job['id'] > 0 and job.get('run_id') == run_id
              and job.get('head_sha') == head and job.get('status') == 'completed'
              and job.get('conclusion') == 'success', 'GORICAL_PACE_SOURCE_JOB')
        jobs.append(job)
    capture, readback = jobs
    seen = clock(readback['completed_at'])
    _need(capture['id'] != readback['id']
          and clock(capture['started_at']) <= clock(capture['completed_at']) <= clock(readback['started_at'])
          <= seen <= now and seen.astimezone(JST).date() == now.date(), 'GORICAL_PACE_SOURCE_CLOCK')


def _official_scope(repo, pin, fit_day, today):
    first = fit_day - timedelta(days=LOOKBACK_DAYS)
    paths = [f'{prefix}/{first + timedelta(days=offset)}'
             for prefix in (official.ROOT, archive.ROOT) for offset in range((today - first).days)]
    return archive._cmd(repo, '--no-replace-objects', 'ls-tree', '--full-tree', pin, '--', *paths)[1]


def _completed_rolling_pins(client, head, current_id, now, fit_day, evaluation_days):
    history = client.json(RUNS)
    rows, total = history.get('workflow_runs'), history.get('total_count')
    _need(type(rows) is list and type(total) is int and len(rows) == min(100, total)
          and all(type(row) is dict for row in rows), 'GORICAL_PACE_HISTORY')
    dated = [(clock(row['created_at']), row) for row in rows]
    today = now.date()
    _need(total <= len(dated) or min(at for at, _ in dated).astimezone(JST).date() < today,
          'GORICAL_PACE_HISTORY_INCOMPLETE')
    recent = sorted(dated, key=lambda item: item[0], reverse=True)
    comparable = (row for at, row in recent if at <= now and at.astimezone(JST).date() == today
                  and row.get('id') != current_id and row.get('head_sha') == head
                  and row.get('head_branch') == 'main' and row.get('event') in EVENTS
                  and row.get('status') == 'completed' and row.get('conclusion') == 'success')
    for row in islice(comparable, MAX_PRIOR_PROOFS):
        proof = read_pace_evidence(client, str(row['id']), str(row['run_attempt']), head)
        if proof is None:
            continue
        report = proof['report']
        if (report['kind'] == 'verdict' and report['state'] in ('RETROSPECTIVE_REJECTED', 'FUTURE_VALIDATION_REQUIRED')
                and report['missing_days'] == [] and report['fit_day'] == fit_day.isoformat()
                and report['evaluation_days'] == evaluation_days):
            yield report['official_index_commit']


def automatic_pace_decision(repo, client, env, *, now):
    now = now.astimezone(JST)
    event = env['GITHUB_EVENT_NAME']
    _need(event in ('schedule', 'repository_dispatch'), 'GORICAL_PACE_AUTOMATIC_EVENT')
    if event == 'repository_dispatch':
        if not 1 <= now.hour < 8:
            return 'SKIP_SOURCE_NOTICE_OUTSIDE_NIGHT'
        _verify_source(client, env, now)
    head, run_id = env['GITHUB_SHA'], env['GITHUB_RUN_ID']
    _need(archive.COMMIT.fullmatch(head) and re.fullmatch(r'[1-9][0-9]{0,17}', run_id),
          'GORICAL_PACE_AUTOMATIC_IDENTITY')
    today = now.date()
    fit_day = today - timedelta(days=5)
    dates = [(fit_day + timedelta(days=offset)).isoformat() for offset in range(1, 5)]
    try:
        current_scope = None
        for pin in _completed_rolling_pins(client, head, int(run_id), now, fit_day, dates):
            if current_scope is None:
                current = official.fetch_partial_head(repo, with_ancestry=True)
                current_scope = _official_scope(repo, current, fit_day, today)
            if current_scope == _official_scope(repo, pin, fit_day, today):
                return 'SKIP_IDENTICAL_CLOSED_PACE_WINDOW'
    except (KeyError, ValueError, TypeError, OSError, OverflowError):
        return READY_UNVERIFIED
    return READY


def main():
    try:
        _need(all(os.getenv(key) == value for key, value in RUNTIME.items()) and os.getenv('GITHUB_TOKEN'),
              'GORICAL_PACE_AUTOMATIC_RUNTIME')
        repo = Path(os.environ['GITHUB_WORKSPACE']).resolve()
        _need(archive._cmd(repo, 'rev-parse', '--verify', 'HEAD')[1] == os.environ['GITHUB_SHA'],
              'GORICAL_PACE_AUTOMATIC_CHECKOUT')
        decision = automatic_pace_decision(repo, GitHubEvidenceClient(), os.environ, now=datetime.now(timezone.utc))
        with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
            print(f'ready={"true" if decision in (READY, READY_UNVERIFIED) else "false"}', file=output)
        print(decision)
    except (KeyError, ValueError, TypeError, OSError, OverflowError) as error:
        print(f'GORICAL_PACE_AUTOMATIC_HELD {type(error).__name__}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
