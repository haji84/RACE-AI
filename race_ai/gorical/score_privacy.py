"""Bind owner-encrypted score metrics to their public evidence revision."""

from hashlib import sha256
from math import isfinite
import os
from pathlib import Path

from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, digest


DAY_METRICS_SCOPE = 'GORICAL_DAILY_SCORE_METRICS'
OFFICIAL_LINE_HOLD_REPLAY_METRICS_SCOPE = 'GORICAL_OFFICIAL_LINE_HOLD_REPLAY_METRICS'
OFFICIAL_LINE_CONTEST_METRICS_SCOPE = 'GORICAL_OFFICIAL_LINE_CONTEST_METRICS'
PROSPECTIVE_CONTEST_PERIOD_SCOPE = 'GORICAL_PROSPECTIVE_CONTEST_PERIOD_METRICS'
OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE = 'GORICAL_OFFICIAL_LINE_HOLD_OUTCOMES_METRICS'
OFFICIAL_LINE_HOLD_FORECAST_SCOPE = 'GORICAL_OFFICIAL_LINE_HOLD_FORECAST_METRICS'
PERIOD_METRICS_SCOPE = 'GORICAL_MATCHED_PERIOD_METRICS'
TICKET_POLICY_METRICS_SCOPE = 'GORICAL_TICKET_POLICY_REPLAY_METRICS'
MATCHUP_METRICS_SCOPE = 'GORICAL_MATCHUP_REPLAY_METRICS'
JOINT_FINISH_TIME_METRICS_SCOPE = 'GORICAL_JOINT_FINISH_TIME_RESEARCH_METRICS'
JOINT_FINISH_PROSPECTIVE_METRICS_SCOPE = 'GORICAL_JOINT_FINISH_PROSPECTIVE_METRICS'
ABILITY_HISTORY_METRICS_SCOPE = 'GORICAL_ABILITY_HISTORY_RESEARCH_METRICS'
CERTIFIED_RIDER_LEARNING_SCOPE = 'GORICAL_CERTIFIED_RIDER_LEARNING_RESEARCH_METRICS'
RIDER_UNCERTAINTY_SCOPE = 'GORICAL_RIDER_HISTORY_UNCERTAINTY_METRICS'
CERTIFIED_HISTORY_CAPTURE_SCOPE = 'GORICAL_OLDER_CERTIFIED_HISTORY_CAPTURE'
CERTIFIED_HISTORY_OUTCOMES_SCOPE = 'GORICAL_OLDER_CERTIFIED_HISTORY_OUTCOMES'
MATCHUP_PROSPECTIVE_METRICS_SCOPE = 'GORICAL_MATCHUP_PROSPECTIVE_METRICS'
RIDER_STATE_AUDIT_METRICS_SCOPE = 'GORICAL_RETAINED_RIDER_STATE_METRICS'
PACE_REVIEW_SCOPE = 'GORICAL_PACE_RESEARCH_METRICS'
ORDERED_REVIEW_SCOPE = 'GORICAL_ORDERED_MC_RESEARCH_METRICS'
ORDERED_REPLAY_SCOPE = 'GORICAL_RETAINED_ORDERED_MC_REPLAY_METRICS'
RIDER_PACE_REVIEW_SCOPE = 'GORICAL_RIDER_PACE_RESEARCH_METRICS'
TAKEO_VIDEO_REVIEW_SCOPE = 'GORICAL_TAKEO_VIDEO_RESEARCH_METRICS'
KOMATSUSHIMA_VIDEO_REVIEW_SCOPE = 'GORICAL_KOMATSUSHIMA_VIDEO_RESEARCH_METRICS'
CHECKPOINT_METRICS_SCOPE = 'GORICAL_PROSPECTIVE_CHECKPOINT_METRICS'
LAP_SEGMENT_METRICS_SCOPE = 'GORICAL_PROSPECTIVE_LAP_SEGMENT_METRICS'
ROUND_STAGE_METRICS_SCOPE = 'GORICAL_HISTORICAL_ROUND_STAGE_METRICS'
GRADE_ROUND_METRICS_SCOPE = 'GORICAL_HISTORICAL_GRADE_ROUND_FORM_METRICS'
EDITORIAL_WINNER_METRICS_SCOPE = 'GORICAL_PROSPECTIVE_EDITORIAL_WINNER_METRICS'
VENUE_AFFINITY_METRICS_SCOPE = 'GORICAL_HISTORICAL_VENUE_AFFINITY_METRICS'
VENUE_TRANSITION_METRICS_SCOPE = 'GORICAL_HISTORICAL_VENUE_TRANSITION_METRICS'
VENUE_TRANSITION_QUALIFICATION_SCOPE = 'GORICAL_VENUE_TRANSITION_RETROSPECTIVE_QUALIFICATION'
ROUND_STAGE_PUBLIC_SCHEMA = 'GORICAL_HISTORICAL_ROUND_STAGE_PUBLIC_V1'
LINE_JOINT_METRICS_SCOPE = 'GORICAL_LINE_JOINT_RESEARCH_METRICS'
PROFILE_HOME_METRICS_SCOPE = 'GORICAL_OFFICIAL_PROFILE_HOME_RESEARCH_METRICS'
LATE_LINE_FOLLOWING_METRICS_SCOPE = 'GORICAL_LATE_LINE_FOLLOWING_RESEARCH_METRICS'
LATE_LINE_FOLLOWING_PUBLIC_SCHEMA = 'GORICAL_LATE_LINE_FOLLOWING_REPLAY_PUBLIC_V1'
RECENT_RACE_LOAD_METRICS_SCOPE = 'GORICAL_RECENT_RACE_LOAD_RESEARCH_METRICS'
RECENT_RACE_LOAD_PUBLIC_SCHEMA = 'GORICAL_RECENT_RACE_LOAD_REPLAY_PUBLIC_V1'
ACCELERATION_CROSSINGS_METRICS_SCOPE = 'GORICAL_ACCELERATION_CROSSINGS_RESEARCH_METRICS'
ACCELERATION_CROSSINGS_PUBLIC_SCHEMA = 'GORICAL_ACCELERATION_CROSSINGS_REPLAY_PUBLIC_V1'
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
_LATE_LINE_COUNTS = (
    'candidate_inputs', 'candidate_forecasts', 'paired_official_results', 'candidate_forecast_held',
    'candidate_official_result_held', 'candidate_scoring_held', 'authenticated_line_races',
    'authenticated_adjacent_pairs', 'line_provenance_or_unknown_held', 'line_card_binding_held',
    'all_singleton_line_held', 'through_final_back_invariance_verified', 'changed_post_back_races',
    'timed_races', 'baseline_half_lap_held', 'matched_time_held',
)
_LATE_LINE_HISTORY_COUNTS = (
    'target_races', 'target_races_with_known_lineup', 'target_adjacent_pairs',
    'target_pairs_with_1plus_prior_days', 'target_pairs_with_2plus_prior_days',
)
_RECENT_RACE_LOAD_COUNTS = (
    'candidate_inputs', 'candidate_forecasts', 'paired_official_results', 'paired_rider_starts_with_recent_race_load',
    'no_recent_race_load_held', 'candidate_forecast_held', 'candidate_official_result_held', 'candidate_scoring_held',
    'timed_races', 'baseline_half_lap_held', 'candidate_half_lap_held', 'matched_time_held',
)
_ACCELERATION_CROSSINGS_COUNTS = (
    'candidate_inputs', 'candidate_forecasts', 'paired_official_results', 'timed_races',
    'geometry_missing_held', 'baseline_half_lap_held', 'candidate_half_lap_held', 'matched_time_held',
    'candidate_forecast_held', 'candidate_official_result_held', 'candidate_scoring_held',
    'acceleration_aware_rider_steps', 'acceleration_eligible_rider_steps', 'races_with_acceleration_aware_crossings',
)


