"""Preserve an independently verified weather run in the official encrypted Git archive."""

import argparse
import json
import os
from pathlib import Path
import sys

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai.gorical import weather_archive, weather_capture as weather
from race_ai.gorical.pace_archive import is_repository
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_github_origin_evidence import _json_report
from scripts.keirin_gorical_retain_pace import RUNTIME


def _need(condition, reason):
    if not condition:
        raise ValueError('GORICAL_WEATHER_RETENTION_' + reason)


def checked_source(event, run_id, attempt, head):
    _need(type(run_id) is str and archive.RUN.fullmatch(run_id)
          and attempt == '1' and type(head) is str and archive.COMMIT.fullmatch(head), 'ARGUMENTS')
    _need(type(event) is dict and event.get('action') == 'completed'
          and is_repository(event.get('repository')), 'EVENT')
    upstream = event.get('workflow_run')
    _need(type(upstream) is dict and type(upstream.get('id')) is int and upstream['id'] == int(run_id)
          and type(upstream.get('run_attempt')) is int and upstream['run_attempt'] == 1
          and upstream.get('head_sha') == head and upstream.get('path') == weather.WORKFLOW
          and upstream.get('event') in weather.POLICY.allowed_events
          and upstream.get('head_branch') == 'main' and upstream.get('status') == 'completed'
          and upstream.get('conclusion') in weather_archive.SOURCE_CONCLUSIONS
          and all(is_repository(upstream.get(field)) for field in ('repository', 'head_repository')), 'SOURCE')


def _runtime(args):
    _need(all(os.environ.get(key) == value for key, value in RUNTIME.items())
          and os.environ.get('GITHUB_EVENT_NAME') == 'workflow_run', 'RUNTIME')
    repo, head = args.repo.resolve(), os.environ.get('GITHUB_SHA', '')
    _need(repo == Path(os.environ['GITHUB_WORKSPACE']).resolve() and archive.COMMIT.fullmatch(head)
          and archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1] == head, 'CHECKOUT')
    with Path(os.environ['GITHUB_EVENT_PATH']).open('rb') as source:
        event = source.read(weather.MAX_EVENT + 1)
    _need(0 < len(event) <= weather.MAX_EVENT, 'EVENT_SIZE')
    checked_source(_json_report(event), args.upstream_run, args.upstream_attempt, args.upstream_sha)
    ancestry, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                               args.upstream_sha, head, okay=True)
    _need(ancestry == 0, 'MAIN_LINEAGE')
    return repo


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--upstream-run', required=True)
    parser.add_argument('--upstream-attempt', required=True)
    parser.add_argument('--upstream-sha', required=True)
    args = parser.parse_args(argv)
    try:
        repo = _runtime(args)
        private_pem = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        _need(private_pem, 'OWNER_KEY')
        client = GitHubEvidenceClient()
        packets = client.read_run_bundle(args.upstream_run, policy=weather.POLICY, attempt=1)
        parent = weather_archive.parent_evidence(client, packets)
        saved = weather_archive.append_observation(repo, args.upstream_run, args.upstream_sha,
                                                    packets, parent, private_pem)
    except (ValueError, TypeError, KeyError, OSError) as error:
        print(json.dumps(dict(state='GORICAL_WEATHER_RETENTION_FAILED', error_type=type(error).__name__)),
              file=sys.stderr)
        return 1
    print(json.dumps(dict(saved, state='GORICAL_WEATHER_RETAINED', readback_from_git=True),
                     sort_keys=True, allow_nan=False), flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
