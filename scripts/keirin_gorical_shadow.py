"""Run the protected GORICAL P1 shadow writer and its independent readback."""

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import lru_cache, partial
from hashlib import sha256
from importlib.util import find_spec
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import sleep

from research.chatgpt_dt_r1.policy import clock, digest

from race_ai import keirin_official_nationwide_records as official
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient, GitHubEvidenceError
from race_ai.keirin_nationwide_cipher_history import _cmd
from race_ai.keirin_official_run_history import MAX_CIPHER_BYTES
from race_ai.gorical import supplement
from race_ai.gorical.first_home_trial import load_first_home_source_with_budget
from race_ai.gorical.freeze import ADAPTIVE_P1_CONFIG, freeze_official_day, validate_shadow_cipher
from race_ai.gorical.model import SimulationConfig, predict
from race_ai.gorical.official import T15
from race_ai.gorical.origin import (POLICY, READBACK_RETRY_SOURCES, WORKFLOW, evidence_report,
                                    require_registered_readback_retry, require_source_ready_dispatch,
                                    retain_server_evidence, verify_shadow_origin)
from race_ai.gorical.pace_archive import read_future_registration_with_budget
from race_ai.gorical.replay import JST
from race_ai.gorical.shadow_archive import append_first, append_verified_origins, frozen_slots, read_first, resume_same_run

OWNER_PUBLIC_KEY = 'docs/evidence/2026-11-18/keirin_owner_existing_rsa_public_spki3072.pem'
JOBS = {'freeze': 'freeze', 'readback': 'independent-readback', 'attest': 'attest', 'recover': 'recover-origins',
        'readback-retry': 'independent-readback', 'attest-retry': 'attest'}
_PREVIEW_EVENTS = ('repository_dispatch', 'schedule')
_AUTOMATIC_EVENTS = (*_PREVIEW_EVENTS, 'workflow_run')
_RESULT_WAKEUP_CONCLUSIONS = ('success', 'failure', 'cancelled', 'timed_out')
_OFFICIAL_SOURCE_WORKFLOW = '.github/workflows/keirin-nationwide-ab-auto.yml'
_FIRST_HOME_READBACK_RESERVE = timedelta(seconds=75)


def _now():
    return datetime.now(timezone.utc)


def _trusted(repo, operation, *, job=None):
    env = os.environ
    run, commit = env.get('GITHUB_RUN_ID', ''), env.get('GITHUB_SHA', '')
    if not (env.get('GITHUB_ACTIONS') == 'true' and env.get('GITHUB_REPOSITORY') == POLICY.repository_full_name
            and env.get('GITHUB_REPOSITORY_ID') == str(POLICY.repository_id)
            and env.get('GITHUB_REF') == POLICY.allowed_ref and env.get('GITHUB_REF_PROTECTED') == 'true'
            and env.get('GITHUB_WORKFLOW_REF') == f'{POLICY.repository_full_name}/{WORKFLOW}@{POLICY.allowed_ref}'
            and env.get('GITHUB_EVENT_NAME') in POLICY.allowed_events and env.get('GITHUB_JOB') == (job or JOBS[operation])
            and re.fullmatch(r'[1-9][0-9]{0,16}', run) and re.fullmatch(r'[a-f0-9]{40}', commit)
            and _cmd(repo, 'rev-parse', '--verify', 'HEAD')[1] == commit):
        raise ValueError('GORICAL_UNTRUSTED_RUNTIME')
    if env['GITHUB_EVENT_NAME'] == 'repository_dispatch':
        notice = require_source_ready_dispatch(env, allow_supplement=True)
        if operation == 'freeze':
            ready = env.get('GORICAL_P1_SUPPLEMENT_NOTICE') or ''
            if notice['action'] == supplement.NOTICE:
                if (not ready or supplement.checked_notice(json.loads(ready)) != notice['client_payload']):
                    raise ValueError('GORICAL_SUPPLEMENT_WORKFLOW_BINDING')
            elif ready:
                raise ValueError('GORICAL_SUPPLEMENT_WORKFLOW_BINDING')
    elif operation == 'freeze' and env.get('GORICAL_P1_SUPPLEMENT_NOTICE'):
        raise ValueError('GORICAL_SUPPLEMENT_WORKFLOW_BINDING')
    return run, commit


