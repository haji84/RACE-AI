"""Continue one sealed forecasting or prospective research stage from GitHub evidence."""

import argparse
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
from itertools import islice, zip_longest
import json
import os
from pathlib import Path
import re
import subprocess
from time import monotonic, sleep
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
RETAINED_EVENT = 'keirin-dt-r1-retained'
CODEX_CLAIM = 'keirin-codex-initial-'
PROSPECTIVE_EVENT = 'keirin-dt-r1-prospective-finished'
READER_POLLS = 5
READER_POLL_SECONDS = 3
PROSPECTIVE_RECOVERY_WINDOW = timedelta(minutes=10)
LOOKBACK = timedelta(hours=3)
T15 = timedelta(seconds=POLICY.minimum_margin_seconds)
MAX_MANIFEST_BYTES = 2_000_000
MAX_RUNS = 100
MAX_CANDIDATES = 3
MAX_RACES = 600  # Same cap as the existing official records schema.
JST = timezone(timedelta(hours=9))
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
PROSPECTIVE_BASE = 'dt-r1-official-prospective-base'
PROSPECTIVE_FREEZES = {
    'dt-r1-official-line-relationship-freeze': ('LINE_RELATIONSHIP', 'ARCHIVED_TWO_YEAR_FITS_OFFICIAL_SEVEN_JST_DAY_RESEARCH'),
    'dt-r1-official-back-third-freeze': ('BACK_THIRD', 'ARCHIVED_BACK_THIRD_FIT_OFFICIAL_SEVEN_JST_DAY_RESEARCH'),
}
PROSPECTIVE_READERS = {mode.removesuffix('-freeze') + '-rescore': mode for mode in PROSPECTIVE_FREEZES}
PROSPECTIVE_FINISHES = PROSPECTIVE_FREEZES.keys() | PROSPECTIVE_READERS.keys()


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
    if mode == PROSPECTIVE_BASE:
        valid = producer == reader == '-'
    elif mode in PROSPECTIVE_FREEZES:
        valid = present and reader == '-'
    elif mode in PROSPECTIVE_READERS:
        valid = present and reader not in ('-', producer, str(run['id']))
    elif mode in PRODUCERS:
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


def _ready(run, *, allow_failure=False):
    conclusions = ('success', 'failure') if allow_failure else ('success',)
    return (run['status'] == 'completed' and run.get('conclusion') in conclusions
            and type(run.get('run_attempt')) is int and run['run_attempt'] == 1)


def _canonical_reader(gh, workflow_id, run_id, now, *, allowed_modes=READERS):
    run = metadata(gh, f'{REPO_API}/actions/runs/{run_id}')
    reason = 'HOLD_UNTRUSTED_SIGNALED_READER'
    require(_run_identity(run, workflow_id) and run['id'] == int(run_id)
            and run.get('event') == 'workflow_dispatch' and type(run.get('run_attempt')) is int
            and run['run_attempt'] == 1, reason)
    label = _label(run)
    require(label is not None and label[0] in allowed_modes
            and utc(run.get('created_at'), now, reason) >= now - LOOKBACK, reason)
    return run, label


def _wait_for_reader(gh, workflow_id, trigger, now, wait, *, event=READER_EVENT):
    # The sender uploads its receipt first, then GitHub marks the whole run complete.
    payload = trigger.get('client_payload') if isinstance(trigger, dict) else None
    require(isinstance(payload, dict) and set(payload) == {'run_id'}
            and trigger.get('action') == event and isinstance(payload['run_id'], str)
            and re.fullmatch(RUN_ID, payload['run_id']) is not None, 'HOLD_UNTRUSTED_READER_WAKE')
    prospective = event == PROSPECTIVE_EVENT
    modes = PROSPECTIVE_FINISHES if prospective else READERS
    if event == RETAINED_EVENT:
        modes = {'dt-r1-retain'}
    for attempt in range(READER_POLLS):
        reader, label = _canonical_reader(gh, workflow_id, payload['run_id'], now, allowed_modes=modes)
        if reader.get('status') == 'completed':
            require(_ready(reader, allow_failure=prospective), 'HOLD_SIGNALED_READER_FAILED')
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
    timely = [deadlines[row['slot_sha256']] for row in observed['records']
              if deadlines.get(row['slot_sha256']) == _time(row['cutoff_at']) - T15 >= second['completed_at']]
    require(timely, 'HOLD_READER_T15_CLOSED')
    return produced['day_jst'], max(timely), second['completed_at']


