"""Create-once storage of GORICAL encrypted P1 records in the existing Git archive."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from math import isfinite
import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.keirin_official_run_history import MAX_CIPHER_BYTES, _checked_cipher
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from .official import T15
from .origin import checked_row, evidence_report, restore_server_evidence
from .pairing import ARMS as _MATCHED_ARMS
from .replay import JST

PREFIX = 'state/keirin/gorical/v1'
RECEIPT = 'GORICAL_SHADOW_GIT_RECEIPT_V1'
_ORDERED_MC_REVIEW_SCHEMA = 'GORICAL_ORDERED_MC_PROSPECTIVE_RETAINED_V1'
_ORDERED_MC_PRIVATE_REVIEW_SCHEMA = 'GORICAL_ORDERED_MC_PROSPECTIVE_RETAINED_V2'
_ORDERED_MC_PUBLIC_REPORT_SCHEMA = 'GORICAL_ORDERED_MC_PROSPECTIVE_PUBLIC_V2'
_ORDERED_MC_REVIEW_BYTES = 32_768
_MATCHED_REVIEW_SCHEMA = 'GORICAL_MATCHED_PERIOD_RETAINED_V1'
_MATCHED_REVIEW_BYTES = 32_768
_MATCHED_DAY_STATUSES = {'MATCHED_PROSPECTIVE_MODELS_SCORED', 'HELD_OFFICIAL_RESULTS_FOR_MATCHED_ORIGINALS',
                         'HELD_MATCHED_OFFICIAL_INPUT_VERIFICATION', 'HELD_MATCHED_INPUT_AND_CUTOFF_ORIGINALS_REQUIRED'}
_MATCHED_RESULT_HOLDS = {'official_result_archive_or_admission_held', 'official_original_mismatch',
                         'official_result_unavailable', 'official_revision_mismatch',
                         'normal_official_result_unavailable', 'forecast_distribution_held'}
_MATCHED_ORIGIN_HOLDS = {'KeyError', 'TypeError', 'ValueError', 'GitCipherArchiveError', 'PolicyError', 'JSONDecodeError',
                         'OriginEvidenceError', 'OfficialRunHistoryError'}
_MATCHED_PERIOD_INVALID = 'GORICAL_MATCHED_PERIOD_REVIEW_REPORT'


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

def _origin_evidence_path(proof):
    owner = proof['readback_retry']['run_id'] if 'readback_retry' in proof else proof['run_id']
    _run_manifest_path(owner)
    return f'{PREFIX}/runs/{owner}.github-origin.json'


def append_verified_origins(repo, pin, proofs, *, run_id, code_commit, server_evidence=None,
                            synthetic_local=False, supplement_plan=None, allow_readback_retry=False):
    """Preserve server receipts beyond Actions artifact retention."""
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    rows = [checked_row({key: proof[key] for key in ('slot_sha256', 'cipher_sha256', 'cutoff_at', 'archive_commit')})
            for proof in proofs]
    files = {}
    archive.need(synthetic_local or server_evidence is not None, 'GORICAL_ARCHIVE_SERVER_EVIDENCE_REQUIRED')
    archive.need(not allow_readback_retry or (proofs and server_evidence is not None and supplement_plan is None),
                 'GORICAL_ARCHIVE_RETRY_EVIDENCE_REQUIRED')
    if server_evidence is not None:
        restored = restore_server_evidence(server_evidence)
        original = restored['producer']['run']
        archive.need(original['id'] == int(run_id) and original['head_sha'] == code_commit
                     and (allow_readback_retry or restored['readback']['run']['id'] == int(run_id)
                          and restored['readback']['run']['head_sha'] == code_commit),
                     'GORICAL_ARCHIVE_SERVER_PROOF_MISMATCH')
        wire_sha = digest(server_evidence)
        archive.need(all(proof['server_evidence_sha256'] == wire_sha for proof in proofs),
                     'GORICAL_ARCHIVE_SERVER_PROOF_HASH_MISMATCH')
        evidence_path = _origin_evidence_path(proofs[0]) if allow_readback_retry else f'{PREFIX}/runs/{run_id}.github-origin.json'
        files[evidence_path] = (json.dumps(server_evidence, sort_keys=True, separators=(',', ':')) + '\n').encode()
    if supplement_plan is not None:
        from .supplement import checked_plan, marker_path

        checked = checked_plan(supplement_plan)
        archive.need(server_evidence is not None and checked['parent_run'] == run_id
                     and checked['parent_code'] == code_commit
                     and checked['parent_slots'] == sorted(row['slot_sha256'] for row in rows)
                     and all(_day(row) == checked['source']['day'] for row in rows)
                     and all(packet['run']['event'] == 'workflow_run' and packet['run']['run_attempt'] == 1
                             for packet in restored.values()), 'GORICAL_SUPPLEMENT_ATTEST_BINDING')
        files[marker_path(run_id)] = (json.dumps(checked, sort_keys=True, separators=(',', ':')) + '\n').encode()
    for (row, raw), proof in zip(read_first(repo, pin, rows, run_id=run_id, code_commit=code_commit,
                                          synthetic_local=synthetic_local),
                               sorted(proofs, key=lambda item: item['slot_sha256']), strict=True):
        payload = {key: value for key, value in proof.items() if key != 'evidence_sha256'}
        archive.need(proof['schema'] == 'GORICAL_PRE_CUTOFF_ORIGIN_V1' and proof['run_id'] == run_id and
                     proof['code_sha'] == code_commit and proof['archive_revision'] == pin
                     and allow_readback_retry == ('readback_retry' in proof)
                     and digest(payload) == proof['evidence_sha256'],
                     'GORICAL_ARCHIVE_ORIGIN_PROOF_MISMATCH')
        if allow_readback_retry:
            from .origin import verify_shadow_origin

            replayed = verify_shadow_origin(row, raw_cipher=raw, expected_run_id=run_id, expected_code_sha=code_commit,
                archive_revision=pin, producer=restored['producer'], readback=restored['readback'], allow_readback_retry=True)
            replayed.pop('evidence_sha256')
            archive.need(_origin_evidence_path(proof) == evidence_path and
                         dict(replayed, server_evidence_sha256=wire_sha) == payload, 'GORICAL_ARCHIVE_RETRY_PROOF_MISMATCH')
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


def _origin_paths(repo, pin, day):
    day = checked_day(day).isoformat()
    _, paths = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', pin, '--', f'{PREFIX}/{day}/')
    return [path for path in paths.splitlines() if path.endswith('.origin.json')]


def prefetch_day_record_blobs(repo, pin, day, *, slots=None):
    """Warm exact day objects and return plausible slots, without admitting any record."""
    try:
        if type(pin) is not str or archive.COMMIT.fullmatch(pin) is None:
            return
        if (archive._cmd(repo, 'config', '--local', '--type=bool', '--get', 'remote.origin.promisor', okay=True)
                != (0, 'true')
                or archive._cmd(repo, 'config', '--local', '--get', 'remote.origin.partialclonefilter', okay=True)
                != (0, 'blob:none')):
            return
        repo = archive._remote(repo, synthetic_local=False)
        prefix = f'{PREFIX}/{checked_day(day).isoformat()}/'
        origin_path = re.compile(re.escape(prefix) + r'([0-9a-f]{64})\.origin\.json')
        origins, paths = {}, set()
        for path in _origin_paths(repo, pin, day):
            if (match := origin_path.fullmatch(path)) is not None:
                slot = match[1]
                if slots is not None and slot not in slots:
                    continue
                origins[path] = slot
                paths.update((path, *_paths(slot, day)))
        if not paths or archive.prefetch_pinned_blobs(repo, pin, paths, (prefix,)) != 'PINNED_BATCH_FETCHED':
            return

        manifests, warmed_slots = set(), set()
        for path, slot in origins.items():
            try:
                proof = json.loads(archive.read_blob_bytes(repo, pin, path, max_bytes=16_384))
                run = proof['run_id']
                if (type(run) is str and archive.RUN.fullmatch(run)
                        and proof['schema'] == 'GORICAL_PRE_CUTOFF_ORIGIN_V1'
                        and proof['slot_sha256'] == slot and _day(proof) == day
                        and digest({key: value for key, value in proof.items() if key != 'evidence_sha256'})
                        == proof['evidence_sha256']):
                    manifests.add(_origin_evidence_path(proof))
                    warmed_slots.add(slot)
            except (KeyError, OSError, OverflowError, RecursionError, TypeError, ValueError):
                continue
        if manifests:
            archive.prefetch_pinned_blobs(repo, pin, manifests, tuple(sorted(manifests)))
        return frozenset(warmed_slots)
    except (OSError, TypeError, ValueError):
        # The ordinary verifier owns reads and decisions even after a bulk read fails.
        return


def verify_day_records(repo, pin, day, *, holds=None, synthetic_local=False, slots=None):
    """Replay each durable server-origin proof before admitting its frozen ciphertext."""
    from .origin import verify_shadow_origin

    repo = archive._remote(repo, synthetic_local=synthetic_local)
    saved_packets, ancestors = {}, {}
    paths = _origin_paths(repo, pin, day)
    if slots is not None:
        admitted_paths = {_paths(slot, day)[0].removesuffix('.sealed.json') + '.origin.json' for slot in slots}
        paths = [path for path in paths if path in admitted_paths]
    for path in paths:
        try:
            raw_proof = archive.read_blob_bytes(repo, pin, path, max_bytes=16_384)
            proof = json.loads(raw_proof)
            claimed = {key: value for key, value in proof.items() if key != 'evidence_sha256'}
            archive.need(digest(claimed) == proof['evidence_sha256'], 'GORICAL_ARCHIVED_ORIGIN_DIGEST')
            row = checked_row({key: proof[key] for key in ('slot_sha256', 'cipher_sha256', 'cutoff_at', 'archive_commit')})
            slot, run, revision, code = row['slot_sha256'], proof['run_id'], proof['archive_revision'], proof['code_sha']
            archive.need(_day(row) == day and path == f'{PREFIX}/{day}/{slot}.origin.json' and
                         type(revision) is str and archive.COMMIT.fullmatch(revision), 'GORICAL_ARCHIVED_ORIGIN_PATH')
            if revision not in ancestors:
                status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', revision, pin, okay=True)
                ancestors[revision] = status == 0
            archive.need(ancestors[revision], 'GORICAL_ARCHIVED_ORIGIN_WRITE_ANCESTRY')
            first = _read_at(repo, revision, slot, day)
            archive.need(first is not None and first[1]['object'] == row and first[1]['producer_run_id'] == run and
                         first[1]['code_commit'] == code, 'GORICAL_ARCHIVED_ORIGIN_BINDING')
            evidence_path = _origin_evidence_path(proof)
            if evidence_path not in saved_packets:
                data = archive.read_blob_bytes(repo, pin, evidence_path, max_bytes=131_072)
                retained = json.loads(data)
                saved_packets[evidence_path] = digest(retained), restore_server_evidence(retained)
            wire_sha, packets = saved_packets[evidence_path]
            replayed = verify_shadow_origin(row, raw_cipher=first[0], expected_run_id=run, expected_code_sha=code,
                archive_revision=revision, producer=packets['producer'], readback=packets['readback'],
                allow_readback_retry='readback_retry' in proof)
            replayed.pop('evidence_sha256')
            archive.need(dict(replayed, server_evidence_sha256=wire_sha) == claimed,
                         'GORICAL_ARCHIVED_ORIGIN_PROOF_CHANGED')
        except (KeyError, TypeError, ValueError) as error:
            if holds is None:
                raise
            holds[type(error).__name__] += 1
        else:
            yield row, first[0], proof


PUBLIC_SCORE_SCHEMA = 'GORICAL_OFFICIAL_SHADOW_SCORE_PUBLIC_V2'
FIRST_HOME_REVIEW_SCOPE = 'APPROVED_FIRST_HOME_OBSERVATION_RESEARCH'
_PUBLIC_SCORE_SCOPE = 'INDEPENDENT_PRE_CUTOFF_ORIGINALS_WITH_AUTHENTICATED_OFFICIAL_RESULTS'
_PUBLIC_SCORE_COUNTS = {
    'records_read', 'verified_originals', 'scored', 'result_revisions_in_index', 'revised_result_slots',
    'duplicate_records_ignored', 'back_leader_scored', 'held_verified_originals',
}
_PUBLIC_SCORE_HOLDS = {
    'origin_or_cipher_held', 'conflicting_verified_slot', 'official_result_archive_or_admission_held',
    'official_original_mismatch', 'official_result_unavailable', 'official_revision_mismatch',
    'normal_official_result_unavailable', 'forecast_distribution_held',
}
_PUBLIC_COMPARISON_STATUS = {
    'HELD_MATCHED_INPUT_AND_CUTOFF_ORIGINALS_REQUIRED', 'MATCHED_PROSPECTIVE_MODELS_SCORED',
    'HELD_OFFICIAL_RESULTS_FOR_MATCHED_ORIGINALS', 'HELD_MATCHED_OFFICIAL_INPUT_VERIFICATION',
}
_PUBLIC_COMPARISON_PROOF = 'INDEPENDENT_ORIGINALS_AT_THE_SAME_INFORMATION_CLOCK_AND_INPUT_COHORT'
_PUBLIC_SCORE_RECEIPT = 'GORICAL_SCORE_PROVENANCE_V2'
_FIRST_HOME_STATES = {'trial_unverified', 'result_pending', 'observation_missing', 'observation_held', 'scored'}


def _public_amounts(data, allowed):
    archive.need(type(data) is dict, 'GORICAL_SCORE_PUBLIC_COUNT_MAP_REQUIRED')
    result = {key: value for key, value in data.items() if key in allowed}
    archive.need(all(type(value) is int and 0 <= value <= 100_000 for value in result.values()),
                 'GORICAL_SCORE_PUBLIC_COUNT_INVALID')
    return result


def _public_first_home(source, daily):
    reason = 'GORICAL_SCORE_PUBLIC_FIRST_HOME'
    archive.need(type(source) is dict and {'coverage', 'observation_packet_sha256', 'observation_packet_held'}
                 <= source.keys(), reason)
    coverage = source['coverage']
    states = _FIRST_HOME_STATES | {'trial_records'}
    archive.need(type(coverage) is dict and 'trial_records' in coverage and coverage.keys() <= states, reason)
    archive.need(all(type(value) is int and value >= 0 for value in coverage.values()), reason)
    trials = coverage['trial_records']
    scored = coverage.get('scored', 0)
    packet = source['observation_packet_sha256']
    held = source['observation_packet_held']
    archive.need(0 < trials <= daily.get('verified_originals', 0)
                 and sum(coverage.get(state, 0) for state in _FIRST_HOME_STATES) == trials
                 and scored <= daily.get('scored', 0)
                 and type(held) is bool and (not held or packet is None)
                 and (packet is not None or not (scored or coverage.get('observation_held', 0))), reason)
    return dict(coverage=dict(coverage), observation_packet_sha256=checked_sha(packet) if packet is not None else None,
                observation_packet_held=held)


def public_score_report(day, report, publication_binding):
    """Project the daily record before logging or storing it in the public Git tree."""
    comparison = report.get('comparison', {})
    archive.need(type(comparison) is dict, 'GORICAL_SCORE_PUBLIC_COMPARISON_INVALID')
    projected = _public_amounts(comparison, {'eligible_matches', 'prepared_races'})
    if 'status' in comparison:
        archive.need(comparison['status'] in _PUBLIC_COMPARISON_STATUS, 'GORICAL_SCORE_PUBLIC_COMPARISON_STATUS')
        projected['status'] = comparison['status']
    if 'required_proof' in comparison:
        archive.need(comparison['required_proof'] == _PUBLIC_COMPARISON_PROOF, 'GORICAL_SCORE_PUBLIC_COMPARISON_PROOF')
        projected['required_proof'] = _PUBLIC_COMPARISON_PROOF
    if 'prepared_by_arm' in comparison:
        projected['prepared_by_arm'] = _public_amounts(comparison['prepared_by_arm'], _MATCHED_ARMS)
    if 'coverage' in comparison:
        projected['coverage'] = _public_amounts(comparison['coverage'],
                                                 _PUBLIC_SCORE_HOLDS | {'official_input_proof_mismatch'})
    public = dict(schema=PUBLIC_SCORE_SCHEMA, scope=_PUBLIC_SCORE_SCOPE, day_jst=checked_day(day).isoformat(),
                  input_binding_sha256=checked_sha(publication_binding['input_binding_sha256']),
                  counts=_public_amounts(report['counts'], _PUBLIC_SCORE_COUNTS),
                  coverage=_public_amounts(report.get('coverage', {}), _PUBLIC_SCORE_HOLDS), comparison=projected)
    if 'exceptional_podium_races' in report:
        races = report['exceptional_podium_races']
        archive.need(type(races) is int and 0 < races <= public['coverage'].get('normal_official_result_unavailable', 0),
                     'GORICAL_SCORE_PUBLIC_EXCEPTIONAL_PODIUM_COUNT')
        public['exceptional_podium_races'] = races
    if 'first_home_crossing' in report:
        public['first_home_crossing'] = _public_first_home(report['first_home_crossing'], public['counts'])
    if report.get('scope') == FIRST_HOME_REVIEW_SCOPE:
        archive.need(public.get('first_home_crossing', {}).get('observation_packet_sha256') is not None,
                     'GORICAL_SCORE_PUBLIC_FIRST_HOME')
        public['scope'] = FIRST_HOME_REVIEW_SCOPE
    return dict(public, evaluation_sha256=digest(public))


def _public_score_bytes(report, day):
    expected = public_score_report(day, report, report)
    archive.need(report == expected, 'GORICAL_SCORE_PUBLIC_PROJECTION')
    content = (json.dumps(report, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()
    archive.need(len(content) < 32_768, 'GORICAL_SCORE_REPORT_TOO_LARGE')
    return content


def _score_paths(day, revision):
    archive.need(type(revision) is str and archive.SHA.fullmatch(revision), 'GORICAL_SCORE_EVIDENCE_REQUIRED')
    stem = f'{PREFIX}/scores/{checked_day(day).isoformat()}/{revision}'
    return stem + '.json', stem + '.receipt.json'


def _check_preview_refresh(refresh):
    archive.need(type(refresh) is dict and refresh.keys() == {'run_id', 'observed_at'}
                 and type(refresh['run_id']) is str and archive.RUN.fullmatch(refresh['run_id'])
                 and clock(refresh['observed_at']).isoformat() == refresh['observed_at'],
                 'GORICAL_SCORE_PREVIEW_REFRESH_INVALID')


def _preview_eligible(report):
    if report.get('scope') == FIRST_HOME_REVIEW_SCOPE:
        return False
    counts, coverage = report.get('counts', {}), report.get('coverage', {})
    if type(counts) is not dict or type(coverage) is not dict:
        return False
    scored = counts.get('scored')
    if type(scored) is not int or scored < 0:
        return False
    # Settlement emits this reason only after authenticating and selecting a
    # result revision. Such a correction can retract the last strict result.
    return scored > 0 or all(type(count) is int and count > 0 for count in (
        counts.get('verified_originals'), counts.get('result_revisions_in_index'),
        coverage.get('normal_official_result_unavailable'),
    ))


def _metrics_path(score_path):
    return score_path.removesuffix('.json') + '.metrics.sealed.json'


def _check_public_score_revision(repo, pin, day, revision, path, body, receipt, *, encrypted=None):
    from .score_privacy import DAY_METRICS_SCOPE, check_score_metrics

    keys = {'schema', 'evaluation_sha256', 'report_sha256', 'metrics_cipher_sha256',
            'official_index_commit', 'scoring_code_commit'}
    archive.need(type(receipt) is dict and receipt.keys() in (keys, keys | {'preview_refresh'})
                 and receipt['schema'] == _PUBLIC_SCORE_RECEIPT and receipt['evaluation_sha256'] == revision
                 and receipt['report_sha256'] == sha256(body).hexdigest()
                 and all(type(receipt[key]) is str and archive.COMMIT.fullmatch(receipt[key])
                         for key in ('official_index_commit', 'scoring_code_commit')),
                 'GORICAL_SCORE_PUBLIC_PROVENANCE')
    if 'preview_refresh' in receipt:
        _check_preview_refresh(receipt['preview_refresh'])
    if encrypted is None:
        encrypted = archive.read_blob_bytes(repo, pin, _metrics_path(path), max_bytes=MAX_CIPHER_BYTES)
    archive.need(encrypted is not None and receipt['metrics_cipher_sha256'] == sha256(encrypted).hexdigest(),
                 'GORICAL_SCORE_METRICS_CIPHER_MISMATCH')
    check_score_metrics(encrypted, day, report_ref=revision, scope=DAY_METRICS_SCOPE)


def score_preview_source(repo, pin, day, revision, *, code_commit, run_id):
    """Read the exact score revision and its run-bound preview metadata."""
    path, receipt_path = _score_paths(day, revision)
    body = archive.read_blob_bytes(repo, pin, path, max_bytes=32_768)
    raw_receipt = archive.read_blob_bytes(repo, pin, receipt_path, max_bytes=4096)
    archive.need(body is not None and raw_receipt is not None, 'GORICAL_SCORE_PREVIEW_PAIR_REQUIRED')
    receipt, report = json.loads(raw_receipt), json.loads(body)
    archive.need(type(receipt) is dict and receipt.get('evaluation_sha256') == revision
                 and receipt.get('report_sha256') == sha256(body).hexdigest()
                 and receipt.get('scoring_code_commit') == code_commit and archive.COMMIT.fullmatch(code_commit)
                 and type(report) is dict and report.get('day_jst') == day and report.get('evaluation_sha256') == revision
                 and _preview_eligible(report), 'GORICAL_SCORE_PREVIEW_BINDING')
    if report.get('schema') == PUBLIC_SCORE_SCHEMA:
        archive.need(body == _public_score_bytes(report, day), 'GORICAL_SCORE_PUBLIC_PROJECTION')
        _check_public_score_revision(repo, pin, day, revision, path, body, receipt)
    else:
        archive.need(report.get('schema') == 'GORICAL_OFFICIAL_SHADOW_SCORE_V1'
                     and receipt.keys() == {'schema', 'evaluation_sha256', 'report_sha256',
                                            'official_index_commit', 'scoring_code_commit', 'preview_refresh'}
                     and receipt['schema'] == 'GORICAL_SCORE_PROVENANCE_V1', 'GORICAL_SCORE_PREVIEW_BINDING')
    refresh, official_pin = receipt.get('preview_refresh'), receipt['official_index_commit']
    _check_preview_refresh(refresh)
    archive.need(refresh['run_id'] == run_id and type(official_pin) is str and archive.COMMIT.fullmatch(official_pin),
                 'GORICAL_SCORE_PREVIEW_RUN_OR_INDEX')
    status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', official_pin, pin, okay=True)
    archive.need(status == 0, 'GORICAL_SCORE_PREVIEW_INDEX_ANCESTRY')
    return dict(official_index_commit=official_pin, observed_at=refresh['observed_at'], scored=report['counts']['scored'])


def append_score_revision(repo, day, report, *, official_index_commit, code_commit, encrypted_metrics, refresh=None,
                          synthetic_local=False):
    """Keep the public revision and the first owner-encrypted metrics atomically."""
    from .score_privacy import DAY_METRICS_SCOPE, check_score_metrics

    repo = archive._remote(repo, synthetic_local=synthetic_local)
    day = checked_day(day).isoformat()
    content = _public_score_bytes(report, day)
    revision = report['evaluation_sha256']
    path, receipt_path = _score_paths(day, revision)
    cipher_path = _metrics_path(path)
    archive.need(all(type(value) is str and archive.COMMIT.fullmatch(value)
                     for value in (official_index_commit, code_commit)), 'GORICAL_SCORE_PROVENANCE_REQUIRED')
    check_score_metrics(encrypted_metrics, day, report_ref=revision, scope=DAY_METRICS_SCOPE)
    receipt = dict(schema=_PUBLIC_SCORE_RECEIPT, official_index_commit=official_index_commit,
                   scoring_code_commit=code_commit, evaluation_sha256=revision,
                   report_sha256=sha256(content).hexdigest(), metrics_cipher_sha256=sha256(encrypted_metrics).hexdigest())
    if refresh is not None:
        _check_preview_refresh(refresh)
        archive.need(_preview_eligible(report), 'GORICAL_SCORE_PREVIEW_RESULT_REQUIRED')
        receipt['preview_refresh'] = refresh
    receipt_bytes = (json.dumps(receipt, sort_keys=True, separators=(',', ':')) + '\n').encode()
    bounds = {path: 32_768, receipt_path: 4096, cipher_path: MAX_CIPHER_BYTES}
    entries = {path: content, receipt_path: receipt_bytes, cipher_path: encrypted_metrics}
    for _ in range(3):
        head = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        before, provenance, retained_cipher = (archive.read_blob_bytes(repo, head, item, max_bytes=bounds[item])
                                               for item in (path, receipt_path, cipher_path))
        archive.need((before is None) == (provenance is None) == (retained_cipher is None),
                     'GORICAL_SCORE_ARCHIVE_TRIPLET_INCOMPLETE')
        if before is not None:
            archive.need(before == content, 'GORICAL_SCORE_EVIDENCE_DIGEST_CONFLICT')
            previous = json.loads(provenance)
            _check_public_score_revision(repo, head, day, revision, path, before, previous, encrypted=retained_cipher)
            result = dict(written=False, revision=head)
            if refresh is not None:
                retained = previous.get('preview_refresh', {})
                result['preview'] = (retained.get('run_id') == refresh['run_id']
                                     and previous['scoring_code_commit'] == code_commit)
            return result
        status, after = archive._push_archive_files(repo, head, entries, 'archive(keirin): GORICAL official score revision')
        if status == 0:
            archive.need(all(archive.read_blob_bytes(repo, after, item, max_bytes=bounds[item]) == raw
                             for item, raw in entries.items()), 'GORICAL_SCORE_ARCHIVE_READBACK')
            result = dict(written=True, revision=after)
            if refresh is not None:
                result['preview'] = True
            return result
    raise archive.GitCipherArchiveError('GORICAL_SCORE_CONCURRENT_WRITE_EXHAUSTED')


def period_review_scope(repo, pin, study):
    """Identify the official result indexes and encrypted P1s relevant to the fixed study."""
    archive.need(type(pin) is str and archive.COMMIT.fullmatch(pin), 'GORICAL_PERIOD_REVIEW_PIN')
    first, last = (checked_day(study[key]) for key in ('first_day', 'last_day'))
    days = [(first + timedelta(days=offset)).isoformat() for offset in range((last - first).days + 1)]
    paths = [f'{official.ROOT}/{day}/index.json' for day in days] + [f'{PREFIX}/{day}' for day in days]
    _, tree = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '--full-tree', pin, '--', *paths)
    return digest(dict(study_sha256=checked_sha(study['study_sha256']), input_trees=tree.splitlines()))


def ordered_mc_review_scope(repo, pin, study):
    archive.need(type(pin) is str and archive.COMMIT.fullmatch(pin), 'GORICAL_ORDERED_MC_REVIEW_PIN')
    return period_review_scope(repo, pin, study)


def _ordered_mc_review_path(study, scope):
    return f"{PREFIX}/ordered-mc-calibration/reviews/{checked_sha(study['study_sha256'])}/{checked_sha(scope)}.json"


def _check_ordered_mc_period(report, study):
    from .ordered_mc_prospective import combine_ordered_mc_period

    proof = checked_sha(report['evidence_sha256'])
    sealed = {key: value for key, value in report.items() if key != 'evidence_sha256'}
    days, races = report['paired_jst_days'], report['paired_races']
    state = report['state']
    archive.need(proof == digest(sealed) and report['schema'] == 'GORICAL_ORDERED_MC_PROSPECTIVE_EVALUATION_V1'
                 and all(report[key] == study[key] for key in ('study_sha256', 'first_day', 'last_day'))
                 and clock(report['observed_at']).astimezone(JST).date() > checked_day(study['last_day'])
                 and report['missing_days'] == [] and report['operational_model_changed'] is False
                 and state in ('HELD_FUTURE_PAIRED_COVERAGE', 'FUTURE_REJECTED', 'FUTURE_VALIDATED_SHADOW_ONLY')
                 and type(days) is int and type(races) is int and 0 <= days <= 7 and days <= races
                 and (state != 'FUTURE_VALIDATED_SHADOW_ONLY'
                      or (days >= study['minimum_paired_days'] and races >= study['minimum_paired_races'])),
                 'GORICAL_ORDERED_MC_REVIEW_REPORT')
    try:
        reproduced = combine_ordered_mc_period(report['day_reports'], observed_at=report['observed_at'])
    except (KeyError, TypeError, ValueError):
        raise ValueError('GORICAL_ORDERED_MC_REVIEW_VERDICT') from None
    archive.need(report == reproduced, 'GORICAL_ORDERED_MC_REVIEW_VERDICT')


def _check_ordered_mc_research_decision(retained, study):
    decision = retained['research_decision']
    prior = decision.get('prior_review_evidence_sha256')
    if prior is not None:
        checked_sha(prior)
    report_state = retained['report']['state']
    state = decision['state']
    accepted = report_state == 'FUTURE_VALIDATED_SHADOW_ONLY'
    terminal = 'RESEARCH_ORDERED_MC_REJECTED' if report_state == 'FUTURE_REJECTED' else 'RESEARCH_ORDERED_MC_HELD'
    allowed = ('RESEARCH_ORDERED_MC_ADOPTED', 'RESEARCH_ORDERED_MC_RETAINED') if accepted else (
        terminal, 'RESEARCH_ORDERED_MC_ROLLED_BACK')
    archive.need(decision.keys() == {'state', 'selected_candidate_parameter_sha256', 'prior_review_evidence_sha256',
                                     'operational_model_changed'}
                 and state in allowed
                 and decision['selected_candidate_parameter_sha256'] == (study['candidate_parameter_sha256'] if accepted else None)
                 and (state not in ('RESEARCH_ORDERED_MC_RETAINED', 'RESEARCH_ORDERED_MC_ROLLED_BACK') or prior is not None)
                 and decision['operational_model_changed'] is False, 'GORICAL_ORDERED_MC_REVIEW_DECISION')


def public_ordered_review_report(report):
    """Expose outcome availability and decision status without prediction metrics."""
    fields = ('study_sha256', 'first_day', 'last_day', 'observed_at', 'state', 'missing_days',
              'pending_days', 'paired_races', 'paired_jst_days', 'back_leader_paired_races',
              'operational_model_changed')
    public = {key: report[key] for key in fields}
    first, last = (checked_day(public[key]) for key in ('first_day', 'last_day'))
    checked_sha(public['study_sha256'])
    clock(public['observed_at'])
    archive.need((last - first).days == 6 and public['state'] in (
        'HELD_FUTURE_WINDOW_OPEN', 'HELD_FUTURE_EVALUATION_DAYS', 'HELD_FUTURE_PAIRED_COVERAGE',
        'FUTURE_REJECTED', 'FUTURE_VALIDATED_SHADOW_ONLY')
        and public['operational_model_changed'] is False, 'GORICAL_ORDERED_MC_PUBLIC_REPORT')
    for name in ('missing_days', 'pending_days'):
        days = public[name]
        archive.need(type(days) is list and len(days) <= 7 and days == sorted(set(days))
                     and all(first <= checked_day(day) <= last for day in days), 'GORICAL_ORDERED_MC_PUBLIC_DAYS')
    counts = {key: public[key] for key in ('paired_races', 'paired_jst_days', 'back_leader_paired_races')}
    coverage = report['coverage']
    archive.need(type(coverage) is dict and coverage.keys() == {'encountered', 'admitted', 'pending', 'held', 'scored'}
                 and all(type(value) is int and 0 <= value <= 7 * 99 * 12
                         for value in (*counts.values(), *coverage.values()))
                 and counts['paired_jst_days'] <= min(7, counts['paired_races'])
                 and counts['paired_races'] == coverage['scored']
                 and counts['back_leader_paired_races'] <= counts['paired_races'], 'GORICAL_ORDERED_MC_PUBLIC_COUNTS')
    return dict(public, schema=_ORDERED_MC_PUBLIC_REPORT_SCHEMA, coverage=dict(coverage))


def _public_ordered_decision(decision):
    return {key: decision[key] for key in ('state', 'selected_candidate_parameter_sha256',
                                          'operational_model_changed')}


def _ordered_public_receipt(retained):
    provenance = {key: retained[key] for key in ('official_index_commit', 'scoring_code_commit', 'input_tree_sha256')}
    return dict(provenance, schema=_ORDERED_MC_PRIVATE_REVIEW_SCHEMA,
                report=public_ordered_review_report(retained['report']),
                research_decision=_public_ordered_decision(retained['research_decision']))


def public_ordered_review_evidence(retained):
    """Keep a public lookup handle for both new and historical reviews."""
    if retained['schema'] == _ORDERED_MC_PRIVATE_REVIEW_SCHEMA:
        return checked_sha(retained['evidence_sha256'])
    return digest(_ordered_public_receipt(retained))


def _ordered_review_bytes(retained):
    return (json.dumps(retained, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def read_ordered_mc_review(repo, pin, study, scope, *, private_pem=None):
    path = _ordered_mc_review_path(study, scope)
    metrics_path = _metrics_path(path)
    raw = archive.read_blob_bytes(repo, pin, path, max_bytes=_ORDERED_MC_REVIEW_BYTES)
    if raw is None:
        archive.need(archive.read_blob_bytes(repo, pin, metrics_path, max_bytes=MAX_CIPHER_BYTES) is None,
                     'GORICAL_ORDERED_MC_REVIEW_METRICS_PAIR')
        return None
    retained = json.loads(raw)
    archive.need(type(retained) is dict, 'GORICAL_ORDERED_MC_REVIEW_RECEIPT')
    sealed = {key: value for key, value in retained.items() if key != 'evidence_sha256'}
    keys = {'schema', 'official_index_commit', 'scoring_code_commit', 'input_tree_sha256', 'report',
            'research_decision', 'evidence_sha256'}
    encrypted_review = retained.get('schema') == _ORDERED_MC_PRIVATE_REVIEW_SCHEMA
    archive.need(retained.keys() == (keys | {'metrics_cipher_sha256'} if encrypted_review else keys)
                 and retained['schema'] in (_ORDERED_MC_REVIEW_SCHEMA, _ORDERED_MC_PRIVATE_REVIEW_SCHEMA)
                 and retained['evidence_sha256'] == digest(sealed) and retained['input_tree_sha256'] == scope
                 and all(type(retained[key]) is str and archive.COMMIT.fullmatch(retained[key])
                         for key in ('official_index_commit', 'scoring_code_commit')),
                 'GORICAL_ORDERED_MC_REVIEW_RECEIPT')
    official_pin = retained['official_index_commit']
    ancestry, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', official_pin, pin, okay=True)
    archive.need(ancestry == 0 and ordered_mc_review_scope(repo, official_pin, study) == scope,
                 'GORICAL_ORDERED_MC_REVIEW_RECEIPT_SCOPE')
    if encrypted_review:
        from .score_privacy import ORDERED_REVIEW_SCOPE, open_score_metrics

        archive.need(bool(private_pem), 'GORICAL_ORDERED_MC_REVIEW_OWNER_KEY_REQUIRED')
        archive.need(raw == _ordered_review_bytes(retained), 'GORICAL_ORDERED_MC_REVIEW_RECEIPT')
        metrics = archive.read_blob_bytes(repo, pin, metrics_path, max_bytes=MAX_CIPHER_BYTES)
        archive.need(metrics is not None and sha256(metrics).hexdigest() == retained['metrics_cipher_sha256'],
                     'GORICAL_ORDERED_MC_REVIEW_METRICS_PAIR')
        public = {key: value for key, value in sealed.items() if key != 'metrics_cipher_sha256'}
        private = open_score_metrics(metrics, private_pem, study['last_day'],
                                     report_ref=digest(public), scope=ORDERED_REVIEW_SCOPE)
        archive.need(type(private) is dict and private.keys() == {'report', 'research_decision'},
                     'GORICAL_ORDERED_MC_REVIEW_METRICS_PAIR')
        retained = retained | private
        archive.need(_ordered_public_receipt(retained) == public, 'GORICAL_ORDERED_MC_REVIEW_PUBLIC_BINDING')
    _check_ordered_mc_period(retained['report'], study)
    _check_ordered_mc_research_decision(retained, study)
    if not encrypted_review:
        archive.need(archive.read_blob_bytes(repo, pin, metrics_path, max_bytes=MAX_CIPHER_BYTES) is None,
                     'GORICAL_ORDERED_MC_REVIEW_METRICS_PAIR')
    return retained


def _ordered_mc_research_decision(report, study, previous):
    candidate = study['candidate_parameter_sha256']
    prior = previous['research_decision']['selected_candidate_parameter_sha256'] if previous else None
    archive.need(prior in (None, candidate), 'GORICAL_ORDERED_MC_PRIOR_DECISION')
    accepted = report['state'] == 'FUTURE_VALIDATED_SHADOW_ONLY'
    if accepted:
        state = 'RESEARCH_ORDERED_MC_RETAINED' if prior else 'RESEARCH_ORDERED_MC_ADOPTED'
    elif prior:
        state = 'RESEARCH_ORDERED_MC_ROLLED_BACK'
    elif report['state'] == 'FUTURE_REJECTED':
        state = 'RESEARCH_ORDERED_MC_REJECTED'
    else:
        state = 'RESEARCH_ORDERED_MC_HELD'
    return dict(state=state, selected_candidate_parameter_sha256=candidate if accepted else None,
                prior_review_evidence_sha256=previous['evidence_sha256'] if previous else None,
                operational_model_changed=False)


def _latest_ordered_mc_review_scope(repo, pin, study):
    prefix = _ordered_mc_review_path(study, '0' * 64).rsplit('/', 1)[0]
    _, listing = archive._cmd(repo, '--no-replace-objects', 'log', '--first-parent', '--no-renames',
                              '--diff-filter=A', '-1', '--format=', '--name-only', pin, '--', prefix)
    if not listing:
        return None
    entries = listing.splitlines()
    public = [path for path in entries if not path.endswith('.metrics.sealed.json')]
    archive.need(len(public) == 1 and set(entries) <= {public[0], _metrics_path(public[0])},
                 'GORICAL_ORDERED_MC_PRIOR_REVIEW')
    name = re.fullmatch(re.escape(prefix) + r'/([a-f0-9]{64})\.json', public[0])
    archive.need(name is not None, 'GORICAL_ORDERED_MC_PRIOR_REVIEW_PATH')
    return name[1]


def read_ordered_mc_research_selection(repo, pin, code, *, at, private_pem):
    """Authenticate the current closed-study decision for later frozen forecasts."""
    from .evolution import ordered_mc_calibration_study

    study = ordered_mc_calibration_study()
    as_of = clock(at.isoformat())
    if as_of.astimezone(JST).date() <= checked_day(study['last_day']):
        return None
    official._check_archive_commit(repo, pin)
    scope = ordered_mc_review_scope(repo, pin, study)
    if _latest_ordered_mc_review_scope(repo, pin, study) != scope:
        return None
    retained = read_ordered_mc_review(repo, pin, study, scope, private_pem=private_pem)
    archive.need(retained is not None and retained['schema'] == _ORDERED_MC_PRIVATE_REVIEW_SCHEMA,
                 'GORICAL_ORDERED_MC_SELECTION_PRIVATE_REVIEW')

    path = _ordered_mc_review_path(study, scope)
    paths = {path: _ORDERED_MC_REVIEW_BYTES, _metrics_path(path): MAX_CIPHER_BYTES}
    _, entry = archive._cmd(repo, '--no-replace-objects', 'log', '--first-parent', '--no-renames',
                            '--diff-filter=A', '-1', '--format=%H%n%P%n%cI', pin, '--', path)
    introduced, parent, committed = entry.splitlines()
    archive.need(all(archive.COMMIT.fullmatch(value) for value in (introduced, parent)),
                 'GORICAL_ORDERED_MC_SELECTION_INTRODUCTION')
    _, changes = archive._cmd(repo, '--no-replace-objects', 'diff-tree', '--no-commit-id', '--no-renames',
                              '--name-status', '-r', introduced)
    archive.need(set(changes.splitlines()) == {f'A\t{item}' for item in paths}
                 and all(archive.read_blob_bytes(repo, introduced, item, max_bytes=limit) ==
                         archive.read_blob_bytes(repo, pin, item, max_bytes=limit) for item, limit in paths.items()),
                 'GORICAL_ORDERED_MC_SELECTION_IMMUTABILITY')
    committed = clock(committed)
    source_pin = retained['official_index_commit']
    observed = clock(retained['report']['observed_at'])
    lineage, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', source_pin, parent, okay=True)
    archive.need(lineage == 0 and observed.replace(microsecond=0) <= committed < as_of
                 and ordered_mc_review_scope(repo, parent, study) == scope,
                 'GORICAL_ORDERED_MC_SELECTION_LINEAGE_OR_CLOCK')

    prior_scope = _latest_ordered_mc_review_scope(repo, parent, study)
    prior = read_ordered_mc_review(repo, parent, study, prior_scope, private_pem=private_pem) if prior_scope else None
    archive.need(prior_scope is None or prior is not None, 'GORICAL_ORDERED_MC_PRIOR_REVIEW')
    decision = _ordered_mc_research_decision(retained['report'], study, prior)
    archive.need(decision == retained['research_decision'], 'GORICAL_ORDERED_MC_SELECTION_DECISION')
    if decision['state'] in ('RESEARCH_ORDERED_MC_REJECTED', 'RESEARCH_ORDERED_MC_HELD'):
        return None
    review_code = retained['scoring_code_commit']
    archive.need(type(code) is str and archive.COMMIT.fullmatch(code), 'GORICAL_ORDERED_MC_SELECTION_CODE_PIN')
    lineage, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', review_code, code, okay=True)
    if lineage != 0 and review_code != code:
        # The protected scheduled checkout can be shallow on its code branch.
        shallow = archive._cmd(repo, 'rev-parse', '--is-shallow-repository')[1] == 'true'
        depth = ['--unshallow'] if shallow else []
        archive._cmd(repo, 'fetch', *depth, '--no-tags', '--no-recurse-submodules', '--filter=blob:none',
                     'origin', 'refs/heads/main')
        lineage, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', review_code, code, okay=True)
    archive.need(lineage == 0, 'GORICAL_ORDERED_MC_SELECTION_CODE_LINEAGE')
    law = 'half_count' if decision['selected_candidate_parameter_sha256'] else 'current'
    return dict(state=decision['state'], decision_at=max(observed, committed).isoformat(), review_archive_commit=introduced,
                review_evidence_sha256=public_ordered_review_evidence(retained), study_sha256=study['study_sha256'],
                study_last_day=study['last_day'], input_tree_sha256=scope, selected_law=law, operational_model_changed=False)


def append_ordered_mc_review(repo, pin, code, study, scope, report, *, private_pem=None, synthetic_local=False):
    """Retain the closed evaluation and recompute the research decision on corrections."""
    from .score_privacy import ORDERED_REVIEW_SCOPE, open_score_metrics, seal_score_metrics

    _check_ordered_mc_period(report, study)
    archive.need(bool(private_pem) or synthetic_local, 'GORICAL_ORDERED_MC_REVIEW_OWNER_KEY_REQUIRED')
    archive.need(all(type(value) is str and archive.COMMIT.fullmatch(value) for value in (pin, code)),
                 'GORICAL_ORDERED_MC_REVIEW_PROVENANCE')
    path = _ordered_mc_review_path(study, scope)
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    archive.need(ordered_mc_review_scope(repo, pin, study) == scope, 'GORICAL_ORDERED_MC_REVIEW_SCOPE')

    def result(written, head, retained):
        if private_pem:
            proof = public_ordered_review_evidence(retained)
            decision = _public_ordered_decision(retained['research_decision'])
        else:
            proof, decision = retained['evidence_sha256'], retained['research_decision']
        return dict(written=written, archive_commit=head, retained_evidence_sha256=proof, research_decision=decision)

    for _ in range(3):
        head = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        lineage, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, head, okay=True)
        archive.need(lineage == 0, 'GORICAL_ORDERED_MC_REVIEW_LINEAGE')
        if ordered_mc_review_scope(repo, head, study) != scope:
            return dict(written=False, state='HELD_ORDERED_MC_REVIEW_SCOPE_CHANGED')
        existing = read_ordered_mc_review(repo, head, study, scope, private_pem=private_pem)
        if existing is not None:
            return result(False, head, existing)
        prior_scope = _latest_ordered_mc_review_scope(repo, head, study)
        previous = None
        if prior_scope:
            previous = read_ordered_mc_review(repo, head, study, prior_scope, private_pem=private_pem)
            archive.need(previous is not None, 'GORICAL_ORDERED_MC_PRIOR_REVIEW')
            lineage, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                                      previous['official_index_commit'], pin, okay=True)
            archive.need(lineage == 0, 'GORICAL_ORDERED_MC_REVIEW_PIN_OUTDATED')
        decision = _ordered_mc_research_decision(report, study, previous)
        private = dict(report=report, research_decision=decision)
        retained = dict(schema=_ORDERED_MC_REVIEW_SCHEMA, official_index_commit=pin, scoring_code_commit=code,
                        input_tree_sha256=scope, **private)
        files = {}
        if private_pem:
            retained = _ordered_public_receipt(retained)
            report_ref = digest(retained)
            cipher = seal_score_metrics(repo, study['last_day'], report_ref=report_ref,
                                        scope=ORDERED_REVIEW_SCOPE, observed_at=report['observed_at'], metrics=private)
            archive.need(open_score_metrics(cipher, private_pem, study['last_day'], report_ref=report_ref,
                                            scope=ORDERED_REVIEW_SCOPE) == private,
                         'GORICAL_ORDERED_MC_REVIEW_METRICS_READBACK')
            retained['metrics_cipher_sha256'] = sha256(cipher).hexdigest()
            files[_metrics_path(path)] = cipher
        retained['evidence_sha256'] = digest(retained)
        raw = _ordered_review_bytes(retained)
        archive.need(len(raw) < _ORDERED_MC_REVIEW_BYTES, 'GORICAL_ORDERED_MC_REVIEW_BYTES')
        files[path] = raw
        status, after = archive._push_archive_files(repo, head, files, 'archive(keirin): GORICAL ordered calibration review')
        if status == 0:
            latest = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
            opened = read_ordered_mc_review(repo, latest, study, scope, private_pem=private_pem)
            archive.need(opened == retained | private, 'GORICAL_ORDERED_MC_REVIEW_READBACK')
            return result(True, after, opened)
    raise archive.GitCipherArchiveError('GORICAL_ORDERED_MC_REVIEW_CONCURRENT_WRITE_EXHAUSTED')


def _matched_path(study, scope):
    return f"{PREFIX}/matched-comparison/reviews/{checked_sha(study['study_sha256'])}/{checked_sha(scope)}.json"


def _count_in(value, limit):
    return type(value) is int and 0 <= value <= limit


def _matched_counts(mapping, allowed, limit):
    return (type(mapping) is dict and mapping.keys() <= allowed
            and all(_count_in(value, limit) for value in mapping.values()))


def _matched_fields(value, fields):
    archive.need(type(value) is dict and value.keys() == set(fields.split()), _MATCHED_PERIOD_INVALID)


def _check_matched_day(row, day, *, public=False):
    _matched_fields(row, 'day_jst records_read verified_unmatched_skipped prepared_races eligible_matches '
                         'prepared_by_arm status origin_holds settlement_holds comparison_holds' +
                         ('' if public else ' input_evaluation_sha256'))
    records, skipped, prepared, paired = (row[key] for key in (
        'records_read', 'verified_unmatched_skipped', 'prepared_races', 'eligible_matches'))
    maximum = 99 * 12
    archive.need(row['day_jst'] == day and _count_in(records, maximum) and _count_in(skipped, records)
                 and _count_in(prepared, records - skipped) and _count_in(paired, prepared)
                 and type(row['status']) is str and row['status'] in _MATCHED_DAY_STATUSES
                 and bool(paired) == (row['status'] == 'MATCHED_PROSPECTIVE_MODELS_SCORED')
                 and _matched_counts(row['prepared_by_arm'], set(_MATCHED_ARMS), prepared)
                 and sum(row['prepared_by_arm'].values()) >= prepared
                 and _matched_counts(row['origin_holds'], _MATCHED_ORIGIN_HOLDS, maximum)
                 and _matched_counts(row['settlement_holds'], _MATCHED_RESULT_HOLDS | {
                     'origin_or_cipher_held', 'origin_after_comparison_clock', 'conflicting_verified_slot'}, maximum)
                 and _matched_counts(row['comparison_holds'], _MATCHED_RESULT_HOLDS | {
                     'official_input_proof_mismatch'}, maximum), _MATCHED_PERIOD_INVALID)
    if not public:
        checked_sha(row['input_evaluation_sha256'])


def _finite_range(value, low, high):
    return type(value) in (int, float) and low <= value <= high and isfinite(value)


def _paired_interval(interval, days, bound):
    if days == 1:
        return interval is None
    return (type(interval) is list and len(interval) == 2
            and all(_finite_range(value, -bound, bound) for value in interval)
            and interval[0] <= interval[1])


def _check_matched_market(market, entry, races, paired_days):
    base = {'gorical', 'existing', 'paired_days', 'gorical_minus_existing_log_loss', 'paired_jst_day_log_loss_ci95'}
    hit1 = {'gorical_minus_existing_hit1_rate', 'paired_jst_day_hit1_ci95'}
    archive.need(type(entry) is dict and entry.keys() in (base, base | hit1), _MATCHED_PERIOD_INVALID)
    top = 'hit4' if market == 'trifecta' else 'hit2'
    count = None
    for arm in ('gorical', 'existing'):
        scores = entry[arm]
        _matched_fields(scores, f'races hit1 {top} log_loss brier ece_10_equal_width')
        archive.need(_count_in(scores['races'], races) and scores['races'] > 0
                     and (count is None or scores['races'] == count)
                     and _count_in(scores[top], scores['races']) and _count_in(scores['hit1'], scores[top])
                     and _finite_range(scores['log_loss'], 0, 100)
                     and _finite_range(scores['brier'], 0, 2)
                     and _finite_range(scores['ece_10_equal_width'], 0, 1), _MATCHED_PERIOD_INVALID)
        count = scores['races']
    days, interval = entry['paired_days'], entry['paired_jst_day_log_loss_ci95']
    difference = entry['gorical_minus_existing_log_loss']
    archive.need(_count_in(days, min(count, paired_days)) and days > 0
                 and _finite_range(difference, -100, 100)
                 and difference == entry['gorical']['log_loss'] - entry['existing']['log_loss']
                 and _paired_interval(interval, days, 100),
                 _MATCHED_PERIOD_INVALID)
    if hit1 <= entry.keys():
        difference = entry['gorical_minus_existing_hit1_rate']
        archive.need(_finite_range(difference, -1, 1)
                     and difference == (entry['gorical']['hit1'] - entry['existing']['hit1']) / count
                     and _paired_interval(entry['paired_jst_day_hit1_ci95'], days, 1),
                     _MATCHED_PERIOD_INVALID)


def _check_matched_group(group, paired, paired_days, *, public=False):
    from race_ai.keirin_learned_order import MODEL_ID as codex_model
    from research.chatgpt_dt_r1.public_shortlists import MODEL as dt_r1_model

    from .freeze import _ADAPTIVE_MODEL_SUFFIX

    metrics_field = 'markets' if public else 'scores'
    _matched_fields(group, 'gorical_model_version arm model_id model_sha256 model_file_sha256 paired_races paired_days '
                           'information_clock_shared previous_results_replayed_for_existing ' + metrics_field)
    arm, version, markets = (group[key] for key in ('arm', 'gorical_model_version', metrics_field))
    archive.need(type(arm) is str and arm in _MATCHED_ARMS
                 and group['model_id'] == (codex_model if arm == 'codex' else dt_r1_model)
                 and type(version) is str and re.fullmatch(r'gorical-motion-v[1-9][0-9]{0,2}',
                                                          version.removesuffix(_ADAPTIVE_MODEL_SUFFIX))
                 and group['information_clock_shared'] is True
                 and group['previous_results_replayed_for_existing'] is (arm in ('dt_r1', 'gorione'))
                 and type(markets) is dict and bool(markets) and markets.keys() <= {'trifecta', 'exacta'},
                 _MATCHED_PERIOD_INVALID)
    for market, entry in markets.items():
        if public:
            _matched_fields(entry, 'paired_races paired_days')
            archive.need(_count_in(entry['paired_races'], paired) and entry['paired_races'] > 0
                         and _count_in(entry['paired_days'], min(entry['paired_races'], paired_days))
                         and entry['paired_days'] > 0, _MATCHED_PERIOD_INVALID)
        else:
            _check_matched_market(market, entry, paired, paired_days)
    primary = markets.get('trifecta') or markets['exacta']
    primary_races = primary['paired_races'] if public else primary['gorical']['races']
    archive.need(_count_in(group['paired_races'], paired) and group['paired_races'] == primary_races
                 and _count_in(group['paired_days'], paired_days) and group['paired_days'] == primary['paired_days'],
                 _MATCHED_PERIOD_INVALID)
    return version, arm, checked_sha(group['model_sha256']), checked_sha(group['model_file_sha256'])


def _check_common_cohort_group(cohort, paired, paired_days):
    _matched_fields(cohort, 'gorical_model_version paired_races paired_jst_days model_comparisons')
    races, days, groups = (cohort[key] for key in ('paired_races', 'paired_jst_days', 'model_comparisons'))
    archive.need(_count_in(races, paired) and races > 0 and _count_in(days, min(races, paired_days))
                 and days > 0 and type(groups) is list and len(groups) == len(_MATCHED_ARMS),
                 _MATCHED_PERIOD_INVALID)
    identities = [_check_matched_group(group, races, days) for group in groups]
    archive.need({identity[1] for identity in identities} == set(_MATCHED_ARMS)
                 and all(identity[0] == cohort['gorical_model_version'] for identity in identities)
                 and all(group['paired_races'] == races and group['paired_days'] == days
                         and group['scores'].keys() == {'trifecta', 'exacta'} for group in groups),
                 _MATCHED_PERIOD_INVALID)
    for market, baseline in groups[0]['scores'].items():
        archive.need(all(group['scores'][market]['gorical'] == baseline['gorical']
                         and group['scores'][market]['gorical']['races'] == races
                         and group['scores'][market]['paired_days'] == days for group in groups),
                     _MATCHED_PERIOD_INVALID)
    return identities


def _check_public_common_capacity(groups, paired, paired_days):
    for arm in _MATCHED_ARMS:
        by_model = [group['markets'] for group in groups if group['arm'] == arm]
        for market in ('trifecta', 'exacta'):
            markets = [model[market] for model in by_model if market in model]
            archive.need(paired <= sum(row['paired_races'] for row in markets)
                         and paired_days <= sum(row['paired_days'] for row in markets), _MATCHED_PERIOD_INVALID)


def _check_private_common_capacity(cohorts, groups, paired, paired_days):
    archive.need(type(cohorts) is list and len(cohorts) <= 128, _MATCHED_PERIOD_INVALID)
    cohort_identities, totals = [], Counter()
    for cohort in cohorts:
        identities = _check_common_cohort_group(cohort, paired, paired_days)
        cohort_identities.append(tuple(sorted(identities)))
        for identity, group in zip(identities, cohort['model_comparisons'], strict=True):
            archive.need(identity in groups, _MATCHED_PERIOD_INVALID)
            for market, scores in group['scores'].items():
                available = groups[identity]['scores'].get(market)
                archive.need(available is not None and scores['paired_days'] <= available['paired_days'],
                             _MATCHED_PERIOD_INVALID)
                totals[identity, market] += scores['gorical']['races']
    archive.need(len(set(cohort_identities)) == len(cohort_identities)
                 and sum(cohort['paired_races'] for cohort in cohorts) == paired
                 and all(total <= groups[identity]['scores'][market]['gorical']['races']
                         for (identity, market), total in totals.items()), _MATCHED_PERIOD_INVALID)


def _check_common_cohort(common, days, groups, *, public):
    from .prospective_rollup import FOUR_MODEL_COHORT_SCOPE

    _matched_fields(common, 'scope models days prepared_races paired_races paired_jst_days'
                    + ('' if public else ' cohorts'))
    rows = common['days']
    archive.need(common['scope'] == FOUR_MODEL_COHORT_SCOPE and common['models'] == ['gorical', *_MATCHED_ARMS]
                 and type(rows) is list and len(rows) == len(days), _MATCHED_PERIOD_INVALID)
    for row, daily in zip(rows, days, strict=True):
        _matched_fields(row, 'day_jst prepared_races paired_races')
        maximum = min(daily['prepared_by_arm'].get(arm, 0) for arm in _MATCHED_ARMS)
        archive.need(row['day_jst'] == daily['day_jst'] and _count_in(row['prepared_races'], maximum)
                     and _count_in(row['paired_races'], min(row['prepared_races'], daily['eligible_matches'])),
                     _MATCHED_PERIOD_INVALID)
    prepared = sum(row['prepared_races'] for row in rows)
    paired = sum(row['paired_races'] for row in rows)
    paired_days = sum(row['paired_races'] > 0 for row in rows)
    archive.need(all(type(common[key]) is int and common[key] == value for key, value in (
        ('prepared_races', prepared), ('paired_races', paired), ('paired_jst_days', paired_days))),
        _MATCHED_PERIOD_INVALID)
    if public:
        _check_public_common_capacity(groups.values(), paired, paired_days)
    else:
        _check_private_common_capacity(common['cohorts'], groups, paired, paired_days)


def _check_matched_evaluation(evaluation, study, *, closed=True):
    from .score_privacy import PERIOD_PUBLIC_SCHEMA

    _matched_fields(evaluation, 'report code_sha official_index_commit observed_at evaluation_sha256')
    first, last = (checked_day(study[key]) for key in ('first_day', 'last_day'))
    span = (last - first).days + 1
    observed_day = clock(evaluation['observed_at']).astimezone(JST).date()
    archive.need(1 <= span <= 14 and (observed_day > last if closed else observed_day >= last)
                 and all(type(evaluation[key]) is str and archive.COMMIT.fullmatch(evaluation[key])
                         for key in ('code_sha', 'official_index_commit')), _MATCHED_PERIOD_INVALID)
    report = evaluation['report']
    has_common = type(report) is dict and 'common_cohort' in report
    _matched_fields(report, 'schema scope first_day last_day days prepared_races eligible_matches paired_jst_days '
                            'status confidence_interval_method model_comparisons'
                    + (' common_cohort' if has_common else ''))
    days, groups = report['days'], report['model_comparisons']
    public = report['schema'] == PERIOD_PUBLIC_SCHEMA
    archive.need((public or report['schema'] == 'GORICAL_MATCHED_OFFICIAL_PERIOD_V1')
                 and report['scope'] == 'REPLAY_OF_OFFICIAL_RESULTS_FOR_INDEPENDENT_PRE_CUTOFF_MATCHED_INPUTS'
                 and report['first_day'] == first.isoformat() and report['last_day'] == last.isoformat()
                 and report['confidence_interval_method'] == 'PAIRED_JST_DAY_BOOTSTRAP'
                 and type(days) is list and len(days) == span and type(groups) is list and len(groups) <= 128,
                 _MATCHED_PERIOD_INVALID)
    for offset, row in enumerate(days):
        _check_matched_day(row, (first + timedelta(days=offset)).isoformat(), public=public)
    prepared = sum(row['prepared_races'] for row in days)
    paired = sum(row['eligible_matches'] for row in days)
    paired_days = sum(row['eligible_matches'] > 0 for row in days)
    archive.need(all(type(report[key]) is int and report[key] == value for key, value in (
        ('prepared_races', prepared), ('eligible_matches', paired), ('paired_jst_days', paired_days)))
        and bool(groups) == bool(paired) and report['status'] == (
            'MATCHED_RESULTS_SCORED' if groups else 'HELD_NO_MATCHED_OFFICIAL_RESULTS'), _MATCHED_PERIOD_INVALID)
    identities = [_check_matched_group(group, paired, paired_days, public=public) for group in groups]
    archive.need(len(set(identities)) == len(identities) and checked_sha(evaluation['evaluation_sha256']) == digest({
        key: evaluation[key] for key in ('report', 'code_sha', 'official_index_commit')}), _MATCHED_PERIOD_INVALID)
    if has_common:
        by_model = dict(zip(identities, groups, strict=True))
        _check_common_cohort(report['common_cohort'], days, by_model, public=public)


def _matched_bytes(retained):
    return (json.dumps(retained, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def read_matched_period_review(repo, pin, study, scope):
    from .score_privacy import PERIOD_METRICS_SCOPE, PERIOD_PUBLIC_SCHEMA, check_score_metrics

    path = _matched_path(study, scope)
    raw = archive.read_blob_bytes(repo, pin, path, max_bytes=_MATCHED_REVIEW_BYTES)
    if raw is None:
        return None
    retained = json.loads(raw)
    evaluation = retained['evaluation']
    public = evaluation['report']['schema'] == PERIOD_PUBLIC_SCHEMA
    _matched_fields(retained, 'schema study_sha256 input_tree_sha256 evaluation evidence_sha256' +
                    (' metrics_cipher_sha256' if public else ''))
    sealed = {key: value for key, value in retained.items() if key != 'evidence_sha256'}
    archive.need(retained['schema'] == _MATCHED_REVIEW_SCHEMA and retained['study_sha256'] == study['study_sha256']
                 and retained['input_tree_sha256'] == scope and retained['evidence_sha256'] == digest(sealed)
                 and raw == _matched_bytes(retained), 'GORICAL_MATCHED_PERIOD_REVIEW_RECEIPT')
    _check_matched_evaluation(evaluation, study)
    if public:
        metrics = archive.read_blob_bytes(repo, pin, path.removesuffix('.json') + '.metrics.sealed.json',
                                          max_bytes=MAX_CIPHER_BYTES)
        archive.need(metrics is not None and sha256(metrics).hexdigest() == retained['metrics_cipher_sha256'],
                     'GORICAL_MATCHED_PERIOD_METRICS_PAIR')
        check_score_metrics(metrics, study['last_day'], report_ref=evaluation['evaluation_sha256'],
                            scope=PERIOD_METRICS_SCOPE)
    source = evaluation['official_index_commit']
    ancestry, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', source, pin, okay=True)
    archive.need(ancestry == 0 and period_review_scope(repo, source, study) == scope, 'GORICAL_MATCHED_PERIOD_REVIEW_SCOPE')
    return retained


def append_matched_period_review(repo, pin, study, scope, evaluation, *, encrypted_metrics=None,
                                 synthetic_local=False):
    """Retain the first closed aggregate for an exact immutable input tree."""
    from .score_privacy import PERIOD_METRICS_SCOPE, PERIOD_PUBLIC_SCHEMA, check_score_metrics

    _check_matched_evaluation(evaluation, study)
    path = _matched_path(study, scope)
    archive.need(evaluation['official_index_commit'] == pin, 'GORICAL_MATCHED_PERIOD_REVIEW_PIN')
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    archive.need(period_review_scope(repo, pin, study) == scope, 'GORICAL_MATCHED_PERIOD_REVIEW_SCOPE')
    retained = dict(schema=_MATCHED_REVIEW_SCHEMA, study_sha256=study['study_sha256'], input_tree_sha256=scope,
                    evaluation=evaluation)
    files = {}
    if evaluation['report']['schema'] == PERIOD_PUBLIC_SCHEMA:
        check_score_metrics(encrypted_metrics, study['last_day'], report_ref=evaluation['evaluation_sha256'],
                            scope=PERIOD_METRICS_SCOPE)
        retained['metrics_cipher_sha256'] = sha256(encrypted_metrics).hexdigest()
        files[path.removesuffix('.json') + '.metrics.sealed.json'] = encrypted_metrics
    else:
        archive.need(synthetic_local and encrypted_metrics is None, 'GORICAL_MATCHED_PERIOD_METRICS_PAIR')
    retained['evidence_sha256'] = digest(retained)
    raw = _matched_bytes(retained)
    archive.need(len(raw) < _MATCHED_REVIEW_BYTES, 'GORICAL_MATCHED_PERIOD_REVIEW_BYTES')
    files[path] = raw
    for _ in range(3):
        head = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        ancestry, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, head, okay=True)
        archive.need(ancestry == 0, 'GORICAL_MATCHED_PERIOD_REVIEW_LINEAGE')
        if period_review_scope(repo, head, study) != scope:
            return dict(written=False, state='HELD_MATCHED_PERIOD_REVIEW_SCOPE_CHANGED')
        existing = read_matched_period_review(repo, head, study, scope)
        if existing is not None:
            return dict(written=False, archive_commit=head, retained_evidence_sha256=existing['evidence_sha256'])
        status, after = archive._push_archive_files(repo, head, files, 'archive(keirin): GORICAL matched period review')
        if status == 0:
            latest = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
            archive.need(read_matched_period_review(repo, latest, study, scope) == retained,
                         'GORICAL_MATCHED_PERIOD_REVIEW_READBACK')
            return dict(written=True, archive_commit=after, retained_evidence_sha256=retained['evidence_sha256'])
    raise archive.GitCipherArchiveError('GORICAL_MATCHED_PERIOD_REVIEW_CONCURRENT_WRITE_EXHAUSTED')