def _file(path, data):
    with path.open('x') as stream:
        json.dump(data, stream, sort_keys=True, separators=(',', ':'), allow_nan=False)
        stream.write('\n')


def _read_manifest(path, pin, role='producer'):
    with path.open('rb') as reader:
        raw = reader.read(16_385)
    if len(raw) > 16_384:
        raise ValueError('GORICAL_SAFE_MANIFEST_TOO_LARGE')
    report = json.loads(raw)
    if evidence_report(role, report.get('rows'), pin, pace_trials=report.get('pace_trials'),
                       ordered_mc_calibration_trials=report.get('ordered_mc_calibration_trials'),
                       final_lap_slots=report.get('final_lap_slots'),
                       early_half_lap_slots=report.get('early_half_lap_slots'),
                       first_home_trials=report.get('first_home_trials')) != report:
        raise ValueError('GORICAL_SAFE_MANIFEST_INVALID')
    return report['rows']


def _row(check):
    return {key: check[key] for key in ('slot_sha256', 'cipher_sha256', 'cutoff_at', 'archive_commit')}


def _bounded_cipher(path):
    with path.open('rb') as stream:
        raw = stream.read(MAX_CIPHER_BYTES + 1)
    if len(raw) > MAX_CIPHER_BYTES:
        raise ValueError('GORICAL_CIPHER_TOO_LARGE')
    return raw


