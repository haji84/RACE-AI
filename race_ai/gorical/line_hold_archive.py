"""Retain witnessed line-hold forecasts separately from ordinary GORICAL originals."""

from dataclasses import replace
import json
import re

from race_ai import keirin_github_origin_evidence as origin
from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, digest
from scripts import keirin_gorical_line_hold_shadow as native

from . import line_contest_study as contest_study
from .shadow_archive import PREFIX as GORICAL_PREFIX


PREFIX = f'{GORICAL_PREFIX}/line-hold-prospective'
SCHEMA = 'GORICAL_RETAINED_LINE_HOLD_PROSPECTIVE_ORIGIN_V1'
ATTEST_POLICY = replace(native.POLICY, producer_job_name='attest', producer_report_member='origin.json',
                        producer_artifact_name='gorical-line-hold-origin-{run_id}',
                        producer_archive_members=('origin.json',))
_ROLES = ('producer', 'readback', 'attest')
_META_FIELDS = {
    'run': ('id', 'url', 'head_sha', 'head_branch', 'event', 'path', 'run_attempt', 'created_at', 'status', 'conclusion'),
    'job': ('id', 'run_id', 'url', 'run_url', 'head_sha', 'head_branch', 'name', 'status', 'conclusion',
            'run_attempt', 'runner_id', 'started_at', 'completed_at'),
    'artifact': ('id', 'url', 'archive_download_url', 'name', 'created_at', 'digest', 'expired'),
}
_PRODUCER_COUNTS = {
    'prepared_races', 'source_cards_verified', 'source_registry_held', 'source_cards_held', 'forecast_holds',
    'provider_source_requests', 'target_result_reads', 'strict_history_races', 'history_backed_forecasts',
}
_PRODUCER_FIELDS = _PRODUCER_COUNTS | {
    'schema', 'scope', 'day_jst', 'index_commit', 'source_run_id', 'model_version', 'code_commit',
    'producer_run_id', 'slots', 'evidence_sha256', 'metrics_cipher_sha256',
}
_READER_FIELDS = {'schema', 'day_jst', 'producer_evidence_sha256', 'metrics_cipher_sha256', 'slots'}


def _need(ok, reason):
    if not ok:
        raise ValueError('GORICAL_LINE_HOLD_ARCHIVE_' + reason)


def _run_folder(run_id):
    _need(type(run_id) is str and archive.RUN.fullmatch(run_id), 'RUN_ID')
    return f'{PREFIX}/runs/{run_id}'


