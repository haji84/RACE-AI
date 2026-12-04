"""Retain one native line-hold origin through the existing protected archive writer."""

import argparse
import json
import os
from pathlib import Path

from race_ai import keirin_nationwide_cipher_history as archive
from scripts.keirin_gorical_line_hold_shadow import WORKFLOW as SOURCE_WORKFLOW, trusted_run_event
from scripts.keirin_gorical_score import GENUINE_RUNTIME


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
    run = packet['workflow_run']
    repository = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
    required = dict(id=int(run_id), path=SOURCE_WORKFLOW, head_branch='main', head_sha=source_sha,
                    status='completed', conclusion='success', run_attempt=1)
    if (packet.get('action') != 'completed' or any(run.get(key) != value for key, value in required.items())
            or not trusted_run_event(run)
            or any(any(run[field].get(key) != value for key, value in repository.items())
                   for field in ('repository', 'head_repository'))):
        raise ValueError('GORICAL_LINE_HOLD_RETAIN_EVENT_BINDING')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--run', required=True)
    parser.add_argument('--source-sha', required=True)
    args = parser.parse_args()
    try:
        if (any(os.getenv(key) != value for key, value in GENUINE_RUNTIME.items())
                or not archive.COMMIT.fullmatch(args.source_sha) or not archive.RUN.fullmatch(args.run)):
            raise ValueError('GORICAL_LINE_HOLD_RETAIN_UNTRUSTED_RUNTIME')
        _verify_event(args.run, args.source_sha)
        code = os.getenv('GITHUB_SHA', '')
        if not archive.COMMIT.fullmatch(code) or archive._cmd(args.repo, 'rev-parse', '--verify', 'HEAD')[1] != code:
            raise ValueError('GORICAL_LINE_HOLD_RETAIN_CHECKOUT')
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
