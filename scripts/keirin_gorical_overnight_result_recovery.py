"""Wake the protected official observer for an authenticated previous-day gap."""

from argparse import ArgumentParser
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from subprocess import SubprocessError
from urllib.parse import urlencode

from scripts import keirin_gorical_site_result_recovery as site
from scripts import keirin_official_sp_watchdog as github


SCHEDULE = '1-56/5 * * * *'
INVALID = 'HOLD_OVERNIGHT_RESULT_RECOVERY_EVIDENCE'
BAD_TRIGGER = 'HOLD_OVERNIGHT_RESULT_RECOVERY_TRIGGER'
WINDOW_CHANGED = 'HOLD_OVERNIGHT_RESULT_RECOVERY_WINDOW_CHANGED'
ARCHIVE_CHANGED = 'HOLD_OVERNIGHT_RESULT_RECOVERY_ARCHIVE_CHANGED'
ALREADY_DISPATCHED = 'OVERNIGHT_RESULT_RECOVERY_ALREADY_DISPATCHED'
DISPATCHED = 'OVERNIGHT_RESULT_RECOVERY_DISPATCHED'
RETRY_EVIDENCE = 'HOLD_OVERNIGHT_RESULT_RECOVERY_RETRY_EVIDENCE'
MIDNIGHT_EVIDENCE = 'HOLD_OVERNIGHT_RESULT_RECOVERY_MIDNIGHT_EVIDENCE'
OBSERVER_PATH = '.github/workflows/' + site.OBSERVER
OBSERVER_WORKFLOW_ID = 425209992
OBSERVER_RUNS = f'{site.API}/actions/workflows/{site.OBSERVER}/runs'
WATCHDOG_PATH = '.github/workflows/keirin-pr71-watchdog.yml'
WATCHDOG_RUNS = f'{site.API}/actions/workflows/keirin-pr71-watchdog.yml/runs'
PDCA_PATH = '.github/workflows/keirin-pr71-owner-autonomous.yml'
PDCA_WORKFLOW_ID = 412273895
PDCA_ACTOR = (173585154, 'haji84', 'User')
PDCA_JOB = 'github-hosted-pr71-cycle'
PDCA_STEP = 'Restore Git AES state, run existing four models, encrypt only verified changes'
RETRY_HOLDS = frozenset({
    ('RESULT_ARCHIVE_FETCH', 'ENCRYPTED_ARCHIVE_FETCH_TIMEOUT'),
    # Older observers reported a single pre-source stage. Their immutable
    # receipt and the missing lease are both checked before retrying.
    ('RESULT_GATE_OR_SOURCE', 'CONTINUATION_OR_SAVED_ARCHIVE_UNAVAILABLE'),
    ('RESULT_SOURCE_LEASE', 'HOLD_OFFICIAL_CONTINUATION_PUSH_NOT_ACKNOWLEDGED'),
    ('RESULT_SOURCE_LEASE', 'HOLD_OFFICIAL_CONTINUATION_ANOTHER_SOURCE_LEASE_ACTIVE'),
})
RUNTIME = {key: value for key, value in site.RUNTIME.items() if key != 'GITHUB_EVENT_NAME'}


@dataclass(frozen=True)
class _MidnightObserver:
    run_id: int
    head_sha: str
    completed: datetime
    started: datetime
    failed_at: datetime
    blocked_at: datetime
    provider_requests: int


def _night_start(now):
    local = now.astimezone(github.JST)
    return local.replace(hour=0, minute=0, second=0, microsecond=0) if local.hour < 8 else None


def _native_pdca_schedule(run):
    actor = run.get('actor')
    return (run.get('path') == PDCA_PATH and run.get('workflow_id') == PDCA_WORKFLOW_ID
            and run.get('event') == 'schedule' and type(actor) is dict
            and (actor.get('id'), actor.get('login'), actor.get('type')) == PDCA_ACTOR)


