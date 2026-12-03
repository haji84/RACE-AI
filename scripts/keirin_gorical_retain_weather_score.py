"""Retain one authenticated GORICAL humidity score in the existing owner archive."""

import argparse
import json
import os
from pathlib import Path
import re
import sys

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai.gorical.pace_archive import _is_actions_bot, is_repository
from race_ai.gorical.weather_capture import MAX_EVENT
from race_ai.gorical.weather_trial_receipts import _WORKFLOW, completed_score_packet
from race_ai.gorical.weather_trial_score_archive import append_score
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_github_origin_evidence import _json_report
from scripts.keirin_gorical_retain_pace import RUNTIME


_OFFICIAL_NOTICES = {'keirin-official-sp-result-ready', 'keirin-official-sp-settled'}
_WORKFLOW_ID = 437415448
_INPUT = 'weather_score_retain_run'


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
    _need((event == 'workflow_run' and title == 'GORICAL protected official results')
          or (event == 'repository_dispatch' and title in _OFFICIAL_NOTICES and _is_actions_bot(run.get('actor'))),
          'SOURCE_TRIGGER')


def _runtime(args, client):
    _need(all(os.environ.get(name) == value for name, value in RUNTIME.items()), 'RUNTIME')
    repo, head = args.repo.resolve(), os.environ.get('GITHUB_SHA', '')
    _need(repo == Path(os.environ['GITHUB_WORKSPACE']).resolve() and archive.COMMIT.fullmatch(head)
          and archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1] == head, 'CHECKOUT')
    with Path(os.environ['GITHUB_EVENT_PATH']).open('rb') as source:
        payload = source.read(MAX_EVENT + 1)
    _need(0 < len(payload) <= MAX_EVENT, 'EVENT_SIZE')
    event = _json_report(payload)
    _need(type(event) is dict and is_repository(event.get('repository')), 'EVENT_REPOSITORY')
    event_name = os.environ['GITHUB_EVENT_NAME']
    run_id = args.backfill_run if args.backfill_run is not None else args.upstream_run
    _need(type(run_id) is str and re.fullmatch(r'[1-9][0-9]{0,16}', run_id), 'RUN_ID')
    if args.backfill_run is not None:
        inputs = event.get('inputs')
        _need(event_name == 'workflow_dispatch' and type(inputs) is dict and inputs.get(_INPUT) == run_id
              and not any(inputs.get(key) for key in ('day', 'comparison_from', 'comparison_to', 'weather_retain_run')),
              'BACKFILL_EVENT')
        source_head = client.json(f'/actions/runs/{run_id}').get('head_sha')
        attempt = None
    else:
        _need(event_name == 'workflow_run' and event.get('action') == 'completed'
              and re.fullmatch(r'[1-9][0-9]{0,5}', args.upstream_attempt), 'EVENT')
        source_head, attempt = args.upstream_sha, int(args.upstream_attempt)
        checked_source(event.get('workflow_run'), run_id, attempt, source_head)
    _need(type(source_head) is str and archive.COMMIT.fullmatch(source_head)
          and (attempt is None or 1 <= attempt <= 999_999), 'SOURCE_ARGUMENTS')
    ancestry, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                               source_head, head, okay=True)
    _need(ancestry == 0, 'MAIN_LINEAGE')
    return repo, run_id, attempt, source_head, head


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--upstream-run')
    parser.add_argument('--upstream-attempt')
    parser.add_argument('--upstream-sha')
    parser.add_argument('--backfill-run')
    args = parser.parse_args(argv)
    try:
        upstream = (args.upstream_run, args.upstream_attempt, args.upstream_sha)
        _need((args.backfill_run is None and all(upstream))
              or (args.backfill_run is not None and not any(upstream)), 'MODE')
        client = GitHubEvidenceClient()
        repo, run_id, attempt, source_head, head = _runtime(args, client)
        pem = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        _need(pem, 'OWNER_KEY')
        packet = completed_score_packet(repo, client, run_id, attempt, source_head, head)
        owning_attempt = packet['run_attempt']
        native = client.json(f'/actions/runs/{run_id}/attempts/{owning_attempt}')
        checked_source(native, run_id, owning_attempt, source_head)
        saved = append_score(repo, packet, pem)
    except (KeyError, TypeError, ValueError, OSError) as error:
        print(json.dumps(dict(state='GORICAL_WEATHER_SCORE_RETENTION_FAILED', error_type=type(error).__name__)),
              file=sys.stderr)
        return 1
    print(json.dumps(dict(saved, state='GORICAL_WEATHER_SCORE_RETAINED', readback_from_git=True),
                     sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