def _start_codex_after_retention(gh, client, workflow_id, signal, *, checkout_sha, now, current_time, claim=None):
    """Start independent inference from an existing and timely DT-R1 retention."""
    retained, label = signal
    reason = 'HOLD_CODEX_RETENTION_UNVERIFIED'
    _, producer_id, reader_id = label
    require(retained.get('actor', {}).get('id') == 41898282, 'HOLD_UNTRUSTED_CODEX_RETENTION')
    claim_name = CODEX_CLAIM + producer_id
    claim_path = f'{REPO_API}/actions/artifacts?' + urlencode(dict(name=claim_name, per_page=2))
    claim_reason = 'HOLD_CODEX_CLAIM_UNVERIFIED'
    claims, count = listing(metadata(gh, claim_path), 'artifacts', 2, claim_reason)
    require(count == len(claims) <= 1, claim_reason)
    if claim is None:
        require(not claims, 'HOLD_CODEX_ALREADY_ATTEMPTED')
    else:
        run_id, artifact_id, planned = claim
        require(len(claims) == 1 and claims[0]['name'] == claim_name and claims[0]['id'] == artifact_id
                and claims[0].get('expired') is False and claims[0].get('workflow_run') == dict(
                    id=run_id, repository_id=REPO_ID, head_repository_id=REPO_ID,
                    head_branch='main', head_sha=checkout_sha)
                and planned.get('state') == 'READY_CODEX_INITIAL_FORECAST'
                and planned.get('producer_run_id') == producer_id
                and planned.get('retention_run_id') == str(retained['id']), claim_reason)
    runs, dispatched = _history(gh, workflow_id, now)
    require(('codex-shadow', producer_id) not in dispatched, 'HOLD_CODEX_ALREADY_ATTEMPTED')
    producer, producer_label = runs.get(producer_id, ({}, None))
    reader, reader_label = runs.get(reader_id, ({}, None))
    require(producer_label == ('dt-r1-shadow', '-', '-') and reader_label == ('dt-r1-readback', producer_id, '-')
            and _ready(producer) and _ready(reader), reason)
    day, deadline, read_at = _check_receipts(client, producer, producer_label, reader, now)
    proof = fetch_report(client, str(retained['id']))
    report = proof['report']
    require(proof['run_id'] == retained['id'] and proof['commit'] == retained['head_sha']
            and proof['packet']['run']['display_title'] == retained['display_title']
            and _ready(proof['packet']['run']) and read_at <= proof['started_at']
            and report.get('retention_run_id') == str(retained['id'])
            and report.get('retention_code_commit') == retained['head_sha']
            and report.get('producer_run_id') == producer_id
            and report.get('state') == 'DT_R1_FUTURE_BATCH_APPENDED'
            and _counts(report, 'new_first_slots')
            and sha(report.get('archive_commit')) and sha(report.get('write_commit'))
            and type(report.get('provider_source_requests')) is int and report['provider_source_requests'] == 0
            and report.get('owner_plaintext_opened') is False and report.get('production_promoted') is False,
            reason)
    latest_runs, latest = _history(gh, workflow_id, now)
    require(('codex-shadow', producer_id) not in latest, 'HOLD_CODEX_ALREADY_ATTEMPTED')
    for source in (producer, reader, retained):
        row, observed_label = latest_runs.get(str(source['id']), ({}, None))
        require(observed_label == _label(source) and row.get('head_sha') == source['head_sha']
                and _ready(row), reason)
    _queue_clear(gh, workflow_id)
    require(main_head(gh) == checkout_sha, 'HOLD_MAIN_HEAD_CHANGED')
    current = current_time()
    require(day == current.astimezone(JST).date().isoformat() and current < deadline, 'HOLD_CODEX_T15_CLOSED')
    if claim is None:
        return dict(schema=SCHEMA, state='READY_CODEX_INITIAL_FORECAST', claim_name=claim_name, day_jst=day,
                    producer_run_id=producer_id, retention_run_id=str(retained['id']))
    unconfirmed = 'HOLD_CODEX_START_UNCONFIRMED'
    try:
        response = gh(('api', '--hostname', 'github.com', '--method', 'POST', WORKFLOW_API + '/dispatches',
                       '-f', 'ref=main', '-F', 'return_run_details=true', '-f', 'inputs[mode]=codex-shadow',
                       '-f', f'inputs[dossier_day]={day}', '-f', f'inputs[dt_r1_producer_run]={producer_id}'))
        run_id = decode(response, 4096, unconfirmed).get('workflow_run_id')
        require(positive_id(run_id), unconfirmed)
    except (Hold, OSError, ValueError, subprocess.SubprocessError) as error:
        raise Hold(unconfirmed) from error
    return dict(schema=SCHEMA, state='DISPATCHED_CODEX_INITIAL_FORECAST', day_jst=day,
                producer_run_id=producer_id, retention_run_id=str(retained['id']), codex_run_id=run_id)


