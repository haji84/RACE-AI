"""Independent KEIRIN race simulation, conditioned on a strict finish.

Motion and effort are latent model quantities until calibrated against reviewed
observations. Outcome rows must carry their result availability clock.
"""

from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from itertools import groupby, permutations
import json
from math import cos, exp, fsum, isfinite, log, radians, sqrt
import re
from time import perf_counter
from zoneinfo import ZoneInfo

import numpy as np


MODEL_VERSION = 'gorical-motion-v3'
LATE_LINE_FOLLOWING_VERSION = MODEL_VERSION + '-late-line-following'
RECENT_RACE_LOAD_ABLATION_VERSION = MODEL_VERSION + '-no-recent-race-load'
COMPLETED_ACTIVITY_VERSION = MODEL_VERSION + '-verified-completed-activity'
ACCELERATION_CROSSINGS_VERSION = MODEL_VERSION + '-acceleration-crossings'
RIDER_UNCERTAINTY_VERSION = MODEL_VERSION + '-history-uncertainty'
RIDER_UNCERTAINTY_SCHEMA = 'RACE_AI_GORICAL_RIDER_UNCERTAINTY_DISTRIBUTION_V1'
RIDER_UNCERTAINTY_SCALES = (.75, 1., 1.25)
_LATE_LINE_FOLLOWING_SCALE = 0.5
PROGRAMMED_MOTION_VERSION = 'gorical-programmed-motion-v1'
RIDER_PACE_VERSION = 'gorical-rider-pace-v1'
START_VERSION = MODEL_VERSION + '-reviewed-start'
TACTICAL_VERSION = MODEL_VERSION + '-reviewed-surge-choice'
LINE_FOLLOW_VERSION = MODEL_VERSION + '-reviewed-line-follow'
RIDER_FINAL_SPEED_BOUND = .5
MIN_FINAL_PACE_SCALE = 0.94
MAX_FINAL_PACE_SCALE = 1.06
JST = ZoneInfo('Asia/Tokyo')
PHASES = ('INITIAL', 'BELL', 'FINAL_HOME', 'FINAL_BACK', 'FOURTH_CORNER', 'GOAL')
_ACTIONS = ('hold', 'lead', 'surge', 'follow', 'contest', 'sprint')
_PHASE_PACE = (12.8, 13.8, 15.0, 16.0, 16.2, 16.6)
_MAX_MOTION_BATCH = 4096
_MAX_MOTION_STEPS = 32
_MAX_MOTION_STEP_SECONDS = 20
_MIN_SAME_LANE_GAP_M = 2.0
_LANE_CLEARANCE_M = 2.05
_ROLLING_PACE_MPS = 10.0
_ROLLING_MAX_MPS = 40 / 3.6
# The timing starts during the phase that reaches FINAL_BACK or a later one.
MAX_HALF_LAP_SECONDS = (len(PHASES) - PHASES.index('FINAL_BACK')) * _MAX_MOTION_STEPS * _MAX_MOTION_STEP_SECONDS
MAX_FINAL_LAP_SECONDS = (len(PHASES) - PHASES.index('FINAL_HOME')) * _MAX_MOTION_STEPS * _MAX_MOTION_STEP_SECONDS
# The admitted official capture bounds each rider to 40 result rows and the
# conditioned original to 128 distinct source pages.
_MAX_PROFILE_RESULTS_PER_RIDER = 40
_MAX_PROFILE_SOURCE_PAGES = 128
_PROFILE_FINISH_WEIGHT = 0.5
_OFFICIAL_RACE_ID = re.compile(r'20[0-9]{10}')
_SHA256 = re.compile(r'[0-9a-f]{64}')
_MOTION_SCHEMAS = {'speed_mps': (0, 40), 'acceleration_mps2': (-6, 6)}
_CONTEXT_NUMERIC = {
    'lap_m': (200, 600), 'bank_angle_deg': (0, 60), 'straight_m': (10, 300),
    'temperature_c': (-45, 55), 'humidity_pct': (0, 100), 'rain_mm': (0, 100),
    'wind_mps': (0, 45), 'wind_direction_deg': (0, 360), 'home_direction_deg': (0, 360),
    'travel_km': (0, 5000), 'meeting_day': (1, 10),
}
_CONTEXT_LABELS = ('venue', 'time_band', 'round_type', 'season', 'grade', 'grade_round')
_VENUE_AFFINITY_MODES = ('current', 'nationwide', 'circumference', 'venue', 'hierarchical')
_VENUE_AFFINITY_FIELDS = frozenset(('venue', 'lap_m', 'bank_angle_deg', 'straight_m'))


@dataclass(frozen=True)
class SimulationConfig:
    trials: int = 1000
    max_trials: int = 1000
    tolerance: float | None = None
    recency_days: float = 21.0
    baseline_days: float = 365.0
    shrinkage: float = 8.0
    draft_strength: float = 0.19
    travel_weight: float = 1.0
    form_weight: float = 1.0
    form_estimator: str = 'decayed_average'
    ability_uncertainty_scale: float = 1.0
    ability_trend: bool = False

    def __post_init__(self):
        if (type(self.trials) is not int or type(self.max_trials) is not int
                or not 1 <= self.trials <= self.max_trials <= 100_000):
            raise ValueError('GORICAL trial budget must satisfy 1 <= trials <= max_trials <= 100000')
        if self.tolerance is not None and _bounded(self.tolerance, 0.0001, 1) is None:
            raise ValueError('GORICAL tolerance must be finite and positive')
        for value, limits in (
            (self.recency_days, (1, 365)), (self.baseline_days, (1, 3650)),
            (self.shrinkage, (0.1, 1000)), (self.draft_strength, (0, 0.5)),
            (self.travel_weight, (0, 4)), (self.form_weight, (0, 2)),
            (self.ability_uncertainty_scale, (0.5, 2)),
        ):
            if _bounded(value, *limits) is None:
                raise ValueError('GORICAL parameter lies outside its supported range')
        if self.recency_days > self.baseline_days:
            raise ValueError('GORICAL recency window exceeds baseline window')
        if (type(self.form_estimator) is not str
                or self.form_estimator not in ('decayed_average', 'mean_reverting')):
            raise ValueError('GORICAL form estimator is unsupported')
        if type(self.ability_trend) is not bool:
            raise ValueError('GORICAL ability trend must be a boolean')

    def forecast_config(self):
        """Use established wire fields for the default model and retained P1."""
        values = asdict(self)
        if self.form_estimator == 'decayed_average':
            del values['form_estimator']
        if self.ability_uncertainty_scale == 1.0:
            del values['ability_uncertainty_scale']
        if not self.ability_trend:
            del values['ability_trend']
        return values