def _actor(run):
    actor = run.get('actor')
    return tuple(actor.get(key) for key in ('id', 'login', 'type')) if type(actor) is dict else ()


def _native_midnight_observer(run):
    return (run.get('workflow_id') == OBSERVER_WORKFLOW_ID and site._observer(run)
            and run.get('status') == 'completed' and run.get('conclusion') == 'failure'
            and (run.get('event') == 'schedule' or _actor(run) in (PDCA_ACTOR, (41898282, 'github-actions[bot]', 'Bot'))))


def _trigger(gh, payload, event_name, checkout, now):
    if event_name == 'schedule':
        github.require(payload.get('schedule') == SCHEDULE, BAD_TRIGGER)
        return now

    event = payload.get('workflow_run')
    github.require(event_name == 'workflow_run' and payload.get('action') == 'completed' and type(event) is dict,
                   BAD_TRIGGER)
    path = event.get('path')
    pdca = path == PDCA_PATH
    observer = path == OBSERVER_PATH
    github.require(path in (github.WORKFLOW_PATH, PDCA_PATH, OBSERVER_PATH) and site._repo_run(event, path)
                   and event.get('run_attempt') == 1, BAD_TRIGGER)
    if observer:
        github.require(_native_midnight_observer(event), BAD_TRIGGER)
    else:
        github.require(site._completed(event) and (_native_pdca_schedule(event) if pdca else
                                                   event.get('event') in github.TRUSTED_EVENTS), BAD_TRIGGER)
    root = f"{site.API}/actions/runs/{event['id']}/attempts/1"
    wire = github.metadata(gh, root)
    identity = ('id', 'workflow_id', 'head_sha', 'head_branch', 'event', 'path',
                'run_attempt', 'status', 'conclusion', 'created_at')
    github.require(site._repo_run(wire, path)
                   and all(wire.get(key) == event.get(key) for key in identity), BAD_TRIGGER)
    if pdca:
        github.require(_native_pdca_schedule(wire), BAD_TRIGGER)
    elif observer:
        github.require(_native_midnight_observer(wire) and _actor(wire) == _actor(event), BAD_TRIGGER)
    else:
        github.validate_run(wire, github.active_workflow(gh))
    created, completed = (github.utc(wire.get(key), now, BAD_TRIGGER) for key in ('created_at', 'updated_at'))
    github.require(created < completed <= now and now - completed <= site.LOOKBACK, BAD_TRIGGER)
    if wire['head_sha'] != checkout:
        lineage = github.metadata(gh, f"{site.API}/compare/{wire['head_sha']}...{checkout}?per_page=1")
        github.require(lineage.get('status') == 'ahead'
                       and lineage.get('merge_base_commit', {}).get('sha') == wire['head_sha'], BAD_TRIGGER)
    if observer:
        midnight = _night_start(now)
        github.require(midnight is not None and midnight <= completed
                       and created.astimezone(github.JST).date() == midnight.date() - timedelta(days=1), BAD_TRIGGER)
        return _midnight_observer_receipt(gh, wire, now, midnight, completed)
    if pdca:
        # Accept only the platform's completion clock. Predictions and PDCA outputs are irrelevant.
        job, bounds = _completed_job(gh, wire, PDCA_JOB, 'success', now, reason=BAD_TRIGGER)
        _, finished = _step_window(job, PDCA_STEP, 'success', now, bounds, reason=BAD_TRIGGER)
        midnight = _night_start(now)
        github.require(midnight is not None and midnight <= finished <= now and now - finished <= site.LOOKBACK,
                       BAD_TRIGGER)
        return finished
    capture = github.capture_times(gh, wire, now, created, completed)
    github.require(capture is not None and timedelta(0) <= now - capture[1] <= site.LOOKBACK, BAD_TRIGGER)
    return capture[1]


