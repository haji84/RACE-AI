"""Start the registered DT-R1 prospective study from official Git metadata."""

import argparse
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import urlencode

from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from scripts.keirin_dt_r1_actions_followup import (
    JST, MAX_RACES, MAX_RUNS, PROSPECTIVE_BASE, PROSPECTIVE_FINISHES, PROSPECTIVE_READERS, T15,
    WORKFLOW_API, WORKFLOW_NAME, WORKFLOW_PATH, WORKFLOW_REF,
    _label, _prospective_evidence, _prospective_receipt, _prospective_verified_reader,
    _queue_clear, _ready, _run_identity,
)
from scripts.keirin_official_sp_watchdog import (
    CAPTURE_JOB, READBACK_JOB, TRUSTED_EVENTS as OFFICIAL_EVENTS,
    WORKFLOW_PATH as OFFICIAL_WORKFLOW_PATH, Hold, REPO, REPO_API, REPO_ID,
    active_workflow as active_official_workflow, call_gh, decode, listing, main_head,
    metadata, positive_id, require, sha, utc, validate_run as validate_official_run,
)


SCHEMA = 'DT_R1_ACTIONS_PROSPECTIVE_ENROLLMENT_V1'
INDEX_SCHEMA = 'RACE_AI_KEIRIN_OFFICIAL_SP_EVIDENCE_INDEX_V1'
ARCHIVE_REF = 'refs/heads/state/keirin-encrypted-history'
INDEX_ROOT = 'state/keirin/ab/official-sp/v1'
STUDY_START = date(2026, 12, 1)
REQUIRED_DAYS = 3
CLAIM_NAME = 'keirin-dt-r1-prospective-enrollment-'
MAX_PAGES = 10  # GitHub returns at most 1,000 filtered runs.


def _workflow_id(gh):
    workflow = metadata(gh, WORKFLOW_API)
    require(positive_id(workflow.get('id')) and workflow.get('path') == WORKFLOW_PATH
            and workflow.get('name') == WORKFLOW_NAME and workflow.get('state') == 'active',
            'HOLD_PROSPECTIVE_RESULT_WORKFLOW_UNVERIFIED')
    return workflow['id']


def verify_official_wake(gh, payload, now):
    """Accept only a completed first-attempt official capture and readback."""
    reason = 'HOLD_PROSPECTIVE_OFFICIAL_WAKE_UNVERIFIED'
    trigger = payload.get('workflow_run')
    require(payload.get('action') == 'completed' and type(trigger) is dict
            and positive_id(trigger.get('id')) and trigger.get('path') == OFFICIAL_WORKFLOW_PATH
            and trigger.get('event') in OFFICIAL_EVENTS and trigger.get('run_attempt') == 1
            and trigger.get('conclusion') == 'success', reason)
    workflow_id = active_official_workflow(gh)
    run_path = f"{REPO_API}/actions/runs/{trigger['id']}"
    run = metadata(gh, run_path)
    validate_official_run(run, workflow_id)
    require(all(run.get(key) == trigger.get(key) for key in ('id', 'head_sha', 'run_attempt', 'event'))
            and run.get('status') == 'completed' and run.get('conclusion') == 'success'
            and utc(run.get('updated_at'), now, reason).astimezone(JST).date() == now.astimezone(JST).date(),
            reason)
    jobs, total = listing(metadata(gh, run_path + '/attempts/1/jobs?per_page=100'), 'jobs', 100, reason)
    selected = [job for job in jobs if job.get('name') in (CAPTURE_JOB, READBACK_JOB)]
    require(total == len(jobs) and len(selected) == 2
            and {job['name'] for job in selected} == {CAPTURE_JOB, READBACK_JOB}
            and all(job.get('status') == 'completed' and job.get('conclusion') == 'success'
                    and job.get('run_id') == run['id'] and job.get('run_attempt') == 1
                    and job.get('head_sha') == run['head_sha'] for job in selected), reason)
    return run['id']


