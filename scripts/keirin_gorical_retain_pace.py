"""Retain aggregate pace evidence from a verified GitHub Actions completion."""
import argparse
import json
import os
from pathlib import Path
import sys

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai.gorical.pace_archive import append_pace_evidence, checked_signal, is_repository, read_pace_evidence
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_github_origin_evidence import _json_report


RUNTIME = {
    'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'haji84/RACE-AI', 'GITHUB_REPOSITORY_ID': '1416489937',
    'GITHUB_REF': 'refs/heads/main', 'GITHUB_REF_PROTECTED': 'true', 'GITHUB_JOB': 'official-score',
    'GITHUB_WORKFLOW_REF': 'haji84/RACE-AI/.github/workflows/keirin-gorical-score.yml@refs/heads/main',
    'GITHUB_EVENT_NAME': 'workflow_run',
}


def _runtime(args):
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
    if type(event) is not dict or event.get('action') != 'completed' or not is_repository(event.get('repository')):
        raise ValueError('GORICAL_PACE_RETENTION_EVENT')
    checked_signal(event.get('workflow_run'), args.upstream_run, args.upstream_attempt, args.upstream_sha)
    return repo


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True)
    for key in ('run', 'attempt', 'sha'):
        parser.add_argument('--upstream-' + key, required=True)
    args = parser.parse_args(argv)
    try:
        repo = _runtime(args)
        summary = dict(upstream_run_id=args.upstream_run, upstream_attempt=int(args.upstream_attempt))
        retained = read_pace_evidence(GitHubEvidenceClient(), args.upstream_run, args.upstream_attempt, args.upstream_sha)
        if retained is None:
            summary.update(state='HELD_PACE_EVIDENCE_UNAVAILABLE', written=False)
        else:
            report = retained['report']
            summary.update(state=report['state'], kind=report['kind'], counts=report['counts'],
                           report_evidence_sha256=report['report_evidence_sha256'],
                           **append_pace_evidence(repo, retained))
        print(json.dumps(summary, sort_keys=True, allow_nan=False), flush=True)
        return 0
    except (ValueError, TypeError, KeyError, IndexError, OSError, OverflowError):
        print('GORICAL_PACE_RETENTION_FAILED', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
