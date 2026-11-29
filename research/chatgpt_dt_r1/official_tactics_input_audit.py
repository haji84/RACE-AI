"""Aggregate as-of official input coverage for the Draft #485 research schema."""

from collections import Counter, defaultdict
from datetime import timedelta
from itertools import combinations
import re

import numpy as np

from research.chatgpt_dt_r1 import official_inputs
from research.chatgpt_dt_r1.features import FEATURE_INDEX, _log_count
from research.chatgpt_dt_r1.model import _cars, _verify_feature_binding
from race_ai.keirin_official_rider_history import NUMERIC
from research.chatgpt_dt_r1.official_history import BACK_POLICY, HALF_LAP_POLICY, LOOKBACK_DAYS, POLICY
from research.chatgpt_dt_r1.order_only_future_candidate import _check_projection
from research.chatgpt_dt_r1.pipeline import validate_prediction_inputs
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest


SCHEMA = 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_V1'
CARD_COLUMNS = ('points_relative', 'style_nige', 'style_ryo', 'style_oi',
                'line_known', 'line_size_fraction', 'line_position_fraction', 'history_dt_rival_strength_gap')
PARTIAL_COLUMNS = ('history_form_last10', 'history_same_venue_form',
                   'history_venue_half_lap_mean', 'history_venue_half_lap_missing')
HOLD_REASONS = {
    'history_profile_opponent_strength_vs_field': 'NO_MATCHED_LONGITUDINAL_OPPONENT_RATING_HISTORY',
    'history_profile_teammate_strength_vs_field': 'NO_MATCHED_LONGITUDINAL_OPPONENT_RATING_HISTORY',
    'history_profile_b_rate': 'NO_MATCHED_LAST_30_STARTS_B_HISTORY',
    'history_profile_b_count': 'NO_MATCHED_LAST_30_STARTS_B_HISTORY',
    'history_dt_rival_pressure': 'NO_MATCHED_PAST_B_RATE_FOR_LINE_LEADERS',
}
COLUMNS = CARD_COLUMNS + PARTIAL_COLUMNS + tuple(HOLD_REASONS)
BACK_COLUMNS = ('history_profile_b_rate', 'history_profile_b_count', 'history_dt_rival_pressure')
_STATS = ('supported_rider_rows', 'missing_rider_rows', 'known_zero_rider_rows',
          'supported_races', 'missing_races', 'known_zero_races')
_HISTORY_COUNTS = ('numeric_finish_races', 'numeric_finish_rider_rows',
                   'full_last10_races', 'full_last10_rider_rows',
                   'same_venue_form_races', 'same_venue_form_rider_rows',
                   'same_venue_timing_races', 'same_venue_timing_rider_rows',
                   'same_venue_timed_finish_exposures')
_BACK_COUNTS = ('observed_start_exposures', 'back_leader_exposures',
                'full_last30_races', 'full_last30_rider_rows')
_LINE_COUNTS = ('audited_races', 'audited_rider_rows', 'line_not_applicable_races', 'unavailable_line_races',
                'published_line_races', 'published_line_rider_rows', 'same_role_races', 'same_role_rider_rows',
                'multiple_same_role_races', 'repeated_same_role_rider_rows', 'same_and_other_role_races',
                'same_and_other_role_rider_rows', 'published_teammate_pairs', 'matched_teammate_races',
                'matched_teammate_pairs', 'repeated_teammate_pairs', 'published_adjacent_pairs',
                'matched_directional_adjacent_races', 'matched_directional_adjacent_pairs',
                'repeated_directional_adjacent_pairs')


def _need(ok):
    if not ok:
        raise ValueError('DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_INVALID')


def _bounded_int(value, limit):
    return type(value) is int and 0 <= value <= limit


