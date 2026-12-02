"""Combine authenticated daily ordered Monte Carlo shadow aggregates."""

from datetime import datetime, timedelta

from research.chatgpt_dt_r1.policy import checked_day, clock, digest

from .evolution import choose_research_candidate, ordered_mc_calibration_study
from .model import SimulationConfig
from .pace_calibration import _seal, _summarize_outcomes
from .pace_prospective import _count, _validate_market
from .replay import JST, day_total_interval


SCHEMA = 'GORICAL_ORDERED_MC_PROSPECTIVE_EVALUATION_V1'
_CANDIDATE = 'ordered_monte_carlo_half_count'
_ARMS = ('current', 'candidate')
_COVERAGE = ('encountered', 'admitted', 'pending', 'held', 'scored')
_REQUIRED_MARKETS = {'trifecta', 'exacta', 'winner'}
_MARKETS = _REQUIRED_MARKETS | {'back_leader'}
_HOLDS = {
    'ordered_mc_trial_held', 'ordered_mc_independent_readback_held', 'ordered_mc_candidate_scoring_held',
    'official_result_archive_or_admission_held', 'official_original_mismatch', 'official_revision_mismatch',
    'normal_official_result_unavailable', 'forecast_distribution_held',
}
_MAX_DAILY_RACES = 99 * 12
_ZERO_KEY = 'true_trifecta_zero_counts_before_scoring_floor'
_INVALID = 'GORICAL_ORDERED_MC_PROSPECTIVE_INVALID'


def _need(ok):
    if not ok:
        raise ValueError(_INVALID)


def _profile():
    return dict(
        SimulationConfig().forecast_config(), calibration='HALF_COUNT_PER_LEGAL_ORDERED_TRIFECTA',
        prior_count_per_trifecta=.5, exacta_and_winner='MARGINALS_OF_SAME_CALIBRATED_TRIFECTA',
    )


def _checked_day_report(report, study):
    _need(type(report) is dict and report.keys() == {'study', 'coverage', 'holds', _ZERO_KEY, 'outcome_totals'}
          and report['study'] == study)
    coverage, holds, zeros, outcomes = (report[key] for key in ('coverage', 'holds', _ZERO_KEY, 'outcome_totals'))
    _need(type(coverage) is dict and coverage.keys() == set(_COVERAGE)
          and all(_count(value, 0, _MAX_DAILY_RACES) for value in coverage.values()))
    encountered, admitted, pending, held, scored = (coverage[key] for key in _COVERAGE)
    _need(encountered == pending + held + scored and pending + scored <= admitted <= encountered
          and type(holds) is dict and holds.keys() <= _HOLDS
          and all(_count(value, 1, held) for value in holds.values()) and sum(holds.values()) == held
          and type(zeros) is dict and zeros.keys() == set(_ARMS)
          and _count(zeros['current'], 0, scored) and _count(zeros['candidate'], 0, 0)
          and type(outcomes) is dict and outcomes.keys() == set(_ARMS)
          and all(type(outcomes[arm]) is dict for arm in _ARMS)
          and outcomes['current'].keys() == outcomes['candidate'].keys())
    for arm in _ARMS:
        totals = outcomes[arm]
        if not scored:
            _need(not totals)
            continue
        _need(_REQUIRED_MARKETS <= totals.keys() <= _MARKETS)
        for market, row in totals.items():
            _validate_market(market, row, scored)
    _need(outcomes['current'].get('back_leader', {}).get('races') ==
          outcomes['candidate'].get('back_leader', {}).get('races'))
    return coverage


