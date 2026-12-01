"""Continue one sealed DT-R1, Codex, or order-only batch from GitHub evidence."""

from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
from itertools import islice, zip_longest
import json
import os
from pathlib import Path
import re
import subprocess
from time import sleep
from urllib.parse import urlencode
from zipfile import BadZipFile, ZipFile

from race_ai.keirin_github_origin_evidence import _time
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from scripts.keirin_dt_r1_future_readback import POLICY, _cipher_packet, fetch_report
from scripts.keirin_official_sp_watchdog import (
    Hold, REPO, REPO_ID, REPO_API, call_gh, decode, listing, main_head, metadata,
    positive_id, require, sha, utc,
)


SCHEMA = 'DT_R1_ACTIONS_SEALED_FOLLOWUP_V1'
WORKFLOW = 'keirin-result-live.yml'
WORKFLOW_PATH = f'.github/workflows/{WORKFLOW}'
WORKFLOW_API = f'{REPO_API}/actions/workflows/{WORKFLOW}'
WORKFLOW_REF = f'{REPO}/.github/workflows/keirin-pr71-watchdog.yml@refs/heads/main'
WORKFLOW_NAME = 'KEIRIN result updates'
READER_EVENT = 'keirin-sealed-readback-finished'
READER_POLLS = 5
READER_POLL_SECONDS = 3
LOOKBACK = timedelta(hours=3)
T15 = timedelta(seconds=POLICY.minimum_margin_seconds)
MAX_MANIFEST_BYTES = 2_000_000
MAX_RUNS = 100
MAX_CANDIDATES = 3
MAX_RACES = 600  # Same cap as the existing official records schema.
QUEUED = ('requested', 'queued', 'pending', 'waiting')
RUN_ID = r'[1-9][0-9]{0,17}'
LABEL = re.compile(rf'KEIRIN sealed ([a-z0-9-]+) ({RUN_ID}|-) ({RUN_ID}|-)')
DIGEST = re.compile(r'[0-9a-f]{64}')
PRODUCERS = {
    'dt-r1-shadow': ('dt-r1', 'DT_R1', 'DT', 'DT_ONLY_FUTURE_SHADOW'),
    'codex-shadow': ('codex', 'KEIRIN_CODEX', 'CODEX', 'CODEX_ONLY_FUTURE_SHADOW'),
    'dt-r1-order-shadow': ('dt-r1-order', 'DT_R1_ORDER_ONLY', 'DT_R1_ORDER_ONLY', 'DT_R1_ORDER_ONLY_FUTURE_SHADOW'),
    'dt-r1-order-half-lap-shadow': ('dt-r1-order', 'DT_R1_ORDER_ONLY', 'DT_R1_ORDER_ONLY',
                                    'DT_R1_ORDER_ONLY_FUTURE_SHADOW'),
}
FAMILIES = {item[0] for item in PRODUCERS.values()}
READERS = {family + '-readback': family for family in FAMILIES}
RETAINERS = {family + '-retain' for family in FAMILIES}


def _run_identity(run, workflow_id):
    return (isinstance(run, dict) and positive_id(run.get('id'))
            and run.get('workflow_id') == workflow_id and run.get('head_branch') == 'main'
            and run.get('path') == WORKFLOW_PATH and sha(run.get('head_sha'))
            and all(isinstance(run.get(key), dict) and run[key].get('id') == REPO_ID
                    and run[key].get('full_name') == REPO for key in ('repository', 'head_repository')))


def _trusted_runtime(environ, checkout_sha):
    require(environ.get('GITHUB_ACTIONS') == 'true' and environ.get('GITHUB_REPOSITORY') == REPO
            and environ.get('GITHUB_REPOSITORY_ID') == str(REPO_ID)
            and environ.get('GITHUB_REF') == 'refs/heads/main'
            and environ.get('GITHUB_WORKFLOW_REF') == WORKFLOW_REF
            and environ.get('GITHUB_EVENT_NAME') in ('schedule', 'workflow_run', 'repository_dispatch')
            and sha(checkout_sha) and environ.get('GITHUB_SHA') == checkout_sha, 'HOLD_UNTRUSTED_ACTIONS_RUNTIME')


