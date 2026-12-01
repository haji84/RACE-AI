"""Score a registered prospective comparison once per official result revision."""

import argparse
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode

from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from scripts.keirin_dt_r1_actions_enrollment import (
    INDEX_SCHEMA, REQUIRED_DAYS, STUDY_START, _archive_tip, _index_at_tip, _runs_for_study, _workflow_id,
    verify_official_wake,
)
from scripts.keirin_dt_r1_actions_followup import (
    DIGEST, JST, MAX_RACES, PROSPECTIVE_READERS, RUN_ID, WORKFLOW_API, _prospective_verified_reader,
    _queue_clear, _ready, _run_identity, _trusted_runtime,
)
from scripts.keirin_dt_r1_future_readback import fetch_report
from scripts.keirin_official_sp_watchdog import (
    Hold, REPO, REPO_API, REPO_ID, call_gh, decode, listing, main_head, metadata, positive_id, require, sha, utc,
)

SCHEMA = 'DT_R1_REGISTERED_PROSPECTIVE_RESULT_V1'
CLAIM = 'keirin-dt-r1-prospective-result'
RETENTION_DAYS = 21  # Matches the referenced producer and readback artifacts.
RESULT_PROOF = 'HOLD_PROSPECTIVE_RESULT_SNAPSHOT_UNVERIFIED'
RESULT_CLAIM = 'HOLD_PROSPECTIVE_RESULT_CLAIM_UNVERIFIED'
RECOVERY_SUFFIX = '-recovery'
WATCHDOG_FILE = 'keirin-pr71-watchdog.yml'
WATCHDOG_PATH = f'.github/workflows/{WATCHDOG_FILE}'
WATCHDOG_JOB = 'trusted-fallback'
CLAIM_STEP = 'Claim this independent readback and official result revision'
DISPATCH_STEP = 'Dispatch the existing protected official rescore'
SCORING_LABEL = re.compile(rf'KEIRIN registered result ([a-z0-9-]+) ({RUN_ID}) ([0-9a-f]{{64}})')
PRIMARY_COMPARATORS = {
    'dt-r1-official-line-relationship-rescore': ('line_113_minus_line_113_zero',),
    'dt-r1-official-back-third-rescore': ('third_back_predicted_minus_order_106',
                                          'third_back_predicted_minus_third_back_uniform'),
}


def result_snapshot(index, day):
    """Fingerprint the race IDs and each official result revision in archive order."""
    originals, results = index.get('originals'), index.get('results')
    require(index.get('schema') == INDEX_SCHEMA and index.get('day_jst') == day
            and type(originals) is dict and type(results) is dict
            and len(originals) <= MAX_RACES and results.keys() <= originals.keys(), RESULT_PROOF)
    versions = {}
    for race, rows in results.items():
        require(type(rows) is list and 1 <= len(rows) <= 16
                and all(type(row) is dict and DIGEST.fullmatch(str(row.get('evidence_sha256', '')))
                        for row in rows), RESULT_PROOF)
        versions[race] = [row['evidence_sha256'] for row in rows]
    if not versions:
        return None
    data = json.dumps([day, versions], sort_keys=True, separators=(',', ':'))
    return sha256(data.encode()).hexdigest()


def _name(readback, digest):
    return f'{CLAIM}-{readback}-{digest}'


def _result_claims(gh, name):
    query = urlencode(dict(name=name, per_page=2))
    rows, count = listing(metadata(gh, f'{REPO_API}/actions/artifacts?{query}'), 'artifacts', 2, RESULT_CLAIM)
    require(count == len(rows) <= 1 and all(row.get('name') == name and positive_id(row.get('id'))
            and row.get('expired') is False for row in rows), RESULT_CLAIM)
    return rows


