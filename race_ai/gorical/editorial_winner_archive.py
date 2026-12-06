"""Retain owner-encrypted adjudications of fixed editorial claims by official revision."""

from collections import Counter
from hashlib import sha256
import hmac
import json
import os
import re

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from . import editorial_winner as winner, score_privacy
from .editorial_winner import audit_registered_winner
from .shadow_archive import PREFIX as GORICAL_PREFIX


PREFIX = f'{GORICAL_PREFIX}/editorial-winner'
SCHEMA = 'GORICAL_EDITORIAL_WINNER_RETAINED_V1'
REPORT_SCHEMA = 'GORICAL_EDITORIAL_WINNER_RECONCILIATION_V1'
MAX_DAYS = 16
MAX_ADJUDICATIONS = 4
MAX_RECEIPT = 8192
SCOPE = score_privacy.EDITORIAL_WINNER_METRICS_SCOPE
WORKFLOW = '.github/workflows/keirin-gorical-score.yml'
_RECEIPT_KDF_INFO = b'RACE-AI/GORICAL/editorial-winner/receipt-authentication/v1'
_TERMINAL = ('SCORED', 'HOLD_STRICT_FINISH')


def _need(condition, suffix):
    if not condition:
        raise ValueError('GORICAL_EDITORIAL_ARCHIVE_' + suffix)


def _runtime_code(repo, synthetic_local):
    _, code = archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')
    _need(archive.COMMIT.fullmatch(code), 'CODE_PIN')
    if not synthetic_local:
        runtime = {
            'GITHUB_ACTIONS': 'true',
            'GITHUB_REPOSITORY': 'haji84/RACE-AI',
            'GITHUB_REPOSITORY_ID': '1416489937',
            'GITHUB_REF': 'refs/heads/main',
            'GITHUB_REF_PROTECTED': 'true',
            'GITHUB_JOB': 'editorial-winner-reconciliation',
            'GITHUB_WORKFLOW_REF': f'haji84/RACE-AI/{WORKFLOW}@refs/heads/main',
            'GITHUB_SHA': code,
            'RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED': 'true',
        }
        _need(os.getenv('GITHUB_EVENT_NAME') in ('repository_dispatch', 'workflow_run', 'schedule', 'workflow_dispatch')
              and all(os.getenv(key) == value for key, value in runtime.items()), 'UNTRUSTED_RUNTIME')
    return code


def _ancestor(repo, old, new):
    status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', old, new, okay=True)
    _need(status == 0, 'ARCHIVE_ANCESTRY')


def _registrations(repo, code, days):
    folder = winner._REGISTRATION_DIRECTORY
    _, listing = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', code, '--', folder.as_posix())
    names = set(listing.splitlines())
    references = []
    if winner.DAY in days:
        references.append((winner.DAY, None, None))
    for path in sorted(names):
        found = re.fullmatch(re.escape(folder.as_posix()) + r'/(20[0-9]{10})\.json', path)
        if found is None:
            _need(path.endswith('.sealed.json') and path.removesuffix('.sealed.json') + '.json' in names,
                  'REGISTRY_DIRECTORY')
            continue
        race = found.group(1)
        day = f'{race[:4]}-{race[4:6]}-{race[6:8]}'
        if day in days:
            references.append((day, race, path))
    _need(all(count <= records.MAX_RACES for count in Counter(day for day, _, _ in references).values()),
          'REGISTRY_BUDGET')
    _need(not any(race == winner.RACE_ID for _, race, _ in references), 'DUPLICATE_LEGACY_REGISTRATION')
    for day, race, path in references:
        if path is not None:
            committed = archive.read_blob_bytes(repo, code, path, max_bytes=MAX_RECEIPT)
            _need(committed is not None and committed == (repo / path).read_bytes(), 'REGISTRY_CODE_PIN')
        registration, packet = winner._load_registration(repo, day, race)
        pinned = archive.read_blob_bytes(repo, code, packet.relative_to(repo).as_posix(), max_bytes=archive.MAX_BLOB_READ_BYTES)
        _need(pinned is not None and pinned == packet.read_bytes(), 'CLAIM_CODE_PIN')
        yield race, registration, sha256(pinned).hexdigest()


def _store(repo, day, pin, synthetic_local):
    return records.RecordStore(repo, day, index_commit=pin, synthetic_local=synthetic_local, reuse_owner_key=True)


def _revision(store, registration, now):
    race = registration['race_id']
    original = store.index['originals'].get(race)
    versions = store.index['results'].get(race, ())
    start = clock(registration['race_start'])
    if original is not None:
        _need(original['evidence_sha256'] == registration['original_sha256']
              and clock(original['cutoff_at']) == clock(registration['official_cutoff']), 'ORIGINAL_LINKAGE')
    if versions:
        _need(original is not None and all(clock(row['observed_at']) > start for row in versions), 'RESULT_CLOCK')
    visible = [row for row in versions if clock(row['observed_at']) < now]
    return (original, visible[-1]) if visible and now > start else None


def _paths(day, scope):
    path = f'{PREFIX}/{day}/{scope}'
    return path + '.receipt.json', path + '.sealed.json'


