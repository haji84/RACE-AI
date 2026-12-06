"""Project independently verified P1 records onto a strict public preview."""
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta
from itertools import permutations
from math import fsum, isclose
import re

from research.chatgpt_dt_r1.policy import check_race_day, checked_day, clock, digest

from .ticket_selection import MAX_TICKETS, validate_selection_metadata


SCHEMA = 'RACE_AI_KEIRIN_PUBLIC_GORICAL_V1'
DISPLAY_SCHEMA = 'RACE_AI_KEIRIN_GORICAL_DISPLAY_V1'
_MARGIN = timedelta(minutes=15)
_PACKET_FIELDS = {'schema', 'day', 'observed_at', 'archive_commit', 'official_originals', 'holds', 'races'}
_ROW_FIELDS = {'race_id', 'cutoff_at', 'verified_at', 'model_version', 'starter_cars',
               'trifecta', 'exacta', 'result_status', 'result_top3'}
_SELECTION_FIELD = {'ticket_selection'}
_HOLD_REASONS = {'archive_origin_held', 'origin_or_cipher_held', 'origin_after_observation',
                 'duplicate_original', 'conflicting_originals', 'official_original_held',
                 'forecast_market_held', 'official_result_held'}
_MARKETS = (('trifecta', 3, 4), ('exacta', 2, 2))
_MODEL = re.compile(r'gorical-[a-z0-9-]{1,60}')
_RACE_ID = re.compile(r'20[0-9]{10}')
_COMMIT = re.compile(r'[0-9a-f]{40}')
_DISPLAY_FIELDS = (_PACKET_FIELDS - {'holds'}) | {'published_at'}
_DISPLAY_ROW_FIELDS = _ROW_FIELDS | {'first_display_at'}
_IMMUTABLE_SELECTION_FIELDS = _ROW_FIELDS - {'result_status', 'result_top3'}


def _need(ok, reason):
    if not ok:
        raise ValueError('GORICAL_PUBLIC_PREVIEW_' + reason)


def _utc_text(value):
    parsed = clock(value)
    _need(value == parsed.isoformat(), 'CLOCK_FORMAT')
    return parsed


def _car_numbers(cars):
    return (type(cars) is list and all(type(car) is int and 1 <= car <= 9 for car in cars)
            and len(set(cars)) == len(cars))


def _tickets(cars, depth):
    return {'-'.join(map(str, order)) for order in permutations(cars, depth)}


def checked_packet(packet):
    """Validate the entire public payload with only standard-library dependencies."""
    _need(type(packet) is dict and packet.keys() == _PACKET_FIELDS and packet['schema'] == SCHEMA, 'FIELDS')
    day = checked_day(packet['day']).isoformat()
    _need(type(packet['archive_commit']) is str and _COMMIT.fullmatch(packet['archive_commit']), 'ARCHIVE')
    observed = _utc_text(packet['observed_at'])
    count, holds, races = (packet[key] for key in ('official_originals', 'holds', 'races'))
    _need(type(count) is int and count >= 0 and type(races) is list and len(races) <= count,
          'RACE_COUNT')
    _need(type(holds) is dict and holds.keys() <= _HOLD_REASONS
          and all(type(value) is int and value >= 0 for value in holds.values()), 'HOLDS')

    seen, ordered = set(), []
    for row in races:
        _need(type(row) is dict and row.keys() in (_ROW_FIELDS, _ROW_FIELDS | _SELECTION_FIELD), 'ROW_FIELDS')
        race_id, version, cars = (row[key] for key in ('race_id', 'model_version', 'starter_cars'))
        _need(type(race_id) is str and _RACE_ID.fullmatch(race_id) and race_id.startswith(day.replace('-', ''))
              and race_id not in seen and type(version) is str and _MODEL.fullmatch(version), 'ROW_IDENTITY')
        cutoff, verified = (_utc_text(row[key]) for key in ('cutoff_at', 'verified_at'))
        for key in ('cutoff_at', 'verified_at'):
            check_race_day(day, row[key])
        _need(verified <= min(observed, cutoff - _MARGIN), 'ROW_CLOCK')
        _need(_car_numbers(cars) and 3 <= len(cars) <= 9 and cars == sorted(cars), 'STARTERS')
        variable = 'ticket_selection' in row
        if variable:
            validate_selection_metadata(row['ticket_selection'])
        for market, depth, size in _MARKETS:
            ranked = row[market]
            allowed = _tickets(cars, depth)
            minimum, maximum = (1, MAX_TICKETS) if variable and market == 'trifecta' else (size, size)
            _need(type(ranked) is list and minimum <= len(ranked) <= maximum
                  and all(type(ticket) is str and ticket in allowed for ticket in ranked)
                  and len(set(ranked)) == len(ranked), 'SHORTLIST')
        if variable:
            confidence = row['ticket_selection']['confidence']
            main, mass = confidence['main_probability'], confidence['selected_probability']
            count = len(row['trifecta'])
            _need((count > 1 or mass == main) and mass <= count * main + (count + 1) * .0000005,
                  'SHORTLIST_PROBABILITY')
        status, finish = (row[key] for key in ('result_status', 'result_top3'))
        if status == 'VERIFIED':
            _need(cutoff < observed and _car_numbers(finish) and len(finish) == 3
                  and set(finish) <= set(cars), 'FINISH')
        else:
            _need(status in ('PENDING', 'HELD') and finish is None, 'RESULT_STATUS')
        seen.add(race_id)
        ordered.append((cutoff, race_id))
    _need(ordered == sorted(ordered), 'ROW_ORDER')
    return packet