def _row_evidence(row):
    _check_projection(row)
    _verify_feature_binding(row, required=True)
    validate_prediction_inputs(row, prediction_at=row['context_as_of'])
    _need(clock(row['available_at']) <= clock(row['source_verified_at']) <= clock(row['context_as_of']))
    _need(row['identity_scope'] == official_inputs.IDENTITY_NAMESPACE and np.isfinite(row['features']).all())
    proof = row['source_proof']
    _need(proof['schema'] == official_inputs.SCHEMA and
          proof['source_receipt_sha256'] == row['source_attestation_sha256'])
    for key in ('input_payload_sha256', 'baseline_cipher_sha256', 'origin_receipt_sha256'):
        checked_sha(proof[key])
    cars = _cars(row)
    _need(row['field_size'] == len(cars))
    registrations = set()
    for rider in row['riders']:
        registration = rider['official_registration_id']
        _need(isinstance(registration, str) and re.fullmatch('[0-9]{6}', registration) is not None and
              registration != '000000' and registration not in registrations and
              rider['identity_usable'] is True and rider['identity_status'] == 'OFFICIAL_REGISTRATION_SOURCE_BOUND' and
              rider['identity_key'] == digest(dict(namespace=official_inputs.IDENTITY_NAMESPACE,
                                                  registration=registration)))
        registrations.add(registration)
    evidence = row['history_evidence']
    support, by_car = evidence['official_support'], evidence['rider_evidence']
    prior = support['history_races']
    _need(type(prior) is int and prior >= 0 and by_car.keys() == {str(car) for car in cars} and
          evidence['identity_namespace'] == official_inputs.IDENTITY_NAMESPACE and
          evidence['identities_are_unresolved'] is False and
          support['status'] == ('INDEPENDENTLY_VERIFIED' if prior else 'MISSING_HISTORY'))
    checked_sha(support['history_snapshot_sha256'])
    if prior:
        checked_sha(support['verification_receipt_sha256'])
    else:
        _need(support['verification_receipt_sha256'] is None)
    day = checked_day(row['day'])
    starters = [by_car[str(car)] for car in cars]
    for index, item in enumerate(starters):
        entries, numeric = item['entries'], item['numeric_finishes']
        overall = item['timing_counts']['half_lap']
        venue = item['timing_counts']['venue_half_lap']
        _need(item['official_identity_verified'] is True and _bounded_int(entries, prior) and
              _bounded_int(numeric, entries) and _bounded_int(overall, min(20, numeric)) and
              _bounded_int(venue, overall))
        latest = item['latest_day']
        _need(day - timedelta(days=LOOKBACK_DAYS) <= checked_day(latest) < day if entries else latest is None)
        feature = row['features'][index]
        _need(feature[FEATURE_INDEX['history_count_last10']] == min(numeric, 10) / 10)
        for prefix, count in (('history_half_lap', overall), ('history_venue_half_lap', venue)):
            mean, log, missing = (feature[FEATURE_INDEX[f'{prefix}_{name}']]
                                  for name in ('mean', 'log', 'missing'))
            _need(missing == (count == 0) and log == _log_count(count, 20) and
                  (0 < mean <= 6 if count else mean == 0))
        checked_sha(item['history_input_sha256'])
    return starters


