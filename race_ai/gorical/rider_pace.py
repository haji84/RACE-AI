"""Learn relative final-half-lap speed from time-authenticated prior official results."""

import re

from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
from math import fsum, isfinite
from statistics import median

from research.chatgpt_dt_r1.official_history import LOOKBACK_DAYS, _HistoryHold
from research.chatgpt_dt_r1.policy import checked_day, clock, digest

from .model import RIDER_FINAL_SPEED_BOUND, RIDER_PACE_VERSION
from .official import T15, official_model_history_record
from .replay import JST

RIDER_PACE_RULE = 'OFFICIAL_PRIOR_HALF_LAP_RELATIVE_SPEED_V1'
_HALF_LIFE_DAYS = 7
_PRIOR_STARTS = 6
_REFERENCE_LATE_SPEED_MPS = 16
_BINDINGS = ('source_original_evidence_sha256', 'result_source_sha256', 'result_revision_evidence_sha256', 'result_at')


@dataclass(frozen=True)
class _Observation:
    race_id: str
    day: str
    bindings: tuple[str, str, str, str]
    samples: tuple[tuple[str, float], ...] | None
    conflict: str | None = None


@dataclass(frozen=True)
class RiderPaceState:
    """Bounded, private state derived from already authenticated timed revisions."""

    as_of: str
    observations: tuple[_Observation, ...]

    @property
    def state_sha256(self):
        return digest(dict(rule=RIDER_PACE_RULE, model_version=RIDER_PACE_VERSION, rows=[
            (row.race_id, row.day, row.bindings, row.samples, row.conflict)
            for row in self.observations
        ]))


@dataclass(frozen=True)
class RiderPaceFit:
    state: RiderPaceState
    rider_final_speed_mps: dict[int, float]
    coverage: Counter
    training_sha256: str
    input_sha256: str


def _same_clock_or_newer(at, previous):
    if previous is not None and at < clock(previous.as_of):
        raise ValueError('GORICAL_RIDER_PACE_STATE_CLOCK')


def _timed_observation(row, projected):
    race_id, day = row['race_id'], row['day']
    bindings = tuple(row[key] for key in _BINDINGS)
    if (not re.fullmatch(r'[0-9]{12}', race_id) or race_id[:8] != day.replace('-', '')
            or any(not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value)
                   for value in bindings[:-1])):
        raise ValueError('GORICAL_RIDER_PACE_RESULT_BINDING')
    bindings = (*bindings[:-1], clock(bindings[-1]).isoformat())
    if projected is None:
        return _Observation(race_id, day, bindings, None)
    seconds = {result['car']: result.get('half_lap_seconds') for result in row['result_rows']}
    if not all(type(value) in (float, int) and isfinite(value) and 0 < value <= 120
               for value in seconds.values()):
        return _Observation(race_id, day, bindings, None)
    center = median(seconds.values())
    samples = tuple(sorted(
        (rider['rider_id'], _REFERENCE_LATE_SPEED_MPS * (center / seconds[rider['number']] - 1))
        for rider in projected['entrants']
    ))
    return _Observation(race_id, day, bindings, samples if all(isfinite(v) for _, v in samples) else None)


def _merge_observation(existing, incoming):
    if existing is None or existing == incoming:
        return incoming
    if existing.conflict == 'original' or existing.bindings[0] != incoming.bindings[0]:
        chosen = min(existing.bindings, incoming.bindings)
        return _Observation(existing.race_id, existing.day, chosen, None, 'original')
    old_at, new_at = (clock(row.bindings[-1]) for row in (existing, incoming))
    if new_at > old_at:
        return incoming
    if new_at < old_at:
        return existing
    # A later verified result may clear a conflict within the same original.
    chosen = min(existing.bindings, incoming.bindings)
    return _Observation(existing.race_id, existing.day, chosen, None, 'revision')


