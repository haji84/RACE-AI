"""Run the prospective joint finish score with the existing protected owner seal."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from race_ai import keirin_official_nationwide_records as records
from race_ai.gorical import final_lap_prospective as host, joint_finish_prospective_score as scoring, score_privacy
from race_ai.gorical.freeze import _git_pin
from research.chatgpt_dt_r1.policy import checked_sha, digest
from scripts.keirin_capture_official_form_history import _private_directory


_PUBLIC_FIELDS = {
    'schema', 'scope', 'state', 'day_jst', 'official_index_commit', 'observed_archive_commit', 'attestation_sha256',
    'selected_races', 'paired_races', 'held_races', 'operational_model_changed', 'evidence_sha256',
}


def _valid_public(report, selection, pin, archive_tip):
    if (type(report) is not dict or report.keys() != _PUBLIC_FIELDS or report['schema'] != scoring.SCHEMA
            or report['scope'] != scoring.SCOPE or report['day_jst'] != selection['day_jst']
            or report['official_index_commit'] != pin or report['observed_archive_commit'] != archive_tip
            or report['operational_model_changed'] is not False):
        return False
    checked_sha(report['attestation_sha256'])
    counts = [report[key] for key in ('selected_races', 'paired_races', 'held_races')]
    selected, paired, held = counts
    return (all(type(value) is int and value >= 0 for value in counts)
            and selected == len(selection['slots']) == paired + held
            and report['state'] == ('SCORED_RESEARCH_ONLY' if paired else 'HELD_NO_OFFICIAL_INTERVALS')
            and report['evidence_sha256'] == digest({key: value for key, value in report.items() if key != 'evidence_sha256'}))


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
        run = host.checked_run(args.source_run_id, args.attempt, args.expected_code)
        pin = _git_pin(args.result_index_sha)
        owner = os.environ.get('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        output = _private_directory(args.output)
        if not owner or len(selection['slots']) > host.MAX_JOINT_FINISH_CASES or any(output.iterdir()):
            raise ValueError('JOINT_FINISH_SCORE_ARGUMENTS')

        archive_tip = records.fetch_partial_head(args.repo, with_ancestry=True)
        at = datetime.now(timezone.utc)
        public, exact = scoring.score_prospective_joint_finish(args.repo, args.race_day, pin, args.source_run_id,
                                                               args.attempt, owner, at=at, archive_tip=archive_tip)
        if (not _valid_public(public, selection, pin, archive_tip) or exact['report'] != public
                or exact['source_study'] != dict(selection=selection, run=run)):
            raise ValueError('JOINT_FINISH_SCORE_PROVENANCE')
        binding = dict(report_ref=public['evidence_sha256'], scope=score_privacy.JOINT_FINISH_PROSPECTIVE_METRICS_SCOPE)
        raw = score_privacy.seal_score_metrics(args.repo, args.race_day, observed_at=at.isoformat(), metrics=exact, **binding)
        score_privacy.check_score_metrics(raw, args.race_day, **binding)
        host._write(output / 'joint-finish-interval-score.sealed.json', raw)
        public = dict(public, metrics_cipher_sha256=sha256(raw).hexdigest())
        host._write(output / 'score.json', host.json_bytes(public))
    except Exception:
        print('GORICAL_JOINT_FINISH_PROSPECTIVE_SCORE_HELD', file=sys.stderr)
        return 1
    print(json.dumps(public, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