def ordered_mc_period_verdict(study, scores, intervals, paired_days, pairs):
    """Apply the same registered gate during scoring and archival readback."""
    profile = _profile()
    _need(digest(profile) == study['candidate_parameter_sha256'])
    if paired_days < study['minimum_paired_days'] or pairs < study['minimum_paired_races']:
        return 'HELD_FUTURE_PAIRED_COVERAGE', []
    _need(all(scores[arm]['trifecta']['races'] == pairs for arm in _ARMS))
    decision = choose_research_candidate(dict(
        period=dict(scored_days=paired_days),
        scores={'dynamic': scores['current'], _CANDIDATE: scores['candidate']},
        simulation=dict(profiles={_CANDIDATE: profile}),
        candidate_minus_dynamic_log_loss_ci95={_CANDIDATE: intervals},
    ))['decisions'][_CANDIDATE]
    state = ('FUTURE_VALIDATED_SHADOW_ONLY' if decision['state'] == 'FUTURE_VALIDATION_REQUIRED'
             else 'FUTURE_REJECTED')
    return state, decision['reasons']


def combine_ordered_mc_period(day_reports, *, observed_at):
    """Adjudicate one fixed JST cohort using only already authenticated daily reports.

    A None value certifies a completed empty day. Omitted or pending days
    cannot contribute pairs until their original and result reads are complete.
    """
    try:
        study = ordered_mc_calibration_study()
        first, last = (checked_day(study[key]) for key in ('first_day', 'last_day'))
        now = clock(observed_at.isoformat() if isinstance(observed_at, datetime) else observed_at)
        observed_day = now.astimezone(JST).date()
        _need(clock(study['registered_at']) <= now and (last - first).days == 6)
        dates = [(first + timedelta(days=index)).isoformat() for index in range(7)]
        _need(day_reports.keys() <= set(dates))
        resolved, pending = {}, []
        for day in sorted(day_reports):
            _need(checked_day(day) <= observed_day)
            report = day_reports[day]
            if report is not None and _checked_day_report(report, study)['pending']:
                pending.append(day)
            else:
                resolved[day] = report
        missing = [day for day in dates if day not in resolved]
        paired_days = {day: report for day, report in resolved.items()
                       if report is not None and report['coverage']['scored']}
        scores = {arm: {} for arm in _ARMS}
        intervals = {}
        for market in sorted(_MARKETS):
            totals = {day: report['outcome_totals'] for day, report in paired_days.items()
                      if market in report['outcome_totals']['current']}
            if not totals:
                continue
            for arm in _ARMS:
                scores[arm][market] = _summarize_outcomes([report[arm][market] for report in totals.values()])
            intervals[market] = day_total_interval({
                day: (arms['candidate'][market]['log_loss'] - arms['current'][market]['log_loss'],
                      arms['current'][market]['races']) for day, arms in totals.items()
            })

        pairs = sum(report['coverage']['scored'] for report in paired_days.values())
        reasons = []
        if observed_day <= last:
            state = 'HELD_FUTURE_WINDOW_OPEN'
        elif missing:
            state = 'HELD_FUTURE_EVALUATION_DAYS'
        else:
            state, reasons = ordered_mc_period_verdict(study, scores, intervals, len(paired_days), pairs)
        reports = [report for report in resolved.values() if report is not None]
        return _seal(dict(
            schema=SCHEMA, study_sha256=study['study_sha256'], first_day=first.isoformat(), last_day=last.isoformat(),
            observed_at=now.isoformat(), state=state, missing_days=missing, pending_days=pending,
            paired_races=pairs, paired_jst_days=len(paired_days), operational_model_changed=False,
            reasons=reasons, scores=scores, candidate_minus_current_log_loss_ci95=intervals,
            back_leader_paired_races=scores['current'].get('back_leader', {}).get('races', 0),
            coverage={key: sum(report['coverage'][key] for report in reports) for key in _COVERAGE},
            true_trifecta_zero_counts_before_scoring_floor={
                arm: sum(report[_ZERO_KEY][arm] for report in reports) for arm in _ARMS
            },
            day_reports=resolved,
            day_report_sha256s={day: digest(dict(day=day, report=report)) if report is not None else None
                                for day, report in resolved.items()},
        ))
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        raise ValueError(_INVALID) from None