def _observer_dispatches(gh, midnight, now):
    since = midnight.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    params = urlencode(dict(branch='main', event='workflow_dispatch', per_page=100, created='>=' + since))
    runs, total = github.listing(github.metadata(gh, OBSERVER_RUNS + '?' + params), 'workflow_runs', 100, INVALID)
    github.require(len(runs) == total, INVALID)
    for run in runs:
        github.require(site._repo_run(run, OBSERVER_PATH)
                       and run.get('event') == 'workflow_dispatch'
                       and github.utc(run.get('created_at'), now, INVALID) >= midnight, INVALID)
    return tuple(run for run in runs if site._observer(run))


def _completed_job(gh, run, name, conclusion, now, *, reason=RETRY_EVIDENCE):
    endpoint = f"{site.API}/actions/runs/{run['id']}/attempts/1/jobs?per_page=100"
    jobs, total = github.listing(github.metadata(gh, endpoint), 'jobs', 100, reason)
    selected = [job for job in jobs if job.get('name') == name]
    github.require(total == len(jobs) and len(selected) == 1, reason)
    job = selected[0]
    github.require(github.positive_id(job.get('id')) and job.get('run_id') == run['id']
                   and type(job.get('run_attempt')) is int and job['run_attempt'] == 1 and job.get('head_sha') == run['head_sha']
                   and job.get('status') == 'completed' and job.get('conclusion') == conclusion, reason)
    created, updated = (github.utc(run.get(key), now, reason) for key in ('created_at', 'updated_at'))
    return job, github.job_window(job, now, created, updated)


def _step_window(job, name, conclusion, now, bounds, *, reason=RETRY_EVIDENCE):
    steps = job.get('steps')
    github.require(type(steps) is list and all(type(step) is dict for step in steps), reason)
    selected = [step for step in steps if step.get('name') == name]
    github.require(len(selected) == 1 and selected[0].get('status') == 'completed'
                   and selected[0].get('conclusion') == conclusion, reason)
    return github.job_window(selected[0], now, *bounds)


def _dispatch_receipt_matches(raw, observer_id, day, created, started, finished):
    github.require(type(raw) is bytes and len(raw) <= 2_000_000, RETRY_EVIDENCE)
    matches = []
    for line in raw.splitlines():
        if DISPATCHED.encode() not in line:
            continue
        stamp, _, body = line.partition(b' ')
        if not body.startswith(b'{'):
            continue
        row = github.decode(body, 4096, RETRY_EVIDENCE)
        if row.get('observer_run_id') != observer_id or row.get('state') != DISPATCHED:
            continue
        if (type(row['observer_run_id']) is not int or row.get('day_jst') != day
                or 'retry_of_observer_run_id' in row):
            return False
        at = site.timestamp(stamp.decode('ascii'))
        if not (started <= at < finished + timedelta(seconds=1) and at.replace(microsecond=0) == created):
            return False
        matches.append(at)
    return len(matches) == 1


def _overnight_launch_proven(gh, observer, day, now):
    created = github.utc(observer.get('created_at'), now, RETRY_EVIDENCE)
    from_time = (created - site.LOOKBACK).strftime('%Y-%m-%dT%H:%M:%SZ')
    to_time = created.strftime('%Y-%m-%dT%H:%M:%SZ')
    query = urlencode(dict(branch='main', per_page=100, created=f'{from_time}..{to_time}'))
    runs, total = github.listing(github.metadata(gh, WATCHDOG_RUNS + '?' + query),
                                 'workflow_runs', 100, RETRY_EVIDENCE)
    github.require(len(runs) == total and all(site._repo_run(run, WATCHDOG_PATH) for run in runs),
                   RETRY_EVIDENCE)
    candidates = [run for run in runs
                  if site._completed(run) and run.get('event') in ('schedule', 'workflow_run')
                  and run['run_attempt'] == 1 and run['head_sha'] == observer['head_sha']
                  and github.utc(run['created_at'], now, RETRY_EVIDENCE) <= created
                  <= github.utc(run['updated_at'], now, RETRY_EVIDENCE)]
    if len(candidates) != 1:
        return False
    job, bounds = _completed_job(gh, candidates[0], 'trusted-fallback', 'success', now)
    started, finished = _step_window(job, 'Recover previous-day GORICAL official result gaps',
                                     'success', now, bounds)
    if not started <= created <= finished:
        return False
    endpoint = f"{site.API}/actions/jobs/{job['id']}/logs"
    raw = gh(('api', '--hostname', 'github.com', '--allow-escape-sequences', endpoint))
    return _dispatch_receipt_matches(raw, observer['id'], day, created, started, finished)