def _clock(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        pass
    raise ValueError('GORICAL requires an explicit timezone on timestamps')


def _bounded(value, lower, upper):
    if type(value) in (int, float) and lower <= value <= upper and isfinite(value):
        return float(value)
    return None


def _context(raw):
    if not isinstance(raw, dict):
        raise ValueError('GORICAL context must be an object')
    context = {key: _bounded(raw.get(key), *bounds) for key, bounds in _CONTEXT_NUMERIC.items()}
    context.update({key: raw[key] for key in _CONTEXT_LABELS
                    if isinstance(raw.get(key), str) and raw[key]})
    return {key: value for key, value in context.items() if value is not None}


def _entrants(rows):
    cars = {}
    rider_ids = set()
    if not isinstance(rows, (tuple, list)):
        raise ValueError('GORICAL entrants must be a list')
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('GORICAL entrant must be an object')
        number, rider_id = row.get('number'), row.get('rider_id')
        if (type(number) is not int or not 1 <= number <= 9 or number in cars
                or not isinstance(rider_id, str) or not rider_id.strip() or rider_id in rider_ids):
            raise ValueError('GORICAL entrant requires unique car and rider identities')
        rider_ids.add(rider_id)
        style = row.get('style')
        cars[number] = {
            'rider_id': rider_id,
            'pre_rating': _bounded(row.get('pre_rating'), 0, 200),
            'age': _bounded(row.get('age'), 15, 90),
            'style': style if isinstance(style, str) else None,
        }
    return dict(sorted(cars.items()))


def _line_groups(groups, cars, scratches):
    if not isinstance(groups, (list, tuple)) or not groups:
        raise ValueError('GORICAL line hypothesis must contain groups')
    lines = []
    seen = set()
    for group in groups:
        if not isinstance(group, (list, tuple)) or not group:
            raise ValueError('GORICAL line group must contain car numbers')
        if any(type(car) is not int for car in group):
            raise ValueError('GORICAL line car must be an integer')
        for car in group:
            if car in seen or car not in cars and car not in scratches:
                raise ValueError('GORICAL line hypothesis has duplicate or unknown cars')
            seen.add(car)
        line = [car for car in group if car not in scratches]
        if line:
            lines.append(line)
    if not set(cars) <= seen:
        raise ValueError('GORICAL line hypothesis must cover the active field')
    return lines


def _card(race):
    race_id = race.get('race_id')
    if not isinstance(race_id, str) or not race_id:
        raise ValueError('GORICAL race_id is required')
    cutoff = _clock(race.get('cutoff_at'))
    as_of = _clock(race.get('inputs_as_of', race.get('cutoff_at')))
    if as_of > cutoff:
        raise ValueError('GORICAL input availability exceeds cutoff')
    cars = _entrants(race.get('entrants'))
    scratches = race.get('scratches', [])
    if (not isinstance(scratches, (list, tuple)) or any(type(car) is not int for car in scratches)
            or len(set(scratches)) != len(scratches) or not set(scratches) <= cars.keys()):
        raise ValueError('GORICAL scratches must refer to unique registered cars')
    cars = {car: rider for car, rider in cars.items() if car not in scratches}
    if not 3 <= len(cars) <= 9:
        raise ValueError('GORICAL requires 3–9 active riders')
    hypotheses = race.get('line_hypotheses')
    if hypotheses is not None:
        if not isinstance(hypotheses, (list, tuple)) or not hypotheses or len(hypotheses) > 32:
            raise ValueError('GORICAL requires 1–32 line hypotheses')
        lines = []
        for hypothesis in hypotheses:
            if not isinstance(hypothesis, dict):
                raise ValueError('GORICAL line hypothesis must be an object')
            weight = _bounded(hypothesis.get('weight'), 1e-12, 1e12)
            if weight is None:
                raise ValueError('GORICAL line weights must be finite and positive')
            lines.append((_line_groups(hypothesis.get('lines'), cars, scratches), weight))
        line_source = 'supplied_hypotheses'
    elif race.get('lines'):
        lines = [(_line_groups(race['lines'], cars, scratches), 1.0)]
        line_source = 'supplied_lines'
    else:
        lines = [([[car] for car in cars], 1.0)]
        line_source = 'unknown_no_assumed_team'
    return {
        'race_id': race_id, 'cutoff_at': cutoff.isoformat(), 'inputs_as_of': as_of.isoformat(),
        'cars': cars, 'scratches': sorted(scratches), 'line_hypotheses': lines,
        'line_source': line_source, 'context': _context(race.get('context') or {}),
    }, as_of


def _observations(raw, cars, as_of, race_at, activity_day):
    """Use observations with source, clock and uncertainty; do not fill gaps."""
    front, motion = {}, {}
    if not isinstance(raw, dict):
        return front, motion
    for phase in PHASES:
        row = raw.get(phase)
        if not isinstance(row, dict) or row.get('source') not in ('official', 'reviewed_video'):
            continue
        try:
            observed_available = _clock(row.get('available_at'))
        except ValueError:
            continue
        if (observed_available >= as_of or (race_at and observed_available < race_at)
                or (activity_day and observed_available.astimezone(JST).date() < activity_day)):
            continue
        leader = row.get('leader')
        if leader is None and isinstance(row.get('order'), (list, tuple)) and row['order']:
            leader = row['order'][0]
        quality = _bounded(row.get('confidence'), 0, 1)
        if not quality:
            continue
        published = observed_available.isoformat()
        if phase != 'GOAL' and type(leader) is int and leader in cars:
            front[phase] = (leader, quality, row['source'], published)
        if row['source'] != 'reviewed_video' or not isinstance(row.get('measurements'), dict):
            continue
        for car in cars:
            readings = row['measurements'].get(str(car), {})
            if not isinstance(readings, dict):
                continue
            for name, limits in _MOTION_SCHEMAS.items():
                item = readings.get(name)
                if not isinstance(item, dict):
                    continue
                value = _bounded(item.get('value'), *limits)
                error = _bounded(item.get('error'), 0.0001, 30)
                if value is not None and error is not None:
                    motion.setdefault(car, []).append((phase, name, value, error, quality, published))
    return front, motion


def _admit_history(history, target, as_of, *, reviewed_starts=None):
    accepted = {}
    superseded = set()
    start_conflicts = set()
    excluded = Counter()
    for row in history:
        if not isinstance(row, dict) or not isinstance(row.get('race_id'), str) or not row['race_id']:
            excluded['invalid_result'] += 1
            continue
        race_id = row['race_id']
        if race_id == target:
            excluded['target_race'] += 1
            continue
        try:
            available = _clock(row.get('available_at'))
        except ValueError:
            excluded['unavailable'] += 1
            continue
        if available >= as_of:
            excluded['unavailable'] += 1
            continue
        try:
            cars = _entrants(row.get('entrants'))
            finish = row.get('finish')
            if (not isinstance(finish, (tuple, list)) or len(cars) < 3 or len(finish) != len(cars)
                    or any(type(car) is not int for car in finish) or set(finish) != set(cars)):
                raise ValueError('non-strict finish')
            race_at = _clock(row['race_at']) if row.get('race_at') is not None else None
            day = date.fromisoformat(row['activity_day']) if isinstance(row.get('activity_day'), str) else None
            if ((race_at and race_at > available) or (day and day > available.astimezone(JST).date())
                    or (race_at and day and race_at.astimezone(JST).date() != day)):
                raise ValueError('result availability precedes the race')
            context = _context(row.get('context') or {})
        except ValueError:
            excluded['invalid_result'] += 1
            item = None
        else:
            observations, motion = _observations(row.get('phase_observations'), cars, as_of, race_at, day)
            back = row.get('back_leader')
            source = row.get('back_leader_source', 'official')
            source_quality = {'official': 1.0, 'secondary_archive': 0.65}
            if type(back) is int and back in cars and isinstance(source, str) and source in source_quality:
                if source == 'official' or 'FINAL_BACK' not in observations:
                    observations['FINAL_BACK'] = (back, source_quality[source], source, available.isoformat())
            item = (available, race_id, race_at, cars, tuple(finish), observations, context, motion, day)
        start = None
        if reviewed_starts is not None and item is not None and 'INITIAL' in observations:
            from .start_trial import reviewed_initial_order

            start = reviewed_initial_order(row['phase_observations']['INITIAL'], cars, observations['INITIAL'])
        # A non-strict latest result withholds the race; it never revives an
        # older strict result. Same-clock conflicts cannot be resolved by order.
        previous = accepted.get(race_id)
        if previous:
            excluded['duplicate'] += 1
            if available == previous[0]:
                if item != previous[1]:
                    superseded.add(race_id)
                if start != previous[2]:
                    start_conflicts.add(race_id)
            if available <= previous[0]:
                continue
            superseded.discard(race_id)
            start_conflicts.discard(race_id)
        accepted[race_id] = (available, item, start)
    excluded['conflicting_result'] += len(superseded)
    admitted = sorted(item for key, (_, item, _) in accepted.items() if item is not None and key not in superseded)
    if reviewed_starts is not None:
        reviewed_starts.update((key, start) for key, (_, item, start) in accepted.items()
                               if item is not None and start is not None
                               and key not in superseded and key not in start_conflicts)
    return admitted, dict(sorted((key, value) for key, value in excluded.items() if value))


def _context_match(current, past):
    support = []
    for key in _CONTEXT_LABELS:
        if key in current and key in past:
            support.append(float(current[key] == past[key]))
    for key, scale in (
        ('lap_m', 80), ('bank_angle_deg', 10), ('straight_m', 20),
        ('temperature_c', 8), ('humidity_pct', 25), ('rain_mm', 3),
        ('wind_mps', 4), ('travel_km', 250), ('meeting_day', 1),
    ):
        if key in current and key in past:
            support.append(exp(-abs(current[key] - past[key]) / scale))
    if 'wind_direction_deg' in current and 'wind_direction_deg' in past:
        support.append((1 + cos(radians(current['wind_direction_deg'] - past['wind_direction_deg']))) / 2)
    return sum(support) / len(support) if support else None


def _mean_reverting_form(rows, baseline, config):
    """Filter dated residuals from oldest activity to the prediction clock."""
    samples = sorted(((days, score) for days, score, dated, *_ in rows if dated), reverse=True)
    stationary_variance = 1 / config.shrinkage
    mean, variance = 0.0, stationary_variance
    last_age = None
    for age, simultaneous in groupby(samples, key=lambda sample: sample[0]):
        if last_age is not None:
            persistence = 2 ** (-(last_age - age) / config.recency_days)
            mean *= persistence
            variance = stationary_variance + persistence ** 2 * (variance - stationary_variance)
        scores = [score for _, score in simultaneous]
        # Equal-clock observations share one update with unit variance per result.
        observation_variance = 1 / len(scores)
        residual = fsum(scores) * observation_variance - baseline
        gain = variance / (variance + observation_variance)
        mean += gain * (residual - mean)
        variance *= 1 - gain
        last_age = age
    return 0.0 if last_age is None else mean * 2 ** (-last_age / config.recency_days)


def _damped_ability_adjustment(daily_scores, config):
    """Estimate a slow signed drift from distinct prior JST activity dates."""
    if len(daily_scores) < 4 or max(daily_scores) - min(daily_scores) < 28:
        return None
    samples = []
    for days, scores in sorted(daily_scores.items()):
        samples.append((-days / 28, fsum(scores) / len(scores),
                        exp(-days * log(2) / config.baseline_days)))
    # A constant change of baseline cancels in centered regression. Removing
    # the first day's mean explicitly keeps constant series at exactly zero.
    reference = samples[0][1]
    weight = fsum(w for _, _, w in samples)
    center_x = fsum(w * x for x, _, w in samples) / weight
    center_y = fsum(w * (score - reference) for _, score, w in samples) / weight
    covariance = fsum(w * (x - center_x) * (score - reference - center_y) for x, score, w in samples)
    variance = fsum(w * (x - center_x) ** 2 for x, _, w in samples)
    slope = covariance / (variance + config.shrinkage)
    return max(-.15, min(.15, slope * min(1.0, -center_x)))


def _venue_affinity_relation(current, past):
    """Group observations only where both known venue identities share a known circumference."""
    venue, past_venue = current.get('venue'), past.get('venue')
    if venue and past_venue and current.get('lap_m') is not None and current['lap_m'] == past.get('lap_m'):
        return 'venue' if venue == past_venue else 'peer'
    return None


def _conditioned_venue_affinity(rows, baseline, nationwide, config, mode):
    counts = {'venue': [0.0, 0.0], 'peer': [0.0, 0.0]}
    for days, score, *_, relation in rows:
        if relation is not None:
            weight = exp(-days * log(2) / config.baseline_days)
            counts[relation][0] += weight * (score - baseline)
            counts[relation][1] += weight
    venue_sum, venue_weight = counts['venue']
    peer_sum, peer_weight = counts['peer']
    strength = 2 * config.shrinkage
    if mode == 'circumference':
        venue_sum += peer_sum
        venue_weight += peer_weight
        return (venue_sum + strength * nationwide) / (venue_weight + strength) if venue_weight else nationwide

    parent = nationwide
    if mode == 'hierarchical' and peer_weight:
        # The overall baseline uses all form. This update uses only other tracks of the same length.
        parent = (peer_sum + strength * nationwide) / (peer_weight + strength)
    return (venue_sum + strength * parent) / (venue_weight + strength) if venue_weight else parent


def _rider_state(card, history, as_of, config, profile_samples=None, *, venue_mode='current'):
    samples = {rider['rider_id']: [] for rider in card['cars'].values()}
    trend_samples = {rider: {} for rider in samples} if config.ability_trend else None
    target_day = as_of.astimezone(JST).date() if trend_samples is not None else None
    context = card['context']
    common_context = context if venue_mode == 'current' else {
        key: value for key, value in context.items() if key not in _VENUE_AFFINITY_FIELDS
    }
    for available, _, race_at, entrants, finish, observations, past_context, motion, activity_day in history:
        days = (as_of - (race_at or available)).total_seconds() / 86400
        if race_at is None and activity_day is not None:
            days = (as_of.astimezone(JST).date() - activity_day).days
        trend_age = None
        if trend_samples is not None:
            event_day = activity_day or (race_at.astimezone(JST).date() if race_at else None)
            if event_day is not None:
                trend_age = (target_day - event_day).days
        ratings = [rider['pre_rating'] for rider in entrants.values() if rider['pre_rating'] is not None]
        average_rating = sum(ratings) / len(ratings) if len(ratings) >= 3 else None
        match = _context_match(common_context, past_context)
        relation = (_venue_affinity_relation(context, past_context)
                    if venue_mode not in ('current', 'nationwide') else None)
        for position, car in enumerate(finish):
            rider = entrants[car]
            if rider['rider_id'] not in samples:
                continue
            relative_finish = 1 - 2 * position / (len(finish) - 1)
            if average_rating is not None and rider['pre_rating'] is not None:
                relative_finish += max(-0.30, min(0.30, (average_rating - rider['pre_rating']) / 50))
            if trend_age is not None and 0 < trend_age <= 120:
                trend_samples[rider['rider_id']].setdefault(trend_age, []).append(relative_finish)
            fronts = {
                stage: (int(car == leader), quality, 1 / len(finish))
                for stage, (leader, quality, _, _) in observations.items()
            }
            samples[rider['rider_id']].append(
                (days, relative_finish, bool(race_at or activity_day), fronts, match, motion.get(car, ()), relation)
            )
    ratings = [rider['pre_rating'] for rider in card['cars'].values() if rider['pre_rating'] is not None]
    center = sum(ratings) / len(ratings) if len(ratings) >= 3 else None
    states = {}
    for car, rider in card['cars'].items():
        rows = samples[rider['rider_id']]
        long_sum = long_weight = recent_sum = recent_weight = context_sum = context_weight = 0.0
        tactic_sum = tactic_weight = early_sum = early_weight = 0.0
        dated = []
        movement = {name: [] for name in _MOTION_SCHEMAS}
        for days, score, has_date, fronts, match, measurements, _ in rows:
            long_factor = exp(-days * log(2) / config.baseline_days)
            recent_factor = exp(-days * log(2) / config.recency_days)
            long_sum += long_factor * score
            long_weight += long_factor
            recent_sum += recent_factor * score
            recent_weight += recent_factor
            if match is not None:
                context_weight += long_factor * match
                context_sum += long_factor * match * score
            if has_date:
                dated.append(days)
            if 'FINAL_BACK' in fronts:
                indicator, quality, chance = fronts['FINAL_BACK']
                tactic_sum += (indicator - chance) * quality * long_factor
                tactic_weight += quality * long_factor
            if 'INITIAL' in fronts:
                indicator, quality, chance = fronts['INITIAL']
                early_sum += (indicator - chance) * quality * long_factor
                early_weight += quality * long_factor
            for phase, name, measured, error, quality, _ in measurements:
                reference = _PHASE_PACE[PHASES.index(phase)] if name == 'speed_mps' else 0.0
                weight = quality * long_factor / (1 + error ** 2)
                movement[name].append((measured - reference, weight, error))
        support = {}
        for name, readings in movement.items():
            weight = sum(weight for _, weight, _ in readings)
            residual = sum(value * weight for value, weight, _ in readings)
            support[name] = {'observations': len(readings),
                             'mean_reported_error': (sum(error for _, _, error in readings) / len(readings)
                                                     if readings else None),
                             'shrunk_adjustment': residual / (weight + config.shrinkage)}
        anchor = 0.0
        if center is not None and rider['pre_rating'] is not None:
            anchor = min(0.85, max(-0.85, (rider['pre_rating'] - center) / 12))
        base = (long_sum + config.shrinkage * anchor) / (long_weight + config.shrinkage)
        affinity = (context_sum - context_weight * base) / (context_weight + config.shrinkage * 2)
        if venue_mode not in ('current', 'nationwide'):
            affinity = _conditioned_venue_affinity(rows, base, affinity, config, venue_mode)
        if profile_samples and car in profile_samples:
            for days, score in profile_samples[car]:
                long_factor = _PROFILE_FINISH_WEIGHT * exp(-days * log(2) / config.baseline_days)
                recent_factor = _PROFILE_FINISH_WEIGHT * exp(-days * log(2) / config.recency_days)
                long_sum += long_factor * score
                long_weight += long_factor
                recent_sum += recent_factor * score
                recent_weight += recent_factor
            base = (long_sum + config.shrinkage * anchor) / (long_weight + config.shrinkage)
        if config.form_estimator == 'mean_reverting':
            form = _mean_reverting_form(rows, base, config)
        else:
            form = (recent_sum - recent_weight * base) / (recent_weight + config.shrinkage)
        recent_load = sum(exp(-days / 2.5) for days in dated if days < 7)
        states[car] = {
            'observations': len(rows), 'effective_history': long_weight,
            'baseline': base, 'form': form, 'context_affinity': affinity,
            'uncertainty': 0.58 / sqrt(1 + long_weight / config.shrinkage),
            'early_tendency': early_sum / (early_weight + config.shrinkage / 2),
            'attack_tendency': tactic_sum / (tactic_weight + config.shrinkage / 2),
            'last_race_days': min(dated, default=None), 'recent_load': recent_load,
            'motion_support': support,
        }
        if trend_samples is not None:
            adjustment = _damped_ability_adjustment(trend_samples[rider['rider_id']], config)
            states[car]['ability_trend_adjustment'] = adjustment
            if adjustment is not None:
                states[car]['baseline'] += adjustment
    return states


def _line_state(card, riders, rng, count, initial_logit_offsets=None):
    hypotheses = card['line_hypotheses']
    weights = np.array([weight for _, weight in hypotheses])
    choice = rng.choice(len(hypotheses), size=count, p=weights / weights.sum())
    indices = {car: index for index, car in enumerate(card['cars'])}
    teammate = np.full((count, len(indices)), -1, dtype=np.int8)
    start = np.empty(teammate.shape, dtype=float)
    for index, (lines, _) in enumerate(hypotheses):
        mask = choice == index
        candidates = int(mask.sum())
        if not candidates:
            continue
        line_indices = [np.array([indices[car] for car in line]) for line in lines]
        heads = np.array([line[0] for line in line_indices])
        initial_logits = riders['early_tendency'][heads] * 2
        if initial_logit_offsets is not None:
            initial_logits += initial_logit_offsets[heads]
        line_order = np.argsort(-(initial_logits + rng.gumbel(size=(candidates, len(lines)))), axis=1)
        line_order = np.argsort(line_order, axis=1)
        lengths = np.array([len(line) for line in line_indices])
        gaps = (line_order[:, :, None] > line_order[:, None, :]) @ lengths
        for line_number, selectors in enumerate(line_indices):
            offsets = gaps[:, line_number, None] + np.arange(len(selectors))
            rows = np.flatnonzero(mask)[:, None]
            start[rows, selectors] = -2.4 * offsets - rng.uniform(0, 0.35, offsets.shape)
            teammate[rows, selectors[1:]] = selectors[:-1]
    return start, teammate, np.bincount(choice, minlength=len(hypotheses))


def _step_progress(travel, curvature, fraction):
    if curvature is None:
        return travel * fraction
    return (travel - curvature * (1 - fraction)) * fraction


def _crossing_fraction(remaining, travel, curvature, crossings):
    fraction = np.divide(remaining, travel, out=np.ones_like(travel), where=crossings)
    if curvature is not None:
        curved = crossings & (curvature != 0)
        initial = travel[curved] - curvature[curved]
        discriminant = initial ** 2 + 4 * curvature[curved] * remaining[curved]
        # The rationalized root remains stable for nearly constant speed.
        ratio = 2 * remaining[curved] / (initial + np.sqrt(np.maximum(discriminant, 0)))
        fraction[curved] = np.where(remaining[curved] == travel[curved], 1.0, np.clip(ratio, 0., 1.))
    return fraction


def _safe_step_curvature(distance, travel, curvature, lane, limited):
    """Preserve the linear path within a lane if any rider's curve is constrained."""
    same_lane = lane[:, :, None] == lane[:, None, :]
    gap = distance[:, None, :] - distance[:, :, None]
    end_gap = gap + (travel[:, None, :] - travel[:, :, None])
    gap_curve = curvature[:, None, :] - curvature[:, :, None]
    slope = end_gap - gap - gap_curve
    minimum_at = np.divide(-slope, 2 * gap_curve, out=np.zeros_like(gap), where=gap_curve > 0)
    inner_minimum = gap + _step_progress(end_gap - gap, gap_curve, np.clip(minimum_at, 0, 1))
    within_step = (minimum_at > 0) & (minimum_at < 1)
    other = ~np.eye(distance.shape[1], dtype=bool)
    conflict = same_lane & other & (gap >= 0) & (
        (gap < _MIN_SAME_LANE_GAP_M) | (end_gap < _MIN_SAME_LANE_GAP_M)
        | (within_step & (inner_minimum < _MIN_SAME_LANE_GAP_M)))
    unsafe = limited | conflict.any(axis=2) | conflict.any(axis=1)
    return np.where((same_lane & unsafe[:, None, :]).any(axis=2), 0., curvature)


def _record_first_crossing(recorded, *, line, distance, advanced, step_fraction, elapsed, dt, curvature=None):
    candidates = np.isinf(recorded) & (distance < line) & (advanced >= line)
    if not candidates.any():
        return
    travel = advanced - distance
    crossing_fraction = _crossing_fraction(line - distance, travel, curvature, candidates)
    # Compare against the exact position update used by the shared step.
    # A truncated step can round onto the line even when its fraction is
    # slightly smaller than the unrounded crossing fraction.
    step_end = distance + _step_progress(travel, curvature, step_fraction)
    crossed = candidates & ((crossing_fraction <= step_fraction) | (step_end >= line))
    arrival_fraction = np.minimum(crossing_fraction, step_fraction)
    recorded[crossed] = (elapsed + dt * arrival_fraction)[crossed]


def _programmed_checkpoints(schedule, context):
    if (not isinstance(schedule, (list, tuple)) or len(schedule) != 2
            or any(type(value) is not int for value in schedule)
            or not 500 <= schedule[0] <= 6000 or not 3 <= schedule[1] <= 6):
        raise ValueError('GORICAL_PROGRAMMED_DISTANCE_SCHEDULE_INVALID')
    distance, laps = schedule
    course, straight = context.get('lap_m'), context.get('straight_m')
    if course not in (333.0, 333.3, 335.0, 400.0, 500.0) or straight is None or not 0 < straight < 0.5 * course:
        raise ValueError('GORICAL_PROGRAMMED_DISTANCE_NOMINAL_GEOMETRY_REQUIRED')
    # The source ring may be nominally rounded; keep the programmed finish exact.
    homes = tuple(distance - remaining * course for remaining in range(laps - 1, 1, -1))
    if not course - 1 <= homes[0] <= 1.25 * course:
        raise ValueError('GORICAL_PROGRAMMED_DISTANCE_HOME_GEOMETRY_INVALID')
    return homes, (distance - 1.5 * course, distance - course, distance - 0.5 * course,
                   distance - min(straight, 0.3 * course), distance)


def _motion_batch(card, states, config, rng, count, *, half_lap_seconds=None, final_lap_seconds=None,
                  early_half_lap_seconds=None,
                  final_pace_scale=1.0,
                  programmed_checkpoints=None, prefix_rng=None, rider_final_speed_offsets=None,
                  weaken_late_line_following=False, omit_recent_race_load=False, acceleration_diagnostics=None,
                  initial_logit_offsets=None, tactical_surge_shifts=None, line_follow_shifts=None,
                  dynamic_diagnostics=None):
    if dynamic_diagnostics is not None:
        from .dynamic_trial import closing_lane_conflict

    cars = np.array(list(card['cars']), dtype=np.int8)
    rider_speed = (np.array([rider_final_speed_offsets.get(car, 0.0) for car in card['cars']])
                   if rider_final_speed_offsets is not None else None)
    riders = {key: np.array([state[key] for state in states.values()])
              for key in ('baseline', 'form', 'context_affinity', 'uncertainty',
                          'early_tendency', 'attack_tendency', 'recent_load')}
    distance, teammate, line_trials = _line_state(card, riders, rng, count, initial_logit_offsets)
    context = card['context']
    size = len(cars)
    rows = np.arange(count)[:, None]
    shape = (count, size)
    ability_spread = riders['uncertainty'] * config.ability_uncertainty_scale
    base = riders['baseline'] + rng.normal(size=shape) * ability_spread
    form = config.form_weight * riders['form'] + 0.34 * riders['context_affinity']
    speed = np.full(shape, _ROLLING_PACE_MPS if programmed_checkpoints is not None else 12.8)
    lane = np.zeros(shape, dtype=np.int8)
    # Fatigue and readiness are proxies from authenticated dated activity, with
    # an unresolved race-day component. They do not assert injuries or physiology.
    age = np.array([rider['age'] or 28 for rider in card['cars'].values()])
    age_curve = (np.maximum(age - 31, 0) + np.maximum(23 - age, 0)) / 40
    load_cost = 0.0 if omit_recent_race_load else 0.035 * np.minimum(riders['recent_load'], 4)
    travel = min(context.get('travel_km', 0), 1200) / 1200
    readiness_uncertainty = np.array([
        0.08 if state['last_race_days'] is None else
        0.06 + 0.10 * min(1, max(0, state['last_race_days'] - 8) / 150)
        for state in states.values()
    ])
    condition = rng.normal(size=shape) * readiness_uncertainty
    energy = np.clip(0.93 + 0.08 * form - load_cost
                     - 0.04 * travel * config.travel_weight - 0.06 * age_curve + condition, 0.52, 1.10)
    endurance = np.clip(0.90 + 0.08 * base + 0.08 * form, 0.64, 1.22)
    speed_adjustment, acceleration_adjustment = (
        np.array([state['motion_support'][name]['shrunk_adjustment'] for state in states.values()])
        for name in _MOTION_SCHEMAS
    )
    acceleration = np.clip(0.65 + 0.19 * base + 0.17 * form + 0.22 * acceleration_adjustment,
                           0.30, 1.10)
    chase = np.clip(0.6 + 0.10 * base + 0.13 * form, 0.35, 0.85)
    sprint = np.clip(0.55 + 0.18 * base + 0.20 * condition, 0.17, 0.90)
    style = np.array([rider['style'] or '' for rider in card['cars'].values()])
    front_style = np.isin(style, ('NIGE', '逃', '逃げ', '先行', 'leader', 'front', 'aggressive'))
    attack_style = np.isin(style, ('MAKURI', '捲', '捲り'))
    follow_style = np.isin(style, ('OI', 'MARK', '追', 'マーク'))
    late_style = np.isin(style, ('SASHI', '差', '差し'))
    attack = riders['attack_tendency'] * 1.8 + rng.normal(0, 0.24, shape)
    indices = np.arange(size)
    teammate_index = np.maximum(teammate, 0)
    course = context.get('lap_m', 400)
    straight = min(context.get('straight_m', 55), course * 0.3)
    banking = context.get('bank_angle_deg', 30)
    wind_speed = context.get('wind_mps', 0)
    wind_direction = context.get('wind_direction_deg')
    home_direction = context.get('home_direction_deg')
    if wind_direction is None or home_direction is None:
        # If the speed is known but the projection is not, let each sampled
        # world use one coherent unknown orientation around the course.
        wind_offset = rng.uniform(0, 2 * np.pi, (count, 1)) if wind_speed else 0.0
    else:
        wind_offset = radians(wind_direction - home_direction)
    rain = min(context.get('rain_mm', 0), 20)
    temperature = context.get('temperature_c', 18)
    humidity = context.get('humidity_pct', 60)
    weather_cost = 1 + 0.014 * rain + 0.004 * max(temperature - 23, 0) + 0.0009 * max(humidity - 60, 0)
    targets = (0.50 * course, 1.00 * course, 1.50 * course,
               2.0 * course - straight, 2.0 * course)
    homes = ()
    if programmed_checkpoints is not None:
        homes, targets = programmed_checkpoints
    measure_back = half_lap_seconds is not None or early_half_lap_seconds is not None
    measure_home = final_lap_seconds is not None or early_half_lap_seconds is not None
    if measure_back:
        # Match the simulator's FINAL_BACK checkpoint exactly. It is
        # half a lap before the finish line.
        back_line = targets[2]
        back_times = np.full(shape, np.inf)
    if measure_home:
        home_line = targets[1]
        home_times = np.full(shape, np.inf)
    track_lap_times = measure_home or measure_back
    if track_lap_times:
        phase_start = np.zeros((count, 1))
    pace = _PHASE_PACE[1:]
    if final_pace_scale != 1.0:
        # The next stages start after the first rider passes FINAL_BACK.
        pace = pace[:3] + tuple(value * final_pace_scale for value in pace[3:])
    pressure = (-0.38, -0.12, 0.11, 0.30, 0.62)
    headings = (0.0, 0.0, np.pi, np.pi * 1.65, 2 * np.pi)
    initial = cars[np.argsort(-distance, axis=1)]
    orders = [initial]
    phase_actions = [{action: 0 for action in _ACTIONS}]
    phase_motion = [np.stack((speed, distance, energy), axis=2).sum(axis=0)]
    checkpoints = [(None, target) for target in homes] + list(enumerate(targets))
    for phase, target in checkpoints:
        rolling = phase is None
        stage = 0 if rolling else phase
        step_rng = prefix_rng if rolling else rng
        stage_pace = _ROLLING_PACE_MPS if rolling else pace[stage]
        terminal_speed_offset = rider_speed if stage >= 3 else None
        follow_suppression = (0.31 * _LATE_LINE_FOLLOWING_SCALE
                              if weaken_late_line_following and stage >= 3 else 0.31)
        accumulated = np.zeros(len(_ACTIONS), dtype=int)
        final = stage == len(targets) - 1
        checkpoint_reached = np.zeros((count, 1), dtype=bool)
        elapsed = np.zeros((count, 1))
        finish_time = np.full(shape, np.inf)
        finish_motion = np.zeros((*shape, 3))
        first_surge_opportunity = (np.ones(shape, dtype=bool)
                                   if tactical_surge_shifts is not None and not rolling and stage == 1 else None)
        first_line_opportunity = (np.ones(shape, dtype=bool)
                                  if line_follow_shifts is not None and not rolling and stage == 3 else None)
        for step in range(_MAX_MOTION_STEPS):
            active = ~checkpoint_reached
            if not active.any():
                break
            ahead_gap = distance[:, None, :] - distance[:, :, None]
            nearest = np.min(np.where(ahead_gap > 0, ahead_gap, np.inf), axis=2)
            front_gap = distance.max(axis=1, keepdims=True) - distance
            same_lane = lane[:, :, None] == lane[:, None, :]
            wheel_gap = np.min(np.where(same_lane & (ahead_gap > 0), ahead_gap, np.inf), axis=2)
            drafting = np.exp(-np.maximum(wheel_gap - 1.8, 0) / 5.4)
            own_gap = distance[rows, teammate_index] - distance
            can_follow = (teammate >= 0) & (own_gap > 0) & (own_gap < 11)
            own_pace = speed[rows, teammate_index]
            style_effect = (0.24 * front_style * (stage <= 2) + 0.27 * attack_style * (1 <= stage <= 3)
                            - 0.18 * follow_style * can_follow + 0.23 * late_style * final)
            willingness = (attack + style_effect + 0.14 * base + 0.75 * (energy - 0.52)
                           + pressure[stage] - follow_suppression * can_follow + step_rng.normal(0, 0.19, shape))
            close = (nearest < 7) & (front_gap > 1.5)
            action = np.zeros(shape, dtype=np.int8)
            action[(front_gap < 2) & (willingness > -0.02)] = 1
            action[(front_gap > 2) & (willingness > 0.31)] = 2
            action[can_follow & (willingness <= 0.31)] = 3
            action[close & (willingness > 0.22) & (energy > 0.18)] = 4
            if stage == 4:
                action[(energy > 0.11) & (willingness > 0.22)] = 5
            if first_surge_opportunity is not None:
                # Change only the first eligible surge choice. Motion, lane
                # clearance and effort use the usual rules.
                eligible = active & first_surge_opportunity & (front_gap > 2) & ~can_follow & ~close
                choose_surge = willingness > 0.31 - tactical_surge_shifts
                action[eligible] = 2 * choose_surge[eligible]
                first_surge_opportunity[eligible] = False
            if first_line_opportunity is not None:
                eligible = (active & first_line_opportunity & can_follow & (front_gap > 2) & ~close
                            & (line_follow_shifts != 0))
                keep_following = willingness <= 0.31 + line_follow_shifts
                action[eligible] = 2 + keep_following[eligible]
                first_line_opportunity[eligible] = False
            desired_lane = np.isin(action, (2, 4, 5)) & close & (wheel_gap < 7)
            if stage >= 3:
                desired_lane |= (lane == 1) & (wheel_gap < 3.5)
            lane_clearance = np.where(desired_lane, 1, 0)
            obstruction = np.any((lane_clearance[:, :, None] == lane[:, None, :])
                                 & (np.abs(ahead_gap) < _LANE_CLEARANCE_M)
                                 & (indices[:, None] != indices[None, :]), axis=2)
            if dynamic_diagnostics is not None and stage >= 3:
                considered = active & ~obstruction & (lane_clearance != lane) & np.isin(action, (2, 4, 5))
                if final:
                    considered &= np.isinf(finish_time)
                deferred = considered & closing_lane_conflict(
                    ahead_gap, speed, lane, lane_clearance, clearance_m=_LANE_CLEARANCE_M)
                dynamic_diagnostics['dynamic_lateral_actions_considered'] += int(np.count_nonzero(considered))
                dynamic_diagnostics['dynamic_lateral_actions_deferred'] += int(np.count_nonzero(deferred))
                lane_clearance[deferred] = lane[deferred]
                action[deferred] = np.where(can_follow[deferred], 3, 0)
            lane = np.where(active & ~obstruction, lane_clearance, lane)
            headwind = wind_speed * np.cos(wind_offset - headings[stage])
            drag = (np.maximum(speed + headwind, 2) / 16) ** 2 * (1 - config.draft_strength * drafting)
            impulse = np.take(np.array((0.0, 0.42, 1.15, 0.15, 0.78, 1.54)), action)
            desired_speed = (stage_pace + 0.75 * base + 0.40 * form + impulse
                             + 0.23 * speed_adjustment + 0.47 * drafting - 0.43 * (drag - 1) + sprint * (action == 5)
                             - 2.4 * np.maximum(0.37 - energy, 0) - 0.04 * rain)
            follow_speed = own_pace + (own_gap - 2.4) * chase / 5
            desired_speed = np.where(action == 3, np.maximum(desired_speed - 0.45, follow_speed), desired_speed)
            if terminal_speed_offset is not None:
                # Apply the rider's own correction to the resolved target.
                # Following still responds to the teammate's actual trajectory.
                desired_speed += terminal_speed_offset
            if rolling:
                desired_speed = np.minimum(desired_speed, _ROLLING_MAX_MPS)
            # Update motion simultaneously, using the front's distance to
            # define the clock of a track-side checkpoint.
            dt = np.clip((target - distance.max(axis=1, keepdims=True)) /
                         (max(1, 3 - step) * np.maximum(speed.max(axis=1, keepdims=True), 8)),
                         1.5, _MAX_MOTION_STEP_SECONDS)
            next_speed = np.clip(speed + np.clip(desired_speed - speed, -1.15 * dt, acceleration * dt),
                                 8, 22.5)
            effective_speed = (speed + next_speed) / 2
            if stage in (2, 3):
                effective_speed -= lane * (0.52 + max(0, 30 - banking) * 0.012)
            advanced = distance + effective_speed * dt
            if acceleration_diagnostics is not None:
                free_advance = advanced.copy()
            # Riders cannot overtake through another body in the same lane.
            # Cars move to a clear neighboring lane before overtaking.
            previous_order = np.argsort(-distance, axis=1)
            front_per_lane = np.full((count, 2), np.inf)
            each_row = rows[:, 0]
            for rank in range(size):
                car_index = previous_order[:, rank]
                own_lane = lane[each_row, car_index]
                bound = front_per_lane[each_row, own_lane] - _MIN_SAME_LANE_GAP_M
                progress = np.minimum(advanced[each_row, car_index], bound)
                advanced[each_row, car_index] = progress
                front_per_lane[each_row, own_lane] = progress
            travel = advanced - distance
            actual_speed = np.maximum(travel / dt, 0)
            effort = (0.00035 * actual_speed + 0.0026 * (impulse + np.maximum(next_speed - speed, 0))
                      + 0.0018 * drag + 0.0008 * lane) * weather_cost / endurance
            recovery = 0.003 * drafting * np.isin(action, (0, 3))
            next_energy = np.clip(energy - (effort - recovery) * dt, 0.02, 1.15)
            stepped_speed = np.clip(actual_speed, 5.0, 22.5)
            curvature = None
            speed_start, speed_change = speed, stepped_speed - speed
            if acceleration_diagnostics is not None:
                proposed = (next_speed - speed) * dt / 2
                curvature = _safe_step_curvature(distance, travel, proposed, lane, advanced < free_advance)
                curved = curvature != 0
                acceleration_diagnostics['acceleration_eligible_rider_steps'] += int(np.count_nonzero(
                    active & (proposed != 0)))
                acceleration_diagnostics['acceleration_aware_rider_steps'] += int(np.count_nonzero(active & curved))
                # The derivative of the same distance curve is the speed at
                # the selected clock, including the lane's progress penalty.
                speed_start = np.where(curved, (travel - curvature) / dt, speed)
                speed_change = np.where(curved, 2 * curvature / dt, speed_change)
            crossings = (distance < target) & (advanced >= target) & active
            crossing_fraction = _crossing_fraction(target - distance, travel, curvature, crossings)
            if final:
                # Use the first integrated segment on which each rider reaches
                # the line. Continue to move earlier finishers out of the way.
                pending = np.isinf(finish_time)
                accumulated += np.bincount(action[pending & active], minlength=len(_ACTIONS))
                newly_finished = crossings & pending
                finish_time[newly_finished] = (elapsed + dt * crossing_fraction)[newly_finished]
                finish_motion[newly_finished] = np.stack((
                    speed_start + speed_change * crossing_fraction,
                    np.full(shape, target),
                    energy + (next_energy - energy) * crossing_fraction,
                ), axis=2)[newly_finished]
                checkpoint_reached |= np.all(np.isfinite(finish_time), axis=1, keepdims=True)
                fraction = active
            else:
                if not rolling:
                    accumulated += np.bincount(action[np.broadcast_to(active, shape)], minlength=len(_ACTIONS))
                fraction = crossing_fraction.min(axis=1, keepdims=True) * active
                checkpoint_reached |= crossings.any(axis=1, keepdims=True)
            if measure_back and stage >= 2:
                _record_first_crossing(back_times, line=back_line, distance=distance,
                                       advanced=advanced, step_fraction=fraction,
                                       elapsed=phase_start + elapsed, dt=dt, curvature=curvature)
            if measure_home and stage >= 1:
                _record_first_crossing(home_times, line=home_line, distance=distance,
                                       advanced=advanced, step_fraction=fraction,
                                       elapsed=phase_start + elapsed, dt=dt, curvature=curvature)
            elapsed += dt * fraction
            if curvature is None:
                speed += speed_change * fraction
            else:
                speed[:] = np.where(active, speed_start + speed_change * fraction, speed)
            energy += (next_energy - energy) * fraction
            distance += _step_progress(travel, curvature, fraction)
            if curvature is not None and not final:
                distance[crossings & (crossing_fraction == fraction)] = target
        if not checkpoint_reached.all():
            raise ValueError('GORICAL_MOTION_CHECKPOINT_UNREACHABLE_WITHIN_STEP_BUDGET')
        if not final and track_lap_times:
            phase_start += elapsed
        if rolling and target != homes[0]:
            continue
        order = np.argsort(finish_time if final else -distance, axis=1)
        summary = finish_motion if final else np.stack((speed, distance, energy), axis=2)
        if rolling:
            # For the longer race, INITIAL reports the first completed home lap.
            orders[0] = cars[order]
            phase_motion[0] = summary.sum(axis=0)
        else:
            orders.append(cars[order])
            phase_actions.append(dict(zip(_ACTIONS, map(int, accumulated))))
            phase_motion.append(summary.sum(axis=0))
    if half_lap_seconds is not None:
        np.subtract(phase_start + finish_time, back_times, out=half_lap_seconds)
        if not np.isfinite(half_lap_seconds).all() or not (half_lap_seconds > 0).all():
            raise ValueError('GORICAL_HALF_LAP_CROSSING_UNAVAILABLE')
    if final_lap_seconds is not None:
        np.subtract(phase_start + finish_time, home_times, out=final_lap_seconds)
    if early_half_lap_seconds is not None:
        # Subtract paired crossing times before taking any distribution summaries.
        early_half_lap_seconds.fill(np.inf)
        np.subtract(back_times, home_times, out=early_half_lap_seconds, where=np.isfinite(back_times))
    return orders, phase_actions, phase_motion, line_trials


def _probability_table(rows, cars):
    n, size = rows.shape
    powers = 10 ** np.arange(size - 1, -1, -1)
    keys, counts = np.unique(rows @ powers, return_counts=True)
    order = {'-'.join(str(int(key))): int(count) / n for key, count in zip(keys, counts)}
    ranks = np.stack([np.bincount(rows[:, rank], minlength=10) / n for rank in range(size)])
    positions = {str(car): ranks[:, car].tolist() for car in cars}
    return {
        'order': order,
        'leader': {car: probabilities[0] for car, probabilities in positions.items()},
        'positions': positions,
    }


def _distribution(rows, cars, depth):
    n = len(rows)
    combinations = {'-'.join(map(str, order)): 0.0 for order in permutations(cars, depth)}
    weights = 10 ** np.arange(depth - 1, -1, -1)
    keys, counts = np.unique(rows[:, :depth] @ weights, return_counts=True)
    combinations.update({'-'.join(str(int(key))): int(count) / n for key, count in zip(keys, counts)})
    return combinations


def _sha(document):
    raw = json.dumps(document, separators=(',', ':'), sort_keys=True, allow_nan=False)
    return sha256(raw.encode()).hexdigest()


def _history_digest(history):
    return _sha([(available.isoformat(), race_id, race_at.isoformat() if race_at else None,
                  cars, finish, observed, context, movement, day.isoformat() if day else None)
                 for available, race_id, race_at, cars, finish, observed, context, movement, day in history])


def _observed_half_width(trials, winner_counts, trifecta_counts):
    rates = np.concatenate((winner_counts, trifecta_counts)) / trials
    z = 1.96
    return float(z / (1 + z * z / trials) * np.sqrt(
        np.max(rates * (1 - rates)) / trials + z * z / (4 * trials * trials)))


def _line_role_corrections(card, corrections):
    if card['line_source'] != 'supplied_lines':
        raise ValueError('GORICAL_LINE_ROLE_REQUIRES_SUPPLIED_LINES')
    if type(corrections) is not dict:
        raise ValueError('GORICAL_LINE_ROLE_CORRECTIONS_INVALID')
    values = {}
    for car, value in corrections.items():
        bounded = _bounded(value, -.25, .25)
        if type(car) is not int or car not in card['cars'] or bounded is None:
            raise ValueError('GORICAL_LINE_ROLE_CORRECTIONS_INVALID')
        values[car] = bounded
    return values


def _rider_final_speed_offsets(cars, adjustments):
    if type(adjustments) is not dict or not adjustments:
        raise ValueError('GORICAL_RIDER_FINAL_SPEED_OFFSETS_INVALID')
    offsets = {}
    for car, value in adjustments.items():
        delta = _bounded(value, -RIDER_FINAL_SPEED_BOUND, RIDER_FINAL_SPEED_BOUND)
        if type(car) is not int or car not in cars or delta is None:
            raise ValueError('GORICAL_RIDER_FINAL_SPEED_OFFSETS_INVALID')
        offsets[car] = delta if delta else 0.0
    return offsets


def _official_race_day(race_id):
    if (type(race_id) is not str or _OFFICIAL_RACE_ID.fullmatch(race_id) is None
            or not 1 <= int(race_id[8:10]) <= 99 or not 1 <= int(race_id[10:]) <= 12):
        raise ValueError('GORICAL_PROFILE_FINISH_INVALID_RACE')
    try:
        return date.fromisoformat(race_id[:8])
    except ValueError:
        raise ValueError('GORICAL_PROFILE_FINISH_INVALID_RACE') from None


def _profile_finish_inputs(card, admitted, as_of, packet):
    """Validate the shape of caller-authenticated evidence; never infer identity."""
    invalid = 'GORICAL_PROFILE_FINISH_EVIDENCE_INVALID'
    if type(packet) is not dict or set(packet) != {'proof_sha256', 'events'}:
        raise ValueError(invalid)
    proof, events = packet['proof_sha256'], packet['events']
    if (type(proof) is not str or _SHA256.fullmatch(proof) is None or type(events) is not list
            or not 1 <= len(events) <= len(card['cars']) * _MAX_PROFILE_RESULTS_PER_RIDER):
        raise ValueError(invalid)
    target_day = _official_race_day(card['race_id'])
    if target_day != _clock(card['cutoff_at']).astimezone(JST).date():
        raise ValueError(invalid)

    counts, by_race, seen, sources = Counter(), {}, set(), set()
    full_race_ids = {row[1] for row in admitted}
    effective = []
    for event in events:
        if type(event) is not dict or set(event) != {
            'car', 'race_id', 'published_at', 'rank', 'field_size', 'source_sha256'
        }:
            raise ValueError(invalid)
        car, rid, rank, size, source = (event[key] for key in (
            'car', 'race_id', 'rank', 'field_size', 'source_sha256'
        ))
        if (type(car) is not int or car not in card['cars'] or type(size) is not int
                or not 5 <= size <= 9 or type(rank) is not int or not 1 <= rank <= size
                or type(source) is not str or _SHA256.fullmatch(source) is None):
            raise ValueError(invalid)
        try:
            race_day = _official_race_day(rid)
            published = _clock(event['published_at'])
            published_day = published.astimezone(JST).date()
        except (ValueError, OverflowError):
            raise ValueError(invalid) from None
        days = (target_day - race_day).days
        if (not 8 <= days <= 30 or published_day < race_day or published > as_of
                or (car, rid) in seen or by_race.setdefault(rid, size) != size):
            raise ValueError(invalid)
        seen.add((car, rid))
        sources.add(source)
        counts[car] += 1
        if counts[car] > _MAX_PROFILE_RESULTS_PER_RIDER or len(sources) > _MAX_PROFILE_SOURCE_PAGES:
            raise ValueError(invalid)
        if rid not in full_race_ids:
            effective.append(dict(event, days=days, published_at=published.isoformat()))

    effective.sort(key=lambda event: (event['car'], event['race_id']))
    samples = {}
    for event in effective:
        score = 1 - 2 * (event['rank'] - 1) / (event['field_size'] - 1)
        samples.setdefault(event['car'], []).append((event['days'], score))
    return samples, dict(proof_sha256=proof, effective_events_sha256=_sha(effective))


def _same_line_back_to_winner(lines, back_leaders, winners):
    car_line = np.zeros(10, dtype=int)
    for line, cars in enumerate(lines):
        car_line[cars] = line
    back_lines, winner_lines = car_line[back_leaders], car_line[winners]
    back_counts = np.bincount(back_lines, minlength=len(lines)) / len(back_lines)
    winner_counts = np.bincount(winner_lines, minlength=len(lines)) / len(winner_lines)
    return dict(same_trial=float(np.mean(back_lines == winner_lines)),
                independent_marginals=float(back_counts @ winner_counts))


def _joint_finish_time(cars, finish_order, half_lap_seconds):
    """Contrast coupled results with independent timing and exacta samples."""
    car_index = np.zeros(10, dtype=int)
    car_index[list(cars)] = np.arange(len(cars))
    first, second = car_index[finish_order[:, :2]].T
    sample = np.arange(len(first))
    comparisons = half_lap_seconds[:, :, None] < half_lap_seconds[:, None, :]
    exacta = np.bincount(first * len(cars) + second, minlength=len(cars) ** 2).reshape((len(cars), -1))
    return dict(same_trial=float(comparisons[sample, first, second].mean()),
                factorized_exacta_timing=float(np.sum(comparisons.sum(axis=0) * exacta) / len(first) ** 2))


def predict(race, history, *, seed, config=None, include_half_lap_times=False, final_pace_scale=1.0,
            line_role_form: dict[int, float] | None = None, profile_finish_evidence=None, programmed_distance=None,
            rider_final_speed_mps: dict[int, float] | None = None, include_final_lap_times=False,
            allow_missing_final_lap_times=False, include_early_half_lap_times=False,
            allow_missing_early_half_lap_times=False, weaken_late_line_following=False,
            omit_recent_race_load=False, acceleration_aware_crossings=False, completed_activity_days=None,
            reviewed_start=False, tactical_evidence=None, _matchup_evidence=None, observed_line_follow=None,
            _dynamic_review=None, include_line_joint=False, _profile_home_evidence=None, include_joint_finish_time=False,
            _include_joint_finish_samples=False, _venue_affinity_mode='current', _venue_transition_mode=None,
            _history_uncertainty_scales=None):
    """Simulate a card without market inputs.

    Private rider lap and half-lap telemetry require caller-verified geometry.
    An incomplete full-lap or early half-lap observation can be dropped from the same simulation.
    The early half-lap times require both individual home and back crossings.
    Non-unit pace scaling is limited to one fixed paired research batch.
    Research role corrections require one known lineup.
    Profile finishes require caller-authenticated official evidence.
    Programmed distance extends a rolling pack using caller-authenticated nominal geometry.
    Research rider speed offsets and optional line-following utility apply after FINAL_BACK.
    The research load ablation removes only the initial energy cost of dated recent starts.
    Independently verified completions outside ranking history can contribute to that same cost.
    Research acceleration-aware crossings use the same curve for position, speed and the clock.
    Research opening placement may use caller-authenticated, complete reviewed INITIAL orders.
    Research tactical evidence must be an independently reviewed surge-choice packet.
    The official profile H-count prior is a separate fixed research input for the same surge choice.
    A bound observed line fit adjusts only the first open following choice after FINAL_BACK.
    Optional line diagnostics pair FINAL_BACK and GOAL leaders within each trial.
    Research venue modes require the caller to verify known geometry for each historical card.
    The previous-venue transition hypotheses use a fixed, separate research batch.
    Research history uncertainty changes only the sampled spread before motion.
    """
    started = perf_counter()
    if type(seed) is not int or seed < 0:
        raise ValueError('GORICAL seed must be a nonnegative integer')
    config = SimulationConfig() if config is None else config
    if not isinstance(config, SimulationConfig):
        raise ValueError('GORICAL config must be a SimulationConfig')
    if type(_venue_affinity_mode) is not str or _venue_affinity_mode not in _VENUE_AFFINITY_MODES:
        raise ValueError('GORICAL venue affinity mode is unsupported')
    final_pace_scale = _bounded(final_pace_scale, MIN_FINAL_PACE_SCALE, MAX_FINAL_PACE_SCALE)
    if final_pace_scale is None:
        raise ValueError('GORICAL_FINAL_PACE_SCALE_INVALID')
    # A different late trajectory may consume a different number of random
    # draws. One fixed batch preserves the same early draw stream for all trials.
    if final_pace_scale != 1.0 and (config.tolerance is not None or config.trials > _MAX_MOTION_BATCH):
        raise ValueError('GORICAL_FINAL_PACE_REQUIRES_FIXED_SINGLE_BATCH')
    if type(weaken_late_line_following) is not bool:
        raise ValueError('GORICAL_LATE_LINE_FOLLOWING_FLAG')
    if type(omit_recent_race_load) is not bool:
        raise ValueError('GORICAL_RECENT_RACE_LOAD_FLAG')
    if type(acceleration_aware_crossings) is not bool:
        raise ValueError('GORICAL_ACCELERATION_CROSSINGS_FLAG')
    if type(reviewed_start) is not bool:
        raise ValueError('GORICAL_REVIEWED_START_FLAG')
    if _profile_home_evidence is not None and (
        config != SimulationConfig(trials=1000, max_trials=1000) or final_pace_scale != 1.
        or any(value is not None for value in (tactical_evidence, programmed_distance, _matchup_evidence,
                                               profile_finish_evidence, line_role_form, rider_final_speed_mps,
                                               completed_activity_days, observed_line_follow, _dynamic_review))
        or any((reviewed_start, weaken_late_line_following, omit_recent_race_load,
                acceleration_aware_crossings, include_line_joint, include_half_lap_times,
                include_final_lap_times, include_early_half_lap_times))
    ):
        raise ValueError('GORICAL_PROFILE_HOME_FIXED_RESEARCH')
    if reviewed_start and (
        config != SimulationConfig(trials=config.trials, max_trials=config.trials)
        or config.trials > _MAX_MOTION_BATCH or final_pace_scale != 1.
        or any((line_role_form is not None, profile_finish_evidence is not None, programmed_distance is not None,
                rider_final_speed_mps is not None, completed_activity_days is not None, weaken_late_line_following,
                omit_recent_race_load, acceleration_aware_crossings))
    ):
        raise ValueError('GORICAL_REVIEWED_START_REQUIRES_SINGLE_UNPERTURBED_BATCH')
    if tactical_evidence is not None and (
        config != SimulationConfig(trials=config.trials, max_trials=config.trials) or config.trials > 1000
        or final_pace_scale != 1. or reviewed_start
        or any((line_role_form is not None, profile_finish_evidence is not None, programmed_distance is not None,
                rider_final_speed_mps is not None, completed_activity_days is not None, weaken_late_line_following,
                omit_recent_race_load, acceleration_aware_crossings))
    ):
        raise ValueError('GORICAL_TACTICAL_REQUIRES_SINGLE_UNPERTURBED_BATCH')
    if (omit_recent_race_load or completed_activity_days is not None) and (
        config != SimulationConfig(trials=config.trials, max_trials=config.trials)
        or config.trials > _MAX_MOTION_BATCH or final_pace_scale != 1.0 or programmed_distance is not None
        or line_role_form is not None or profile_finish_evidence is not None or rider_final_speed_mps is not None
        or weaken_late_line_following or (completed_activity_days is not None
                                        and (omit_recent_race_load or acceleration_aware_crossings))
    ):
        raise ValueError('GORICAL_RECENT_RACE_LOAD_REQUIRES_SINGLE_UNPERTURBED_BATCH')
    card, as_of = _card(race)
    if _history_uncertainty_scales is not None:
        if (type(_history_uncertainty_scales) is not tuple or len(_history_uncertainty_scales) != 2
                or any(type(scale) not in (int, float) or scale not in RIDER_UNCERTAINTY_SCALES
                       for scale in _history_uncertainty_scales)):
            raise ValueError('GORICAL_RIDER_UNCERTAINTY_PROFILE')
        if (config != SimulationConfig(trials=config.trials, max_trials=config.trials)
                or config.trials > 1000 or final_pace_scale != 1. or _venue_affinity_mode != 'current'
                or any(value is not None for value in (
                    _venue_transition_mode, line_role_form, profile_finish_evidence, programmed_distance,
                    rider_final_speed_mps, completed_activity_days, tactical_evidence, _matchup_evidence,
                    observed_line_follow, _dynamic_review, _profile_home_evidence))
                or any((weaken_late_line_following, omit_recent_race_load, acceleration_aware_crossings,
                        reviewed_start, include_half_lap_times, include_final_lap_times, include_early_half_lap_times,
                        include_line_joint, include_joint_finish_time, _include_joint_finish_samples))):
            raise ValueError('GORICAL_RIDER_UNCERTAINTY_FIXED_RESEARCH')
        cutoff = _clock(card['cutoff_at'])
        if (as_of != cutoff - timedelta(minutes=15)
                or _official_race_day(card['race_id']) != cutoff.astimezone(JST).date()
                or card['context'].get('venue') != card['race_id'][8:10]
                or any(re.fullmatch(r'official:(?!000000)[0-9]{6}', rider['rider_id']) is None
                       for rider in card['cars'].values())):
            raise ValueError('GORICAL_RIDER_UNCERTAINTY_TARGET')
    if (type(include_joint_finish_time) is not bool or type(_include_joint_finish_samples) is not bool
            or ((include_joint_finish_time or _include_joint_finish_samples) and not include_half_lap_times)):
        raise ValueError('GORICAL_JOINT_FINISH_REQUIRES_HALF_LAP_TELEMETRY')
    if type(include_line_joint) is not bool:
        raise ValueError('GORICAL_LINE_JOINT_FLAG')
    if include_line_joint:
        lines = card['line_hypotheses'][0][0]
        if (card['line_source'] != 'supplied_lines' or not 2 <= len(lines)
                or not any(len(line) > 1 for line in lines)):
            raise ValueError('GORICAL_LINE_JOINT_REQUIRES_PUBLISHED_GROUPS')
    dynamic_binding = None
    if _dynamic_review is not None:
        from .dynamic_trial import DYNAMIC_SCHEMA, DYNAMIC_VERSION, _approved_review

        dynamic_binding = _approved_review(_dynamic_review, as_of)
        if dynamic_binding is not None and (
            config != SimulationConfig(trials=config.trials, max_trials=config.trials)
            or config.trials > _MAX_MOTION_BATCH or final_pace_scale != 1.0 or programmed_distance is not None
            or any(value is not None for value in (line_role_form, profile_finish_evidence, rider_final_speed_mps,
                                                   completed_activity_days, tactical_evidence, _matchup_evidence,
                                                   observed_line_follow))
            or weaken_late_line_following or omit_recent_race_load or acceleration_aware_crossings or reviewed_start
        ):
            raise ValueError('GORICAL_DYNAMIC_REQUIRES_FIXED_UNPERTURBED_BATCH')
    line_follow_vector = None
    if observed_line_follow is not None:
        from .line_trial import MAX_LINE_FOLLOW_SHIFT, ObservedFollowingFit

        if (not isinstance(observed_line_follow, ObservedFollowingFit)
                or card['line_source'] != 'supplied_lines' or _sha(card) != observed_line_follow.card_sha256):
            raise ValueError('GORICAL_LINE_FOLLOW_CARD_BINDING')
        if (config != SimulationConfig(trials=config.trials, max_trials=config.trials) or config.trials > 1000
                or final_pace_scale != 1. or reviewed_start
                or any(value is not None for value in (line_role_form, profile_finish_evidence, programmed_distance,
                                                       rider_final_speed_mps, completed_activity_days,
                                                       tactical_evidence, _matchup_evidence))
                or weaken_late_line_following or omit_recent_race_load or acceleration_aware_crossings):
            raise ValueError('GORICAL_LINE_FOLLOW_REQUIRES_SINGLE_UNPERTURBED_BATCH')
        shifts = dict(observed_line_follow.adjustments)
        rear_cars = {car for line in card['line_hypotheses'][0][0] for car in line[1:]}
        if (not shifts or shifts.keys() - rear_cars
                or type(observed_line_follow.evidence_sha256) is not str
                or not _SHA256.fullmatch(observed_line_follow.evidence_sha256)
                or any(_bounded(value, -MAX_LINE_FOLLOW_SHIFT, MAX_LINE_FOLLOW_SHIFT) in (None, 0)
                       for value in shifts.values())):
            raise ValueError('GORICAL_LINE_FOLLOW_OFFSETS')
        line_follow_vector = np.array([shifts.get(car, 0.) for car in card['cars']])
    if acceleration_aware_crossings and (
        config != SimulationConfig(trials=config.trials, max_trials=config.trials)
        or config.trials > _MAX_MOTION_BATCH or final_pace_scale != 1.0 or programmed_distance is not None
        or line_role_form is not None or profile_finish_evidence is not None or rider_final_speed_mps is not None
        or weaken_late_line_following or omit_recent_race_load or 'lap_m' not in card['context']
    ):
        raise ValueError('GORICAL_ACCELERATION_CROSSINGS_REQUIRES_FIXED_OFFICIAL_GEOMETRY')
    if weaken_late_line_following:
        if card['line_source'] != 'supplied_lines' or not any(len(line) > 1 for line in card['line_hypotheses'][0][0]):
            raise ValueError('GORICAL_LATE_LINE_FOLLOWING_REQUIRES_LINES')
        if (config != SimulationConfig(trials=config.trials, max_trials=config.max_trials)
                or config.trials > _MAX_MOTION_BATCH or final_pace_scale != 1.0 or programmed_distance is not None
                or line_role_form is not None or profile_finish_evidence is not None or rider_final_speed_mps is not None):
            raise ValueError('GORICAL_LATE_LINE_FOLLOWING_REQUIRES_SINGLE_UNPERTURBED_BATCH')
    rider_speed_offsets = None
    if rider_final_speed_mps is not None:
        if (config != SimulationConfig(trials=config.trials, max_trials=config.max_trials)
                or config.trials > _MAX_MOTION_BATCH or final_pace_scale != 1.0
                or programmed_distance is not None or line_role_form is not None or profile_finish_evidence is not None):
            raise ValueError('GORICAL_RIDER_FINAL_SPEED_REQUIRES_SINGLE_UNPERTURBED_BATCH')
        rider_speed_offsets = _rider_final_speed_offsets(card['cars'], rider_final_speed_mps)
    programmed_checkpoints = programmed_evidence = prefix_rng = None
    if programmed_distance is not None:
        if (config != SimulationConfig(trials=config.trials, max_trials=config.max_trials)
                or config.trials > _MAX_MOTION_BATCH or final_pace_scale != 1.0
                or line_role_form is not None or profile_finish_evidence is not None):
            raise ValueError('GORICAL_PROGRAMMED_DISTANCE_REQUIRES_SINGLE_UNPERTURBED_BATCH')
        programmed_checkpoints = _programmed_checkpoints(programmed_distance, card['context'])
        programmed_evidence = dict(distance_m=programmed_distance[0], laps=programmed_distance[1])
    if profile_finish_evidence is not None and (
        config.form_estimator != 'decayed_average' or final_pace_scale != 1.0 or line_role_form is not None
    ):
        raise ValueError('GORICAL_PROFILE_FINISH_REQUIRES_UNPERTURBED_FORM')
    corrections = _line_role_corrections(card, line_role_form) if line_role_form is not None else None
    if include_half_lap_times and 'lap_m' not in card['context']:
        raise ValueError('GORICAL_HALF_LAP_GEOMETRY_REQUIRED')
    if include_final_lap_times and 'lap_m' not in card['context']:
        raise ValueError('GORICAL_FINAL_LAP_GEOMETRY_REQUIRED')
    if include_early_half_lap_times and 'lap_m' not in card['context']:
        raise ValueError('GORICAL_EARLY_HALF_LAP_GEOMETRY_REQUIRED')
    half_lap_batches = [] if include_half_lap_times else None
    final_lap_batches = [] if include_final_lap_times else None
    early_half_lap_batches = [] if include_early_half_lap_times else None
    start_orders = {} if reviewed_start else None
    admitted, excluded = _admit_history(history, card['race_id'], as_of, reviewed_starts=start_orders)
    history_sha = _history_digest(admitted)
    if observed_line_follow is not None and history_sha != observed_line_follow.history_sha256:
        raise ValueError('GORICAL_LINE_FOLLOW_HISTORY_BINDING')
    tactical_shifts, tactical_summary, surge_vector = {}, None, None
    if tactical_evidence is not None:
        from .tactical_trial import fit_open_space_surge

        tactical_shifts, tactical_summary = fit_open_space_surge(card, admitted, tactical_evidence, as_of)
        if tactical_shifts:
            surge_vector = np.array([tactical_shifts.get(car, 0.) for car in card['cars']])
    profile_home_shifts_used = {}
    if _profile_home_evidence is not None:
        from .profile_home_trial import PROFILE_HOME_VERSION, profile_home_shifts

        profile_home_shifts_used = profile_home_shifts(_profile_home_evidence, card, as_of)
        if not profile_home_shifts_used:
            raise ValueError('GORICAL_PROFILE_HOME_NO_VARIATION')
        surge_vector = np.array([profile_home_shifts_used.get(car, 0.) for car in card['cars']])
    start_offsets, start_evidence, start_vector = {}, (), None
    if start_orders:
        from .start_trial import fit_reviewed_start

        start_offsets, start_evidence = fit_reviewed_start(card, admitted, start_orders, as_of, config)
        if any(
            len({start_offsets.get(line[0], 0.) for line in lines}) > 1
            for lines, _ in card['line_hypotheses']
        ):
            start_vector = np.array([start_offsets.get(car, 0.) for car in card['cars']])
    profile_samples = profile_metadata = None
    if profile_finish_evidence is not None:
        profile_samples, profile_metadata = _profile_finish_inputs(card, admitted, as_of, profile_finish_evidence)
    states = _rider_state(card, admitted, as_of, config, profile_samples, venue_mode=_venue_affinity_mode)
    if _history_uncertainty_scales is not None:
        for state in states.values():
            state['uncertainty'] *= _history_uncertainty_scales[bool(state['observations'])]
    transition_shifts = None
    if _venue_transition_mode is not None:
        from . import venue_transition

        if (config != SimulationConfig(trials=config.trials, max_trials=config.trials)
                or config.trials > _MAX_MOTION_BATCH or final_pace_scale != 1.0 or _venue_affinity_mode != 'current'
                or any(value is not None for value in (
                    line_role_form, profile_finish_evidence, programmed_distance, rider_final_speed_mps,
                    completed_activity_days, tactical_evidence, _matchup_evidence, observed_line_follow,
                    _dynamic_review, _profile_home_evidence))
                or any((weaken_late_line_following, omit_recent_race_load, acceleration_aware_crossings,
                        reviewed_start, include_half_lap_times, include_final_lap_times, include_early_half_lap_times,
                        include_line_joint, include_joint_finish_time, _include_joint_finish_samples))):
            raise ValueError('GORICAL_VENUE_TRANSITION_REQUIRES_FIXED_UNPERTURBED_BATCH')
        transition_shifts = venue_transition.transition_form_shifts(card, admitted, as_of, _venue_transition_mode)
        for car, shift in transition_shifts.items():
            states[car]['form'] += shift
    matchup_adjustments = {}
    if _matchup_evidence is not None:
        from .matchup_trial import MATCHUP_SCHEMA, _matchup_adjustments

        if (config != SimulationConfig(trials=config.trials, max_trials=config.trials)
                or config.trials > _MAX_MOTION_BATCH or final_pace_scale != 1.0 or programmed_distance is not None
                or any(value is not None for value in (line_role_form, profile_finish_evidence, rider_final_speed_mps,
                                                       completed_activity_days, tactical_evidence))
                or weaken_late_line_following or omit_recent_race_load or acceleration_aware_crossings
                or reviewed_start):
            raise ValueError('GORICAL_MATCHUP_REQUIRES_FIXED_UNPERTURBED_BATCH')
        matchup_adjustments = _matchup_adjustments(_matchup_evidence, race, history, states)
        for car, adjustment in matchup_adjustments.items():
            states[car]['baseline'] += adjustment
    if completed_activity_days is not None:
        if (type(completed_activity_days) is not dict or not completed_activity_days
                or any(type(car) is not int or car not in states or type(days) is not tuple or not days
                       or any(type(day) is not int or not 1 <= day < 7 for day in days)
                       or tuple(sorted(days)) != days for car, days in completed_activity_days.items())):
            raise ValueError('GORICAL_COMPLETED_ACTIVITY_INPUT')
        for car, days in completed_activity_days.items():
            states[car]['recent_load'] += fsum(exp(-day / 2.5) for day in days)
    if corrections is not None:
        for car, delta in corrections.items():
            states[car]['form'] += delta
    rng = np.random.default_rng(seed)
    if programmed_checkpoints is not None:
        prefix_rng = np.random.default_rng(np.random.SeedSequence(seed, spawn_key=(1,)))
    budget = config.trials if config.tolerance is None else config.max_trials
    cars = list(card['cars'])
    # Bounded matrices retain each phase's final ranking cheaply, while
    # O(batch_size * cars**2) pairwise motion has a separate memory cap.
    batch_size = min(_MAX_MOTION_BATCH, config.trials)
    phase_order = []
    actions = [Counter() for _ in PHASES]
    motion = np.zeros((len(PHASES), len(cars), 3))
    line_counts = np.zeros(len(card['line_hypotheses']), dtype=int)
    convergence = []
    finish_counts = np.zeros(10)
    trifecta_counts = np.zeros(1000)
    previous = None
    wanted = 0
    next_probe = config.trials
    precision_met = False
    acceleration_diagnostics = Counter() if acceleration_aware_crossings else None
    dynamic_diagnostics = Counter() if dynamic_binding is not None else None
    while wanted < budget:
        count = min(batch_size, next_probe - wanted)
        half_lap_seconds = np.empty((count, len(cars))) if half_lap_batches is not None else None
        final_lap_seconds = np.empty((count, len(cars))) if final_lap_batches is not None else None
        early_half_lap_seconds = np.empty((count, len(cars))) if early_half_lap_batches is not None else None
        orders, action_counts, sums, trials = _motion_batch(
            card, states, config, rng, count, half_lap_seconds=half_lap_seconds, final_lap_seconds=final_lap_seconds,
            early_half_lap_seconds=early_half_lap_seconds,
            final_pace_scale=final_pace_scale, programmed_checkpoints=programmed_checkpoints, prefix_rng=prefix_rng,
            rider_final_speed_offsets=rider_speed_offsets, weaken_late_line_following=weaken_late_line_following,
            omit_recent_race_load=omit_recent_race_load, acceleration_diagnostics=acceleration_diagnostics,
            initial_logit_offsets=start_vector, tactical_surge_shifts=surge_vector, line_follow_shifts=line_follow_vector,
            dynamic_diagnostics=dynamic_diagnostics,
        )
        if half_lap_batches is not None:
            half_lap_batches.append(half_lap_seconds)
        if final_lap_batches is not None:
            final_lap_batches.append(final_lap_seconds)
        if early_half_lap_batches is not None:
            early_half_lap_batches.append(early_half_lap_seconds)
        wanted += count
        phase_order.append(orders)
        for tally, batch in zip(actions, action_counts):
            tally.update(batch)
        motion += sums
        line_counts += trials
        finish = orders[-1].astype(np.int64)
        finish_counts += np.bincount(finish[:, 0], minlength=10)
        trifecta_counts += np.bincount(finish[:, :3] @ np.array([100, 10, 1]), minlength=1000)
        if wanted == next_probe:
            current = (finish_counts / wanted, trifecta_counts / wanted)
            differences = [None, None] if previous is None else [
                float(np.abs(now - prior).max()) for now, prior in zip(current, previous, strict=True)
            ]
            half_width = _observed_half_width(wanted, finish_counts, trifecta_counts)
            convergence.append(dict(trials=wanted, winner_max_delta=differences[0],
                                    trifecta_max_delta=differences[1], observed_half_width=half_width))
            previous = current
            if config.tolerance is not None and half_width <= config.tolerance:
                precision_met = differences[0] is None or max(differences) <= config.tolerance
                if precision_met:
                    break
            next_probe = min(budget, 2 * next_probe)
    phases = {}
    for index, (name, batches) in enumerate(zip(PHASES, zip(*phase_order))):
        ranks = np.concatenate(batches)
        phase = _probability_table(ranks, cars)
        phase['action_share'] = {action: value / sum(actions[index].values())
                                 for action, value in actions[index].items()} if index else {}
        phase['simulated_means'] = {
            str(car): dict(zip(('speed_mps', 'progress_m', 'reserve'), map(float, summary / wanted)))
            for car, summary in zip(cars, motion[index])
        }
        phases[name] = phase
    finish = phases['GOAL']
    marginals = {car: {'win': probs[0], 'top2': sum(probs[:2]), 'top3': sum(probs[:3]),
                       'ranks': probs}
                 for car, probs in finish['positions'].items()}
    input_evidence = dict(card=card, history_sha256=history_sha)
    forecast_config = config.forecast_config()
    if profile_metadata is not None:
        forecast_config['profile_finish_evidence'] = profile_metadata
        history_sha = _sha(dict(history_sha256=history_sha, profile_finish_evidence=profile_metadata))
        input_evidence['history_sha256'] = history_sha
    if corrections is not None:
        serialized = {str(car): delta for car, delta in sorted(corrections.items())}
        input_evidence['line_role_form'] = serialized
        forecast_config['line_role_form'] = serialized
    model_version = MODEL_VERSION
    schema = 'RACE_AI_GORICAL_DISTRIBUTION_V1'
    if dynamic_binding is not None:
        input_evidence['dynamic_review_sha256'] = dynamic_binding
        forecast_config['dynamic_review_sha256'] = dynamic_binding
        model_version = DYNAMIC_VERSION
        schema = DYNAMIC_SCHEMA
    if observed_line_follow is not None:
        evidence_sha = observed_line_follow.evidence_sha256
        forecast_config['reviewed_line_follow_sha256'] = evidence_sha
        history_sha = _sha(dict(history_sha256=history_sha, reviewed_line_follow_sha256=evidence_sha))
        input_evidence['history_sha256'] = history_sha
        model_version = LINE_FOLLOW_VERSION
    if matchup_adjustments:
        input_evidence['matchup_evidence_sha256'] = _matchup_evidence.official_sha256
        forecast_config['matchup_evidence_sha256'] = _matchup_evidence.official_sha256
        model_version = _matchup_evidence.model_version
        schema = MATCHUP_SCHEMA
    if start_vector is not None:
        start_hash = _sha(start_evidence)
        forecast_config['reviewed_start_orders_sha256'] = start_hash
        history_sha = _sha(dict(history_sha256=history_sha, reviewed_start_orders_sha256=start_hash))
        input_evidence['history_sha256'] = history_sha
        model_version = START_VERSION
    if tactical_summary is not None and tactical_shifts:
        review_sha = tactical_summary['review_packet_sha256']
        forecast_config['tactical_review_packet_sha256'] = review_sha
        history_sha = _sha(dict(history_sha256=history_sha, tactical_review_packet_sha256=review_sha))
        input_evidence['history_sha256'] = history_sha
        model_version = TACTICAL_VERSION
    if profile_home_shifts_used:
        profile_sha = _profile_home_evidence.evidence_sha256
        input_evidence['profile_home_evidence_sha256'] = profile_sha
        forecast_config['profile_home_evidence_sha256'] = profile_sha
        model_version = PROFILE_HOME_VERSION
        schema = 'RACE_AI_GORICAL_PROFILE_HOME_DISTRIBUTION_V1'
    if programmed_evidence is not None:
        input_evidence['programmed_distance'] = programmed_evidence
        forecast_config['programmed_distance'] = programmed_evidence
        model_version = PROGRAMMED_MOTION_VERSION
    if rider_speed_offsets is not None:
        adjustment_sha256 = _sha({str(car): delta for car, delta in sorted(rider_speed_offsets.items())})
        input_evidence['rider_final_speed_mps_sha256'] = adjustment_sha256
        forecast_config['rider_final_speed_mps_sha256'] = adjustment_sha256
        model_version = RIDER_PACE_VERSION
    if weaken_late_line_following:
        forecast_config['late_line_following_scale'] = _LATE_LINE_FOLLOWING_SCALE
        model_version = LATE_LINE_FOLLOWING_VERSION
    if omit_recent_race_load:
        forecast_config['recent_race_load_scale'] = 0.0
        model_version = RECENT_RACE_LOAD_ABLATION_VERSION
    if completed_activity_days is not None:
        activity_sha = _sha({str(car): days for car, days in sorted(completed_activity_days.items())})
        forecast_config['additional_completed_activity_sha256'] = activity_sha
        input_evidence['additional_completed_activity_sha256'] = activity_sha
        model_version = COMPLETED_ACTIVITY_VERSION
    if acceleration_aware_crossings:
        forecast_config['acceleration_aware_crossings'] = True
        model_version = ACCELERATION_CROSSINGS_VERSION
    if _venue_affinity_mode != 'current':
        input_evidence['venue_affinity_mode'] = _venue_affinity_mode
        forecast_config['venue_affinity_mode'] = _venue_affinity_mode
        model_version += '-venue-affinity-' + _venue_affinity_mode
    if transition_shifts is not None:
        forecast_config['venue_transition_mode'] = _venue_transition_mode
        forecast_config['venue_transition_rule_sha256'] = venue_transition.RULE_SHA256
        input_evidence['venue_transition'] = {
            'mode': _venue_transition_mode, 'rule_sha256': venue_transition.RULE_SHA256,
            'form_shifts': {str(car): shift for car, shift in transition_shifts.items()},
        }
        model_version += '-venue-transition-' + _venue_transition_mode
        schema = venue_transition.SCHEMA
    if _history_uncertainty_scales is not None:
        scales = dict(without_history=_history_uncertainty_scales[0], with_history=_history_uncertainty_scales[1])
        forecast_config['history_uncertainty_scales'] = scales
        input_evidence['history_uncertainty_scales'] = scales
        model_version = RIDER_UNCERTAINTY_VERSION
        schema = RIDER_UNCERTAINTY_SCHEMA
    final_ranks = np.concatenate([batch[-1] for batch in phase_order])
    result = {
        'model_version': model_version,
        'schema': schema,
        'race_id': card['race_id'], 'seed': seed, 'cutoff_at': card['cutoff_at'],
        'inputs_as_of': card['inputs_as_of'], 'config': forecast_config,
        'input_sha256': _sha(input_evidence),
        'training_sha256': history_sha, 'scratch_cars': card['scratches'],
        'distribution_condition': 'active_field_strict_finish_no_tie_or_nonfinish',
        'coverage': {
            'training_races': len(admitted),
            'training_races_with_calendar_activity': sum(bool(row[2] or row[8]) for row in admitted),
            'riders_with_history': sum(bool(state['observations']) for state in states.values()),
            'training_back_leader_races': sum('FINAL_BACK' in row[5] for row in admitted),
            'training_back_leader_races_by_source': dict(Counter(
                row[5]['FINAL_BACK'][2] for row in admitted if 'FINAL_BACK' in row[5]
            )),
            'training_phase_races': {phase: sum(phase in row[5] for row in admitted)
                                     for phase in PHASES[:-1]},
            'excluded_history': excluded,
            'context_present': sorted(card['context']), 'line_source': card['line_source'],
            'riders_with_pre_rating': sum(row['pre_rating'] is not None for row in card['cars'].values()),
        },
        'rider_state': {str(car): value for car, value in states.items()},
        'phases': phases, 'order': finish['order'], 'marginals': marginals,
        'trifecta': _distribution(final_ranks, cars, 3),
        'exacta': _distribution(final_ranks, cars, 2),
        'simulation': {
            'trials': wanted, 'integrated_goal_crossings': wanted * len(cars), 'line_hypothesis_trials': line_counts.tolist(), 'convergence': convergence,
            'approx_max_95pct_monte_carlo_half_width': 0.98 / sqrt(wanted),
            'observed_max_95pct_monte_carlo_half_width': half_width,
            'precision_target_met': None if config.tolerance is None else precision_met,
            'elapsed_seconds': perf_counter() - started, 'numpy_version': np.__version__,
        },
    }
    if include_line_joint:
        back_leaders = np.concatenate([batch[PHASES.index('FINAL_BACK')][:, 0] for batch in phase_order])
        result['same_line_back_to_winner'] = _same_line_back_to_winner(lines, back_leaders, final_ranks[:, 0])
    if transition_shifts is not None:
        result['coverage']['venue_transition_eligible_starts'] = len(transition_shifts)
    if config.ability_trend:
        adjustments = [state['ability_trend_adjustment'] for state in states.values()]
        result['coverage'].update(
            ability_trend_eligible_rider_starts=sum(value is not None for value in adjustments),
            ability_trend_adjusted_rider_starts=sum(bool(value) for value in adjustments),
        )
    if start_vector is not None:
        result['coverage'].update(start_reviewed_order_races=len(start_evidence),
                                  start_adjusted_rider_starts=sum(bool(offset) for offset in start_offsets.values()))
    if tactical_summary is not None and tactical_shifts:
        result['coverage'].update(
            tactical_reviewed_opportunities=tactical_summary['admitted_opportunities'],
            tactical_reviewed_surge_starts=tactical_summary['admitted_starts'],
            tactical_adjusted_rider_starts=len(tactical_shifts),
        )
    if profile_home_shifts_used:
        result['coverage']['profile_home_adjusted_rider_starts'] = len(profile_home_shifts_used)
    if matchup_adjustments:
        result['coverage'].update(
            matchup_supported_pairs=len(_matchup_evidence.pairs),
            matchup_supported_pair_days=sum(pair[4] for pair in _matchup_evidence.pairs),
            matchup_adjusted_rider_starts=len(matchup_adjustments),
        )
        if _matchup_evidence.common_opponent_links:
            result['coverage']['matchup_common_opponent_links'] = _matchup_evidence.common_opponent_links
    if observed_line_follow is not None:
        result['coverage'].update(reviewed_following_opportunities=observed_line_follow.opportunities,
                                  reviewed_following_adjusted_pairs=len(observed_line_follow.adjustments))
    if dynamic_diagnostics is not None:
        result['coverage'].update(dynamic_diagnostics)
    if omit_recent_race_load:
        result['coverage']['riders_with_recent_race_load'] = sum(state['recent_load'] > 0 for state in states.values())
    if completed_activity_days is not None:
        result['coverage'].update(riders_with_recent_race_load=len(completed_activity_days),
                                  additional_verified_completions=sum(map(len, completed_activity_days.values())))
    if acceleration_diagnostics is not None:
        result['coverage'].update(acceleration_diagnostics)
    if profile_metadata is not None:
        result['coverage'].update(profile_finish_exposures=sum(map(len, profile_samples.values())),
                                  profile_finish_riders=len(profile_samples))
    if final_pace_scale != 1.0:
        result['config']['final_pace_scale'] = final_pace_scale
    for field, batches in (('half_lap_times', half_lap_batches), ('final_lap_times', final_lap_batches),
                           ('early_half_lap_times', early_half_lap_batches)):
        if batches is None:
            continue
        seconds = np.concatenate(batches)
        if field == 'half_lap_times':
            if include_joint_finish_time:
                result['joint_finish_time'] = _joint_finish_time(cars, final_ranks, seconds)
            if _include_joint_finish_samples:
                result['_joint_finish_samples'] = (tuple(cars), final_ranks[:, :2], seconds)
        if field != 'half_lap_times' and (not np.isfinite(seconds).all() or not (seconds > 0).all()):
            if field == 'early_half_lap_times':
                if allow_missing_early_half_lap_times:
                    continue
                raise ValueError('GORICAL_EARLY_HALF_LAP_CROSSING_UNAVAILABLE')
            if allow_missing_final_lap_times:
                continue
            raise ValueError('GORICAL_FINAL_LAP_CROSSING_UNAVAILABLE')
        p10, p90 = np.quantile(seconds, (0.1, 0.9), axis=0)
        result[field] = {
            str(car): dict(mean_seconds=float(mean), p10_seconds=float(low), p90_seconds=float(high))
            for car, mean, low, high in zip(cars, seconds.mean(axis=0), p10, p90, strict=True)
        }
    return result
