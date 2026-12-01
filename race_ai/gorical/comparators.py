"""Private matched-input inference through the existing fixed comparator engines."""

from datetime import timedelta
from multiprocessing import get_context
import os
from pathlib import Path

from research.chatgpt_dt_r1 import codex_future_candidate, gorione, official_inputs
from research.chatgpt_dt_r1.abilities import augment_abilities
from research.chatgpt_dt_r1.agari import augment_agari
from research.chatgpt_dt_r1.context import augment_features
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.pipeline import forecast_row
from research.chatgpt_dt_r1.policy import (
    check_race_day, checked_cars, checked_sha, clock, digest, require, validate_forecast,
)
from scripts import keirin_dt_r1_future_shadow as dt_shadow


_MARGIN = timedelta(minutes=15)
_GORIONE_CIPHER = Path('config/keirin-gorione-20261130.sealed.json')
_IDENTITY = ('model_id', 'model_sha256', 'model_file_sha256')
_ADMISSION_FIELDS = frozenset((
    'source_attestation_sha256', 'source_verified_at', 'source_available_at_verified',
    'source_admission_status', 'pre_cutoff_authenticated', 'source_proof',
))


def load_comparators(repo, private_pem, day):
    """Load only the existing frozen weights, holding unavailable arms independently."""
    loaded = {}
    loaders = {
        'dt_r1': lambda: dt_shadow.load_frozen(repo),
        'codex': lambda: codex_future_candidate.load_frozen(repo, private_pem, day),
    }
    for name, load in loaders.items():
        try:
            model = load()
        except Exception:
            # An optional model/key/native-runtime failure must not stop an
            # independent arm or expose material from the protected loader.
            continue
        if model is not None:
            loaded[name] = model
    return loaded


def _shared_inputs(payload, original, meta, target, input_at, prediction_at):
    day, race_id, cutoff_at = (target[key] for key in ('day', 'race_id', 'cutoff_at'))
    for value in (cutoff_at, input_at, prediction_at):
        check_race_day(day, value)
    at, started, cutoff = map(clock, (input_at, prediction_at, cutoff_at))
    snapshot, proof = original['snapshot'], original['origin_receipts']['baseline_origin']
    require(
        race_id == payload['race_id'] == original['race_id'] == meta['race_id'] == snapshot['race_id']
        and day == payload['day_jst'] == original['day_jst']
        and cutoff == clock(meta['cutoff_at']) == clock(snapshot['published_cutoff_at'])
        and clock(target['context_as_of']) == at
        and max(clock(meta['observed_at']), clock(target['source_verified_at'])) <= at <= started <= cutoff - _MARGIN,
        'GORICAL_COMPARATOR_SOURCE_OR_CLOCK',
    )
    source = target['source_proof']
    require(
        target.get('cohort') == 'prospective' and target.get('source_admission_status') == 'ADMITTED'
        and target.get('pre_cutoff_authenticated') is True and target.get('source_available_at_verified') is True
        and target.get('top3') is None and target.get('finish') is None and not target.get('result_rows')
        and source['origin_receipt_sha256'] == checked_sha(proof['evidence_sha256'])
        and clock(proof['latest_server_evidence_at']) == clock(target['source_verified_at'])
        and source['baseline_cipher_sha256'] == checked_sha(meta['baseline_cipher_sha256'])
        == original['baseline_cipher_sha256'] == payload['baseline_cipher_sha256']
        and source['source_receipt_sha256'] == checked_sha(target['source_attestation_sha256'])
        and input_digest(target) == checked_sha(target['input_sha256']),
        'GORICAL_COMPARATOR_SOURCE_BINDING',
    )
    # Recheck the exact already-admitted request, without reparsing the
    # official card for DT-R1 or opening another archive or source.
    request = dict(schema=official_inputs.SOURCE_SCHEMA, prediction_at=target['context_as_of'],
                   **official_inputs.source_projection(payload, original),
                   normalized_input={key: value for key, value in target.items() if key not in _ADMISSION_FIELDS})
    require(digest(request) == checked_sha(source['input_payload_sha256']),
            'GORICAL_COMPARATOR_SOURCE_REQUEST_BINDING')
    cars = sorted(checked_cars([rider['car'] for rider in target['riders']]))
    require(3 <= len(cars) <= 9, 'GORICAL_COMPARATOR_FIELD')
    return cars