def display_snapshot_path(day):
    return f'gorical-display/{checked_day(day).isoformat()}.json'


def checked_display_snapshot(snapshot):
    """Check the release draft's minimal fields, including the original display clock."""
    _need(type(snapshot) is dict and snapshot.keys() == _DISPLAY_FIELDS
          and snapshot['schema'] == DISPLAY_SCHEMA and type(snapshot['races']) is list, 'DISPLAY_FIELDS')
    published = _utc_text(snapshot['published_at'])
    _need(_utc_text(snapshot['observed_at']) <= published, 'DISPLAY_OBSERVATION_CLOCK')
    rows = []
    for row in snapshot['races']:
        _need(type(row) is dict and row.keys() in (_DISPLAY_ROW_FIELDS, _DISPLAY_ROW_FIELDS | _SELECTION_FIELD),
              'DISPLAY_ROW_FIELDS')
        first = _utc_text(row['first_display_at'])
        _need(_utc_text(row['verified_at']) <= first <= published and first < _utc_text(row['cutoff_at']),
              'DISPLAY_FIRST_CLOCK')
        rows.append({key: value for key, value in row.items() if key != 'first_display_at'})
    preview = {key: snapshot[key] for key in ('day', 'observed_at', 'archive_commit', 'official_originals')}
    checked_packet(dict(preview, schema=SCHEMA, holds={}, races=rows))
    return snapshot