def _observer_receipt(gh, run, now, *, with_bounds=False):
    job, bounds = _completed_job(gh, run, 'observe-results', 'failure', now)
    observation = _step_window(job, 'Observe admitted results and publish each encrypted update',
                               'failure', now, bounds)
    first, last = _step_window(job, 'Retain only bounded safe result observer receipts', 'success', now, bounds)
    github.require(observation[1] <= first, RETRY_EVIDENCE)
    receipt = github.safe_job_report(gh, run, now, 'receipt', 'summary.json', first, last,
                                     artifact_prefix='keirin-result-live')
    return (receipt, observation) if with_bounds else receipt


def _midnight_observer_receipt(gh, run, now, midnight, completed):
    from race_ai.keirin_result_diagnostics import checked_diagnostics

    receipt, (started, failed_at) = _observer_receipt(gh, run, now, with_bounds=True)
    previous = (midnight.date() - timedelta(days=1)).isoformat()
    expected = dict(schema='RACE_AI_KEIRIN_RESULT_WATCH_V1', day_jst=previous, mode='observe',
                    state='HOLD_OFFICIAL_SP_SOURCE_UNAVAILABLE', source_route='OFFICIAL_SP_VERIFIED_CONTINUATION',
                    source_unavailable=True, no_provider_tick=False, provider_denied=False,
                    source_lease_finish_failed=False, stop_check_failed=False)
    requests = receipt.get('provider_requests')
    holds = receipt.get('safe_holds')
    github.require(all(type(receipt.get(key)) is type(value) and receipt[key] == value
                       for key, value in expected.items())
                   and type(requests) is int and 0 < requests <= site.continuation.MAX_REQUESTS
                   and type(holds) is list and 0 < len(holds) <= 32
                   and _midnight_result_hold(holds[-1], 'RESULT_STAGE_VALIDATION_OR_OPERATION_HELD')
                   and all(_midnight_result_hold(hold, 'OFFICIAL_RESULT_NOT_YET_PUBLISHED') for hold in holds[:-1]),
                   MIDNIGHT_EVIDENCE)
    diagnostics = checked_diagnostics(receipt.get('safe_diagnostics'))
    github.require(bool(diagnostics), MIDNIGHT_EVIDENCE)
    blocked = diagnostics[-1]
    blocked_at = github.utc(blocked['observed_at'], now, MIDNIGHT_EVIDENCE)
    github.require(blocked['purpose'] == 'OFFICIAL_FINAL_RESULT' and blocked['stage'] == 'REQUEST'
                   and blocked['reason'] == 'SOURCE_VALIDATION_FAILED' and blocked['http_status'] is None
                   and started < midnight <= blocked_at < failed_at + timedelta(seconds=1) and failed_at <= completed
                   and all(started <= github.utc(row['observed_at'], now, MIDNIGHT_EVIDENCE) < midnight
                           and row['purpose'] in site.continuation.ROUTES and row['stage'] == 'CONTENT_CHECK'
                           and row['reason'] == 'SOURCE_ACCEPTED' and row['http_status'] == 200
                           for row in diagnostics[:-1]), MIDNIGHT_EVIDENCE)
    return _MidnightObserver(run['id'], run['head_sha'], completed, started, failed_at, blocked_at, requests)