def _prospective_root(run, label):
    mode, producer, baseline = label
    if mode == PROSPECTIVE_BASE:
        return str(run['id'])
    return producer if mode in PROSPECTIVE_FREEZES else baseline


def _prospective_pick(runs, now, *, root_id=None):
    """Select one stage for one explicitly enrolled JST day."""
    day = now.astimezone(JST).date()
    baselines = [row for row, label in runs.values() if label and label[0] == PROSPECTIVE_BASE
                 and utc(row['created_at'], now).astimezone(JST).date() == day
                 and (row['status'] != 'completed' or _ready(row))]
    require(len(baselines) < 2, 'HOLD_PROSPECTIVE_BASELINE_AMBIGUOUS')
    if not baselines or not _ready(baselines[0]):
        return None
    baseline = baselines[0]
    baseline_id = str(baseline['id'])
    if root_id is not None and root_id != baseline_id:
        return None

    stages = [(row, label) for row, label in runs.values() if label and label[0] in PROSPECTIVE_FINISHES
              and _prospective_root(row, label) == baseline_id]
    if any(row['status'] != 'completed' for row, _ in stages):
        return None
    require(all(_ready(row, allow_failure=True) for row, _ in stages), 'HOLD_PROSPECTIVE_STAGE_STOPPED')
    freezes, readbacks = [], []
    for mode in PROSPECTIVE_FREEZES:
        attempted = [row for row, label in stages if label[0] == mode]
        require(len(attempted) < 2, 'HOLD_PROSPECTIVE_FREEZE_AMBIGUOUS')
        if not attempted:
            freezes.append((mode, baseline, None))
            continue
        frozen = attempted[0]
        target = mode.removesuffix('-freeze') + '-rescore'
        readers = [label for _, label in runs.values() if label and label[:2] == (target, str(frozen['id']))]
        require(all(label[2] == baseline_id for label in readers), 'HOLD_PROSPECTIVE_READBACK_BASELINE_CHANGED')
        if _ready(frozen) and not readers:
            readbacks.append((target, baseline, frozen))
    remaining = readbacks or freezes
    return remaining[0] if remaining else None


