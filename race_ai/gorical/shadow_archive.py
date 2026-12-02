"""Create-once storage of GORICAL encrypted P1 records in the existing Git archive."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.keirin_official_run_history import MAX_CIPHER_BYTES, _checked_cipher
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from .official import T15
from .origin import checked_row, evidence_report, restore_server_evidence
from .replay import JST

PREFIX = 'state/keirin/gorical/v1'
RECEIPT = 'GORICAL_SHADOW_GIT_RECEIPT_V1'
_ORDERED_MC_REVIEW_SCHEMA = 'GORICAL_ORDERED_MC_PROSPECTIVE_RETAINED_V1'
_ORDERED_MC_REVIEW_BYTES = 32_768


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


def _origin_paths(repo, pin, day):
    day = checked_day(day).isoformat()
    _, paths = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', pin, '--', f'{PREFIX}/{day}/')
    return [path for path in paths.splitlines() if path.endswith('.origin.json')]


def verify_day_records(repo, pin, day, *, holds=None, synthetic_local=False):
    """Replay each durable server-origin proof before admitting its frozen ciphertext."""
    from .origin import verify_shadow_origin

    repo = archive._remote(repo, synthetic_local=synthetic_local)
    saved_packets, ancestors = {}, {}
    for path in _origin_paths(repo, pin, day):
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
            if run not in saved_packets:
                _run_manifest_path(run)  # Validate the run component before using it as a path.
                data = archive.read_blob_bytes(repo, pin, f'{PREFIX}/runs/{run}.github-origin.json', max_bytes=131_072)
                retained = json.loads(data)
                saved_packets[run] = digest(retained), restore_server_evidence(retained)
            wire_sha, packets = saved_packets[run]
            replayed = verify_shadow_origin(row, raw_cipher=first[0], expected_run_id=run, expected_code_sha=code,
                archive_revision=revision, producer=packets['producer'], readback=packets['readback'])
            replayed.pop('evidence_sha256')
            archive.need(dict(replayed, server_evidence_sha256=wire_sha) == claimed,
                         'GORICAL_ARCHIVED_ORIGIN_PROOF_CHANGED')
        except (KeyError, TypeError, ValueError) as error:
            if holds is None:
                raise
            holds[type(error).__name__] += 1
        else:
            yield row, first[0], proof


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


def score_preview_source(repo, pin, day, revision, *, code_commit, run_id):
    """Read the exact new score revision and its run-bound preview metadata."""
    path, receipt_path = _score_paths(day, revision)
    body = archive.read_blob_bytes(repo, pin, path, max_bytes=32_768)
    raw_receipt = archive.read_blob_bytes(repo, pin, receipt_path, max_bytes=4096)
    archive.need(body is not None and raw_receipt is not None, 'GORICAL_SCORE_PREVIEW_PAIR_REQUIRED')
    receipt, report = json.loads(raw_receipt), json.loads(body)
    archive.need(type(receipt) is dict and receipt.keys() == {'schema', 'evaluation_sha256', 'report_sha256',
                 'official_index_commit', 'scoring_code_commit', 'preview_refresh'}
                 and receipt['schema'] == 'GORICAL_SCORE_PROVENANCE_V1'
                 and receipt['evaluation_sha256'] == revision and receipt['report_sha256'] == sha256(body).hexdigest()
                 and receipt['scoring_code_commit'] == code_commit and archive.COMMIT.fullmatch(code_commit)
                 and type(report) is dict and report['day_jst'] == day and report['evaluation_sha256'] == revision
                 and report['schema'] == 'GORICAL_OFFICIAL_SHADOW_SCORE_V1' and _preview_eligible(report),
                 'GORICAL_SCORE_PREVIEW_BINDING')
    refresh, official_pin = receipt['preview_refresh'], receipt['official_index_commit']
    _check_preview_refresh(refresh)
    archive.need(refresh['run_id'] == run_id and type(official_pin) is str and archive.COMMIT.fullmatch(official_pin),
                 'GORICAL_SCORE_PREVIEW_RUN_OR_INDEX')
    status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', official_pin, pin, okay=True)
    archive.need(status == 0, 'GORICAL_SCORE_PREVIEW_INDEX_ANCESTRY')
    return dict(official_index_commit=official_pin, observed_at=refresh['observed_at'], scored=report['counts']['scored'])


def append_score_revision(repo, day, report, *, official_index_commit, code_commit, refresh=None, synthetic_local=False):
    """Append an aggregate official result revision once under its evidence digest."""
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    day = checked_day(day).isoformat()
    archive.need(report['day_jst'] == day and report['schema'] == 'GORICAL_OFFICIAL_SHADOW_SCORE_V1',
                 'GORICAL_SCORE_REPORT_REQUIRED')
    revision = report['evaluation_sha256']
    path, receipt_path = _score_paths(day, revision)
    archive.need(all(type(value) is str and archive.COMMIT.fullmatch(value)
                     for value in (official_index_commit, code_commit)), 'GORICAL_SCORE_PROVENANCE_REQUIRED')
    content = (json.dumps(report, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()
    archive.need(len(content) <= 32_768, 'GORICAL_SCORE_REPORT_TOO_LARGE')
    receipt = dict(schema='GORICAL_SCORE_PROVENANCE_V1', official_index_commit=official_index_commit,
                   scoring_code_commit=code_commit, evaluation_sha256=revision,
                   report_sha256=sha256(content).hexdigest())
    if refresh is not None:
        _check_preview_refresh(refresh)
        archive.need(_preview_eligible(report), 'GORICAL_SCORE_PREVIEW_RESULT_REQUIRED')
        receipt['preview_refresh'] = refresh
    receipt_bytes = (json.dumps(receipt, sort_keys=True, separators=(',', ':')) + '\n').encode()
    for _ in range(3):
        head = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        before = archive.read_blob_bytes(repo, head, path, max_bytes=32_768)
        provenance = archive.read_blob_bytes(repo, head, receipt_path, max_bytes=4096)
        archive.need((before is None) == (provenance is None), 'GORICAL_SCORE_ARCHIVE_PAIR_INCOMPLETE')
        if before is not None:
            previous = json.loads(provenance)
            archive.need(before == content and previous.get('evaluation_sha256') == revision and
                         previous.get('report_sha256') == receipt['report_sha256'],
                         'GORICAL_SCORE_EVIDENCE_DIGEST_CONFLICT')
            result = dict(written=False, revision=head)
            if refresh is not None:
                retained = previous.get('preview_refresh', {})
                result['preview'] = (type(retained) is dict and retained.get('run_id') == refresh['run_id']
                                     and previous.get('scoring_code_commit') == code_commit)
            return result
        status, after = archive._push_archive_files(
            repo, head, {path: content, receipt_path: receipt_bytes}, 'archive(keirin): GORICAL official score revision')
        if status == 0:
            result = dict(written=True, revision=after)
            if refresh is not None:
                result['preview'] = True
            return result
    raise archive.GitCipherArchiveError('GORICAL_SCORE_CONCURRENT_WRITE_EXHAUSTED')


def ordered_mc_review_scope(repo, pin, study):
    """Identify the official result indexes and encrypted P1s relevant to the fixed study."""
    archive.need(type(pin) is str and archive.COMMIT.fullmatch(pin), 'GORICAL_ORDERED_MC_REVIEW_PIN')
    first, last = (checked_day(study[key]) for key in ('first_day', 'last_day'))
    days = [(first + timedelta(days=offset)).isoformat() for offset in range((last - first).days + 1)]
    paths = [f'{official.ROOT}/{day}/index.json' for day in days] + [f'{PREFIX}/{day}' for day in days]
    _, tree = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '--full-tree', pin, '--', *paths)
    return digest(dict(study_sha256=checked_sha(study['study_sha256']), input_trees=tree.splitlines()))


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


def read_ordered_mc_review(repo, pin, study, scope):
    raw = archive.read_blob_bytes(repo, pin, _ordered_mc_review_path(study, scope), max_bytes=_ORDERED_MC_REVIEW_BYTES)
    if raw is None:
        return None
    retained = json.loads(raw)
    sealed = {key: value for key, value in retained.items() if key != 'evidence_sha256'}
    archive.need(retained.keys() == {'schema', 'official_index_commit', 'scoring_code_commit', 'input_tree_sha256',
                                     'report', 'research_decision', 'evidence_sha256'}
                 and retained['schema'] == _ORDERED_MC_REVIEW_SCHEMA
                 and retained['evidence_sha256'] == digest(sealed) and retained['input_tree_sha256'] == scope
                 and all(type(retained[key]) is str and archive.COMMIT.fullmatch(retained[key])
                         for key in ('official_index_commit', 'scoring_code_commit')),
                 'GORICAL_ORDERED_MC_REVIEW_RECEIPT')
    _check_ordered_mc_period(retained['report'], study)
    _check_ordered_mc_research_decision(retained, study)
    official_pin = retained['official_index_commit']
    ancestry, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', official_pin, pin, okay=True)
    archive.need(ancestry == 0 and ordered_mc_review_scope(repo, official_pin, study) == scope,
                 'GORICAL_ORDERED_MC_REVIEW_RECEIPT_SCOPE')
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


def append_ordered_mc_review(repo, pin, code, study, scope, report, *, synthetic_local=False):
    """Retain a closed aggregate and recompute the research decision on official corrections."""
    _check_ordered_mc_period(report, study)
    archive.need(all(type(value) is str and archive.COMMIT.fullmatch(value) for value in (pin, code)),
                 'GORICAL_ORDERED_MC_REVIEW_PROVENANCE')
    path = _ordered_mc_review_path(study, scope)
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    archive.need(ordered_mc_review_scope(repo, pin, study) == scope, 'GORICAL_ORDERED_MC_REVIEW_SCOPE')
    for _ in range(3):
        head = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        lineage, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, head, okay=True)
        archive.need(lineage == 0, 'GORICAL_ORDERED_MC_REVIEW_LINEAGE')
        if ordered_mc_review_scope(repo, head, study) != scope:
            return dict(written=False, state='HELD_ORDERED_MC_REVIEW_SCOPE_CHANGED')
        existing = read_ordered_mc_review(repo, head, study, scope)
        if existing is not None:
            return dict(written=False, archive_commit=head, retained_evidence_sha256=existing['evidence_sha256'],
                        research_decision=existing['research_decision'])
        _, listing = archive._cmd(repo, '--no-replace-objects', 'log', '--first-parent', '--no-renames',
                                  '--diff-filter=A', '-1', '--format=', '--name-only', head, '--', path.rsplit('/', 1)[0])
        previous_paths = listing.splitlines()
        archive.need(len(previous_paths) <= 1, 'GORICAL_ORDERED_MC_PRIOR_REVIEW')
        previous = None
        if previous_paths:
            prior_scope = previous_paths[0].rsplit('/', 1)[-1].removesuffix('.json')
            previous = read_ordered_mc_review(repo, head, study, prior_scope)
            archive.need(previous is not None, 'GORICAL_ORDERED_MC_PRIOR_REVIEW')
            lineage, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                                      previous['official_index_commit'], pin, okay=True)
            archive.need(lineage == 0, 'GORICAL_ORDERED_MC_REVIEW_PIN_OUTDATED')
        decision = _ordered_mc_research_decision(report, study, previous)
        retained = dict(schema=_ORDERED_MC_REVIEW_SCHEMA, official_index_commit=pin, scoring_code_commit=code,
                        input_tree_sha256=scope, report=report, research_decision=decision)
        retained['evidence_sha256'] = digest(retained)
        raw = (json.dumps(retained, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()
        archive.need(len(raw) <= _ORDERED_MC_REVIEW_BYTES, 'GORICAL_ORDERED_MC_REVIEW_BYTES')
        result, after = archive._push_archive_files(repo, head, {path: raw}, 'archive(keirin): GORICAL ordered calibration review')
        if result == 0:
            latest = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
            archive.need(read_ordered_mc_review(repo, latest, study, scope) == retained,
                         'GORICAL_ORDERED_MC_REVIEW_READBACK')
            return dict(written=True, archive_commit=after, retained_evidence_sha256=retained['evidence_sha256'],
                        research_decision=decision)
    raise archive.GitCipherArchiveError('GORICAL_ORDERED_MC_REVIEW_CONCURRENT_WRITE_EXHAUSTED')