def _json(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def _metadata(packet):
    kept = {key: {field: packet[key][field] for field in names if field in packet[key]}
            for key, names in _META_FIELDS.items()}
    for name in ('repository', 'head_repository'):
        kept['run'][name] = {key: packet['run'][name][key] for key in ('id', 'full_name')}
    if packet['run']['event'] == 'repository_dispatch':
        kept['run']['actor'] = {key: packet['run']['actor'][key] for key in ('id', 'login', 'type')}
    kept['artifact']['workflow_run'] = {
        key: packet['artifact']['workflow_run'][key]
        for key in ('id', 'repository_id', 'head_repository_id', 'head_branch', 'head_sha')
    }
    return kept


def _verified(packets, run_id, code_sha):
    event = packets['producer']['run']['event']
    for packet in packets.values():
        run, job, artifact = (packet[name] for name in ('run', 'job', 'artifact'))
        _need(all(type(row.get(key)) is int and row[key] == expected for row, key, expected in (
            (run, 'id', int(run_id)), (run, 'run_attempt', 1), (job, 'run_attempt', 1)))
              and run['status'] == 'completed' and run['conclusion'] == 'success'
              and run['head_sha'] == code_sha and run['event'] == event and native.trusted_run_event(run)
              and artifact['expired'] is False, 'RUN')
    first = origin._bundle(packets['producer'], role='producer', policy=native.POLICY)
    first['artifact_created_at'] = origin._time(packets['producer']['artifact']['created_at'])
    second = origin._bundle(packets['readback'], role='readback', policy=native.POLICY)
    third = origin._bundle(packets['attest'], role='producer', policy=ATTEST_POLICY)
    _need(len({item['job_id'] for item in (first, second, third)}) == 3
          and len({item['artifact_id'] for item in (first, second, third)}) == 3
          and second['completed_at'] <= third['started_at'], 'ATTEST_LINEAGE')
    prepared, reader = first['report'], second['report']
    _need(prepared.keys() == _PRODUCER_FIELDS
          and _READER_FIELDS <= reader.keys() <= _READER_FIELDS | {'contest_study_sha256'}
          and all(type(prepared[key]) is int and prepared[key] >= 0 for key in _PRODUCER_COUNTS)
          and type(prepared['model_version']) is str
          and re.fullmatch(r'gorical-[a-z0-9.\-]{1,56}', prepared['model_version'])
          and prepared['source_cards_verified'] == prepared['prepared_races'] + prepared['forecast_holds']
          and prepared['history_backed_forecasts'] <= prepared['prepared_races'], 'REPORT_FIELDS')
    if 'contest_study_sha256' in reader:
        _need(reader['contest_study_sha256'] == contest_study.STUDY_SHA256, 'CONTEST_STUDY_PROOF')
    proof = native._attest(first, second, code_sha, run_id)
    _need(_json(proof) == _json(third['report']), 'ATTEST_PROOF')
    return proof, native._verified_slots(first, second), first['members'][native.CIPHER]


def _slot_ref(day, run_id, row, evidence):
    slot = checked_sha(row['slot_sha256'])
    path = f'{PREFIX}/{day}/{slot}.origin.json'
    return path, _json(dict(schema=SCHEMA, day_jst=day, run_id=run_id, slot_sha256=slot,
                            cutoff_at=row['cutoff_at'], evidence_sha256=evidence))


def retained_slots(repo, pin, day):
    """Find slots that already have an immutable research origin on the pinned archive."""
    folder = f'{PREFIX}/{checked_day(day).isoformat()}/'
    _, files = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', pin, '--', folder)
    paths = files.splitlines()
    matches = [re.fullmatch(re.escape(folder) + r'([a-f0-9]{64})\.origin\.json', path) for path in paths]
    _need(len(paths) <= official.MAX_RACES and all(matches), 'RETAINED_SLOT_TREE')
    return frozenset(match[1] for match in matches)


def _check_official_input(repo, pin, proof):
    status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                             proof['index_commit'], pin, okay=True)
    _need(status == 0, 'OFFICIAL_INPUT_ANCESTRY')


def _read_at(repo, pin, run_id):
    folder = _run_folder(run_id)
    raw = archive.read_blob_bytes(repo, pin, f'{folder}/manifest.json', max_bytes=65_536)
    if raw is None:
        _, remnants = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', pin, '--', f'{folder}/')
        _need(not remnants, 'INCOMPLETE_RUN')
        return None
    document = origin._json_report(raw)
    required = {'schema', 'day_jst', 'run_id', 'code_sha', 'packets', 'evidence_sha256'}
    _need(type(document) is dict and document.keys() == required and document['schema'] == SCHEMA
          and document['run_id'] == run_id and type(document['code_sha']) is str
          and archive.COMMIT.fullmatch(document['code_sha']) and type(document['packets']) is dict
          and document['packets'].keys() == set(_ROLES), 'MANIFEST')
    day = checked_day(document['day_jst']).isoformat()
    evidence = document['evidence_sha256']
    _need(digest({key: value for key, value in document.items() if key != 'evidence_sha256'}) == evidence, 'MANIFEST_HASH')
    packets = {}
    for role in _ROLES:
        packet = document['packets'][role]
        _need(type(packet) is dict and packet.keys() == _META_FIELDS.keys()
              and all(type(section) is dict for section in packet.values())
              and _metadata(packet) == packet, 'MANIFEST_FIELDS')
        packets[role] = dict(packet, archive_bytes=archive.read_blob_bytes(
            repo, pin, f'{folder}/{role}.zip', max_bytes=origin.MAX_ARCHIVE_BYTES + 1))
    proof, slots, cipher = _verified(packets, run_id, document['code_sha'])
    _need(slots and day == proof['day_jst'], 'RESTORED_ORIGIN')
    _check_official_input(repo, pin, proof)
    for row in slots:
        path, expected = _slot_ref(day, run_id, row, evidence)
        _need(archive.read_blob_bytes(repo, pin, path, max_bytes=4096) == expected, 'SLOT_BINDING')
    return dict(run_id=run_id, day_jst=day, archive_commit=pin, evidence_sha256=evidence,
                proof=proof, verified_slots=slots, forecast_cipher=cipher)


