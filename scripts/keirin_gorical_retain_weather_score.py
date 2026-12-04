"""Retain one authenticated GORICAL humidity score in the existing owner archive."""

import argparse
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import sys

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical.pace_archive import _is_actions_bot, is_repository
from race_ai.gorical.weather_capture import MAX_EVENT
from race_ai.gorical.weather_trial_receipts import (
    STUDY, _WORKFLOW, _id, _verified_packet, completed_score_packet, score_artifacts,
)
from race_ai.gorical.weather_trial_score_archive import PREFIX, append_score
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_github_origin_evidence import _json_report
from research.chatgpt_dt_r1.policy import checked_day, clock
from scripts.keirin_gorical_nightly_admission import has_admitted_source
from scripts.keirin_gorical_retain_pace import RUNTIME, _check_recovery_notice
from scripts.keirin_gorical_score import MATCHED_REVIEW_CRON


_OFFICIAL_NOTICES = {'keirin-official-sp-result-ready', 'keirin-official-sp-settled'}
_WORKFLOW_ID = 437415448
_INPUT = 'weather_score_retain_run'
_RUNS = '/actions/workflows/keirin-gorical-score.yml/runs?per_page=100&branch=main'
_NOTICE_RUN_LIMIT = 8
_NIGHTLY_RUN_LIMIT = 800


def _need(condition, reason):
    if not condition:
        raise ValueError('GORICAL_WEATHER_SCORE_RETENTION_' + reason)


def checked_source(run, run_id, attempt, head):
    _need(type(run) is dict and type(run.get('id')) is int and run['id'] == int(run_id)
          and type(run.get('run_attempt')) is int and run['run_attempt'] == attempt
          and type(run.get('workflow_id')) is int and run['workflow_id'] == _WORKFLOW_ID
          and run.get('path') == _WORKFLOW and run.get('head_sha') == head and run.get('head_branch') == 'main'
          and run.get('status') == 'completed' and run.get('conclusion') in ('success', 'failure')
          and all(is_repository(run.get(field)) for field in ('repository', 'head_repository')), 'SOURCE')
    event, title = run.get('event'), run.get('display_title')
    _need(event == 'workflow_run'
          or (event == 'repository_dispatch' and title in _OFFICIAL_NOTICES and _is_actions_bot(run.get('actor'))),
          'SOURCE_TRIGGER')


def _runtime(repo):
    _need(all(os.environ.get(name) == value for name, value in RUNTIME.items()), 'RUNTIME')
    repo, head = repo.resolve(), os.environ.get('GITHUB_SHA', '')
    _need(repo == Path(os.environ['GITHUB_WORKSPACE']).resolve() and archive.COMMIT.fullmatch(head)
          and archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1] == head, 'CHECKOUT')
    with Path(os.environ['GITHUB_EVENT_PATH']).open('rb') as source:
        payload = source.read(MAX_EVENT + 1)
    _need(0 < len(payload) <= MAX_EVENT, 'EVENT_SIZE')
    event = _json_report(payload)
    _need(type(event) is dict, 'EVENT')
    return repo, head, os.environ['GITHUB_EVENT_NAME'], event