def _advance(previous, observations, at):
    _same_clock_or_newer(at, previous)
    day = at.astimezone(JST).date()
    rows = {row.race_id: row for row in (previous.observations if previous else ())
            if 0 <= (day - checked_day(row.day)).days <= LOOKBACK_DAYS}
    for row in observations:
        rows[row.race_id] = _merge_observation(rows.get(row.race_id), row)
    return RiderPaceState(at.isoformat(), tuple(rows[key] for key in sorted(rows)))


def advance_rider_pace(previous, timed_rows, *, at):
    """Apply already verified latest official result projections as of the given clock.

    The caller must use the pinned OfficialHistory reader, including its revision
    lineage checks. An authenticated but unusable correction retracts old timing.
    """
    at = clock(at)
    day = at.astimezone(JST).date()
    observations = []
    for row in timed_rows:
        if not 0 <= (day - checked_day(row['day'])).days <= LOOKBACK_DAYS:
            continue
        if (row.get('pre_cutoff_authenticated') is not True
                or row.get('source_available_at_verified') is not True
                or row.get('source_admission_status') != 'ADMITTED'
                or row.get('result_admission_status') != 'ADMITTED'
                or row.get('official_result_authenticated') is not True):
            raise ValueError('GORICAL_RIDER_PACE_RESULT_UNVERIFIED')
        if not clock(row['cutoff_at']) < clock(row['result_at']) < at:
            continue
        observations.append(_timed_observation(row, official_model_history_record(row, at.isoformat())))
    # Preserve the greatest eligible verified clock irrespective of input order.
    observations.sort(key=lambda row: (clock(row.bindings[-1]), row.race_id))
    return _advance(previous, observations, at)


def learn_rider_final_speed(inputs, timing_reader):
    """Return private per-car corrections and aggregate evidence counts for one T−15 card."""
    fit = update_rider_pace(inputs, timing_reader)
    return fit.rider_final_speed_mps, fit.coverage


