"""Score an independently witnessed humidity trial without changing model admission."""

from datetime import datetime
import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from research.chatgpt_dt_r1.policy import check_race_day, checked_sha, clock, digest

from .freeze import _git_pin, _utc
from .official import _half_lap_report
from .pace_trial import _laws, check_half_lap_times
from .replay import _scores, _summarize
from .settlement import _baseline_timing_score, _bound_timing_result, _official_finish, _official_lookups

SCHEMA = 'GORICAL_WEATHER_TRIAL_SCORE_V1'
ARMS = ('control', 'off_track_humidity')
_INVALID = 'GORICAL_WEATHER_TRIAL_SCORING_INPUT'
_READER_ERRORS = (archive.GitCipherArchiveError, KeyError, OSError, TypeError, ValueError)


def _require(condition):
    if not condition:
        raise ValueError(_INVALID)


def _check_trial(trial, index_commit, private_pem, at):
    try:
        _require(type(trial) is dict and bool(private_pem) and isinstance(at, datetime))
        _git_pin(index_commit)
        _git_pin(trial['source_archive_commit'])
        checked_sha(trial['source_record_sha256'])
        day, race = trial['day_jst'], trial['race_id']
        check_race_day(day, trial['cutoff_at'])
        _require(type(race) is str and re.fullmatch(r'20[0-9]{10}', race) and race[:8] == day.replace('-', '')
                 and clock(trial['inputs_as_of']) <= clock(trial['cutoff_at']))
        _require(type(trial['arms']) is dict and trial['arms'].keys() == set(ARMS)
                 and all(type(arm) is dict for arm in trial['arms'].values()))
        return _utc(at)
    except (KeyError, TypeError, ValueError):
        raise ValueError(_INVALID) from None


def _trial_scores(trial, truth):
    arms = trial['arms']
    control = arms['control']
    finish, back = truth['finish'], truth['back_leader']
    cars = set(map(str, finish))
    _require(3 <= len(cars) == len(finish) <= 9 and all(re.fullmatch('[1-9]', car) for car in cars))
    for arm in arms.values():
        _require(arm['schema'] == 'RACE_AI_GORICAL_DISTRIBUTION_V1'
                 and arm['race_id'] == trial['race_id']
                 and clock(arm['cutoff_at']) == clock(trial['cutoff_at'])
                 and clock(arm['inputs_as_of']) == clock(trial['inputs_as_of'])
                 and type(arm['seed']) is int
                 and all(arm[key] == control[key] for key in ('seed', 'model_version', 'config', 'training_sha256')))
        checked_sha(arm['training_sha256'])
        _laws(arm, cars)
    scores = {name: {market: _summarize([metrics]) for market, metrics in _scores(arm, finish, back).items()}
              for name, arm in arms.items()}
    return scores, cars


def _paired_half_lap(trial, cars, result, truth, at, timing_lookup):
    times = {name: trial['arms'][name].get('half_lap_times') for name in ARMS}
    if all(value is None for value in times.values()):
        return {}, 'missing_forecast_half_lap', 0
    try:
        for value in times.values():
            check_half_lap_times(value, cars)
    except (KeyError, TypeError, ValueError):
        return {}, 'forecast_half_lap_held', 0

    timed, held = _bound_timing_result(trial, result, truth, at, timing_lookup)
    if held:
        return {}, held, 0
    pairs = {}
    for name, forecast in times.items():
        matches, held = _baseline_timing_score(forecast, result, lambda: (timed, None))
        if held or not matches:
            return {}, held or 'missing_official_rider_times', 0
        pairs[name] = matches
    count = len(pairs['control'])
    _require(count == len(pairs['off_track_humidity']))
    if count < 2:
        return {}, 'insufficient_half_lap_aggregation', count
    return {arm: _half_lap_report({'missing_official_rider_times': len(cars) - count}, matches)
            for arm, matches in pairs.items()}, None, count


def score_trial(repo, trial, index_commit, private_pem, *, at):
    """Return aggregate results for the two frozen arms at one official archive pin.

    The caller must first verify the independent native pre-cutoff trial evidence.
    """
    at = _check_trial(trial, index_commit, private_pem, at)
    report = dict(
        schema=SCHEMA, scope='OFF_TRACK_HUMIDITY_RESEARCH_NOT_ADMITTED', state='HELD',
        operational_model_changed=False, archive_commit=index_commit, result_revision_sha256=None,
        coverage=dict(paired_races=0, paired_final_back_races=0, paired_timed_races=0, paired_timed_rider_starts=0),
        scores={}, half_lap={}, holds={},
    )

    def seal(*holds):
        report['holds'] = dict.fromkeys(filter(None, holds), 1)
        return report | {'evidence_sha256': digest(report)}

    if at <= clock(trial['cutoff_at']):
        return seal('official_result_clock_pending')
    day, race = trial['day_jst'], trial['race_id']
    try:
        source = records.RecordStore(repo, day, index_commit=trial['source_archive_commit'])
        original = source.index['originals'].get(race)
        if (not original or digest(original) != trial['source_record_sha256']
                or original['race_id'] != race or clock(original['cutoff_at']) != clock(trial['cutoff_at'])):
            return seal('official_original_mismatch')
        selected = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
        status, _ = archive._cmd(selected.repo, '--no-replace-objects', 'merge-base',
                                 '--is-ancestor', source.head, selected.head, okay=True)
        if status != 0:
            return seal('source_archive_not_ancestor')
        lookup, timing_lookup, paired_lookup = _official_lookups(selected, private_pem, at)
        if all('half_lap_times' in arm for arm in trial['arms'].values()):
            lookup = paired_lookup
        reason, _, revision, admitted = _official_finish(trial, lookup, at)
    except _READER_ERRORS:
        return seal('official_result_archive_or_admission_held')

    report['result_revision_sha256'] = revision
    if admitted is None:
        return seal(reason)
    truth, result, _ = admitted
    if not clock(trial['cutoff_at']) < clock(result['result_at']) < at:
        return seal('official_result_clock_pending')
    try:
        report['scores'], cars = _trial_scores(trial, truth)
    except (AttributeError, ArithmeticError, KeyError, TypeError, ValueError):
        return seal('forecast_distribution_held')

    timing, timing_hold, timed_starts = _paired_half_lap(trial, cars, result, truth, at, timing_lookup)
    has_back = truth['back_leader'] is not None
    report.update(state='SCORED', half_lap=timing)
    report['coverage'].update(paired_races=1, paired_final_back_races=int(has_back),
                              paired_timed_races=int(bool(timed_starts)), paired_timed_rider_starts=timed_starts)
    return seal(timing_hold, None if has_back else 'missing_official_final_back')
