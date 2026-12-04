"""Score witnessed prospective line-hold forecasts from fixed protected archive pins."""

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace

from race_ai.gorical.score_privacy import OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE
from scripts.keirin_gorical import _require_line_hold_runtime, _seal_metrics_report


_PUBLIC_FIELDS = frozenset((
    'schema', 'scope', 'day_jst', 'archive_commit', 'origin_run_id', 'origin_code_sha',
    'origin_evidence_sha256', 'origin_proof_sha256', 'producer_evidence_sha256', 'forecast_cipher_sha256',
    'verified_slot_set_sha256', 'readback_completed_at', 'result_commit', 'result_sha256', 'roster_sha256',
    'cutoff_policy', 'evaluated_at', 'result_checked_at', 'distinct_cutoff_scored', 'public_cutoff_margin_held',
    'prepared_forecasts', 'cohort_forecasts', 'unverified_forecasts_held', 'scored_races', 'result_states',
    'prospective_forecasts', 'official_originals', 'provider_source_requests', 'state_writes',
))


def _score(args, private):
    from race_ai.gorical.line_hold_outcomes import evaluate_prospective

    report, details = evaluate_prospective(args.repo, args.day, archive_commit=args.archive_commit,
                                           origin_run_id=args.origin_run_id, result_commit=args.result_commit,
                                           private_pem=private)
    if (type(report) is not dict or report.keys() != _PUBLIC_FIELDS
            or (report['day_jst'], report['archive_commit'], report['origin_run_id'], report['result_commit'])
            != (args.day, args.archive_commit, args.origin_run_id, args.result_commit)):
        raise ValueError('GORICAL_LINE_HOLD_PROSPECTIVE_PUBLIC_REPORT')
    return _seal_metrics_report(args, report, details, OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE)


def _owner_key():
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    if not private:
        raise ValueError('GORICAL_LINE_HOLD_OWNER_KEY_REQUIRED')
    return private


def _score_plan(args):
    from research.chatgpt_dt_r1.policy import clock
    from scripts.keirin_gorical_line_hold_result_plan import auto_runtime, checked_plan

    repo, code, event = auto_runtime(args.repo)
    run = event['workflow_run']
    with args.plan.open('rb') as file:
        raw = file.read(16_385)
    if len(raw) > 16_384:
        raise ValueError('GORICAL_LINE_HOLD_AUTO_PLAN_SIZE')
    plan = checked_plan(json.loads(raw), checkout=code, site_run_id=run['id'])
    if not clock(run['created_at']) <= clock(plan['published_at']) <= clock(run['updated_at']):
        raise ValueError('GORICAL_LINE_HOLD_AUTO_PLAN_CLOCK')
    private = _owner_key()
    for origin in plan['origin_runs']:
        directory = args.output_directory / origin
        directory.mkdir(mode=0o700)
        bound = SimpleNamespace(repo=repo, day=plan['day_jst'], archive_commit=plan['archive_commit'],
                                origin_run_id=origin, result_commit=plan['result_commit'],
                                sealed_metrics=directory / 'metrics.sealed.json')
        report = _score(bound, private)
        body = json.dumps(report, sort_keys=True, allow_nan=False)
        with (directory / 'summary.json').open('x', encoding='utf-8') as summary:
            print(body, file=summary)
        print(body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--day')
    parser.add_argument('--archive-commit')
    parser.add_argument('--origin-run-id')
    parser.add_argument('--result-commit')
    parser.add_argument('--sealed-metrics', type=Path)
    parser.add_argument('--plan', type=Path)
    parser.add_argument('--output-directory', type=Path)
    args = parser.parse_args()
    try:
        manual = (args.day, args.archive_commit, args.origin_run_id, args.result_commit, args.sealed_metrics)
        automatic = (args.plan, args.output_directory)
        if all(automatic) and not any(manual):
            _score_plan(args)
        elif all(manual) and not any(automatic):
            _require_line_hold_runtime(args.repo, 'official-line-hold-prospective-outcomes')
            print(json.dumps(_score(args, _owner_key()), sort_keys=True, allow_nan=False))
        else:
            raise ValueError('GORICAL_LINE_HOLD_PROSPECTIVE_ARGUMENT_SCOPE')
        return 0
    except (ArithmeticError, KeyError, OSError, TypeError, ValueError) as error:
        label = str(error) if type(error) is ValueError and str(error).startswith('GORICAL_LINE_HOLD_') else (
            type(error).__name__)
        print(json.dumps(dict(state='GORICAL_PROSPECTIVE_LINE_HOLD_OUTCOMES_HELD', error=label)))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
