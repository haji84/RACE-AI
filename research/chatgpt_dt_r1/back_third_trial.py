"""Apply the sealed DT-R1 third-place fit to authenticated prospective cards."""

from hashlib import sha256
import json
from pathlib import Path

import numpy as np

from race_ai.keirin_official_run_history import decrypt_evidence

from . import back_auxiliary_prospective as comparison, order_only_future_candidate as order
from .back_finish_transition import auxiliary_probabilities, transition_features
from .back_third_transition import TOLERANCE, adjust_thirds
from .history_mix_study import exacta_marginal
from .policy import checked_sha, clock, digest, require, validate_forecast
from .public_shortlists import MODEL_SHA as PUBLISHED_SHA


ARCHIVE_COMMIT = '70984491df96d6490b35404ad6ecbcd1620829a0'
FIT_COMMIT = 'db516b92fb1dacaf4f4a1f4b99a8291e825d5f0c'
FIT_DAY = '2026-12-01'
EVIDENCE_SCHEMA = 'DT_R1_BACK_THIRD_EVIDENCE_V1'
COEFFICIENT_FILE = Path('research/chatgpt_dt_r1/evidence/20261201-back-third-transition/frozen-coefficients.sealed.json')
COEFFICIENT_CIPHER_SHA256 = '590859edc4547e8004d6654be84ecc8673b2e5678b0c8b0393998ccdeac09e01'
COEFFICIENT_SHA256 = '099942f6a5f4c2ffa2facc9875e504b3fdabf4688bb08b95039b963e40b705f8'
AUXILIARY_MODEL_SHA256 = comparison.MODEL_SHA256['back_auxiliary']
AUXILIARY_CIPHER_SHA256 = '17b037a2ff96119060c9e5dc59ff31cb7fdb7fb638b397ca158fb625c35b0de1'
FIT_PROVENANCE = dict(
    schema='DT_R1_BACK_THIRD_FIT_V1', code_commit=FIT_COMMIT,
    archive_sha256='1bdad22b9744c9c5563f7bb1af31875170a3e6b7f4b0dd73fba8f98d645d8fc4',
    archive_dataset_sha256='7332d3b0b616fa9270a8577125c266a657e2e5fd1e039a91eaa7e71bf413e03d',
    fixed_106_sha256=order.MODEL_SHA, auxiliary_sha256=AUXILIARY_MODEL_SHA256,
    dates=['2026-02-01', '2026-04-30'], ridge=.05,
    coverage=dict(held=91, registered=6773, with_back_and_top3=6682),
    input_columns=['b_leader', 'b_teammate', 'b_immediate_follower'],
)


def _model_identity(mixture):
    return digest(dict(policy='dt-r1-conditional-third-final-back-v1', mixture=mixture,
        fit_commit=FIT_COMMIT, coefficient_sha256=COEFFICIENT_SHA256, rank_model_sha256=order.MODEL_SHA,
        back_model_sha256=AUXILIARY_MODEL_SHA256))


MODEL_SHA256 = dict(order_106=order.MODEL_SHA,
                    third_back_uniform=_model_identity('uniform'), third_back_predicted=_model_identity('predicted'))
ARM_PINS = dict(frozen_dt_r1=PUBLISHED_SHA, **MODEL_SHA256)
MODEL_HOLD_REASONS = frozenset((
    'BACK_THIRD_WEIGHT_PATH', 'BACK_THIRD_WEIGHT_CIPHERTEXT', 'BACK_THIRD_WEIGHT_RECEIPT',
    'BACK_THIRD_FIT_PROVENANCE', 'BACK_THIRD_FIT_FILE_SHA', 'BACK_THIRD_AUXILIARY_PIN',
    'BACK_THIRD_EXACTAS_CHANGED', 'BACK_THIRD_COMMON_CALCULATION_CLOCK', 'BACK_THIRD_SHARED_FEATURES',
    'DT_R1_ORDER_ONLY_SOURCE_PROJECTION', 'DT_R1_ORDER_ONLY_MODEL_UNVERIFIED',
    'DT_R1_ORDER_ONLY_INPUT_CLOCK', 'MODEL_FROM_FUTURE', 'PRE_CUTOFF_15_MINUTES_REQUIRED',
))


def _read_pinned(repo, file, expected_sha):
    path = repo / file
    require(path.is_file() and path == path.resolve(), 'BACK_THIRD_WEIGHT_PATH')
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == expected_sha, 'BACK_THIRD_WEIGHT_CIPHERTEXT')
    return raw