def _label(run):
    title = run.get('display_title')
    match = LABEL.fullmatch(title) if isinstance(title, str) else None
    if not match:
        return None
    mode, producer, reader = match.groups()
    present = producer != '-' and producer != str(run['id'])
    if mode in PRODUCERS:
        valid = reader == '-' and (producer == '-' if mode == 'dt-r1-shadow' else present)
    elif mode in READERS:
        valid = present and reader == '-'
    else:
        valid = mode in RETAINERS and present and reader not in ('-', producer, str(run['id']))
    return (mode, producer, reader) if valid else None


def _history(gh, workflow_id, now):
    since = (now - LOOKBACK).strftime('%Y-%m-%dT%H:%M:%SZ')
    query = urlencode(dict(branch='main', event='workflow_dispatch', created='>=' + since, per_page=MAX_RUNS))
    rows, total = listing(metadata(gh, WORKFLOW_API + '/runs?' + query), 'workflow_runs', MAX_RUNS,
                          'HOLD_SEALED_HISTORY_UNVERIFIED')
    require(len(rows) == total, 'HOLD_SEALED_HISTORY_INCOMPLETE')
    runs, dispatched = {}, set()
    for row in rows:
        require(_run_identity(row, workflow_id) and row.get('event') == 'workflow_dispatch'
                and row.get('status') in (*QUEUED, 'in_progress', 'completed'), 'HOLD_SEALED_RUN_IDENTITY')
        if utc(row.get('created_at'), now) < now - LOOKBACK:
            continue
        run_id = str(row['id'])
        require(run_id not in runs, 'HOLD_SEALED_HISTORY_UNVERIFIED')
        label = _label(row)
        runs[run_id] = (row, label)
        if label is not None:
            dispatched.add(label[:2])
    return runs, dispatched


def _queue_clear(gh, workflow_id):
    for status in QUEUED:
        query = f'?branch=main&status={status}&per_page=1'
        rows, total = listing(metadata(gh, WORKFLOW_API + '/runs' + query), 'workflow_runs', 1,
                              'HOLD_SHARED_RESULT_QUEUE_UNVERIFIED')
        if total:
            require(_run_identity(rows[0], workflow_id), 'HOLD_SHARED_RESULT_QUEUE_UNVERIFIED')
            raise Hold('HOLD_SHARED_RESULT_QUEUE')


def _ready(run):
    return (run['status'] == 'completed' and run.get('conclusion') == 'success'
            and type(run.get('run_attempt')) is int and run['run_attempt'] == 1)


def _canonical_reader(gh, workflow_id, run_id, now):
    run = metadata(gh, f'{REPO_API}/actions/runs/{run_id}')
    reason = 'HOLD_UNTRUSTED_SIGNALED_READER'
    require(_run_identity(run, workflow_id) and run['id'] == int(run_id)
            and run.get('event') == 'workflow_dispatch' and type(run.get('run_attempt')) is int
            and run['run_attempt'] == 1, reason)
    label = _label(run)
    require(label is not None and label[0] in READERS
            and utc(run.get('created_at'), now, reason) >= now - LOOKBACK, reason)
    return run, label


def _wait_for_reader(gh, workflow_id, trigger, now, wait):
    # The sender uploads its receipt first, then GitHub marks the whole run complete.
    payload = trigger.get('client_payload') if isinstance(trigger, dict) else None
    require(isinstance(payload, dict) and set(payload) == {'run_id'}
            and trigger.get('action') == READER_EVENT and isinstance(payload['run_id'], str)
            and re.fullmatch(RUN_ID, payload['run_id']) is not None, 'HOLD_UNTRUSTED_READER_WAKE')
    for attempt in range(READER_POLLS):
        reader, label = _canonical_reader(gh, workflow_id, payload['run_id'], now)
        if reader.get('status') == 'completed':
            require(_ready(reader), 'HOLD_SIGNALED_READER_FAILED')
            return reader, label
        require(reader.get('status') in (*QUEUED, 'in_progress'), 'HOLD_UNTRUSTED_SIGNALED_READER')
        if attempt + 1 < READER_POLLS:
            wait(READER_POLL_SECONDS)
    raise Hold('HOLD_SIGNALED_READER_PENDING')