def _runs_for_study(gh, workflow_id, now, start, *, before=None, include_result_runs=False):
    since = datetime.combine(start, time.min, JST).astimezone(timezone.utc)
    time_filter = '>=' + since.strftime('%Y-%m-%dT%H:%M:%SZ')
    if before is not None:
        latest = datetime.combine(before, time.min, JST).astimezone(timezone.utc) - timedelta(seconds=1)
        time_filter = since.strftime('%Y-%m-%dT%H:%M:%SZ') + '..' + latest.strftime('%Y-%m-%dT%H:%M:%SZ')
    reason = 'HOLD_PROSPECTIVE_STUDY_HISTORY_UNVERIFIED'
    runs = {}
    seen = set()
    total = None
    for page in range(1, MAX_PAGES + 1):
        query = urlencode(dict(branch='main', event='workflow_dispatch',
                               created='>=' + since.strftime('%Y-%m-%dT%H:%M:%SZ'),
                               page=page, per_page=MAX_RUNS))
        response = metadata(gh, WORKFLOW_API + '/runs?' + query)
        rows, count = response.get('workflow_runs'), response.get('total_count')
        require(type(rows) is list and type(count) is int and 0 <= count < MAX_PAGES * MAX_RUNS
                and (total is None or total == count)
                and len(rows) == max(0, min(MAX_RUNS, count - (page - 1) * MAX_RUNS)), reason)
        total = count
        for run in rows:
            require(_run_identity(run, workflow_id) and run.get('event') == 'workflow_dispatch', reason)
            run_id = str(run['id'])
            created = utc(run.get('created_at'), now, reason)
            require(run_id not in seen and created >= since and (before is None or created <= latest), reason)
            seen.add(run_id)
            label = _label(run)
            if ((label is not None and label[0] in PROSPECTIVE_FINISHES | {PROSPECTIVE_BASE})
                    or (include_result_runs and str(run.get('display_title', '')).startswith('KEIRIN registered result '))):
                runs[run_id] = (run, label)
        if len(seen) == total:
            return runs
    raise Hold(reason)


def _today_attempted(runs, day, now):
    return any(label[0] == PROSPECTIVE_BASE and utc(run['created_at'], now).astimezone(JST).date() == day
               for run, label in runs.values())


def _verified_days(client, runs, now):
    readers = {}
    today = now.astimezone(JST).date()
    for run, label in runs.values():
        if label[0] not in PROSPECTIVE_READERS or not _ready(run):
            continue
        day = utc(run['created_at'], now).astimezone(JST).date()
        if STUDY_START <= day < today:
            readers.setdefault(day, {}).setdefault(label[0], []).append((run, label))
    verified = set()
    for day, modes in sorted(readers.items()):
        if modes.keys() != PROSPECTIVE_READERS.keys() or any(len(rows) != 1 for rows in modes.values()):
            continue
        proofs = [rows[0] for rows in modes.values()]
        baseline_ids = {label[2] for _, label in proofs}
        if len(baseline_ids) != 1:
            continue
        baseline, label = runs.get(next(iter(baseline_ids)), ({}, None))
        if label != (PROSPECTIVE_BASE, '-', '-') or not _ready(baseline):
            continue
        end_of_day = datetime.combine(day + timedelta(days=1), time.min, JST) - timedelta(microseconds=1)
        try:
            _, _, deadline = _prospective_evidence(client, baseline, None, end_of_day)
        except Hold as error:
            if str(error) == 'HOLD_PROSPECTIVE_T15_CLOSED':
                continue
            raise
        if any(_prospective_receipt(client, reader, end_of_day)['completed_at'] > deadline
               for reader, _ in proofs):
            continue
        # A late retained reader is ineligible. An on-time day still needs the
        # original, both producer chains and independent readback receipts.
        require(all(_prospective_verified_reader(client, runs, proof, end_of_day) for proof in proofs),
                'HOLD_PROSPECTIVE_PAST_READBACK_UNVERIFIED')
        verified.add(day.isoformat())
        if len(verified) == REQUIRED_DAYS:
            break
    return verified


def _archive_tip(gh):
    ref = metadata(gh, f'{REPO_API}/git/ref/heads/state/keirin-encrypted-history')
    target = ref.get('object')
    require(ref.get('ref') == ARCHIVE_REF and type(target) is dict
            and target.get('type') == 'commit' and sha(target.get('sha')),
            'HOLD_PROSPECTIVE_ARCHIVE_UNVERIFIED')
    return target['sha']


def _index_at_tip(gh, pin, day):
    args = ('api', '--hostname', 'github.com', '-H', 'Accept: application/vnd.github.raw+json',
            f'{REPO_API}/contents/{INDEX_ROOT}/{day}/index.json?ref={pin}')
    try:
        data = gh(args)
    except (Hold, OSError, subprocess.SubprocessError):
        raise Hold('HOLD_PROSPECTIVE_OFFICIAL_INDEX_UNAVAILABLE') from None
    return decode(data, 2_000_000, 'HOLD_PROSPECTIVE_OFFICIAL_INDEX_UNVERIFIED')