def _prospective_receipt(client, run, now):
    try:
        receipt = fetch_report(client, str(run['id']))
    except ValueError as error:
        raise Hold('HOLD_PROSPECTIVE_RECEIPT_UNVERIFIED') from error
    report = receipt['report']
    witness = receipt['packet']['run']
    require(receipt['commit'] == run['head_sha'] and receipt['run_id'] == run['id'] and
            witness['display_title'] == run['display_title'] and _ready(witness) and
            report.get('reader_run_id') == str(run['id']) and report.get('reader_code_commit') == run['head_sha'] and
            report.get('day_jst') == now.astimezone(JST).date().isoformat() and
            _counts(report, 'forecast_races', 'registered_races') and sha(report.get('source_archive_commit')) and
            all(type(report.get(key)) is int and report[key] == 0
                for key in ('target_result_reads', 'provider_source_requests', 'state_writes')) and
            report.get('production_promoted') is False, 'HOLD_PROSPECTIVE_RECEIPT_UNVERIFIED')
    return receipt


def _prospective_cipher(client, receipt):
    """Check immutable encrypted-artifact metadata before the protected reader decrypts it."""
    run_id = receipt['run_id']
    name = f'keirin-dt-r1-blind-day-cipher-{run_id}'
    reason = 'HOLD_PROSPECTIVE_CIPHER_UNVERIFIED'
    try:
        data = client.json(f'/actions/runs/{run_id}/artifacts?per_page=100')
    except ValueError as error:
        raise Hold(reason) from error
    rows, total = listing(data, 'artifacts', 100, reason)
    matching = [row for row in rows if row.get('name') == name]
    require(len(rows) == total and len(matching) == 1, reason)
    artifact = matching[0]
    upload = utc(artifact.get('created_at'), receipt['completed_at'], reason)
    frozen = utc(receipt['report'].get('forecasts_frozen_at'), receipt['completed_at'], reason)
    require(positive_id(artifact.get('id')) and artifact['id'] != receipt['artifact_id'] and
            artifact.get('expired') is False and artifact.get('workflow_run') == receipt['packet']['artifact']['workflow_run']
            and bool(re.fullmatch(r'sha256:[0-9a-f]{64}', str(artifact.get('digest', '')))) and
            receipt['started_at'] <= frozen <= upload <= receipt['completed_at'], reason)


def _prospective_evidence(client, baseline_run, frozen_run, now):
    baseline = _prospective_receipt(client, baseline_run, now)
    report = baseline['report']
    require(report.get('schema') == 'DT_R1_BLIND_DAY_OFFICIAL_REPLAY_V1' and
            report.get('scope') == 'PROSPECTIVE_RESULTS_UNREAD_DAILY_BASELINE' and
            report.get('state') == 'PROSPECTIVE_BASELINE_CIPHER_SAVED' and
            report.get('model_id') == 'chatgpt-dt-r1' and report.get('result_archive_commit') is None and
            all(type(report.get(key)) is int and report[key] == 0 for key in
                ('target_result_reads_before_freeze', 'common_scorable', 'official_scorable')) and
            all(DIGEST.fullmatch(str(report.get(key, ''))) for key in
                ('model_sha256', 'forecast_cipher_sha256', 'projection_sha256')), 'HOLD_PROSPECTIVE_BASELINE_UNVERIFIED')
    cutoff = utc(report.get('earliest_forecast_cutoff_at'), now + timedelta(days=1),
                 'HOLD_PROSPECTIVE_BASELINE_UNVERIFIED')
    deadline = cutoff - T15
    require(cutoff.astimezone(JST).date() == now.astimezone(JST).date()
            and baseline['completed_at'] <= min(deadline, now), 'HOLD_PROSPECTIVE_T15_CLOSED')
    _prospective_cipher(client, baseline)
    frozen = None
    if frozen_run is not None:
        prefix, scope = PROSPECTIVE_FREEZES[_label(frozen_run)[0]]
        frozen = _prospective_receipt(client, frozen_run, now)
        pair = frozen['report']
        require(pair.get('schema') == f'DT_R1_OFFICIAL_{prefix}_PROSPECTIVE_V1' and pair.get('scope') == scope and
                pair.get('state') == f'{prefix}_PROSPECTIVE_CIPHER_SAVED' and
                pair.get('base_producer_run_id') == str(baseline_run['id']) and
                pair.get('base_model_sha256') == report['model_sha256'] and
                pair.get('base_forecast_cipher_sha256') == report['forecast_cipher_sha256'] and
                pair.get('base_projection_sha256') == report['projection_sha256'] and
                pair.get('new_forecasts') == report['forecast_races'] and
                all(pair.get(key) == report[key] for key in ('day_jst', 'source_archive_commit', 'registered_races', 'forecast_races')) and
                all(DIGEST.fullmatch(str(pair.get(key, ''))) for key in ('forecast_cipher_sha256', 'packet_sha256')) and
                baseline['completed_at'] <= frozen['started_at'] <= frozen['completed_at'] <= min(deadline, now),
                'HOLD_PROSPECTIVE_FROZEN_COHORT_CHANGED')
        _prospective_cipher(client, frozen)
    return baseline, frozen, deadline