def _candidates(runs, dispatched, now, triggered_run_id):
    # Prioritize the completion that woke us. A scheduled scan leaves room for both stages.
    readbacks, retentions = [], []
    ordered = sorted(runs.items(), key=lambda item: utc(item[1][0]['created_at'], now), reverse=True)
    for run_id, (source, label) in ordered:
        if label is None or not _ready(source):
            continue
        mode, producer_id, _ = label
        if mode in PRODUCERS:
            target = PRODUCERS[mode][0] + '-readback'
            if (target, run_id) in dispatched:
                continue
            candidate = target, source, label, None
            lane = readbacks
        elif mode in READERS and producer_id in runs:
            target = READERS[mode] + '-retain'
            producer, producer_label = runs[producer_id]
            if ((target, producer_id) in dispatched or not _ready(producer) or producer_label is None
                    or producer_label[0] not in PRODUCERS or PRODUCERS[producer_label[0]][0] != READERS[mode]):
                continue
            candidate = target, producer, producer_label, source
            lane = retentions
        else:
            continue
        if run_id == triggered_run_id:
            yield candidate
        else:
            lane.append(candidate)
    for pair in zip_longest(readbacks, retentions):
        yield from (candidate for candidate in pair if candidate is not None)


def _receipt(client, run):
    receipt = fetch_report(client, str(run['id']))
    report = receipt['report']
    witness = receipt['packet']['run']
    require(receipt['commit'] == run['head_sha'] and receipt['run_id'] == run['id']
            and witness['display_title'] == run['display_title'] and _ready(witness)
            and report.get('reader_run_id') == str(run['id']) and report.get('reader_code_commit') == run['head_sha']
            and date.fromisoformat(report['day_jst']).isoformat() == report['day_jst']
            and sha(report.get('source_archive_commit'))
            and bool(DIGEST.fullmatch(str(report.get('manifest_sha256', ''))))
            and report.get('production_promoted') is False
            and all(type(report.get(key)) is int and report[key] == 0
                    for key in ('provider_source_requests', 'state_writes', 'training_runs')),
            'HOLD_SEALED_RECEIPT_UNVERIFIED')
    return receipt


def _counts(report, *keys):
    values = [report.get(key) for key in keys]
    return (all(type(value) is int and 1 <= value <= MAX_RACES for value in values)
            and values == sorted(values))


def _deadlines_from_cipher(client, first, family):
    """Check eligibility from the authenticated manifest without extracting forecast files."""
    report = first['report']
    cipher = _cipher_packet(client, str(first['run_id']), first, codex=family == 'codex',
                            order_only=family == 'dt-r1-order')
    reason = 'HOLD_PRODUCER_MANIFEST_UNVERIFIED'
    try:
        with ZipFile(BytesIO(cipher['archive_bytes'])) as archive:
            manifests = [item for item in archive.infolist() if item.filename == 'manifest.json']
            require(len(manifests) == 1 and 0 < manifests[0].file_size <= MAX_MANIFEST_BYTES, reason)
            raw = archive.read(manifests[0])
    except (BadZipFile, OSError, RuntimeError):
        raise Hold(reason) from None
    require(sha256(raw).hexdigest() == report['manifest_sha256'], reason)
    entries = decode(raw, MAX_MANIFEST_BYTES, reason).get('entries')
    require(type(entries) is list and len(entries) == report['registered_races'], reason)
    eligible = {entry['slot_sha256']: _time(entry['clocks']['cutoff_at']) - T15 for entry in entries
                if entry['state'] == 'SEALED_PENDING_INDEPENDENT_READBACK' and entry.get('cipher') is not None}
    require(len(eligible) == report['locally_saved_before_t15'], reason)
    return eligible


