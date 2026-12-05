"""Recover one missing official capture using the existing protected capture job."""

import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
from subprocess import SubprocessError
from urllib.parse import urlencode
from zipfile import BadZipFile, ZipFile

from scripts import keirin_dt_r1_actions_enrollment as evidence
from scripts import keirin_official_sp_watchdog as official


SCHEMA = 'GORICAL_OFFICIAL_CAPTURE_RECOVERY_V1'
CLAIM_PREFIX = 'gorical-official-capture-recovery-'
CLAIM_FILE = 'gorical-official-capture-recovery.json'
SCHEDULE = '1-56/5 * * * *'
WATCH_PATH = '.github/workflows/keirin-pr71-watchdog.yml'
WATCH_WORKFLOW_ID = 412673167
RESULT_PATH = '.github/workflows/keirin-result-live.yml'
RESULT_WORKFLOW_ID = 425209992
MIN_GAP, MAX_GAP = timedelta(minutes=30), timedelta(hours=6)
MIN_LEAD, LOOKAHEAD = timedelta(minutes=30), timedelta(hours=3)
CLAIM_TTL = timedelta(minutes=15)
INVALID = 'HOLD_CAPTURE_RECOVERY_EVIDENCE'
RUNTIME = 'HOLD_CAPTURE_RECOVERY_RUNTIME'
OUTAGE = 'HOLD_CAPTURE_RECOVERY_OUTAGE_UNVERIFIED'
NO_WINDOW = 'HOLD_CAPTURE_RECOVERY_NO_KNOWN_PRECUTOFF_WINDOW'
READY = 'CAPTURE_RECOVERY_READY'
BOT = {'id': 41898282, 'login': 'github-actions[bot]', 'type': 'Bot'}


def _day(now):
    return now.astimezone(official.JST).date().isoformat()


def check_trigger(gh, payload, event_name, now):
    if event_name == 'schedule':
        official.require(payload.get('schedule') == SCHEDULE, RUNTIME)
        return
    event = payload.get('workflow_run')
    official.require(event_name == 'workflow_run' and payload.get('action') == 'completed'
                     and type(event) is dict and official.positive_id(event.get('id')), RUNTIME)
    wire = official.metadata(gh, f"{official.REPO_API}/actions/runs/{event['id']}/attempts/1")
    expected = dict(id=event['id'], path=RESULT_PATH, workflow_id=RESULT_WORKFLOW_ID, head_branch='main',
                    event='schedule', run_attempt=1, status='completed', conclusion='success')
    official.require(all(wire.get(key) == event.get(key) == value for key, value in expected.items())
                     and official.sha(wire.get('head_sha')) and wire['head_sha'] == event.get('head_sha')
                     and all(type(row.get(field)) is dict and row[field].get('id') == official.REPO_ID
                             for row in (wire, event) for field in ('repository', 'head_repository')), RUNTIME)
    finished = official.utc(wire.get('updated_at'), now, RUNTIME)
    official.require(_day(finished) == _day(now) and timedelta(0) <= now - finished <= MIN_GAP, RUNTIME)


def open_cutoffs(index, day, now):
    # These times show an active future race window. The existing capture job
    # must discover and authenticate the cutoff of every race it actually takes.
    originals, registry = index.get('originals'), index.get('registry')
    official.require(index.get('schema') == evidence.INDEX_SCHEMA and index.get('day_jst') == day
                     and type(originals) is dict and len(originals) <= evidence.MAX_RACES
                     and type(registry) is dict and official.utc(registry.get('observed_at'), now, INVALID) <= now,
                     INVALID)
    count = 0
    for race, original in originals.items():
        official.require(re.fullmatch(day.replace('-', '') + r'[0-9]{4}', race) is not None
                         and type(original) is dict and original.get('race_id') == race
                         and original.get('kind') == 'original', INVALID)
        cutoff = official.utc(original.get('cutoff_at'), now + timedelta(days=1), INVALID)
        observed = official.utc(original.get('observed_at'), now, INVALID)
        official.require(_day(cutoff) == day and observed < cutoff, INVALID)
        count += observed <= now and now + MIN_LEAD <= cutoff - evidence.T15 <= now + LOOKAHEAD
    return count