def _coverage(row, timing_verified):
    _need(type(timing_verified) is bool)
    riders = _row_evidence(row)
    _need(timing_verified or all(item['timing_counts']['half_lap'] == 0 for item in riders))

    def col(name):
        return row['features'][:, FEATURE_INDEX[name]]

    n = len(riders)
    all_rows, no_rows = np.ones(n, dtype=bool), np.zeros(n, dtype=bool)
    points = col('points_missing') == 0
    styles = col('style_unknown') == 0
    lines = col('line_known') == 1
    numeric = np.array([item['numeric_finishes'] for item in riders])
    venue_form = col('history_same_venue_missing') == 0
    timing_counts = np.array([item['timing_counts']['venue_half_lap'] for item in riders])
    zero_gap = no_rows.copy()
    gap_supported = no_rows
    if lines.all() and len(row['line_groups']) > 1:
        by_car = {rider['car']: i for i, rider in enumerate(row['riders'])}
        fronts = [by_car[group[0]] for group in row['line_groups']]
        if points[fronts].all():
            gap_supported = all_rows
            points_relative = col('points_relative')
            for group, front in zip(row['line_groups'], fronts, strict=True):
                rival = max(points_relative[other] for other in fronts if other != front)
                zero_gap[[by_car[car] for car in group]] = rival == points_relative[front]

    support = {
        'points_relative': points, **{name: styles for name in CARD_COLUMNS[1:4]},
        'line_known': all_rows, 'line_size_fraction': lines, 'line_position_fraction': lines,
        'history_form_last10': numeric > 0, 'history_same_venue_form': venue_form,
        'history_venue_half_lap_mean': timing_counts > 0,
        'history_venue_half_lap_missing': all_rows if timing_verified else no_rows,
    }
    masks = {name: (eligible, eligible & (col(name) == 0)) for name, eligible in support.items()}
    masks['history_dt_rival_strength_gap'] = (gap_supported, zero_gap)
    masks.update({name: (no_rows, no_rows) for name in HOLD_REASONS})
    counts = dict(same_venue_timed_finish_exposures=int(timing_counts.sum()))
    for prefix, mask in (('numeric_finish', numeric > 0), ('full_last10', numeric >= 10),
                         ('same_venue_form', venue_form), ('same_venue_timing', timing_counts > 0)):
        counts[prefix + '_races'] = int(mask.any())
        counts[prefix + '_rider_rows'] = int(mask.sum())
    return masks, counts


def _bound_prior(row, history_records):
    _need(isinstance(history_records, (tuple, list)))
    prior = sorted(history_records, key=lambda race: (race['day'], race['race_id']))
    support = row['history_evidence']['official_support']
    _need(len(prior) == support['history_races'] and digest(prior) == support['history_snapshot_sha256'])
    day, at = checked_day(row['day']), clock(row['context_as_of'])
    _need(all(day - timedelta(days=LOOKBACK_DAYS) <= checked_day(race['day']) < day and
              clock(race['result_at']) <= at for race in prior))
    return prior


def _registration_lines(row):
    if row['lines_applicable'] is False or row['lines_known'] is False:
        return ()
    registrations = {rider['car']: rider['official_registration_id'] for rider in row['riders']}
    groups = row['line_groups']
    cars = [car for group in groups for car in group]
    _need(row['lines_applicable'] is True and row['lines_known'] is True and row['line_status'] == 'KNOWN' and
          groups and all(groups) and len(cars) == len(registrations) and set(cars) == registrations.keys() and
          len(set(registrations.values())) == len(registrations))
    return tuple(tuple(registrations[car] for car in group) for group in groups)


def _published_roles(groups):
    return {registration: 'solo' if len(group) == 1 else ('leader', 'second', 'rear')[min(position, 2)]
            for group in groups for position, registration in enumerate(group)}