def _prepare_automatic_comparators():
    if find_spec('lightgbm') is not None:
        return
    # Reuse the existing pinned comparator wheel. The optional install runs
    # only after an eligible race has enough time to seal its P1 forecast.
    environment = {key: os.environ[key] for key in ('PATH', 'HOME') if key in os.environ}
    environment['PIP_CONFIG_FILE'] = os.devnull
    try:
        subprocess.run([
            sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check', '--no-input',
            '--only-binary=:all:', '--no-deps', '--timeout', '8', '--retries', '0', 'lightgbm==4.6.0',
        ], env=environment, timeout=25, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        print('GORICAL_AUTOMATIC_COMPARISON_CODEX_RUNTIME_HELD', file=sys.stderr, flush=True)


def _workflow_run_event():
    limit = 256 * 1024
    with Path(os.environ['GITHUB_EVENT_PATH']).open('rb') as event_file:
        raw = event_file.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('GORICAL_RESULT_WAKEUP_EVENT')
    return json.loads(raw)


def _completed_source_binding(day, environment_key):
    proof = os.getenv(environment_key, '')
    if os.getenv('GITHUB_EVENT_NAME') != 'workflow_run' or not 0 < len(proof) <= 512:
        return None
    try:
        binding = json.loads(proof)
        event = _workflow_run_event()
        upstream = event['workflow_run']
        identity = dict(id=POLICY.repository_id, full_name=POLICY.repository_full_name)
        matches = (
            type(binding) is dict and type(binding['run_id']) is int and type(binding['run_attempt']) is int
            and type(upstream['id']) is int and 1 <= upstream['id'] < 10**15
            and type(upstream['run_attempt']) is int and 1 <= upstream['run_attempt'] < 10**9
            and re.fullmatch(r'[a-f0-9]{40}', upstream['head_sha']) is not None
            and binding == dict(run_id=upstream['id'], run_attempt=upstream['run_attempt'],
                                head_sha=upstream['head_sha'], day=day)
            and event['action'] == 'completed' and upstream['status'] == 'completed'
            and upstream['head_branch'] == 'main' and upstream['event'] in ('schedule', 'workflow_dispatch')
            and upstream['path'] == _OFFICIAL_SOURCE_WORKFLOW
            and all(all(item.get(key) == value for key, value in identity.items())
                    for item in (event['repository'], upstream['repository'], upstream['head_repository']))
        )
        return binding if matches else None
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return None


def _result_wakeup_retained(repo, pin, day):
    wake = os.getenv('GORICAL_RESULT_WAKEUP') == 'true'
    if os.getenv('GITHUB_EVENT_NAME') != 'workflow_run':
        if wake:
            raise ValueError('GORICAL_RESULT_WAKEUP_EVENT')
        return None
    event = _workflow_run_event()
    upstream = event['workflow_run']
    result_workflow = upstream.get('path') == '.github/workflows/keirin-result-live.yml'
    if result_workflow != wake:
        raise ValueError('GORICAL_RESULT_WAKEUP_EVENT')
    if not wake:
        return None
    identity = dict(id=POLICY.repository_id, full_name=POLICY.repository_full_name)
    if (event.get('action') != 'completed' or upstream.get('status') != 'completed'
            or upstream.get('conclusion') not in _RESULT_WAKEUP_CONCLUSIONS or upstream.get('head_branch') != 'main'
            or upstream.get('event') not in ('schedule', 'workflow_dispatch')
            or (upstream['event'] == 'workflow_dispatch'
                and upstream.get('display_title') != 'KEIRIN official result observation')
            or type(upstream.get('run_attempt')) is not int or not 1 <= upstream['run_attempt'] < 10**9
            or any(item.get(key) != value for item in (event['repository'], upstream['repository'],
                                                       upstream['head_repository']) for key, value in identity.items())
            or type(upstream['id']) is not int or not 1 <= upstream['id'] < 10**17
            or not re.fullmatch('[a-f0-9]{40}', upstream['head_sha'])):
        raise ValueError('GORICAL_RESULT_WAKEUP_EVENT')
    window = json.loads(os.environ['GORICAL_RESULT_WAKEUP_WINDOW'])
    if type(window) is not dict or set(window) != {'started_at', 'completed_at', 'result_day'}:
        raise ValueError('GORICAL_RESULT_WAKEUP_WINDOW')
    started, ended = (clock(window[key]) for key in ('started_at', 'completed_at'))
    completed_day = ended.astimezone(JST).date()
    result_day = window['result_day']
    previous_day = (completed_day - timedelta(days=1)).isoformat()
    if started > ended or completed_day.isoformat() != day or result_day not in (day, previous_day):
        raise ValueError('GORICAL_RESULT_WAKEUP_WINDOW')
    store = official.RecordStore(repo, result_day, index_commit=pin)
    receipt = next((row for revisions in store.index['results'].values() for row in revisions
                    if row['producer_run_id'] == str(upstream['id']) and row['producer_commit'] == upstream['head_sha']
                    and started <= clock(row['observed_at']) < ended + timedelta(seconds=1)), None)
    if receipt is None:
        return False
    store.read_cipher(receipt)
    return result_day


def _freeze(repo, folder, run, commit, private, *, compare_existing=False, adaptive_monte_carlo=False,
            automatic_comparison=False, source_ready_comparison=False, supplement_notice=None):
    index = official.fetch_partial_head(repo, with_ancestry=True)
    day = _now().astimezone(JST).date().isoformat()
    result_wakeup = _result_wakeup_retained(repo, index, day)
    if result_wakeup is False:
        return dict(scope='GORICAL_RESULT_WAKEUP_HELD_NO_ARCHIVED_RESULT', day_jst=day, archived_count=0)
    options = {}
    if supplement_notice is not None:
        if automatic_comparison or source_ready_comparison or compare_existing or adaptive_monte_carlo:
            raise ValueError('GORICAL_SUPPLEMENT_REQUIRES_BASELINE')
        slots = supplement.authorized_slots(repo, index, day=day, notice=supplement_notice)
        if not slots:
            return dict(scope='GORICAL_SUPPLEMENT_HELD_STALE_NOTICE', day_jst=day, archived_count=0)
        options.update(eligible_slots=slots, readback_reserve=supplement.READBACK_RESERVE)
    recovered = resume_same_run(repo, index, day, run_id=run, code_commit=commit)
    if recovered:
        _file(folder / POLICY.producer_report_member, evidence_report('producer', recovered, index))
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            print('has_archived=true', file=output)
            print(f'archive_revision={index}', file=output)
        return dict(scope='GORICAL_SHADOW_RESUMED_FIRST_CIPHERTEXT', archived_count=len(recovered),
                    archive_revision=index, genuine_gorical_pre_cutoff_originals=0)
    config = ADAPTIVE_P1_CONFIG if adaptive_monte_carlo else SimulationConfig()
    source_ready_comparison = source_ready_comparison or (
        automatic_comparison and _completed_source_binding(day, 'GORICAL_COMPLETED_SOURCE_COMPARISON') is not None
    )
    with TemporaryDirectory(dir=folder, prefix='encrypted-') as staging:
        staging = Path(staging)
        report = freeze_official_day(repo=repo, day=day, index_commit=index, private_pem=private,
            owner_public_pem=(repo / OWNER_PUBLIC_KEY).read_bytes(), output_dir=staging, count=2,
            predict=predict, config=config, existing_slots=frozen_slots(repo, index, day),
            compare_existing=compare_existing, automatic_comparison=automatic_comparison,
            source_ready_comparison=source_ready_comparison,
            prepare_comparators=_prepare_automatic_comparators if automatic_comparison else None, **options)
        objects = []
        for path in sorted(staging.glob('*.sealed.json')):
            raw = _bounded_cipher(path)
            check = validate_shadow_cipher(raw, private_pem=private, expected_cipher_sha256=sha256(raw).hexdigest(),
                                           expected_slot=path.name.removesuffix('.sealed.json'),
                                           expected_archive_commit=index)
            if check['code_commit'] != commit:
                raise ValueError('GORICAL_PRODUCER_CODE_PIN_MISMATCH')
            objects.append((_row(check), raw))
        saved = (append_first(repo, objects, run_id=run, code_commit=commit)
                 if objects else dict(archived=[], write_commit=None, preserved_or_late=0))
    if saved['archived']:
        _file(folder / POLICY.producer_report_member, evidence_report('producer', saved['archived'], saved['write_commit']))
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        print(f"has_archived={'true' if saved['archived'] else 'false'}", file=output)
        print(f"archive_revision={saved['write_commit'] or ''}", file=output)
    if result_wakeup:
        report['verified_official_result_wakeup'] = True
        report['official_result_wakeup_day'] = result_wakeup
    if supplement_notice is not None:
        report['supplement_parent_run'] = supplement_notice['parent_run']
    return dict(report, archived_count=len(saved['archived']), archive_revision=saved['write_commit'],
                preserved_or_late=saved['preserved_or_late'])


def _readback(repo, folder, pin, producer_path, run, commit, private, *, retry_source=None):
    rows = _read_manifest(producer_path, pin)
    checked, held = [], 0
    matched_models = Counter()
    adaptive = []
    pace = Counter()
    pace_digests = {}
    ordered_calibration = Counter()
    ordered_calibration_digests = {}
    baseline_half_lap = Counter()
    ticket_selections_read = 0
    final_lap_slots = []
    final_lap_held = 0
    early_half_lap_slots = []
    early_half_lap_held = 0
    first_home_trials = {}
    first_home_pending = None
    first_home_held = 0

    @lru_cache(maxsize=4)
    def load_pace_registration(index, day, code):
        try:
            return read_future_registration_with_budget(repo, index, day, code)
        except (KeyError, OSError, TypeError, ValueError):
            return None

    for row, raw in read_first(repo, pin, rows, run_id=run, code_commit=commit):
        try:
            independent_at = _now()
            if retry_source is not None and independent_at > clock(row['cutoff_at']) - T15:
                held += 1
                continue
            check = validate_shadow_cipher(raw, private_pem=private, expected_cipher_sha256=row['cipher_sha256'],
                expected_slot=row['slot_sha256'], expected_archive_commit=row['archive_commit'],
                independent_at=independent_at,
                load_pace_registration=load_pace_registration, verify_ordered_mc_calibration=True)
        except ValueError:
            held += 1
            continue
        if check['code_commit'] != commit or _row(check) != row:
            raise ValueError('GORICAL_READER_SOURCE_BINDING')
        checked.append(row)
        matched_models.update(check['matched_models'])
        ticket_selections_read += check.get('ticket_selection_read') is True
        if 'adaptive_monte_carlo' in check:
            adaptive.append(dict(check['adaptive_monte_carlo'], cipher_bytes=len(raw)))
        if 'pace_trial_sha256' in check:
            pace['read'] += 1
            pace_digests[row['slot_sha256']] = check['pace_trial_sha256']
        if check.get('pace_trial_held'):
            pace['held'] += 1
        if 'ordered_mc_calibration_sha256' in check:
            ordered_calibration['read'] += 1
            ordered_calibration_digests[row['slot_sha256']] = check['ordered_mc_calibration_sha256']
        if check.get('ordered_mc_calibration_held'):
            ordered_calibration['held'] += 1
        if check.get('baseline_half_lap_read'):
            baseline_half_lap['read'] += 1
        if check.get('baseline_half_lap_held'):
            baseline_half_lap['held'] += 1
        if check.get('baseline_final_lap_read'):
            final_lap_slots.append(row['slot_sha256'])
        if check.get('baseline_final_lap_held'):
            final_lap_held += 1
        if check.get('baseline_early_half_lap_read') and check.get('baseline_final_lap_read'):
            early_half_lap_slots.append(row['slot_sha256'])
        elif check.get('baseline_early_half_lap_held') or check.get('baseline_early_half_lap_read'):
            early_half_lap_held += 1
        if check.get('first_home_trial_pending') and first_home_pending is None:
            first_home_pending = row, raw
        elif check.get('first_home_trial_held') or check.get('first_home_trial_pending'):
            first_home_held += 1
    if first_home_pending is not None:
        row, raw = first_home_pending
        check_at = _now()
        earliest_cutoff = min(clock(item['cutoff_at']) for item in checked)
        proof = {}
        if earliest_cutoff - T15 - check_at >= _FIRST_HOME_READBACK_RESERVE:
            try:
                proof = validate_shadow_cipher(
                    raw, private_pem=private, expected_cipher_sha256=row['cipher_sha256'],
                    expected_slot=row['slot_sha256'], expected_archive_commit=row['archive_commit'],
                    independent_at=check_at,
                    load_first_home_source=partial(load_first_home_source_with_budget, repo, private))
            except (KeyError, OSError, TypeError, ValueError):
                pass
        if 'first_home_trial_sha256' in proof:
            first_home_trials[row['slot_sha256']] = proof['first_home_trial_sha256']
        else:
            first_home_held += 1
    if checked:
        _file(folder / POLICY.readback_report_member,
              evidence_report('readback', checked, pin, pace_trials=pace_digests or None,
                              ordered_mc_calibration_trials=ordered_calibration_digests or None,
                              final_lap_slots=final_lap_slots or None,
                              early_half_lap_slots=early_half_lap_slots or None,
                              first_home_trials=first_home_trials or None, retry_source=retry_source))
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        print(f"has_readback={'true' if checked else 'false'}", file=output)
    report = dict(scope='INDEPENDENT_CIPHER_READBACK', independently_read=len(checked),
                  held=held, archive_revision=pin, matched_models_read=dict(matched_models))
    if ticket_selections_read:
        report['ticket_selections_read'] = ticket_selections_read
    if baseline_half_lap:
        report['baseline_half_lap'] = dict(baseline_half_lap)
    if final_lap_slots or final_lap_held:
        report['baseline_final_lap'] = dict(read=len(final_lap_slots), held=final_lap_held)
    if early_half_lap_slots or early_half_lap_held:
        report['baseline_early_half_lap'] = dict(read=len(early_half_lap_slots), held=early_half_lap_held)
    if first_home_trials or first_home_held:
        report['first_home_trials'] = dict(read=len(first_home_trials), held=first_home_held)
    if pace:
        report['pace_trials'] = dict(pace)
    if ordered_calibration:
        report['ordered_mc_calibration'] = dict(ordered_calibration)
    if adaptive:
        met = sum(row['precision_target_met'] for row in adaptive)
        report['adaptive_monte_carlo'] = dict(
            initial_trials=ADAPTIVE_P1_CONFIG.trials, max_trials=ADAPTIVE_P1_CONFIG.max_trials,
            tolerance=ADAPTIVE_P1_CONFIG.tolerance, realized_trials=sorted(row['trials'] for row in adaptive),
            precision_targets_met=met, precision_targets_unmet=len(adaptive) - met,
            max_simulation_seconds=round(max(row['simulation_seconds'] for row in adaptive), 3),
            max_cipher_bytes=max(row['cipher_bytes'] for row in adaptive),
        )
    return report


def _origin_bundle(run, *, attempt=None, readback_only=False):
    delays = (0, 5, 12, 24)
    for delay in delays:
        if delay:
            sleep(delay)
        try:
            client = GitHubEvidenceClient()
            if readback_only:
                return client.read_run_bundle(run, policy=POLICY, attempt=attempt, readback_only=True)
            return client.read_run_bundle(run, policy=POLICY, attempt=attempt)
        except GitHubEvidenceError as error:
            if delay == delays[-1] or str(error) != 'GITHUB_EVIDENCE_NAMED_OBJECT_MISSING_OR_AMBIGUOUS':
                raise


def _preserve_origins(repo, pin, run, commit, bundle, *, recovery_at=None, prepare_supplement=False,
                      allow_readback_retry=False):
    from race_ai.gorical.origin import _shadow_bundle, _verified_rows

    rows = list(_verified_rows(_shadow_bundle(bundle['readback'], 'readback'), 'readback').values())
    evidence = retain_server_evidence(bundle)
    server_evidence_sha = digest(evidence)
    verified, held = [], 0
    for row, raw in read_first(repo, pin, rows, run_id=run, code_commit=commit):
        if recovery_at is not None and recovery_at > clock(row['cutoff_at']) - T15:
            held += 1
            continue
        try:
            proof = verify_shadow_origin(row, raw_cipher=raw, expected_run_id=run, expected_code_sha=commit,
                                         archive_revision=pin, producer=bundle['producer'], readback=bundle['readback'],
                                         allow_readback_retry=allow_readback_retry)
            proof.pop('evidence_sha256')
            proof['server_evidence_sha256'] = server_evidence_sha
            verified.append(dict(proof, evidence_sha256=digest(proof)))
        except ValueError:
            held += 1
    extra = None
    if prepare_supplement and verified and os.getenv('GITHUB_RUN_ATTEMPT') == '1':
        at = _now()
        source = _completed_source_binding(at.astimezone(JST).date().isoformat(), 'GORICAL_COMPLETED_SOURCE_SUPPLEMENT')
        if source is not None:
            try:
                extra = supplement.plan(repo, pin, source, verified, at=at)
            except (KeyError, OSError, TypeError, ValueError):
                print('GORICAL_SUPPLEMENT_PLAN_HELD', file=sys.stderr, flush=True)
    options = dict(supplement_plan=extra) if extra is not None else {}
    if allow_readback_retry:
        options['allow_readback_retry'] = True
    receipt_pin = (append_verified_origins(repo, pin, verified, run_id=run, code_commit=commit,
                                          server_evidence=evidence, **options) if verified else None)
    report = dict(scope='GORICAL_T15_SHADOW_ORIGIN_VERIFICATION', genuine_gorical_pre_cutoff_originals=len(verified),
                  origin_evidence_hashes=[proof['evidence_sha256'] for proof in verified], held=held,
                  archive_revision=pin, verified_origin_revision=receipt_pin)
    if extra is not None:
        notice = dict(parent_run=run, day=extra['source']['day'], archive_commit=receipt_pin)
        if 'batches' in extra:
            report['supplement_notices'] = [
                supplement.checked_notice(dict(notice, batch=ordinal))
                for ordinal, _ in enumerate(extra['batches'], start=1)
            ]
        else:
            report['supplement_notice'] = supplement.checked_notice(notice)
    for timing in ('baseline_final_lap_verified', 'baseline_early_half_lap_verified'):
        count = sum(proof.get(timing) is True for proof in verified)
        if count:
            report[timing] = count
    first_home_count = sum('first_home_trial_sha256' in proof for proof in verified)
    if first_home_count:
        report['first_home_trials_verified'] = first_home_count
    return report


def _attest(repo, pin, run, commit):
    return _preserve_origins(repo, pin, run, commit, _origin_bundle(run), prepare_supplement=True)


def _recover_origins(repo, source_run_id, source_attempt, current_code):
    from race_ai.gorical.origin import _shadow_bundle

    bundle = _origin_bundle(source_run_id, attempt=source_attempt)
    producer = bundle['producer']
    pin = _shadow_bundle(producer, 'producer')['report']['archive_revision']
    source_code = producer['run']['head_sha']
    official.fetch_partial_head(repo, with_ancestry=True)
    lineage, _ = _cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                      source_code, current_code, okay=True)
    if lineage != 0:
        raise ValueError('GORICAL_RECOVERY_SOURCE_NOT_IN_MAIN')
    recovered = _preserve_origins(repo, pin, source_run_id, source_code, bundle, recovery_at=_now())
    return dict(recovered, source_run_id=source_run_id, source_attempt=source_attempt, source_code_sha=source_code)


