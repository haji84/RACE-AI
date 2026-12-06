"""An independent model's read-only adapter to RACE-AI's official archives."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import pairwise
from math import fsum, isfinite, sqrt
from pathlib import Path
import re
from statistics import mean
from time import perf_counter

from research.chatgpt_dt_r1.policy import check_race_day, checked_day, checked_sha, clock, digest

from .replay import JST, _scores, _summarize, paired_day_interval, race_metrics, seed_for

OFFICIAL_REPLAY = 'REPLAY_OF_AUTHENTICATED_OFFICIAL_INPUTS'
LATE_LINE_FOLLOWING_RULE = 'OFFICIAL_T15_HALF_FOLLOW_PREFERENCE_AFTER_LEADER_FINAL_BACK_V1'
COMPLETED_ACTIVITY_RULE = 'INITIAL_RESERVE_WITH_VERIFIED_COMPLETIONS_OUTSIDE_STRICT_HISTORY_V1'
LINE_JOINT_DAY = '2026-12-02'
LINE_JOINT_ARCHIVE = '20a960e6acdfefadd8d48fc7046201db887cdc7e'
LINE_JOINT_PERIOD_DAYS = ('2026-11-28', '2026-11-29', '2026-11-30', '2026-12-01')
LINE_JOINT_PERIOD_ARCHIVE = 'dc9dd255ff5d2f595977f4b242ce97768ab5538a'
LINE_JOINT_PUBLIC_SCHEMA = 'GORICAL_OFFICIAL_LINE_JOINT_REPLAY_PUBLIC_V1'
_LINE_JOINT_ARMS = ('same_trial', 'independent_marginals')
_LINE_JOINT_COUNTS = (
    'official_source_or_history_held', 'line_provenance_or_unknown_held', 'line_card_binding_held',
    'all_singleton_line_held', 'single_group_held', 'authenticated_line_races',
    'authenticated_adjacent_pairs', 'official_result_held', 'official_back_or_field_held', 'paired_races',
)
T15 = timedelta(minutes=15)
OWNER_PUBLIC_KEY = 'docs/evidence/2026-11-18/keirin_owner_existing_rsa_public_spki3072.pem'
_CHIBA = '32'
# Chiba City dates the last race at the former track to December 2017.
# Subsequent borrowed meetings and PIST6 do not attest that physical venue.
# https://www.city.chiba.jp/keizainosei/keizai/koeijigyo/250keirin-jigyougaiyou.html
_CHIBA_STANDARD_END_EXCLUSIVE = '2018-01-01'
_CUTOFF_BANDS = (('morning', 6, 12), ('afternoon', 12, 18), ('evening', 18, 21), ('late', 21, 6))
_ROLE_PRIOR_STARTS = 8
_ROLE_FORM_BOUND = 0.25
_HISTORICAL_GEOMETRY = {
    'lap_m': 'venue_circumference_m',
    'straight_m': 'venue_straight_m',
    'bank_angle_deg': 'venue_cant_deg',
}
_GEOMETRY_SUPPORT_COUNTS = (
    'target_rider_starts', 'prior_race_references', 'prior_race_references_with_matching_riders',
    'prior_race_references_with_geometry', 'prior_geometry_rider_starts',
    'target_rider_starts_with_prior_geometry', 'target_rider_starts_with_same_geometry',
    'paired_target_rider_starts_with_prior_geometry',
)


@dataclass(frozen=True)
class OfficialInputs:
    card: dict
    history: list
    comparison_args: dict | None = None
    comparison_proof: dict | None = None


@dataclass(frozen=True)
class _VerifiedHistoryReceipt:
    receipt: dict

    def __call__(self, packet):
        if digest(packet) != self.receipt['payload_sha256']:
            raise ValueError('GORICAL_COMPARATOR_HISTORY_REQUEST_CHANGED')
        return self.receipt


def _entrants(row):
    return [dict(number=rider['car'], rider_id='official:' + rider['official_registration_id'],
                 pre_rating=rider['competition_points'], age=rider.get('age'), style=rider.get('style'))
            for rider in row['riders']]


def _context(row, venues=None, at=None):
    outcome = dict(venue=row['venue_code'], round_type=row.get('race_type'), grade=row.get('meeting_grade'))
    month = int(row['day'][5:7])
    outcome['season'] = ('winter', 'spring', 'summer', 'autumn')[month % 12 // 3]
    if venues is not None:
        geometry = venues.features(row['venue_code'], row['day'], at)
        outcome.update(lap_m=geometry['venue_circumference_m'], straight_m=geometry['venue_straight_m'],
                       bank_angle_deg=geometry['venue_cant_deg'], home_direction_deg=geometry['venue_home_bearing_deg'])
    return {key: value for key, value in outcome.items() if value is not None}


def _chiba_standard_era_unsupported(row):
    if row['race_id'][8:10] != _CHIBA:
        return False
    check_race_day(row['day'], row['cutoff_at'])
    return row['day'] >= _CHIBA_STANDARD_END_EXCLUSIVE


def official_race(row, prediction_at, *, venues=None):
    """Project an existing re-admitted official input for the model."""
    at, cutoff = clock(prediction_at), clock(row['cutoff_at'])
    if (row.get('source_admission_status') != 'ADMITTED' or
            row.get('source_available_at_verified') is not True or
            row.get('pre_cutoff_authenticated') is not True or
            not clock(row['source_verified_at']) <= at <= cutoff - T15):
        raise ValueError('GORICAL_OFFICIAL_SOURCE_NOT_AVAILABLE_BY_T15')
    if _chiba_standard_era_unsupported(row):
        raise ValueError('GORICAL_CHIBA_STANDARD_VENUE_ERA_UNSUPPORTED')
    context = _context(row, venues, prediction_at)
    if row['venue_code'] == _CHIBA and context.get('lap_m') != 500:
        raise ValueError('GORICAL_CHIBA_LEGACY_GEOMETRY_REQUIRED')
    race = dict(race_id=row['race_id'], cutoff_at=row['cutoff_at'], inputs_as_of=at.isoformat(),
                entrants=_entrants(row), context=context)
    if row.get('lines_known'):
        race['lines'] = row['line_groups']
    return race


def _admitted_result_at(row, prediction_at):
    if (row.get('source_admission_status') != 'ADMITTED' or
            row.get('result_admission_status') != 'ADMITTED' or row.get('official_result_authenticated') is not True):
        return None
    available = clock(row['result_at'])
    return available if clock(row['cutoff_at']) < available < clock(prediction_at) else None


def official_history_record(row, prediction_at):
    """Project an authenticated strict finish available before the supplied clock."""
    available = _admitted_result_at(row, prediction_at)
    if available is None:
        return None
    entrants = _entrants(row)
    results = row['result_rows']
    if len(results) != len(entrants) or any(
        r['status'] != 'FINISHED' or type(r['rank']) is not int for r in results
    ):
        return None
    ordered = sorted(results, key=lambda r: r['rank'])
    finish = [r['car'] for r in ordered]
    if (set(finish) != {r['number'] for r in entrants} or
            [r['rank'] for r in ordered] != list(range(1, len(entrants) + 1))):
        return None
    return dict(race_id=row['race_id'], activity_day=row['day'], available_at=available.isoformat(), entrants=entrants,
                context=_context(row), finish=finish, back_leader=row.get('official_back_leader_car'),
                back_leader_source='official')


def official_model_history_record(row, prediction_at):
    """Apply the model's discipline and venue requirements to a strict finish."""
    finish = official_history_record(row, prediction_at)
    return None if finish is not None and _chiba_standard_era_unsupported(row) else finish


class _MatchupTargetAfterT15(ValueError):
    """A reauthenticated original has a proven server receipt after T−15."""


def _read_official_target(store, race_id, *, private_pem, client, cache, at, classify_late_target=False):
    from race_ai import keirin_official_nationwide_records as records
    from research.chatgpt_dt_r1 import official_inputs
    from scripts.keirin_dt_r1_future_shadow import _source_verifier

    meta = store.index['originals'][race_id]
    payload = store.read(meta, private_pem)
    original, _ = records.admit_original(store, payload, private_pem, origin_client=client, packet_cache=cache)
    if classify_late_target:
        origin = original['origin_receipts']['baseline_origin']
        cutoff = clock(meta['cutoff_at'])
        if (origin['race_id'] != race_id or original['race_id'] != race_id
                or clock(origin['official_cutoff_at']) != cutoff or clock(at) != cutoff - T15):
            raise ValueError('GORICAL_MATCHUP_TARGET_CLOCK_BINDING')
        if clock(origin['latest_server_evidence_at']) > clock(at):
            raise _MatchupTargetAfterT15('GORICAL_MATCHUP_TARGET_AFTER_T15')
    target = official_inputs.project(payload, original, prediction_at=at,
        source_verifier=_source_verifier(store, payload, private_pem, client, cache, {}))
    return meta, payload, original, target


def _verified_history_for_target(reader, target, at, history_lookback_days):
    from research.chatgpt_dt_r1 import official_inputs

    history_options = {} if history_lookback_days is None else dict(lookback_days=history_lookback_days)
    support = reader._arguments_for_target(target, at, **history_options)
    history_receipt = None

    def verify_history(packet):
        nonlocal history_receipt
        receipt = support['history_verifier'](packet)
        history_receipt = _VerifiedHistoryReceipt(receipt)
        return receipt

    history, verified_history = official_inputs._history(support['history_records'], target, at, verify_history)
    projected = [result for row in history if (result := official_model_history_record(row, at)) is not None]
    return history, projected, history_receipt, verified_history


def _source_bundle(store, race_id, *, private_pem, client, cache, reader, venues, at, history_lookback_days=None,
                   classify_late_target=False):
    # Both the source and prior-result verifier come from the existing chain.
    # GORICAL consumes its facts without invoking an existing forecast model.
    meta, payload, original, target = _read_official_target(
        store, race_id, private_pem=private_pem, client=client, cache=cache, at=at,
        **({'classify_late_target': True} if classify_late_target else {}))
    history, projected_history, history_receipt, verified_history = _verified_history_for_target(
        reader, target, at, history_lookback_days)
    card = official_race(target, at, venues=venues)
    return OfficialInputs(card, projected_history,
        dict(payload=payload, original=original, original_meta=meta, target=target,
             history_args=dict(history_records=history, history_verifier=history_receipt)),
        dict(normalized_card_sha256=target['input_sha256'],
             source_attestation_sha256=target['source_attestation_sha256'],
             official_origin_sha256=target['source_proof']['origin_receipt_sha256'],
             history_snapshot_sha256=verified_history['history_snapshot_sha256'],
             history_receipt_sha256=verified_history['verification_receipt_sha256'],
             history_races=verified_history['history_races']))


def _timely_line_membership(row):
    """Read only the published lineup already bound to this official original."""
    from research.chatgpt_dt_r1.official_line_relationships import _groups, _role

    try:
        cutoff = clock(row['cutoff_at'])
        check_race_day(row['day'], row['cutoff_at'])
        checked_sha(row['source_attestation_sha256'])
        if (row['source_admission_status'] != 'ADMITTED' or row['pre_cutoff_authenticated'] is not True
                or row['source_available_at_verified'] is not True or row['line_status'] != 'KNOWN'
                or not clock(row['available_at']) <= clock(row['source_verified_at']) <= cutoff - T15
                or ('published_cutoff_at' in row and clock(row['published_cutoff_at']) != cutoff)):
            return None
        ids = {rider['car']: rider['official_registration_id'] for rider in row['riders']}
        if (len(ids) != len(row['riders']) or len(ids) != len(set(ids.values()))
                or any(type(car) is not int or not 1 <= car <= 9 for car in ids)
                or any(type(reg) is not str or not re.fullmatch(r'(?!000000)[0-9]{6}', reg)
                       for reg in ids.values())):
            return None
        groups = _groups(row, ids)
        if not groups:
            return None
        pairs = {(ids[front], ids[rear]) for group in groups for front, rear in pairwise(group)}
        roles = {(ids[car], _role(index, group)) for group in groups for index, car in enumerate(group)}
        return pairs, roles
    except (KeyError, TypeError, ValueError):
        return None


