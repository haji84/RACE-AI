"""Keep the physical first home-line crossing as an optional research forecast."""

from math import isfinite

from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .model import MODEL_VERSION, PROGRAMMED_MOTION_VERSION, SimulationConfig, _card, _programmed_checkpoints, _sha
from .official import T15
from .pairing import _complete_market


SCHEMA = 'GORICAL_FIRST_HOME_CROSSING_TRIAL_V1'
_ERROR = 'GORICAL_FIRST_HOME_TRIAL_INVALID'
_IDENTITY = ('schema', 'race_id', 'cutoff_at', 'inputs_as_of', 'seed', 'scratch_cars', 'training_sha256')
_SOURCE_FIELDS = {
    'source_record_sha256', 'distance_source_sha256', 'official_origin_sha256', 'input_sha256',
    'programmed_distance', 'geometry', 'distance_to_crossing_m',
}
_TRIAL_KEYS = _SOURCE_FIELDS | {'schema', 'checkpoint', 'baseline_forecast_sha256', 'model_version',
                                'prediction_at', 'leader', 'trial_sha256'}


def _need(ok):
    if not ok:
        raise ValueError(_ERROR)


def _crossing(programmed, geometry):
    _need(type(programmed) is dict and programmed.keys() == {'distance_m', 'laps'}
          and type(geometry) is dict and geometry.keys() == {'lap_m', 'straight_m'}
          and all(type(value) in (int, float) and isfinite(value) for value in geometry.values()))
    homes, _ = _programmed_checkpoints((programmed['distance_m'], programmed['laps']), geometry)
    return float(homes[0])


def _source_binding(source, schedule, training_sha256):
    geometry = {key: source.card['context'][key] for key in ('lap_m', 'straight_m')}
    programmed = dict(distance_m=schedule[0], laps=schedule[1])
    crossing = _crossing(programmed, geometry)
    inputs = dict(card=_card(source.card)[0], history_sha256=checked_sha(training_sha256))
    return dict(
        baseline_input_sha256=_sha(inputs), input_sha256=_sha(dict(inputs, programmed_distance=programmed)),
        source_record_sha256=digest(source.comparison_args['original_meta']),
        distance_source_sha256=checked_sha(source.comparison_args['target']['source_sha256']),
        official_origin_sha256=checked_sha(source.comparison_proof['official_origin_sha256']),
        geometry=geometry, programmed_distance=programmed, distance_to_crossing_m=crossing,
    )


def _first_home_worker(output, card, history, seed, schedule, predict):
    from .comparators import _silence_worker

    _silence_worker()
    with output:
        try:
            candidate = predict(card, history, seed=seed, config=SimulationConfig(), programmed_distance=schedule)
            compact = {key: candidate[key] for key in (*_IDENTITY, 'model_version', 'config', 'input_sha256')}
            compact.update(leader=candidate['phases']['INITIAL']['leader'], trials=candidate['simulation']['trials'])
            output.send(compact)
        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
            return


def make_first_home_trial_with_budget(source, baseline, schedule, *, prediction_at, predict):
    from .comparators import _bounded_worker

    configuration = SimulationConfig()
    _need(baseline['model_version'] == MODEL_VERSION and baseline['config'] == configuration.forecast_config()
          and baseline['simulation']['trials'] == configuration.trials)
    binding = _source_binding(source, schedule, baseline['training_sha256'])
    _need(binding.pop('baseline_input_sha256') == baseline['input_sha256'])
    candidate = _bounded_worker(
        _first_home_worker, (source.card, source.history, baseline['seed'], schedule, predict), 10)
    _need(type(candidate) is dict and all(candidate[key] == baseline[key] for key in _IDENTITY)
          and candidate['model_version'] == PROGRAMMED_MOTION_VERSION
          and candidate['config'] == dict(baseline['config'], programmed_distance=binding['programmed_distance'])
          and candidate['trials'] == configuration.trials
          and candidate['input_sha256'] == binding['input_sha256']
          and _complete_market(candidate['leader'], baseline['marginals'].keys()))
    trial = dict(schema=SCHEMA, checkpoint='FIRST_HOME_CROSSING', model_version=candidate['model_version'],
                 baseline_forecast_sha256=digest(baseline), prediction_at=prediction_at.isoformat(),
                 leader=candidate['leader'], **binding)
    return dict(trial, trial_sha256=digest(trial))


