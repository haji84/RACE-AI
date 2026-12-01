"""Measure one pinned archived 9-car scenario without publishing its forecasts."""

from hashlib import sha256
from time import perf_counter

from research.chatgpt_dt_r1.data import load_archives
from research.chatgpt_dt_r1.policy import digest
from .model import SimulationConfig, predict
from .replay import ARCHIVE_SCOPE, MIN_LAG_DAYS, evaluation_cases


BENCHMARK_FIRST = '2026-11-20'
BENCHMARK_LAST = '2026-11-22'
SHARD_TRIALS = 50_000
SHARD_NAMES = ('shard-0', 'shard-1')
SEED_DOMAIN = b'RACE-AI:Gorical:runner-benchmark:v1:'


def _seed(shard):
    return int.from_bytes(sha256(SEED_DOMAIN + shard.encode('ascii')).digest()[:16], 'big')


def _law_digest(forecast):
    """Bind the complete forecast probability law without exposing any table."""
    law = {key: forecast[key] for key in ('order', 'exacta', 'trifecta', 'marginals',
                                          'distribution_condition')}
    law['phases'] = {
        phase: {key: probabilities[key] for key in ('order', 'positions', 'leader', 'action_share')}
        for phase, probabilities in forecast['phases'].items()
    }
    return digest(law)


def run_benchmark(archive_paths, *, mode):
    """Run identical deterministic shards serially or one shard in this process.

    Timings are monotonic wall times measured inside this invocation. Establishing
    multi-runner overlap or queue overhead requires GitHub job timestamps.
    """
    if mode != 'serial' and mode not in SHARD_NAMES:
        raise ValueError('GORICAL_BENCHMARK_MODE')
    started = perf_counter()
    rows, audit = load_archives(archive_paths)
    case = next((candidate for candidate in evaluation_cases(rows, BENCHMARK_FIRST, BENCHMARK_LAST)
                 if len(candidate[1]['entrants']) == 9), None)
    if case is None:
        raise ValueError('GORICAL_BENCHMARK_NO_NINE_CAR_CASE')
    day, card, _, _, history = case
    if not history:
        raise ValueError('GORICAL_BENCHMARK_NO_CHRONOLOGICAL_HISTORY')
    planned = SHARD_NAMES if mode == 'serial' else (mode,)
    config = SimulationConfig(trials=SHARD_TRIALS, max_trials=SHARD_TRIALS)
    compute_started = perf_counter()
    shards = {}
    provenance = None
    for shard in planned:
        first = SHARD_NAMES.index(shard) * SHARD_TRIALS
        seed = _seed(shard)
        shard_started = perf_counter()
        forecast = predict(card, history, seed=seed, config=config)
        simulation = forecast['simulation']
        if simulation['trials'] != SHARD_TRIALS:
            raise ValueError('GORICAL_BENCHMARK_INCOMPLETE_SHARD')
        identity = {key: forecast[key] for key in ('input_sha256', 'training_sha256', 'model_version')}
        identity['numpy_version'] = simulation['numpy_version']
        if provenance is not None and identity != provenance:
            raise ValueError('GORICAL_BENCHMARK_INPUT_MISMATCH')
        provenance = identity
        shards[shard] = {
            'seed': str(seed),  # Decimal string preserves all 128 bits in JSON consumers.
            'trials': simulation['trials'],
            'trial_ids': [first, first + SHARD_TRIALS],
            'law_sha256': _law_digest(forecast),
            'approx_max_95pct_monte_carlo_half_width': simulation['approx_max_95pct_monte_carlo_half_width'],
            'elapsed_seconds': perf_counter() - shard_started,
        }
        del forecast
    finished = perf_counter()
    return {
        'schema': 'GORICAL_ARCHIVE_RUNNER_BENCHMARK_V1',
        'scope': ARCHIVE_SCOPE,
        'mode': mode,
        'selected_day_jst': day,
        'field_size': len(card['entrants']),
        'history_races_supplied': len(history),
        'calendar_lag_days': MIN_LAG_DAYS,
        'dataset_sha256': audit['dataset_sha256'],
        **provenance,
        'seed_policy': 'SHA256_DOMAIN_AND_SHARD_V1_FIRST_128_BITS_AS_SEED',
        'trial_ids_policy': 'ZERO_BASED_HALF_OPEN_DISJOINT_SHARD_RANGES',
        'total_trials': SHARD_TRIALS * len(shards),
        'shards': shards,
        'load_case_elapsed_seconds': compute_started - started,
        'compute_elapsed_seconds': finished - compute_started,
        'total_elapsed_seconds': finished - started,
        'timing_scope': 'IN_PROCESS_WALL_TIME_NO_RUNNER_SETUP_OR_DOWNLOAD',
        'video_calibration_used': False,
    }