def _binding(day, report_ref, scope):
    scopes = (DAY_METRICS_SCOPE, PERIOD_METRICS_SCOPE, TICKET_POLICY_METRICS_SCOPE, MATCHUP_METRICS_SCOPE,
              ABILITY_HISTORY_METRICS_SCOPE, CERTIFIED_RIDER_LEARNING_SCOPE, RIDER_UNCERTAINTY_SCOPE,
              CERTIFIED_HISTORY_CAPTURE_SCOPE,
              CERTIFIED_HISTORY_OUTCOMES_SCOPE,
              JOINT_FINISH_TIME_METRICS_SCOPE, JOINT_FINISH_PROSPECTIVE_METRICS_SCOPE,
              MATCHUP_PROSPECTIVE_METRICS_SCOPE, RIDER_STATE_AUDIT_METRICS_SCOPE,
              PACE_REVIEW_SCOPE, ORDERED_REVIEW_SCOPE, ORDERED_REPLAY_SCOPE,
              CHECKPOINT_METRICS_SCOPE, RIDER_PACE_REVIEW_SCOPE, TAKEO_VIDEO_REVIEW_SCOPE,
              KOMATSUSHIMA_VIDEO_REVIEW_SCOPE, LAP_SEGMENT_METRICS_SCOPE, ROUND_STAGE_METRICS_SCOPE,
              GRADE_ROUND_METRICS_SCOPE, VENUE_AFFINITY_METRICS_SCOPE, VENUE_TRANSITION_METRICS_SCOPE,
              VENUE_TRANSITION_QUALIFICATION_SCOPE,
              EDITORIAL_WINNER_METRICS_SCOPE,
              LINE_JOINT_METRICS_SCOPE, PROFILE_HOME_METRICS_SCOPE, LATE_LINE_FOLLOWING_METRICS_SCOPE,
              RECENT_RACE_LOAD_METRICS_SCOPE,
              ACCELERATION_CROSSINGS_METRICS_SCOPE,
              OFFICIAL_LINE_HOLD_REPLAY_METRICS_SCOPE, OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE,
              OFFICIAL_LINE_HOLD_FORECAST_SCOPE, OFFICIAL_LINE_CONTEST_METRICS_SCOPE, PROSPECTIVE_CONTEST_PERIOD_SCOPE)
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


