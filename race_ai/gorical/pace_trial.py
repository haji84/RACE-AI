"""Bind the registered final-pace research arm to an immutable P1 forecast."""

from datetime import datetime, timedelta
from itertools import permutations
from math import fsum, isclose
import re

from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from .model import (MAX_FINAL_LAP_SECONDS, MAX_FINAL_PACE_SCALE, MAX_HALF_LAP_SECONDS, MIN_FINAL_PACE_SCALE,
                    MODEL_VERSION, SimulationConfig, _bounded)
from .official import OfficialInputs, T15
from .pace_archive import FUTURE_SCHEMA, FUTURE_WINDOW_DAYS
from .pairing import _complete_market
from .replay import JST, seed_for


SCHEMA = 'GORICAL_PACE_SHADOW_TRIAL_V1'
_PHASES = ('GOAL', 'FINAL_BACK')
_PROBABILITIES = ('trifecta', 'exacta')
_TIMES = ('p10_seconds', 'mean_seconds', 'p90_seconds')
_TRIAL_KEYS = {
    'schema', 'registration_sha256', 'first_day', 'last_day', 'final_pace_scale',
    'gorical_forecast_sha256', 'prediction_at', 'baseline_half_lap_times', 'candidate', 'trial_sha256',
}
_INVALID = 'GORICAL_PACE_SHADOW_TRIAL_INVALID'


def _need(ok):
    if not ok:
        raise ValueError(_INVALID)


def _scale(value):
    scale = _bounded(value, MIN_FINAL_PACE_SCALE, MAX_FINAL_PACE_SCALE)
    _need(scale is not None and scale != 1.0)
    return scale


def _window(first_day, last_day, day):
    first, last = checked_day(first_day), checked_day(last_day)
    _need(last - first == timedelta(days=FUTURE_WINDOW_DAYS - 1) and first <= day <= last)
    return first


def _registration_fields(registration, day, at):
    _need(type(registration) is dict and registration.get('schema') == FUTURE_SCHEMA
          and registration.get('state') == 'REGISTERED_SHADOW'
          and registration.get('operational_model_changed') is False)
    first_day, last_day = registration['first_day'], registration['last_day']
    first = _window(first_day, last_day, day)
    sha = checked_sha(registration['evidence_sha256'])
    _need(sha == digest({key: value for key, value in registration.items() if key != 'evidence_sha256'})
          and clock(registration['registered_at']) <= at
          and clock(registration['registered_at']).astimezone(JST).date() < first)
    return dict(registration_sha256=sha, first_day=first_day, last_day=last_day,
                final_pace_scale=_scale(registration['final_pace_scale']))


def _primary(forecast, race_id, cutoff, input_at):
    _need(type(race_id) is str and re.fullmatch(r'20[0-9]{10}', race_id) is not None
          and race_id[:8] == cutoff.astimezone(JST).strftime('%Y%m%d')
          and forecast['schema'] == 'RACE_AI_GORICAL_DISTRIBUTION_V1'
          and forecast['race_id'] == race_id and forecast['model_version'] == MODEL_VERSION
          and type(forecast['seed']) is int and forecast['seed'] == seed_for(race_id)
          and clock(forecast['cutoff_at']) == cutoff and clock(forecast['inputs_as_of']) == input_at
          and digest(forecast['config']) == digest(SimulationConfig().forecast_config())
          and forecast['simulation']['trials'] == SimulationConfig().trials)
    checked_sha(forecast['input_sha256'])
    checked_sha(forecast['training_sha256'])
    cars = set(forecast['marginals'])
    _need(3 <= len(cars) <= 9 and all(type(car) is str and re.fullmatch('[1-9]', car) for car in cars))
    return cars


def check_half_lap_times(times, cars):
    """Validate private per-rider timing summaries for a complete field."""
    _check_lap_times(times, cars, MAX_HALF_LAP_SECONDS)