def _retry_source(repo, run, attempt, current_code, client):
    from race_ai.gorical.origin import _shadow_bundle, _verified_rows

    if (int(run), attempt) not in READBACK_RETRY_SOURCES:
        raise ValueError('GORICAL_READBACK_RETRY_SOURCE_NOT_REGISTERED')
    producer = client.read_run_bundle(run, policy=POLICY, attempt=attempt, producer_only=True)['producer']
    first = _shadow_bundle(producer, 'producer')
    _verified_rows(first, 'producer')
    original = producer['run']
    jobs = client.json(f'/actions/runs/{run}/attempts/{attempt}/jobs?per_page=100')['jobs']
    failed, = (job for job in jobs if job.get('name') == POLICY.readback_job_name)
    producer['failed_readback'] = failed
    identity = require_registered_readback_retry(producer, first, before=_now())
    lineage, _ = _cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                      original['head_sha'], current_code, okay=True)
    if lineage != 0:
        raise ValueError('GORICAL_RECOVERY_SOURCE_NOT_IN_MAIN')
    official.fetch_partial_head(repo, with_ancestry=True)
    official._check_archive_commit(repo, first['report']['archive_revision'])
    return producer, first['report'], identity


def _readback_retry(repo, folder, run, attempt, current_code, private):
    _, manifest, source = _retry_source(repo, run, attempt, current_code, GitHubEvidenceClient())
    at = _now()
    day = at.astimezone(JST).date()
    eligible = [row for row in manifest['rows'] if clock(row['cutoff_at']).astimezone(JST).date() == day
                and at <= clock(row['cutoff_at']) - T15]
    if not eligible:
        return dict(scope='GORICAL_READBACK_RETRY_WINDOW_CLOSED', independently_read=0)
    producer_report = folder / POLICY.producer_report_member
    _file(producer_report, evidence_report('producer', eligible, manifest['archive_revision']))
    return _readback(repo, folder, manifest['archive_revision'], producer_report, run, source['code_sha'], private,
                     retry_source=source)


