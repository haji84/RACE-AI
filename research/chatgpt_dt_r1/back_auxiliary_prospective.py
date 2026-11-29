"""Compare two archived eight-input fits on the current DT-R1's official cards."""

from itertools import combinations

import numpy as np

from race_ai.keirin_official_run_history import decrypt_evidence
from .features import FEATURE_INDEX, FEATURE_NAMES, _bind_feature_input
from .model import RankModel, _verify_feature_binding
from .official_tactics_input_audit import CARD_COLUMNS
from .pipeline import _result_key, forecast_row, summarize_predictions
from .policy import checked_sha, clock, validate_forecast
from .public_shortlists import MODEL, MODEL_SHA


MODEL_SHA256 = {
    'direct': '5770c29dc4c05af4579c3ddfb335d9bd0de695c5c4bf43df401a8385e822c39f',
    'back_auxiliary': '342baa5a36e19694194729a50b7f556d4f109c790cae42267b2886ad1e2656ea',
}
ARM_PINS = {'frozen_dt_r1': MODEL_SHA, **MODEL_SHA256}
FIT_COMMIT = '8c7c2e38c01822e0e363bbfaf12fd324c3342975'
WEIGHT_SCHEMA = 'DT_R1_ARCHIVED_BACK_AUXILIARY_WEIGHTS_V1'
WEIGHT_DAY = '2026-11-30'
WEIGHT_FILE = 'research/chatgpt_dt_r1/evidence/20261130-back-auxiliary-prospective/research-models.sealed.json'
RESULT_STATUSES = frozenset(('VERIFIED_NORMAL', 'NO_SAVED_OFFICIAL_ORIGINAL', 'MISSING_SAVED_RESULT',
    'OFFICIAL_CANCELLED', 'OFFICIAL_REFUND', 'NON_UNIQUE_TOP3', 'RESULT_REPLAY_UNVERIFIED'))


def load_models(repo, private):
    packet = decrypt_evidence((repo / WEIGHT_FILE).read_bytes(), private)
    artifacts = packet['models']
    if (packet != dict(schema=WEIGHT_SCHEMA, day_jst=WEIGHT_DAY, models=artifacts,
            safe_report=dict(day_jst=WEIGHT_DAY, fit_commit=FIT_COMMIT, models=MODEL_SHA256)) or
            artifacts.keys() != MODEL_SHA256.keys()):
        raise ValueError('BACK_AUXILIARY_WEIGHT_PACKET_INVALID')
    models = {}
    for arm, expected in MODEL_SHA256.items():
        artifact = artifacts[arm]
        model = RankModel.from_dict(artifact)
        if (artifact['model_sha256'] != expected or model.to_dict()['model_sha256'] != expected or
                model.feature_names != CARD_COLUMNS):
            raise ValueError('BACK_AUXILIARY_MODEL_PIN_CHANGED')
        models[arm] = model
    return models


def card_features(row):
    """Project the exact columns and line-front gap used in the archived fit."""
    _verify_feature_binding(row, required=True)
    if tuple(row['feature_names']) != FEATURE_NAMES or row['feature_status'] != 'READY':
        raise ValueError('BACK_AUXILIARY_BASE_CARD_REQUIRED')
    features = row['features']
    gap = np.zeros(len(row['riders']))
    if row['lines_known'] and len(row['line_groups']) > 1:
        by_car = {rider['car']: index for index, rider in enumerate(row['riders'])}
        fronts = [by_car[group[0]] for group in row['line_groups']]
        if all(features[index, FEATURE_INDEX['points_missing']] == 0 for index in fronts):
            points = features[:, FEATURE_INDEX['points_relative']]
            for group, front in zip(row['line_groups'], fronts, strict=True):
                rival = max(points[index] for index in fronts if index != front)
                gap[[by_car[car] for car in group]] = rival - points[front]
    base = features[:, [FEATURE_INDEX[name] for name in CARD_COLUMNS[:-1]]]
    return _bind_feature_input(dict(row, features=np.column_stack((base, gap)), feature_names=CARD_COLUMNS))


