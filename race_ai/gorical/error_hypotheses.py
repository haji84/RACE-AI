"""Aggregate associations from already authenticated and scored GORICAL races."""

from math import isfinite
from statistics import mean

from research.chatgpt_dt_r1.policy import checked_day, checked_sha, digest


SCHEMA = 'GORICAL_OFFICIAL_ERROR_HYPOTHESES_V1'
_CARS = frozenset(map(str, range(1, 10)))
_SUPPORT = ('complete', 'partial', 'none', 'unknown')
_WEATHER = ('present', 'absent', 'unknown')
_WEATHER_FIELDS = frozenset(('temperature_c', 'humidity_pct', 'rain_mm', 'wind_mps', 'wind_direction_deg'))
_LINES = ('supplied', 'hypotheses', 'unknown')
_OBSERVATION_COUNTS = ('verified_originals', 'held_verified_originals', 'result_revisions_in_index',
                       'revised_result_slots')
_OBSERVATION_HOLDS = ('origin_or_cipher_held', 'conflicting_verified_slot', 'origin_after_comparison_clock',
                      'official_result_unavailable', 'official_result_archive_or_admission_held',
                      'official_original_mismatch', 'official_revision_mismatch',
                      'normal_official_result_unavailable', 'forecast_distribution_held')


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _finite(value):
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def _support(count, field):
    if field is None or type(count) is not int or not 0 <= count <= field:
        return 'unknown'
    if count == field:
        return 'complete'
    return 'partial' if count else 'none'


def forecast_groups(forecast):
    """Retain fixed labels and a field size. Older missing diagnostics stay unknown."""
    forecast = _mapping(forecast)
    cars = set(_mapping(forecast.get('marginals')))
    field = len(cars) if 3 <= len(cars) <= 9 and cars <= _CARS else None
    coverage = _mapping(forecast.get('coverage'))
    state = _mapping(forecast.get('rider_state'))
    dated = None
    if field is not None and set(state) == cars and all(
            'last_race_days' in _mapping(rider) for rider in state.values()):
        days = [rider['last_race_days'] for rider in state.values()]
        if all(value is None or (_finite(value) and value >= 0) for value in days):
            dated = sum(value is not None for value in days)
    context = coverage.get('context_present')
    weather = 'unknown'
    if isinstance(context, (tuple, list)) and all(type(value) is str for value in context):
        weather = 'present' if _WEATHER_FIELDS.intersection(context) else 'absent'
    source = coverage.get('line_source')
    line = {'supplied_lines': 'supplied', 'supplied_hypotheses': 'hypotheses'}
    return dict(active_field=field, history=_support(coverage.get('riders_with_history'), field),
                dated_activity=_support(dated, field), weather=weather,
                line=line.get(source, 'unknown') if isinstance(source, str) else 'unknown')


def _strata(labels):
    return {label: dict(races=0, top4_misses=0) for label in labels}


def _count(tallies, label, miss):
    row = tallies[label]
    row['races'] += 1
    row['top4_misses'] += miss


def _label(groups, name, allowed):
    label = groups.get(name)
    return label if type(label) is str and label in allowed else 'unknown'


def _timing(half_lap, field):
    if half_lap is None:
        return 'unobserved', []
    if not isinstance(half_lap, (list, tuple)) or len(half_lap) != 2:
        return 'held', []
    pairs, hold = half_lap
    limit = field if type(field) is int and 3 <= field <= 9 else 9
    if (hold is not None or not isinstance(pairs, (list, tuple)) or len(pairs) > limit or any(
            not isinstance(pair, (list, tuple)) or len(pair) != 2 or not _finite(pair[0])
            or type(pair[1]) is not bool for pair in pairs)):
        return 'held', []
    return ('matched', [abs(error) for error, _ in pairs]) if pairs else ('unobserved', [])


def _counts(values, keys):
    return {key: value for key in keys if type(value := values.get(key)) is int and value >= 0}


def summarize_error_hypotheses(day, evaluation_sha256, counts, coverage, rows, *, timing_coverage=None,
                               exceptional_podium=None):
    """Build diagnostic associations with fixed strata and no private observations."""
    day, evaluation_sha256 = checked_day(day).isoformat(), checked_sha(evaluation_sha256)
    history, activity = _strata(_SUPPORT), _strata(_SUPPORT)
    weather, line = _strata(_WEATHER), _strata(_LINES)
    tactics = _strata(('match', 'miss', 'unobserved'))
    physics = _strata(('matched', 'held', 'unobserved'))
    scored = invalid = 0
    errors = []
    for groups, scores, half_lap in rows:
        groups, scores = _mapping(groups), _mapping(scores)
        hit = _mapping(scores.get('trifecta')).get('hit4')
        if type(hit) is not int or hit not in (0, 1):
            invalid += 1
            continue
        miss = 1 - hit
        scored += 1
        _count(history, _label(groups, 'history', _SUPPORT), miss)
        _count(activity, _label(groups, 'dated_activity', _SUPPORT), miss)
        _count(weather, _label(groups, 'weather', _WEATHER), miss)
        _count(line, _label(groups, 'line', _LINES), miss)
        back = _mapping(scores.get('back_leader')).get('hit1')
        status = {1: 'match', 0: 'miss'}.get(back, 'unobserved') if type(back) is int else 'unobserved'
        _count(tactics, status, miss)
        timing, observed = _timing(half_lap, groups.get('active_field'))
        _count(physics, timing, miss)
        errors.extend(observed)
    missing = _counts(_mapping(timing_coverage), ('missing_official_rider_times',))
    report = dict(schema=SCHEMA, day_jst=day, scoring_evaluation_sha256=evaluation_sha256,
                  scored_trifectas=scored, interpretation='DIAGNOSTIC_ASSOCIATIONS_ONLY', categories=dict(
        ability=dict(history=history), day_condition=dict(dated_activity=activity, weather=weather),
        tactics=dict(official_final_back=tactics), line=dict(line_membership=line),
        physics=dict(official_half_lap=physics, matched_rider_starts=len(errors),
                     mean_absolute_error_seconds=mean(errors) if errors else None),
        observation_error=dict(counts=_counts(_mapping(counts), _OBSERVATION_COUNTS),
                               holds=_counts(_mapping(coverage), _OBSERVATION_HOLDS),
                               missing_trifecta_metrics=invalid,
                               missing_measurements=dict(
                                   unobserved_final_back_scored_races=tactics['unobserved']['races'],
                                   unobserved_half_lap_scored_races=physics['unobserved']['races'],
                                   held_half_lap_scored_races=physics['held']['races'],
                                   missing_official_rider_times=missing.get('missing_official_rider_times'))),
    ))
    if exceptional_podium:
        report['exceptional_podium'] = dict(scope='UNIQUE_OFFICIAL_TOP_THREE_DIAGNOSTIC',
                                            trifecta=exceptional_podium)
    return dict(report, evidence_sha256=digest(report))