def _verify_original_dispatch_skipped(gh, claim, *, current_run=None):
    """Accept only GitHub evidence that the original POST step never ran."""
    reason = 'HOLD_REGISTERED_RESULT_DISPATCH_SKIP_UNVERIFIED'
    witness = claim.get('workflow_run')
    require(type(witness) is dict and positive_id(witness.get('id')) and witness['id'] != current_run
            and witness == dict(id=witness['id'], repository_id=REPO_ID, head_repository_id=REPO_ID,
                                head_branch='main', head_sha=witness.get('head_sha'))
            and sha(witness.get('head_sha')), reason)
    workflow = metadata(gh, f'{REPO_API}/actions/workflows/{WATCHDOG_FILE}')
    require(positive_id(workflow.get('id')) and workflow.get('path') == WATCHDOG_PATH
            and workflow.get('state') == 'active', reason)
    path = f"{REPO_API}/actions/runs/{witness['id']}"
    run = metadata(gh, path)
    require(run.get('id') == witness['id'] and run.get('workflow_id') == workflow['id']
            and run.get('path') == WATCHDOG_PATH and run.get('head_branch') == 'main'
            and run.get('head_sha') == witness['head_sha']
            and run.get('event') in ('schedule', 'workflow_run', 'repository_dispatch')
            and all(type(run.get(key)) is dict and run[key].get('id') == REPO_ID
                    and run[key].get('full_name') == REPO for key in ('repository', 'head_repository'))
            and run.get('status') == 'completed' and _ready(run, allow_failure=True), reason)
    jobs, count = listing(metadata(gh, path + '/attempts/1/jobs?per_page=100'), 'jobs', 100, reason)
    selected = [job for job in jobs if job.get('name') == WATCHDOG_JOB]
    require(len(jobs) == count and len(selected) == 1, reason)
    job = selected[0]
    require(positive_id(job.get('id')) and job.get('run_id') == run['id']
            and job.get('head_sha') == witness['head_sha']
            and job.get('status') == 'completed' and _ready(job, allow_failure=True), reason)
    steps = job.get('steps')
    require(type(steps) is list and len(steps) <= 100 and all(type(step) is dict for step in steps), reason)
    upload, dispatch = ([step for step in steps if step.get('name') == name]
                        for name in (CLAIM_STEP, DISPATCH_STEP))
    require(len(upload) == len(dispatch) == 1 and
            all(positive_id(step.get('number')) and step.get('status') == 'completed'
                for step in (upload[0], dispatch[0])) and
            upload[0]['number'] < dispatch[0]['number'] and upload[0].get('conclusion') == 'success'
            and dispatch[0].get('conclusion') == 'skipped', reason)


def _matching_scores(runs, address):
    matches = []
    for row, _ in runs.values():
        title = SCORING_LABEL.fullmatch(str(row.get('display_title', '')))
        if title and title.groups() == address:
            matches.append(row)
    return matches


def _recent_study_runs(gh, workflow_id, now):
    today = now.astimezone(JST).date()
    first = max(STUDY_START, today - timedelta(days=RETENTION_DAYS - 1))
    runs = {}
    while first <= today:
        after = min(today + timedelta(days=1), first + timedelta(days=3))
        chunk = _runs_for_study(gh, workflow_id, now, first, before=after, include_result_runs=True)
        require(not runs.keys() & chunk.keys(), 'HOLD_PROSPECTIVE_STUDY_HISTORY_UNVERIFIED')
        runs.update(chunk)
        first = after
    return runs


def _prior_readbacks(runs, now):
    today = now.astimezone(JST).date()
    candidates = {}
    for row, label in runs.values():
        if label and label[0] in PROSPECTIVE_READERS and _ready(row):
            day = utc(row['created_at'], now).astimezone(JST).date()
            if STUDY_START <= day < today:
                key = (day, label[0])
                require(key not in candidates, 'HOLD_AMBIGUOUS_PROSPECTIVE_RESULT_READBACK')
                candidates[key] = (row, label)

    return candidates