def _prospective_verified_reader(client, runs, signaled, now):
    if signaled is None:
        return {}
    reader_run, (mode, frozen_id, baseline_id) = signaled
    if mode not in PROSPECTIVE_READERS or not _ready(reader_run):
        return {}
    baseline_run, base_label = runs.get(baseline_id, ({}, None))
    frozen_run, frozen_label = runs.get(frozen_id, ({}, None))
    reason = 'HOLD_PROSPECTIVE_READBACK_UNVERIFIED'
    require(base_label == (PROSPECTIVE_BASE, '-', '-') and
            frozen_label == (PROSPECTIVE_READERS[mode], baseline_id, '-') and
            all(_ready(run) and run['head_sha'] == reader_run['head_sha'] for run in (baseline_run, frozen_run)), reason)
    baseline, frozen, deadline = _prospective_evidence(client, baseline_run, frozen_run, now)
    reader = _prospective_receipt(client, reader_run, now)
    report = reader['report']
    producer = frozen['report']
    prefix, _ = PROSPECTIVE_FREEZES[frozen_label[0]]
    shared = ('schema', 'scope', 'day_jst', 'source_archive_commit', 'registered_races', 'forecast_races',
              'base_producer_run_id', 'base_model_sha256', 'base_forecast_cipher_sha256', 'base_projection_sha256',
              'model_archive_commit', 'model_sha256', 'official_history_policy', 'forecasts_frozen_at',
              'forecast_cipher_sha256', 'packet_sha256')
    upload = utc(reader['packet']['artifact'].get('created_at'), now, reason)
    observed = utc(report.get('readback_verified_at'), now, reason)
    witness = utc(report.get('server_witness_at'), now, reason)
    require(report.get('state') == f'{prefix}_PROSPECTIVE_READY_FOR_OFFICIAL_RESULTS' and
            report.get('producer_run_id') == frozen_id and
            all(key in report and report[key] == producer.get(key) for key in shared) and
            all(type(report.get(key)) is int and report[key] == 0
                for key in ('target_result_lookups', 'common_scorable', 'new_forecasts')) and
            len({row['job_id'] for row in (baseline, frozen, reader)}) == 3 and
            len({row['artifact_id'] for row in (baseline, frozen, reader)}) == 3 and
            frozen['completed_at'] == witness <= reader['started_at'] <= observed <= upload <=
            reader['completed_at'] <= min(deadline, now), reason)
    return dict(verified_readback_run_id=str(reader['run_id']), verified_readback_job_id=reader['job_id'],
                verified_readback_completed_at=reader['completed_at'].isoformat(),
                verified_readback_receipt_sha256=reader['archive_sha256'])


def _refresh_signal(runs, signaled):
    if signaled is not None:
        source, label = signaled
        key = str(source['id'])
        listed, observed = runs.get(key, ({}, None))
        require(observed == label and listed.get('head_sha') == source['head_sha'],
                'HOLD_SIGNALED_READER_HISTORY_UNVERIFIED')
        # The canonical run response may lead a stale list response.
        runs[key] = signaled


