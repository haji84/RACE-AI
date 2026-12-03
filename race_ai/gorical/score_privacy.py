"""Bind owner-encrypted score metrics to their public evidence revision."""

from hashlib import sha256
import os
from pathlib import Path

from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, digest


DAY_METRICS_SCOPE = 'GORICAL_DAILY_SCORE_METRICS'
PERIOD_METRICS_SCOPE = 'GORICAL_MATCHED_PERIOD_METRICS'
PERIOD_PUBLIC_SCHEMA = 'GORICAL_MATCHED_OFFICIAL_PERIOD_PUBLIC_V2'
PERIOD_DAY_FIELDS = (
    'day_jst', 'records_read', 'verified_unmatched_skipped', 'prepared_races', 'eligible_matches',
    'prepared_by_arm', 'status', 'origin_holds', 'settlement_holds', 'comparison_holds',
)
PERIOD_GROUP_FIELDS = (
    'gorical_model_version', 'arm', 'model_id', 'model_sha256', 'model_file_sha256',
    'paired_races', 'paired_days', 'information_clock_shared', 'previous_results_replayed_for_existing',
)


def _binding(day, report_ref, scope):
    if checked_day(day).isoformat() != day or scope not in (DAY_METRICS_SCOPE, PERIOD_METRICS_SCOPE):
        raise ValueError('GORICAL_SCORE_METRICS_SCOPE')
    return dict(day_jst=day, scope=scope, public_evidence_sha256=checked_sha(report_ref))


def seal_score_metrics(repo, day, *, report_ref, scope, observed_at, metrics):
    from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY

    if type(metrics) is not dict:
        raise ValueError('GORICAL_SCORE_METRICS_REQUIRED')
    payload = dict(day_jst=day, safe_report=_binding(day, report_ref, scope),
                   metrics=metrics, private_nonce=os.urandom(16).hex())
    return codec.seal_evidence(payload, (Path(repo) / OWNER_PUBLIC_KEY).read_bytes(), day, observed_at)


def check_score_metrics(raw, day, *, report_ref, scope):
    envelope = codec._checked_cipher(raw)
    expected = sha256(codec._report_bytes(_binding(day, report_ref, scope), day)).hexdigest()
    if envelope['day_jst'] != day or envelope['report_sha256'] != expected:
        raise ValueError('GORICAL_SCORE_METRICS_BINDING')


def public_matched_evaluation(evaluation):
    exact = evaluation['report']
    report = {key: exact[key] for key in ('scope', 'first_day', 'last_day', 'prepared_races',
              'eligible_matches', 'paired_jst_days', 'status', 'confidence_interval_method')}
    report['schema'] = PERIOD_PUBLIC_SCHEMA
    report['days'] = [{key: row[key] for key in PERIOD_DAY_FIELDS} for row in exact['days']]
    report['model_comparisons'] = [
        {key: group[key] for key in PERIOD_GROUP_FIELDS} | {'markets': {
            market: dict(paired_races=row['gorical']['races'], paired_days=row['paired_days'])
            for market, row in group['scores'].items()}}
        for group in exact['model_comparisons']
    ]
    proof = dict(report=report, code_sha=evaluation['code_sha'],
                 official_index_commit=evaluation['official_index_commit'])
    return dict(proof, observed_at=evaluation['observed_at'], evaluation_sha256=digest(proof))