def pick_result(gh, client, runs, *, now, pin):
    snapshots = {}
    hold = None
    for (day, mode), signal in sorted(_prior_readbacks(runs, now).items()):
        if day not in snapshots:
            snapshots[day] = result_snapshot(_index_at_tip(gh, pin, day.isoformat()), day.isoformat())
        digest = snapshots[day]
        row, (_, producer, baseline) = signal
        reader = str(row['id'])
        if digest is None or _matching_scores(runs, (mode, reader, digest)):
            continue
        end = datetime.combine(day + timedelta(days=1), time.min, JST) - timedelta(microseconds=1)
        name = _name(reader, digest)
        try:
            if _result_claims(gh, name + RECOVERY_SUFFIX):
                continue
            first_claim = _result_claims(gh, name)
            if first_claim:
                _verify_original_dispatch_skipped(gh, first_claim[0])
            proof = _prospective_verified_reader(client, runs, signal, end)
            require(proof.get('verified_readback_run_id') == reader, 'HOLD_PROSPECTIVE_RESULT_READBACK_UNVERIFIED')
        except Hold as error:
            hold = error
            continue
        plan = dict(schema=SCHEMA, state='READY_REGISTERED_RESULT', claim_name=name,
                    day_jst=day.isoformat(), mode=mode, base_run=baseline, producer_run=producer,
                    readback_run=reader, result_snapshot_sha256=digest, source_index_commit=pin)
        if first_claim:
            plan.update(claim_name=name + RECOVERY_SUFFIX, original_claim_id=first_claim[0]['id'])
        return plan
    if hold:
        raise hold
    return None


def study_decision(mode, reports):
    if (len(reports) != REQUIRED_DAYS or len({row['day_jst'] for row in reports}) != REQUIRED_DAYS
            or any(row.get('forecast_results_pending') != 0 or not row.get('common_scorable') for row in reports)):
        return 'WAIT_REGISTERED_OFFICIAL_RESULTS'
    diffs = []
    for pair in PRIMARY_COMPARATORS[mode]:
        diff = 0
        for row in reports:
            cells = row['paired_top1'][pair]['trifecta']
            require(set(cells) == {'both_hit', 'candidate_only', 'comparator_only', 'both_miss'}
                    and all(type(value) is int and value >= 0 for value in cells.values())
                    and sum(cells.values()) == row['common_scorable'], RESULT_PROOF)
            diff += cells['candidate_only'] - cells['comparator_only']
        diffs.append(diff)
    # Neither registered protocol promotes based on these three days.
    return 'WAIT_INDEPENDENT_CONFIRMATION' if all(diff > 0 for diff in diffs) else 'STOP_NO_TOP1_GAIN'


def review_results(gh, client, runs, *, now, pin):
    readbacks = _prior_readbacks(runs, now)
    days = sorted({day for day, _ in readbacks if all((day, mode) in readbacks for mode in PRIMARY_COMPARATORS)})
    if len(days) < REQUIRED_DAYS:
        return {}
    days = days[:REQUIRED_DAYS]
    current = {day: result_snapshot(_index_at_tip(gh, pin, day.isoformat()), day.isoformat()) for day in days}
    output = {}
    for mode in PRIMARY_COMPARATORS:
        reports = []
        for day in days:
            reader, (_, producer, baseline) = readbacks[(day, mode)]
            address = (mode, str(reader['id']), current[day])
            matches = _matching_scores(runs, address)
            require(len(matches) <= 1, 'HOLD_AMBIGUOUS_PROSPECTIVE_RESULT')
            if not matches or not _ready(matches[0]):
                break
            run = matches[0]
            receipt = fetch_report(client, str(run['id']))
            report = receipt['report']
            require(receipt['run_id'] == run['id'] and receipt['commit'] == run['head_sha']
                    and report.get('day_jst') == day.isoformat() and report.get('result_snapshot_sha256') == current[day]
                    and report.get('independent_readback_run_id') == str(reader['id'])
                    and report.get('producer_run_id') == producer and report.get('base_producer_run_id') == baseline
                    and sha(report.get('result_archive_commit')) and report.get('production_promoted') is False
                    and report.get('provider_source_requests') == report.get('new_forecasts') == report.get('state_writes') == 0,
                    RESULT_PROOF)
            reports.append(report)
        output[mode] = study_decision(mode, reports)
    return output


