"""Wake GORICAL's scheduled reconciliation on an authenticated overnight notice."""

from datetime import datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import sys

from race_ai.gorical.origin import checked_official_source_notice, verify_official_source_ready
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, clock

WORKFLOW = '.github/workflows/keirin-gorical-score.yml'
SCORE_RUNTIME = {
    'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'haji84/RACE-AI', 'GITHUB_REPOSITORY_ID': '1416489937',
    'GITHUB_REF': 'refs/heads/main', 'GITHUB_REF_PROTECTED': 'true',
    'GITHUB_WORKFLOW_REF': f'haji84/RACE-AI/{WORKFLOW}@refs/heads/main',
}
NIGHTLY_SOURCE = 'GORICAL_NIGHTLY_SOURCE_ADMITTED_AT'
MAX_QUEUE_AGE = timedelta(hours=2)


def in_recovery_window(at):
    return time(0, 19) <= at.astimezone(RACE_TIMEZONE).time() < time(2)


def admit_source(client, env, *, now):
    if env.get('GITHUB_EVENT_NAME') != 'repository_dispatch':
        raise ValueError('GORICAL_NIGHTLY_SOURCE_EVENT')
    if env.get('GITHUB_RUN_ATTEMPT') != '1' or not in_recovery_window(now):
        return None
    return now, verify_official_source_ready(client, env, now=now)


def has_admitted_source(env, *, now):
    if not (stamp := env.get(NIGHTLY_SOURCE)):
        return False
    admitted = clock(stamp)
    # A job starting after 02:00 can use a fresh, in-window admission.
    if (env.get('GITHUB_EVENT_NAME') != 'repository_dispatch' or env.get('GITHUB_RUN_ATTEMPT') != '1'
            or not in_recovery_window(admitted) or not timedelta() <= now - admitted <= MAX_QUEUE_AGE):
        raise ValueError('GORICAL_NIGHTLY_SOURCE_UNTRUSTED_ADMISSION')
    checked_official_source_notice(env, now=now)
    return True


def main():
    try:
        runtime = SCORE_RUNTIME | {'GITHUB_JOB': 'signal', 'GITHUB_SERVER_URL': 'https://github.com',
                                   'RUNNER_ENVIRONMENT': 'github-hosted'}
        if not all(os.getenv(key) == value for key, value in runtime.items()) or not os.getenv('GITHUB_TOKEN'):
            raise ValueError('GORICAL_NIGHTLY_SOURCE_RUNTIME')
        result = admit_source(GitHubEvidenceClient(), os.environ, now=datetime.now(timezone.utc))
        if result is None:
            print('GORICAL_NIGHTLY_SOURCE_NOT_DUE')
            return 0
        admitted, proof = result
        with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
            print('ready=true', file=output)
            print(f'nightly_source={admitted.isoformat()}', file=output)
        print(json.dumps(dict(state='GORICAL_NIGHTLY_SOURCE_ADMITTED', admitted_at=admitted.isoformat(),
                              source=proof), sort_keys=True))
    except (KeyError, OSError, TypeError, ValueError) as error:
        print(f'GORICAL_NIGHTLY_SOURCE_HELD {type(error).__name__}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