def eligible_deadline(index, day, now):
    reason = 'HOLD_PROSPECTIVE_OFFICIAL_INDEX_UNVERIFIED'
    require(index.get('schema') == INDEX_SCHEMA and index.get('day_jst') == day
            and type(index.get('originals')) is dict and len(index['originals']) <= MAX_RACES
            and type(index.get('results')) is dict, reason)
    require(not index['results'], 'HOLD_PROSPECTIVE_OUTCOMES_ALREADY_REGISTERED')
    require(type(index.get('registry')) is dict and index['originals'],
            'HOLD_PROSPECTIVE_NO_OFFICIAL_ORIGINAL')
    cutoffs = []
    for original in index['originals'].values():
        require(type(original) is dict, reason)
        cutoff = utc(original.get('cutoff_at'), now + timedelta(days=1), reason)
        require(cutoff.astimezone(JST).date().isoformat() == day, reason)
        cutoffs.append(cutoff)
    deadline = min(cutoffs) - T15
    require(now < deadline, 'HOLD_PROSPECTIVE_T15_CLOSED')
    return deadline


def _claims(gh, day):
    reason = 'HOLD_PROSPECTIVE_ENROLLMENT_CLAIM_HISTORY'
    query = urlencode(dict(name=CLAIM_NAME + day, per_page=2))
    claims, count = listing(metadata(gh, f'{REPO_API}/actions/artifacts?{query}'), 'artifacts', 2, reason)
    require(len(claims) == count and all(item.get('name') == CLAIM_NAME + day
            and item.get('expired') is False and positive_id(item.get('id')) for item in claims), reason)
    return claims


def _require_claim(gh, day, *, checkout_sha, run_id, artifact_id):
    claims = _claims(gh, day)
    require(len(claims) == 1 and claims[0]['id'] == artifact_id
            and claims[0].get('workflow_run') == dict(id=run_id, repository_id=REPO_ID,
                head_repository_id=REPO_ID, head_branch='main', head_sha=checkout_sha),
            'HOLD_PROSPECTIVE_ENROLLMENT_CLAIM_UNVERIFIED')