def _historical_back_ablation(inputs):
    from .model import _admit_history

    card = inputs.card
    at = clock(card['inputs_as_of'])
    if at != clock(card['cutoff_at']) - T15:
        raise ValueError('GORICAL_OFFICIAL_HISTORICAL_BACK_LINKAGE')
    projected = {row['race_id']: row for row in inputs.history}
    if len(projected) != len(inputs.history):
        raise ValueError('GORICAL_OFFICIAL_HISTORICAL_BACK_LINKAGE')
    history, _ = _admit_history(inputs.history, card['race_id'], at)
    target_riders = {row['rider_id'] for row in card['entrants']}
    affected = {}
    for _, race_id, _, entrants, _, observations, _, _, _ in history:
        row = projected[race_id]
        mark = observations.get('FINAL_BACK')
        if (row.get('back_leader_source') != 'official' or type(row.get('back_leader')) is not int
                or row['back_leader'] not in entrants
                or mark is None or mark[0] != row['back_leader'] or mark[2] != 'official'):
            continue
        overlap = target_riders.intersection(rider['rider_id'] for rider in entrants.values())
        if overlap:
            affected[race_id] = overlap
    if not affected:
        return None, {}

    verified = inputs.comparison_args['history_args']['history_records']
    source = {row['race_id']: row for row in verified}
    if len(source) != len(verified):
        raise ValueError('GORICAL_OFFICIAL_HISTORICAL_BACK_LINKAGE')
    for race_id in affected:
        row = source[race_id]
        reference = official_model_history_record(row, at.isoformat())
        if (reference is None or row['pre_cutoff_authenticated'] is not True
                or row['source_available_at_verified'] is not True
                or any(projected[race_id].get(key) != value for key, value in reference.items())):
            raise ValueError('GORICAL_OFFICIAL_HISTORICAL_BACK_LINKAGE')
        for key in ('source_original_evidence_sha256', 'result_revision_evidence_sha256', 'result_source_sha256'):
            checked_sha(row[key])
    ablated = [{key: value for key, value in row.items() if key != 'back_leader'} if row['race_id'] in affected else row
               for row in inputs.history]
    return ablated, dict(
        historical_official_back_marks_used=len(affected),
        historical_official_back_rider_starts=sum(map(len, affected.values())),
        target_rider_starts_with_historical_official_back=len(set.union(*affected.values())),
    )


def _authenticated_line_card(inputs, meta, coverage):
    target = inputs.comparison_args['target']
    membership = _timely_line_membership(target)
    if membership is None:
        coverage['line_provenance_or_unknown_held'] += 1
        return None
    pairs, _ = membership
    coverage.update(authenticated_line_races=1, authenticated_adjacent_pairs=len(pairs))
    card = inputs.card
    cutoff = clock(meta['cutoff_at'])
    if (target['race_id'] != card['race_id'] or card['race_id'] != meta['race_id']
            or clock(target['cutoff_at']) != cutoff or clock(card['cutoff_at']) != cutoff
            or clock(card['inputs_as_of']) != cutoff - T15
            or _entrants(target) != card['entrants'] or card.get('lines') != target['line_groups']
            or card.get('line_hypotheses') is not None or card.get('scratches')):
        raise ValueError('GORICAL_OFFICIAL_LINE_CARD_BINDING')
    if not pairs:
        coverage['all_singleton_line_held'] += 1
        return None
    return card


def _line_joint_scores(probabilities, lines, truth):
    """Score whether two observed leaders share a group on the published card."""
    groups = {car: group for group, line in enumerate(lines) for car in line}
    back, winner = truth['back_leader'], truth['finish'][0]
    if (type(back) is not int or back not in groups or type(winner) is not int or winner not in groups
            or set(groups) != {rider['number'] for rider in truth['entrants']}
            or type(probabilities) is not dict or probabilities.keys() != set(_LINE_JOINT_ARMS)
            or any(type(value) not in (int, float) or not 0 <= value <= 1 for value in probabilities.values())):
        raise ValueError('GORICAL_LINE_JOINT_OUTCOME_OR_LAW')
    outcome = [1 if groups[back] == groups[winner] else 2]
    return {arm: race_metrics({'1': mass, '2': 1 - mass}, outcome, top_k=1)
            for arm, mass in probabilities.items()}


def public_line_joint_replay(report):
    return _line_joint_day_projection(report, day=LINE_JOINT_DAY, index_commit=LINE_JOINT_ARCHIVE)


def _line_joint_day_projection(report, *, day, index_commit):
    from .model import MODEL_VERSION

    comparison = report['line_joint_comparison']
    counts = {key: comparison['coverage'].get(key, 0) for key in _LINE_JOINT_COUNTS}
    attempted, replayed = report['attempted'], report['replayed_inputs']
    paired = counts['paired_races']
    if ((report['scope'], report['day'], report['archive_commit']) != (OFFICIAL_REPLAY, day, index_commit)
            or any(type(value) is not int or value < 0 for value in (*counts.values(), attempted, replayed))
            or not 0 <= paired <= replayed <= counts['authenticated_line_races'] <= attempted <= 96
            or report['model_version'] != (MODEL_VERSION if replayed else None)
            or counts['official_result_held'] + counts['official_back_or_field_held'] + paired != replayed):
        raise ValueError('GORICAL_LINE_JOINT_PUBLIC_BINDING')
    return dict(schema=LINE_JOINT_PUBLIC_SCHEMA, scope=OFFICIAL_REPLAY, day=day,
                archive_commit=index_commit, model_version=MODEL_VERSION,
                attempted=attempted, replayed_inputs=replayed, counts=counts, independent_future_races=0,
                state='SCORED_RESEARCH_ONLY' if paired else 'HELD_NO_AUTHENTICATED_PAIRS')


def _line_evidence_counts(inputs, *, learn_role_form=False):
    counts = Counter(target_races=1, strict_prior_race_references=len(inputs.history))
    if inputs.comparison_args is None:
        return counts, {}
    try:
        target = inputs.comparison_args['target']
        input_at = inputs.card['inputs_as_of']
        at, cutoff = clock(input_at), clock(target['cutoff_at'])
        if (target['race_id'] != inputs.card['race_id'] or cutoff != clock(inputs.card['cutoff_at'])
                or _entrants(target) != inputs.card['entrants']):
            return counts, {}
    except (KeyError, TypeError, ValueError):
        return counts, {}
    target_lineup = _timely_line_membership(target)
    if (target_lineup is not None and target['line_groups'] == inputs.card.get('lines')
            and clock(target['source_verified_at']) <= at <= cutoff - T15):
        target_pairs, target_roles = target_lineup
        counts['target_races_with_known_lineup'] += 1
        counts['target_adjacent_pairs'] += len(target_pairs)
        counts['target_role_starts'] += len(target_roles)
    else:
        target_pairs, target_roles = set(), set()
    try:
        raw_history = inputs.comparison_args['history_args']['history_records']
        by_id = {row['race_id']: row for row in raw_history}
    except (KeyError, TypeError):
        return counts, {}
    if len(by_id) != len(raw_history):
        return counts, {}
    pair_days, role_days = defaultdict(set), defaultdict(set)
    role_residuals = defaultdict(list)
    for projected in inputs.history:
        row = by_id.get(projected['race_id'])
        if row is None:
            continue
        lineup = _timely_line_membership(row)
        if lineup is None:
            continue
        try:
            matches = row['day'] < target['day'] and official_model_history_record(row, input_at) == projected
        except (KeyError, TypeError, ValueError):
            continue
        if matches:
            counts['eligible_prior_race_references'] += 1
            pairs, roles = lineup
            for pair in pairs & target_pairs:
                pair_days[pair].add(row['day'])
            for role in roles & target_roles:
                role_days[role].add(row['day'])
            if learn_role_form and target_roles:
                registrations = {rider['car']: rider['official_registration_id'] for rider in row['riders']}
                top_three = {registrations[car] for car in projected['finish'][:3]}
                field_rate = len(top_three) / len(roles)
                for registration, role in roles:
                    role_residuals[role].append(int(registration in top_three) - field_rate)
    counts['target_pairs_with_1plus_prior_days'] = len(pair_days)
    counts['target_pairs_with_2plus_prior_days'] = sum(len(days) >= 2 for days in pair_days.values())
    counts['target_role_starts_with_1plus_prior_days'] = len(role_days)
    counts['target_role_starts_with_2plus_prior_days'] = sum(len(days) >= 2 for days in role_days.values())
    role_form = {
        role: max(-_ROLE_FORM_BOUND, min(_ROLE_FORM_BOUND, fsum(residuals) / (len(residuals) + _ROLE_PRIOR_STARTS)))
        for role, residuals in role_residuals.items()
    }
    target_form = {registration: role_form.get(role, 0.0) for registration, role in target_roles}
    return counts, {rider['car']: adjustment for rider in target['riders']
                    if (adjustment := target_form.get(rider['official_registration_id']))}


def _cutoff_band(day, cutoff_at):
    check_race_day(day, cutoff_at)
    hour = clock(cutoff_at).astimezone(JST).hour
    for name, start, end in _CUTOFF_BANDS:
        if start <= hour < end or start > end and (hour >= start or hour < end):
            return name
    raise ValueError('GORICAL_OFFICIAL_CUTOFF_BAND_UNAVAILABLE')


def _with_cutoff_time_band(inputs, original_meta):
    """Add only the verified archive clock feature to the research candidate."""
    source = inputs.comparison_args
    target = source['target']
    target_cutoff = original_meta['cutoff_at']
    if (target['source_admission_status'] != 'ADMITTED' or target['pre_cutoff_authenticated'] is not True
            or not target['race_id'] == original_meta['race_id'] == inputs.card['race_id']
            or not clock(target_cutoff) == clock(inputs.card['cutoff_at']) == clock(target['cutoff_at'])
            == clock(target['published_cutoff_at'])):
        raise ValueError('GORICAL_OFFICIAL_TARGET_CUTOFF_LINKAGE')
    band = _cutoff_band(target['day'], target_cutoff)
    card = dict(inputs.card, context=dict(inputs.card['context'], time_band=band))

    # The existing independent history verifier already bound these raw
    # projections to authentic original and result revisions at input time.
    source_history = source['history_args']['history_records']
    by_id = {row['race_id']: row for row in source_history}
    if len(by_id) != len(source_history):
        raise ValueError('GORICAL_OFFICIAL_HISTORY_CUTOFF_LINKAGE')
    history, prior_riders, same_band_riders = [], set(), set()
    input_at = clock(card['inputs_as_of'])
    support = Counter()
    for projected in inputs.history:
        row = by_id[projected['race_id']]
        if (row['source_admission_status'] != 'ADMITTED' or row['source_available_at_verified'] is not True
                or row['official_result_authenticated'] is not True
                or row['day'] != projected['activity_day'] or row['day'] >= target['day']
                or not clock(row['cutoff_at']) < clock(row['result_at']) == clock(projected['available_at']) < input_at
                or _entrants(row) != projected['entrants']
                or ('published_cutoff_at' in row and clock(row['published_cutoff_at']) != clock(row['cutoff_at']))):
            raise ValueError('GORICAL_OFFICIAL_HISTORY_CUTOFF_LINKAGE')
        prior_band = _cutoff_band(row['day'], row['cutoff_at'])
        history.append(dict(projected, context=dict(projected['context'], time_band=prior_band)))
        riders = {entrant['rider_id'] for entrant in projected['entrants']}
        prior_riders.update(riders)
        if prior_band == band:
            support['same_band_history_race_references'] += 1
            same_band_riders.update(riders)
    target_riders = {entrants['rider_id'] for entrants in card['entrants']}
    support.update(rider_starts=len(target_riders), history_race_references=len(history),
                   rider_starts_with_prior_history=len(target_riders & prior_riders),
                   rider_starts_with_same_band_history=len(target_riders & same_band_riders),
                   target_races_with_same_band_history=int(bool(target_riders & same_band_riders)))
    return card, history, band, support


