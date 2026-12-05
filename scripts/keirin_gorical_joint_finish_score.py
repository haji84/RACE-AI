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
    parser.add_argument('--race-day')
    parser.add_argument('--origin-sha')
    parser.add_argument('--slots')
    parser.add_argument('--source-run-id')
    parser.add_argument('--attempt', type=int, default=1)
    parser.add_argument('--expected-code')
    parser.add_argument('--result-index-sha')
    parser.add_argument('--official-request', help='Fixed request from the protected official scorer')
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args(argv)
    manual = (args.race_day, args.origin_sha, args.slots, args.source_run_id, args.expected_code, args.result_index_sha)
    if args.official_request is None and not all(manual):
        parser.error('manual scoring requires the exact source run, cohort and official index')
    if args.official_request is not None and (any(value is not None for value in manual) or args.attempt != 1):
        parser.error('the protected official request supplies the entire score scope')

    try:
        automatic = args.official_request is not None
        if automatic:
            from race_ai.gorical import joint_finish_auto as auto

            executing_run = auto.trusted_score_run(args.repo, os.environ)
            request = json.loads(args.official_request)
            selection, run = auto.registered_source()
            pin = _git_pin(request['index_commit'])
        else:
            host.trusted_run(args.repo, 'produce', os.environ)
            selection = host.checked_selection(args.race_day, args.origin_sha, args.slots)
            run = host.checked_run(args.source_run_id, args.attempt, args.expected_code)
            pin = _git_pin(args.result_index_sha)
        day = selection['day_jst']
        owner = os.environ.get('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        output = _private_directory(args.output)
        if not owner or len(selection['slots']) > host.MAX_JOINT_FINISH_CASES or any(output.iterdir()):
            raise ValueError('JOINT_FINISH_SCORE_ARGUMENTS')

        archive_tip = records.fetch_partial_head(args.repo, with_ancestry=True)
        now = datetime.now(timezone.utc)
        at = now
        if automatic:
            from race_ai.gorical.joint_finish_score_receipts import find_retained_joint_finish_score
            from race_ai.keirin_github_evidence_client import GitHubEvidenceClient

            at = auto.checked_request(args.repo, request, archive_tip=archive_tip, now=now)
            retained = find_retained_joint_finish_score(
                GitHubEvidenceClient(), day=day, result_set_sha256=request['result_set_sha256'],
                attestation_sha256=auto.ATTESTATION, required_count=len(selection['slots']), owner_private_pem=owner)
            if retained is not None and auto.archive_ancestor(args.repo, retained['archive_commit'], archive_tip):
                prior = auto.plan_joint_finish_score(args.repo, retained['archive_commit'], at=now)
                if prior is not None and prior['result_set_sha256'] == request['result_set_sha256']:
                    print(json.dumps(dict(state='REUSED_REGISTERED_JOINT_FINISH_SCORE', **retained), sort_keys=True))
                    return 0

        public, exact = scoring.score_prospective_joint_finish(args.repo, day, pin, run['run_id'], run['attempt'],
                                                               owner, at=at, archive_tip=archive_tip)
        if (not _valid_public(public, selection, pin, archive_tip) or exact['report'] != public
                or exact['source_study'] != dict(selection=selection, run=run)
                or (automatic and public['attestation_sha256'] != auto.ATTESTATION)):
            raise ValueError('JOINT_FINISH_SCORE_PROVENANCE')
        if automatic:
            exact = dict(exact, automatic_result_set_sha256=request['result_set_sha256'])
        binding = dict(report_ref=public['evidence_sha256'], scope=score_privacy.JOINT_FINISH_PROSPECTIVE_METRICS_SCOPE)
        raw = score_privacy.seal_score_metrics(args.repo, day, observed_at=now.isoformat(), metrics=exact, **binding)
        score_privacy.check_score_metrics(raw, day, **binding)
        if automatic:
            if score_privacy.open_score_metrics(raw, owner, day, **binding) != exact:
                raise ValueError('JOINT_FINISH_SCORE_PRIVATE_READBACK')
            public = dict(public, result_set_sha256=request['result_set_sha256'], code_sha=executing_run['code_sha'],
                          run_id=executing_run['run_id'], run_attempt=str(executing_run['attempt']))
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