def check_final_lap_times(times, half_lap):
    """Validate a full lap measured in the same trials as the final half lap."""
    _need(type(half_lap) is dict and bool(half_lap))
    _check_lap_times(times, half_lap.keys(), MAX_FINAL_LAP_SECONDS)
    _need(all(row[field] > half_lap[car][field] for car, row in times.items() for field in _TIMES))


def check_early_half_lap_times(early, final_lap, half_lap):
    """Validate HOME-to-BACK summaries against both companion clocks."""
    _need(type(half_lap) is dict and bool(half_lap))
    check_half_lap_times(half_lap, half_lap.keys())
    check_final_lap_times(final_lap, half_lap)
    _check_lap_times(early, final_lap.keys(), MAX_FINAL_LAP_SECONDS)
    for car, segment in early.items():
        whole = final_lap[car]
        # Same-trial means are additive. Percentiles are not, although the
        # positive component cannot exceed the full lap at the same percentile.
        _need(isclose(segment['mean_seconds'] + half_lap[car]['mean_seconds'],
                      whole['mean_seconds'], rel_tol=0, abs_tol=1e-9)
              and all(segment[key] <= whole[key] for key in ('p10_seconds', 'p90_seconds')))


def _check_lap_times(times, cars, maximum):
    _need(type(times) is dict and times.keys() == cars)
    for row in times.values():
        _need(type(row) is dict and row.keys() == set(_TIMES))
        _need(all(type(value) in (int, float) and 0 < value <= maximum
                  for value in row.values()) and row['p10_seconds'] <= row['p90_seconds'])


def _laws(prediction, cars):
    for name, depth in zip(_PROBABILITIES, (3, 2), strict=True):
        _need(_complete_market(prediction[name], {'-'.join(row) for row in permutations(cars, depth)}))
    for phase in _PHASES:
        _need(_complete_market(prediction['phases'][phase]['leader'], cars))
    exacta, trifecta = (prediction[name] for name in ('exacta', 'trifecta'))
    for prefix, probability in exacta.items():
        possible_thirds = cars.difference(prefix.split('-'))
        _need(isclose(probability, fsum(trifecta[f'{prefix}-{car}'] for car in possible_thirds),
                      rel_tol=0, abs_tol=1e-9))
    winner = prediction['phases']['GOAL']['leader']
    for car in cars:
        _need(isclose(winner[car], fsum(exacta[f'{car}-{second}'] for second in cars - {car}),
                      rel_tol=0, abs_tol=1e-9))


def _check_arms(trial, forecast, cars):
    pair = trial['candidate']
    _need(type(pair) is dict and pair.keys() == {'trifecta', 'exacta', 'phases', 'half_lap_times'}
          and type(pair['phases']) is dict and pair['phases'].keys() == set(_PHASES)
          and all(type(phase) is dict and phase.keys() == {'leader'} for phase in pair['phases'].values()))
    _laws(forecast, cars)
    _laws(pair, cars)
    check_half_lap_times(trial['baseline_half_lap_times'], cars)
    check_half_lap_times(pair['half_lap_times'], cars)
    _need(pair['phases']['FINAL_BACK']['leader'] == forecast['phases']['FINAL_BACK']['leader'])


def _without_telemetry(forecast):
    view = {key: value for key, value in forecast.items() if key != 'half_lap_times'}
    view['simulation'] = {key: value for key, value in view['simulation'].items() if key != 'elapsed_seconds'}
    return view