def load_models(repo, private):
    """Match the owner-sealed fit to the exact archived training and model artifacts."""
    repo = Path(repo).resolve()
    raw = _read_pinned(repo, COEFFICIENT_FILE, COEFFICIENT_CIPHER_SHA256)
    document = decrypt_evidence(raw, private)
    receipt = dict(day_jst=FIT_DAY, code_commit=FIT_COMMIT, coefficient_sha256=COEFFICIENT_SHA256,
                   fit_races=6682, common_evaluation=2244)
    require(type(document) is dict and set(document) == {'schema', 'day_jst', 'coefficients', 'safe_report'} and
            document['schema'] == EVIDENCE_SCHEMA and document['day_jst'] == FIT_DAY and
            document['safe_report'] == receipt, 'BACK_THIRD_WEIGHT_RECEIPT')
    fit = document['coefficients']
    require(type(fit) is dict and fit.keys() == FIT_PROVENANCE.keys() |
            {'coefficients', 'baseline_conditional_loss', 'fitted_conditional_loss'} and
            all(fit[key] == value for key, value in FIT_PROVENANCE.items()), 'BACK_THIRD_FIT_PROVENANCE')
    coeff = fit['coefficients']
    require(type(coeff) is list and len(coeff) == len(FIT_PROVENANCE['input_columns']) and
            all(type(value) in (int, float) and np.isfinite(value) for value in coeff), 'BACK_THIRD_FIT_PROVENANCE')
    # Keep the serialization of the original training file, not the envelope's plaintext digest.
    encoded = (json.dumps(fit, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + '\n').encode()
    require(sha256(encoded).hexdigest() == COEFFICIENT_SHA256, 'BACK_THIRD_FIT_FILE_SHA')
    _read_pinned(repo, order.MODEL_FILE, order.MODEL_FILE_SHA)
    _read_pinned(repo, comparison.WEIGHT_FILE, AUXILIARY_CIPHER_SHA256)
    ranker = order.load_frozen(repo)
    auxiliary = comparison.load_models(repo, private)['back_auxiliary']
    require(auxiliary.to_dict()['model_sha256'] == AUXILIARY_MODEL_SHA256, 'BACK_THIRD_AUXILIARY_PIN')
    return dict(order_106=ranker, back_auxiliary=auxiliary, coefficients=tuple(coeff))


def _require_preserved_exactas(original, adjusted, joint):
    marginal = exacta_marginal(joint)
    require(adjusted['exactas'] == original['exactas'] and
            all(abs(marginal[tuple(ticket['cars'])] - ticket['probability']) <= TOLERANCE
                for ticket in original['exactas']), 'BACK_THIRD_EXACTAS_CHANGED')


def _market(forecast):
    return {tuple(ticket['cars']): ticket['probability'] for ticket in forecast['trifectas']}


def predict(models, base, *, prediction_at):
    """Calculate three sealed-trial arms from a single result-blind official projection."""
    fixed = validate_forecast(dict(order.forecast(models['order_106'], base, prediction_at=prediction_at, full=False),
                                   inputs_as_of=base['context_as_of']))
    auxiliary = models['back_auxiliary']
    require(auxiliary.to_dict()['model_sha256'] == AUXILIARY_MODEL_SHA256, 'BACK_THIRD_AUXILIARY_PIN')
    card = comparison.card_features(base)
    coefficients = np.asarray(models['coefficients'])
    offsets = transition_features(base, card)[:, :, :len(coefficients)] @ coefficients
    cars = [rider['car'] for rider in base['riders']]
    third_only = adjust_thirds(_market(fixed), cars, offsets, auxiliary_probabilities(auxiliary, card))
    forecasts = dict(order_106=fixed)
    for arm, joint in zip(('third_back_uniform', 'third_back_predicted'), third_only, strict=True):
        tickets = [dict(cars=list(ticket), probability=mass) for ticket, mass in joint.items()]
        forecast = validate_forecast(dict(fixed, model_sha256=MODEL_SHA256[arm], trifectas=tickets))
        _require_preserved_exactas(fixed, forecast, joint)
        forecasts[arm] = forecast
    return forecasts


def validate_arms(arms):
    """Verify common source, original input time, calculation time and the unchanged exactas."""
    checked = comparison.validate_arms(arms, pins=ARM_PINS, separate_input_clock=True)
    for rid, frozen in checked['order_106'].items():
        feature_sha = checked_sha(frozen['feature_input_sha256'])
        require(arms['order_106'][rid]['exactas'] == frozen['exactas'], 'BACK_THIRD_EXACTAS_CHANGED')
        for arm in ('third_back_uniform', 'third_back_predicted'):
            adjusted = checked[arm][rid]
            require(clock(frozen['prediction_at']) == clock(adjusted['prediction_at']),
                    'BACK_THIRD_COMMON_CALCULATION_CLOCK')
            require(adjusted['feature_input_sha256'] == feature_sha, 'BACK_THIRD_SHARED_FEATURES')
            require(arms[arm][rid]['exactas'] == frozen['exactas'], 'BACK_THIRD_EXACTAS_CHANGED')
            _require_preserved_exactas(frozen, adjusted, _market(adjusted))
    return checked


def score(arms, outcomes):
    return comparison.score(validate_arms(arms), outcomes, pins=ARM_PINS, separate_input_clock=True)