def history_outage(summary, day, started, finished, now):
    statuses, diagnostics = summary.get('statuses'), summary.get('safe_diagnostics')
    requests = summary.get('source_requests')
    official.require(summary.get('schema') == official.CAPTURE_SCHEMA and summary.get('day_jst') == day
                     and summary.get('state') == 'HOLD_OFFICIAL_SP_SOURCE_UNAVAILABLE'
                     and summary.get('provider_denied') is False
                     and summary.get('source_or_forecast_plaintext_exposed') is False
                     and summary.get('source_lease_finish_failed', False) is False
                     and type(requests) is int and 0 < requests <= 300 and type(statuses) is dict
                     and not statuses.get('PROVIDER_STOPPED')
                     and type(statuses.get('SOURCE_CAPTURE_BUDGET_PENDING')) is int
                     and statuses['SOURCE_CAPTURE_BUDGET_PENDING'] > 0
                     and type(diagnostics) is list and 0 < len(diagnostics) <= 32
                     and all(type(item) is dict and item.get('http_status') not in (401, 403, 407, 429)
                             for item in diagnostics), OUTAGE)
    last = diagnostics[-1]
    expected = dict(schema='RACE_AI_KEIRIN_OFFICIAL_SP_DIAGNOSTIC_V1', purpose='OFFICIAL_HISTORY_RESULT',
                    source_host='keirin.jp', source_path='/sp/race', method='POST',
                    stage='HTTP_RESPONSE', reason='HTTP_ERROR', http_status=502)
    official.require(set(last) == {*expected, 'observed_at'}
                     and all(last[key] == value for key, value in expected.items()), OUTAGE)
    interrupted = official.utc(last['observed_at'], now, OUTAGE)
    official.require(started <= interrupted <= finished and _day(interrupted) == day, OUTAGE)
    return interrupted


def require_no_newer_run(gh, workflow_id, finished, now, *, current=None):
    # Use creation, not completion, to count queued or failed primary attempts.
    query = urlencode(dict(branch='main', created='>=' + finished.strftime('%Y-%m-%dT%H:%M:%SZ'), per_page=100))
    rows, total = official.listing(official.metadata(gh, f'{official.WORKFLOW_API}/runs?{query}'),
                                   'workflow_runs', 100, INVALID)
    official.require(total == len(rows) and len({row.get('id') for row in rows}) == len(rows), INVALID)
    for row in rows:
        official.validate_run(row, workflow_id)
        official.require(finished.replace(microsecond=0) <= official.utc(row.get('created_at'), now, INVALID) <= now,
                         INVALID)
        if row['id'] != current:
            official.require(row.get('event') not in official.TRUSTED_EVENTS, 'HOLD_CAPTURE_RECOVERY_NEWER_PRODUCER')


def _recheck(gh, plan, now, *, current=None):
    day, head = plan['day'], plan['head']
    prepared = official.utc(plan['prepared_at'], now, INVALID)
    finished = official.utc(plan['capture_finished_at'], now, INVALID)
    official.require(_day(now) == _day(prepared) == _day(finished) == day
                     and timedelta(0) <= now - prepared <= CLAIM_TTL
                     and MIN_GAP <= now - finished <= MAX_GAP
                     and official.main_head(gh) == head, 'HOLD_CAPTURE_RECOVERY_MAIN_OR_WINDOW_CHANGED')
    workflow_id = official.active_workflow(gh)
    require_no_newer_run(gh, workflow_id, finished, now, current=current)
    pin = evidence._archive_tip(gh)
    official.require_unchanged_provider_stop(gh, pin)
    official.require(open_cutoffs(evidence._index_at_tip(gh, pin, day), day, now) > 0, NO_WINDOW)