def project_display_snapshot(packet, *, publication_at, previous=None, is_archive_ancestor=None):
    """Prepare one display snapshot against a caller's current CAS parent, without I/O."""
    checked_packet(packet)
    _need(type(publication_at) is datetime, 'DISPLAY_PUBLICATION_CLOCK')
    published = clock(publication_at.isoformat())
    observed = _utc_text(packet['observed_at'])
    prior = {}
    if previous is not None:
        checked_display_snapshot(previous)
        old_pin, new_pin = previous['archive_commit'], packet['archive_commit']
        _need(previous['day'] == packet['day'] and _utc_text(previous['observed_at']) <= observed
              and _utc_text(previous['published_at']) <= published
              and previous['official_originals'] <= packet['official_originals'], 'DISPLAY_STALE_SNAPSHOT')
        _need(old_pin == new_pin or (callable(is_archive_ancestor) and is_archive_ancestor(old_pin, new_pin) is True),
              'DISPLAY_ARCHIVE_LINEAGE')
        prior = {row['race_id']: row for row in previous['races']}
        _need(prior.keys() <= {row['race_id'] for row in packet['races']}, 'DISPLAY_RACES_SHRANK')

    rows = []
    for row in packet['races']:
        saved = prior.get(row['race_id'])
        if saved is None:
            if published >= _utc_text(row['cutoff_at']):
                continue
            first = published.isoformat()
        else:
            _need(all(row.get(key) == saved.get(key) for key in _IMMUTABLE_SELECTION_FIELDS | _SELECTION_FIELD),
                  'DISPLAY_SELECTION_CHANGED')
            if (row['result_status'], row['result_top3']) != (saved['result_status'], saved['result_top3']):
                _need(old_pin != new_pin, 'DISPLAY_RESULT_REQUIRES_NEW_ARCHIVE')
                _need(row['result_status'] != 'PENDING', 'DISPLAY_RESULT_REGRESSION')
            first = saved['first_display_at']
        rows.append(dict(row, first_display_at=first))
    snapshot = {key: packet[key] for key in ('day', 'observed_at', 'archive_commit', 'official_originals')}
    result = checked_display_snapshot(dict(snapshot, schema=DISPLAY_SCHEMA, published_at=published.isoformat(), races=rows))
    if previous is not None:
        if rows == previous['races'] and result['official_originals'] == previous['official_originals']:
            return deepcopy(previous)
        _need(_utc_text(previous['observed_at']) < observed, 'DISPLAY_CONFLICTING_OBSERVATION')
    return deepcopy(result)


def _starter_cars(store, original, payload, private_pem, *, starter_witnesses=None):
    race_id, cutoff = payload['race_id'], clock(payload['cutoff_at'])
    _need(original['race_id'] == race_id and digest(original) == payload['source_record_sha256']
          and clock(original['cutoff_at']) == cutoff
          and clock(original['observed_at']) <= clock(payload['input_at']), 'SOURCE_ORIGINAL')
    snapshot = store.read(original, private_pem)['snapshot']
    _need(snapshot['race_id'] == race_id and clock(snapshot['published_cutoff_at']) == cutoff, 'SOURCE_SNAPSHOT')
    cars = [rider['car'] for rider in snapshot['riders']]
    _need(_car_numbers(cars) and 3 <= len(cars) <= 9, 'SOURCE_STARTERS')
    if starter_witnesses is not None:
        source = snapshot.get('cutoff_source')
        starters = sorted((rider['car'], rider.get('athlete_id')) for rider in snapshot['riders'])
        if (type(source) is dict and type(source.get('captured_at')) is str
                and all(type(person) is str and re.fullmatch(r'[0-9]{6}', person) and person != '000000'
                        for _, person in starters)):
            try:
                capture_at = clock(source['captured_at'])
            except (TypeError, ValueError, OverflowError):
                pass
            else:
                starter_witnesses[race_id] = capture_at, digest(starters)
    return sorted(cars)


def _shortlists(forecast, cars, selection):
    from .pairing import _complete_market

    _need(type(forecast['marginals']) is dict and forecast['marginals'].keys() == set(map(str, cars)),
          'FORECAST_STARTERS')
    ranked = {}
    for market, depth, size in _MARKETS:
        law = forecast[market]
        _need(_complete_market(law, _tickets(cars, depth)), 'FORECAST_MARKET')
        if market == 'trifecta' and selection is not None:
            ranked[market] = selection['tickets']
            ranked['ticket_selection'] = {key: selection[key] for key in ('policy', 'confidence')}
        else:
            ranked[market] = sorted(law, key=lambda ticket: (-law[ticket], ticket))[:size]
    exacta, trifecta = (forecast[name] for name in ('exacta', 'trifecta'))
    _need(all(isclose(value, fsum(trifecta[f'{key}-{car}'] for car in cars if str(car) not in key.split('-')),
                      rel_tol=0, abs_tol=1e-9) for key, value in exacta.items()), 'FORECAST_MARGINAL')
    return ranked


