"""Verify official result use in already preserved, pre-cutoff GORICAL forecasts."""

from collections import Counter
from pathlib import Path, PurePosixPath

from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_nationwide_cipher_history import GitCipherArchiveError, _cmd
from race_ai.keirin_official_nationwide_records import RecordStore
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from .freeze import ADAPTIVE_P1_CONFIG, _ADAPTIVE_MODEL_SUFFIX, _check_card, _git_pin, _slot, _utc
from .model import MODEL_VERSION, SimulationConfig, _admit_history, _card, _history_digest, _rider_state, _sha
from .official import _source_bundle, official_model_history_record
from .replay import JST
from .settlement import _verified_payload
from .shadow_archive import _origin_paths, verify_day_records


PUBLIC_SCHEMA = 'GORICAL_RETAINED_RIDER_STATE_AUDIT_V1'
AUDIT_LIMIT = 6
_STATE_FIELDS = ('baseline', 'form')
_ERRORS = (GitCipherArchiveError, KeyError, OSError, TypeError, ValueError)


def _previous_revision(row, reader, input_at):
    if clock(row['result_at']) >= input_at:
        return None
    race_id = row['race_id']
    store = reader._store(row['day'])
    visible = [version for version in store.index['results'].get(race_id, ())
               if clock(version['observed_at']) < input_at]
    if len(visible) < 2:
        return None
    latest, predecessor = visible[-1], visible[-2]
    if (latest['evidence_sha256'] != checked_sha(row['result_revision_evidence_sha256']) or
            clock(latest['observed_at']) != clock(row['result_at'])):
        raise ValueError('GORICAL_RIDER_STATE_REVISION_BINDING')
    earlier_at = clock(predecessor['observed_at'])
    earlier = reader._latest(store, store.index['originals'][race_id], visible[:-1], earlier_at)
    if (earlier is None or earlier['race_id'] != race_id or clock(earlier['result_at']) != earlier_at or
            checked_sha(earlier['result_revision_evidence_sha256']) != predecessor['evidence_sha256']):
        raise ValueError('GORICAL_RIDER_STATE_REVISION_READBACK')
    return earlier


def _revision_checks(source, reader, card, model_at, config, states, state_sha):
    current_inputs = {row['race_id']: row for row in source.history}
    input_clock = model_at.isoformat()
    checks, held = [], 0
    for current in source.comparison_args['history_args']['history_records']:
        try:
            previous = _previous_revision(current, reader, model_at)
            if previous is None:
                continue
            old_input = official_model_history_record(previous, input_clock)
            new_input = official_model_history_record(current, input_clock)
            race_id = current['race_id']
            if new_input != current_inputs.get(race_id):
                raise ValueError('GORICAL_RIDER_STATE_REVISION_INPUT')
            # Use the same target and result availability clocks so delivery
            # ordering alone cannot change the order of floating-point sums.
            alternate_history = [row for rid, row in current_inputs.items() if rid != race_id]
            if old_input is not None:
                alternate_history.append(dict(old_input, available_at=clock(current['result_at']).isoformat()))
            alternate, _ = _admit_history(alternate_history, card['race_id'], model_at)
            previous_states = _rider_state(card, alternate, model_at, config)
            old_facts = {key: item for key, item in old_input.items() if key != 'available_at'} if old_input else None
            new_facts = {key: item for key, item in new_input.items() if key != 'available_at'} if new_input else None
            checks.append(dict(previous_revision_sha256=previous['result_revision_evidence_sha256'],
                               forecast_revision_sha256=current['result_revision_evidence_sha256'],
                               previous_result_available_at=previous['result_at'],
                               forecast_result_available_at=current['result_at'],
                               previous_revision_admitted=old_input is not None,
                               forecast_revision_admitted=new_input is not None,
                               model_facts_changed=old_facts != new_facts,
                               with_previous_revision_state_sha256=_sha(
                                   {str(car): value for car, value in previous_states.items()}),
                               with_forecast_revision_state_sha256=state_sha,
                               riders_changed=sum(value != previous_states[car] for car, value in states.items())))
        except _ERRORS:
            held += 1
    return checks, held


