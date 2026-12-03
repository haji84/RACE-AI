"""Bind owner-encrypted score metrics to their public evidence revision."""

from hashlib import sha256
import os
from pathlib import Path

from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, digest


DAY_METRICS_SCOPE = 'GORICAL_DAILY_SCORE_METRICS'
PERIOD_METRICS_SCOPE = 'GORICAL_MATCHED_PERIOD_METRICS'
PACE_REVIEW_SCOPE = 'GORICAL_PACE_RESEARCH_METRICS'
ORDERED_REVIEW_SCOPE = 'GORICAL_ORDERED_MC_RESEARCH_METRICS'
RIDER_PACE_REVIEW_SCOPE = 'GORICAL_RIDER_PACE_RESEARCH_METRICS'
TAKEO_VIDEO_REVIEW_SCOPE = 'GORICAL_TAKEO_VIDEO_RESEARCH_METRICS'
KOMATSUSHIMA_VIDEO_REVIEW_SCOPE = 'GORICAL_KOMATSUSHIMA_VIDEO_RESEARCH_METRICS'
CHECKPOINT_METRICS_SCOPE = 'GORICAL_PROSPECTIVE_CHECKPOINT_METRICS'
LAP_SEGMENT_METRICS_SCOPE = 'GORICAL_PROSPECTIVE_LAP_SEGMENT_METRICS'
ROUND_STAGE_METRICS_SCOPE = 'GORICAL_HISTORICAL_ROUND_STAGE_METRICS'
ROUND_STAGE_PUBLIC_SCHEMA = 'GORICAL_HISTORICAL_ROUND_STAGE_PUBLIC_V1'
PERIOD_PUBLIC_SCHEMA = 'GORICAL_MATCHED_OFFICIAL_PERIOD_PUBLIC_V2'
PERIOD_DAY_FIELDS = (
    'day_jst', 'records_read', 'verified_unmatched_skipped', 'prepared_races', 'eligible_matches',
    'prepared_by_arm', 'status', 'origin_holds', 'settlement_holds', 'comparison_holds',
)
PERIOD_GROUP_FIELDS = (
    'gorical_model_version', 'arm', 'model_id', 'model_sha256', 'model_file_sha256',
    'paired_races', 'paired_days', 'information_clock_shared', 'previous_results_replayed_for_existing',
)
_ROUND_STAGE_COUNTS = (
    'candidate_inputs', 'candidate_forecasts', 'paired_official_results', 'round_stage_provenance_held',
    'target_races_with_verified_round_stage', 'history_race_references', 'history_race_references_with_matching_riders',
    'history_race_references_with_round_source_by_t15', 'history_race_references_with_verified_round_stage',
    'history_race_references_beyond_default_with_verified_round_stage', 'target_rider_starts_with_prior_round_stage',
    'target_rider_starts_with_same_round_stage', 'target_rider_starts_with_same_round_stage_only_beyond_default',
    'candidate_races_supported_only_beyond_default',
)


def _binding(day, report_ref, scope):
    scopes = (DAY_METRICS_SCOPE, PERIOD_METRICS_SCOPE, PACE_REVIEW_SCOPE, ORDERED_REVIEW_SCOPE,
              CHECKPOINT_METRICS_SCOPE, RIDER_PACE_REVIEW_SCOPE, TAKEO_VIDEO_REVIEW_SCOPE,
              KOMATSUSHIMA_VIDEO_REVIEW_SCOPE, LAP_SEGMENT_METRICS_SCOPE, ROUND_STAGE_METRICS_SCOPE)
    if checked_day(day).isoformat() != day or scope not in scopes:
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


def open_score_metrics(raw, owner_private_pem, day, *, report_ref, scope):
    payload = codec.decrypt_evidence(raw, owner_private_pem)
    if (payload.get('day_jst') != day or payload.get('safe_report') != _binding(day, report_ref, scope)
            or type(payload.get('metrics')) is not dict):
        raise ValueError('GORICAL_SCORE_METRICS_BINDING')
    return payload['metrics']


def public_round_stage_comparison(replay):
    """Expose coverage without publishing scores from a potentially small cohort."""
    comparison = replay['round_stage_form_comparison']
    coverage = {}
    for field in _ROUND_STAGE_COUNTS:
        value = comparison['coverage'].get(field, 0)
        if type(value) is not int or value < 0:
            raise ValueError('GORICAL_ROUND_STAGE_PUBLIC_COVERAGE')
        coverage[field] = value
    return dict(schema=ROUND_STAGE_PUBLIC_SCHEMA, scope=replay['scope'], day=replay['day'],
                archive_commit=replay['archive_commit'], model_version=replay['model_version'],
                attempted=replay['attempted'], replayed_inputs=replay['replayed_inputs'],
                state=comparison['state'], feature_rule=comparison['feature_rule'], coverage=coverage,
                history_lookback_days=comparison['history_lookback_days'],
                independent_future_races=comparison['independent_future_races'])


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
    if 'common_cohort' in exact:
        common = exact['common_cohort']
        report['common_cohort'] = {key: common[key] for key in (
            'scope', 'models', 'prepared_races', 'paired_races', 'paired_jst_days',
        )}
        report['common_cohort']['days'] = [
            {key: row[key] for key in ('day_jst', 'prepared_races', 'paired_races')}
            for row in common['days']
        ]
    proof = dict(report=report, code_sha=evaluation['code_sha'],
                 official_index_commit=evaluation['official_index_commit'])
    return dict(proof, observed_at=evaluation['observed_at'], evaluation_sha256=digest(proof))