def _complete_geometry(context):
    from .model import _CONTEXT_NUMERIC, _bounded

    geometry = {key: _bounded(context.get(key), *_CONTEXT_NUMERIC[key]) for key in _HISTORICAL_GEOMETRY}
    return geometry if all(value is not None for value in geometry.values()) else None


def _with_historical_geometry(inputs, venues, target_geometry):
    """Use the venue facts available at each already-admitted prior race's T−15."""
    source = inputs.comparison_args
    card = inputs.card
    target = source['target']
    at, cutoff = (clock(card[key]) for key in ('inputs_as_of', 'cutoff_at'))
    if (target['race_id'] != card['race_id'] or clock(target['cutoff_at']) != cutoff
            or at != cutoff - T15):
        raise ValueError('GORICAL_OFFICIAL_GEOMETRY_TARGET_LINKAGE')
    check_race_day(target['day'], target['cutoff_at'])
    prior_rows = source['history_args']['history_records']
    by_race = {row['race_id']: row for row in prior_rows}
    if len(by_race) != len(prior_rows):
        raise ValueError('GORICAL_OFFICIAL_GEOMETRY_HISTORY_LINKAGE')
    history = []
    target_riders = {entrant['rider_id'] for entrant in card['entrants']}
    supported, same_geometry = set(), set()
    coverage = Counter(target_rider_starts=len(target_riders), prior_race_references=len(inputs.history))
    for projected in inputs.history:
        row = by_race[projected['race_id']]
        prior_cutoff = clock(row['cutoff_at'])
        check_race_day(row['day'], row['cutoff_at'])
        if (row['day'] >= target['day'] or row['race_id'][:8] != row['day'].replace('-', '')
                or row['venue_code'] != row['race_id'][8:10]
                or row['pre_cutoff_authenticated'] is not True or row['source_available_at_verified'] is not True
                or clock(row['source_verified_at']) > prior_cutoff
                or official_model_history_record(row, at.isoformat()) != projected):
            raise ValueError('GORICAL_OFFICIAL_GEOMETRY_HISTORY_LINKAGE')
        for key in ('source_original_evidence_sha256', 'result_revision_evidence_sha256', 'result_source_sha256'):
            checked_sha(row[key])
        matched = target_riders.intersection(entrant['rider_id'] for entrant in projected['entrants'])
        if not matched:
            history.append(projected)
            continue
        coverage['prior_race_references_with_matching_riders'] += 1
        facts = venues.features(row['venue_code'], row['day'], (prior_cutoff - T15).isoformat(),
                                allow_current_geometry_assumption=False)
        geometry = _complete_geometry({key: facts[field] for key, field in _HISTORICAL_GEOMETRY.items()})
        if geometry is None or facts['retrospective_current_geometry_assumption']:
            history.append(projected)
            continue
        history.append(dict(projected, context=dict(projected['context'], **geometry)))
        coverage['prior_race_references_with_geometry'] += 1
        coverage['prior_geometry_rider_starts'] += len(matched)
        supported.update(matched)
        if geometry == target_geometry:
            same_geometry.update(matched)
    coverage['target_rider_starts_with_prior_geometry'] = len(supported)
    coverage['target_rider_starts_with_same_geometry'] = len(same_geometry)
    return history, coverage


def _prior_scheduled_feature(row, reader, private_pem, cache, verify):
    # Use the producer packet sealed with the exact independently admitted
    # historical result. Older Actions artifacts may have expired.
    from race_ai.keirin_nationwide_cipher_history import GitCipherArchiveError

    key = (checked_sha(row['source_original_evidence_sha256']), checked_sha(row['result_revision_evidence_sha256']))
    if key in cache:
        return cache[key]
    try:
        store = reader._store(row['day'])
        race_id = row['race_id']
        original = store.index['originals'][race_id]
        revisions = [meta for meta in store.index['results'][race_id] if meta['evidence_sha256'] == key[1]]
        if original['evidence_sha256'] != key[0] or len(revisions) != 1:
            raise ValueError('GORICAL_MEETING_DAY_PRIOR_ARCHIVE_LINKAGE')
        result = store.read(revisions[0], private_pem)
        if result['original_evidence_sha256'] != key[0]:
            raise ValueError('GORICAL_MEETING_DAY_PRIOR_RESULT_LINKAGE')
        feature = verify(store.read(original, private_pem), original, result['origin_packets']['producer'])
    except (GitCipherArchiveError, OSError):
        # A transient read must not change the history against a fixed archive.
        raise
    except (KeyError, TypeError, ValueError):
        feature = None
    cache[key] = feature
    return feature


def _prior_meeting_day(row, reader, private_pem, cache):
    from .meeting_day import verified_scheduled_meeting_day

    return _prior_scheduled_feature(row, reader, private_pem, cache, verified_scheduled_meeting_day)


def _with_meeting_day_form(inputs, original_meta, *, reader, private_pem, producer_packets, cache):
    from .meeting_day import verified_scheduled_meeting_day

    source = inputs.comparison_args
    payload = source['payload']
    if (inputs.card['race_id'] != original_meta['race_id']
            or clock(inputs.card['inputs_as_of']) != clock(original_meta['cutoff_at']) - T15):
        raise ValueError('GORICAL_MEETING_DAY_TARGET_OR_CLOCK_CHANGED')
    target_day = verified_scheduled_meeting_day(payload, original_meta,
                                               producer_packets[payload['producer_run_id']]['producer'])
    card = dict(inputs.card, context=dict(inputs.card['context'], meeting_day=target_day))
    history = []
    source_history = source['history_args']['history_records']
    by_race = {row['race_id']: row for row in source_history}
    if len(by_race) != len(source_history):
        raise ValueError('GORICAL_MEETING_DAY_HISTORICAL_IDENTITIES_CHANGED')
    support = Counter(target_races_with_meeting_day=1, history_race_references=len(inputs.history))
    supported_riders = set()
    for projected in inputs.history:
        row = by_race[projected['race_id']]
        if (row['day'] >= source['target']['day']
                or official_model_history_record(row, card['inputs_as_of']) != projected):
            raise ValueError('GORICAL_MEETING_DAY_HISTORY_NOT_FROM_STRICT_PRIOR')
        day = _prior_meeting_day(row, reader, private_pem, cache)
        if day is not None:
            support['history_race_references_with_meeting_day'] += 1
            supported_riders.update(entrant['rider_id'] for entrant in projected['entrants'])
            projected = dict(projected, context=dict(projected['context'], meeting_day=day))
        history.append(projected)
    support['rider_starts_with_meeting_day_history'] = sum(
        entrant['rider_id'] in supported_riders for entrant in card['entrants'])
    return card, history, target_day, support


def _with_round_stage_form(inputs, original_meta, *, reader, private_pem, producer_packets, cache):
    from research.chatgpt_dt_r1.official_history import LOOKBACK_DAYS

    from .round_stage import verified_scheduled_round_stage

    card, source = inputs.card, inputs.comparison_args
    payload = source['payload']
    at = card['inputs_as_of']
    if (card['race_id'] != original_meta['race_id'] or clock(at) != clock(original_meta['cutoff_at']) - T15):
        raise ValueError('GORICAL_ROUND_STAGE_TARGET_OR_CLOCK_CHANGED')
    target_stage = verified_scheduled_round_stage(payload, original_meta,
                                                  producer_packets[payload['producer_run_id']]['producer'])
    if target_stage != card['context'].get('round_type'):
        raise ValueError('GORICAL_ROUND_STAGE_TARGET_PROJECTION_CHANGED')
    support = Counter(target_races_with_verified_round_stage=int(target_stage is not None),
                      history_race_references=len(inputs.history), history_race_references_with_matching_riders=0,
                      history_race_references_with_round_source_by_t15=0,
                      history_race_references_with_verified_round_stage=0,
                      history_race_references_beyond_default_with_verified_round_stage=0,
                      target_rider_starts_with_prior_round_stage=0, target_rider_starts_with_same_round_stage=0,
                      target_rider_starts_with_same_round_stage_only_beyond_default=0)
    if target_stage is None:
        return inputs.history, target_stage, support

    source_history = source['history_args']['history_records']
    by_race = {row['race_id']: row for row in source_history}
    if len(by_race) != len(source_history):
        raise ValueError('GORICAL_ROUND_STAGE_HISTORICAL_IDENTITIES_CHANGED')
    target_day = checked_day(source['target']['day'])
    target_riders = {entrant['rider_id'] for entrant in card['entrants']}
    history, any_prior, recent_same, older_same = [], set(), set(), set()
    for projected in inputs.history:
        row = by_race[projected['race_id']]
        age = (target_day - checked_day(row['day'])).days
        if age <= 0 or official_model_history_record(row, at) != projected:
            raise ValueError('GORICAL_ROUND_STAGE_HISTORY_NOT_FROM_STRICT_PRIOR')
        riders = target_riders.intersection(entrant['rider_id'] for entrant in projected['entrants'])
        support['history_race_references_with_matching_riders'] += bool(riders)
        stage = None
        if (riders and 'round_type' not in projected['context'] and row.get('source_verified_at')
                and clock(row['source_verified_at']) <= clock(row['cutoff_at']) - T15):
            support['history_race_references_with_round_source_by_t15'] += 1
            stage = _prior_scheduled_feature(row, reader, private_pem, cache, verified_scheduled_round_stage)
        if stage is not None:
            projected = dict(projected, context=dict(projected['context'], round_type=stage))
            support['history_race_references_with_verified_round_stage'] += 1
            any_prior.update(riders)
            beyond_default = age > LOOKBACK_DAYS
            support['history_race_references_beyond_default_with_verified_round_stage'] += beyond_default
            if stage == target_stage:
                (older_same if beyond_default else recent_same).update(riders)
        history.append(projected)
    support['target_rider_starts_with_prior_round_stage'] = len(any_prior)
    support['target_rider_starts_with_same_round_stage'] = len(recent_same | older_same)
    support['target_rider_starts_with_same_round_stage_only_beyond_default'] = len(older_same - recent_same)
    return history, target_stage, support


def _profile_finish_evidence(inputs):
    from research.chatgpt_dt_r1.official_personal_history import READY, profile_finishes

    source = inputs.comparison_args
    target = source['target']
    if target['race_id'] != inputs.card['race_id'] or _entrants(target) != inputs.card['entrants']:
        raise ValueError('GORICAL_PERSONAL_FINISH_TARGET_CHANGED')
    selected = profile_finishes(source['original'], target, prediction_at=inputs.card['inputs_as_of'])
    if selected['status'] != READY:
        return None, selected['status']
    cars = {rider['identity_key']: rider['car'] for rider in target['riders']}
    observations = [dict({key: event[key] for key in ('race_id', 'published_at', 'rank', 'field_size', 'source_sha256')},
                         car=cars[event['identity_key']]) for event in selected['events']]
    return dict(proof_sha256=checked_sha(selected['proof_sha256']), events=observations), READY



def _official_programmed_distance(inputs):
    from race_ai import keirin_official_sp_receipt as receipt
    from race_ai.keirin_official_form_history import _aware
    from .race_distance import scheduled_race_distance

    card = inputs.card
    source = inputs.comparison_args
    target, payload, original = (source[key] for key in ('target', 'payload', 'original'))
    snapshot = original['snapshot']
    proof = original['origin_receipts']['baseline_origin']
    cutoff = clock(card['cutoff_at'])
    captured = snapshot['cutoff_source']
    args = payload['baseline_arguments']['card_arguments']
    if (target['source_admission_status'] != 'ADMITTED' or target['pre_cutoff_authenticated'] is not True
            or target['source_available_at_verified'] is not True or snapshot != payload['snapshot']
            or proof['state'] != 'GITHUB_PRE_CUTOFF_ORIGIN_VERIFIED'
            or not card['race_id'] == target['race_id'] == payload['race_id'] == snapshot['race_id'] == proof['race_id']
            or not cutoff == clock(target['cutoff_at']) == clock(snapshot['published_cutoff_at'])
            == clock(proof['official_cutoff_at'])
            or not args['detail_sha256'] == captured['bytes_sha256'] == target['source_sha256']
            or not _aware(args['detail_observed_at']) == clock(captured['captured_at']) <= clock(snapshot['as_of'])
            <= clock(proof['latest_server_evidence_at']) == clock(target['source_verified_at'])
            <= clock(card['inputs_as_of']) <= cutoff - T15):
        raise ValueError('GORICAL_PROGRAMMED_DISTANCE_OFFICIAL_SOURCE_BINDING')
    document = receipt._body(args['detail_raw'], args['detail_sha256'])
    return scheduled_race_distance(document, card['race_id'])


