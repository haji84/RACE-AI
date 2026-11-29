"""Authenticated prospective adapter for the fixed 106-feature order-only arm."""
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path

import numpy as np

from . import official_inputs
from .data import input_digest
from .features import FEATURE_INDEX, FEATURE_NAMES
from .model import MODEL_ID, RankModel
from .official_history import LOOKBACK_DAYS
from .pipeline import forecast_row
from .policy import checked_day, clock, require, validate_forecast


MODEL_FILE = Path('research/chatgpt_dt_r1/evidence/20261128-engine-history-followup/line-order-only-candidate.json')
MODEL_FILE_SHA = '0979984ac363a0caff20f51cfd06d2653622e073f2e33ad869e67881a5e71eae'
MODEL_SHA = '293e3a99dc6a870cc38ec22b57aec3853c77fca3064df81e5bcddcee79d13ac0'
FEATURE_COUNT = 106
PREFIX_TRIAL_POLICY = 'dt-r1-best-exacta-then-third-v1'
ROLE_COLUMNS = tuple(FEATURE_INDEX[name] for name in ('line_role_attack', 'line_role_follow', 'line_role_flexible'))


def model_identity():
    return dict(model_id=MODEL_ID, model_sha256=MODEL_SHA, model_file_sha256=MODEL_FILE_SHA,
                venue_file_sha256=None, feature_count=FEATURE_COUNT)


def _check_model(trained):
    require(type(trained) is RankModel and trained.feature_names == FEATURE_NAMES and
            len(trained.feature_names) == FEATURE_COUNT and trained.to_dict()['model_sha256'] == MODEL_SHA,
            'DT_R1_ORDER_ONLY_MODEL_IDENTITY')


def load_frozen(repo):
    """Verify the candidate's bytes and internal hash without opening any sidecars."""
    path = Path(repo) / MODEL_FILE
    try:
        require(path.is_file() and not path.is_symlink(), 'DT_R1_ORDER_ONLY_MODEL_PATH')
        raw = path.read_bytes()
        require(sha256(raw).hexdigest() == MODEL_FILE_SHA, 'DT_R1_ORDER_ONLY_MODEL_FILE_SHA')
        model = RankModel.from_dict(json.loads(raw))
        _check_model(model)
        return model
    except (OSError, TypeError, ValueError, KeyError):
        raise ValueError('DT_R1_ORDER_ONLY_MODEL_UNVERIFIED') from None


def _check_projection(row):
    require(row.get('source_projection_schema') == official_inputs.SCHEMA and
            row.get('source_admission_status') == 'ADMITTED' and row.get('source_available_at_verified') is True and
            row.get('pre_cutoff_authenticated') is True and row.get('cohort') == 'prospective' and
            row.get('result_status') == 'PENDING' and row.get('result_rows') == [] and
            row.get('top3') is None and row.get('finish') is None and
            row.get('official_result_authenticated') is False and
            row.get('cutoff_at') == row.get('published_cutoff_at') and
            row.get('input_sha256') == input_digest(row), 'DT_R1_ORDER_ONLY_SOURCE_PROJECTION')
    riders, features = row['riders'], row['features']
    require(tuple(row['feature_names']) == FEATURE_NAMES and isinstance(features, np.ndarray) and
            features.shape == (len(riders), FEATURE_COUNT) and row.get('feature_status') == 'READY',
            'DT_R1_ORDER_ONLY_FEATURE_SCHEMA')
    require(all(rider.get('published_line_role') is None for rider in riders) and
            np.all(features[:, ROLE_COLUMNS] == 0.) and
            np.all(features[:, FEATURE_INDEX['line_role_unknown']] == 1.), 'DT_R1_ORDER_ONLY_ROLE_INPUT')
    groups = row.get('line_groups')
    require(groups == (row.get('published_line_groups') if row.get('lines_known') else []),
            'DT_R1_ORDER_ONLY_PUBLISHED_ORDER')


def prepare(payload, original, *, prediction_at, source_verifier, history_records=(), history_verifier=None):
    """Prepare exactly the official base row with the baseline's seven-day history."""
    history = tuple(history_records)
    day = checked_day(original['day_jst'])
    earliest = day - timedelta(days=LOOKBACK_DAYS)
    require(all(earliest <= checked_day(item.get('day')) < day for item in history),
            'DT_R1_ORDER_ONLY_HISTORY_WINDOW')
    row = official_inputs.prepare(payload, original, prediction_at=prediction_at, source_verifier=source_verifier,
                                  history_records=history, history_verifier=history_verifier)
    _check_projection(row)
    return row


def forecast(trained, row, *, prediction_at, full=False):
    """Forecast from the authenticated 106-column row and existing clock/model gates."""
    _check_model(trained)
    _check_projection(row)
    require(clock(row.get('source_verified_at')) <= clock(row.get('context_as_of')) <= clock(prediction_at),
            'DT_R1_ORDER_ONLY_INPUT_CLOCK')
    result = forecast_row(trained, row, prediction_at=prediction_at, full=full)
    validate_forecast(result)
    return result


def prefix_trial(forecast):
    """Bind one paired research choice to the same complete, checked distribution."""
    checked = validate_forecast(forecast)
    exacta = checked['exactas'][0]['cars']
    trifectas = checked['trifectas']
    within_prefix = next(ticket for ticket in trifectas if ticket['cars'][:2] == exacta)
    return dict(policy=PREFIX_TRIAL_POLICY, joint_best=trifectas[0]['cars'],
                exacta_first=within_prefix['cars'])