def predict(models, row, *, prediction_at):
    if (row.get('cohort') != 'prospective' or not row.get('source_attestation_sha256') or
            any(row.get(key) for key in ('finish', 'top3', 'result_rows')) or
            clock(row['context_as_of']) != clock(prediction_at)):
        raise ValueError('BACK_AUXILIARY_BLIND_OFFICIAL_CARD_REQUIRED')
    card = card_features(row)
    forecasts = {arm: validate_forecast(forecast_row(models[arm], card, prediction_at=prediction_at))
                 for arm in MODEL_SHA256}
    if any(forecast['model_sha256'] != MODEL_SHA256[arm] for arm, forecast in forecasts.items()):
        raise ValueError('BACK_AUXILIARY_FORECAST_MODEL_PIN_CHANGED')
    return forecasts


def validate_arms(arms, *, pins=ARM_PINS, separate_input_clock=False):
    """Bind every forecast to the same card, observation clock and starter list."""
    if arms.keys() != pins.keys():
        raise ValueError('BACK_AUXILIARY_ARMS_REQUIRED')
    baseline = arms['frozen_dt_r1']
    if not baseline or any(forecasts.keys() != baseline.keys() for forecasts in arms.values()):
        raise ValueError('BACK_AUXILIARY_COMMON_FORECASTS_REQUIRED')
    validated = {arm: {rid: validate_forecast(forecast) for rid, forecast in forecasts.items()}
                 for arm, forecasts in arms.items()}
    for rid, frozen in validated['frozen_dt_r1'].items():
        for arm, forecasts in validated.items():
            other = forecasts[rid]
            input_at = (other.get('inputs_as_of') if separate_input_clock and arm != 'frozen_dt_r1'
                        else other['prediction_at'])
            if (other['race_id'] != rid or other['cohort'] != 'prospective' or other['model_id'] != MODEL or
                    other['model_sha256'] != pins[arm] or any(other[key] != frozen[key] for key in
                    ('day', 'input_sha256', 'source_attestation_sha256', 'starters')) or
                    clock(input_at) != clock(frozen['prediction_at']) or clock(input_at) > clock(other['prediction_at']) or
                    clock(other['cutoff_at']) != clock(frozen['cutoff_at'])):
                raise ValueError('BACK_AUXILIARY_COMMON_INPUT_REQUIRED')
        checked_sha(frozen['source_attestation_sha256'])
    return validated


def _paired_top1(arms, common, pins):
    labels = {(True, True): 'both_hit', (True, False): 'candidate_only',
              (False, True): 'comparator_only', (False, False): 'both_miss'}
    out = {}
    for comparator, candidate in combinations(pins, 2):
        metrics = {}
        for market, count in (('trifecta', 3), ('exacta', 2)):
            cells = dict.fromkeys(labels.values(), 0)
            for rid, target in common.items():
                picked = [arms[arm][rid][market + 's'][0]['cars'] == target[:count]
                          for arm in (candidate, comparator)]
                cells[labels[tuple(picked)]] += 1
            metrics[market] = cells
        out[f'{candidate}_minus_{comparator}'] = metrics
    return out


def score(arms, outcomes, *, pins=ARM_PINS, separate_input_clock=False):
    validated = validate_arms(arms, pins=pins, separate_input_clock=separate_input_clock)
    baseline = validated['frozen_dt_r1']
    days = {forecast['day'] for forecast in baseline.values()}
    rows, common = {}, {}
    for outcome in outcomes:
        rid, status = outcome['race_id'], outcome['result_status']
        if rid in rows or outcome['day'] not in days or status not in RESULT_STATUSES:
            raise ValueError('BACK_AUXILIARY_OUTCOME_IDENTITY_INVALID')
        row = rows[rid] = dict(race_id=rid, result_status=status)
        if status == 'VERIFIED_NORMAL':
            truth = _result_key(outcome)
            if truth is None or (rid in baseline and not set(truth) <= set(baseline[rid]['starters'])):
                raise ValueError('BACK_AUXILIARY_OFFICIAL_FINISH_INVALID')
            row['top3'] = list(truth)
            if rid in baseline:
                common[rid] = row['top3']
                row['input_sha256'] = baseline[rid]['input_sha256']
    if len(days) != 1 or not baseline.keys() <= rows.keys():
        raise ValueError('BACK_AUXILIARY_OUTCOME_REGISTRY_REQUIRED')
    scores = {arm: summarize_predictions(forecasts.values(), list(rows.values()))
              for arm, forecasts in validated.items()}
    return dict(registered_races=len(rows), official_scorable=scores['frozen_dt_r1']['evaluable'],
        common_scorable=len(common), arms=scores, paired_top1=_paired_top1(validated, common, pins))