def _single_day_comparison(coverage, matched):
    scores = {'current': {}, 'candidate': {}}
    for measure, pairs in matched.items():
        current, candidate = map(_summarize, zip(*pairs, strict=True))
        scores['current'][measure] = current
        scores['candidate'][measure] = candidate
    state = 'HOLD_NO_VALIDATED_CANDIDATE_INPUTS'
    if coverage['candidate_inputs']:
        state = 'HOLD_NO_CANDIDATE_FORECASTS'
    if coverage['candidate_forecasts']:
        state = 'HOLD_NO_PAIRED_OFFICIAL_RESULTS'
    if matched:
        state = 'PAIRED_RETROSPECTIVE_RESULTS'
    return dict(
        state=state, coverage=dict(coverage), scores=scores,
        candidate_minus_current_log_loss={
            market: scores['candidate'][market]['log_loss'] - scores['current'][market]['log_loss']
            for market in scores['candidate']
        },
        paired_jst_day_log_loss_ci95=dict.fromkeys(matched),
        independent_future_races=0,
    )


def _paired_outcome_totals(matched):
    from .pace_calibration import _outcome_totals

    return {
        arm: {market: _outcome_totals([pair[index] for pair in pairs]) for market, pairs in matched.items()}
        for index, arm in enumerate(('current', 'candidate'))
    }


def _match_half_lap_times(predicted, row, timed):
    revision = row['result_revision_evidence_sha256']
    if timed is None or timed['result_revision_evidence_sha256'] != revision:
        return None
    observed = {str(rider['car']): rider.get('half_lap_seconds') for rider in timed['result_rows']}
    return _half_lap_pairs(predicted, observed)


def _half_lap_pairs(predicted, observed):
    pairs = []
    for car, summary in predicted.items():
        seconds = observed.get(car)
        if type(seconds) in (int, float) and isfinite(seconds) and seconds > 0:
            pairs.append((summary['mean_seconds'] - seconds,
                          summary['p10_seconds'] <= seconds <= summary['p90_seconds']))
    return pairs


def _half_lap_report(coverage, pairs):
    errors = [error for error, _ in pairs]
    return dict(
        state='OFFICIAL_HALF_LAP_TIMES_MATCHED' if errors else 'HOLD_NO_MATCHED_OFFICIAL_HALF_LAP_TIMES',
        measurement_source='KEIRIN_JP_OFFICIAL_AGARI',
        interval='INDIVIDUAL_FINAL_BACK_CROSSING_TO_FINISH_CROSSING',
        coverage=dict(coverage, matched_rider_starts=len(errors)),
        mean_absolute_error_seconds=mean(map(abs, errors)) if errors else None,
        root_mean_square_error_seconds=sqrt(mean(error ** 2 for error in errors)) if errors else None,
        mean_error_seconds=mean(errors) if errors else None,
        empirical_80pct_interval_coverage=mean(covered for _, covered in pairs) if pairs else None,
    )


ACCELERATION_CROSSINGS_ARCHIVE = 'dc9dd255ff5d2f595977f4b242ce97768ab5538a'
ACCELERATION_CROSSINGS_DAYS = ('2026-11-29', '2026-11-30', '2026-12-01', '2026-12-02')
ACCELERATION_CROSSINGS_RULE = 'ACCELERATION_AWARE_UNCONSTRAINED_CHECKPOINT_CROSSINGS_V1'


MATCHUP_REPLAY_DAY = '2026-12-02'
_MATCHUP_NOV28_DAY = '2026-11-28'
_MATCHUP_NOV28_COHORT = 'NOV28_MATCHUP_SUPPORT_V1'
_MATCHUP_COMMON_OPPONENT_COHORT = 'DEC02_COMMON_OPPONENT_MATCHUP_V1'
_MATCHUP_COMMON_OPPONENT_14D_COHORT = 'DEC02_COMMON_OPPONENT_MATCHUP_14D_V1'
_MATCHUP_TARGET_COUNTS = (
    'matchup_target_authenticated', 'matchup_target_after_t15_held', 'matchup_source_or_history_held',
)
MATCHUP_REPLAY_ARCHIVE = 'dc9dd255ff5d2f595977f4b242ce97768ab5538a'
MATCHUP_REPLAY_PUBLIC_SCHEMA = 'GORICAL_MATCHUP_REPLAY_PUBLIC_V1'
_MATCHUP_COUNTS = (
    'candidate_inputs', 'candidate_forecasts', 'paired_official_results',
    'matchup_insufficient_support_held', 'matchup_evidence_held', 'matchup_unchanged_held',
    'candidate_forecast_held', 'candidate_official_result_held', 'candidate_scoring_held',
    'matchup_supported_pairs', 'matchup_supported_pair_days',
)


def _matchup_evidence_or_hold(inputs, coverage, *, common_opponents=False):
    from .matchup_trial import _evidence

    try:
        evidence = _evidence(inputs, common_opponents=common_opponents)
    except (KeyError, TypeError, ValueError):
        coverage['matchup_evidence_held'] += 1
        return None
    if evidence is None:
        coverage['matchup_insufficient_support_held'] += 1
    return evidence


def public_matchup_replay(report):
    """Project only scope, status, and bounded coverage for a private replay."""
    from research.chatgpt_dt_r1.official_history import EXTENDED_RESEARCH_LOOKBACK_DAYS

    from .matchup_trial import COMMON_OPPONENT_VERSION, MATCHUP_VERSION

    comparison = report['matchup_comparison']
    day = report['day']
    version = comparison['model_version']
    common_opponents = version == COMMON_OPPONENT_VERSION
    extended = 'history_lookback_days' in comparison
    horizon = comparison.get('history_lookback_days')
    if extended and (not common_opponents or type(horizon) is not int or horizon != EXTENDED_RESEARCH_LOOKBACK_DAYS):
        raise ValueError('GORICAL_MATCHUP_PUBLIC_BINDING')
    screened = common_opponents or day == _MATCHUP_NOV28_DAY
    cohort = _MATCHUP_NOV28_COHORT
    if common_opponents:
        cohort = _MATCHUP_COMMON_OPPONENT_14D_COHORT if extended else _MATCHUP_COMMON_OPPONENT_COHORT
    keys = _MATCHUP_COUNTS + (_MATCHUP_TARGET_COUNTS if screened else ())
    if common_opponents:
        keys += ('matchup_common_opponent_links',)
    counts = {key: comparison['coverage'][key] for key in keys}
    attempted, replayed, originals = (report[key] for key in (
        'attempted', 'replayed_inputs', 'genuine_gorical_pre_cutoff_originals'))
    state = comparison['state']
    if (type(attempted) is not int or type(replayed) is not int or type(originals) is not int
            or any(type(count) is not int or count < 0 for count in counts.values())
            or not 0 <= counts['paired_official_results'] <= counts['candidate_forecasts']
            <= counts['candidate_inputs'] <= replayed <= attempted <= 96 or originals != 0
            or state not in ('HOLD_NO_VALIDATED_CANDIDATE_INPUTS', 'HOLD_NO_CANDIDATE_FORECASTS',
                             'HOLD_NO_PAIRED_OFFICIAL_RESULTS', 'PAIRED_RETROSPECTIVE_RESULTS')
            or day not in (MATCHUP_REPLAY_DAY, _MATCHUP_NOV28_DAY)
            or version not in (MATCHUP_VERSION, COMMON_OPPONENT_VERSION)
            or (common_opponents and (day != MATCHUP_REPLAY_DAY
                                      or counts['matchup_common_opponent_links'] < counts['matchup_supported_pairs']))
            or (report['scope'], report['archive_commit']) != (OFFICIAL_REPLAY, MATCHUP_REPLAY_ARCHIVE)
            or (screened and (comparison.get('cohort') != cohort
                              or sum(counts[key] for key in _MATCHUP_TARGET_COUNTS) != attempted
                              or counts['matchup_target_authenticated'] != counts['candidate_inputs']
                              + counts['matchup_insufficient_support_held'] + counts['matchup_evidence_held']))):
        raise ValueError('GORICAL_MATCHUP_PUBLIC_BINDING')
    return dict(schema=MATCHUP_REPLAY_PUBLIC_SCHEMA, scope=OFFICIAL_REPLAY, day=day,
                archive_commit=MATCHUP_REPLAY_ARCHIVE, attempted=attempted, replayed_inputs=replayed,
                genuine_gorical_pre_cutoff_originals=0, model_version=version, state=state,
                coverage=counts, independent_future_races=0, operational_model_changed=False,
                **({'cohort': cohort} if screened else {}),
                **({'history_lookback_days': horizon} if extended else {}))


