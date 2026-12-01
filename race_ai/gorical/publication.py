"""Project independently verified P1 records onto a strict public preview."""
from collections import Counter
from datetime import datetime, timedelta
from itertools import permutations
from math import fsum, isclose
import re

from research.chatgpt_dt_r1.policy import check_race_day, checked_day, clock, digest


SCHEMA = 'RACE_AI_KEIRIN_PUBLIC_GORICAL_V1'
_MARGIN = timedelta(minutes=15)
_PACKET_FIELDS = {'schema', 'day', 'observed_at', 'archive_commit', 'official_originals', 'holds', 'races'}
_ROW_FIELDS = {'race_id', 'cutoff_at', 'verified_at', 'model_version', 'starter_cars',
               'trifecta', 'exacta', 'result_status', 'result_top3'}
_HOLD_REASONS = {'archive_origin_held', 'origin_or_cipher_held', 'origin_after_observation',
                 'duplicate_original', 'conflicting_originals', 'official_original_held',
                 'forecast_market_held', 'official_result_held'}
_MARKETS = (('trifecta', 3, 4), ('exacta', 2, 2))
_MODEL = re.compile(r'gorical-[a-z0-9-]{1,60}')
_RACE_ID = re.compile(r'20[0-9]{10}')
_COMMIT = re.compile(r'[0-9a-f]{40}')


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
        _need(type(row) is dict and row.keys() == _ROW_FIELDS, 'ROW_FIELDS')
        race_id, version, cars = (row[key] for key in ('race_id', 'model_version', 'starter_cars'))
        _need(type(race_id) is str and _RACE_ID.fullmatch(race_id) and race_id.startswith(day.replace('-', ''))
              and race_id not in seen and type(version) is str and _MODEL.fullmatch(version), 'ROW_IDENTITY')
        cutoff, verified = (_utc_text(row[key]) for key in ('cutoff_at', 'verified_at'))
        for key in ('cutoff_at', 'verified_at'):
            check_race_day(day, row[key])
        _need(verified <= min(observed, cutoff - _MARGIN), 'ROW_CLOCK')
        _need(_car_numbers(cars) and 3 <= len(cars) <= 9 and cars == sorted(cars), 'STARTERS')
        for market, depth, size in _MARKETS:
            ranked = row[market]
            allowed = _tickets(cars, depth)
            _need(type(ranked) is list and len(ranked) == size
                  and all(type(ticket) is str and ticket in allowed for ticket in ranked)
                  and len(set(ranked)) == size, 'SHORTLIST')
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


def _starter_cars(store, original, payload, private_pem):
    race_id, cutoff = payload['race_id'], clock(payload['cutoff_at'])
    _need(original['race_id'] == race_id and digest(original) == payload['source_record_sha256']
          and clock(original['cutoff_at']) == cutoff
          and clock(original['observed_at']) <= clock(payload['input_at']), 'SOURCE_ORIGINAL')
    snapshot = store.read(original, private_pem)['snapshot']
    _need(snapshot['race_id'] == race_id and clock(snapshot['published_cutoff_at']) == cutoff, 'SOURCE_SNAPSHOT')
    cars = [rider['car'] for rider in snapshot['riders']]
    _need(_car_numbers(cars) and 3 <= len(cars) <= 9, 'SOURCE_STARTERS')
    return sorted(cars)


def _shortlists(forecast, cars):
    from .pairing import _complete_market

    _need(type(forecast['marginals']) is dict and forecast['marginals'].keys() == set(map(str, cars)),
          'FORECAST_STARTERS')
    ranked = {}
    for market, depth, size in _MARKETS:
        law = forecast[market]
        _need(_complete_market(law, _tickets(cars, depth)), 'FORECAST_MARKET')
        ranked[market] = sorted(law, key=lambda ticket: (-law[ticket], ticket))[:size]
    exacta, trifecta = (forecast[name] for name in ('exacta', 'trifecta'))
    _need(all(isclose(value, fsum(trifecta[f'{key}-{car}'] for car in cars if str(car) not in key.split('-')),
                      rel_tol=0, abs_tol=1e-9) for key, value in exacta.items()), 'FORECAST_MARGINAL')
    return ranked


def _result(payload, store, reader, at, cars):
    from .settlement import _official_finish

    race_id = payload['race_id']
    original = store.index['originals'][race_id]

    def lookup(rid):
        eligible = [meta for meta in store.index['results'].get(rid, ())
                    if clock(meta['observed_at']) < at]
        loader = (lambda: reader._latest(store, original, eligible, at)) if eligible else None
        return original, loader, [meta['evidence_sha256'] for meta in eligible]

    decision, indexed, _, admitted = _official_finish(payload, lookup, at)
    if admitted is not None:
        finish = admitted[0]['finish']
        if set(finish) == set(cars):
            return 'VERIFIED', finish[:3]
    if decision == 'official_result_unavailable' and not indexed:
        return 'PENDING', None
    return 'HELD', None


def build_preview_packet(repo, day, pin, private_pem, *, at):
    """Read a fixed archive and return only fields approved for the public preview."""
    from race_ai import keirin_official_nationwide_records as official
    from research.chatgpt_dt_r1.official_history import OfficialHistory

    from .settlement import _verified_payload
    from .shadow_archive import verify_day_records

    day = checked_day(day).isoformat()
    _need(type(at) is datetime and bool(private_pem) and type(pin) is str and _COMMIT.fullmatch(pin), 'INPUTS')
    at = clock(at.isoformat())
    store = official.RecordStore(repo, day, index_commit=pin, reuse_owner_key=True)
    _need(store.head == pin, 'ARCHIVE_BINDING')
    originals = {race_id: meta for race_id, meta in store.index['originals'].items()
                 if clock(meta['observed_at']) <= at}
    reader = OfficialHistory(store, private_pem)
    holds, archive_holds, admitted = Counter(), Counter(), {}
    errors = (KeyError, TypeError, ValueError, OSError, OverflowError)
    for expected, raw, proof in verify_day_records(repo, pin, day, holds=archive_holds):
        try:
            row, payload = _verified_payload(expected, raw, proof, day, private_pem)
            verified = clock(proof['latest_server_evidence_at'])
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
            holds['duplicate_original'] += 1
        identities.add(identity)

    races = []
    for race_id, (identities, payload, verified) in admitted.items():
        if len(identities) != 1:
            holds['conflicting_originals'] += 1
            continue
        try:
            cars = _starter_cars(store, originals[race_id], payload, private_pem)
        except errors:
            holds['official_original_held'] += 1
            continue
        try:
            ranked = _shortlists(payload['forecast'], cars)
        except errors:
            holds['forecast_market_held'] += 1
            continue
        status, top3 = _result(payload, store, reader, at, cars)
        if status == 'HELD':
            holds['official_result_held'] += 1
        races.append(dict(race_id=race_id, cutoff_at=clock(payload['cutoff_at']).isoformat(),
                          verified_at=verified.isoformat(), model_version=payload['forecast']['model_version'],
                          starter_cars=cars, **ranked, result_status=status, result_top3=top3))
    if archive_holds:
        holds['archive_origin_held'] = sum(archive_holds.values())
    races.sort(key=lambda row: (clock(row['cutoff_at']), row['race_id']))
    return checked_packet(dict(schema=SCHEMA, day=day, observed_at=at.isoformat(), archive_commit=pin,
                               official_originals=len(originals), holds=dict(holds), races=races))
