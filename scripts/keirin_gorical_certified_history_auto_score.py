"""Automatically score a registered older-history forecast after official results arrive."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai.gorical import certified_history_auto as auto
from race_ai.gorical.certified_history_attestation import verify_completed_capture
from race_ai.gorical.certified_history_future import _now
from race_ai.gorical.certified_history_outcomes import score_captured_history
from race_ai.gorical.score_privacy import CERTIFIED_HISTORY_OUTCOMES_SCOPE, open_score_metrics, seal_score_metrics
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.policy import clock, digest
from scripts.keirin_capture_official_form_history import _private_directory
from scripts.keirin_gorical import _require_protected_replay


def _run(repo, request, output, private, client, *, code, run_id, enrollment=auto.LEGACY_CAPTURE):
    tip = records.fetch_partial_head(repo, with_ancestry=True)
    current = auto.checked_history_request(repo, request, archive_tip=tip, now=_now(), enrollment=enrollment)
    retained = auto.find_retained_history_score(client, current, private, enrollment=enrollment)
    if retained is not None and auto.archive_ancestor(repo, retained['retained_result_archive_commit'], tip):
        return dict(state='REUSED_REGISTERED_OLDER_HISTORY_SCORE', result_set_sha256=current['result_set_sha256'],
                    **retained)
    proof, capture, sealed = verify_completed_capture(repo, client, enrollment.run_id, enrollment.code_sha,
                                                      target_commit=enrollment.target_archive)
    dated = enrollment.dated_bindings()
    if (capture['evidence_sha256'] != enrollment.capture_evidence
            or (not dated and capture['counts']['source_held'] != 0)
            or (dated and proof['evidence_sha256'] != enrollment.attestation_sha256)):
        raise ValueError('GORICAL_AUTO_HISTORY_CAPTURE_MISMATCH')
    outcomes = score_captured_history(repo, tip, private, proof, capture, sealed, as_of=clock(current['as_of']))
    counts = outcomes['counts']
    if (outcomes['capture_evidence_sha256'] != enrollment.capture_evidence
            or outcomes['result_archive_commit'] != tip or counts['scored'] > current['ready_races']
            or any(outcomes.get(key) != value for key, value in dated.items())):
        raise ValueError('GORICAL_AUTO_HISTORY_OUTCOME_BINDING')
    public = dict(schema=auto.SCHEMA, day=enrollment.day, capture_evidence_sha256=enrollment.capture_evidence,
                  result_set_sha256=current['result_set_sha256'], result_archive_commit=tip, run_id=run_id, code_sha=code,
                  outcomes_sha256=outcomes['evidence_sha256'], state=outcomes['state'], counts=counts, **dated)
    if dated:
        publish = counts['scored'] >= auto.DATED_MINIMUM_MATCHES
        if (outcomes['paired_metrics_published'] is not publish
                or (not publish and (outcomes['metrics'] or 'paired_hit1' in outcomes))):
            raise ValueError('GORICAL_AUTO_HISTORY_SMALL_SAMPLE')
        public.update(paired_metrics_published=publish, eligible_for_promotion=False)
        if publish:
            public.update(metrics=outcomes['metrics'], paired_hit1=outcomes['paired_hit1'])
    elif counts['scored'] == counts['captured']:
        public['metrics'] = outcomes['metrics']
    evidence = digest(public)
    binding = dict(report_ref=evidence, scope=CERTIFIED_HISTORY_OUTCOMES_SCOPE)
    wire = seal_score_metrics(repo, enrollment.day, observed_at=_now().isoformat(), metrics=outcomes, **binding)
    if open_score_metrics(wire, private, enrollment.day, **binding) != outcomes:
        raise ValueError('GORICAL_AUTO_HISTORY_READBACK')
    with (output / auto.METRICS).open('xb') as destination:
        destination.write(wire)
    receipt = dict(public, evidence_sha256=evidence, metrics_cipher_sha256=sha256(wire).hexdigest())
    with (output / auto.RECEIPT).open('x', encoding='utf-8') as destination:
        print(json.dumps(receipt, sort_keys=True, allow_nan=False), file=destination)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--official-request', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--dated-venue', action='store_true')
    args = parser.parse_args(argv)
    try:
        job = auto.DATED_JOB if args.dated_venue else auto.JOB
        _require_protected_replay(args.repo, job, auto.WORKFLOW, 'GORICAL_AUTO_HISTORY', events=auto.EVENTS)
        enrollment = auto.read_dated_capture_pin(args.repo) if args.dated_venue else auto.LEGACY_CAPTURE
        if enrollment is None:
            raise ValueError('GORICAL_AUTO_DATED_CAPTURE_PIN_MISSING')
        run_id = os.getenv('GITHUB_RUN_ID', '')
        private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        if not private or os.getenv('GITHUB_RUN_ATTEMPT') != '1' or not archive.RUN.fullmatch(run_id):
            raise ValueError('GORICAL_AUTO_HISTORY_ARGUMENTS')
        output = _private_directory(args.output)
        if any(output.iterdir()):
            raise ValueError('GORICAL_AUTO_HISTORY_OUTPUT_EXISTS')
        report = _run(args.repo, json.loads(args.official_request), output, private, GitHubEvidenceClient(),
                      code=os.environ['GITHUB_SHA'], run_id=run_id, enrollment=enrollment)
    except (OSError, TypeError, KeyError, ValueError) as error:
        print(json.dumps(dict(state='HELD_REGISTERED_OLDER_HISTORY_SCORE',
                              error_type=type(error).__name__)), file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