def run_official_replay(*, repo, day, index_commit, private_pem, count, predict, config,
                        compare_cutoff_time_band=False, verify_half_lap_time=False, verify_line_evidence=False,
                        compare_line_role_form=False, compare_meeting_day_form=False, compare_round_stage_form=False,
                        compare_profile_finish_form=False, compare_historical_geometry=False,
                        compare_ordered_mc_calibration=False, compare_line_formation_sensitivity=False,
                        compare_historical_back_tactics=False, compare_programmed_motion=False, compare_rider_pace=False,
                        compare_late_line_following=False, compare_recent_race_load=False,
                        compare_acceleration_crossings=False, compare_matchup=False,
                        round_history_lookback_days=None, include_completed_activity=False, compare_line_joint=False,
                        matchup_common_opponents=False, matchup_history_lookback_days=None, _line_joint_period=False):
    """Recompute at T−15; select official truth after all forecasts are formed."""
    from race_ai import keirin_official_nationwide_records as records
    from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
    from research.chatgpt_dt_r1.official_history import EXTENDED_RESEARCH_LOOKBACK_DAYS, LOOKBACK_DAYS, OfficialHistory, _HistoryHold
    from research.chatgpt_dt_r1.venues import VenueStore

    if (type(compare_line_joint) is not bool or type(_line_joint_period) is not bool
            or (_line_joint_period and not compare_line_joint)):
        raise ValueError('GORICAL_LINE_JOINT_FLAG')
    if type(matchup_common_opponents) is not bool or (matchup_common_opponents and not compare_matchup):
        raise ValueError('GORICAL_COMMON_OPPONENTS_REQUIRES_MATCHUP_REPLAY')
    if not 1 <= count <= 96 or not private_pem:
        raise ValueError('GORICAL_OFFICIAL_REPLAY_REQUIRES_EXISTING_OWNER_KEY_AND_BOUNDED_SAMPLE')
    if type(include_completed_activity) is not bool or (include_completed_activity and (
        not compare_recent_race_load or day not in ACCELERATION_CROSSINGS_DAYS
        or index_commit != ACCELERATION_CROSSINGS_ARCHIVE or count != 96
    )):
        raise ValueError('GORICAL_COMPLETED_ACTIVITY_REQUIRES_REGISTERED_REPLAY')
    if round_history_lookback_days is not None and (
        not compare_round_stage_form or type(round_history_lookback_days) is not int or
        round_history_lookback_days not in (LOOKBACK_DAYS, EXTENDED_RESEARCH_LOOKBACK_DAYS)
    ):
        raise ValueError('GORICAL_ROUND_HISTORY_LOOKBACK')
    if matchup_history_lookback_days is not None and (
        not matchup_common_opponents or type(matchup_history_lookback_days) is not int
        or matchup_history_lookback_days != EXTENDED_RESEARCH_LOOKBACK_DAYS
    ):
        raise ValueError('GORICAL_MATCHUP_HISTORY_LOOKBACK')
    history_horizon = matchup_history_lookback_days or round_history_lookback_days
    history_options = (dict(history_lookback_days=history_horizon)
                       if history_horizon == EXTENDED_RESEARCH_LOOKBACK_DAYS else {})
    if sum((compare_cutoff_time_band, compare_line_role_form, compare_meeting_day_form, compare_round_stage_form,
            compare_profile_finish_form, compare_historical_geometry, compare_ordered_mc_calibration,
            compare_line_formation_sensitivity, compare_historical_back_tactics, compare_programmed_motion,
            compare_rider_pace, compare_late_line_following, compare_recent_race_load,
            compare_acceleration_crossings, compare_matchup, compare_line_joint)) > 1:
        raise ValueError('GORICAL_OFFICIAL_REPLAY_COMPARE_ONE_CANDIDATE')
    if compare_line_joint:
        from .model import MODEL_VERSION, SimulationConfig

        days, registered_index = ((LINE_JOINT_PERIOD_DAYS, LINE_JOINT_PERIOD_ARCHIVE) if _line_joint_period
                                  else ((LINE_JOINT_DAY,), LINE_JOINT_ARCHIVE))
        if (day not in days or index_commit != registered_index or count != 96
                or config != SimulationConfig() or verify_half_lap_time or verify_line_evidence
                or datetime.now(timezone.utc).astimezone(JST).date() <= checked_day(day)):
            raise ValueError('GORICAL_LINE_JOINT_REQUIRES_REGISTERED_REPLAY')
        joint_counts, joint_cards, joint_scores = Counter(), {}, defaultdict(list)
    screened_matchup = compare_matchup and (matchup_common_opponents or day == _MATCHUP_NOV28_DAY)
    if compare_matchup:
        from .matchup_trial import COMMON_OPPONENT_VERSION, MATCHUP_SCHEMA, MATCHUP_VERSION
        from .model import SimulationConfig

        matchup_version = COMMON_OPPONENT_VERSION if matchup_common_opponents else MATCHUP_VERSION
        matchup_cohort = _MATCHUP_NOV28_COHORT
        if matchup_common_opponents:
            matchup_cohort = (_MATCHUP_COMMON_OPPONENT_14D_COHORT if matchup_history_lookback_days is not None
                              else _MATCHUP_COMMON_OPPONENT_COHORT)
        matchup_days = (MATCHUP_REPLAY_DAY,) if matchup_common_opponents else (MATCHUP_REPLAY_DAY, _MATCHUP_NOV28_DAY)
        if (day not in matchup_days or index_commit != MATCHUP_REPLAY_ARCHIVE or count != 96
                or config != SimulationConfig() or verify_half_lap_time or verify_line_evidence
                or datetime.now(timezone.utc).astimezone(JST).date() <= checked_day(day)):
            raise ValueError('GORICAL_MATCHUP_REQUIRES_REGISTERED_REPLAY')
        if screened_matchup:
            history_options['classify_late_target'] = True
    if compare_programmed_motion:
        from .model import PROGRAMMED_MOTION_VERSION
        from .race_distance import RaceDistanceHold

        motion_holds = Counter()
    if compare_rider_pace or compare_late_line_following:
        from .model import PHASES
    if compare_rider_pace:
        from .model import RIDER_PACE_VERSION
        from .rider_pace import RIDER_PACE_RULE, update_rider_pace

        pace_state, pace_bindings = None, []
    if compare_late_line_following:
        from .model import LATE_LINE_FOLLOWING_VERSION, SimulationConfig

        if config != SimulationConfig():
            raise ValueError('GORICAL_LATE_LINE_FOLLOWING_STUDY_REQUIRES_STANDARD_TRIALS')
    if compare_recent_race_load:
        from .model import COMPLETED_ACTIVITY_VERSION, RECENT_RACE_LOAD_ABLATION_VERSION, SimulationConfig

        if config != SimulationConfig():
            raise ValueError('GORICAL_RECENT_RACE_LOAD_STUDY_REQUIRES_STANDARD_TRIALS')
        load_version = COMPLETED_ACTIVITY_VERSION if include_completed_activity else RECENT_RACE_LOAD_ABLATION_VERSION
    if compare_acceleration_crossings:
        from .model import ACCELERATION_CROSSINGS_VERSION, SimulationConfig
        from .pace_trial import check_half_lap_times

        if (day not in ACCELERATION_CROSSINGS_DAYS or index_commit != ACCELERATION_CROSSINGS_ARCHIVE
                or count != 96 or config != SimulationConfig()):
            raise ValueError('GORICAL_ACCELERATION_CROSSINGS_REQUIRES_REGISTERED_REPLAY')
        acceleration_steps = {}
    compare_timing = (compare_programmed_motion or compare_rider_pace or compare_late_line_following
                      or compare_recent_race_load or compare_acceleration_crossings)
    if compare_timing:
        if (config.trials, config.max_trials, config.tolerance) != (1000, 1000, None):
            raise ValueError('GORICAL_PAIRED_MOTION_STUDY_REQUIRES_1000_TRIALS' if compare_rider_pace else
                             'GORICAL_PROGRAMMED_MOTION_STUDY_REQUIRES_1000_TRIALS')
        paired_timing = {'current': [], 'candidate': []}
    started = perf_counter()
    store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    timing = reader.with_half_lap(store) if compare_rider_pace else None
    client, cache = GitHubEvidenceClient(), {}
    venues = VenueStore.load()
    if compare_line_joint and store.head != index_commit:
        raise ValueError('GORICAL_LINE_JOINT_OFFICIAL_ARCHIVE_BINDING')
    ids = sorted(store.index['originals'])
    selected_ids = ids[:count]
    if compare_rider_pace:
        selected_ids.sort(key=lambda race_id: clock(store.index['originals'][race_id]['cutoff_at']))
    records.prefetch_original_sources(store, selected_ids)
    cases, candidates = {}, {}
    coverage = Counter()
    pair_coverage = Counter(dict(candidate_inputs=0, candidate_forecasts=0, paired_official_results=0))
    if compare_matchup:
        pair_coverage.update(dict.fromkeys(_MATCHUP_COUNTS + (_MATCHUP_TARGET_COUNTS if screened_matchup else ()), 0))
        if matchup_common_opponents:
            pair_coverage['matchup_common_opponent_links'] = 0
    ordered_zero_counts = {'current': 0, 'candidate': 0} if compare_ordered_mc_calibration else None
    target_bands, target_meeting_days, timing_coverage = Counter(), Counter(), Counter()
    meeting_days, round_stages, geometry_support, recent_load_starts = {}, {}, {}, {}
    completed_activity_exposures = {}
    target_round_stages = Counter()
    if compare_historical_geometry:
        pair_coverage.update(dict.fromkeys(_GEOMETRY_SUPPORT_COUNTS, 0))
    if compare_timing:
        pair_coverage.update(timed_races=0, matched_time_held=0)
    if compare_acceleration_crossings:
        pair_coverage.update(acceleration_aware_rider_steps=0, acceleration_eligible_rider_steps=0,
                             races_with_acceleration_aware_crossings=0)
    if compare_line_formation_sensitivity or compare_late_line_following:
        pair_coverage.update(authenticated_line_races=0, authenticated_adjacent_pairs=0)
    if compare_late_line_following:
        pair_coverage.update(through_final_back_invariance_verified=0, changed_post_back_races=0)
    if compare_historical_back_tactics:
        pair_coverage.update(historical_official_back_marks_used=0, historical_official_back_rider_starts=0,
                             target_rider_starts_with_historical_official_back=0,
                             no_historical_official_back_marks_held=0, historical_back_provenance_held=0)
    profile_source_states = Counter()
    meeting_day_holds = Counter()
    line_coverage = Counter(dict.fromkeys((
        'target_races', 'target_races_with_known_lineup', 'target_adjacent_pairs',
        'target_pairs_with_1plus_prior_days', 'target_pairs_with_2plus_prior_days',
        'strict_prior_race_references', 'eligible_prior_race_references', 'target_role_starts',
        'target_role_starts_with_1plus_prior_days', 'target_role_starts_with_2plus_prior_days',
    ), 0)) if verify_line_evidence else None
    model_version = None
    for race_id in selected_ids:
        meta = store.index['originals'][race_id]
        at = (clock(meta['cutoff_at']) - T15).isoformat()
        try:
            inputs = _source_bundle(store, race_id, private_pem=private_pem, client=client, cache=cache,
                                    reader=reader, venues=venues, at=at, **history_options)
        except (KeyError, ValueError, OSError) as error:
            coverage['official_source_or_history_held'] += 1
            if compare_line_joint:
                joint_counts['official_source_or_history_held'] += 1
            if screened_matchup:
                key = ('matchup_target_after_t15_held' if isinstance(error, _MatchupTargetAfterT15)
                       else 'matchup_source_or_history_held')
                pair_coverage[key] += 1
            continue
        if screened_matchup:
            pair_coverage['matchup_target_authenticated'] += 1
            evidence = _matchup_evidence_or_hold(inputs, pair_coverage, common_opponents=matchup_common_opponents)
            if evidence is None:
                continue
        role_form = {}
        if line_coverage is not None or compare_line_role_form:
            line_counts, role_form = _line_evidence_counts(inputs, learn_role_form=compare_line_role_form)
            if line_coverage is not None:
                line_coverage.update(line_counts)
        seed = seed_for(race_id)
        include_times = (verify_half_lap_time or compare_timing) and 'lap_m' in inputs.card['context']
        if verify_half_lap_time and not include_times:
            timing_coverage['geometry_missing'] += 1
        options = {'include_half_lap_times': True} if include_times else {}
        if compare_line_joint:
            try:
                card = _authenticated_line_card(inputs, meta, joint_counts)
            except (KeyError, TypeError, ValueError):
                joint_counts['line_card_binding_held'] += 1
                continue
            if card is None:
                continue
            if len(card['lines']) < 2:
                joint_counts['single_group_held'] += 1
                continue
            joint_cards[race_id] = card
            options['include_line_joint'] = True
        try:
            prediction = predict(inputs.card, inputs.history, seed=seed, config=config, **options)
        except ValueError as error:
            if (not (compare_late_line_following or compare_recent_race_load or compare_acceleration_crossings)
                    or not include_times
                    or str(error) != 'GORICAL_HALF_LAP_CROSSING_UNAVAILABLE'):
                raise
            include_times = False
            pair_coverage['baseline_half_lap_held'] += 1
            prediction = predict(inputs.card, inputs.history, seed=seed, config=config)
        if include_times:
            timing_coverage['simulated_races'] += 1
            timing_coverage['simulated_rider_starts'] += len(prediction['half_lap_times'])
        cases[race_id] = prediction
        model_version = prediction['model_version']
        if compare_line_joint and model_version != MODEL_VERSION:
            raise ValueError('GORICAL_LINE_JOINT_MODEL_VERSION')
        coverage['input_races_with_prior_history'] += bool(inputs.history)
        coverage['training_race_references'] += len(inputs.history)
        candidate_options = {}
        if compare_cutoff_time_band:
            try:
                card, history, band, support = _with_cutoff_time_band(inputs, meta)
            except (KeyError, TypeError, ValueError):
                pair_coverage['official_cutoff_linkage_held'] += 1
                continue
            target_bands[band] += 1
            pair_coverage.update(support)
        elif compare_line_role_form and role_form:
            card, history = inputs.card, inputs.history
            candidate_options['line_role_form'] = role_form
            pair_coverage['candidate_adjusted_starts'] += len(role_form)
        elif compare_meeting_day_form:
            from .meeting_day import MeetingDayEvidenceHold

            try:
                card, history, meeting_day, support = _with_meeting_day_form(
                    inputs, meta, reader=reader, private_pem=private_pem, producer_packets=cache, cache=meeting_days)
            except (KeyError, OSError, TypeError, ValueError) as error:
                pair_coverage['meeting_day_provenance_held'] += 1
                stage = error.stage if isinstance(error, MeetingDayEvidenceHold) else 'ARCHIVE_OR_LINKAGE'
                meeting_day_holds[stage] += 1
                continue
            target_meeting_days[str(meeting_day)] += 1
            pair_coverage.update(support)
            if not support['rider_starts_with_meeting_day_history']:
                continue
        elif compare_round_stage_form:
            card = inputs.card
            try:
                history, stage, support = _with_round_stage_form(
                    inputs, meta, reader=reader, private_pem=private_pem, producer_packets=cache, cache=round_stages)
            except (KeyError, OSError, TypeError, ValueError):
                pair_coverage['round_stage_provenance_held'] += 1
                continue
            if stage is not None:
                target_round_stages[stage] += 1
            pair_coverage.update(support)
            if not support['target_rider_starts_with_same_round_stage']:
                continue
            pair_coverage['candidate_races_supported_only_beyond_default'] += (
                support.get('target_rider_starts_with_same_round_stage_only_beyond_default', 0)
                == support['target_rider_starts_with_same_round_stage'])
        elif compare_profile_finish_form:
            try:
                profile_evidence, state = _profile_finish_evidence(inputs)
            except (KeyError, TypeError, ValueError):
                profile_source_states['PROFILE_EVIDENCE_UNVERIFIED'] += 1
                continue
            profile_source_states[state] += 1
            if profile_evidence is None:
                continue
            card, history = inputs.card, inputs.history
            candidate_options['profile_finish_evidence'] = profile_evidence
            pair_coverage['profile_available_finish_exposures'] += len(profile_evidence['events'])
        elif compare_historical_geometry:
            card = inputs.card
            target_geometry = _complete_geometry(card['context'])
            if target_geometry is None:
                pair_coverage['target_geometry_held'] += 1
                continue
            try:
                history, support = _with_historical_geometry(inputs, venues, target_geometry)
            except (KeyError, TypeError, ValueError):
                pair_coverage['historical_geometry_provenance_held'] += 1
                continue
            pair_coverage.update(support)
            if not support['target_rider_starts_with_prior_geometry']:
                pair_coverage['prior_geometry_support_held'] += 1
                continue
            geometry_support[race_id] = support['target_rider_starts_with_prior_geometry']
        elif compare_line_formation_sensitivity or compare_late_line_following:
            try:
                card = _authenticated_line_card(inputs, meta, pair_coverage)
            except (KeyError, TypeError, ValueError):
                pair_coverage['line_card_binding_held'] += 1
                continue
            if card is None:
                continue
            history = inputs.history
            if compare_line_formation_sensitivity:
                card = {key: value for key, value in card.items() if key != 'lines'}
            else:
                candidate_options.update(weaken_late_line_following=True, include_half_lap_times=include_times)
        elif compare_historical_back_tactics:
            card = inputs.card
            try:
                history, support = _historical_back_ablation(inputs)
            except (KeyError, TypeError, ValueError):
                pair_coverage['historical_back_provenance_held'] += 1
                continue
            if history is None:
                pair_coverage['no_historical_official_back_marks_held'] += 1
                continue
            pair_coverage.update(support)
        elif compare_programmed_motion:
            card, history = inputs.card, inputs.history
            if not {'lap_m', 'straight_m'} <= card['context'].keys():
                motion_holds['GEOMETRY_MISSING'] += 1
                continue
            try:
                scheduled = _official_programmed_distance(inputs)
            except RaceDistanceHold as error:
                motion_holds[error.stage] += 1
                continue
            except (KeyError, TypeError, ValueError, AttributeError):
                motion_holds['OFFICIAL_SOURCE_BINDING'] += 1
                continue
            candidate_options.update(programmed_distance=scheduled, include_half_lap_times=True)
        elif compare_rider_pace:
            card, history = inputs.card, inputs.history
            if not include_times:
                pair_coverage['target_geometry_held'] += 1
                continue
            try:
                previous = pace_state.state_sha256 if pace_state is not None else None
                fit = update_rider_pace(inputs, timing, previous=pace_state)
            except (KeyError, TypeError, ValueError):
                pair_coverage['prior_half_lap_linkage_held'] += 1
                continue
            pace_state = fit.state
            if pace_state.observations and pace_state.state_sha256 != previous:
                pair_coverage['rider_state_revisions_applied'] += 1
            adjustments = fit.rider_final_speed_mps
            pair_coverage.update(fit.coverage)
            if not adjustments:
                pair_coverage['no_adjusted_rider_starts_held'] += 1
                continue
            candidate_options.update(rider_final_speed_mps=adjustments, include_half_lap_times=True)
        elif compare_recent_race_load:
            card, history = inputs.card, inputs.history
            if include_completed_activity:
                from .completed_activity import completed_activity_days

                try:
                    sources = inputs.comparison_args
                    activity = completed_activity_days(sources['target'], sources['history_args']['history_records'],
                                                       history, clock(at))
                except (KeyError, TypeError, ValueError):
                    pair_coverage.update(candidate_inputs=1, completed_activity_source_held=1)
                    continue
                if not activity:
                    pair_coverage.update(candidate_inputs=1, no_recent_race_load_held=1)
                    continue
                candidate_options['completed_activity_days'] = activity
            else:
                candidate_options['omit_recent_race_load'] = True
            candidate_options['include_half_lap_times'] = include_times
        elif compare_matchup:
            if not screened_matchup:
                evidence = _matchup_evidence_or_hold(inputs, pair_coverage)
                if evidence is None:
                    continue
            card, history = inputs.card, inputs.history
            candidate_options['_matchup_evidence'] = evidence
        elif compare_acceleration_crossings:
            if 'lap_m' not in inputs.card['context']:
                pair_coverage['geometry_missing_held'] += 1
                continue
            if not include_times:
                continue
            card, history = inputs.card, inputs.history
            candidate_options.update(acceleration_aware_crossings=True, include_half_lap_times=True)
        elif not compare_ordered_mc_calibration:
            continue
        pair_coverage['candidate_inputs'] += 1
        try:
            if compare_ordered_mc_calibration:
                from .evolution import ordered_half_count_score_inputs

                candidate = ordered_half_count_score_inputs(prediction)
            else:
                try:
                    candidate = predict(card, history, seed=seed, config=config, **candidate_options)
                except ValueError as error:
                    if compare_acceleration_crossings and str(error) == 'GORICAL_HALF_LAP_CROSSING_UNAVAILABLE':
                        pair_coverage['candidate_half_lap_held'] += 1
                        continue
                    if (not compare_recent_race_load or not include_times
                            or str(error) != 'GORICAL_HALF_LAP_CROSSING_UNAVAILABLE'):
                        raise
                    pair_coverage['candidate_half_lap_held'] += 1
                    candidate_options.pop('include_half_lap_times')
                    candidate = predict(card, history, seed=seed, config=config, **candidate_options)
                expected_version = model_version
                if compare_matchup:
                    expected_version = matchup_version
                    if candidate.get('model_version') == prediction.get('model_version'):
                        pair_coverage['matchup_unchanged_held'] += 1
                        continue
                    if (candidate['model_version'] != matchup_version or candidate['schema'] != MATCHUP_SCHEMA
                            or candidate['seed'] != prediction['seed']
                            or candidate['training_sha256'] != prediction['training_sha256']
                            or candidate['input_sha256'] == prediction['input_sha256']
                            or candidate['config']['matchup_evidence_sha256'] != evidence.official_sha256):
                        raise ValueError('GORICAL_MATCHUP_CANDIDATE_LINEAGE')
                    for key in ('matchup_supported_pairs', 'matchup_supported_pair_days'):
                        pair_coverage[key] += candidate['coverage'][key]
                    if matchup_common_opponents:
                        pair_coverage['matchup_common_opponent_links'] += candidate['coverage']['matchup_common_opponent_links']
                if compare_programmed_motion:
                    expected_version = PROGRAMMED_MOTION_VERSION
                if compare_rider_pace:
                    expected_version = RIDER_PACE_VERSION
                if compare_late_line_following:
                    expected_version = LATE_LINE_FOLLOWING_VERSION
                if compare_recent_race_load:
                    expected_version = load_version
                if compare_acceleration_crossings:
                    expected_version = ACCELERATION_CROSSINGS_VERSION
                if candidate['model_version'] != expected_version:
                    raise ValueError('GORICAL_OFFICIAL_CANDIDATE_MODEL_CHANGED')
                can_compare_timing = include_times and (not compare_recent_race_load or 'half_lap_times' in candidate)
                if (compare_timing and can_compare_timing
                        and candidate['half_lap_times'].keys() != prediction['half_lap_times'].keys()):
                    raise ValueError('GORICAL_PAIRED_MOTION_TIMING_ROSTER_CHANGED')
                if compare_rider_pace or compare_late_line_following:
                    identity = ('seed', 'training_sha256', 'input_sha256') if compare_late_line_following else (
                        'seed', 'training_sha256')
                    if (any(candidate[key] != prediction[key] for key in identity)
                            or any(candidate['phases'][phase] != prediction['phases'][phase] for phase in PHASES[:4])):
                        raise ValueError('GORICAL_PAIRED_MOTION_PREFIX_CHANGED')
                    if compare_late_line_following:
                        pair_coverage['changed_post_back_races'] += any(
                            candidate['phases'][phase] != prediction['phases'][phase] for phase in PHASES[4:])
                    pair_coverage['through_final_back_invariance_verified'] += 1
                if compare_rider_pace:
                    offset_sha = digest({str(car): delta for car, delta in adjustments.items()})
                    if (candidate['config'].get('rider_final_speed_mps_sha256') != offset_sha
                            or candidate['input_sha256'] == prediction['input_sha256']):
                        raise ValueError('GORICAL_RIDER_PACE_STATE_NOT_CONSUMED')
                    pace_bindings.append(dict(
                        race_id=race_id, input_at=at, previous_state_sha256=previous,
                        state_sha256=pace_state.state_sha256, fit_training_sha256=fit.training_sha256,
                        fit_input_sha256=fit.input_sha256, offsets_sha256=offset_sha,
                        simulation_input_sha256=candidate['input_sha256'],
                    ))
                    pair_coverage['rider_state_predictions_verified'] += 1
                if compare_recent_race_load:
                    same_input = candidate['input_sha256'] == prediction['input_sha256']
                    expected_same_input = not include_completed_activity
                    if (any(candidate[key] != prediction[key] for key in ('seed', 'training_sha256'))
                            or same_input != expected_same_input):
                        raise ValueError('GORICAL_RECENT_RACE_LOAD_INPUT_CHANGED')
                    loaded = candidate['coverage']['riders_with_recent_race_load']
                    if type(loaded) is not int or not 0 <= loaded <= 9:
                        raise ValueError('GORICAL_RECENT_RACE_LOAD_COVERAGE')
                    if include_completed_activity:
                        exposures = sum(map(len, activity.values()))
                        reported = (loaded, candidate['coverage']['additional_verified_completions'])
                        if reported != (len(activity), exposures):
                            raise ValueError('GORICAL_COMPLETED_ACTIVITY_COVERAGE')
                        completed_activity_exposures[race_id] = exposures
                    if not loaded:
                        pair_coverage['no_recent_race_load_held'] += 1
                        continue
                    recent_load_starts[race_id] = loaded
                if compare_acceleration_crossings:
                    if any(candidate[key] != prediction[key] for key in ('seed', 'training_sha256', 'input_sha256')):
                        raise ValueError('GORICAL_ACCELERATION_CROSSINGS_INPUT_CHANGED')
                    check_half_lap_times(candidate['half_lap_times'], prediction['half_lap_times'].keys())
                    used, eligible = (candidate['coverage'][key] for key in (
                        'acceleration_aware_rider_steps', 'acceleration_eligible_rider_steps'))
                    if type(used) is not int or type(eligible) is not int or not 0 <= used <= eligible:
                        raise ValueError('GORICAL_ACCELERATION_CROSSINGS_COVERAGE')
                    acceleration_steps[race_id] = (used, eligible)
            if compare_profile_finish_form:
                used = candidate['coverage']['profile_finish_exposures']
                if not used:
                    pair_coverage['profile_races_without_novel_finishes'] += 1
                    continue
                pair_coverage['profile_used_finish_exposures'] += used
                pair_coverage['profile_rider_starts'] += candidate['coverage']['profile_finish_riders']
        except (KeyError, TypeError, ValueError, ArithmeticError):
            pair_coverage['candidate_forecast_held'] += 1
            continue
        candidates[race_id] = candidate
        pair_coverage['candidate_forecasts'] += 1
    measured, matched = defaultdict(list), defaultdict(list)
    time_pairs = []
    if timing is None and timing_coverage['simulated_races']:
        timing = reader.with_half_lap(store)
    scored_at = datetime.now(timezone.utc)
    for race_id, prediction in cases.items():
        if screened_matchup and race_id not in candidates:
            continue
        meta = store.index['originals'][race_id]
        versions = store.index['results'].get(race_id, [])
        simulated_times = prediction.get('half_lap_times') if timing is not None else None
        try:
            row = reader._latest(store, meta, versions, scored_at)
            truth = official_history_record(row, scored_at.isoformat()) if row else None
        except (_HistoryHold, KeyError, ValueError):
            truth = None
        if truth is None:
            if compare_line_joint:
                joint_counts['official_result_held'] += 1
            coverage['normal_official_result_unavailable'] += 1
            if simulated_times:
                timing_coverage['official_result_unavailable'] += 1
            if race_id in candidates:
                pair_coverage['candidate_official_result_held'] += 1
            continue
        if compare_line_joint:
            card = joint_cards[race_id]
            try:
                if (row['race_id'] != race_id or clock(row['cutoff_at']) != clock(meta['cutoff_at'])
                        or row['source_original_evidence_sha256'] != checked_sha(meta['evidence_sha256'])
                        or truth['entrants'] != card['entrants']):
                    raise ValueError('GORICAL_LINE_JOINT_RESULT_BINDING')
                checked_sha(row['result_revision_evidence_sha256'])
                paired = _line_joint_scores(prediction['same_line_back_to_winner'], card['lines'], truth)
            except (KeyError, TypeError, ValueError):
                joint_counts['official_back_or_field_held'] += 1
                continue
            joint_counts['paired_races'] += 1
            for arm, score in paired.items():
                joint_scores[arm].append(score)
        current = _scores(prediction, truth['finish'], truth['back_leader'])
        for outcome, score in current.items():
            measured[outcome].append(score)
        timed = pairs = None
        if simulated_times:
            try:
                timed = timing._latest(store, meta, versions, scored_at)
                pairs = _match_half_lap_times(simulated_times, row, timed)
            except (_HistoryHold, KeyError, ValueError):
                pairs = None
            if pairs is None:
                timing_coverage['timing_revision_held'] += 1
            else:
                timing_coverage['matched_races'] += bool(pairs)
                timing_coverage['missing_official_rider_times'] += len(simulated_times) - len(pairs)
                time_pairs.extend(pairs)
        if race_id in candidates:
            if compare_acceleration_crossings:
                candidate_pairs = (_match_half_lap_times(candidates[race_id]['half_lap_times'], row, timed)
                                   if pairs else None)
                if not candidate_pairs or len(candidate_pairs) != len(pairs):
                    pair_coverage['matched_time_held'] += 1
                    continue
            try:
                candidate_scores = _scores(candidates[race_id], truth['finish'], truth['back_leader'])
                if set(candidate_scores) != set(current):
                    raise ValueError('GORICAL_OFFICIAL_CANDIDATE_SCORES_CHANGED')
            except (KeyError, TypeError, ValueError, ArithmeticError):
                pair_coverage['candidate_scoring_held'] += 1
                continue
            for outcome, score in current.items():
                matched[outcome].append((score, candidate_scores[outcome]))
            pair_coverage['paired_official_results'] += 1
            if ordered_zero_counts is not None:
                ticket = '-'.join(map(str, truth['finish'][:3]))
                ordered_zero_counts['current'] += prediction['trifecta'][ticket] == 0
                ordered_zero_counts['candidate'] += candidates[race_id]['trifecta'][ticket] == 0
            if compare_historical_geometry:
                pair_coverage['paired_target_rider_starts_with_prior_geometry'] += geometry_support[race_id]
            if compare_recent_race_load:
                pair_coverage['paired_rider_starts_with_recent_race_load'] += recent_load_starts[race_id]
                if include_completed_activity:
                    pair_coverage['paired_additional_verified_completions'] += completed_activity_exposures[race_id]
            if compare_acceleration_crossings:
                used, eligible = acceleration_steps[race_id]
                pair_coverage['acceleration_aware_rider_steps'] += used
                pair_coverage['acceleration_eligible_rider_steps'] += eligible
                pair_coverage['races_with_acceleration_aware_crossings'] += bool(used)
                pair_coverage['timed_races'] += 1
                paired_timing['current'].extend(pairs)
                paired_timing['candidate'].extend(candidate_pairs)
            elif compare_timing:
                candidate_times = candidates[race_id].get('half_lap_times')
                if pairs and candidate_times is not None:
                    candidate_pairs = _match_half_lap_times(candidate_times, row, timed)
                    if candidate_pairs and len(candidate_pairs) == len(pairs):
                        paired_timing['current'].extend(pairs)
                        paired_timing['candidate'].extend(candidate_pairs)
                        pair_coverage['timed_races'] += 1
                        continue
                pair_coverage['matched_time_held'] += 1
    report = dict(
        schema='GORICAL_OFFICIAL_REPLAY_V1', scope=OFFICIAL_REPLAY, day=day, archive_commit=store.head,
        model_version=model_version, saved_input_candidates=len(ids), attempted=min(count, len(ids)),
        replayed_inputs=len(cases), genuine_gorical_pre_cutoff_originals=0, coverage=dict(coverage),
        scores={key: _summarize(values) for key, values in measured.items()},
        elapsed_seconds=round(perf_counter() - started, 3),
    )
    if compare_line_joint:
        report['line_joint_comparison'] = dict(
            endpoint='SAME_PUBLISHED_LINE_AT_OFFICIAL_FINAL_BACK_AND_WINNER_V1',
            coverage=dict(joint_counts), scores={arm: _summarize(rows) for arm, rows in joint_scores.items()},
        )
    if compare_cutoff_time_band:
        report['cutoff_time_band_comparison'] = dict(
            _single_day_comparison(pair_coverage, matched), feature='time_band',
            feature_rule='AUTHENTICATED_ORIGINAL_CUTOFF_JST_V1',
            bins={name: dict(start_jst=f'{start:02}:00', end_jst_exclusive=f'{end:02}:00')
                  for name, start, end in _CUTOFF_BANDS},
            candidate_input_races_by_band=dict(sorted(target_bands.items())),
        )
    if compare_line_role_form:
        report['line_role_form_comparison'] = dict(
            _single_day_comparison(pair_coverage, matched), feature='line_role_form',
            feature_rule='OFFICIAL_PRIOR_ROLE_TOP3_RESIDUAL_SHRUNK_V1',
            prior_starts=_ROLE_PRIOR_STARTS, absolute_form_bound=_ROLE_FORM_BOUND,
        )
    if compare_meeting_day_form:
        report['meeting_day_form_comparison'] = dict(
            _single_day_comparison(pair_coverage, matched), feature='meeting_day',
            feature_rule='OFFICIAL_SCHEDULED_MEETING_DAY_T15_V1',
            target_input_races_by_meeting_day=dict(sorted(target_meeting_days.items())),
            provenance_holds=dict(sorted(meeting_day_holds.items())),
        )
    if compare_round_stage_form:
        report['round_stage_form_comparison'] = dict(
            _single_day_comparison(pair_coverage, matched), feature='historical_official_round_stage',
            feature_rule='OFFICIAL_PRIOR_ROUND_STAGE_OWN_T15_V1',
            history_lookback_days=round_history_lookback_days or LOOKBACK_DAYS,
            target_input_races_by_round_stage=dict(sorted(target_round_stages.items())),
        )
    if compare_profile_finish_form:
        from research.chatgpt_dt_r1.official_personal_history import POLICY

        report['profile_finish_form_comparison'] = dict(
            _single_day_comparison(pair_coverage, matched), feature='official_individual_finishes',
            feature_rule='GORICAL_PROFILE_FINISH_FORM_V1', profile_source_policy=POLICY,
            profile_source_states=dict(sorted(profile_source_states.items())),
        )
    if compare_historical_geometry:
        report['historical_geometry_comparison'] = dict(
            _single_day_comparison(pair_coverage, matched), feature='historical_venue_geometry',
            feature_rule='OFFICIAL_PRIOR_VENUE_GEOMETRY_OWN_T15_V1',
            historical_context_fields=list(_HISTORICAL_GEOMETRY),
        )
    if ordered_zero_counts is not None:
        report['ordered_mc_calibration_comparison'] = dict(
            _single_day_comparison(pair_coverage, matched), feature='ordered_mc_calibration',
            feature_rule='HALF_COUNT_PER_LEGAL_ORDERED_TRIFECTA_V1',
            true_trifecta_zero_counts_before_scoring_floor=ordered_zero_counts,
            outcome_totals=_paired_outcome_totals(matched),
        )
    if compare_matchup:
        report['matchup_comparison'] = dict(
            _single_day_comparison(pair_coverage, matched),
            feature='official_common_opponent_matchup' if matchup_common_opponents else 'official_same_field_matchup',
            model_version=matchup_version, outcome_totals=_paired_outcome_totals(matched),
            operational_model_changed=False,
            **({'cohort': matchup_cohort} if screened_matchup else {}),
            **({'history_lookback_days': matchup_history_lookback_days}
               if matchup_history_lookback_days is not None else {}),
        )
    if compare_line_formation_sensitivity:
        report['line_formation_sensitivity_comparison'] = dict(
            _single_day_comparison(pair_coverage, matched), feature='published_line_formation',
            feature_rule='OFFICIAL_T15_PUBLISHED_LINES_VS_UNKNOWN_SINGLETONS_V1',
            interpretation='RETROSPECTIVE_MODEL_INPUT_SENSITIVITY',
            outcome_totals=_paired_outcome_totals(matched),
        )
    if compare_historical_back_tactics:
        report['historical_back_tactics_comparison'] = dict(
            _single_day_comparison(pair_coverage, matched), feature='historical_official_final_back_leader',
            feature_rule='ABLATE_ONLY_ADMITTED_OFFICIAL_HISTORICAL_FINAL_BACK_MARKS_V1',
            interpretation='RETROSPECTIVE_MODEL_INPUT_SENSITIVITY',
            other_historical_phase_evidence_preserved=True,
            outcome_totals=_paired_outcome_totals(matched),
        )
    if compare_timing:
        from .pace_calibration import _timing_totals

        timing_comparison = dict(
            _single_day_comparison(pair_coverage, matched),
            outcome_totals=_paired_outcome_totals(matched),
            timings={arm: _timing_totals(pairs) for arm, pairs in paired_timing.items()},
        )
        if compare_programmed_motion:
            report['programmed_motion_comparison'] = dict(
                timing_comparison, model_version=PROGRAMMED_MOTION_VERSION,
                feature_rule='OFFICIAL_PROGRAMMED_DISTANCE_ROLLING_RACE_V1', source_holds=dict(motion_holds),
            )
        if compare_rider_pace:
            report['rider_pace_comparison'] = dict(
                timing_comparison, model_version=RIDER_PACE_VERSION, feature_rule=RIDER_PACE_RULE,
                prior_coverage_unit='PER_TARGET_RACE_EXPOSURES', state_use_bindings=pace_bindings,
            )
        if compare_late_line_following:
            report['late_line_following_comparison'] = dict(
                timing_comparison, model_version=LATE_LINE_FOLLOWING_VERSION,
                feature_rule=LATE_LINE_FOLLOWING_RULE,
            )
        if compare_recent_race_load:
            report['recent_race_load_comparison'] = dict(
                timing_comparison, model_version=load_version,
                feature_rule=(COMPLETED_ACTIVITY_RULE if include_completed_activity
                              else 'OMIT_INITIAL_RESERVE_PENALTY_FOR_RECENT_OFFICIAL_STARTS_V1'),
            )
        if compare_acceleration_crossings:
            report['acceleration_crossings_comparison'] = dict(
                timing_comparison, model_version=ACCELERATION_CROSSINGS_VERSION,
                feature_rule=ACCELERATION_CROSSINGS_RULE,
            )
    if verify_half_lap_time:
        report['official_half_lap_verification'] = _half_lap_report(timing_coverage, time_pairs)
    if line_coverage is not None:
        report['line_evidence'] = dict(scope='AUTHENTICATED_PUBLISHED_LINEUP_T15_STRICT_PRIOR_RESULTS',
                                       **line_coverage)
    return report


