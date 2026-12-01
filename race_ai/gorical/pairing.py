"""Bind comparable probability laws to a single authenticated prospective input."""

from itertools import permutations
from math import fsum, isclose, isfinite
import re

from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .official import T15


SCHEMA = 'GORICAL_MATCHED_OFFICIAL_INPUTS_V1'
ARMS = ('dt_r1', 'codex', 'gorione')
_INPUT_KEYS = ('race_id', 'cutoff_at', 'input_at', 'archive_commit', 'source_record_sha256')
_SOURCE_KEYS = frozenset(('normalized_card_sha256', 'source_attestation_sha256', 'official_origin_sha256',
                         'history_snapshot_sha256', 'history_receipt_sha256', 'history_races'))
_MODEL_KEYS = frozenset(('model_id', 'model_sha256', 'model_file_sha256', 'feature_input_sha256',
                        'trifecta', 'exacta'))
_RECORD_KEYS = frozenset(('schema', 'information', 'prediction_at', 'gorical_forecast_sha256',
                         'models', 'comparison_sha256'))


def _need(ok, reason):
    if not ok:
        raise ValueError('GORICAL_MATCHED_' + reason)


def _complete_market(law, expected):
    return (isinstance(law, dict) and law.keys() == expected
            and all(type(p) in (int, float) and isfinite(p) and 0 <= p <= 1 for p in law.values())
            and isclose(fsum(law.values()), 1, rel_tol=0, abs_tol=1e-9))


def make_matched_inputs(payload, source_proof, models, prediction_at):
    information = {key: payload[key] for key in _INPUT_KEYS}
    information.update(source_proof)
    contents = dict(schema=SCHEMA, information=information, prediction_at=prediction_at,
                    gorical_forecast_sha256=payload['forecast_sha256'], models=models)
    comparison = dict(contents, comparison_sha256=digest(contents))
    _checked_comparison(payload, comparison)
    return comparison


def checked_matched_models(payload):
    if 'matched_inputs' not in payload:
        return {}
    return _checked_comparison(payload, payload['matched_inputs'])


def _checked_comparison(payload, comparison):
    _need(isinstance(comparison, dict) and comparison.keys() == _RECORD_KEYS
          and comparison['schema'] == SCHEMA, 'SCHEMA')
    information = comparison['information']
    _need(isinstance(information, dict) and information.keys() == _SOURCE_KEYS.union(_INPUT_KEYS)
          and all(information[key] == payload[key] for key in _INPUT_KEYS)
          and comparison['gorical_forecast_sha256'] == payload['forecast_sha256'], 'INPUT_BINDING')
    for key in ('normalized_card_sha256', 'source_attestation_sha256', 'official_origin_sha256',
                'history_snapshot_sha256'):
        checked_sha(information[key])
    count, history_receipt = information['history_races'], information['history_receipt_sha256']
    _need(type(count) is int and count >= 0 and (history_receipt is not None) == (count > 0), 'HISTORY_BINDING')
    if history_receipt is not None:
        checked_sha(history_receipt)
    _need(clock(payload['source_read_at']) <= clock(comparison['prediction_at'])
          <= clock(payload['seal_started_at']) < clock(payload['cutoff_at']) - T15,
          'PREDICTION_CLOCK')
    parts = {key: value for key, value in comparison.items() if key != 'comparison_sha256'}
    _need(digest(parts) == comparison['comparison_sha256'], 'ENVELOPE_DIGEST')
    forecast = payload['forecast']
    cars = set(forecast['marginals'])
    _need(3 <= len(cars) <= 9 and all(isinstance(car, str) and re.fullmatch('[1-9]', car) for car in cars), 'FIELD')
    markets = {name: {'-'.join(order) for order in permutations(cars, size)}
               for name, size in (('trifecta', 3), ('exacta', 2))}
    _need(all(_complete_market(forecast[name], expected) for name, expected in markets.items()), 'GORICAL_LAW')
    models = comparison['models']
    _need(isinstance(models, dict) and models and models.keys() <= set(ARMS), 'MODELS')
    for model in models.values():
        _need(isinstance(model, dict) and model.keys() == _MODEL_KEYS
              and isinstance(model['model_id'], str) and re.fullmatch('[A-Za-z0-9._-]{1,100}', model['model_id']),
              'MODEL')
        for key in ('model_sha256', 'model_file_sha256', 'feature_input_sha256'):
            checked_sha(model[key])
        _need(all(_complete_market(model[name], expected) for name, expected in markets.items()), 'MODEL_LAW')
    if 'gorione' in models:
        from research.chatgpt_dt_r1 import gorione, public_shortlists

        model = models['gorione']
        _need('dt_r1' in models and payload['day_jst'] >= gorione.FIRST_DAY
              and models['dt_r1']['model_id'] == public_shortlists.MODEL
              and models['dt_r1']['model_sha256'] == public_shortlists.MODEL_SHA
              and model['model_id'] == public_shortlists.MODEL
              and model['model_sha256'] == gorione.MODEL_SHA
              and model['model_file_sha256'] == gorione.MODEL_FILE_SHA
              and model['feature_input_sha256'] == models['dt_r1']['feature_input_sha256'],
              'GORIONE_BINDING')
    return models
