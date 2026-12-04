"""Score witnessed prospective line-hold forecasts from fixed protected archive pins."""

import argparse
import json
import os
from pathlib import Path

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--day', required=True)
    parser.add_argument('--archive-commit', required=True)
    parser.add_argument('--origin-run-id', required=True)
    parser.add_argument('--result-commit', required=True)
    parser.add_argument('--sealed-metrics', required=True, type=Path)
    args = parser.parse_args()
    try:
        _require_line_hold_runtime(args.repo, 'official-line-hold-prospective-outcomes')
        private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        if not private:
            raise ValueError('GORICAL_LINE_HOLD_OWNER_KEY_REQUIRED')
        from race_ai.gorical.line_hold_outcomes import evaluate_prospective

        report, details = evaluate_prospective(args.repo, args.day, archive_commit=args.archive_commit,
                                               origin_run_id=args.origin_run_id, result_commit=args.result_commit,
                                               private_pem=private)
        if type(report) is not dict or report.keys() != _PUBLIC_FIELDS:
            raise ValueError('GORICAL_LINE_HOLD_PROSPECTIVE_PUBLIC_REPORT')
        report = _seal_metrics_report(args, report, details, OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE)
        print(json.dumps(report, sort_keys=True, allow_nan=False))
        return 0
    except (ArithmeticError, KeyError, OSError, TypeError, ValueError) as error:
        label = str(error) if type(error) is ValueError and str(error).startswith('GORICAL_LINE_HOLD_') else (
            type(error).__name__)
        print(json.dumps(dict(state='GORICAL_PROSPECTIVE_LINE_HOLD_OUTCOMES_HELD', error=label)))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