ABILITY_HISTORY_DAYS = ('2026-11-29', '2026-11-30', '2026-12-01', '2026-12-02')
ABILITY_HISTORY_ARCHIVE = '20a960e6acdfefadd8d48fc7046201db887cdc7e'
ABILITY_HISTORY_PUBLIC_SCHEMA = 'GORICAL_OFFICIAL_ABILITY_HISTORY_PUBLIC_V1'
_ABILITY_HISTORY_COUNTS = (
    'attempted', 'source_or_history_held', 'recent_history_binding_held', 'forecasts_paired',
    'forecasts_with_added_history', 'added_race_references', 'added_target_rider_starts',
    'strict_result_held', 'strict_matches', 'strict_matches_with_added_history',
    'matched_added_target_rider_starts',
)


def _ability_history_support(short, long, entrants, at):
    """Keep every identical recent row and admit only earlier, dated additions."""
    date = at.astimezone(JST).date()
    recent, older = [], []
    seen = set()
    for row in long:
        day = checked_day(row['activity_day'])
        lag = (date - day).days
        identity = row['race_id']
        if (not 1 <= lag <= 14 or not identity.startswith(day.strftime('%Y%m%d'))
                or identity in seen or clock(row['available_at']) >= at):
            raise ValueError('GORICAL_ABILITY_HISTORY_WINDOW')
        seen.add(identity)
        (recent if lag <= 7 else older).append(row)
    if recent != short:
        raise ValueError('GORICAL_ABILITY_HISTORY_RECENT_CHANGED')
    rider_ids = {rider['rider_id'] for rider in entrants}
    exposure = [rider_ids & {rider['rider_id'] for rider in row['entrants']} for row in older]
    if any(not ids for ids in exposure):
        raise ValueError('GORICAL_ABILITY_HISTORY_NO_TARGET_RIDER')
    return len(older), sum(map(len, exposure)), len(set().union(*exposure))