def _prospective_dispatch(gh, client, workflow_id, runs, *, current_time, checkout_sha, triggered_run_id, signaled):
    now = current_time()
    root_id = None
    if triggered_run_id is not None:
        run, label = runs[triggered_run_id]
        root_id = _prospective_root(run, label)
    witness = signaled
    if witness is None and triggered_run_id is None:
        # Recover an absent bot notification without repeatedly downloading old receipts.
        recent_readers = [(row, label) for row, label in runs.values()
                          if label and label[0] in PROSPECTIVE_READERS and _ready(row)
                          and row['head_sha'] == checkout_sha
                          and utc(row['created_at'], now).astimezone(JST).date() == now.astimezone(JST).date()
                          and utc(row.get('updated_at'), now) >= now - PROSPECTIVE_RECOVERY_WINDOW]
        witness = max(recent_readers, key=lambda item: utc(item[0]['updated_at'], now), default=None)
    try:
        proof = _prospective_verified_reader(client, runs, witness, now)
    except Hold:
        if signaled is not None or getattr(client, 'stopped_reason', None):
            raise
        proof = {}
    try:
        pick = _prospective_pick(runs, now, root_id=root_id)
        if pick is not None:
            result = _dispatch_prospective_stage(gh, client, workflow_id, *pick,
                current_time=current_time, now=now, checkout_sha=checkout_sha, root_id=root_id, signaled=signaled)
            return dict(result, **proof)
    except Hold as error:
        if not proof:
            raise
        return dict(schema=SCHEMA, state='VERIFIED_PROSPECTIVE_READBACK', next_stage_hold=str(error), **proof)
    return dict(schema=SCHEMA, state='VERIFIED_PROSPECTIVE_READBACK', **proof) if proof else None


def _dispatch_prospective_stage(gh, client, workflow_id, target, baseline, frozen, *,
                                current_time, now, checkout_sha, root_id, signaled):
    sources = (baseline,) if frozen is None else (baseline, frozen)
    require(all(run['head_sha'] == checkout_sha for run in sources), 'HOLD_PROSPECTIVE_MAIN_CHANGED')
    _queue_clear(gh, workflow_id)
    _, _, deadline = _prospective_evidence(client, baseline, frozen, now)
    require(current_time() < deadline, 'HOLD_PROSPECTIVE_T15_CLOSED')
    latest_runs, _ = _history(gh, workflow_id, now)
    if signaled is not None:
        source, label = signaled
        current = _canonical_reader(gh, workflow_id, str(source['id']), now,
                                    allowed_modes=PROSPECTIVE_FINISHES | {PROSPECTIVE_BASE})
        require(current[1] == label and current[0].get('head_sha') == source['head_sha'] and
                current[0].get('conclusion') == source['conclusion'] and
                _ready(current[0], allow_failure=label[0] in PROSPECTIVE_FINISHES),
                'HOLD_PROSPECTIVE_SOURCE_RUN_CHANGED')
        _refresh_signal(latest_runs, current)
    latest = _prospective_pick(latest_runs, now, root_id=root_id)
    require(latest is not None and latest[0] == target and
            all((row['id'], row['head_sha']) == (prior['id'], prior['head_sha'])
                for row, prior in zip((item for item in latest[1:] if item is not None), sources, strict=True)),
            'HOLD_PROSPECTIVE_STAGE_CHANGED')
    _queue_clear(gh, workflow_id)
    require(main_head(gh) == checkout_sha, 'HOLD_MAIN_HEAD_CHANGED')
    require(current_time() < deadline, 'HOLD_PROSPECTIVE_T15_CLOSED')
    producer = baseline if frozen is None else frozen
    day = now.astimezone(JST).date().isoformat()
    fields = ['-f', 'ref=main', '-f', f'inputs[mode]={target}',
              '-f', f"inputs[dt_r1_producer_run]={producer['id']}", '-f', f'inputs[dossier_day]={day}']
    if frozen is not None:
        fields.extend(('-f', f"inputs[dt_r1_blind_base_run]={baseline['id']}"))
    gh(('api', '--hostname', 'github.com', '--method', 'POST', WORKFLOW_API + '/dispatches', *fields))
    return dict(schema=SCHEMA, state='DISPATCHED_PROSPECTIVE_FOLLOWUP', mode=target, day_jst=day,
                baseline_run_id=str(baseline['id']), producer_run_id=str(producer['id']))