def _midnight_result_hold(hold, code):
    return (type(hold) is dict and set(hold) in ({'stage', 'code'}, {'stage', 'code', 'race_id'})
            and hold['stage'] == 'OFFICIAL_FINAL_RESULT' and hold['code'] == code
            and ('race_id' not in hold or (type(hold['race_id']) is str
                                         and re.fullmatch(r'20[0-9]{10}', hold['race_id']) is not None)))


def _midnight_lease(repo, pin, trigger, midnight):
    continuation = site.continuation
    day = (midnight.date() - timedelta(days=1)).isoformat()
    claim_path, finish_path = continuation._paths(day, str(trigger.run_id), 'observe-results')
    entries = {path: continuation._entry(repo, pin, path) for path in (claim_path, finish_path)}
    github.require(all(entry is not None and entry[0] == '100644 blob' and github.sha(entry[1])
                       for entry in entries.values()), MIDNIGHT_EVIDENCE)
    raw_claim = site.archive.read_blob_bytes(repo, pin, claim_path, max_bytes=8192)
    raw_finish = site.archive.read_blob_bytes(repo, pin, finish_path, max_bytes=8192)
    claim = continuation._checked_claim(raw_claim, day, Path(claim_path).name)
    finish = continuation._checked_finish(raw_finish, claim)
    started, expired, closed = (continuation._when(value) for value in
                                (claim['started_at'], claim['expires_at'], finish['finished_at']))
    github.require(claim['source_commit'] == trigger.head_sha and finish['state'] == 'PARTIAL'
                   and finish['requests_consumed'] == trigger.provider_requests < claim['max_source_requests']
                   and finish['purpose_counts'].get('OFFICIAL_FINAL_RESULT', 0) > 0
                   and trigger.started <= started < expired == midnight <= trigger.blocked_at <= closed
                   < trigger.failed_at + timedelta(seconds=1), MIDNIGHT_EVIDENCE)
    claim_commit = finish['claim_commit']
    continuation._readback(repo, pin, claim_commit, {claim_path: raw_claim, finish_path: raw_finish})
    github.require(continuation._entry(repo, claim_commit, claim_path) == entries[claim_path], MIDNIGHT_EVIDENCE)
    return sha256(raw_claim).hexdigest(), sha256(raw_finish).hexdigest()


def _retryable_observer(gh, run, day, today, now):
    actor = run.get('actor')
    if (run.get('run_attempt') != 1 or run.get('status') != 'completed' or run.get('conclusion') != 'failure'
            or type(actor) is not dict or (actor.get('id'), actor.get('login'), actor.get('type'))
            != (41898282, 'github-actions[bot]', 'Bot')):
        return False
    if not _overnight_launch_proven(gh, run, day, now):
        return False
    receipt = _observer_receipt(gh, run, now)
    expected = dict(schema='RACE_AI_KEIRIN_RESULT_WATCH_V1', day_jst=today, mode='observe',
                    state='HOLD_OFFICIAL_SP_RESULT_GATE_OR_SOURCE_FAILED',
                    source_route='OFFICIAL_SP_VERIFIED_CONTINUATION', no_provider_tick=True,
                    provider_denied=False, source_lease_finish_failed=False, stop_check_failed=False,
                    source_unavailable=True, safe_diagnostics=[])
    counts = ('provider_requests', 'published_races', 'published_snapshots', 'publication_acks',
              'result_ready_notices_sent', 'result_ready_notices_held')
    holds = receipt.get('safe_holds')
    return ('requested_slot_count' not in receipt
            and all(type(receipt.get(key)) is type(value) and receipt[key] == value
                    for key, value in expected.items())
            and all(type(receipt.get(key)) is int and receipt[key] == 0 for key in counts)
            and type(holds) is list and len(holds) == 1 and type(holds[0]) is dict
            and set(holds[0]) == {'stage', 'code'} and all(type(value) is str for value in holds[0].values())
            and (holds[0]['stage'], holds[0]['code']) in RETRY_HOLDS)


