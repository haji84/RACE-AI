"""Retain protected off-track weather observations on the existing encrypted Git branch."""

from base64 import b64decode, b64encode
from hashlib import sha256
from types import SimpleNamespace

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_origin_evidence import MAX_ARCHIVE_BYTES, _bundle, _json_report
from research.chatgpt_dt_r1.policy import checked_day, digest
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY

from . import weather_capture as weather
from .shadow_archive import PREFIX as GORICAL_PREFIX


PREFIX = f'{GORICAL_PREFIX}/weather-observations'
SCHEMA = 'GORICAL_OFF_TRACK_WEATHER_ARCHIVED_V1'
SOURCE_CONCLUSIONS = ('success', 'failure')
MAX_CIPHER_BYTES = 1024 * 1024
_ROLES = {'producer', 'readback'}
_PUBLIC_FIELDS = {'schema', 'day_jst', 'race_id', 'run_id', 'code_sha',
                  'official_archive_commit', 'attestation_sha256'}


def _need(condition, code):
    archive.need(condition, 'GORICAL_WEATHER_ARCHIVE_' + code)


def _paths(day, run_id):
    _need(type(run_id) is str and archive.RUN.fullmatch(run_id), 'RUN_ID')
    stem = f'{PREFIX}/{checked_day(day).isoformat()}/{run_id}'
    return stem + '.sealed.json', stem + '.receipt.json'


def _source(packets):
    _need(type(packets) is dict and packets.keys() == _ROLES, 'SERVER_ROLES')
    bundle = _bundle(packets['producer'], role='producer', policy=weather.POLICY)
    capture = bundle['report']
    selection = capture.get('p1_selection')
    return capture['race']['race_id'], selection['p1'] if selection is not None else None


def _parent_paths(trigger, *, legacy=False):
    if trigger is None:
        return []
    run, action = trigger['run_id'], trigger['action']
    _need(type(run) is int and 0 < run < 10**17 and action in ('in_progress', 'completed'), 'PARENT_RUN')
    base = f'/actions/runs/{run}'
    attempt = base + '/attempts/1'
    paths = [attempt] if legacy else [base, attempt]
    if action == 'completed':
        paths.append(attempt + '/jobs?per_page=100')
    return paths


def parent_evidence(client, packets):
    """Read only the native P1 evidence required to replay an automatic observation."""
    _, trigger = _source(packets)
    return {path: client.json(path) for path in _parent_paths(trigger)}


def _check_packets_run(packets, run_id):
    _need(type(packets) is dict and packets.keys() == _ROLES, 'SERVER_ROLES')
    _need(type(run_id) is str and archive.RUN.fullmatch(run_id), 'RUN_ID')
    for packet in packets.values():
        run, job = packet['run'], packet['job']
        _need(all(type(row.get(key)) is int and row[key] == value
                  for row, key, value in ((run, 'id', int(run_id)), (run, 'run_attempt', 1),
                                          (job, 'run_id', int(run_id)), (job, 'run_attempt', 1)))
              and run.get('status') == 'completed' and run.get('conclusion') in SOURCE_CONCLUSIONS,
              'SERVER_RUN')


def _verified_observation(repo, run_id, source_code, packets, parent, *, allow_legacy=False):
    _check_packets_run(packets, run_id)
    race_id, trigger = _source(packets)
    _need(type(parent) is dict, 'PARENT_EVIDENCE')
    legacy = allow_legacy and trigger is not None and parent.keys() == set(_parent_paths(trigger, legacy=True))
    _need(legacy or parent.keys() == set(_parent_paths(trigger)), 'PARENT_EVIDENCE')
    if trigger is not None:
        _need(trigger['head_sha'] == source_code, 'PARENT_HEAD')
        weather._verify_trigger(trigger, client=SimpleNamespace(json=parent.__getitem__), legacy_attempt_clock=legacy)
    return weather._attest_packets(repo, race_id, run_id, source_code, trigger, packets)


def _encode(packets):
    return {
        role: {field: packet[field] for field in ('run', 'job', 'artifact')}
        | {'archive_base64': b64encode(packet['archive_bytes']).decode('ascii')}
        for role, packet in packets.items()
    }