def _late_line_counts(source, fields):
    counts = {field: source.get(field, 0) for field in fields}
    if any(type(value) is not int or value < 0 for value in counts.values()):
        raise ValueError('GORICAL_LATE_LINE_FOLLOWING_PUBLIC_COVERAGE')
    return counts


def _metric_direction(current, candidate):
    if any(type(value) not in (int, float) or not isfinite(value) for value in (current, candidate)):
        raise ValueError('GORICAL_LATE_LINE_FOLLOWING_PUBLIC_METRICS')
    if candidate < current:
        return 'LOWER'
    return 'HIGHER' if candidate > current else 'UNCHANGED'


def public_late_line_following_replay(replay):
    """Expose evidence coverage and metric directions from a sealed paired replay."""
    exact = replay['late_line_following_comparison']
    counts = _late_line_counts(exact['coverage'], _LATE_LINE_COUNTS)
    paired, timed = counts['paired_official_results'], counts['timed_races']
    forecasts = counts['candidate_forecasts']
    current, candidate = (exact['timings'][arm] for arm in ('current', 'candidate'))
    timed_starts = current['starts']
    if (counts['through_final_back_invariance_verified'] != forecasts
            or not timed <= paired <= forecasts <= counts['candidate_inputs'] <= counts['authenticated_line_races']
            or counts['changed_post_back_races'] > forecasts
            or type(timed_starts) is not int or timed_starts != candidate['starts']
            or not timed <= timed_starts <= 9 * timed):
        raise ValueError('GORICAL_LATE_LINE_FOLLOWING_PUBLIC_COVERAGE')
    left, right = (exact['scores'][arm] for arm in ('current', 'candidate'))
    if left.get('back_leader') != right.get('back_leader'):
        raise ValueError('GORICAL_LATE_LINE_FOLLOWING_PUBLIC_PREFIX')
    directions = {}
    if paired >= 2:
        if left['trifecta']['races'] != paired or right['trifecta']['races'] != paired:
            raise ValueError('GORICAL_LATE_LINE_FOLLOWING_PUBLIC_COVERAGE')
        fields = {'trifecta_log_loss': 'log_loss', 'trifecta_brier': 'brier',
                  'trifecta_ece': 'ece_10_equal_width', 'trifecta_top4': 'hit4'}
        directions = {key: _metric_direction(left['trifecta'][metric], right['trifecta'][metric])
                      for key, metric in fields.items()}
    if timed >= 2:
        directions['official_half_lap_mae'] = _metric_direction(current['absolute_error'], candidate['absolute_error'])
    public = {key: replay[key] for key in ('scope', 'day', 'archive_commit', 'model_version', 'attempted', 'replayed_inputs')}
    public.update(schema=LATE_LINE_FOLLOWING_PUBLIC_SCHEMA, late_line_following_comparison={
        **{key: exact[key] for key in ('state', 'model_version', 'feature_rule', 'independent_future_races')},
        'coverage': counts, 'timed_rider_starts': timed_starts, 'directions': directions,
    })
    if 'line_evidence' in replay:
        public['line_evidence'] = _late_line_counts(replay['line_evidence'], _LATE_LINE_HISTORY_COUNTS)
    return public