def _verify_result_wake(gh, payload, now, workflow_id):
    trigger = payload.get('workflow_run')
    if type(trigger) is dict and trigger.get('path') != '.github/workflows/keirin-result-live.yml':
        return verify_official_wake(gh, payload, now)
    reason = 'HOLD_PROSPECTIVE_RESULT_WAKE_UNVERIFIED'
    require(payload.get('action') == 'completed' and _run_identity(trigger, workflow_id), reason)
    run = metadata(gh, f"{REPO_API}/actions/runs/{trigger['id']}")
    label = run.get('display_title', '')
    require(_run_identity(run, workflow_id) and _ready(run, allow_failure=bool(SCORING_LABEL.fullmatch(label)))
            and all(run.get(key) == trigger.get(key) for key in ('id', 'head_sha', 'event', 'run_attempt', 'display_title'))
            and (run['event'] == 'schedule' or (run['event'] == 'workflow_dispatch'
                  and (label == 'KEIRIN official result observation' or label.startswith('KEIRIN registered result ')))), reason)
    utc(run['updated_at'], now, reason)
    return run['id']


def dispatch_result(gh, *, plan, checkout, now, run_id, artifact_id):
    reason = 'HOLD_REGISTERED_RESULT_PLAN_UNVERIFIED'
    digest = plan.get('result_snapshot_sha256')
    try:
        day = datetime.strptime(plan['day_jst'], '%Y-%m-%d').date()
        runs = [plan[key] for key in ('base_run', 'producer_run', 'readback_run')]
    except (KeyError, ValueError) as error:
        raise Hold(reason) from error
    require(plan.get('schema') == SCHEMA and plan.get('state') == 'READY_REGISTERED_RESULT'
            and plan.get('mode') in PROSPECTIVE_READERS and all(type(run) is str and run.isdecimal()
            and positive_id(int(run)) and run == str(int(run)) for run in runs)
            and len(set(runs)) == len(runs) and type(digest) is str and DIGEST.fullmatch(digest)
            and sha(plan.get('source_index_commit')) and STUDY_START <= day < now.astimezone(JST).date()
            and day.isoformat() == plan['day_jst'], reason)
    name = _name(runs[2], digest)
    recovering = 'original_claim_id' in plan
    claim_name = name + RECOVERY_SUFFIX if recovering else name
    claims = _result_claims(gh, claim_name)
    require(plan.get('claim_name') == claim_name and len(claims) == 1 and claims[0]['id'] == artifact_id
            and claims[0].get('workflow_run') == dict(id=run_id, repository_id=REPO_ID,
                head_repository_id=REPO_ID, head_branch='main', head_sha=checkout), RESULT_CLAIM)
    if recovering:
        first_claim = _result_claims(gh, name)
        require(len(first_claim) == 1 and positive_id(plan.get('original_claim_id'))
                and first_claim[0]['id'] == plan['original_claim_id'] != artifact_id, RESULT_CLAIM)
        _verify_original_dispatch_skipped(gh, first_claim[0], current_run=run_id)
        # The watchdog serializes its own claims. Recheck result runs in case an operator
        # requested an exact rescore between planning and having the recovery claim.
        recent = _runs_for_study(gh, _workflow_id(gh), now, now.astimezone(JST).date(), include_result_runs=True)
        require(not _matching_scores(recent, (plan['mode'], runs[2], digest)),
                'HOLD_REGISTERED_RESULT_ALREADY_REQUESTED')
    tip = _archive_tip(gh)
    require(result_snapshot(_index_at_tip(gh, tip, plan['day_jst']), plan['day_jst']) == digest,
            'HOLD_REGISTERED_RESULT_SUPERSEDED')
    require(main_head(gh) == checkout, 'HOLD_MAIN_HEAD_CHANGED')
    raw = gh(('api', '--hostname', 'github.com', '--method', 'POST', WORKFLOW_API + '/dispatches',
              '-f', 'ref=main', '-F', 'return_run_details=true', '-f', f"inputs[mode]={plan['mode']}",
              '-f', f"inputs[dossier_day]={plan['day_jst']}", '-f', f'inputs[dt_r1_blind_base_run]={runs[0]}',
              '-f', f'inputs[dt_r1_producer_run]={runs[1]}', '-f', f'inputs[dt_r1_readback_run]={runs[2]}',
              '-f', f"inputs[dt_r1_probability_archive]={plan['source_index_commit']}",
              '-f', f'inputs[dt_r1_prospective_result_sha]={digest}'))
    response = decode(raw, 4096, 'HOLD_REGISTERED_RESULT_DISPATCH_UNCONFIRMED')
    require(positive_id(response.get('workflow_run_id')), 'HOLD_REGISTERED_RESULT_DISPATCH_UNCONFIRMED')
    return dict(plan, state='DISPATCHED_REGISTERED_RESULT', result_run_id=response['workflow_run_id'])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', required=True, type=Path)
    parser.add_argument('--dispatch', action='store_true')
    args = parser.parse_args(argv)
    env = os.environ
    now = datetime.now(timezone.utc)
    try:
        checkout = subprocess.check_output(['git', 'rev-parse', '--verify', 'HEAD'], text=True,
                                           stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           timeout=5).strip()
        _trusted_runtime(env, checkout)
        require(env.get('GITHUB_REF_PROTECTED') == 'true' and env.get('GITHUB_RUN_ATTEMPT') == '1'
                and env.get('GITHUB_JOB') == 'trusted-fallback' and env.get('GH_TOKEN')
                and env['GITHUB_EVENT_NAME'] in ('schedule', 'workflow_run', 'repository_dispatch'),
                'HOLD_UNTRUSTED_REGISTERED_RESULT_RUNTIME')
        if args.dispatch:
            plan = decode(args.plan.read_bytes(), 4096, RESULT_CLAIM)
            report = dispatch_result(call_gh, plan=plan, checkout=checkout, now=now,
                run_id=int(env['GITHUB_RUN_ID']), artifact_id=int(env['DT_R1_RESULT_CLAIM_ID']))
        else:
            workflow_id = _workflow_id(call_gh)
            if env['GITHUB_EVENT_NAME'] in ('workflow_run', 'repository_dispatch'):
                reason = 'HOLD_PROSPECTIVE_RESULT_WAKE_UNVERIFIED'
                with Path(env['GITHUB_EVENT_PATH']).open('rb') as stream:
                    payload = decode(stream.read(2_000_001), 2_000_000, reason)
                if env['GITHUB_EVENT_NAME'] == 'workflow_run':
                    _verify_result_wake(call_gh, payload, now, workflow_id)
                else:
                    # This is a wake signal only. Scores and inputs still come
                    # from repository metadata and the pinned official archive.
                    require(env.get('GITHUB_ACTOR') == 'github-actions[bot]' and payload.get('action') in
                            ('keirin-official-sp-settled', 'keirin-dt-r1-registered-result-finished'), reason)
            require(main_head(call_gh) == checkout, 'HOLD_MAIN_HEAD_CHANGED')
            runs = _recent_study_runs(call_gh, workflow_id, now)
            decisions = {}
            client = GitHubEvidenceClient(token=env['GH_TOKEN'])
            report = None
            if _prior_readbacks(runs, now):
                pin = _archive_tip(call_gh)
                report = pick_result(call_gh, client, runs, now=now, pin=pin)
                if report is None:
                    decisions = review_results(call_gh, client, runs, now=now, pin=pin)
            if report is not None:
                # A busy shared queue leaves the revision unclaimed for the next completion.
                _queue_clear(call_gh, workflow_id)
                with args.plan.open('x') as stream:
                    json.dump(report, stream, sort_keys=True)
                with Path(env['GITHUB_OUTPUT']).open('a') as stream:
                    stream.write(f"claim={report['claim_name']}\n")
            else:
                report = dict(schema=SCHEMA, state='WAIT_REGISTERED_READBACK_OR_NEW_RESULT', decisions=decisions)
    except (Hold, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        report = dict(schema=SCHEMA, state=str(error) if type(error) is Hold else 'HOLD_REGISTERED_RESULT_UNAVAILABLE')
    print(json.dumps(report, sort_keys=True))
    with Path(env['GITHUB_STEP_SUMMARY']).open('a') as stream:
        stream.write(f"\nDT-R1 registered results — {report['state']}\n")


if __name__ == '__main__':
    main()
