"""Preserve the original authenticated weather score after its Actions artifact expires."""

from base64 import b64decode, b64encode
from datetime import timedelta
from hashlib import sha256
import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_origin_evidence import MAX_ARCHIVE_BYTES, SHA
from research.chatgpt_dt_r1.policy import clock
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY

from . import weather_trial_receipts as receipts
from .shadow_archive import PREFIX as GORICAL_PREFIX


PREFIX = f'{GORICAL_PREFIX}/weather-scores'
SCHEMA = 'GORICAL_WEATHER_SCORE_ARCHIVE_V1'
_NATIVE_FIELDS = {'receipt', 'pairs', 'head', 'run_attempt', 'result_archive_commit',
                  'compute', 'artifact_created_at'}


def _need(condition, reason):
    archive.need(condition, 'GORICAL_WEATHER_SCORE_ARCHIVE_' + reason)


def _path(scope):
    _need(type(scope) is str and SHA.fullmatch(scope), 'SCOPE')
    return f'{PREFIX}/{scope}.sealed.json'


def _ancestor(repo, older, newer, reason):
    _need(all(type(pin) is str and archive.COMMIT.fullmatch(pin) for pin in (older, newer)), reason)
    status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', older, newer, okay=True)
    _need(status == 0, reason)


def _verify(repo, pin, code, terms, raw, decrypt, *, synthetic_local):
    _need(type(terms) is dict and terms.keys() == _NATIVE_FIELDS, 'NATIVE_FIELDS')
    _need(type(raw) is bytes and 0 < len(raw) <= MAX_ARCHIVE_BYTES, 'SIZE')
    receipt = terms['receipt']
    head, result_pin = terms['head'], terms['result_archive_commit']
    pairs = terms['pairs']
    scope = receipts._pairs(pairs, head)
    _need(type(receipt) is dict and receipt.keys() == {
        'run_id', 'artifact_id', 'artifact_zip_sha256', 'scope_sha256',
    } and type(receipt['run_id']) is str and archive.RUN.fullmatch(receipt['run_id'])
        and receipts._id(receipt['artifact_id']) and receipt['scope_sha256'] == scope
        and receipt['artifact_zip_sha256'] == sha256(raw).hexdigest() and receipts._id(terms['run_attempt']), 'RECEIPT')
    _ancestor(repo, head, code, 'CODE_LINEAGE')
    _ancestor(repo, result_pin, pin, 'RESULT_LINEAGE')
    start, end = (clock(value) for value in terms['compute'])
    created = clock(terms['artifact_created_at'])
    _need(start <= end <= created, 'UPLOAD_CLOCK')
    report, _, members = receipts._checked_score_zip(raw, run_id=receipt['run_id'], head=head, scope=scope,
                                                     compute=(start, end), created=created, expected=pairs)
    _need(report['archive_commit'] == result_pin, 'RESULT_PIN')
    indexes = {
        day: official.RecordStore(repo, day, index_commit=result_pin, synthetic_local=synthetic_local).index
        for day in {receipts._day(pair['race_id']) for pair in pairs}
    }
    for row, pair in zip(report['races'], pairs, strict=True):
        race = pair['race_id']
        day = receipts._day(race)
        official_index = indexes[day]
        original = official_index['originals'].get(race)
        cutoff = clock(original['cutoff_at']) if original is not None else None
        _need(cutoff is not None and any(
            revision['evidence_sha256'] == pair['result_revision_sha256']
            and cutoff < clock(revision['observed_at']) < start
            for revision in official_index['results'].get(race, ())), 'OFFICIAL_REVISION')
        readback = clock(row['origin']['readback_completed_at'])
        margin = cutoff - timedelta(minutes=15) - readback
        _need(margin >= timedelta() and int(margin.total_seconds()) == row['origin']['readback_seconds_before_t15'],
              'READBACK_CUTOFF')
        private = decrypt(members[f'{race}/{receipts.SCORE}'])
        _need(type(private) is dict and private.keys() == {'day_jst', 'safe_report', 'score', 'origin', 'private_nonce'}
              and private['day_jst'] == day and private['safe_report'] == dict(day_jst=day, scope=receipts.SCOPE)
              and private['origin'] == row['origin'] and type(private['score']) is dict
              and type(private['private_nonce']) is str and re.fullmatch('[a-f0-9]{32}', private['private_nonce'])
              and all(private['score'].get(key) == value for key, value in row['evaluation'].items()
                      if key != 'encrypted_score_sha256'), 'PRIVATE_SCORE')
    return receipt