def _claims(gh, day):
    query = urlencode(dict(name=CLAIM_PREFIX + day, per_page=100))
    rows, total = official.listing(official.metadata(gh, f'{official.REPO_API}/actions/artifacts?{query}'),
                                   'artifacts', 100, INVALID)
    official.require(len(rows) == total, INVALID)
    trusted = []
    for row in rows:
        origin = row.get('workflow_run')
        if (type(origin) is not dict or origin.get('head_branch') != 'main'
                or origin.get('repository_id') != official.REPO_ID
                or origin.get('head_repository_id') != official.REPO_ID):
            continue
        official.require(official.positive_id(origin.get('id')) and official.sha(origin.get('head_sha')), INVALID)
        run = official.metadata(gh, f"{official.REPO_API}/actions/runs/{origin['id']}/attempts/1")
        if run.get('workflow_id') != WATCH_WORKFLOW_ID or run.get('path') != WATCH_PATH:
            continue
        official.require(row.get('name') == CLAIM_PREFIX + day and row.get('expired') is False
                         and official.positive_id(row.get('id'))
                         and run.get('id') == origin['id'] and run.get('head_sha') == origin['head_sha']
                         and run.get('head_branch') == 'main' and run.get('run_attempt') == 1
                         and run.get('event') in ('schedule', 'workflow_run')
                         and all(type(run.get(key)) is dict and run[key].get('id') == official.REPO_ID
                                 for key in ('repository', 'head_repository')), INVALID)
        trusted.append((row, run))
    return trusted


def prepare(gh, checkout, run_id, now):
    day = _day(now)
    official.require(official.main_head(gh) == checkout, 'HOLD_CAPTURE_RECOVERY_MAIN_OR_WINDOW_CHANGED')
    official.require(not _claims(gh, day), 'HOLD_CAPTURE_RECOVERY_ALREADY_CLAIMED')
    workflow = official.active_workflow(gh)
    official.require_idle(gh, workflow)
    run, started, finished, publication = official.latest_capture(gh, workflow, now)
    official.require(run['run_attempt'] == 1 and _day(started) == _day(finished) == day
                     and MIN_GAP <= now - finished <= MAX_GAP, 'HOLD_CAPTURE_RECOVERY_NO_SCHEDULE_GAP')
    require_no_newer_run(gh, workflow, finished, now)
    summary = official.safe_job_report(gh, run, now, 'receipt', 'summary.json', finished,
                                       publication.capture_job_end if publication else None)
    interrupted = history_outage(summary, day, started, finished, now)
    pin, leases = official.source_leases(gh, day)
    _, lease, opened, closed = official.closed_source_lease(gh, run, now, day, official.CAPTURE_JOB,
                                                           leases, (started, finished), summary['source_requests'])
    official.require(lease['state'] == 'PARTIAL' and opened <= interrupted <= closed
                     and lease.get('purpose_counts', {}).get('OFFICIAL_HISTORY_RESULT', 0) > 0, OUTAGE)
    official.require_unchanged_provider_stop(gh, pin)
    opportunities = open_cutoffs(evidence._index_at_tip(gh, pin, day), day, now)
    official.require(opportunities > 0, NO_WINDOW)
    return dict(schema=SCHEMA, day=day, head=checkout, watch_run_id=run_id, previous_capture_run_id=run['id'],
                archive_commit=pin, prepared_at=now.isoformat(), capture_finished_at=finished.isoformat(),
                upcoming_cutoffs=opportunities)


