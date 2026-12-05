"""Paired scoring for a fixed prospective pace registration, without archive writes."""

from collections import defaultdict
from datetime import datetime, timedelta
from math import fsum, isfinite

from research.chatgpt_dt_r1.policy import checked_day, clock

from . import pace_calibration as pace
from .pace_archive import FUTURE_HIT1_SELECTION_POLICY, FUTURE_MIN_DAYS, _hit1_future_verdict
from .pace_trial import _registration_fields
from .replay import JST, _scores, day_total_interval


DAY_SCHEMA = 'GORICAL_PACE_PROSPECTIVE_DAY_V1'
EVALUATION_SCHEMA = 'GORICAL_PACE_PROSPECTIVE_EVALUATION_V1'
_ARMS = ('current', 'candidate')
_REQUIRED_MARKETS = {'trifecta', 'exacta', 'winner'}
_MARKETS = dict(trifecta='hit4', exacta='hit2', winner='hit4', back_leader='hit4')
_COVERAGE = ('admitted_trials', 'no_official_timing_races', 'missing_official_rider_times')
_TIMING_ERRORS = ('absolute_error', 'squared_error', 'signed_error')
_MAX_DAILY_RACES = 99 * 12


def _need(ok):
    if not ok:
        raise ValueError('GORICAL_PACE_PROSPECTIVE_INVALID')


def _count(value, low, high):
    return type(value) is int and low <= value <= high


def _finite(value, low=float('-inf'), high=float('inf')):
    return type(value) in (int, float) and low <= value <= high and isfinite(value)


def _scope(registration, day, at):
    binding = _registration_fields(registration, day, at)
    _need(registration.get('minimum_paired_jst_days') == FUTURE_MIN_DAYS
          and registration.get('minimum_paired_races') == pace.EVALUATION_MIN_RACES)
    return binding


def score_pace_trial(forecast, trial, timed_result, truth):
    """Use the same authenticated official measurements for the two private arms."""
    cars = set(trial['baseline_half_lap_times'])
    observed = pace._official_timing(timed_result, cars) if timed_result is not None else {}
    if not observed:
        return None
    _need(cars == set(trial['candidate']['half_lap_times'])
          and all(_finite(seconds, 0) and seconds > 0 for seconds in observed.values()))
    finish, back = truth['finish'], truth['back_leader']
    _need(len(finish) == len(cars) and all(type(car) is int for car in finish)
          and {str(car) for car in finish} == cars
          and (back is None or (type(back) is int and str(back) in cars)))
    ordered = dict(sorted(observed.items()))
    return dict(
        missing_official_rider_times=len(cars) - len(ordered),
        timings=dict(current=pace._paired_timing(trial['baseline_half_lap_times'], ordered),
                     candidate=pace._paired_timing(trial['candidate']['half_lap_times'], ordered)),
        outcomes=dict(current=_scores(forecast, finish, back), candidate=_scores(trial['candidate'], finish, back)),
    )


def _collect_sample(sample, timings, outcomes):
    _need(type(sample) is dict and sample.keys() == {'timings', 'outcomes', 'missing_official_rider_times'})
    measures, scores = sample['timings'], sample['outcomes']
    _need(set(measures) == set(scores) == set(_ARMS))
    starts = len(measures['current'])
    missing = sample['missing_official_rider_times']
    _need(starts == len(measures['candidate']) and _count(starts, 1, 9) and _count(missing, 0, 9 - starts))
    _need(_REQUIRED_MARKETS <= scores['current'].keys() == scores['candidate'].keys() <= _MARKETS.keys())
    for arm in _ARMS:
        for error, covered in measures[arm]:
            _need(_finite(error) and type(covered) is bool)
        timings[arm].extend(measures[arm])
        for market, row in scores[arm].items():
            top = _MARKETS[market]
            _need(set(row) == {'log_loss', 'brier', 'confidence', 'hit1', top}
                  and _finite(row['log_loss'], 0) and _finite(row['brier'], 0, 2)
                  and _finite(row['confidence'], 0, 1)
                  and _count(row[top], 0, 1) and _count(row['hit1'], 0, row[top]))
            outcomes[arm][market].append(row)
    return missing