def update_rider_pace(inputs, timing_reader, *, previous=None):
    """Join current T−15 history to a private state and return the existing pace fit."""
    card, source = inputs.card, inputs.comparison_args
    target = source['target']
    at, cutoff = (clock(card[key]) for key in ('inputs_as_of', 'cutoff_at'))
    target_day = at.astimezone(JST).date()
    if (at != cutoff - T15 or target['race_id'] != card['race_id'] or
            clock(target['cutoff_at']) != cutoff or checked_day(target['day']) != target_day):
        raise ValueError('GORICAL_RIDER_PACE_TARGET_LINKAGE')

    _same_clock_or_newer(at, previous)
    history_rows = source['history_args']['history_records']
    history = {row['race_id']: row for row in history_rows}
    if (len(history) != len(history_rows)
            or len({row['race_id'] for row in inputs.history}) != len(inputs.history)):
        raise ValueError('GORICAL_RIDER_PACE_DUPLICATE_HISTORY')
    target_cars = {rider['rider_id']: rider['number'] for rider in card['entrants']}
    accepted = {}
    coverage = Counter(prior_race_references=len(inputs.history))
    for projected in inputs.history:
        race_id = projected['race_id']
        row = history.get(race_id)
        if row is None:
            raise ValueError('GORICAL_RIDER_PACE_PRIOR_LINKAGE')
        days_ago = (target_day - checked_day(row['day'])).days
        if not 1 <= days_ago <= LOOKBACK_DAYS:
            continue
        if (row.get('pre_cutoff_authenticated') is not True or row.get('source_available_at_verified') is not True
                or official_model_history_record(row, at.isoformat()) != projected):
            raise ValueError('GORICAL_RIDER_PACE_PRIOR_LINKAGE')
        store = timing_reader._store(row['day'])
        try:
            timed = timing_reader._latest(store, store.index['originals'][race_id],
                                          store.index['results'][race_id], at)
        except _HistoryHold:
            timed = None
        if (timed is None or any(timed[key] != row[key] for key in _BINDINGS)
                or official_model_history_record(timed, at.isoformat()) != projected):
            coverage['prior_race_references_with_unverified_half_lap'] += 1
            continue
        accepted[race_id] = _timed_observation(timed, projected)

    state = _advance(previous, accepted.values(), at)
    samples = defaultdict(list)
    used_observations = []
    for observation in state.observations:
        if observation.race_id not in accepted:
            continue
        if observation != accepted[observation.race_id] or observation.conflict:
            coverage['prior_race_references_with_conflicting_revision'] += 1
            continue
        if observation.samples is None:
            coverage['prior_race_references_with_missing_half_lap'] += 1
            continue
        days_ago = (target_day - checked_day(observation.day)).days
        coverage['prior_race_references_with_complete_half_lap'] += 1
        relevant = tuple((rider, sample) for rider, sample in observation.samples if rider in target_cars)
        if relevant:
            used_observations.append((observation.race_id, observation.bindings, relevant))
        for rider, sample in relevant:
            samples[target_cars[rider]].append((days_ago, sample))
            coverage['prior_timed_rider_references'] += 1

    corrections = {}
    for car, references in sorted(samples.items()):
        if len({days for days, _ in references}) < 2:
            continue
        coverage['rider_starts_with_two_timed_prior_days'] += 1
        weighted = [(0.5 ** (days / _HALF_LIFE_DAYS), value) for days, value in references]
        value = fsum(weight * sample for weight, sample in weighted) / (_PRIOR_STARTS + fsum(w for w, _ in weighted))
        adjustment = round(min(RIDER_FINAL_SPEED_BOUND, max(-RIDER_FINAL_SPEED_BOUND, value)), 6)
        if adjustment:
            corrections[car] = adjustment
    coverage['adjusted_rider_starts'] = len(corrections)
    training_sha = digest(dict(rule=RIDER_PACE_RULE, observations=used_observations))
    input_sha = digest(dict(model_version=RIDER_PACE_VERSION, training_sha256=training_sha,
                            card=card, history=sorted(inputs.history, key=lambda row: row['race_id']),
                            adjustments=sorted(corrections.items())))
    return RiderPaceFit(state, corrections, coverage, training_sha, input_sha)


def _direction(difference):
    if difference < 0:
        return 'LOWER'
    return 'HIGHER' if difference > 0 else 'UNCHANGED'


def seal_rider_pace_replay(repo, report, observed_at):
    """Return public coverage and an owner-encrypted copy of the exact research report."""
    from .score_privacy import RIDER_PACE_REVIEW_SCOPE, seal_score_metrics

    exact = report['rider_pace_comparison']
    public = {key: report[key] for key in (
        'schema', 'scope', 'day', 'archive_commit', 'code_sha', 'run_id',
        'replayed_inputs', 'genuine_gorical_pre_cutoff_originals', 'coverage', 'elapsed_seconds',
    )}
    comparison = {key: exact[key] for key in (
        'state', 'model_version', 'feature_rule', 'coverage', 'independent_future_races', 'prior_coverage_unit',
    )}
    timings = exact['timings']
    current, candidate = (timings[arm] for arm in ('current', 'candidate'))
    if current['starts'] != candidate['starts']:
        raise ValueError('GORICAL_RIDER_PACE_TIMING_COHORT_CHANGED')
    comparison['timed_starts'] = current['starts']
    if exact['coverage']['timed_races'] >= 2:
        comparison['half_lap_mae_direction'] = _direction(candidate['absolute_error'] - current['absolute_error'])
        comparison['trifecta_log_loss_direction'] = _direction(exact['candidate_minus_current_log_loss']['trifecta'])
    public['rider_pace_comparison'] = comparison
    evidence = digest(public)
    sealed = seal_score_metrics(repo, report['day'], report_ref=evidence, scope=RIDER_PACE_REVIEW_SCOPE,
                                observed_at=observed_at, metrics=report)
    return dict(public, evidence_sha256=evidence, metrics_cipher_sha256=sha256(sealed).hexdigest()), sealed