def _dt_r1(candidate, target, history_args, prediction_at):
    trained, venues = candidate
    # The history proof includes the exact original input-clock representation.
    at = target['context_as_of']
    row = official_inputs._prepare_verified_target(target, prediction_at=at, **history_args)
    require(all(clock(venue.retrieved_at) <= clock(at) for venue in venues.records),
            'GORICAL_COMPARATOR_DT_CONTEXT_FROM_FUTURE')
    row = augment_abilities(augment_agari(augment_features(
        [row], venue_store=venues, as_of=at, allow_current_geometry_assumption=False
    )))[0]
    require(tuple(row['feature_names']) == trained.feature_names and row['features'].shape[1] == 462,
            'GORICAL_COMPARATOR_DT_FEATURE_SCHEMA')
    return row, forecast_row(trained, row, prediction_at=prediction_at), dt_shadow.shadow_identity()


def _codex(candidate, payload, original, meta, target, prediction_at):
    row = codex_future_candidate.project(
        payload, original, day=target['day'], cutoff_at=target['cutoff_at'],
        input_at=target['context_as_of'], original_meta=meta, input_sha256=target['input_sha256'],
    )
    forecast = codex_future_candidate.forecast(candidate, row, generated_or_started_at=prediction_at)
    return row, forecast, codex_future_candidate.model_identity()


def _compact(row, native_forecast, identity, target, prediction_at, cars):
    forecast = validate_forecast(native_forecast)
    require(
        forecast['status'] == 'READY'
        and forecast['cohort'] == 'prospective' and forecast['race_id'] == target['race_id']
        and forecast['day'] == target['day'] and forecast['starters'] == cars
        and forecast['input_sha256'] == row['input_sha256'] == target['input_sha256']
        and forecast['source_attestation_sha256'] == checked_sha(row['source_attestation_sha256'])
        and clock(forecast['prediction_at']) == clock(prediction_at)
        and clock(forecast['cutoff_at']) == clock(target['cutoff_at'])
        and forecast['feature_input_sha256'] == checked_sha(row['feature_input_sha256'])
        and forecast['model_id'] == identity['model_id']
        and forecast['model_sha256'] == checked_sha(identity['model_sha256'])
        and forecast.get('model_file_sha256', identity['model_file_sha256'])
        == checked_sha(identity['model_file_sha256']),
        'GORICAL_COMPARATOR_FORECAST_BINDING',
    )
    result = {key: identity[key] for key in _IDENTITY}
    result['feature_input_sha256'] = forecast['feature_input_sha256']
    for name in ('trifecta', 'exacta'):
        result[name] = {'-'.join(map(str, record['cars'])): record['probability']
                        for record in sorted(forecast[name + 's'], key=lambda record: record['cars'])}
    return result


def predict_comparators(comparators, *, payload, original, original_meta, target,
                        history_args, input_at, prediction_at):
    """Compute matching protected laws. The native Codex arm uses the card only."""
    if not comparators:
        return {}
    try:
        cars = _shared_inputs(payload, original, original_meta, target, input_at, prediction_at)
    except (KeyError, TypeError, ValueError):
        return {}
    predictions = {}
    for name in ('dt_r1', 'codex'):
        if name not in comparators:
            continue
        try:
            if name == 'dt_r1':
                row, forecast, identity = _dt_r1(comparators[name], target, history_args, prediction_at)
            else:
                row, forecast, identity = _codex(
                    comparators[name], payload, original, original_meta, target, prediction_at
                )
            predictions[name] = _compact(row, forecast, identity, target, prediction_at, cars)
        except Exception:
            # Existing inference/native errors hold only the optional arm.
            continue
    return predictions