def _finish_probabilities_agree(forecast, cars):
    """Compare retained rider probabilities with the already validated ordered trifecta law."""
    if forecast.get('distribution_condition') != 'active_field_strict_finish_no_tie_or_nonfinish':
        return False
    masses = {str(car): [[], [], []] for car in cars}
    for ticket, probability in forecast['trifecta'].items():
        for position, car in enumerate(ticket.split('-')):
            masses[car][position].append(probability)

    ranks_by_car = []
    for car, weights in masses.items():
        row = forecast['marginals'][car]
        ranks = row.get('ranks') if type(row) is dict else None
        if (type(ranks) is not list or len(ranks) != len(cars)
                or not all(type(value) in (int, float) and 0 <= value <= 1 for value in ranks)
                or not isclose(fsum(ranks), 1, rel_tol=0, abs_tol=1e-9)):
            return False
        placing = [fsum(weight) for weight in weights]
        if not all(isclose(ranks[i], value, rel_tol=0, abs_tol=1e-9) for i, value in enumerate(placing)):
            return False
        for i, name in enumerate(('win', 'top2', 'top3'), start=1):
            value = row.get(name)
            if (type(value) not in (int, float) or not 0 <= value <= 1 + 1e-9
                    or not isclose(value, fsum(placing[:i]), rel_tol=0, abs_tol=1e-9)):
                return False
        ranks_by_car.append(ranks)
    return all(isclose(fsum(column), 1, rel_tol=0, abs_tol=1e-9) for column in zip(*ranks_by_car, strict=True))


def _result(payload, store, reader, at, cars, *, owner_result=None):
    from .official import _admitted_result_at
    from .settlement import _official_finish

    race_id = payload['race_id']
    original = store.index['originals'][race_id]

    def lookup(rid):
        eligible = [meta for meta in store.index['results'].get(rid, ())
                    if clock(meta['observed_at']) < at]
        loader = (lambda: reader._latest(store, original, eligible, at)) if eligible else None
        return original, loader, [meta['evidence_sha256'] for meta in eligible]

    decision, indexed, revision, admitted = _official_finish(
        payload, lookup, at, keep_nonnormal=owner_result is not None)
    if owner_result is not None:
        expected = owner_result['evidence_sha256']
        _need(admitted is not None and revision == expected, 'OWNER_RESULT_REVISION')
        truth, source, _ = admitted
        _need(_admitted_result_at(source, at.isoformat()) == clock(owner_result['observed_at'])
              and sorted(rider['car'] for rider in source['riders']) == cars, 'OWNER_RESULT_ADMISSION')
        _need(truth is not None or decision == 'normal_official_result_unavailable', 'OWNER_RESULT_ADMISSION')
        if truth is not None:
            _need(sorted(truth['finish']) == cars, 'OWNER_RESULT_FIELD')
    if admitted is not None and admitted[0] is not None:
        finish = admitted[0]['finish']
        if set(finish) == set(cars):
            return 'VERIFIED', finish[:3]
    if decision == 'official_result_unavailable' and not indexed:
        return 'PENDING', None
    return 'HELD', None