def continue_once(gh, client, *, environ, checkout_sha, trigger_payload, now, wait=sleep, clock=monotonic,
                  codex_claim=None):
    """Dispatch one allowlisted continuation, or return a fixed receipt status."""
    started = clock()

    def current_time():
        return now + timedelta(seconds=clock() - started)

    try:
        _trusted_runtime(environ, checkout_sha)
        require(main_head(gh) == checkout_sha, 'HOLD_MAIN_HEAD_CHANGED')
        workflow = metadata(gh, WORKFLOW_API)
        workflow_id = workflow.get('id')
        require(positive_id(workflow_id) and workflow.get('path') == WORKFLOW_PATH
                and workflow.get('name') == WORKFLOW_NAME and workflow.get('state') == 'active',
                'HOLD_RESULT_WORKFLOW_UNVERIFIED')
        trusted_claim_runtime = (environ.get('GITHUB_REF_PROTECTED') == 'true' and
                                 environ.get('GITHUB_RUN_ATTEMPT') == '1' and
                                 environ.get('GITHUB_JOB') == 'trusted-fallback')
        if codex_claim is not None:
            retained_id = codex_claim[2].get('retention_run_id')
            require(trusted_claim_runtime and isinstance(retained_id, str) and re.fullmatch(RUN_ID, retained_id),
                    'HOLD_UNTRUSTED_CODEX_WAKE')
            retained = _canonical_reader(gh, workflow_id, retained_id, now, allowed_modes={'dt-r1-retain'})
            require(_ready(retained[0]), 'HOLD_CODEX_RETENTION_UNVERIFIED')
            return _start_codex_after_retention(gh, client, workflow_id, retained,
                checkout_sha=checkout_sha, now=now, current_time=current_time, claim=codex_claim)
        triggered_run_id = None
        signaled = None
        prospective = False
        if environ['GITHUB_EVENT_NAME'] == 'repository_dispatch':
            action = trigger_payload.get('action') if isinstance(trigger_payload, dict) else None
            if action == RETAINED_EVENT:
                require(trusted_claim_runtime and environ.get('GITHUB_ACTOR') == 'github-actions[bot]',
                        'HOLD_UNTRUSTED_CODEX_WAKE')
                retained = _wait_for_reader(gh, workflow_id, trigger_payload, now, wait, event=RETAINED_EVENT)
                return _start_codex_after_retention(gh, client, workflow_id, retained,
                    checkout_sha=checkout_sha, now=now, current_time=current_time)
            prospective = action == PROSPECTIVE_EVENT
            signaled = _wait_for_reader(gh, workflow_id, trigger_payload, now, wait,
                                       event=PROSPECTIVE_EVENT if prospective else READER_EVENT)
            triggered_run_id = str(signaled[0]['id'])
        elif environ['GITHUB_EVENT_NAME'] == 'workflow_run':
            trigger = trigger_payload.get('workflow_run') if isinstance(trigger_payload, dict) else None
            require(_run_identity(trigger, workflow_id) and trigger.get('event') == 'workflow_dispatch'
                    and _label(trigger) is not None
                    and trigger.get('status') == 'completed'
                    and trigger.get('conclusion') == 'success', 'HOLD_UNTRUSTED_WORKFLOW_TRIGGER')
            triggered_run_id = str(trigger['id'])
            if _label(trigger)[0] == 'dt-r1-retain' and trusted_claim_runtime:
                retained = _canonical_reader(gh, workflow_id, triggered_run_id, now, allowed_modes={'dt-r1-retain'})
                require(_ready(retained[0]) and retained[1] == _label(trigger) and
                        retained[0]['head_sha'] == trigger['head_sha'], 'HOLD_CODEX_RETENTION_UNVERIFIED')
                return _start_codex_after_retention(gh, client, workflow_id, retained,
                    checkout_sha=checkout_sha, now=now, current_time=current_time)
            prospective = _label(trigger)[0] in PROSPECTIVE_FINISHES | {PROSPECTIVE_BASE}
            if prospective:
                signaled = _canonical_reader(gh, workflow_id, triggered_run_id, now,
                    allowed_modes=PROSPECTIVE_FINISHES | {PROSPECTIVE_BASE})
                ready, label = signaled
                require(_ready(ready) and ready['head_sha'] == trigger['head_sha'] and label == _label(trigger),
                        'HOLD_UNTRUSTED_WORKFLOW_TRIGGER')
        runs, dispatched = _history(gh, workflow_id, now)
        _refresh_signal(runs, signaled)
        reason = 'NO_ELIGIBLE_SEALED_FOLLOWUP'
        scheduled = environ['GITHUB_EVENT_NAME'] == 'schedule'
        if prospective or scheduled:
            try:
                research = _prospective_dispatch(gh, client, workflow_id, runs, current_time=current_time,
                    checkout_sha=checkout_sha, triggered_run_id=triggered_run_id, signaled=signaled)
            except Hold as error:
                reason = str(error)
                if prospective or getattr(client, 'stopped_reason', None):
                    raise
                # A held study should not starve independently eligible sealed batches.
            else:
                if research is not None:
                    return research
                if prospective:
                    return dict(schema=SCHEMA, state='NO_ELIGIBLE_PROSPECTIVE_FOLLOWUP')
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
        if scheduled and trusted_claim_runtime:
            retentions = [(row, label) for row, label in runs.values()
                          if label and label[0] == 'dt-r1-retain' and _ready(row)
                          and row.get('actor', {}).get('id') == 41898282]
            recent = sorted(retentions, key=lambda item: utc(item[0]['updated_at'], now), reverse=True)
            for retained in islice(recent, MAX_CANDIDATES):
                try:
                    return _start_codex_after_retention(gh, client, workflow_id, retained,
                        checkout_sha=checkout_sha, now=now, current_time=current_time)
                except Hold as error:
                    reason = str(error)
                    if getattr(client, 'stopped_reason', None):
                        raise
    except Hold as error:
        reason = str(error)
    except (OSError, ValueError, subprocess.SubprocessError):
        reason = 'HOLD_GITHUB_FOLLOWUP_UNAVAILABLE'
    return dict(schema=SCHEMA, state=reason)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--codex-plan', type=Path)
    parser.add_argument('--dispatch-codex', action='store_true')
    args = parser.parse_args(argv)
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
        claim = None
        if args.dispatch_codex:
            require(args.codex_plan is not None, 'HOLD_CODEX_CLAIM_UNVERIFIED')
            plan = decode(args.codex_plan.read_bytes(), 4096, 'HOLD_CODEX_CLAIM_UNVERIFIED')
            run_id, artifact_id = int(os.environ['GITHUB_RUN_ID']), int(os.environ['KEIRIN_CODEX_CLAIM_ID'])
            require(positive_id(run_id) and positive_id(artifact_id), 'HOLD_CODEX_CLAIM_UNVERIFIED')
            claim = run_id, artifact_id, plan
        result = continue_once(call_gh, GitHubEvidenceClient(token=token), environ=os.environ,
                               checkout_sha=checkout, trigger_payload=trigger, now=datetime.now(timezone.utc),
                               codex_claim=claim)
        if args.codex_plan is not None and result.get('state') == 'READY_CODEX_INITIAL_FORECAST':
            with args.codex_plan.open('x') as stream:
                json.dump(result, stream, sort_keys=True)
            with Path(os.environ['GITHUB_OUTPUT']).open('a') as stream:
                stream.write(f"codex_claim={result['claim_name']}\n")
    except Hold as error:
        result = dict(schema=SCHEMA, state=str(error))
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        result = dict(schema=SCHEMA, state='HOLD_GITHUB_FOLLOWUP_UNAVAILABLE')
    print(json.dumps(result, sort_keys=True, allow_nan=False))


if __name__ == '__main__':
    main()