def _previous_observer_unused(repo, pin, today, retry_id):
    paths = site.continuation._paths(today, str(retry_id), 'observe-results')
    return all(site.continuation._entry(repo, pin, path) is None for path in paths)


def _witness(repo, pin, day, now):
    official = site.records.RecordStore(repo, day, index_commit=pin)
    frozen = site.frozen_slots(repo, pin, day)
    candidates = {}
    for race, meta in sorted(official.index['originals'].items()):
        slot = site._slot(day, race)
        if slot not in frozen or official.index['results'].get(race):
            continue
        cutoff = site.timestamp(meta['cutoff_at'])
        observed = site.timestamp(meta['observed_at'])
        if cutoff.astimezone(github.JST).date().isoformat() == day and observed <= cutoff - site.T15 and cutoff < now:
            candidates[slot] = (race, meta)
            if len(candidates) == site.MAX_WITNESSES:
                break
    if not candidates:
        return False
    client = site.GitHubEvidenceClient(token=os.environ.get('GH_TOKEN', ''))
    producers = {}
    for row, _, _ in site.verify_day_records(repo, pin, day, slots=candidates):
        race, meta = candidates[row['slot_sha256']]
        if site._official_check(repo, pin, official, race, meta, {row['slot_sha256']: row}, client, producers):
            return True
    return False


def _lease_preflight(repo, pin, today, now, run_id):
    continuation = site.continuation
    continuation.legacy._fixed_marker(repo, pin, sole=True)
    continuation._reconciliation_proof(repo, pin, now)
    claim, _ = continuation._paths(today, run_id, 'observe-results')
    continuation._check_run_namespace(repo, pin, today, now, claim, expected_job='observe-results')


def _verified_gap(repo, pin, day, today, now, run_id):
    if not _witness(repo, pin, day, now):
        return False
    _lease_preflight(repo, pin, today, now, run_id)
    return True


def _dispatch(gh):
    endpoint = f'{site.API}/actions/workflows/{site.OBSERVER}/dispatches'
    response = gh(('api', '--hostname', 'github.com', '-H', 'X-GitHub-Api-Version: 2022-11-28',
                   '--method', 'POST', endpoint, '-f', 'ref=main', '-F', 'return_run_details=true',
                   '-f', 'inputs[mode]=observe'))
    reason = 'HOLD_OVERNIGHT_RESULT_RECOVERY_DISPATCH_UNCONFIRMED'
    run = github.decode(response, 4096, reason).get('workflow_run_id')
    github.require(github.positive_id(run), reason)
    return run