def _daily_runs(client, day, *, all_pages):
    combined = []
    for event in ('workflow_run', 'repository_dispatch'):
        # Skipped notifications can fill several pages without producing scores.
        for conclusion in ('success', 'failure'):
            route = f'{_RUNS}&status={conclusion}&created={day.isoformat()}&event={event}&page='
            first = client.json(route + '1')
            total, rows = first.get('total_count'), first.get('workflow_runs')
            _need(type(total) is int and total >= 0 and type(rows) is list
                  and len(rows) == min(total, 100), 'RUN_INVENTORY')
            rows = list(rows)
            if all_pages:
                _need(total <= 1000, 'RUN_INVENTORY_LIMIT')
                for offset in range(100, total, 100):
                    page = client.json(route + str(offset // 100 + 1))
                    extra = page.get('workflow_runs')
                    _need(type(extra) is list and page.get('total_count') == total
                          and len(extra) == min(total - offset, 100), 'RUN_INVENTORY')
                    rows.extend(extra)
            _need(all(type(row) is dict and _id(row.get('id')) and row.get('event') == event
                      and row.get('conclusion') == conclusion for row in rows), 'RUN_INVENTORY')
            combined.extend(rows)
    _need(len({row['id'] for row in combined}) == len(combined), 'RUN_INVENTORY')
    return combined

def _eligible_runs(client, now, *, nightly):
    today = now.date()
    earliest = datetime.combine(checked_day(STUDY['first_day_jst']) - timedelta(days=1), datetime.min.time(), UTC)
    latest = checked_day(STUDY['last_day_jst']) + timedelta(days=2)
    if now < earliest or today > latest:
        return []
    candidates = []
    for day in (today, today - timedelta(days=1)):
        for row in _daily_runs(client, day, all_pages=nightly):
            head, attempt, run_id = row.get('head_sha'), row.get('run_attempt'), str(row['id'])
            try:
                checked_source(row, run_id, attempt, head)
                started = clock(row['created_at'])
                if (earliest <= started <= now and started.date() == day and _id(attempt)
                        and type(head) is str and archive.COMMIT.fullmatch(head)):
                    candidates.append((started, run_id, head))
            except (KeyError, TypeError, ValueError):
                continue
    # Preserve the previous work bound before making per-run artifact requests.
    if nightly:
        _need(len(candidates) <= _NIGHTLY_RUN_LIMIT, 'RUN_WORK_LIMIT')
    candidates.sort(reverse=True)
    return candidates if nightly else candidates[:_NOTICE_RUN_LIMIT]


def _known_scopes(repo):
    tip = official.fetch_partial_head(repo, with_ancestry=True)
    _, listing = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', tip, '--', PREFIX)
    pattern = re.compile(re.escape(PREFIX) + r'/([a-f0-9]{64})\.sealed\.json')
    return {match[1] for path in listing.splitlines() if (match := pattern.fullmatch(path))}


def _load_main_history(repo):
    _, shallow = archive._cmd(repo, 'rev-parse', '--is-shallow-repository')
    depth = ['--unshallow'] if shallow == 'true' else []
    archive._cmd(repo, 'fetch', *depth, '--filter=blob:none', '--no-tags', '--no-recurse-submodules', 'origin', 'main')


def reconcile_recent(repo, head, client, pem, *, now, nightly):
    candidates = _eligible_runs(client, now, nightly=nightly)
    known = _known_scopes(repo) if candidates else set()
    retained = []
    history_ready = False
    for _, run_id, source_head in candidates:
        for artifact, scope in score_artifacts(client, run_id, source_head):
            if scope in known:
                continue
            if not history_ready:
                _load_main_history(repo)
                history_ready = True
            packet = _verified_packet(repo, client, artifact, head, scope)
            if packet is not None:
                attempt = packet['run_attempt']
                native = client.json(f'/actions/runs/{run_id}/attempts/{attempt}')
                checked_source(native, run_id, attempt, source_head)
                retained.append(append_score(repo, packet, pem))
                known.add(scope)
    return dict(state='GORICAL_WEATHER_SCORE_RECONCILED', checked_runs=len(candidates), retained=retained)


def _backfill(repo, head, event_name, event, client, pem, run_id):
    _need(type(run_id) is str and re.fullmatch(r'[1-9][0-9]{0,16}', run_id), 'RUN_ID')
    inputs = event.get('inputs')
    _need(event_name == 'workflow_dispatch' and is_repository(event.get('repository'))
          and type(inputs) is dict and inputs.get(_INPUT) == run_id
          and not any(inputs.get(key) for key in ('day', 'comparison_from', 'comparison_to', 'weather_retain_run')),
          'BACKFILL_EVENT')
    source_head = client.json(f'/actions/runs/{run_id}').get('head_sha')
    packet = completed_score_packet(repo, client, run_id, None, source_head, head)
    attempt = packet['run_attempt']
    native = client.json(f'/actions/runs/{run_id}/attempts/{attempt}')
    checked_source(native, run_id, attempt, source_head)
    return dict(append_score(repo, packet, pem), state='GORICAL_WEATHER_SCORE_RETAINED', readback_from_git=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--backfill-run')
    mode.add_argument('--reconcile-recent', action='store_true')
    args = parser.parse_args(argv)
    try:
        client = GitHubEvidenceClient()
        repo, head, event_name, event = _runtime(args.repo)
        pem = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        _need(pem, 'OWNER_KEY')
        if args.reconcile_recent:
            now = datetime.now(UTC)
            nightly = (has_admitted_source(os.environ, now=now)
                       or (event_name == 'schedule' and event.get('schedule') == MATCHED_REVIEW_CRON))
            _need(nightly or (is_repository(event.get('repository')) and _check_recovery_notice(event_name, event)),
                  'RECONCILE_EVENT')
            saved = reconcile_recent(repo, head, client, pem, now=now, nightly=nightly)
        else:
            saved = _backfill(repo, head, event_name, event, client, pem, args.backfill_run)
    except (KeyError, TypeError, ValueError, OSError) as error:
        print(json.dumps(dict(state='GORICAL_WEATHER_SCORE_RETENTION_FAILED', error_type=type(error).__name__)),
              file=sys.stderr)
        return 1
    print(json.dumps(saved, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