def _verify_claim_job(gh, artifact, plan, now):
    base = f"{official.REPO_API}/actions/runs/{plan['watch_run_id']}/attempts/1"
    rows, total = official.listing(official.metadata(gh, f'{base}/jobs?per_page=100'), 'jobs', 100, INVALID)
    watchdog = [job for job in rows if job.get('name') == 'trusted-fallback']
    official.require(total == len(rows) and len(watchdog) == 1, INVALID)
    job, = watchdog
    official.require(job.get('run_id') == plan['watch_run_id'] and job.get('head_sha') == plan['head']
                     and job.get('run_attempt') == 1 and type(job.get('steps')) is list, INVALID)
    names = ('Check for a verified gap in the official capture schedule',
             'Preserve one capture recovery claim per JST day')
    steps = [step for step in job['steps'] if type(step) is dict and step.get('name') in names]
    official.require([step['name'] for step in steps] == list(names)
                     and all(step.get('status') == 'completed' and step.get('conclusion') == 'success'
                             for step in steps), INVALID)
    prepared = official.utc(plan['prepared_at'], now, INVALID).replace(microsecond=0)
    uploaded = official.utc(artifact.get('created_at'), now, INVALID)
    prepare_start, prepare_end, claim_start, claim_end = (
        official.utc(step.get(key), now, INVALID) for step in steps for key in ('started_at', 'completed_at'))
    official.require(prepare_start <= prepared <= prepare_end <= claim_start <= uploaded <= claim_end <= now,
                     INVALID)


def read_claim(gh, artifact_id, head, day, now):
    matches = _claims(gh, day)
    official.require(len(matches) == 1, INVALID)
    (artifact, run), = matches
    size = artifact.get('size_in_bytes')
    official.require(artifact['id'] == artifact_id and run['head_sha'] == head
                     and type(size) is int and 0 < size <= 4096
                     and type(artifact.get('digest')) is str and
                     re.fullmatch(r'sha256:[0-9a-f]{64}', artifact['digest']) is not None, INVALID)
    raw = official.api(gh, f'{official.REPO_API}/actions/artifacts/{artifact_id}/zip')
    official.require(len(raw) == size and artifact['digest'] == 'sha256:' + sha256(raw).hexdigest(), INVALID)
    with ZipFile(BytesIO(raw)) as packet:
        members = packet.infolist()
        official.require(len(members) == 1 and members[0].filename == CLAIM_FILE and members[0].file_size <= 4096,
                         INVALID)
        plan = official.decode(packet.read(members[0]), 4096, INVALID)
    official.require(plan.get('schema') == SCHEMA and plan.get('day') == day and plan.get('head') == head
                     and plan.get('watch_run_id') == run['id']
                     and official.positive_id(plan.get('previous_capture_run_id'))
                     and official.sha(plan.get('archive_commit')), INVALID)
    _verify_claim_job(gh, artifact, plan, now)
    return plan


def dispatch(gh, head, day, artifact_id):
    reason = 'HOLD_CAPTURE_RECOVERY_DISPATCH_UNCONFIRMED'
    try:
        response = gh(('api', '--hostname', 'github.com', '-H', 'X-GitHub-Api-Version: 2022-11-28',
                       '--method', 'POST', official.WORKFLOW_API + '/dispatches',
                       '-f', 'ref=main', '-F', 'return_run_details=true', '-f', 'inputs[mode]=official-capture-only',
                       '-f', f'inputs[official_capture_head]={head}', '-f', f'inputs[official_capture_day]={day}',
                       '-f', f'inputs[official_capture_recovery_claim]={artifact_id}'))
        run_id = official.decode(response, 4096, reason).get('workflow_run_id')
        official.require(official.positive_id(run_id), reason)
    except (OSError, ValueError, SubprocessError):
        raise official.Hold(reason) from None
    return run_id


def verify_destination(gh, plan, current, now):
    run = official.metadata(gh, f'{official.REPO_API}/actions/runs/{current}/attempts/1')
    official.validate_run(run, official.active_workflow(gh))
    actor = run.get('actor')
    official.require(run['id'] == current and run['run_attempt'] == 1 and run['head_sha'] == plan['head']
                     and run['event'] == 'workflow_dispatch' and run['status'] == 'in_progress'
                     and isinstance(actor, dict) and all(actor.get(key) == value for key, value in BOT.items())
                     and official.utc(plan['prepared_at'], now, INVALID) <=
                     official.utc(run.get('created_at'), now, INVALID) <= now, RUNTIME)
    _recheck(gh, plan, now, current=current)