def checked_first_home_trial(payload):
    """Verify the physical marker and distribution bound to an unchanged P1 ciphertext."""
    if 'first_home_trial' not in payload:
        return None
    trial, baseline = payload['first_home_trial'], payload['forecast']
    _need(type(trial) is dict and trial.keys() == _TRIAL_KEYS
          and trial['schema'] == SCHEMA and trial['checkpoint'] == 'FIRST_HOME_CROSSING'
          and trial['model_version'] == PROGRAMMED_MOTION_VERSION
          and checked_sha(trial['trial_sha256']) == digest({k: v for k, v in trial.items() if k != 'trial_sha256'}))
    for field in ('official_origin_sha256', 'distance_source_sha256'):
        checked_sha(trial[field])
    input_at, source_at, seal_at, cutoff = (clock(payload[field]) for field in (
        'input_at', 'source_read_at', 'seal_started_at', 'cutoff_at'))
    prediction_at = clock(trial['prediction_at'])
    _need(input_at <= source_at <= prediction_at <= seal_at <= cutoff - T15
          and trial['prediction_at'] == prediction_at.isoformat()
          and baseline['model_version'] == MODEL_VERSION
          and baseline['config'] == SimulationConfig().forecast_config()
          and baseline['simulation']['trials'] == SimulationConfig().trials
          and checked_sha(trial['baseline_forecast_sha256']) == payload['forecast_sha256'] == digest(baseline)
          and checked_sha(trial['source_record_sha256']) == payload['source_record_sha256']
          and checked_sha(trial['input_sha256']) != baseline['input_sha256']
          and trial['distance_to_crossing_m'] == _crossing(trial['programmed_distance'], trial['geometry'])
          and _complete_market(trial['leader'], baseline['marginals'].keys()))
    return trial


def verify_first_home_source(trial, baseline, source_binding):
    expected = {key: trial[key] for key in _SOURCE_FIELDS}
    _need(source_binding == dict(expected, baseline_input_sha256=baseline['input_sha256']))


def _source_worker(output, repo, private_pem, index_commit, race_id, at, training_sha256):
    from race_ai import keirin_official_nationwide_records as records
    from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
    from research.chatgpt_dt_r1.policy import RACE_TIMEZONE
    from research.chatgpt_dt_r1.venues import VenueStore

    from .comparators import _silence_worker
    from .official import OfficialInputs, _official_programmed_distance, _read_official_target, official_race

    _silence_worker()
    with output:
        try:
            day = clock(at).astimezone(RACE_TIMEZONE).date().isoformat()
            store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
            _need(store.head == index_commit)
            meta, payload, original, target = _read_official_target(
                store, race_id, private_pem=private_pem, client=GitHubEvidenceClient(), cache={}, at=at)
            source = OfficialInputs(
                official_race(target, at, venues=VenueStore.load()), [],
                dict(payload=payload, original=original, original_meta=meta, target=target),
                dict(official_origin_sha256=target['source_proof']['origin_receipt_sha256']),
            )
            output.send(_source_binding(source, _official_programmed_distance(source), training_sha256))
        except (ArithmeticError, AttributeError, KeyError, OSError, TypeError, ValueError):
            return


def load_first_home_source_with_budget(repo, private_pem, index_commit, race_id, at, training_sha256):
    """Read the original at the exact P1 input pin without reloading its training history."""
    from .comparators import _bounded_worker

    return _bounded_worker(_source_worker, (repo, private_pem, index_commit, race_id, at, training_sha256), 10)
