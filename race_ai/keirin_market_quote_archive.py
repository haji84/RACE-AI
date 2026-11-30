"""Retain admitted market tables as owner ciphertext on the existing GitHub state branch."""

import re

from . import keirin_official_run_history as codec
from . import keirin_public_forecast_odds as contract
from . import keirin_public_forecasts as public
from .keirin_nationwide_auto_generator import when


SCHEMA = 'RACE_AI_KEIRIN_SEALED_MARKET_QUOTES_V1'
SHA = re.compile('[a-f0-9]{64}')


def _checked_pins(book, pins):
    public.need(type(pins) is dict and set(pins) == {row['race_id'] for row in book['races']}, 'MARKET_ARCHIVE_SCOPE')
    for row in book['races']:
        pin = pins[row['race_id']]
        cars = pin.get('starter_cars') if type(pin) is dict else None
        public.need(type(pin) is dict and set(pin) == {'bytes_sha256', 'starter_cars'} and
                    type(pin['bytes_sha256']) is str and SHA.fullmatch(pin['bytes_sha256']) and
                    type(cars) is list and 5 <= len(cars) <= 9 and
                    all(type(car) is int and 1 <= car <= 9 for car in cars) and cars == sorted(set(cars)) and
                    all(set(map(int, key.split('-'))) <= set(cars) for key in row['quotes']), 'MARKET_ARCHIVE_ROSTER')


def retain(store, book, source_pins, key, run_id):
    checked = contract.checked(book)
    day, at = checked['day'], checked['published_at']
    path = f'market-odds/{day}/{int(when(at).timestamp())}-{run_id}.sealed.json'
    public.need(public.PATH.fullmatch(path), 'MARKET_ARCHIVE_IDENTITY')
    _checked_pins(checked, source_pins)
    packet = dict(schema=SCHEMA, day_jst=day, book=checked, source_pins=source_pins,
                  safe_report=dict(day_jst=day, source_races=len(checked['races'])))
    raw = codec.seal_evidence(packet, key, day, at)
    public.need(len(raw) <= 8 * 1024 * 1024, 'MARKET_ARCHIVE_SIZE')
    for _ in range(3):
        parent = store.head()
        public.need(parent is not None, 'MARKET_EXISTING_STATE_BRANCH_REQUIRED')
        store.fetch(parent)
        prior = store.read_previous(parent, path)
        if prior is not None:
            expected = codec._checked_cipher(raw)
            saved = codec._checked_cipher(prior)
            public.need(saved['evidence_plaintext_sha256'] == expected['evidence_plaintext_sha256'],
                        'MARKET_ARCHIVE_CREATE_ONCE')
            return parent
        commit = store.commit({path: raw}, parent)
        public.need(store.run(['diff-tree', '--no-commit-id', '--name-only', '-r', parent, commit])
                    .decode().splitlines() == [path], 'MARKET_ARCHIVE_ONLY_CIPHERTEXT')
        try:
            public._push_projection(store, parent, path, commit, raw)
        except ValueError as error:
            if str(error) not in ('KEIRIN_NOTE_FEED_CONCURRENT_UPDATE', 'KEIRIN_NOTE_FEED_REMOTE_READBACK'):
                raise
        else:
            return commit
    raise ValueError('KEIRIN_PUBLIC_MARKET_ARCHIVE_RETRY_EXHAUSTED')


def read(store, head, day, private):
    prefix = f'market-odds/{day}/'
    names = store.run(['ls-tree', '-r', '--name-only', head, '--', prefix]).decode().splitlines()
    checked_paths = [path for path in names if path.startswith(prefix) and public.PATH.fullmatch(path)]
    latest = {}
    for path in sorted(checked_paths, reverse=True)[:8]:
        raw = store.read_previous(head, path)
        packet = codec.decrypt_evidence(raw, private)
        book = contract.checked(packet['book'])
        public.need(packet['schema'] == SCHEMA and packet['day_jst'] == book['day'] == day, 'MARKET_ARCHIVE_DAY')
        _checked_pins(book, packet['source_pins'])
        for row in book['races']:
            race = row['race_id']
            old = latest.get(race)
            if old is None or when(old['source_at']) < when(row['source_at']):
                latest[race] = dict(row, published_at=book['published_at'], starter_cars=packet['source_pins'][race]['starter_cars'])
    if not latest:
        return None
    return dict(published_at=max((row['published_at'] for row in latest.values()), key=when), races=list(latest.values()))