def _metrics_valid(state, metrics):
    _need(type(metrics) is dict and metrics.keys() == {'main_mark_hits'}, 'METRICS_FIELDS')
    hit = metrics['main_mark_hits']
    _need((state == 'HOLD_STRICT_FINISH' and hit is None)
          or (state == 'SCORED' and type(hit) is int and hit in (0, 1)), 'METRICS_STATE')


def _objects(repo, head, paths):
    receipt, ciphertext = (archive.read_blob_bytes(repo, head, path, max_bytes=MAX_RECEIPT) for path in paths)
    _need((receipt is None) == (ciphertext is None), 'INCOMPLETE_RECEIPT')
    return receipt, ciphertext


def _result_authentication_key(result_ciphertext, private):
    envelope = codec._checked_cipher(result_ciphertext)
    owner_key = codec._checked_owner_private_key(private)
    # Authenticate the original encrypted result with the pinned owner codec
    # before unwrapping its secret for this separate receipt-only purpose.
    codec._decrypt_checked_evidence(envelope, owner_key)
    content_key = owner_key.decrypt(codec._b64(envelope['rsa_oaep_sha256_wrapped_key_b64']), codec._oaep())
    return HKDF(algorithm=hashes.SHA256(), length=32,
                salt=bytes.fromhex(envelope['evidence_plaintext_sha256']),
                info=_RECEIPT_KDF_INFO).derive(content_key)