def public_recent_race_load_replay(replay):
    """Expose aggregate coverage and directions while sealing exact research scores."""
    from .official import COMPLETED_ACTIVITY_RULE

    comparison = replay['recent_race_load_comparison']
    completed_activity = comparison['feature_rule'] == COMPLETED_ACTIVITY_RULE
    fields = _RECENT_RACE_LOAD_COUNTS
    if completed_activity:
        fields += ('completed_activity_source_held', 'paired_additional_verified_completions')
    counts = {field: comparison['coverage'].get(field, 0) for field in fields}
    if any(type(value) is not int or value < 0 for value in counts.values()):
        raise ValueError('GORICAL_RECENT_RACE_LOAD_PUBLIC_COVERAGE')
    if completed_activity and counts['paired_additional_verified_completions'] < counts['paired_rider_starts_with_recent_race_load']:
        raise ValueError('GORICAL_COMPLETED_ACTIVITY_PUBLIC_COVERAGE')
    paired, timed = (counts[key] for key in ('paired_official_results', 'timed_races'))
    current, candidate = (comparison['timings'][arm] for arm in ('current', 'candidate'))
    timed_starts = current['starts']
    if (not timed <= paired <= counts['candidate_forecasts'] <= counts['candidate_inputs'] <= replay['replayed_inputs']
            or not paired <= counts['paired_rider_starts_with_recent_race_load'] <= 9 * paired
            or type(timed_starts) is not int or timed_starts != candidate['starts']
            or not timed <= timed_starts <= 9 * timed
            or comparison['independent_future_races'] != 0):
        raise ValueError('GORICAL_RECENT_RACE_LOAD_PUBLIC_COVERAGE')
    left, right = (comparison['scores'][arm] for arm in ('current', 'candidate'))
    directions = {}
    for outcome in ('winner', 'trifecta', 'back_leader'):
        if left.get(outcome, {}).get('races', 0) >= 2:
            if left[outcome]['races'] != right[outcome]['races']:
                raise ValueError('GORICAL_RECENT_RACE_LOAD_PUBLIC_COVERAGE')
            directions[f'{outcome}_log_loss'] = _metric_direction(left[outcome]['log_loss'], right[outcome]['log_loss'])
    if timed >= 2:
        directions['official_half_lap_mae'] = _metric_direction(current['absolute_error'], candidate['absolute_error'])
    public = {key: replay[key] for key in ('scope', 'day', 'archive_commit', 'model_version', 'attempted', 'replayed_inputs')}
    public.update(schema=RECENT_RACE_LOAD_PUBLIC_SCHEMA, recent_race_load_comparison={
        **{key: comparison[key] for key in ('state', 'model_version', 'feature_rule', 'independent_future_races')},
        'coverage': counts, 'timed_rider_starts': timed_starts, 'directions': directions,
    })
    return public