def summarize_pace_day(registration, day, samples):
    """Seal aggregate paired evidence and preserve explicit empty enrolled days."""
    date = checked_day(day)
    # Day membership and the archive registration's own receipt are independent
    # of the later time at which the results will be scored.
    reg = _scope(registration, date, clock(registration['registered_at']))
    timings = {arm: [] for arm in _ARMS}
    outcomes = {arm: defaultdict(list) for arm in _ARMS}
    paired = untimed = missing = 0
    for sample in samples:
        _need(paired + untimed < _MAX_DAILY_RACES)
        if sample is None:
            untimed += 1
            continue
        missing += _collect_sample(sample, timings, outcomes)
        paired += 1
    report = pace._seal(dict(
        schema=DAY_SCHEMA, day=day, registration_sha256=reg['registration_sha256'], paired_races=paired,
        paired_rider_starts=len(timings['current']),
        coverage=dict(admitted_trials=paired + untimed, no_official_timing_races=untimed,
                      missing_official_rider_times=missing),
        timings={arm: pace._timing_totals(timings[arm]) for arm in _ARMS},
        outcomes={arm: {market: pace._outcome_totals(rows) for market, rows in outcomes[arm].items()}
                  for arm in _ARMS},
    ))
    _validate_day(report, reg['registration_sha256'])
    return report


def _validate_market(market, row, races):
    _need(type(row) is dict and row.keys() == {'races', 'log_loss', 'brier', 'hits', 'bins'})
    count, top = row['races'], _MARKETS[market]
    _need(_count(count, 1, races) and (market == 'back_leader' or count == races)
          and _finite(row['log_loss'], 0) and _finite(row['brier'], 0, 2 * count))
    hits, bins = row['hits'], row['bins']
    _need(type(hits) is dict and hits.keys() == {'hit1', top} and _count(hits[top], 0, count)
          and _count(hits['hit1'], 0, hits[top]) and type(bins) is dict and bins
          and bins.keys() <= set('0123456789'))
    for values in bins.values():
        _need(type(values) is list and len(values) == 2 and _count(values[0], 0, count)
              and _finite(values[1], 0, count))
    _need(sum(values[0] for values in bins.values()) == hits['hit1']
          and fsum(values[1] for values in bins.values()) <= count)


def _validate_day(report, pin):
    pace._check_record(report, DAY_SCHEMA)
    _need(report.keys() == {'schema', 'day', 'registration_sha256', 'paired_races', 'paired_rider_starts',
                            'coverage', 'timings', 'outcomes', 'evidence_sha256'}
          and report['registration_sha256'] == pin)
    races, starts, coverage = report['paired_races'], report['paired_rider_starts'], report['coverage']
    _need(_count(races, 0, _MAX_DAILY_RACES) and _count(starts, races, races * 9)
          and type(coverage) is dict and coverage.keys() == set(_COVERAGE)
          and _count(coverage['admitted_trials'], races, _MAX_DAILY_RACES)
          and _count(coverage['no_official_timing_races'], 0, _MAX_DAILY_RACES)
          and coverage['admitted_trials'] == races + coverage['no_official_timing_races']
          and _count(coverage['missing_official_rider_times'], 0, races * 9 - starts))
    timings, outcomes = report['timings'], report['outcomes']
    _need(set(timings) == set(outcomes) == set(_ARMS)
          and set(outcomes['current']) == set(outcomes['candidate']))
    for arm in _ARMS:
        timing, markets = timings[arm], outcomes[arm]
        _need(type(timing) is dict and timing.keys() == {*_TIMING_ERRORS, 'starts', 'inside_80'}
              and _count(timing['starts'], starts, starts) and _count(timing['inside_80'], 0, starts)
              and all(_finite(timing[key], 0 if key != 'signed_error' else float('-inf'))
                      for key in _TIMING_ERRORS))
        if starts == 0:
            _need(not markets and all(timing[key] == 0 for key in _TIMING_ERRORS))
        else:
            _need(_REQUIRED_MARKETS <= markets.keys() <= _MARKETS.keys())
            for market, metrics in markets.items():
                _validate_market(market, metrics, races)
    _need(outcomes['current'].get('back_leader', {}).get('races') ==
          outcomes['candidate'].get('back_leader', {}).get('races'))


