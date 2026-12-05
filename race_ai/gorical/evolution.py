"""Screen bounded GORICAL parameter candidates before any future enrollment."""

from collections import Counter
from dataclasses import replace
from datetime import timedelta
from itertools import permutations
from math import isclose, isfinite

from research.chatgpt_dt_r1.policy import checked_day, clock, digest

from .model import MODEL_VERSION, SimulationConfig
from .replay import JST

TUNE_FIRST = '2026-11-11'
TUNE_LAST = '2026-11-15'
MIN_TUNE_DAYS = 4
MIN_TUNE_RACES = 100
_ORDERED_MC_TRIALS = 1000
_ORDERED_MC_CALIBRATION_INPUT = 'GORICAL_ORDERED_MC_CALIBRATION_INPUT'
_ORDERED_MC_CALIBRATION_TRIAL = 'GORICAL_ORDERED_MC_CALIBRATION_TRIAL'


def ordered_half_count_score_inputs(forecast):
    """Return comparative scores' inputs from a fixed, unmodified finish simulation."""
    trials = _ORDERED_MC_TRIALS
    invalid = _ORDERED_MC_CALIBRATION_INPUT
    try:
        phases = forecast['phases']
        current_winner = phases['GOAL']['leader']
        current_exacta = forecast['exacta']
        current_trifecta = forecast['trifecta']
        back_leaders = phases['FINAL_BACK']['leader']
        cars = set(current_winner)
        if (forecast['simulation']['trials'] != trials
                or not 3 <= len(cars) <= 9 or not cars <= set('123456789')
                or current_trifecta.keys() != {'-'.join(order) for order in permutations(cars, 3)}):
            raise ValueError(invalid)

        trifecta, exacta, winner = {}, Counter(), Counter()
        exacta_counts, winner_counts = Counter(), Counter()
        denominator = 2 * trials + len(current_trifecta)
        for ticket, probability in current_trifecta.items():
            if type(probability) not in (float, int) or not 0 <= probability <= 1:
                raise ValueError(invalid)
            unrounded = trials * probability
            count = round(unrounded)
            if not isclose(unrounded, count, rel_tol=0, abs_tol=1e-10):
                raise ValueError(invalid)
            first, second, _ = ticket.split('-')
            prefix = f'{first}-{second}'
            exacta_counts[prefix] += count
            winner_counts[first] += count
            # Integer doubled numerators keep equal counts tied after marginalization.
            numerator = 2 * count + 1
            trifecta[ticket] = numerator / denominator
            exacta[prefix] += numerator
            winner[first] += numerator
        if (sum(winner_counts.values()) != trials
                or current_exacta != {ticket: count / trials for ticket, count in exacta_counts.items()}
                or current_winner != {car: count / trials for car, count in winner_counts.items()}):
            raise ValueError(invalid)
        return dict(trifecta=trifecta, exacta={ticket: count / denominator for ticket, count in exacta.items()},
                    phases=dict(GOAL={'leader': {car: count / denominator for car, count in winner.items()}},
                                FINAL_BACK={'leader': back_leaders}))
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError(invalid) from None


def ordered_mc_calibration_study():
    """Public parameters registered before the prospective evaluation dates."""
    study = dict(
        schema='GORICAL_ORDERED_MC_CALIBRATION_PROSPECTIVE_STUDY_V1',
        registered_at='2026-12-02T07:11:48+00:00', registration_issue_comment=7337890815,
        first_day='2026-12-03', last_day='2026-12-09',
        official_retrospective_evidence_sha256='bd9cdebab4d536dca8157413fccb2eb5fa37a64250a46e9422d577f8c644d68e',
        candidate_parameter_sha256='cbd4c34cd5806a9bc4a3be20adc5b84d16c201a5e556b4430e33e38708d9a3f4',
        minimum_paired_days=MIN_TUNE_DAYS, minimum_paired_races=MIN_TUNE_RACES,
    )
    return dict(study, study_sha256=digest(study))


def _ordered_mc_trial(payload):
    study = ordered_mc_calibration_study()
    day = checked_day(payload['day_jst'])
    if not study['first_day'] <= day.isoformat() <= study['last_day']:
        return None
    forecast = payload['forecast']
    if forecast['model_version'] != MODEL_VERSION or forecast['config'] != SimulationConfig().forecast_config():
        return None
    at, seal, cutoff = (clock(payload[key]) for key in ('input_at', 'seal_started_at', 'cutoff_at'))
    if (not clock(study['registered_at']) <= at <= seal <= cutoff - timedelta(minutes=15)
            or any(value.astimezone(JST).date() != day for value in (at, seal, cutoff))
            or forecast['race_id'] != payload['race_id'] or clock(forecast['inputs_as_of']) != at
            or clock(forecast['cutoff_at']) != cutoff or digest(forecast) != payload['forecast_sha256']):
        raise ValueError(_ORDERED_MC_CALIBRATION_TRIAL)
    law = ordered_half_count_score_inputs(forecast)
    trial = dict(schema='GORICAL_ORDERED_MC_CALIBRATION_P1_TRIAL_V1', study_sha256=study['study_sha256'],
                 forecast_sha256=payload['forecast_sha256'], candidate_score_input_sha256=digest(law))
    return dict(trial, trial_sha256=digest(trial)), law


def make_ordered_mc_calibration_trial(payload):
    trial = _ordered_mc_trial(payload)
    return trial[0] if trial is not None else None


def checked_ordered_mc_calibration_trial(payload):
    """Reproduce the separately witnessed commitment without the official result."""
    if 'ordered_mc_calibration_trial' not in payload:
        return None
    try:
        checked = _ordered_mc_trial(payload)
        if checked is None or payload['ordered_mc_calibration_trial'] != checked[0]:
            raise ValueError(_ORDERED_MC_CALIBRATION_TRIAL)
        trial, law = checked
        return trial['trial_sha256'], law
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError(_ORDERED_MC_CALIBRATION_TRIAL) from None


def research_candidates(control):
    """One parameter changes per candidate. There is no generated executable code."""
    proposals = {
        'shorter_form_memory': dict(recency_days=7.0),
        'lower_draft_strength': dict(draft_strength=.10),
        'stronger_shrinkage': dict(shrinkage=16.0),
        'mean_reverting_form': dict(form_estimator='mean_reverting'),
        'wider_ability_uncertainty': dict(ability_uncertainty_scale=1.25),
        'damped_ability_trend': dict(ability_trend=True),
    }
    return {name: replace(control, **alteration) for name, alteration in proposals.items()
            if any(getattr(control, key) != value for key, value in alteration.items())}


def choose_research_candidate(report, *, prioritize_hit1=False):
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
            if prioritize_hit1 and trifecta['hit1'] < control['trifecta']['hit1']:
                reasons.append('MAIN_TRIFECTA_HIT1_REGRESSION')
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
                hits_priority = -trifecta['hit1'] if prioritize_hit1 else 0
                eligible.append((hits_priority, trifecta['log_loss'], name))
        decisions[name] = dict(state=state, reasons=reasons, parameter_sha256=digest(profile))
    return dict(
        policy='GORICAL_RETROSPECTIVE_HIT1_SCREEN_V1' if prioritize_hit1 else 'GORICAL_RETROSPECTIVE_SCREEN_V1',
        decisions=decisions,
        minimum_paired_races=MIN_TUNE_RACES, minimum_scored_days=MIN_TUNE_DAYS,
        research_candidate=min(eligible)[2] if eligible else None,
        independent_future_races=0, operational_model_changed=False,
    )