def _decode(wire):
    _need(type(wire) is dict and wire.keys() == _ROLES, 'SERVER_ROLES')
    restored = {}
    for role, packet in wire.items():
        _need(type(packet) is dict and packet.keys() == {'run', 'job', 'artifact', 'archive_base64'}
              and type(packet['archive_base64']) is str
              and len(packet['archive_base64']) <= 4 * ((MAX_ARCHIVE_BYTES + 2) // 3), 'SERVER_PACKET')
        restored[role] = {field: packet[field] for field in ('run', 'job', 'artifact')}
        restored[role]['archive_bytes'] = b64decode(packet['archive_base64'], validate=True)
    return restored


def _public(attestation):
    race = attestation['race']
    return dict(schema=SCHEMA, day_jst=weather._race_day(race['race_id']), race_id=race['race_id'],
                run_id=attestation['run_id'], code_sha=attestation['code_sha'],
                official_archive_commit=race['archive_commit'], attestation_sha256=digest(attestation))


def _read_payload(repo, pin, day, run_id, private_pem, *, paths, schema, max_cipher_bytes=MAX_CIPHER_BYTES):
    cipher_path, receipt_path = paths(day, run_id)
    raw = archive.read_blob_bytes(repo, pin, cipher_path, max_bytes=max_cipher_bytes)
    receipt_bytes = archive.read_blob_bytes(repo, pin, receipt_path, max_bytes=4096)
    _need((raw is None) == (receipt_bytes is None), 'INCOMPLETE_PAIR')
    if raw is None:
        return None
    receipt = _json_report(receipt_bytes)
    _need(type(receipt) is dict and receipt.keys() == _PUBLIC_FIELDS | {'cipher_sha256'}
          and receipt['schema'] == schema and receipt['day_jst'] == day and receipt['run_id'] == run_id
          and receipt['cipher_sha256'] == sha256(raw).hexdigest(), 'CIPHER_BINDING')
    _need(codec._checked_cipher(raw)['day_jst'] == day, 'ENVELOPE_DAY')
    payload = codec.decrypt_evidence(raw, private_pem)
    _need(type(payload) is dict and payload.keys() == {'day_jst', 'safe_report', 'packets', 'parent'}
          and payload['day_jst'] == day
          and payload['safe_report'] == {field: receipt[field] for field in _PUBLIC_FIELDS}, 'RECEIPT_BINDING')
    return payload


def _read_at(repo, pin, day, run_id, private_pem):
    payload = _read_payload(repo, pin, day, run_id, private_pem, paths=_paths, schema=SCHEMA)
    if payload is None:
        return None
    checked = _verified_observation(repo, run_id, payload['safe_report']['code_sha'], _decode(payload['packets']),
                                    payload['parent'], allow_legacy=True)
    _need(_public(checked) == payload['safe_report'], 'ATTESTATION_BINDING')
    return checked


def _canonical_repo(repo, pin, *, synthetic_local):
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    _need(type(pin) is str and archive.COMMIT.fullmatch(pin), 'PIN')
    tip = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
    ancestry, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, tip, okay=True)
    _need(ancestry == 0, 'PIN_LINEAGE')
    return repo


def read_observation(repo, pin, day, run_id, private_pem, *, synthetic_local=False):
    """Replay the exact retained packets without using the GitHub Actions artifacts API."""
    repo = _canonical_repo(repo, pin, synthetic_local=synthetic_local)
    return _read_at(repo, pin, day, run_id, private_pem)


def _append_verified(repo, public, packets, parent, private_pem, *, completed_at,
                     paths, read_at, expected, synthetic_local, max_cipher_bytes=MAX_CIPHER_BYTES):
    day, run_id = public['day_jst'], public['run_id']
    cipher_path, receipt_path = paths(day, run_id)
    files = None
    for _ in range(3):
        pin = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        ancestry, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                                   public['official_archive_commit'], pin, okay=True)
        _need(ancestry == 0, 'OFFICIAL_PIN_LINEAGE')
        old = read_at(repo, pin, day, run_id, private_pem)
        if old is not None:
            _need(old == expected, 'FIRST_OBSERVATION')
            return dict(written=False, archive_commit=pin)
        if files is None:
            payload = dict(day_jst=day, safe_report=public, packets=_encode(packets), parent=parent)
            raw = codec.seal_evidence(payload, (repo / OWNER_PUBLIC_KEY).read_bytes(), day, completed_at)
            _need(len(raw) < max_cipher_bytes, 'PACKET_SIZE')
            _need(codec.decrypt_evidence(raw, private_pem) == payload, 'OWNER_KEY_READBACK')
            receipt = dict(public, cipher_sha256=sha256(raw).hexdigest())
            files = {cipher_path: raw, receipt_path: weather._json_bytes(receipt)}
        status, saved = archive._push_archive_files(repo, pin, files, 'archive(keirin): GORICAL weather evidence')
        if status == 0:
            tip = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
            ancestry, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', saved, tip, okay=True)
            _need(ancestry == 0, 'WRITE_READBACK_LINEAGE')
            _need(read_at(repo, saved, day, run_id, private_pem) == expected, 'WRITE_READBACK_ATTESTATION')
            return dict(written=True, archive_commit=saved)
    raise ValueError('GORICAL_WEATHER_ARCHIVE_CONCURRENT_WRITE_EXHAUSTED')


def append_observation(repo, run_id, source_code, packets, parent, private_pem, *, synthetic_local=False):
    """Store the first verified capture and restore it immediately from the Git archive."""
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    _need(type(source_code) is str and archive.COMMIT.fullmatch(source_code), 'SOURCE_HEAD')
    checked = _verified_observation(repo, run_id, source_code, packets, parent)
    public = _public(checked)
    stored = _append_verified(repo, public, packets, parent, private_pem, completed_at=checked['readback_completed_at'],
                              paths=_paths, read_at=_read_at, expected=checked, synthetic_local=synthetic_local)
    return dict(stored, observation=public)
