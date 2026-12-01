"""Score only independently retained GORICAL P1 originals after official results."""

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys

from race_ai import keirin_official_nationwide_records as official
from race_ai.keirin_nationwide_cipher_history import _cmd
from race_ai.gorical.replay import JST
from race_ai.gorical.settlement import run_settlement
from race_ai.gorical.shadow_archive import append_score_revision, verify_day_records
from research.chatgpt_dt_r1.policy import checked_day

WORKFLOW = '.github/workflows/keirin-gorical-score.yml'
OFFICIAL_NOTICE = 'keirin-official-sp-settled'
ACTIONS_BOT = 'github-actions[bot]'
ACTIONS_BOT_ID = 41898282
GENUINE_RUNTIME = {
    'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'haji84/RACE-AI', 'GITHUB_REPOSITORY_ID': '1416489937',
    'GITHUB_REF': 'refs/heads/main', 'GITHUB_REF_PROTECTED': 'true', 'GITHUB_JOB': 'official-score',
    'GITHUB_WORKFLOW_REF': f'haji84/RACE-AI/{WORKFLOW}@refs/heads/main',
}


def _verify_event():
    event = os.getenv('GITHUB_EVENT_NAME')
    if event in ('workflow_dispatch', 'workflow_run'):
        return
    if (event != 'repository_dispatch' or os.getenv('GITHUB_ACTOR') != ACTIONS_BOT
            or os.getenv('GITHUB_ACTOR_ID') != str(ACTIONS_BOT_ID)):
        raise ValueError('GORICAL_SCORE_UNTRUSTED_EVENT')
    # GitHub supplies this file and the runtime ref/actor separately. The
    # announcement wakes the read-only input verification for recent days.
    limit = 256 * 1024
    with Path(os.environ['GITHUB_EVENT_PATH']).open('rb') as event_file:
        raw = event_file.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('GORICAL_SCORE_EVENT_TOO_LARGE')
    notice = json.loads(raw)
    if not isinstance(notice, dict):
        raise ValueError('GORICAL_SCORE_UNTRUSTED_NOTICE')
    repository, sender = notice['repository'], notice['sender']
    if (notice['action'] != OFFICIAL_NOTICE or repository['id'] != int(GENUINE_RUNTIME['GITHUB_REPOSITORY_ID'])
            or repository['full_name'] != GENUINE_RUNTIME['GITHUB_REPOSITORY']
            or sender['id'] != ACTIONS_BOT_ID or sender['login'] != ACTIONS_BOT or sender['type'] != 'Bot'):
        raise ValueError('GORICAL_SCORE_UNTRUSTED_NOTICE')


def _read_days():
    today = datetime.now(timezone.utc).astimezone(JST).date()
    target = os.environ.get('GORICAL_SCORE_DAY', '')
    if target:
        day = checked_day(target)
        if os.environ['GITHUB_EVENT_NAME'] != 'workflow_dispatch' or day > today:
            raise ValueError('GORICAL_SCORE_DAY_NOT_AUTHORIZED')
        return (day.isoformat(),)
    return ((today - timedelta(days=1)).isoformat(), today.isoformat())


def _has_official_revision(counts):
    return counts['verified_originals'] > 0 and counts['result_revisions_in_index'] > 0


def main():
    try:
        if any(os.getenv(key) != value for key, value in GENUINE_RUNTIME.items()):
            raise ValueError('GORICAL_SCORE_UNTRUSTED_RUNTIME')
        _verify_event()
        days = _read_days()
        code_sha = os.getenv('GITHUB_SHA', '')
        repo = Path(os.environ['GITHUB_WORKSPACE']).resolve()
        if not re.fullmatch(r'[a-f0-9]{40}', code_sha) or _cmd(repo, 'rev-parse', '--verify', 'HEAD')[1] != code_sha:
            raise ValueError('GORICAL_SCORE_CHECKOUT_MISMATCH')
        private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        if not private:
            raise ValueError('GORICAL_SCORE_OWNER_KEY_REQUIRED')
        index = official.fetch_partial_head(repo, with_ancestry=True)
        for day in days:
            holds = Counter()
            eligible = verify_day_records(repo, index, day, holds=holds)
            report = run_settlement(repo, day, index, private, eligible)
            saved = (append_score_revision(repo, day, report, official_index_commit=index, code_commit=code_sha)
                     if _has_official_revision(report['counts']) else dict(written=False, revision=None))
            print(json.dumps(dict(report=report, origin_holds=dict(holds), saved=saved, code_sha=code_sha, official_index_commit=index),
                             sort_keys=True, allow_nan=False), flush=True)
    except (OSError, TypeError, KeyError, ValueError) as error:
        print(json.dumps(dict(state='GORICAL_SCORE_HELD', error_type=type(error).__name__)), file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