def _ability_history_forecasts(inputs, expanded, forecast, config):
    from .model import MODEL_VERSION, _admit_history, _card, _history_digest, _sha

    race = inputs.card
    card, at = _card(race)
    support = _ability_history_support(inputs.history, expanded, race['entrants'], at)
    seed = seed_for(card['race_id'])
    short = forecast(race, inputs.history, seed=seed, config=config)
    long = forecast(race, expanded, seed=seed, config=config) if support[0] else short
    for history, arm in ((inputs.history, short), (expanded, long)):
        admitted, _ = _admit_history(history, card['race_id'], at)
        training_sha = _history_digest(admitted)
        if (len(admitted) != len(history) or arm['model_version'] != MODEL_VERSION or arm['seed'] != seed
                or arm['config'] != config.forecast_config() or arm['simulation']['trials'] != config.trials
                or clock(arm['inputs_as_of']) != at or clock(arm['cutoff_at']) != clock(card['cutoff_at'])
                or arm['training_sha256'] != training_sha
                or arm['input_sha256'] != _sha(dict(card=card, history_sha256=training_sha))):
            raise ValueError('GORICAL_ABILITY_HISTORY_FORECAST_BINDING')
    return short, long, support


def _ability_history_decision(public, metrics, config):
    from .evolution import choose_research_candidate

    short, long = (metrics['scores'][arm] or {'trifecta': {'races': 0}}
                   for arm in ('current_7d', 'candidate_14d'))
    candidate = 'official_ability_history_14d'
    support = public['counts']['matched_added_target_rider_starts']
    return choose_research_candidate(dict(
        scores={'dynamic': short, candidate: long},
        period=dict(scored_days=public['paired_jst_days'] if support else 0),
        candidate_minus_dynamic_log_loss_ci95={
            candidate: metrics['candidate_minus_current_log_loss_ci95'] or {'trifecta': None}},
        simulation=dict(profiles={candidate: dict(config.forecast_config(), history_lookback_days=14)}),
    ), prioritize_hit1=True)