def _gorione_forecast(repo, private_pem, day, inputs, input_at, prediction_at, dt_feature_sha256):
    target = inputs['target']
    require(target['day'] == day and day >= gorione.FIRST_DAY
            and clock(prediction_at) < clock(target['cutoff_at']) - _MARGIN,
            'GORICAL_GORIONE_DAY_OR_CLOCK')
    cars = _shared_inputs(inputs['payload'], inputs['original'], inputs['original_meta'], target,
                          input_at, prediction_at)
    dt = dt_shadow.load_frozen(repo)
    # This reconstructed DT-R1 law carries the source clock for the native
    # feature gate; only the forecast at the observed start is returned.
    row, reference, dt_identity = _dt_r1(dt, target, inputs['history_args'], input_at)
    require(row['feature_input_sha256'] == checked_sha(dt_feature_sha256),
            'GORICAL_GORIONE_FROZEN_DT_FEATURES')
    model = gorione.load_encrypted_model(Path(repo) / _GORIONE_CIPHER, private_pem)
    require(model.feature_names == dt[0].feature_names, 'GORICAL_GORIONE_FEATURE_SCHEMA')
    forecast = gorione.predict(model, row, reference, prediction_at=prediction_at)
    race_id = target['race_id']
    native = gorione.checked_arms({race_id: reference}, {race_id: forecast})[gorione.MODEL][race_id]
    identity = dict(model_id=dt_identity['model_id'], model_sha256=gorione.MODEL_SHA,
                    model_file_sha256=gorione.MODEL_FILE_SHA)
    return _compact(row, native, identity, target, prediction_at, cars)


def _silence_worker():
    with open(os.devnull, 'wb') as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)


def _compare_in_worker(output, repo, private_pem, day, inputs, input_at, prediction_at):
    _silence_worker()
    with output:
        models = load_comparators(repo, private_pem, day)
        forecasts = predict_comparators(models, **inputs, input_at=input_at, prediction_at=prediction_at)
        output.send((tuple(models), forecasts))


def _gorione_in_worker(output, *args):
    _silence_worker()
    with output:
        try:
            forecast = _gorione_forecast(*args)
        except Exception:
            return
        output.send((('gorione',), {'gorione': forecast}))


def _bounded_worker(target, args, timeout):
    # Spawn an isolated process so a native runtime that stalls can be stopped
    # before it consumes the independent P1 sealing time.
    context = get_context('spawn')
    receive, send = context.Pipe(duplex=False)
    with receive, send:
        worker = context.Process(target=target, args=(send, *args), daemon=True)
        worker.start()
        send.close()
        try:
            if not receive.poll(timeout):
                raise TimeoutError('GORICAL_COMPARATOR_COMPUTE_BUDGET')
            return receive.recv()
        except EOFError:
            return (), {}
        finally:
            worker.join(timeout=0.15)
            if worker.is_alive():
                worker.kill()
                worker.join(timeout=1)
            if not worker.is_alive():
                worker.close()


def compare_with_budget(repo, private_pem, day, inputs, input_at, prediction_at):
    """Pass verified material through a local pipe; never write decrypted inputs."""
    args = (repo, private_pem, day, inputs, input_at, prediction_at)
    loaded, forecasts = _bounded_worker(_compare_in_worker, args, 25)
    if 'dt_r1' not in forecasts or day < gorione.FIRST_DAY:
        return loaded, forecasts
    try:
        more, candidate = _bounded_worker(_gorione_in_worker,
                                          (*args, forecasts['dt_r1']['feature_input_sha256']), 12)
    except Exception:
        # A GORIONE worker failure must preserve the earlier certified arms.
        return loaded, forecasts
    return loaded + more, {**forecasts, **candidate}