def _attest_retry(repo, run, attempt, reader_run, current_code):
    client = GitHubEvidenceClient()
    producer, manifest, source = _retry_source(repo, run, attempt, current_code, client)
    readback = _origin_bundle(reader_run, attempt=1, readback_only=True)['readback']
    if readback['run']['head_sha'] != current_code:
        raise ValueError('GORICAL_READBACK_RETRY_CHECKOUT_CHANGED')
    bundle = dict(producer=producer, readback=readback)
    report = _preserve_origins(repo, manifest['archive_revision'], run, source['code_sha'], bundle, recovery_at=_now(),
                               allow_readback_retry=True)
    return dict(report, source_run_id=run, source_attempt=attempt, readback_retry_run_id=reader_run)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=tuple(JOBS))
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--archive-revision')
    parser.add_argument('--producer-report', type=Path)
    parser.add_argument('--source-run-id')
    parser.add_argument('--source-attempt', type=int)
    parser.add_argument('--compare-existing-models', action='store_true')
    parser.add_argument('--adaptive-monte-carlo', action='store_true')
    args = parser.parse_args(argv)
    try:
        args.repo = args.repo.resolve()
        run, commit = _trusted(args.repo, args.operation)
        if args.compare_existing_models and (args.operation != 'freeze'
                                             or os.getenv('GITHUB_EVENT_NAME') != 'workflow_dispatch'):
            raise ValueError('GORICAL_MATCHED_STUDY_REQUIRES_PROTECTED_MANUAL_FREEZE')
        if args.adaptive_monte_carlo and (args.operation != 'freeze'
                                         or os.getenv('GITHUB_EVENT_NAME') != 'workflow_dispatch'):
            raise ValueError('GORICAL_ADAPTIVE_TRIALS_REQUIRE_PROTECTED_MANUAL_FREEZE')
        prior_operations = ('recover', 'readback-retry', 'attest-retry')
        if args.operation not in prior_operations and (args.source_run_id is not None or args.source_attempt is not None):
            raise ValueError('GORICAL_RECOVERY_ARGUMENTS_REQUIRE_PROTECTED_RECOVERY')
        if args.operation in prior_operations:
            if (os.getenv('GITHUB_EVENT_NAME') != 'workflow_dispatch'
                    or not re.fullmatch(r'[1-9][0-9]{0,16}', args.source_run_id or '') or args.source_run_id == run
                    or args.source_attempt is None or not 1 <= args.source_attempt <= 999
                    or args.archive_revision is not None or args.producer_report is not None
                    or (args.output is not None) != (args.operation == 'readback-retry')
                    or (args.operation != 'recover' and os.getenv('GITHUB_RUN_ATTEMPT') != '1')):
                raise ValueError('GORICAL_RECOVERY_REQUIRES_PRIOR_PROTECTED_ATTEMPT')
        if args.operation == 'recover':
            report = _recover_origins(args.repo, args.source_run_id, args.source_attempt, commit)
        elif args.operation == 'attest-retry':
            report = _attest_retry(args.repo, args.source_run_id, args.source_attempt, run, commit)
        elif args.operation == 'attest':
            report = _attest(args.repo, args.archive_revision, run, commit)
            revision = report['verified_origin_revision']
            event = os.environ['GITHUB_EVENT_NAME']
            release_ready = event in _PREVIEW_EVENTS
            if event == 'workflow_run' and revision:
                day = _now().astimezone(JST).date().isoformat()
                release_ready = _completed_source_binding(day, 'GORICAL_COMPLETED_SOURCE_SUPPLEMENT') is not None
            if release_ready and revision:
                if not re.fullmatch(r'[a-f0-9]{40}', revision) or not report['genuine_gorical_pre_cutoff_originals']:
                    raise ValueError('GORICAL_SHADOW_PREVIEW_ORIGIN_REQUIRED')
                with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                    print('preview_revision=' + revision, file=output)
            notices = report.get('supplement_notices') or report.get('supplement_notice')
            if notices:
                with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                    print('supplement_notice=' + json.dumps(notices, separators=(',', ':')), file=output)
        else:
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            if not private or args.output is None:
                raise ValueError('GORICAL_BOUND_SECRET_OR_PRIVATE_DIRECTORY_REQUIRED')
            if args.operation == 'freeze':
                event = os.environ['GITHUB_EVENT_NAME']
                notice = os.getenv('GORICAL_P1_SUPPLEMENT_NOTICE')
                options = dict(supplement_notice=supplement.checked_notice(json.loads(notice))) if notice else {}
                report = _freeze(args.repo, args.output, run, commit, private,
                                 compare_existing=args.compare_existing_models,
                                 adaptive_monte_carlo=args.adaptive_monte_carlo,
                                 automatic_comparison=event in _AUTOMATIC_EVENTS and not notice,
                                 source_ready_comparison=event == 'repository_dispatch' and not notice,
                                 **options)
            elif args.operation == 'readback-retry':
                report = _readback_retry(args.repo, args.output, args.source_run_id, args.source_attempt, commit, private)
            else:
                report = _readback(args.repo, args.output, args.archive_revision, args.producer_report,
                                   run, commit, private)
    except (AttributeError, OSError, TypeError, KeyError, ValueError) as error:
        print(json.dumps(dict(state='GORICAL_SHADOW_HELD', error_type=type(error).__name__)), file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