def read_prospective_origin(repo, pin, run_id, *, synthetic_local=False):
    """Reauthenticate the immutable archived artifact trio without private key or Actions access."""
    _run_folder(run_id)
    _need(type(pin) is str and archive.COMMIT.fullmatch(pin), 'PIN')
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
    official._check_archive_commit(repo, pin)
    return _read_at(repo, pin, run_id)


def retain_prospective_origin(repo, run_id, *, expected_code_sha, client=None, synthetic_local=False):
    """Acquire three genuine first-attempt artifacts and atomically retain accepted slots once."""
    folder = _run_folder(run_id)
    _need(type(expected_code_sha) is str and archive.COMMIT.fullmatch(expected_code_sha), 'CODE')
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    head = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
    existing = _read_at(repo, head, run_id)
    if existing is not None:
        _need(existing['proof']['code_commit'] == expected_code_sha, 'RUN_ALREADY_RETAINED')
        return dict(run_id=run_id, day_jst=existing['day_jst'], archive_commit=head,
                    state='RETAINED_PROSPECTIVE_LINE_HOLD_ORIGIN', accepted_slots=len(existing['verified_slots']),
                    evidence_sha256=existing['evidence_sha256'], written=False)
    client = GitHubEvidenceClient() if client is None else client
    pair = client.read_run_bundle(run_id, policy=native.POLICY, attempt=1)
    attest = client.read_run_bundle(run_id, policy=ATTEST_POLICY, attempt=1, producer_only=True)
    packets = dict(producer=pair['producer'], readback=pair['readback'], attest=attest['producer'])
    proof, slots, _ = _verified(packets, run_id, expected_code_sha)
    day = proof['day_jst']
    body = dict(schema=SCHEMA, run_id=run_id, code_sha=expected_code_sha, day_jst=day,
                packets={role: _metadata(packet) for role, packet in packets.items()})
    evidence = digest(body)
    result = dict(run_id=run_id, day_jst=day, accepted_slots=0, evidence_sha256=evidence, written=False)
    if not slots:
        return dict(result, archive_commit=None, state='HELD_NO_VERIFIED_PRE_CUTOFF_FORECASTS')
    refs = dict(_slot_ref(day, run_id, row, evidence) for row in slots)
    files = {f'{folder}/{role}.zip': packet['archive_bytes'] for role, packet in packets.items()}
    files[f'{folder}/manifest.json'] = _json(dict(body, evidence_sha256=evidence))
    files.update(refs)
    retained = dict(result, state='RETAINED_PROSPECTIVE_LINE_HOLD_ORIGIN', accepted_slots=len(slots))
    for attempt in range(3):
        if attempt:
            head = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
            existing = _read_at(repo, head, run_id)
            if existing is not None:
                _need(existing['evidence_sha256'] == evidence, 'RUN_ALREADY_RETAINED')
                return dict(retained, archive_commit=head)
        _check_official_input(repo, head, proof)
        if any(archive.read_blob_bytes(repo, head, path, max_bytes=4096) is not None for path in refs):
            return dict(result, archive_commit=head, state='HELD_CONFLICTING_FIRST_RETAINED_SLOT')
        status, pushed = archive._push_archive_files(repo, head, files, 'archive(keirin): witnessed GORICAL line-hold forecasts')
        if status == 0:
            checked = read_prospective_origin(repo, pushed, run_id, synthetic_local=synthetic_local)
            _need(checked is not None and checked['evidence_sha256'] == evidence, 'ATOMIC_READBACK')
            return dict(retained, archive_commit=pushed, written=True)
    raise archive.GitCipherArchiveError('GORICAL_LINE_HOLD_ARCHIVE_CONCURRENT_APPEND_EXHAUSTED')
