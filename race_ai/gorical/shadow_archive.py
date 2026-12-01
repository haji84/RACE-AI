"""Create-once storage of GORICAL encrypted P1 records in the existing Git archive."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.keirin_official_run_history import MAX_CIPHER_BYTES, _checked_cipher
from research.chatgpt_dt_r1.policy import checked_day, clock, digest

from .official import T15
from .origin import checked_row, evidence_report, restore_server_evidence
from .replay import JST

PREFIX = 'state/keirin/gorical/v1'
RECEIPT = 'GORICAL_SHADOW_GIT_RECEIPT_V1'


def _paths(slot, day):
    archive.need(isinstance(slot, str) and archive.SHA.fullmatch(slot), 'GORICAL_BAD_SLOT')
    stem = f'{PREFIX}/{checked_day(day).isoformat()}/{slot}'
    return stem + '.sealed.json', stem + '.receipt.json'


def _now():
    return datetime.now(timezone.utc)


def _read_at(repo, head, slot, day):
    cipher_path, ref_path = _paths(slot, day)
    raw = archive.read_blob_bytes(repo, head, cipher_path, max_bytes=MAX_CIPHER_BYTES)
    ref = archive.read_blob_bytes(repo, head, ref_path, max_bytes=16_384)
    archive.need((raw is None) == (ref is None), 'GORICAL_ARCHIVE_PAIR_INCOMPLETE')
    if raw is None:
        return None
    receipt = json.loads(ref)
    archive.need(
        type(receipt) is dict and set(receipt) == {'schema', 'object', 'producer_run_id', 'code_commit'} and
        receipt['schema'] == RECEIPT and archive.RUN.fullmatch(receipt['producer_run_id']) and
        archive.COMMIT.fullmatch(receipt['code_commit']), 'GORICAL_ARCHIVE_RECEIPT_INVALID')
    row = checked_row(receipt['object'])
    archive.need(row['slot_sha256'] == slot and sha256(raw).hexdigest() == row['cipher_sha256'],
                 'GORICAL_ARCHIVE_CIPHER_BINDING')
    archive.need(_checked_cipher(raw)['day_jst'] == day, 'GORICAL_ARCHIVE_ENVELOPE_DAY')
    return raw, receipt


def _day(row):
    return clock(row['cutoff_at']).astimezone(JST).date().isoformat()


def frozen_slots(repo, pin, day):
    prefix = f'{PREFIX}/{checked_day(day).isoformat()}/'
    _, files = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', pin, '--', prefix)
    groups = {'sealed': set(), 'receipt': set(), 'origin': set()}
    for name in files.splitlines():
        match = re.fullmatch(re.escape(prefix) + r'([0-9a-f]{64})\.(sealed|receipt|origin)\.json', name)
        archive.need(match is not None, 'GORICAL_ARCHIVE_FOREIGN_FILE')
        slot, kind = match.groups()
        groups[kind].add(slot)
    archive.need(groups['sealed'] == groups['receipt'] and groups['origin'] <= groups['sealed'],
                 'GORICAL_ARCHIVE_PAIR_INCOMPLETE')
    return groups['sealed']


def _run_manifest_path(run_id):
    archive.need(type(run_id) is str and archive.RUN.fullmatch(run_id), 'GORICAL_ARCHIVE_RUN_REQUIRED')
    return f'{PREFIX}/runs/{run_id}.json'


def resume_same_run(repo, head, day, *, run_id, code_commit, now=_now):
    """Recover a first ciphertext whose producer manifest was interrupted."""
    cached = archive.read_blob_bytes(repo, head, _run_manifest_path(run_id), max_bytes=16_384)
    if cached is None:
        return []
    run = json.loads(cached)
    archive.need(run['run_id'] == run_id and run['code_commit'] == code_commit and run['day_jst'] == day,
                 'GORICAL_ARCHIVE_RESUME_IDENTITY')
    rows = []
    for row in evidence_report('producer', run['rows'], head)['rows']:
        slot = row['slot_sha256']
        if now() <= clock(row['cutoff_at']) - T15 and archive.read_blob_bytes(
                repo, head, f'{PREFIX}/{day}/{slot}.origin.json', max_bytes=16_384) is None:
            entry = _read_at(repo, head, slot, day)
            archive.need(entry is not None and entry[1]['object'] == row and entry[1]['producer_run_id'] == run_id
                         and entry[1]['code_commit'] == code_commit, 'GORICAL_ARCHIVE_RESUME_BINDING')
            rows.append(row)
    return rows


def append_first(repo, records, *, run_id, code_commit, now=_now, synthetic_local=False):
    """Publish only a first ciphertext per slot. Retry Git contention without force."""
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    archive.need(type(run_id) is str and archive.RUN.fullmatch(run_id) and
                 type(code_commit) is str and archive.COMMIT.fullmatch(code_commit) and
                 1 <= len(records) <= 32, 'GORICAL_ARCHIVE_RUN_REQUIRED')
    plan = {}
    for row, raw in records:
        row = checked_row(row)
        slot = row['slot_sha256']
        archive.need(slot not in plan and type(raw) is bytes and 0 < len(raw) <= MAX_CIPHER_BYTES and
                     sha256(raw).hexdigest() == row['cipher_sha256'], 'GORICAL_ARCHIVE_CIPHER_BINDING')
        archive.need(_checked_cipher(raw)['day_jst'] == _day(row), 'GORICAL_ARCHIVE_ENVELOPE_DAY')
        plan[slot] = raw, dict(schema=RECEIPT, object=row, producer_run_id=run_id, code_commit=code_commit)
    for _ in range(3):
        head = official.fetch_partial_head(repo, synthetic_local=synthetic_local, with_ancestry=True)
        selected, skipped, files = [], 0, {}
        for slot, (raw, receipt) in plan.items():
            row = receipt['object']
            day = _day(row)
            if _read_at(repo, head, slot, day) is not None or now() > clock(row['cutoff_at']) - T15:
                skipped += 1
                continue
            cipher_path, ref_path = _paths(slot, day)
            files[cipher_path] = raw
            files[ref_path] = (json.dumps(receipt, sort_keys=True, separators=(',', ':')) + '\n').encode()
            selected.append(receipt['object'])
        if not selected:
            return dict(archived=[], preserved_or_late=skipped, write_commit=None)
        manifest = _run_manifest_path(run_id)
        if archive.read_blob_bytes(repo, head, manifest, max_bytes=16_384) is not None:
            return dict(archived=[], preserved_or_late=len(records), write_commit=None)
        days = {_day(row) for row in selected}
        archive.need(len(days) == 1, 'GORICAL_ARCHIVE_RUN_DAY_MISMATCH')
        body = dict(run_id=run_id, code_commit=code_commit, day_jst=next(iter(days)), rows=selected)
        files[manifest] = (json.dumps(body, sort_keys=True, separators=(',', ':')) + '\n').encode()
        status, pushed = archive._push_archive_files(repo, head, files, 'archive(keirin): GORICAL P1 ciphertexts')
        if status == 0:
            return dict(archived=selected, preserved_or_late=skipped, write_commit=pushed)
    raise archive.GitCipherArchiveError('GORICAL_ARCHIVE_CONCURRENT_WRITE_EXHAUSTED')


def read_first(repo, pin, rows, *, run_id, code_commit, synthetic_local=False):
    """Independently restore the pinned writer revision and exact receipt bytes."""
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    archive.need(type(pin) is str and archive.COMMIT.fullmatch(pin), 'GORICAL_ARCHIVE_WRITE_PIN_REQUIRED')
    head = official.fetch_partial_head(repo, synthetic_local=synthetic_local, with_ancestry=True)
    status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, head, okay=True)
    archive.need(status == 0, 'GORICAL_ARCHIVE_WRITE_OUTSIDE_CURRENT_HISTORY')
    for row in evidence_report('producer', rows, pin)['rows']:
        found = _read_at(repo, pin, row['slot_sha256'], _day(row))
        archive.need(found is not None, 'GORICAL_ARCHIVE_CIPHER_MISSING')
        raw, receipt = found
        archive.need(
            receipt['object'] == row and receipt['producer_run_id'] == run_id and
            receipt['code_commit'] == code_commit, 'GORICAL_ARCHIVE_READBACK_BINDING')
        yield row, raw

def append_verified_origins(repo, pin, proofs, *, run_id, code_commit, server_evidence=None,
                            synthetic_local=False):
    """Preserve server receipts beyond Actions artifact retention."""
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    rows = [checked_row({key: proof[key] for key in ('slot_sha256', 'cipher_sha256', 'cutoff_at', 'archive_commit')})
            for proof in proofs]
    files = {}
    archive.need(synthetic_local or server_evidence is not None, 'GORICAL_ARCHIVE_SERVER_EVIDENCE_REQUIRED')
    if server_evidence is not None:
        restored = restore_server_evidence(server_evidence)
        archive.need(all(packet['run']['id'] == int(run_id) and packet['run']['head_sha'] == code_commit
                         for packet in restored.values()), 'GORICAL_ARCHIVE_SERVER_PROOF_MISMATCH')
        archive.need(all(proof['server_evidence_sha256'] == digest(server_evidence) for proof in proofs),
                     'GORICAL_ARCHIVE_SERVER_PROOF_HASH_MISMATCH')
        evidence_path = f'{PREFIX}/runs/{run_id}.github-origin.json'
        files[evidence_path] = (json.dumps(server_evidence, sort_keys=True, separators=(',', ':')) + '\n').encode()
    for (row, _), proof in zip(read_first(repo, pin, rows, run_id=run_id, code_commit=code_commit,
                                          synthetic_local=synthetic_local),
                               sorted(proofs, key=lambda item: item['slot_sha256']), strict=True):
        payload = {key: value for key, value in proof.items() if key != 'evidence_sha256'}
        archive.need(proof['schema'] == 'GORICAL_PRE_CUTOFF_ORIGIN_V1' and proof['run_id'] == run_id and
                     proof['code_sha'] == code_commit and proof['archive_revision'] == pin and digest(payload) == proof['evidence_sha256'],
                     'GORICAL_ARCHIVE_ORIGIN_PROOF_MISMATCH')
        path = f"{PREFIX}/{_day(row)}/{row['slot_sha256']}.origin.json"
        files[path] = (json.dumps(proof, sort_keys=True, separators=(',', ':')) + '\n').encode()
    for _ in range(3):
        head = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        status, _ = archive._cmd(repo, 'merge-base', '--is-ancestor', pin, head, okay=True)
        archive.need(status == 0, 'GORICAL_ARCHIVE_WRITE_OUTSIDE_CURRENT_HISTORY')
        pending = {}
        for path, content in files.items():
            old = archive.read_blob_bytes(repo, head, path, max_bytes=131_072)
            if old is None:
                pending[path] = content
            else:
                archive.need(old == content, 'GORICAL_ARCHIVE_ORIGIN_ALREADY_FROZEN')
        if not pending:
            return head
        status, revision = archive._push_archive_files(repo, head, pending, 'archive(keirin): GORICAL P1 origin receipts')
        if status == 0:
            return revision
    raise archive.GitCipherArchiveError('GORICAL_ARCHIVE_CONCURRENT_WRITE_EXHAUSTED')
