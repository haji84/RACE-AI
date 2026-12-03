"""Wake the protected official observer for an authenticated previous-day gap."""

from argparse import ArgumentParser
from datetime import datetime, timedelta, timezone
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
OBSERVER_RUNS = f'{site.API}/actions/workflows/{site.OBSERVER}/runs'
RUNTIME = {key: value for key, value in site.RUNTIME.items() if key != 'GITHUB_EVENT_NAME'}


def _night_start(now):
    local = now.astimezone(github.JST)
    return local.replace(hour=0, minute=0, second=0, microsecond=0) if local.hour < 8 else None


def _trigger(gh, payload, event_name, checkout, now):
    if event_name == 'schedule':
        github.require(payload.get('schedule') == SCHEDULE, BAD_TRIGGER)
        return now

    event = payload.get('workflow_run')
    github.require(event_name == 'workflow_run' and payload.get('action') == 'completed'
                   and site._repo_run(event, github.WORKFLOW_PATH) and site._completed(event)
                   and event.get('event') in github.TRUSTED_EVENTS and event.get('run_attempt') == 1, BAD_TRIGGER)
    root = f"{site.API}/actions/runs/{event['id']}/attempts/1"
    wire = github.metadata(gh, root)
    identity = ('id', 'workflow_id', 'head_sha', 'head_branch', 'event', 'path',
                'run_attempt', 'status', 'conclusion', 'created_at')
    github.require(site._repo_run(wire, github.WORKFLOW_PATH)
                   and all(wire.get(key) == event.get(key) for key in identity), BAD_TRIGGER)
    github.validate_run(wire, github.active_workflow(gh))
    created, completed = (github.utc(wire.get(key), now, BAD_TRIGGER) for key in ('created_at', 'updated_at'))
    github.require(created < completed <= now and now - completed <= site.LOOKBACK, BAD_TRIGGER)
    if wire['head_sha'] != checkout:
        lineage = github.metadata(gh, f"{site.API}/compare/{wire['head_sha']}...{checkout}?per_page=1")
        github.require(lineage.get('status') == 'ahead'
                       and lineage.get('merge_base_commit', {}).get('sha') == wire['head_sha'], BAD_TRIGGER)
    capture = github.capture_times(gh, wire, now, created, completed)
    github.require(capture is not None and timedelta(0) <= now - capture[1] <= site.LOOKBACK, BAD_TRIGGER)
    return capture[1]


def _already_dispatched(gh, midnight, now):
    since = midnight.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    params = urlencode(dict(branch='main', event='workflow_dispatch', per_page=100, created='>=' + since))
    runs, total = github.listing(github.metadata(gh, OBSERVER_RUNS + '?' + params), 'workflow_runs', 100, INVALID)
    github.require(len(runs) == total, INVALID)
    for run in runs:
        github.require(site._repo_run(run, '.github/workflows/' + site.OBSERVER)
                       and run.get('event') == 'workflow_dispatch'
                       and github.utc(run.get('created_at'), now, INVALID) >= midnight, INVALID)
    return any(site._observer(run) for run in runs)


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
    triggered = _trigger(gh, payload, event_name, checkout, now)
    context = dict(day_jst=day)
    if event_name == 'workflow_run':
        context['capture_run_id'] = payload['workflow_run']['id']
    if _already_dispatched(gh, midnight, now):
        return dict(context, state=ALREADY_DISPATCHED)

    pin = site.records.fetch_partial_head(repo, with_ancestry=True)
    if not _verified_gap(repo, pin, day, today, now, run_id):
        return dict(context, state='OVERNIGHT_RESULT_RECOVERY_NO_ELIGIBLE_SLOTS')

    if dispatch:
        now = clock()
        github.require(_night_start(now) == midnight, WINDOW_CHANGED)
    site._dispatch_guard(gh, checkout, today, triggered, now)
    if not dispatch:
        return dict(context, state='OVERNIGHT_RESULT_RECOVERY_READY')
    if _already_dispatched(gh, midnight, now):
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
        if not _verified_gap(repo, current, day, today, now, run_id):
            return dict(context, state='OVERNIGHT_RESULT_RECOVERY_NO_ELIGIBLE_SLOTS')
        site._dispatch_guard(gh, checkout, today, triggered, clock())
        if _already_dispatched(gh, midnight, clock()):
            return dict(context, state=ALREADY_DISPATCHED)
        github.require(github.main_head(gh) == checkout, 'HOLD_OVERNIGHT_RESULT_RECOVERY_MAIN_CHANGED')
        if site.records.fetch_partial_head(repo, with_ancestry=True) != current:
            return dict(context, state=ARCHIVE_CHANGED)
    final = clock()
    github.require(_night_start(final) == midnight and timedelta(0) <= final - triggered <= site.LOOKBACK,
                   WINDOW_CHANGED)
    return dict(context, state='OVERNIGHT_RESULT_RECOVERY_DISPATCHED', observer_run_id=_dispatch(gh))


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