def _line_history_coverage(row, history_records):
    """Count official-ID support at this card's clock, using published roles and finishers only."""
    prior = _bound_prior(row, history_records)
    counts = dict(audited_races=1, audited_rider_rows=len(row['riders']))
    groups = _registration_lines(row)
    if not groups:
        bucket = 'line_not_applicable_races' if row['lines_applicable'] is False else 'unavailable_line_races'
        return dict(counts, **{bucket: 1})

    observed_roles, observed_teams, observed_adjacent = defaultdict(Counter), Counter(), Counter()
    for race in prior:
        past_groups = _registration_lines(race)
        if not past_groups:
            continue
        riders = {item['car']: item['official_registration_id'] for item in race['riders']}
        finished = {riders[item['car']] for item in race['result_rows']
                    if item['status'] == 'FINISHED' and type(item['rank']) is int and
                    1 <= item['rank'] <= len(riders) and
                    not any(item.get(flag) for flag in ('incident', 'absence', 'cancelled'))}
        for registration, role in _published_roles(past_groups).items():
            if registration in finished:
                observed_roles[registration][role] += 1
        for group in past_groups:
            observed_teams.update(frozenset(pair) for pair in combinations(group, 2) if finished.issuperset(pair))
            observed_adjacent.update(pair for pair in zip(group, group[1:]) if finished.issuperset(pair))

    roles = _published_roles(groups)
    matched_roles = {registration for registration, role in roles.items()
                     if role in observed_roles.get(registration, ())}
    role_contrasts = sum(len(observed_roles[registration]) > 1 for registration in matched_roles)
    teams = {frozenset(pair) for group in groups for pair in combinations(group, 2)}
    adjacent = {pair for group in groups for pair in zip(group, group[1:])}
    matched_teams, matched_adjacent = teams & observed_teams.keys(), adjacent & observed_adjacent.keys()
    return dict(counts, published_line_races=1, published_line_rider_rows=len(roles),
                same_role_races=int(bool(matched_roles)), same_role_rider_rows=len(matched_roles),
                multiple_same_role_races=int(len(matched_roles) > 1),
                repeated_same_role_rider_rows=sum(observed_roles[rider][roles[rider]] > 1 for rider in matched_roles),
                same_and_other_role_races=int(role_contrasts > 0), same_and_other_role_rider_rows=role_contrasts,
                published_teammate_pairs=len(teams), matched_teammate_races=int(bool(matched_teams)),
                matched_teammate_pairs=len(matched_teams),
                repeated_teammate_pairs=sum(observed_teams[pair] > 1 for pair in matched_teams),
                published_adjacent_pairs=len(adjacent),
                matched_directional_adjacent_races=int(bool(matched_adjacent)),
                matched_directional_adjacent_pairs=len(matched_adjacent),
                repeated_directional_adjacent_pairs=sum(observed_adjacent[pair] > 1 for pair in matched_adjacent))


def _back_form(row, history_records):
    """Use the independently bound history packet and keep unobserved starts out of the denominator."""
    prior = _bound_prior(row, history_records)
    target_ids = {rider['official_registration_id'] for rider in row['riders']}
    observations = {registration: [] for registration in target_ids}
    for race in prior:
        leader = race['official_back_leader_car']
        if leader is None:
            continue
        riders = {rider['car']: rider['official_registration_id'] for rider in race['riders']}
        finishes = {result['car']: result['status'] for result in race['result_rows']}
        _need(type(leader) is int and leader in riders and riders.keys() == finishes.keys())
        for car, registration in riders.items():
            # A marked leader is observed even if subsequently disqualified. An
            # unmarked non-finisher may have left the race before the final back.
            if registration in observations and (car == leader or finishes[car] in NUMERIC):
                observations[registration].append(car == leader)
    form = {}
    for rider in row['riders']:
        values = observations[rider['official_registration_id']][-30:]
        led, n = sum(values), len(values)
        form[rider['car']] = dict(observed_starts=n, back_leads=led, rate=led / n if n else None,
                                 rival_pressure=None)
    if row['lines_known']:
        for group in row['line_groups']:
            own = form[group[0]]['rate']
            rivals = [form[other[0]]['rate'] for other in row['line_groups'] if other[0] != group[0]]
            if own is not None and rivals and all(rate is not None for rate in rivals):
                for car in group:
                    form[car]['rival_pressure'] = own * sum(rivals)
    return list(form.values())


def _back_coverage(row, records):
    form = _back_form(row, records)
    exposures = np.array([item['observed_starts'] for item in form])
    sufficient, full = exposures > 0, exposures == 30
    pressure = [item['rival_pressure'] for item in form]
    masks = dict(zip(BACK_COLUMNS, (
        (sufficient, np.array([item['rate'] == 0 for item in form])),
        (sufficient, np.zeros(len(form), dtype=bool)),
        (np.array([value is not None for value in pressure]), np.array([value == 0 for value in pressure])),
    ), strict=True))
    return masks, dict(observed_start_exposures=int(exposures.sum()),
                       back_leader_exposures=sum(item['back_leads'] for item in form),
                       full_last30_races=int(full.any()), full_last30_rider_rows=int(full.sum()))