def _check_receipts(client, producer_run, producer_label, reader, now):
    mode, peer, _ = producer_label
    family, schema, stem, scope = PRODUCERS[mode]
    first = _receipt(client, producer_run)
    produced = first['report']
    require(produced.get('schema') == schema + '_FUTURE_SHADOW_SUMMARY_V1' and produced.get('scope') == scope
            and produced.get('state') == stem + '_SHADOW_SAVED_PENDING_INDEPENDENT_READBACK'
            and produced.get('frozen_model_verified') is True
            and type(produced.get('result_reads')) is int and produced['result_reads'] == 0
            and _counts(produced, 'locally_saved_before_t15', 'new_encrypted_forecasts',
                        'source_admitted_races', 'registered_races')
            and produced.get('cipher_files') == produced['new_encrypted_forecasts']
            and (produced.get('dt_producer_run_id') is None if peer == '-' else
                 produced.get('dt_producer_run_id') == peer), 'HOLD_PRODUCER_RECEIPT_UNVERIFIED')
    if reader is None:
        deadlines = _deadlines_from_cipher(client, first, family)
        require(max(now, first['completed_at']) < max(deadlines.values()), 'HOLD_PRODUCER_T15_CLOSED')
        return
    second = _receipt(client, reader)
    observed = second['report']
    model = observed.get('model', {})
    expected_model = 'keirin-conditional-order-trees-v1' if family == 'codex' else 'chatgpt-dt-r1'
    features = {'dt-r1': 462, 'dt-r1-order': 106, 'codex': None}
    require(observed.get('schema') == 'DT_R1_FUTURE_SHADOW_READBACK_V1'
            and observed.get('state') == 'CIPHERTEXT_VERIFIED_PENDING_SERVER_PROOF'
            and observed.get('producer_run_id') == str(producer_run['id'])
            and observed.get('producer_code_commit') == producer_run['head_sha']
            and observed.get('producer_job_id') == first['job_id'] != second['job_id']
            and observed.get('producer_receipt_artifact_id') == first['artifact_id'] != second['artifact_id']
            and observed.get('producer_receipt_archive_sha256') == first['archive_sha256']
            and second['started_at'] >= first['completed_at']
            and all(observed.get(key) == produced[key] for key in
                    ('day_jst', 'source_archive_commit', 'manifest_sha256', 'registered_races'))
            and _counts(observed, 'locally_read_back_before_t15', 'verified_cipher_files', 'registered_races')
            and observed.get('verified_cipher_files') == produced['new_encrypted_forecasts']
            and type(observed.get('records')) is list and len(observed['records']) == observed['verified_cipher_files']
            and isinstance(model, dict) and model.get('model_id') == expected_model
            and bool(DIGEST.fullmatch(str(model.get('model_sha256', ''))))
            and model.get('feature_count') == features[family]
            and all(observed.get(key) is False for key in ('independent_server_timing_verified',
                    'owner_decryption_verified', 'source_authenticated', 'official_result_verified')),
            'HOLD_READER_RECEIPT_UNVERIFIED')
    deadlines = _deadlines_from_cipher(client, first, family)
    require(any(deadlines.get(row['slot_sha256']) == _time(row['cutoff_at']) - T15 >= second['completed_at']
                for row in observed['records']), 'HOLD_READER_T15_CLOSED')