def run_recovery(repo, gh, payload, event_name, checkout, run_id, *, clock, dispatch=False):
    now = clock()
    midnight = _night_start(now)
    if midnight is None:
        return {'state': 'OVERNIGHT_RESULT_RECOVERY_OUTSIDE_WINDOW'}
    today = midnight.date().isoformat()
    day = (midnight.date() - timedelta(days=1)).isoformat()
    trigger = _trigger(gh, payload, event_name, checkout, now)
    midnight_observer = trigger if isinstance(trigger, _MidnightObserver) else None
    triggered = midnight_observer.completed if midnight_observer is not None else trigger
    context = dict(day_jst=day)
    if event_name == 'workflow_run':
        event = payload['workflow_run']
        key = ('midnight_observer_run_id' if midnight_observer is not None else
               'pdca_clock_run_id' if event.get('path') == PDCA_PATH else 'capture_run_id')
        context[key] = event['id']
    dispatches = _observer_dispatches(gh, midnight, now)
    retry_id = None
    if dispatches:
        if len(dispatches) != 1 or not _retryable_observer(gh, dispatches[0], day, today, now):
            return dict(context, state=ALREADY_DISPATCHED)
        retry_id = dispatches[0]['id']
        context['retry_of_observer_run_id'] = retry_id

    pin = site.records.fetch_partial_head(repo, with_ancestry=True)
    midnight_proof = _midnight_lease(repo, pin, midnight_observer, midnight) if midnight_observer is not None else None
    if retry_id is not None and not _previous_observer_unused(repo, pin, today, retry_id):
        return dict(context, state=ALREADY_DISPATCHED)
    if not _verified_gap(repo, pin, day, today, now, run_id):
        return dict(context, state='OVERNIGHT_RESULT_RECOVERY_NO_ELIGIBLE_SLOTS')

    if dispatch:
        now = clock()
        github.require(_night_start(now) == midnight, WINDOW_CHANGED)
    site._dispatch_guard(gh, checkout, today, triggered, now)
    if not dispatch:
        return dict(context, state='OVERNIGHT_RESULT_RECOVERY_READY')
    if _observer_dispatches(gh, midnight, now) != dispatches:
        return dict(context, state=ALREADY_DISPATCHED)
    github.require(github.main_head(gh) == checkout, 'HOLD_OVERNIGHT_RESULT_RECOVERY_MAIN_CHANGED')
    current = site.records.fetch_partial_head(repo, with_ancestry=True)
    if current != pin:
        status, _ = site.archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, current,
                                      okay=True)
        if status != 0:
            return dict(context, state=ARCHIVE_CHANGED)
        now = clock()
        github.require(_night_start(now) == midnight and timedelta(0) <= now - triggered <= site.LOOKBACK,
                       WINDOW_CHANGED)
        if midnight_observer is not None:
            github.require(_midnight_lease(repo, current, midnight_observer, midnight) == midnight_proof,
                           ARCHIVE_CHANGED)
        if retry_id is not None and not _previous_observer_unused(repo, current, today, retry_id):
            return dict(context, state=ALREADY_DISPATCHED)
        if not _verified_gap(repo, current, day, today, now, run_id):
            return dict(context, state='OVERNIGHT_RESULT_RECOVERY_NO_ELIGIBLE_SLOTS')
        site._dispatch_guard(gh, checkout, today, triggered, clock())
        if _observer_dispatches(gh, midnight, clock()) != dispatches:
            return dict(context, state=ALREADY_DISPATCHED)
        github.require(github.main_head(gh) == checkout, 'HOLD_OVERNIGHT_RESULT_RECOVERY_MAIN_CHANGED')
        if site.records.fetch_partial_head(repo, with_ancestry=True) != current:
            return dict(context, state=ARCHIVE_CHANGED)
    final = clock()
    github.require(_night_start(final) == midnight and timedelta(0) <= final - triggered <= site.LOOKBACK,
                   WINDOW_CHANGED)
    return dict(context, state=DISPATCHED, observer_run_id=_dispatch(gh))


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--dispatch', action='store_true')
    args = parser.parse_args(argv)
    try:
        env = os.environ
        checkout, run_id = env.get('GITHUB_SHA'), env.get('GITHUB_RUN_ID', '')
        runtime = 'HOLD_OVERNIGHT_RESULT_RECOVERY_RUNTIME'
        github.require(all(env.get(key) == value for key, value in RUNTIME.items())
                       and env.get('GH_TOKEN') and github.sha(checkout) and site.archive.RUN.fullmatch(run_id), runtime)
        repo = site.archive._remote(args.repo, synthetic_local=False)
        github.require(site.archive._cmd(repo, '--no-replace-objects', 'rev-parse', 'HEAD')[1] == checkout, runtime)
        with Path(env['GITHUB_EVENT_PATH']).open('rb') as stream:
            payload = github.decode(stream.read(262145), 262144, INVALID)
        report = run_recovery(repo, github.call_gh, payload, env['GITHUB_EVENT_NAME'], checkout, run_id,
                              clock=lambda: datetime.now(timezone.utc), dispatch=args.dispatch)
    except (OSError, ValueError, KeyError, TypeError, SubprocessError) as error:
        state = str(error) if type(error) is github.Hold and re.fullmatch(r'HOLD_[A-Z0-9_]+', str(error)) else INVALID
        report = {'state': state}
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
