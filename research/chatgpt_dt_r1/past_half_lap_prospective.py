"""Apply the frozen past half-lap winner adjustment to a matched official card."""

from hashlib import sha256
import json
from math import isfinite

import numpy as np

from race_ai.keirin_official_run_history import decrypt_evidence
from . import back_auxiliary_prospective as comparison
from . import order_only_future_candidate
from .half_lap_head_study import past_timing
from .history_mix_study import exacta_marginal
from .official_back_residual import BETA_BOUNDS, adjust_numeric_joint
from .policy import checked_sha, clock, digest, validate_forecast
from .public_shortlists import MODEL_SHA as PUBLISHED_SHA


ENCRYPTED_FIT = 'research/chatgpt_dt_r1/evidence/20261130-half-lap-head/trial-models.sealed.json'
CIPHER_SHA = '231b3e5bd9db5f968a43dcb5b8d01021249867c4bf4ae4421cfa3b26a7ed3c0b'
FIT_SHA = '7785154314f44c7bc0a5412f49f6b25d74721663edced0a65d5d1e421d6deda6'
FIT_COMMIT = 'acdaecd2cd6f4fed24eb907e9571caa2d4dedeeb'
RECIPE = 'DT_R1_FIXED_106_PAST_HALF_LAP_FIRST_MARGINAL_V1'
TIMED_SHA = order_only_future_candidate.MODEL_SHA
MODEL_SHA256 = dict(timed_106=TIMED_SHA,
                    past_half_lap=digest(dict(recipe=RECIPE, weight_file_sha256=FIT_SHA, baseline=TIMED_SHA)))
ARM_PINS = dict(frozen_dt_r1=PUBLISHED_SHA, **MODEL_SHA256)


def load_models(repo, private):
    raw = (repo / ENCRYPTED_FIT).read_bytes()
    if sha256(raw).hexdigest() != CIPHER_SHA:
        raise ValueError('PAST_HALF_LAP_ENCRYPTED_FIT_PIN')
    payload = decrypt_evidence(raw, private)
    fit, receipt = payload['training'], payload['safe_report']
    serialized = (json.dumps(fit, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + '\n').encode()
    if (payload['schema'] != 'DT_R1_HALF_LAP_HEAD_ENCRYPTED_FIT_V1' or payload['day_jst'] != '2026-11-30' or
            sha256(serialized).hexdigest() != receipt['fit_sha256'] or receipt['fit_sha256'] != FIT_SHA or
            fit['code_commit'] != receipt['code_commit'] or fit['code_commit'] != FIT_COMMIT or
            fit['fixed_106_sha256'] != receipt['fixed_106_sha256'] or fit['fixed_106_sha256'] != TIMED_SHA):
        raise ValueError('PAST_HALF_LAP_FIT_PROVENANCE')
    coefficient = fit['coefficients']['past_half_lap']
    if type(coefficient) not in (int, float) or not isfinite(coefficient) or not BETA_BOUNDS[0] <= coefficient <= BETA_BOUNDS[1]:
        raise ValueError('PAST_HALF_LAP_COEFFICIENT_INVALID')
    return order_only_future_candidate.load_frozen(repo), coefficient


def predict(models, row, *, prediction_at):
    if (row.get('cohort') != 'prospective' or not row.get('source_attestation_sha256') or
            any(row.get(key) for key in ('finish', 'top3', 'result_rows')) or
            clock(row['context_as_of']) > clock(prediction_at)):
        raise ValueError('PAST_HALF_LAP_BLIND_CARD_REQUIRED')
    ranker, coefficient = models
    timed = validate_forecast(dict(order_only_future_candidate.forecast(ranker, row, prediction_at=prediction_at),
                                  inputs_as_of=row['context_as_of']))
    if timed['model_sha256'] != TIMED_SHA:
        raise ValueError('PAST_HALF_LAP_BASE_FORECAST_WRONG_MODEL')
    cars = [rider['car'] for rider in row['riders']]
    signal = dict(zip(cars, -np.clip(past_timing(row), -1., 1.), strict=True))
    baseline = {tuple(ticket['cars']): ticket['probability'] for ticket in timed['trifectas']}
    adjusted = adjust_numeric_joint(baseline, signal, coefficient)
    candidate = validate_forecast(dict(timed, model_sha256=MODEL_SHA256['past_half_lap'],
        trifectas=[dict(cars=list(ticket), probability=mass) for ticket, mass in adjusted.items()],
        exactas=[dict(cars=list(ticket), probability=mass) for ticket, mass in exacta_marginal(adjusted).items()]))
    return dict(timed_106=timed, past_half_lap=candidate)


def _check_common_features(arms):
    if 'timed_106' not in arms or 'past_half_lap' not in arms or arms['timed_106'].keys() != arms['past_half_lap'].keys():
        raise ValueError('PAST_HALF_LAP_COMMON_FEATURES_REQUIRED')
    for rid, baseline in arms['timed_106'].items():
        candidate = arms['past_half_lap'][rid]
        if (checked_sha(baseline['feature_input_sha256']) != candidate['feature_input_sha256'] or
                clock(baseline['prediction_at']) != clock(candidate['prediction_at'])):
            raise ValueError('PAST_HALF_LAP_COMMON_FEATURES_REQUIRED')


def validate_arms(arms):
    _check_common_features(arms)
    return comparison.validate_arms(arms, pins=ARM_PINS, separate_input_clock=True)


def score(arms, outcomes):
    _check_common_features(arms)
    return comparison.score(arms, outcomes, pins=ARM_PINS, separate_input_clock=True)