def public_acceleration_crossings_replay(replay):
    """Expose day-level support and direction from the sealed physical study."""
    from .model import ACCELERATION_CROSSINGS_VERSION, MODEL_VERSION
    from .official import (
        ACCELERATION_CROSSINGS_ARCHIVE, ACCELERATION_CROSSINGS_DAYS, ACCELERATION_CROSSINGS_RULE, OFFICIAL_REPLAY,
    )

    comparison = replay['acceleration_crossings_comparison']
    counts = {key: comparison['coverage'].get(key, 0) for key in _ACCELERATION_CROSSINGS_COUNTS}
    if any(type(value) is not int or value < 0 for value in counts.values()):
        raise ValueError('GORICAL_ACCELERATION_CROSSINGS_PUBLIC_COVERAGE')
    paired, timed = (counts[key] for key in ('paired_official_results', 'timed_races'))
    used, eligible = (counts[key] for key in ('acceleration_aware_rider_steps', 'acceleration_eligible_rider_steps'))
    affected = counts['races_with_acceleration_aware_crossings']
    current, candidate = (comparison['timings'][arm] for arm in ('current', 'candidate'))
    starts = current['starts']
    attempted, replayed = replay['attempted'], replay['replayed_inputs']
    if (replay['scope'] != OFFICIAL_REPLAY or replay['day'] not in ACCELERATION_CROSSINGS_DAYS
            or replay['archive_commit'] != ACCELERATION_CROSSINGS_ARCHIVE
            or replay['model_version'] != (MODEL_VERSION if replayed else None)
            or any(type(value) is not int for value in (attempted, replayed))
            or not 0 <= replayed <= attempted <= 96
            or comparison['model_version'] != ACCELERATION_CROSSINGS_VERSION
            or comparison['feature_rule'] != ACCELERATION_CROSSINGS_RULE or comparison['independent_future_races'] != 0
            or not timed == paired <= counts['candidate_forecasts'] <= counts['candidate_inputs'] <= replayed
            or not bool(used) == bool(affected) or not affected <= min(paired, used) or used > eligible
            or (not paired and eligible)
            or any(type(arm['starts']) is not int or arm['starts'] != starts
                   or type(arm['inside_80']) is not int or not 0 <= arm['inside_80'] <= starts
                   for arm in (current, candidate))
            or not timed <= starts <= 9 * timed):
        raise ValueError('GORICAL_ACCELERATION_CROSSINGS_PUBLIC_COVERAGE')
    counts['official_source_or_history_held'] = attempted - replayed
    expected_state = ('PAIRED_RETROSPECTIVE_RESULTS' if paired else
                      'HOLD_NO_PAIRED_OFFICIAL_RESULTS' if counts['candidate_forecasts'] else
                      'HOLD_NO_CANDIDATE_FORECASTS' if counts['candidate_inputs'] else
                      'HOLD_NO_VALIDATED_CANDIDATE_INPUTS')
    if comparison['state'] != expected_state:
        raise ValueError('GORICAL_ACCELERATION_CROSSINGS_PUBLIC_COVERAGE')
    left, right = (comparison['scores'][arm] for arm in ('current', 'candidate'))
    directions = {}
    for market in ('winner', 'trifecta', 'back_leader'):
        size = left.get(market, {}).get('races', 0)
        if size != right.get(market, {}).get('races', 0) or not 0 <= size <= paired:
            raise ValueError('GORICAL_ACCELERATION_CROSSINGS_PUBLIC_COVERAGE')
        if size >= 2:
            directions[f'{market}_log_loss'] = _metric_direction(left[market]['log_loss'], right[market]['log_loss'])
    if timed >= 2:
        # Both arms share a denominator, so the sums give the same direction as MAE and RMSE.
        directions.update(
            official_half_lap_mae=_metric_direction(current['absolute_error'], candidate['absolute_error']),
            official_half_lap_rmse=_metric_direction(current['squared_error'], candidate['squared_error']),
            official_half_lap_interval_80_gap=_metric_direction(
                abs(5 * current['inside_80'] - 4 * starts), abs(5 * candidate['inside_80'] - 4 * starts)),
        )
    public = {key: replay[key] for key in ('scope', 'day', 'archive_commit', 'model_version', 'attempted', 'replayed_inputs')}
    public.update(schema=ACCELERATION_CROSSINGS_PUBLIC_SCHEMA, acceleration_crossings_comparison={
        **{key: comparison[key] for key in ('state', 'model_version', 'feature_rule', 'independent_future_races')},
        'coverage': counts, 'timed_rider_starts': starts, 'directions': directions,
    })
    return public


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