def continue_once(gh, client, *, environ, checkout_sha, trigger_payload, now, wait=sleep):
    """Dispatch one allowlisted continuation, or return a fixed receipt status."""
    try:
        _trusted_runtime(environ, checkout_sha)
        require(main_head(gh) == checkout_sha, 'HOLD_MAIN_HEAD_CHANGED')
        workflow = metadata(gh, WORKFLOW_API)
        workflow_id = workflow.get('id')
        require(positive_id(workflow_id) and workflow.get('path') == WORKFLOW_PATH
                and workflow.get('name') == WORKFLOW_NAME and workflow.get('state') == 'active',
                'HOLD_RESULT_WORKFLOW_UNVERIFIED')
        triggered_run_id = None
        signaled = None
        if environ['GITHUB_EVENT_NAME'] == 'repository_dispatch':
            signaled = _wait_for_reader(gh, workflow_id, trigger_payload, now, wait)
            triggered_run_id = str(signaled[0]['id'])
        elif environ['GITHUB_EVENT_NAME'] == 'workflow_run':
            trigger = trigger_payload.get('workflow_run') if isinstance(trigger_payload, dict) else None
            require(_run_identity(trigger, workflow_id) and trigger.get('event') == 'workflow_dispatch'
                    and _label(trigger) is not None
                    and trigger.get('status') == 'completed'
                    and trigger.get('conclusion') == 'success', 'HOLD_UNTRUSTED_WORKFLOW_TRIGGER')
            triggered_run_id = str(trigger['id'])
        runs, dispatched = _history(gh, workflow_id, now)
        if signaled is not None:
            listed, label = runs.get(triggered_run_id, ({}, None))
            require(label == signaled[1] and listed.get('head_sha') == signaled[0]['head_sha'],
                    'HOLD_SIGNALED_READER_HISTORY_UNVERIFIED')
            # The single-run response may already be final while the list is still stale.
            runs[triggered_run_id] = signaled
        reason = 'NO_ELIGIBLE_SEALED_FOLLOWUP'
        candidates = _candidates(runs, dispatched, now, triggered_run_id)
        if signaled is not None:
            candidates = (row for row in candidates if row[3] is not None and str(row[3]['id']) == triggered_run_id)
        for number, (target, producer, label, reader) in enumerate(islice(candidates, MAX_CANDIDATES)):
            if number == 0:
                _queue_clear(gh, workflow_id)
            try:
                _check_receipts(client, producer, label, reader, now)
            except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
                reason = str(error) if type(error) is Hold else 'HOLD_SEALED_RECEIPT_UNVERIFIED'
                if getattr(client, 'stopped_reason', None):
                    break
                continue
            latest_runs, latest = _history(gh, workflow_id, now)
            producer_id = str(producer['id'])
            require((target, producer_id) not in latest, 'HOLD_FOLLOWUP_ALREADY_DISPATCHED')
            for source in (producer,) if reader is None else (producer, reader):
                current, current_label = latest_runs.get(str(source['id']), ({}, None))
                require(current_label == _label(source) and current.get('head_sha') == source['head_sha'],
                        'HOLD_SEALED_SOURCE_RUN_CHANGED')
                if signaled is not None and source is reader:
                    current, current_label = _canonical_reader(gh, workflow_id, triggered_run_id, now)
                    require(current_label == _label(source) and current['head_sha'] == source['head_sha'],
                            'HOLD_SEALED_SOURCE_RUN_CHANGED')
                require(_ready(current), 'HOLD_SEALED_SOURCE_RUN_CHANGED')
            _queue_clear(gh, workflow_id)
            require(main_head(gh) == checkout_sha, 'HOLD_MAIN_HEAD_CHANGED')
            fields = ['-f', 'ref=main', '-f', f'inputs[mode]={target}',
                      '-f', f'inputs[dt_r1_producer_run]={producer_id}']
            if reader is not None:
                fields.extend(('-f', f"inputs[dt_r1_readback_run]={reader['id']}"))
            gh(('api', '--hostname', 'github.com', '--method', 'POST', WORKFLOW_API + '/dispatches', *fields))
            return dict(schema=SCHEMA, state='DISPATCHED_SEALED_FOLLOWUP', mode=target,
                        producer_run_id=producer_id, readback_run_id=None if reader is None else str(reader['id']))
    except Hold as error:
        reason = str(error)
    except (OSError, ValueError, subprocess.SubprocessError):
        reason = 'HOLD_GITHUB_FOLLOWUP_UNAVAILABLE'
    return dict(schema=SCHEMA, state=reason)


def main():
    try:
        _trusted_runtime(os.environ, os.environ.get('GITHUB_SHA'))
        token = os.environ.get('GH_TOKEN')
        require(bool(token), 'HOLD_ACTIONS_TOKEN_UNAVAILABLE')
        checkout = subprocess.run(['git', 'rev-parse', '--verify', 'HEAD'], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True, check=True, timeout=5).stdout.strip()
        trigger = None
        if os.environ['GITHUB_EVENT_NAME'] in ('workflow_run', 'repository_dispatch'):
            with Path(os.environ['GITHUB_EVENT_PATH']).open('rb') as stream:
                trigger = decode(stream.read(2_000_001), 2_000_000, 'HOLD_UNTRUSTED_WORKFLOW_TRIGGER')
        result = continue_once(call_gh, GitHubEvidenceClient(token=token), environ=os.environ,
                               checkout_sha=checkout, trigger_payload=trigger, now=datetime.now(timezone.utc))
    except Hold as error:
        result = dict(schema=SCHEMA, state=str(error))
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        result = dict(schema=SCHEMA, state='HOLD_GITHUB_FOLLOWUP_UNAVAILABLE')
    print(json.dumps(result, sort_keys=True, allow_nan=False))


if __name__ == '__main__':
    main()
