"""Run the authenticated editorial plan in an isolated protected runner job."""

from argparse import ArgumentParser
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re

from race_ai.gorical.editorial_winner_archive import MAX_DAYS, WORKFLOW, reconcile_editorial_results
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day
from scripts.keirin_gorical import _require_protected_replay


JOB = 'editorial-winner-reconciliation'
ERROR = 'GORICAL_EDITORIAL_RECONCILIATION'
EVENTS = ('repository_dispatch', 'workflow_run', 'schedule', 'workflow_dispatch')


def checked_plan(raw, *, now):
    if type(raw) is not str or not 0 < len(raw) <= 512:
        raise ValueError(f'{ERROR}_PLAN')
    plan = json.loads(raw)
    if (type(plan) is not dict or plan.keys() != {'official_index_commit', 'days'}
            or type(plan['official_index_commit']) is not str
            or not re.fullmatch(r'[a-f0-9]{40}', plan['official_index_commit'])
            or type(plan['days']) is not list or not 0 < len(plan['days']) <= MAX_DAYS):
        raise ValueError(f'{ERROR}_PLAN')
    days = [checked_day(day) for day in plan['days']]
    if len(days) != len(set(days)) or max(days) > now.astimezone(RACE_TIMEZONE).date():
        raise ValueError(f'{ERROR}_DAYS')
    return plan


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    args = parser.parse_args(argv)
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        _require_protected_replay(args.repo, JOB, WORKFLOW, ERROR, events=EVENTS)
        if (os.getenv('RUNNER_ENVIRONMENT') != 'github-hosted'
                or args.repo.resolve() != Path(os.environ['GITHUB_WORKSPACE']).resolve()):
            raise ValueError(f'{ERROR}_RUNNER')
        at = datetime.now(timezone.utc)
        plan = checked_plan(os.getenv('GORICAL_EDITORIAL_RESULT_PLAN'), now=at)
        report = reconcile_editorial_results(args.repo, plan['official_index_commit'], plan['days'],
                                             lambda: private, now=at)
        print(json.dumps(dict(editorial_winner_reconciliation=report), sort_keys=True, allow_nan=False))
        return 0
    except (AttributeError, OSError, KeyError, TypeError, ValueError) as error:
        reason = str(error)
        safe = reason if re.fullmatch(r'GORICAL_[A-Z0-9_]{1,120}', reason) else type(error).__name__
        print(json.dumps(dict(state=f'{ERROR}_HELD', error=safe)))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
