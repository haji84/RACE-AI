"""Score one independently read-back MATCHUP trial on a protected runner."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from race_ai import keirin_official_nationwide_records as records
from race_ai.gorical import final_lap_prospective as host, matchup_prospective as study
from race_ai.gorical import matchup_prospective_score as scoring, score_privacy
from race_ai.gorical.freeze import _git_pin
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.policy import checked_sha, digest
from scripts.keirin_capture_official_form_history import _private_directory


_PUBLIC_FIELDS = {
    'schema', 'scope', 'state', 'day_jst', 'official_index_commit', 'attestation_sha256', 'trial_sha256',
    'paired_races', 'paired_final_back_races', 'result_revision_sha256', 'operational_model_changed', 'hold',
    'evidence_sha256', 'observed_archive_commit',
}
_HOLDS = {
    'official_result_archive_or_admission_held', 'official_original_mismatch', 'official_result_unavailable',
    'official_revision_mismatch', 'normal_official_result_unavailable', 'official_result_clock_pending',
    'official_result_revision_superseded',
    'source_archive_lineage', 'official_result_field_mismatch', 'forecast_distribution_held',
}


def _valid_public(report, day, pin, archive_tip):
    if (type(report) is not dict or report.keys() != _PUBLIC_FIELDS or report['schema'] != scoring.SCHEMA
            or report['scope'] != study.SCOPE or report['day_jst'] != day or report['official_index_commit'] != pin
            or report['observed_archive_commit'] != archive_tip or report['operational_model_changed'] is not False):
        return False
    for name in ('attestation_sha256', 'trial_sha256', 'evidence_sha256'):
        checked_sha(report[name])
    if report['evidence_sha256'] != digest({key: value for key, value in report.items() if key != 'evidence_sha256'}):
        return False
    paired, back, revision, reason = (report[key] for key in (
        'paired_races', 'paired_final_back_races', 'result_revision_sha256', 'hold'))
    if type(paired) is not int or type(back) is not int or not 0 <= back <= paired <= 1:
        return False
    if report['state'] == 'SCORED_RESEARCH_ONLY':
        return paired == 1 and bool(checked_sha(revision)) and reason is None
    return (report['state'] == 'HELD' and paired == 0 and revision is None
            and type(reason) is str and reason in _HOLDS)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--race-day', required=True)
    parser.add_argument('--origin-sha', required=True)
    parser.add_argument('--slots', required=True)
    parser.add_argument('--source-run-id', required=True)
    parser.add_argument('--attempt', type=int, default=1)
    parser.add_argument('--expected-code', required=True)
    parser.add_argument('--result-index-sha', required=True)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args(argv)

    try:
        host.trusted_run(args.repo, 'produce', os.environ)
        selection = host.checked_selection(args.race_day, args.origin_sha, args.slots)
        if len(selection['slots']) > 4:
            raise ValueError('MATCHUP_BATCH_SIZE')
        run = host.checked_run(args.source_run_id, args.attempt, args.expected_code)
        pin = _git_pin(args.result_index_sha)
        owner = os.environ.get('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        if not owner:
            raise ValueError('OWNER_KEY_REQUIRED')
        out = _private_directory(args.output)
        if any(out.iterdir()):
            raise ValueError('OUTPUT_NOT_EMPTY')

        packets = GitHubEvidenceClient().read_run_bundle(
            run['run_id'], policy=study.attempt_policy(run['attempt']), attempt=run['attempt'])
        archive_tip = records.fetch_partial_head(args.repo, with_ancestry=True)
        at = datetime.now(timezone.utc)
        public, exact = scoring.score_prospective_matchup(args.repo, selection, run, packets, pin, owner,
                                                          at=at, archive_tip=archive_tip)
        if not _valid_public(public, args.race_day, pin, archive_tip):
            raise ValueError('PUBLIC_REPORT_INVALID')
        if public['state'] == 'SCORED_RESEARCH_ONLY':
            scope = score_privacy.MATCHUP_PROSPECTIVE_METRICS_SCOPE
            binding = dict(report_ref=public['evidence_sha256'], scope=scope)
            raw = score_privacy.seal_score_metrics(args.repo, args.race_day, observed_at=at.isoformat(),
                                                   metrics=exact, **binding)
            score_privacy.check_score_metrics(raw, args.race_day, **binding)
            host._write(out / 'matchup-score.sealed.json', raw)
            public = dict(public, metrics_cipher_sha256=sha256(raw).hexdigest())
        host._write(out / 'score.json', host.json_bytes(public))
    except Exception:
        # Archive readers and the owner codec may include private context in exceptions.
        print('GORICAL_MATCHUP_SCORE_HELD', file=sys.stderr)
        return 1
    print(json.dumps(public, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