def build_preview_packet(repo, day, pin, private_pem, *, at, starter_witnesses=None,
                         owner_result_sha256=None, owner_result_witness=None, forecast_coverage=None,
                         slots=None):
    """Read a fixed archive and return optional diagnostic witnesses outside the packet."""
    from race_ai import keirin_official_nationwide_records as official
    from research.chatgpt_dt_r1.official_history import OfficialHistory

    from .settlement import _verified_payload
    from .shadow_archive import verify_day_records

    day = checked_day(day).isoformat()
    _need(type(at) is datetime and bool(private_pem) and type(pin) is str and _COMMIT.fullmatch(pin), 'INPUTS')
    _need(forecast_coverage is None or (slots is None and type(forecast_coverage) is dict and not forecast_coverage),
          'COVERAGE_WITNESS_INPUT')
    at = clock(at.isoformat())
    store = official.RecordStore(repo, day, index_commit=pin, reuse_owner_key=True)
    _need(store.head == pin, 'ARCHIVE_BINDING')
    originals = {race_id: meta for race_id, meta in store.index['originals'].items()
                 if clock(meta['observed_at']) <= at}
    owner_race = owner_result = None
    if owner_result_sha256 is not None or owner_result_witness is not None:
        _need(type(owner_result_sha256) is str and re.fullmatch(r'[0-9a-f]{64}', owner_result_sha256)
              and type(owner_result_witness) is dict and not owner_result_witness, 'OWNER_RESULT_INPUT')
        matches = [(race_id, result) for race_id, versions in store.index['results'].items()
                   for result in versions if result['evidence_sha256'] == owner_result_sha256]
        _need(len(matches) == 1, 'OWNER_RESULT_INDEX')
        owner_race, owner_result = matches[0]
        _need(clock(owner_result['observed_at']) < at, 'OWNER_RESULT_CLOCK')
    reader = OfficialHistory(store, private_pem)
    holds, archive_holds, admitted = Counter(), Counter(), {}
    verified_slots = set()
    errors = (KeyError, TypeError, ValueError, OSError, OverflowError)
    for expected, raw, proof in verify_day_records(repo, pin, day, holds=archive_holds, slots=slots):
        try:
            verified = clock(proof['latest_server_evidence_at'])
            if forecast_coverage is not None and verified <= at:
                verified_slots.add(expected['slot_sha256'])
            row, payload = _verified_payload(expected, raw, proof, day, private_pem)
        except errors:
            holds['origin_or_cipher_held'] += 1
            continue
        if verified > at:
            holds['origin_after_observation'] += 1
            continue
        race_id = payload['race_id']
        identity = row['cipher_sha256'], proof['evidence_sha256']
        identities, _, _ = admitted.setdefault(race_id, (set(), payload, verified))
        if identity in identities:
            _need(race_id != owner_race, 'OWNER_RESULT_DUPLICATE')
            holds['duplicate_original'] += 1
        identities.add(identity)

    races = []
    consistent_finishes = 0
    for race_id, (identities, payload, verified) in admitted.items():
        if len(identities) != 1:
            holds['conflicting_originals'] += 1
            continue
        try:
            cars = _starter_cars(store, originals[race_id], payload, private_pem, starter_witnesses=starter_witnesses)
        except errors:
            holds['official_original_held'] += 1
            continue
        try:
            ranked = _shortlists(payload['forecast'], cars, payload.get('ticket_selection'))
        except errors:
            holds['forecast_market_held'] += 1
            continue
        status, top3 = _result(payload, store, reader, at, cars,
                               owner_result=owner_result if race_id == owner_race else None)
        if status == 'HELD':
            holds['official_result_held'] += 1
        races.append(dict(race_id=race_id, cutoff_at=clock(payload['cutoff_at']).isoformat(),
                          verified_at=verified.isoformat(), model_version=payload['forecast']['model_version'],
                          starter_cars=cars, **ranked, result_status=status, result_top3=top3))
        if forecast_coverage is not None:
            consistent_finishes += _finish_probabilities_agree(payload['forecast'], cars)
    if archive_holds:
        holds['archive_origin_held'] = sum(archive_holds.values())
    races.sort(key=lambda row: (clock(row['cutoff_at']), row['race_id']))
    packet = checked_packet(dict(schema=SCHEMA, day=day, observed_at=at.isoformat(), archive_commit=pin,
                                 official_originals=len(originals), holds=dict(holds), races=races))
    if forecast_coverage is not None:
        from .preservation import summarize_preview_gaps

        forecast_coverage.update(summarize_preview_gaps(
            store, originals, verified_slots, {row['race_id'] for row in races}, at=at))
        forecast_coverage['finish_probability_consistency'] = dict(
            checked=len(races), consistent=consistent_finishes, held=len(races) - consistent_finishes)
    if owner_result_witness is not None:
        row = next((row for row in packet['races'] if row['race_id'] == owner_race), None)
        _need(row is not None and row['result_status'] in ('HELD', 'VERIFIED'), 'OWNER_RESULT_ROW')
        owner_result_witness.update(race_id=owner_race, status=row['result_status'])
    return packet