def _now():
    return datetime.now(timezone.utc)


def _entry(args, env, gh):
    target = args.verify_claim is not None
    expected = dict(GITHUB_ACTIONS='true', RUNNER_ENVIRONMENT='github-hosted', GITHUB_SERVER_URL='https://github.com',
                    GITHUB_REPOSITORY=official.REPO, GITHUB_REPOSITORY_ID=str(official.REPO_ID),
                    GITHUB_REF='refs/heads/main', GITHUB_REF_PROTECTED='true', GITHUB_RUN_ATTEMPT='1',
                    GITHUB_WORKFLOW_REF=f'{official.REPO}/{official.WORKFLOW_PATH}@refs/heads/main'
                    if target else official.HOSTED_WORKFLOW_REF,
                    GITHUB_JOB=official.CAPTURE_JOB if target else 'trusted-fallback')
    head, run_id = env.get('GITHUB_SHA'), env.get('GITHUB_RUN_ID', '')
    events = ('workflow_dispatch',) if target else ('schedule', 'workflow_run')
    official.require(all(env.get(key) == value for key, value in expected.items()) and env.get('GH_TOKEN')
                     and env.get('GITHUB_EVENT_NAME') in events and official.sha(head)
                     and re.fullmatch(r'[1-9][0-9]{0,17}', run_id), RUNTIME)
    now = _now()
    if args.prepare:
        payload = official.decode(Path(env['GITHUB_EVENT_PATH']).read_bytes(), 262144, RUNTIME)
        check_trigger(gh, payload, env['GITHUB_EVENT_NAME'], now)
        plan = prepare(gh, head, int(run_id), now)
        args.prepare.write_text(json.dumps(plan, sort_keys=True) + '\n', encoding='utf-8')
        with Path(env['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
            print(f"day={plan['day']}", file=output)
        return dict(state=READY, **plan)
    day, artifact_id = _day(now), args.verify_claim if target else args.dispatch_claim
    official.require(official.positive_id(artifact_id), INVALID)
    plan = read_claim(gh, artifact_id, head, day, now)
    if target:
        official.require(env.get('GITHUB_ACTOR') == BOT['login'] and env.get('GITHUB_ACTOR_ID') == str(BOT['id'])
                         and env.get('OFFICIAL_CAPTURE_DAY') == day, RUNTIME)
        verify_destination(gh, plan, int(run_id), _now())
        return dict(state='CAPTURE_RECOVERY_ADMITTED', prior_run=plan['previous_capture_run_id'], claim=artifact_id)
    official.require(plan['watch_run_id'] == int(run_id), INVALID)
    _recheck(gh, plan, _now())
    started = dispatch(gh, head, day, artifact_id)
    return dict(state='CAPTURE_RECOVERY_DISPATCHED', capture_run=started, claim=artifact_id)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    phase = parser.add_mutually_exclusive_group(required=True)
    phase.add_argument('--prepare', type=Path)
    phase.add_argument('--dispatch-claim', type=int)
    phase.add_argument('--verify-claim', type=int)
    args = parser.parse_args(argv)
    try:
        report = _entry(args, os.environ, official.call_gh)
    except (BadZipFile, KeyError, OSError, SubprocessError, TypeError, ValueError) as error:
        report = {'state': str(error) if type(error) is official.Hold else INVALID}
    print(json.dumps(report, sort_keys=True))
    return int(args.verify_claim is not None and report['state'] != 'CAPTURE_RECOVERY_ADMITTED')


if __name__ == '__main__':
    raise SystemExit(main())
