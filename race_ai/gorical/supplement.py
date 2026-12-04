"""Bind bounded P1 supplement batches to an independently attested parent."""

from datetime import timedelta
import json
import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from research.chatgpt_dt_r1.policy import checked_day, clock

from .freeze import _slot
from .official import T15
from .replay import JST
from .shadow_archive import PREFIX, frozen_slots, verify_day_records


NOTICE = 'keirin-gorical-p1-supplement-ready'
READBACK_RESERVE = timedelta(minutes=6)
_SCHEMA = 'GORICAL_P1_SUPPLEMENT_V1'
_BATCH_SCHEMA = 'GORICAL_P1_SUPPLEMENT_V2'
_BATCH_SIZE = 2
_MAX_BATCHES = 3
_SLOTS = re.compile(r'[a-f0-9]{64}')


def marker_path(run_id):
    archive.need(type(run_id) is str and archive.RUN.fullmatch(run_id), 'GORICAL_SUPPLEMENT_RUN_ID')
    return f'{PREFIX}/runs/{run_id}.supplement.json'


def origin_packet_path(run_id):
    archive.need(type(run_id) is str and archive.RUN.fullmatch(run_id), 'GORICAL_SUPPLEMENT_RUN_ID')
    return f'{PREFIX}/runs/{run_id}.github-origin.json'


def _checked_slots(slots):
    return (type(slots) is list and 1 <= len(slots) <= _BATCH_SIZE
            and all(type(slot) is str and _SLOTS.fullmatch(slot) for slot in slots)
            and sorted(set(slots)) == slots)


def checked_plan(value):
    keys = {'schema', 'parent_run', 'parent_code', 'parent_slots', 'source'}
    archive.need(type(value) is dict
                 and ((value.get('schema') == _SCHEMA and value.keys() == keys | {'slots'})
                      or (value.get('schema') == _BATCH_SCHEMA and value.keys() == keys | {'batches'}))
                 and type(value['parent_run']) is str and archive.RUN.fullmatch(value['parent_run'])
                 and type(value['parent_code']) is str and archive.COMMIT.fullmatch(value['parent_code'])
                 and _checked_slots(value['parent_slots']), 'GORICAL_SUPPLEMENT_PLAN')
    if value['schema'] == _BATCH_SCHEMA:
        batches = value['batches']
        archive.need(type(batches) is list and 2 <= len(batches) <= _MAX_BATCHES
                     and all(_checked_slots(batch) for batch in batches)
                     and all(len(batch) == _BATCH_SIZE for batch in batches[:-1]), 'GORICAL_SUPPLEMENT_BATCHES')
    else:
        archive.need(_checked_slots(value['slots']), 'GORICAL_SUPPLEMENT_PLAN')
        batches = [value['slots']]
    slots = [slot for batch in batches for slot in batch]
    archive.need(len(set(slots)) == len(slots) and not set(value['parent_slots']).intersection(slots),
                 'GORICAL_SUPPLEMENT_OVERLAPPING_SLOTS')
    source = value['source']
    archive.need(type(source) is dict and source.keys() == {'day', 'run_id', 'run_attempt', 'head_sha'}
                 and type(source['day']) is str and checked_day(source['day']).isoformat() == source['day']
                 and type(source['run_id']) is int and 1 <= source['run_id'] < 10**15
                 and type(source['run_attempt']) is int and 1 <= source['run_attempt'] < 10**9
                 and type(source['head_sha']) is str and archive.COMMIT.fullmatch(source['head_sha']),
                 'GORICAL_SUPPLEMENT_SOURCE')
    return value


def checked_notice(value):
    keys = {'day', 'parent_run', 'archive_commit'}
    archive.need(type(value) is dict and value.keys() in (keys, keys | {'batch'})
                 and type(value['day']) is str and checked_day(value['day']).isoformat() == value['day']
                 and type(value['parent_run']) is str and archive.RUN.fullmatch(value['parent_run'])
                 and type(value['archive_commit']) is str and archive.COMMIT.fullmatch(value['archive_commit']),
                 'GORICAL_SUPPLEMENT_NOTICE')
    if 'batch' in value:
        archive.need(type(value['batch']) is int and 1 <= value['batch'] <= _MAX_BATCHES,
                     'GORICAL_SUPPLEMENT_NOTICE_BATCH')
    return value


def plan(repo, pin, source, proofs, *, at):
    day = at.astimezone(JST).date().isoformat()
    if not proofs or source['day'] != day:
        return None
    store = official.RecordStore(repo, day, index_commit=pin)
    present = frozen_slots(repo, pin, day)
    earliest = at + T15 + READBACK_RESERVE
    eligible = ((clock(row['cutoff_at']), race) for race, row in store.index['originals'].items())
    slots = []
    for cutoff, race in sorted(eligible):
        if cutoff < earliest:
            continue
        slot = _slot(day, race)
        if slot in present:
            continue
        slots.append(slot)
        if len(slots) == _MAX_BATCHES * _BATCH_SIZE:
            break
    if not slots:
        return None
    parent = dict(parent_run=proofs[0]['run_id'], parent_code=proofs[0]['code_sha'],
                  parent_slots=sorted(row['slot_sha256'] for row in proofs), source=source)
    if len(slots) <= _BATCH_SIZE:
        return checked_plan(dict(parent, schema=_SCHEMA, slots=sorted(slots)))
    batches = [sorted(slots[start:start + _BATCH_SIZE]) for start in range(0, len(slots), _BATCH_SIZE)]
    return checked_plan(dict(parent, schema=_BATCH_SCHEMA, batches=batches))


def authorized_slots(repo, index, *, day, notice):
    parent = checked_notice(notice)['parent_run']
    if notice['day'] != day:
        return ()
    pin = notice['archive_commit']
    status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, index, okay=True)
    archive.need(status == 0, 'GORICAL_SUPPLEMENT_ARCHIVE_LINEAGE')
    path, packet = marker_path(parent), origin_packet_path(parent)
    _, added = archive._cmd(repo, '--no-replace-objects', 'diff-tree', '--no-commit-id', '-r', '--no-renames',
                            '--name-only', '--diff-filter=A', pin, '--', path, packet)
    archive.need(set(added.splitlines()) == {path, packet}, 'GORICAL_SUPPLEMENT_ATTEST_COMMIT')
    raw = archive.read_blob_bytes(repo, pin, path, max_bytes=8_192)
    archive.need(raw is not None, 'GORICAL_SUPPLEMENT_MARKER_MISSING')
    request = checked_plan(json.loads(raw))
    archive.need(request['parent_run'] == parent and request['source']['day'] == day,
                 'GORICAL_SUPPLEMENT_MARKER_BINDING')
    if request['schema'] == _BATCH_SCHEMA:
        ordinal = notice.get('batch')
        archive.need(ordinal is not None and ordinal <= len(request['batches']), 'GORICAL_SUPPLEMENT_MARKER_BATCH')
        slots = request['batches'][ordinal - 1]
    else:
        archive.need('batch' not in notice, 'GORICAL_SUPPLEMENT_MARKER_BATCH')
        slots = request['slots']
    proven = [proof for _, _, proof in verify_day_records(repo, pin, day, slots=tuple(request['parent_slots']))]
    archive.need({proof['slot_sha256'] for proof in proven} == set(request['parent_slots'])
                 and all(proof['run_id'] == parent and proof['code_sha'] == request['parent_code'] for proof in proven),
                 'GORICAL_SUPPLEMENT_PARENT_ORIGIN')
    return tuple(slots)