def make_pace_trial(registration, source, forecast, *, prediction_at, predict):
    """Create only private evidence; prospective admission is the caller's responsibility."""
    try:
        start = clock(prediction_at.isoformat() if isinstance(prediction_at, datetime) else prediction_at)
        card = source.card
        cutoff, input_at = clock(card['cutoff_at']), clock(card['inputs_as_of'])
        day = cutoff.astimezone(JST).date()
        _need(input_at <= start <= cutoff - T15 and input_at.astimezone(JST).date() == day
              and start.astimezone(JST).date() == day
              and _bounded(card['context']['lap_m'], 200, 600) is not None)
        binding = _registration_fields(registration, day, input_at)
        cars = _primary(forecast, card['race_id'], cutoff, input_at)
        options = dict(seed=forecast['seed'], config=SimulationConfig(), include_half_lap_times=True)
        baseline = predict(card, source.history, **options)
        _need(digest(_without_telemetry(baseline)) == digest(_without_telemetry(forecast)))
        armed = predict(card, source.history, **options, final_pace_scale=binding['final_pace_scale'])
        _need(all(armed[key] == forecast[key] for key in (
            'schema', 'race_id', 'cutoff_at', 'inputs_as_of', 'model_version',
            'seed', 'input_sha256', 'training_sha256', 'scratch_cars',
        )) and armed['simulation']['trials'] == options['config'].trials
              and armed['config'] == dict(forecast['config'], final_pace_scale=binding['final_pace_scale']))
        compact = {name: armed[name] for name in _PROBABILITIES}
        compact['phases'] = {phase: {'leader': armed['phases'][phase]['leader']} for phase in _PHASES}
        compact['half_lap_times'] = armed['half_lap_times']
        trial = dict(schema=SCHEMA, **binding, gorical_forecast_sha256=digest(forecast),
                     prediction_at=start.isoformat(), baseline_half_lap_times=baseline['half_lap_times'],
                     candidate=compact)
        _check_arms(trial, forecast, cars)
        return dict(trial, trial_sha256=digest(trial))
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        raise ValueError(_INVALID) from None


def _pace_trial_worker(output, registration, card, history, forecast, prediction_at, predict):
    from .comparators import _silence_worker

    _silence_worker()
    with output:
        try:
            result = make_pace_trial(registration, OfficialInputs(card, history), forecast,
                                     prediction_at=prediction_at, predict=predict)
            output.send(result)
        except Exception:
            return


def make_pace_trial_with_budget(registration, source, forecast, *, prediction_at, predict):
    """Terminate optional computation in time to preserve the primary seal."""
    from .comparators import _bounded_worker

    args = (registration, source.card, source.history, forecast, prediction_at, predict)
    result = _bounded_worker(_pace_trial_worker, args, 10)
    _need(type(result) is dict)
    return result


def checked_pace_trial(payload, registration=None):
    """Verify an optional pace arm inside its authenticated primary ciphertext."""
    try:
        _need(type(payload) is dict)
        if 'pace_trial' not in payload:
            return None
        trial = payload['pace_trial']
        _need(type(trial) is dict and trial.keys() == _TRIAL_KEYS and trial['schema'] == SCHEMA
              and checked_sha(trial['trial_sha256']) ==
              digest({key: value for key, value in trial.items() if key != 'trial_sha256'}))
        cutoff, input_at, source_at, seal_at = (clock(payload[key]) for key in (
            'cutoff_at', 'input_at', 'source_read_at', 'seal_started_at'
        ))
        day = checked_day(payload['day_jst'])
        started = clock(trial['prediction_at'])
        _need(trial['prediction_at'] == started.isoformat()
              and input_at <= source_at <= started <= seal_at <= cutoff - T15
              and all(value.astimezone(JST).date() == day for value in (input_at, seal_at, cutoff)))
        _window(trial['first_day'], trial['last_day'], day)
        _scale(trial['final_pace_scale'])
        checked_sha(trial['registration_sha256'])
        if registration is not None:
            binding = _registration_fields(registration, day, input_at)
            _need(all(trial[key] == value for key, value in binding.items()))
        forecast = payload['forecast']
        _need(checked_sha(trial['gorical_forecast_sha256']) == payload['forecast_sha256'] == digest(forecast))
        cars = _primary(forecast, payload['race_id'], cutoff, input_at)
        _check_arms(trial, forecast, cars)
        return trial
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        raise ValueError(_INVALID) from None
