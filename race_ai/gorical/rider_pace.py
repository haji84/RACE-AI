"""Learn relative final-half-lap speed from time-authenticated prior official results."""

from collections import Counter, defaultdict
from hashlib import sha256
from math import fsum, isfinite
from statistics import median

from research.chatgpt_dt_r1.official_history import LOOKBACK_DAYS, _HistoryHold
from research.chatgpt_dt_r1.policy import checked_day, clock, digest

from .model import RIDER_FINAL_SPEED_BOUND
from .official import T15, official_history_record
from .replay import JST

RIDER_PACE_RULE = 'OFFICIAL_PRIOR_HALF_LAP_RELATIVE_SPEED_V1'
_HALF_LIFE_DAYS = 7
_PRIOR_STARTS = 6
_REFERENCE_LATE_SPEED_MPS = 16
_BINDINGS = ('source_original_evidence_sha256', 'result_source_sha256', 'result_revision_evidence_sha256', 'result_at')


def learn_rider_final_speed(inputs, timing_reader):
    """Return private per-car corrections and aggregate evidence counts for one T−15 card."""
    card, source = inputs.card, inputs.comparison_args
    target = source['target']
    at, cutoff = (clock(card[key]) for key in ('inputs_as_of', 'cutoff_at'))
    target_day = at.astimezone(JST).date()
    if (at != cutoff - T15 or target['race_id'] != card['race_id'] or
            clock(target['cutoff_at']) != cutoff or checked_day(target['day']) != target_day):
        raise ValueError('GORICAL_RIDER_PACE_TARGET_LINKAGE')

    history_rows = source['history_args']['history_records']
    history = {row['race_id']: row for row in history_rows}
    if len(history) != len(history_rows):
        raise ValueError('GORICAL_RIDER_PACE_DUPLICATE_HISTORY')
    target_cars = {rider['rider_id']: rider['number'] for rider in card['entrants']}
    samples = defaultdict(list)
    coverage = Counter(prior_race_references=len(inputs.history))
    for projected in inputs.history:
        race_id = projected['race_id']
        row = history[race_id]
        days_ago = (target_day - checked_day(row['day'])).days
        if not 1 <= days_ago <= LOOKBACK_DAYS:
            continue
        if (row.get('pre_cutoff_authenticated') is not True or row.get('source_available_at_verified') is not True
                or official_history_record(row, at.isoformat()) != projected):
            raise ValueError('GORICAL_RIDER_PACE_PRIOR_LINKAGE')
        store = timing_reader._store(row['day'])
        try:
            timed = timing_reader._latest(store, store.index['originals'][race_id],
                                          store.index['results'][race_id], at)
        except _HistoryHold:
            timed = None
        if (timed is None or any(timed[key] != row[key] for key in _BINDINGS)
                or official_history_record(timed, at.isoformat()) != projected):
            coverage['prior_race_references_with_unverified_half_lap'] += 1
            continue
        seconds = {result['car']: result.get('half_lap_seconds') for result in timed['result_rows']}
        if not all(type(value) in (float, int) and isfinite(value) and 0 < value <= 120 for value in seconds.values()):
            coverage['prior_race_references_with_missing_half_lap'] += 1
            continue
        center = median(seconds.values())
        coverage['prior_race_references_with_complete_half_lap'] += 1
        for rider in projected['entrants']:
            if (car := target_cars.get(rider['rider_id'])) is not None:
                sample = _REFERENCE_LATE_SPEED_MPS * (center / seconds[rider['number']] - 1)
                samples[car].append((days_ago, sample))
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
    return corrections, coverage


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