class OfficialTacticsInputAudit:
    """Consume independently replayed rows. Reports contain aggregate counts only."""

    def __init__(self, *, include_back=False):
        _need(type(include_back) is bool)
        self._include_back = include_back
        self._seen = set()
        self._totals = Counter()
        self._columns = {name: Counter(dict.fromkeys(_STATS, 0)) for name in COLUMNS}
        self._history = Counter(dict.fromkeys(_HISTORY_COUNTS, 0))
        self._back = Counter(dict.fromkeys(_BACK_COUNTS, 0))
        self._lines = Counter(dict.fromkeys(_LINE_COUNTS, 0))

    def add(self, row, *, timing_verified=False, back_history_records=None, line_history_records=None):
        """Add one replay built from independently admitted source material.

        Only the trusted caller can attest that it used the opt-in official
        timing projection at the same authenticated input clock.
        """
        try:
            rid = row['race_id']
            _need(rid not in self._seen)
            _need(self._include_back == (back_history_records is not None))
            masks, history = _coverage(row, timing_verified)
            back = {}
            if self._include_back:
                back_masks, back = _back_coverage(row, back_history_records)
                masks.update(back_masks)
            lines = {} if line_history_records is None else _line_history_coverage(row, line_history_records)
        except (KeyError, ValueError, TypeError, AttributeError, IndexError):
            raise ValueError('DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_INVALID') from None
        self._seen.add(rid)
        n = len(row['riders'])
        self._totals.update(rider_rows=n, timed_projection_races=int(timing_verified),
                            timed_projection_rider_rows=n if timing_verified else 0)
        self._history.update(history)
        self._back.update(back)
        self._lines.update(lines)
        for name, (support, zero) in masks.items():
            missing = ~support
            self._columns[name].update(
                supported_rider_rows=int(support.sum()), missing_rider_rows=int(missing.sum()),
                known_zero_rider_rows=int(zero.sum()), supported_races=int(support.any()),
                missing_races=int(missing.any()), known_zero_races=int(zero.any()))

    def report(self):
        """Race counts indicate at least one qualifying row and may overlap."""
        columns = {}
        for name in COLUMNS:
            counts = dict(self._columns[name])
            if self._include_back and name in BACK_COLUMNS:
                counts['scope'] = 'PARTIAL_OFFICIAL_7_JST_DAYS_BACK'
            elif name in HOLD_REASONS:
                counts.update(scope='STRUCTURAL_HOLD', reason=HOLD_REASONS[name])
            elif name in PARTIAL_COLUMNS:
                counts['scope'] = 'PARTIAL_OFFICIAL_7_JST_DAYS'
            else:
                counts['scope'] = 'OFFICIAL_CARD_OR_PUBLISHED_LINE'
            columns[name] = counts
        result = dict(schema=SCHEMA, audited_races=len(self._seen),
                    rider_rows=self._totals['rider_rows'],
                    timed_projection_races=self._totals['timed_projection_races'],
                    timed_projection_rider_rows=self._totals['timed_projection_rider_rows'],
                    history_policy=POLICY, timing_history_policy=HALF_LAP_POLICY,
                    history_coverage=dict(self._history), columns=columns,
                    draft_feature_parity_verified=False)
        if self._include_back:
            result.update(schema='DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_V2', back_history_policy=BACK_POLICY,
                          back_history_coverage=dict(self._back))
        if self._lines['audited_races']:
            result['line_history_coverage'] = dict(self._lines,
                scope='PUBLISHED_LINE_AND_OFFICIAL_FINISH_WITHIN_SEVEN_PRIOR_JST_DAYS')
        return result
