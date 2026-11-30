"""Read the two archived DT-R1 fits for a matched official-card study."""
from hashlib import sha256

import numpy as np

from race_ai.keirin_official_run_history import decrypt_evidence

from . import back_auxiliary_prospective as comparison
from .features import FEATURE_NAMES, _bind_feature_input
from .model import RankModel
from .official_line_relationships import LINE_RELATIONSHIP_NAMES
from .pipeline import forecast_row
from .policy import clock, require, validate_forecast
from .public_shortlists import MODEL_SHA as PUBLISHED_SHA


ARCHIVE_SCHEMA = 'dt-r1-archived-line-research-model-v1'
ARCHIVE_COMMIT = '7651704959b041527a6d9ac70f28b221d1f8aa51'
ARTIFACTS = {
    'two_year_106': (
        'research/chatgpt_dt_r1/evidence/20261129-two-year-line-training/two-year-line-model.sealed.json',
        'bf1defc9bab2744694ca7a5011951a8013245018864c9184d0e4fc90c81899f7',
        '1716deb9ff1abf28c3735e3a262c2935862bdeb73b2fcf768613d0d640273f13'),
    'line_113': (
        'research/chatgpt_dt_r1/evidence/20261129-rider-line-relationships/relationship-model.sealed.json',
        'dcb7bcf380c96ab7b8eb4bf7f512897d284f22c89d5deefc4feba08d625a346d',
        '146bff3530c48fb8deff3f0246f22950e0c468537489ddb20ec38e00d16b7117'),
}
MODEL_SHA256 = dict(two_year_106=ARTIFACTS['two_year_106'][2], line_113_zero=ARTIFACTS['line_113'][2],
                    line_113=ARTIFACTS['line_113'][2])
ARM_PINS = dict(frozen_dt_r1=PUBLISHED_SHA, **MODEL_SHA256)
RELATIONSHIP_FEATURES = FEATURE_NAMES + LINE_RELATIONSHIP_NAMES
SUPPORT_TYPES = ('role', 'teammate', 'adjacent')
MODEL_HOLD_REASONS = frozenset((
    'FEATURE_SCHEMA_MISMATCH', 'FINITE_FEATURE_MATRIX_REQUIRED', 'FEATURE_INPUT_HASH_REQUIRED',
    'FEATURE_INPUT_HASH_INVALID', 'FEATURE_INPUT_HASH_MISMATCH', 'TEMPERATURE_INVALID',
    'RETIRED_FULL_LAP_WEIGHT_NONZERO_RETRAIN_REQUIRED', 'VALID_ROSTER_REQUIRED',
))


def load_models(repo, private):
    """Verify ciphertexts and exact feature/model identities in the owner runtime."""
    models = {}
    for arm, (path, cipher_sha, model_sha) in ARTIFACTS.items():
        file = repo / path
        require(file.is_file() and not file.is_symlink(), 'LINE_RELATIONSHIP_WEIGHT_PATH')
        raw = file.read_bytes()
        require(sha256(raw).hexdigest() == cipher_sha, 'LINE_RELATIONSHIP_WEIGHT_CIPHERTEXT')
        document = decrypt_evidence(raw, private)
        receipt = dict(day_jst='2026-11-29', scope=ARCHIVE_SCHEMA, model_sha256=model_sha)
        require(type(document) is dict and set(document) == {'day_jst', 'schema', 'safe_report', 'model'} and
                document['day_jst'] == '2026-11-29' and document['schema'] == ARCHIVE_SCHEMA and
                document['safe_report'] == receipt, 'LINE_RELATIONSHIP_WEIGHT_RECEIPT')
        model = RankModel.from_dict(document['model'])
        names = FEATURE_NAMES if arm == 'two_year_106' else RELATIONSHIP_FEATURES
        require(model.feature_names == names and model.to_dict()['model_sha256'] == model_sha and
                model.fit_meta['training_last_day'] < '2026-01-01', 'LINE_RELATIONSHIP_MODEL_IDENTITY')
        models[arm] = model
    return models


def predict(models, base, enriched, *, prediction_at):
    """Apply the fitted 113 columns both with measured support and with the seven columns masked."""
    require(base['cohort'] == 'prospective' and enriched['cohort'] == 'prospective' and
            base['result_rows'] == enriched['result_rows'] == [] and
            base['top3'] is None and enriched['top3'] is None and
            base['finish'] is None and enriched['finish'] is None and
            base['context_as_of'] == enriched['context_as_of'] and
            clock(base['context_as_of']) <= clock(prediction_at) and
            tuple(base['feature_names']) == FEATURE_NAMES and tuple(enriched['feature_names']) == RELATIONSHIP_FEATURES and
            np.array_equal(base['features'], enriched['features'][:, :len(FEATURE_NAMES)]),
            'LINE_RELATIONSHIP_PAIRED_CARD_INPUT')
    features = enriched['features'].copy()
    features[:, len(FEATURE_NAMES):] = 0.
    masked = _bind_feature_input(dict(enriched, features=features))
    rows = dict(two_year_106=base, line_113_zero=masked, line_113=enriched)
    forecasts = {}
    for arm, row in rows.items():
        model = models['two_year_106' if arm == 'two_year_106' else 'line_113']
        forecast = forecast_row(model, row, prediction_at=prediction_at)
        if forecast['status'] == 'HOLD':
            reason = forecast['reason']
            raise ValueError(reason if reason in MODEL_HOLD_REASONS else 'FORECAST_HOLD')
        forecast = validate_forecast(dict(forecast, inputs_as_of=base['context_as_of']))
        require(forecast['model_sha256'] == MODEL_SHA256[arm], 'LINE_RELATIONSHIP_FORECAST_MODEL_IDENTITY')
        forecasts[arm] = forecast
    forecasts['line_113']['line_relationship_support'] = card_support(enriched)
    return forecasts


def card_support(enriched):
    samples = enriched['history_evidence']['line_relationship']['per_car_samples'].values()
    return {name: sum(row[name] > 0 for row in samples) for name in SUPPORT_TYPES}


def support_summary(cards):
    summary = dict(races=0, rider_rows=0, role_rows=0, teammate_rows=0, adjacent_rows=0,
                   races_with_teammate_history=0, races_with_adjacent_history=0)
    for field_size, support in cards:
        require(type(support) is dict and set(support) == set(SUPPORT_TYPES) and
                all(type(n) is int and 0 <= n <= field_size for n in support.values()) and
                support['adjacent'] <= support['teammate'], 'LINE_RELATIONSHIP_SUPPORT_RECEIPT')
        summary['races'] += 1
        summary['rider_rows'] += field_size
        for name, count in support.items():
            summary[name + '_rows'] += count
        summary['races_with_teammate_history'] += int(support['teammate'] > 0)
        summary['races_with_adjacent_history'] += int(support['adjacent'] > 0)
    return summary


def validate_arms(arms):
    checked = comparison.validate_arms(arms, pins=ARM_PINS, separate_input_clock=True)
    for rid, baseline in checked['two_year_106'].items():
        require(all(clock(forecasts[rid]['prediction_at']) == clock(baseline['prediction_at'])
                    for arm, forecasts in checked.items() if arm != 'frozen_dt_r1'),
                'LINE_RELATIONSHIP_COMMON_CALCULATION_CLOCK')
    return checked


def score(arms, outcomes):
    return comparison.score(validate_arms(arms), outcomes, pins=ARM_PINS, separate_input_clock=True)