def combine_future_pace(registration, day_reports, *, observed_at):
    """Adjudicate only a closed fixed-date shadow cohort, without changing production."""
    try:
        now = clock(observed_at.isoformat() if isinstance(observed_at, datetime) else observed_at)
        first, last = (checked_day(registration[key]) for key in ('first_day', 'last_day'))
        reg = _scope(registration, first, now)
        observed_day = now.astimezone(JST).date()
        dates = {(first + timedelta(days=index)).isoformat() for index in range((last - first).days + 1)}
        by_day = {}
        for report in day_reports:
            _validate_day(report, reg['registration_sha256'])
            day = report['day']
            _need(day in dates and day not in by_day and checked_day(day) <= observed_day)
            by_day[day] = report
        reports = [by_day[day] for day in sorted(by_day)]
        eligible = {row['day']: row for row in reports if row['paired_races']}
        arms = {arm: pace._summarize_arm(reports, arm) for arm in _ARMS}
        paired = sum(row['paired_races'] for row in reports)
        timing_ci = day_total_interval({
            day: (row['timings']['candidate']['absolute_error'] - row['timings']['current']['absolute_error'],
                  row['paired_rider_starts']) for day, row in eligible.items()
        })
        order_ci = day_total_interval({
            day: (row['outcomes']['candidate']['trifecta']['log_loss'] -
                  row['outcomes']['current']['trifecta']['log_loss'], row['paired_races'])
            for day, row in eligible.items()
        })
        hit1_review = {}
        if 'selection_policy' in registration:
            _need(registration['selection_policy'] == FUTURE_HIT1_SELECTION_POLICY)
            hit1_ci = day_total_interval({
                day: (row['outcomes']['candidate']['trifecta']['hits']['hit1']
                      - row['outcomes']['current']['trifecta']['hits']['hit1'], row['paired_races'])
                for day, row in eligible.items()
            })
            hit1_review.update(selection_policy=registration['selection_policy'],
                               candidate_minus_current_trifecta_hit1_ci95=hit1_ci)
        missing = sorted(dates - by_day.keys())
        reasons = []
        if observed_day <= last:
            state = 'HELD_FUTURE_WINDOW_OPEN'
        elif missing:
            state = 'HELD_FUTURE_EVALUATION_DAYS'
        elif len(eligible) < FUTURE_MIN_DAYS or paired < pace.EVALUATION_MIN_RACES:
            state = 'HELD_FUTURE_PAIRED_COVERAGE'
        else:
            reasons = pace._study_reasons(arms, timing_ci)
            state = 'FUTURE_REJECTED' if reasons else 'FUTURE_VALIDATED_SHADOW_ONLY'
        report = dict(
            schema=EVALUATION_SCHEMA, state=state, **reg, observed_at=now.isoformat(), reasons=reasons,
            operational_model_changed=False, paired_jst_days=len(eligible), paired_races=paired,
            paired_rider_starts=arms['current']['timing']['starts'], missing_days=missing, arms=arms,
            coverage={key: sum(row['coverage'][key] for row in reports) for key in _COVERAGE},
            candidate_minus_current_mae_ci95_seconds=timing_ci,
            candidate_minus_current_trifecta_log_loss_ci95=order_ci,
            **hit1_review,
            by_day=[{key: row[key] for key in ('day', 'paired_races', 'paired_rider_starts', 'evidence_sha256')}
                    for row in reports],
        )
        report['state'], report['reasons'] = _hit1_future_verdict(report, state, reasons)
        return pace._seal(report)
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        raise ValueError('GORICAL_PACE_PROSPECTIVE_INVALID') from None