def start_once(gh, client, *, checkout_sha, now, claim=None):
    current = now()
    day = current.astimezone(JST).date()
    report = dict(schema=SCHEMA, day_jst=day.isoformat(), dispatch_attempted=False)
    try:
        require(day >= STUDY_START and main_head(gh) == checkout_sha, 'HOLD_PROSPECTIVE_ENROLLMENT_MAIN')
        workflow_id = _workflow_id(gh)
        daily = _runs_for_study(gh, workflow_id, current, day)
        require(not _today_attempted(daily, day, current), 'HOLD_PROSPECTIVE_BASELINE_ALREADY_ATTEMPTED')
        pin = _archive_tip(gh)
        deadline = eligible_deadline(_index_at_tip(gh, pin, day), day.isoformat(), current)
        earlier = _runs_for_study(gh, workflow_id, current, STUDY_START) if day > STUDY_START else daily
        verified = _verified_days(client, earlier, current)
        report.update(source_index_commit=pin, deadline_at=deadline.isoformat(), verified_days=len(verified))
        if len(verified) >= REQUIRED_DAYS:
            return dict(report, state='STOP_PROSPECTIVE_THREE_VERIFIED_DAYS')
        if claim is None:
            require(not _claims(gh, day.isoformat()), 'HOLD_PROSPECTIVE_ENROLLMENT_ALREADY_CLAIMED')
            _queue_clear(gh, workflow_id)
            return dict(report, state='READY_PROSPECTIVE_BASELINE')
        run_id, artifact_id, planned_pin = claim
        require(planned_pin == pin, 'HOLD_PROSPECTIVE_ARCHIVE_CHANGED')
        _require_claim(gh, day.isoformat(), checkout_sha=checkout_sha, run_id=run_id, artifact_id=artifact_id)
        latest = now()
        require(latest.astimezone(JST).date() == day and current <= latest < deadline,
                'HOLD_PROSPECTIVE_ENROLLMENT_TIME_CHANGED')
        daily = _runs_for_study(gh, workflow_id, latest, day)
        require(not _today_attempted(daily, day, latest), 'HOLD_PROSPECTIVE_BASELINE_ALREADY_ATTEMPTED')
        _queue_clear(gh, workflow_id)
        require(_archive_tip(gh) == pin, 'HOLD_PROSPECTIVE_ARCHIVE_CHANGED')
        require(main_head(gh) == checkout_sha, 'HOLD_PROSPECTIVE_ENROLLMENT_MAIN')
        require(now() < deadline, 'HOLD_PROSPECTIVE_T15_CLOSED')
        report['dispatch_attempted'] = True
        reason = 'HOLD_PROSPECTIVE_ENROLLMENT_DISPATCH_UNCONFIRMED'
        response = gh(('api', '--hostname', 'github.com', '-H', 'X-GitHub-Api-Version: 2022-11-28',
                       '--method', 'POST', WORKFLOW_API + '/dispatches',
                       '-f', 'ref=main', '-F', 'return_run_details=true', '-f', f'inputs[mode]={PROSPECTIVE_BASE}',
                       '-f', f'inputs[dossier_day]={day.isoformat()}', '-f', 'inputs[dt_r1_prospective_followup]=true'))
        run_id = decode(response, 4096, reason).get('workflow_run_id')
        require(positive_id(run_id), reason)
        return dict(report, state='DISPATCHED_PROSPECTIVE_BASELINE', baseline_run_id=run_id)
    except (Hold, OSError, ValueError, subprocess.SubprocessError) as error:
        if report['dispatch_attempted']:
            state = 'HOLD_PROSPECTIVE_ENROLLMENT_DISPATCH_UNCONFIRMED'
        else:
            state = str(error) if type(error) is Hold else 'HOLD_PROSPECTIVE_ENROLLMENT_UNAVAILABLE'
        return dict(report, state=state)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', required=True, type=Path)
    parser.add_argument('--dispatch', action='store_true')
    args = parser.parse_args(argv)
    try:
        event = os.environ['GITHUB_EVENT_NAME']
        checkout = subprocess.check_output(['git', 'rev-parse', '--verify', 'HEAD'], text=True,
                                           stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           timeout=5).strip()
        require(os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('GITHUB_REPOSITORY') == REPO
                and os.environ.get('GITHUB_REPOSITORY_ID') == str(REPO_ID)
                and os.environ.get('GITHUB_REF') == 'refs/heads/main'
                and os.environ.get('GITHUB_WORKFLOW_REF') == WORKFLOW_REF and sha(checkout)
                and os.environ.get('GITHUB_SHA') == checkout and os.environ.get('GITHUB_RUN_ATTEMPT') == '1'
                and event in ('schedule', 'push', 'workflow_run') and os.environ.get('GH_TOKEN'),
                'HOLD_UNTRUSTED_PROSPECTIVE_ENROLLMENT_RUNTIME')
        wake_id = None
        if event == 'workflow_run':
            with Path(os.environ['GITHUB_EVENT_PATH']).open('rb') as stream:
                wake = decode(stream.read(2_000_001), 2_000_000, 'HOLD_PROSPECTIVE_OFFICIAL_WAKE_UNVERIFIED')
            wake_id = verify_official_wake(call_gh, wake, datetime.now(timezone.utc))
        claim = None
        if args.dispatch:
            require(event != 'push', 'HOLD_UNTRUSTED_PROSPECTIVE_ENROLLMENT_RUNTIME')
            run_id = int(os.environ['GITHUB_RUN_ID'])
            artifact_id = int(os.environ['DT_R1_ENROLLMENT_CLAIM_ID'])
            plan = decode(args.plan.read_bytes(), 4096, 'HOLD_PROSPECTIVE_ENROLLMENT_PLAN_UNVERIFIED')
            planned_pin = plan.get('source_index_commit')
            require(positive_id(run_id) and positive_id(artifact_id) and sha(planned_pin)
                    and plan.get('schema') == SCHEMA and plan.get('state') == 'READY_PROSPECTIVE_BASELINE'
                    and plan.get('day_jst') == datetime.now(JST).date().isoformat(),
                    'HOLD_PROSPECTIVE_ENROLLMENT_PLAN_UNVERIFIED')
            claim = run_id, artifact_id, planned_pin
        result = start_once(call_gh, GitHubEvidenceClient(token=os.environ['GH_TOKEN']), checkout_sha=checkout,
                            now=lambda: datetime.now(timezone.utc), claim=claim)
        if wake_id is not None:
            result['official_wake_run_id'] = wake_id
        if not args.dispatch and event != 'push' and result['state'] == 'READY_PROSPECTIVE_BASELINE':
            with args.plan.open('x') as stream:
                json.dump(result, stream, sort_keys=True, allow_nan=False)
            with Path(os.environ['GITHUB_OUTPUT']).open('a') as stream:
                stream.write('day=' + result['day_jst'] + '\n')

    except (Hold, KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        result = dict(schema=SCHEMA, state=str(error) if type(error) is Hold
                      else 'HOLD_PROSPECTIVE_ENROLLMENT_UNAVAILABLE')
    serialized = json.dumps(result, sort_keys=True, allow_nan=False)
    print(serialized)
    with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as stream:
        stream.write(f'\n### DT-R1 prospective study enrollment\n\n```json\n{serialized}\n```\n')


if __name__ == '__main__':
    main()