def _receipt_authentication_tag(key, receipt):
    encoded = json.dumps(receipt, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()
    return hmac.digest(key, encoded, 'sha256').hex()


def _readback(repo, head, paths, bound, private, receipt_key, *, expected=None):
    raw, ciphertext = _objects(repo, head, paths)
    _need(raw is not None and (expected is None or (raw, ciphertext) == expected), 'READBACK_BYTES')
    _, changes = archive._cmd(repo, '--no-replace-objects', 'log', '--first-parent', '-2', '--format=%H',
                              head, '--', *paths)
    _need(archive.COMMIT.fullmatch(changes), 'IMMUTABLE_PATH_HISTORY')
    _, diff = archive._cmd(repo, '--no-replace-objects', 'diff-tree', '--no-commit-id', '--name-status',
                            '--no-renames', '-r', changes)
    _need(set(diff.splitlines()) == {f'A\t{path}' for path in paths}, 'EXCLUSIVE_SCORE_WRITE')
    receipt = json.loads(raw)
    _need(type(receipt) is dict and receipt.keys() == bound.keys() | {
        'state', 'result_source_sha256', 'official_index_commit', 'code_sha', 'metrics_cipher_sha256',
        'evidence_sha256', 'receipt_authentication_tag'}, 'RECEIPT_FIELDS')
    tag = receipt.pop('receipt_authentication_tag')
    _need(type(tag) is str and re.fullmatch(r'[a-f0-9]{64}', tag)
          and hmac.compare_digest(tag, _receipt_authentication_tag(receipt_key, receipt)), 'RECEIPT_AUTHENTICATION')
    evidence = {key: value for key, value in receipt.items() if key not in ('evidence_sha256', 'metrics_cipher_sha256')}
    _need(all(receipt[key] == value for key, value in bound.items()) and receipt['state'] in _TERMINAL
          and digest(evidence) == receipt['evidence_sha256']
          and sha256(ciphertext).hexdigest() == receipt['metrics_cipher_sha256']
          and archive.COMMIT.fullmatch(receipt['official_index_commit'])
          and archive.COMMIT.fullmatch(receipt['code_sha']), 'RECEIPT_BINDING')
    checked_sha(receipt['result_source_sha256'])
    _ancestor(repo, receipt['official_index_commit'], changes)
    metrics = score_privacy.open_score_metrics(ciphertext, private, bound['day_jst'],
                                               report_ref=receipt['evidence_sha256'], scope=SCOPE)
    _metrics_valid(receipt['state'], metrics)
    return receipt['state']


def _append(repo, pin, head, registration, version, bound, report, metrics, private, receipt_key, code, now,
            synthetic_local):
    state = report['state']
    original, result_revision = version
    _need(state in _TERMINAL and report['archive_commit'] == pin
          and report['editorial_claim_sha256'] == registration['claim_sha256']
          and report['official_original_sha256'] == original['evidence_sha256']
          and report['result_revision_sha256'] == result_revision['evidence_sha256'], 'AUDIT_PIN')
    _metrics_valid(state, metrics)
    public = dict(bound, state=state, result_source_sha256=checked_sha(report['result_source_sha256']),
                  official_index_commit=pin, code_sha=code)
    evidence = digest(public)
    day = bound['day_jst']
    paths = _paths(day, bound['scope_sha256'])
    ciphertext = score_privacy.seal_score_metrics(repo, day, report_ref=evidence, scope=SCOPE,
                                                 observed_at=now.isoformat(), metrics=metrics)
    _need(len(ciphertext) < MAX_RECEIPT
          and score_privacy.open_score_metrics(ciphertext, private, day, report_ref=evidence, scope=SCOPE) == metrics,
          'METRICS_BEFORE_APPEND')
    receipt = dict(public, evidence_sha256=evidence, metrics_cipher_sha256=sha256(ciphertext).hexdigest())
    receipt['receipt_authentication_tag'] = _receipt_authentication_tag(receipt_key, receipt)
    raw = (json.dumps(receipt, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()
    for _ in range(3):
        _ancestor(repo, pin, head)
        if _objects(repo, head, paths)[0] is not None:
            return 'reused', _readback(repo, head, paths, bound, private, receipt_key), head
        if _revision(_store(repo, day, head, synthetic_local), registration, now) != version:
            return 'stale', None, head
        status, written = archive._push_archive_files(repo, head, dict(zip(paths, (raw, ciphertext), strict=True)),
                                                      'archive(keirin): retain editorial adjudication')
        after = records.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        _ancestor(repo, head, after)
        if status == 0:
            _ancestor(repo, written, after)
            return 'retained', _readback(repo, after, paths, bound, private, receipt_key, expected=(raw, ciphertext)), after
        _need(head != after, 'ARCHIVE_APPEND_REJECTED')
        head = after
    raise ValueError('GORICAL_EDITORIAL_ARCHIVE_CONCURRENT_WRITE_EXHAUSTED')


def reconcile_editorial_results(repo, pin, days, read_private, *, now, synthetic_local=False):
    """Bounded adjudication of registered claims using the existing official-score writer."""
    _need(type(pin) is str and archive.COMMIT.fullmatch(pin), 'INPUT_PIN')
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    code = _runtime_code(repo, synthetic_local)
    now = clock(now.isoformat())
    days = tuple(dict.fromkeys(checked_day(day).isoformat() for day in days))
    _need(len(days) <= MAX_DAYS, 'DAY_BUDGET')
    counts = dict(checked_days=len(days), checked_registries=0, held=0, reused=0, retained=0, deferred=0)
    private, head = None, pin
    original_stores = {}
    candidates = tuple(_registrations(repo, code, set(days))) if days else ()
    if candidates:
        head = records.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        _ancestor(repo, pin, head)
    for_scoring, for_reuse = [], []
    known_paths = {}
    for race, registration, packet_sha in candidates:
        counts['checked_registries'] += 1
        day = registration['day']
        if day not in original_stores:
            original_stores[day] = _store(repo, day, pin, synthetic_local)
        pinned = original_stores[day]
        version = _revision(pinned, registration, now)
        if version is None:
            counts['held'] += 1
            continue
        original, revision = version
        bound = dict(schema=SCHEMA, day_jst=day, registration_sha256=digest(
            dict(registration=registration, claim_cipher_sha256=packet_sha)),
            original_sha256=original['evidence_sha256'], result_revision_sha256=revision['evidence_sha256'])
        bound['scope_sha256'] = digest(bound)
        paths = _paths(day, bound['scope_sha256'])
        if day not in known_paths:
            _, listing = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only',
                                      head, '--', f'{PREFIX}/{day}')
            known_paths[day] = set(listing.splitlines())
        have = len(known_paths[day].intersection(paths))
        _need(have != 1, 'INCOMPLETE_RECEIPT')
        case = (race, registration, pinned, version, bound, paths)
        if have == 2:
            for_reuse.append(case)
        else:
            for_scoring.append(case)

    # Unscored revisions take priority so a large fixed registry can progress
    # across ordinary event retries without four old receipts blocking it.
    ready = for_scoring + for_reuse
    counts['deferred'] = max(0, len(ready) - MAX_ADJUDICATIONS)
    for position, (race, registration, pinned, version, bound, paths) in enumerate(ready[:MAX_ADJUDICATIONS]):
        day = bound['day_jst']
        is_reuse = position >= len(for_scoring)
        if not is_reuse:
            current = pinned if head == pin else _store(repo, day, head, synthetic_local)
            if _revision(current, registration, now) != version:
                counts['held'] += 1
                continue
        pinned.read_cipher(version[0])
        result_ciphertext = pinned.read_cipher(version[1])
        if private is None:
            private = read_private()
            _need(type(private) is bytes and bool(private), 'OWNER_KEY')
        receipt_key = _result_authentication_key(result_ciphertext, private)
        if is_reuse:
            counts['reused'] += 1
            counts['held'] += _readback(repo, head, paths, bound, private, receipt_key) == 'HOLD_STRICT_FINISH'
            continue
        report, metrics = audit_registered_winner(repo, pin, private, day=day, race_id=race, now=now,
                                                  synthetic_local=synthetic_local)
        action, state, head = _append(repo, pin, head, registration, version, bound, report, metrics, private,
                                      receipt_key, code, now, synthetic_local)
        if action == 'stale':
            counts['held'] += 1
        else:
            counts[action] += 1
            counts['held'] += state == 'HOLD_STRICT_FINISH'
    return dict(schema=REPORT_SCHEMA, official_index_commit=pin, code_sha=code, archive_commit=head,
                counts=counts, provider_requests=0)