def _selected_history_row(source, reader, card, admitted, at, revision_sha):
    if reader is None:
        return None
    rows = source.comparison_args['history_args']['history_records']
    selected = [row for row in rows if row.get('result_revision_evidence_sha256') == revision_sha]
    if len(selected) != 1:
        return None
    row = selected[0]
    race_id, observed = row['race_id'], clock(row['result_at'])
    projection = official_model_history_record(row, at.isoformat())
    if observed >= at or projection is None:
        return None
    store = reader._store(row['day'])
    original = store.index['originals'].get(race_id)
    versions = store.index['results'].get(race_id, ())
    visible = [version for version in versions if clock(version['observed_at']) <= at]
    clocks = [clock(version['observed_at']) for version in visible]
    if (not original or original['race_id'] != race_id
            or original['evidence_sha256'] != checked_sha(row['source_original_evidence_sha256'])
            or not visible or any(earlier >= later for earlier, later in zip(clocks, clocks[1:]))
            or visible[-1]['race_id'] != race_id or visible[-1]['evidence_sha256'] != revision_sha
            or clocks[-1] != observed or sum(version['evidence_sha256'] == revision_sha for version in versions) != 1):
        return None

    projected, _ = _admit_history([projection], card['race_id'], at)
    if len(projected) != 1:
        return None
    positions = [position for position, item in enumerate(admitted) if item == projected[0]]
    if len(positions) != 1:
        return None
    position = positions[0]
    past_riders = {rider['rider_id'] for rider in admitted[position][3].values()}
    shared_cars = {car for car, rider in card['cars'].items() if rider['rider_id'] in past_riders}
    return (row, observed, position, shared_cars) if shared_cars else None


def _state_effect(payload, source, *, reader=None, result_revision_sha256=None):
    """Verify frozen state, then isolate the requested or most recent admitted result."""
    race_id = payload['race_id']
    at = clock(payload['input_at'])
    cutoff = clock(payload['cutoff_at'])
    _check_card(source.card, source.history, race_id, payload['day_jst'], at, cutoff)
    args = source.comparison_args
    if digest(args['original_meta']) != payload['source_record_sha256']:
        raise ValueError('GORICAL_RIDER_STATE_SOURCE_REVISION')

    forecast = payload['forecast']
    versions = {
        MODEL_VERSION: SimulationConfig(),
        MODEL_VERSION + _ADAPTIVE_MODEL_SUFFIX: ADAPTIVE_P1_CONFIG,
    }
    config = versions.get(forecast['model_version'])
    if config is None or forecast['config'] != config.forecast_config():
        raise ValueError('GORICAL_RIDER_STATE_MODEL')
    card, model_at = _card(source.card)
    admitted, _ = _admit_history(source.history, race_id, model_at)
    training_sha = _history_digest(admitted)
    if (training_sha != forecast['training_sha256'] or
            _sha(dict(card=card, history_sha256=training_sha)) != forecast['input_sha256']):
        raise ValueError('GORICAL_RIDER_STATE_TRAINING_INPUT')

    states = _rider_state(card, admitted, model_at, config)
    state_sha = _sha({str(car): value for car, value in states.items()})
    if state_sha != _sha(forecast['rider_state']):
        raise ValueError('GORICAL_RIDER_STATE_FROZEN_STATE')
    proof = dict(training_races=len(admitted), with_result_state_sha256=state_sha,
                 riders_with_history=sum(bool(state['observations']) for state in states.values()),
                 changed_ability_riders=0)
    if result_revision_sha256 is not None:
        selected = _selected_history_row(source, reader, card, admitted, model_at, result_revision_sha256)
        proof['selected_revision'] = None
        if selected is None:
            return proof
        row, observed, position, shared_cars = selected
        without = _rider_state(card, admitted[:position] + admitted[position + 1:], model_at, config)
        proof['changed_ability_riders'] = sum(
            any(states[car][field] != without[car][field] for field in _STATE_FIELDS) for car in shared_cars)
        proof['selected_revision'] = dict(
            result_revision_sha256=result_revision_sha256, result_available_at=observed.isoformat(),
            official_result_race_id=row['race_id'], official_original_sha256=row['source_original_evidence_sha256'],
            shared_riders=len(shared_cars),
            without_result_state_sha256=_sha({str(car): value for car, value in without.items()}))
        return proof
    if admitted:
        latest_available, latest_race = admitted[-1][:2]
        matches = [row for row in args['history_args']['history_records'] if row['race_id'] == latest_race]
        if len(matches) != 1 or clock(matches[0]['result_at']) != latest_available:
            raise ValueError('GORICAL_RIDER_STATE_OFFICIAL_REVISION')
        without = _rider_state(card, admitted[:-1], model_at, config)
        changed = sum(any(state[field] != without[car][field] for field in _STATE_FIELDS)
                      for car, state in states.items())
        proof.update(latest_result_available_at=latest_available.isoformat(),
                     official_revision_sha256=checked_sha(matches[0]['result_revision_evidence_sha256']),
                     without_result_state_sha256=_sha({str(car): value for car, value in without.items()}),
                     changed_ability_riders=changed)
    if reader is not None:
        proof['revision_checks'], proof['revision_checks_held'] = _revision_checks(
            source, reader, card, model_at, config, states, state_sha)
    return proof


