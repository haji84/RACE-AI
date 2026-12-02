"""Screen bounded GORICAL parameter candidates before any future enrollment."""

from dataclasses import replace
from math import isfinite

from research.chatgpt_dt_r1.policy import digest

TUNE_FIRST = '2026-11-11'
TUNE_LAST = '2026-11-15'
MIN_TUNE_DAYS = 4
MIN_TUNE_RACES = 100


def research_candidates(control):
    """One parameter changes per candidate. There is no generated executable code."""
    proposals = {
        'shorter_form_memory': dict(recency_days=7.0),
        'lower_draft_strength': dict(draft_strength=.10),
        'stronger_shrinkage': dict(shrinkage=16.0),
        'mean_reverting_form': dict(form_estimator='mean_reverting'),
        'wider_ability_uncertainty': dict(ability_uncertainty_scale=1.25),
    }
    return {name: replace(control, **alteration) for name, alteration in proposals.items()
            if any(getattr(control, key) != value for key, value in alteration.items())}


def choose_research_candidate(report):
    """Retrospective success only qualifies a fixed parameter set for a later cohort."""
    control = report['scores']['dynamic']
    days = report['period']['scored_days']
    decisions, eligible = {}, []
    for name, intervals in report['candidate_minus_dynamic_log_loss_ci95'].items():
        proposed = report['scores'][name]
        profile = report['simulation']['profiles'][name]
        trifecta = proposed['trifecta']
        delta = intervals['trifecta']
        reasons = []
        if (days < MIN_TUNE_DAYS or trifecta['races'] < MIN_TUNE_RACES or
                trifecta['races'] != control['trifecta']['races'] or
                delta is None or not all(isfinite(bound) for bound in delta)):
            reasons.append('INSUFFICIENT_PAIRED_HISTORY')
            state = 'HOLD_INSUFFICIENT_MATCHED_HISTORY'
        else:
            if delta[1] >= 0 or trifecta['log_loss'] >= control['trifecta']['log_loss']:
                reasons.append('TRIFECTA_LOG_LOSS_GAIN_UNCERTAIN')
            for name_in_row, compare, failure in (
                ('hit4', lambda a, b: a < b, 'TOP4_REGRESSION'),
                ('brier', lambda a, b: a > b, 'BRIER_REGRESSION'),
                ('ece_10_equal_width', lambda a, b: a > b, 'CALIBRATION_REGRESSION'),
            ):
                if compare(trifecta[name_in_row], control['trifecta'][name_in_row]):
                    reasons.append(failure)
            if ('back_leader' in control and
                    (proposed.get('back_leader', {}).get('races') != control['back_leader']['races'] or
                     proposed['back_leader']['log_loss'] > control['back_leader']['log_loss'])):
                reasons.append('BACK_LEADER_REGRESSION')
            if reasons:
                state = 'RETROSPECTIVE_REJECTED'
            else:
                state = 'FUTURE_VALIDATION_REQUIRED'
                eligible.append((trifecta['log_loss'], name))
        decisions[name] = dict(state=state, reasons=reasons, parameter_sha256=digest(profile))
    return dict(
        policy='GORICAL_RETROSPECTIVE_SCREEN_V1', decisions=decisions,
        minimum_paired_races=MIN_TUNE_RACES, minimum_scored_days=MIN_TUNE_DAYS,
        research_candidate=min(eligible)[1] if eligible else None,
        independent_future_races=0, operational_model_changed=False,
    )