def run_ability_history_replay(repo, day, *, index_commit, private_pem):
    """Evaluate the preregistered pre-Dec-3 cohorts without changing the everyday model."""
    from race_ai import keirin_official_nationwide_records as records
    from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
    from research.chatgpt_dt_r1.official_history import (
        EXTENDED_RESEARCH_LOOKBACK_DAYS, ArchiveHistoryCache, OfficialHistory, _HistoryHold,
    )
    from research.chatgpt_dt_r1.venues import VenueStore

    from .model import MODEL_VERSION, SimulationConfig, predict

    if (day != ABILITY_HISTORY_DAYS[0] or index_commit != ABILITY_HISTORY_ARCHIVE or not private_pem
            or datetime.now(timezone.utc).astimezone(JST).date() <= checked_day(ABILITY_HISTORY_DAYS[-1])):
        raise ValueError('GORICAL_ABILITY_HISTORY_REQUIRES_REGISTERED_REPLAY')
    repo = Path(repo).resolve()
    client, cache, venues = GitHubEvidenceClient(), {}, VenueStore.load()
    config = SimulationConfig()
    shared = ArchiveHistoryCache(repo, private_pem)
    daily, pairs, evidence = {}, {}, {}
    for date in ABILITY_HISTORY_DAYS:
        store = records.RecordStore(repo, date, index_commit=index_commit, reuse_owner_key=True)
        if store.head != index_commit:
            raise ValueError('GORICAL_ABILITY_HISTORY_ARCHIVE')
        reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True,
                                 shared_replays=shared)
        selected = sorted(store.index['originals'])[:96]
        records.prefetch_original_sources(store, selected)
        counts = daily[date] = Counter(dict.fromkeys(_ABILITY_HISTORY_COUNTS, 0))
        counts['attempted'] = len(selected)
        cases = {}
        for race_id in selected:
            meta = store.index['originals'][race_id]
            at = (clock(meta['cutoff_at']) - T15).isoformat()
            try:
                inputs = _source_bundle(store, race_id, private_pem=private_pem, client=client, cache=cache,
                                        reader=reader, venues=venues, at=at)
                target = inputs.comparison_args['target']
                raw, expanded, _, longer_proof = _verified_history_for_target(
                    reader, target, at, EXTENDED_RESEARCH_LOOKBACK_DAYS)
            except (KeyError, TypeError, ValueError, OSError):
                counts['source_or_history_held'] += 1
                continue
            try:
                recent = inputs.comparison_args['history_args']['history_records']
                recent_days = (checked_day(date) - timedelta(days=7)).isoformat()
                if ([row for row in raw if row['day'] >= recent_days] != recent
                        or inputs.card['race_id'] != race_id or clock(inputs.card['inputs_as_of']) != clock(at)
                        or clock(inputs.card['cutoff_at']) != clock(meta['cutoff_at'])):
                    raise ValueError('GORICAL_ABILITY_HISTORY_RECENT_SOURCE_CHANGED')
                short, long, support = _ability_history_forecasts(inputs, expanded, predict, config)
            except (KeyError, TypeError, ValueError):
                counts['recent_history_binding_held'] += 1
                continue
            older_races, older_starts, _ = support
            counts.update(forecasts_paired=1, forecasts_with_added_history=int(older_starts > 0),
                          added_race_references=older_races, added_target_rider_starts=older_starts)
            cases[race_id] = (short, long, older_starts, inputs.card['entrants'],
                              inputs.comparison_proof['history_snapshot_sha256'],
                              longer_proof['history_snapshot_sha256'])

        day_pairs = pairs[date] = defaultdict(list)
        bindings = []
        scored_at = datetime.now(timezone.utc)
        for race_id, (short, long, older_starts, entrants, short_history_sha, long_history_sha) in cases.items():
            meta, versions = store.index['originals'][race_id], store.index['results'].get(race_id, ())
            try:
                row = reader._latest(store, meta, versions, scored_at)
                truth = official_history_record(row, scored_at.isoformat()) if row else None
                roster = {(rider['number'], rider['rider_id']) for rider in entrants}
                if (not truth or {(rider['number'], rider['rider_id']) for rider in truth['entrants']} != roster
                        or truth['race_id'] != race_id
                        or clock(row['cutoff_at']) != clock(meta['cutoff_at'])
                        or row['source_original_evidence_sha256'] != meta['evidence_sha256']):
                    raise ValueError('GORICAL_ABILITY_HISTORY_RESULT_BINDING')
                revision = checked_sha(row['result_revision_evidence_sha256'])
                outcomes = (truth['finish'], truth['back_leader'])
                base, alternative = _scores(short, *outcomes), _scores(long, *outcomes)
            except (_HistoryHold, KeyError, TypeError, ValueError):
                counts['strict_result_held'] += 1
                continue
            counts.update(strict_matches=1, strict_matches_with_added_history=int(older_starts > 0),
                          matched_added_target_rider_starts=older_starts)
            for market in base:
                day_pairs[market].append((base[market], alternative[market]))
            bindings.append(dict(result_revision_sha256=revision, source_sha256=meta['evidence_sha256'],
                                 short_history_sha256=short_history_sha, long_history_sha256=long_history_sha,
                                 short_input_sha256=short['input_sha256'], long_input_sha256=long['input_sha256'],
                                 seed=short['seed']))
        evidence[date] = digest(bindings)

    total = sum(daily.values(), Counter())
    supported_days = sum(count['strict_matches_with_added_history'] > 0 for count in daily.values())
    public = dict(schema=ABILITY_HISTORY_PUBLIC_SCHEMA, scope=OFFICIAL_REPLAY,
                  days=list(ABILITY_HISTORY_DAYS), archive_commit=index_commit, model_version=MODEL_VERSION,
                  history_windows=[7, 14], trials_per_arm=config.trials, primary_metric='TRIFECTA_HIT_AT_1',
                  per_day={d: dict(c) for d, c in daily.items()},
                  counts={key: total[key] for key in _ABILITY_HISTORY_COUNTS},
                  paired_jst_days=sum(count['strict_matches'] > 0 for count in daily.values()),
                  supported_paired_jst_days=supported_days, independent_future_races=0, operational_model_changed=False)
    # Keep every day's pairs together for the uncertainty estimate. Pool races
    # before computing ECE rather than averaging per-day calibration errors.
    markets = sorted({market for day_pairs in pairs.values() for market in day_pairs})
    pooled = {market: [pair for day_pairs in pairs.values() for pair in day_pairs.get(market, ())]
              for market in markets}
    primary = {date: [(new['hit1'], old['hit1']) for old, new in day_pairs.get('trifecta', ())]
               for date, day_pairs in pairs.items()}
    metrics = dict(
        report=public, paired_input_result_sha256=evidence,
        candidate_minus_current_trifecta_hit1=sum(new - old for day in primary.values() for new, old in day),
        candidate_minus_current_trifecta_hit1_rate_ci95=paired_day_interval(primary),
        scores={arm: {market: _summarize([pair[index] for pair in market_pairs])
                      for market, market_pairs in pooled.items()}
                for index, arm in enumerate(('current_7d', 'candidate_14d'))},
        candidate_minus_current_log_loss_ci95={
            market: paired_day_interval({date: [(new['log_loss'], old['log_loss'])
                                                for old, new in day_pairs.get(market, ())]
                                         for date, day_pairs in pairs.items()}) for market in markets
        },
    )
    decision = _ability_history_decision(public, metrics, config)
    verdict = decision['decisions']['official_ability_history_14d']
    public.update(state=verdict['state'], reasons=verdict['reasons'], candidate_parameter_sha256=verdict['parameter_sha256'])
    metrics['candidate_screening'] = decision
    return public, metrics