def _retained_slots(repo, index, day):
    return {PurePosixPath(path).name.removesuffix('.origin.json') for path in _origin_paths(repo, index, day)}


def _earliest_retained(repo, index, day, originals, *, limit=AUDIT_LIMIT):
    retained = _retained_slots(repo, index, day)
    ordered = sorted(originals, key=lambda race: (clock(originals[race]['cutoff_at']), race))
    return tuple(slot for race in ordered if (slot := _slot(day, race)) in retained)[:limit]


def audit_rider_states(repo, day, index, private_pem, *, at, limit=AUDIT_LIMIT, slots=None,
                       result_revision_sha256=None):
    """Read a bounded cohort of genuine origins and verify their effective rider state.

    Explicit slots must all belong to this day's independently verified originals.
    An exact result revision requires explicit slots and must have been admitted
    to the frozen inputs. Without a selection, inspect the earliest cohort.
    """
    repo, index, at = Path(repo), _git_pin(index), _utc(at)
    if (not private_pem or checked_day(day) > at.astimezone(JST).date()
            or type(limit) is not int or not 1 <= limit <= AUDIT_LIMIT):
        raise ValueError('GORICAL_RIDER_STATE_AUDIT_SCOPE')
    explicit_scope = slots is not None
    selected_revision = result_revision_sha256 is not None
    if selected_revision:
        if not explicit_scope:
            raise ValueError('GORICAL_RIDER_STATE_AUDIT_SELECTED_REVISION')
        result_revision_sha256 = checked_sha(result_revision_sha256, 'GORICAL_RIDER_STATE_AUDIT_SELECTED_REVISION')
    if explicit_scope:
        if type(slots) not in (tuple, list) or not 1 <= len(slots) <= limit:
            raise ValueError('GORICAL_RIDER_STATE_AUDIT_SLOTS')
        slots = tuple(checked_sha(slot, 'GORICAL_RIDER_STATE_AUDIT_SLOTS') for slot in slots)
        if len(set(slots)) != len(slots):
            raise ValueError('GORICAL_RIDER_STATE_AUDIT_SLOTS')
    target_day = RecordStore(repo, day, index_commit=index, reuse_owner_key=True)
    if target_day.head != index:
        raise ValueError('GORICAL_RIDER_STATE_ARCHIVE')
    originals = target_day.index['originals']
    if explicit_scope:
        official_slots = {_slot(day, race) for race in originals}
        if not set(slots) <= official_slots & _retained_slots(repo, index, day):
            raise ValueError('GORICAL_RIDER_STATE_AUDIT_SLOT_NOT_RETAINED')
    else:
        slots = _earliest_retained(repo, index, day, originals, limit=limit)
    counts = Counter(target_slots=len(slots))
    if selected_revision:
        counts.update(selected_revision_admitted=0, selected_revision_effect_forecasts=0,
                      selected_revision_ability_riders_changed=0)
    elif explicit_scope:
        counts['material_result_revision_pairs_changing_states'] = 0
    holds = Counter()
    records, readers = [], {}
    client, packet_cache, venues = GitHubEvidenceClient(), {}, VenueStore.load()
    origin_holds = Counter()
    for row, raw, origin in verify_day_records(repo, index, day, slots=slots, holds=origin_holds):
        try:
            if clock(origin['latest_server_evidence_at']) >= at:
                holds['origin_clock'] += 1
                continue
            _, payload = _verified_payload(row, raw, origin, day, private_pem)
            counts['verified_originals'] += 1
        except _ERRORS:
            holds['forecast_binding'] += 1
            continue
        try:
            pin = payload['archive_commit']
            if pin not in readers:
                status, _ = _cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, index, okay=True)
                if status:
                    raise ValueError('GORICAL_RIDER_STATE_ARCHIVE_ANCESTRY')
                saved_day = RecordStore(repo, day, index_commit=pin, reuse_owner_key=True)
                if saved_day.head != pin:
                    raise ValueError('GORICAL_RIDER_STATE_ARCHIVE')
                readers[pin] = saved_day, OfficialHistory(
                    saved_day, private_pem, include_back=True, preselect_by_verified_roster=True)
            saved_day, reader = readers[pin]
            source = _source_bundle(saved_day, payload['race_id'], private_pem=private_pem, client=client,
                                    cache=packet_cache, reader=reader, venues=venues, at=payload['input_at'])
        except _ERRORS:
            holds['source_history'] += 1
            continue
        try:
            replay = _state_effect(payload, source, reader=reader, result_revision_sha256=result_revision_sha256)
        except _ERRORS:
            holds['state_binding'] += 1
            continue
        counts['states_read_back'] += 1
        counts['riders_with_history'] += replay['riders_with_history']
        counts['training_race_references'] += replay['training_races']
        counts['states_changed_by_official_result'] += bool(replay['changed_ability_riders'])
        counts['ability_riders_changed'] += replay['changed_ability_riders']
        if selected_revision:
            if replay['selected_revision'] is None:
                holds['selected_revision_not_admitted'] += 1
            else:
                changed = replay['changed_ability_riders']
                counts['selected_revision_admitted'] += 1
                counts['selected_revision_effect_forecasts'] += bool(changed)
                counts['selected_revision_ability_riders_changed'] += changed
        else:
            revisions = replay['revision_checks']
            counts['result_revision_pairs_read_back'] += len(revisions)
            counts['material_result_revision_pairs'] += sum(row['model_facts_changed'] for row in revisions)
            counts['result_revision_pairs_changing_states'] += sum(bool(row['riders_changed']) for row in revisions)
            if explicit_scope:
                counts['material_result_revision_pairs_changing_states'] += sum(
                    row['model_facts_changed'] and bool(row['riders_changed']) for row in revisions)
            counts['equivalent_revisions_preserving_states'] += sum(
                not row['model_facts_changed'] and not row['riders_changed'] for row in revisions)
            if replay['revision_checks_held']:
                holds['result_revision_binding'] += replay['revision_checks_held']
        records.append(dict(replay, origin_sha256=origin['evidence_sha256'],
                            producer_code_sha256=payload['code_commit'], input_archive_commit=pin,
                            forecast_sha256=payload['forecast_sha256']))
    if explicit_scope and counts['verified_originals'] != len(slots):
        raise ValueError('GORICAL_RIDER_STATE_AUDIT_SLOT_NOT_VERIFIED')
    if origin_holds:
        holds['archive_origin'] = sum(origin_holds.values())
    state = 'OFFICIAL_RESULT_STATE_EFFECT_VERIFIED' if counts['states_changed_by_official_result'] else 'HELD'
    report = dict(schema=PUBLIC_SCHEMA, day_jst=day, archive_commit=index, state=state,
                  counts=dict(counts), holds=dict(holds), details_sha256=digest(records))
    if explicit_scope:
        scope = dict(day=day, slots=sorted(slots))
        if selected_revision:
            scope['result_revision_sha256'] = result_revision_sha256
        report['selected_scope_sha256'] = digest(scope)
    return report, dict(records=records)