def _read_at(repo, pin, code, expected, decrypt, *, synthetic_local):
    scope = receipts._pairs(expected, code)
    raw = archive.read_blob_bytes(repo, pin, _path(scope), max_bytes=codec.MAX_CIPHER_BYTES)
    if raw is None:
        return None
    payload = decrypt(raw)
    day = receipts._day(expected[0]['race_id'])
    _need(type(payload) is dict and payload.keys() == {'day_jst', 'safe_report', 'native', 'zip_base64'}
          and payload['day_jst'] == day and payload['safe_report'] == {
              'day_jst': day, 'schema': SCHEMA, 'scope_sha256': scope,
          } and type(payload['native']) is dict and payload['native'].get('pairs') == expected
          and type(payload['zip_base64']) is str
          and len(payload['zip_base64']) <= 4 * ((MAX_ARCHIVE_BYTES + 2) // 3), 'PACKET')
    return _verify(repo, pin, code, payload['native'], b64decode(payload['zip_base64'], validate=True), decrypt,
                   synthetic_local=synthetic_local)


def read_score(repo, pin, code, expected, private_pem, *, synthetic_local=False):
    """Read the original score at a pin in the already fetched official archive."""
    official._check_archive_commit(repo, pin)
    receipt = _read_at(repo, pin, code, expected, codec.verified_evidence_reader(private_pem),
                       synthetic_local=synthetic_local)
    if receipt is None:
        return None
    return dict(receipt, source='encrypted_git', score_archive_commit=pin)


def append_score(repo, packet, private_pem, *, synthetic_local=False):
    """Verify exact native bytes, fast-forward once, then restore them from Git."""
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    code = archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1]
    terms = {key: value for key, value in packet.items() if key != 'zip'}
    terms['compute'] = list(terms['compute'])
    decrypt = codec.verified_evidence_reader(private_pem)
    encrypted = None
    for _ in range(3):
        pin = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        if encrypted is None:
            receipt = _verify(repo, pin, code, terms, packet['zip'], decrypt, synthetic_local=synthetic_local)
            scope = receipt['scope_sha256']
            day = receipts._day(terms['pairs'][0]['race_id'])
            safe_report = dict(day_jst=day, schema=SCHEMA, scope_sha256=scope)
            payload = dict(day_jst=day, safe_report=safe_report, native=terms,
                           zip_base64=b64encode(packet['zip']).decode('ascii'))
            encrypted = codec.seal_evidence(payload, (repo / OWNER_PUBLIC_KEY).read_bytes(),
                                            day, terms['artifact_created_at'])
            _need(decrypt(encrypted) == payload, 'OWNER_KEY_READBACK')
        stored = _read_at(repo, pin, code, terms['pairs'], decrypt, synthetic_local=synthetic_local)
        if stored is not None:
            return dict(written=False, archive_commit=pin, score=stored)
        _ancestor(repo, terms['result_archive_commit'], pin, 'RESULT_LINEAGE')
        status, saved = archive._push_archive_files(repo, pin, {_path(scope): encrypted},
                                                    'archive(keirin): retain GORICAL humidity score')
        if status == 0:
            tip = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
            _ancestor(repo, saved, tip, 'WRITE_LINEAGE')
            readback = _read_at(repo, saved, code, terms['pairs'], decrypt, synthetic_local=synthetic_local)
            _need(readback == receipt, 'WRITE_READBACK')
            return dict(written=True, archive_commit=saved, score=receipt)
    raise ValueError('GORICAL_WEATHER_SCORE_ARCHIVE_CONCURRENT_WRITE_EXHAUSTED')
