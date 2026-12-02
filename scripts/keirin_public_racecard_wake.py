"""Request the existing protected public forecast job after official publication."""
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from scripts import keirin_official_sp_watchdog as official


PUBLIC_WORKFLOW = f'{official.REPO_API}/actions/workflows/keirin-public-site-results.yml'
RUN_TITLE = 'KEIRIN public racecards '
UNVERIFIED = 'HOLD_PUBLIC_RACECARD_OFFICIAL_WAKE_UNVERIFIED'
WATCH_REF = 'haji84/RACE-AI/.github/workflows/keirin-pr71-watchdog.yml@refs/heads/main'


def request_key(day, race_ids):
    digest = sha256('\n'.join(sorted(race_ids)).encode()).hexdigest()
    return f'{day}-{digest}'


def dispatch_needed(runs, request, now):
    if any(run.get('status') != 'completed' for run in runs):
        return False
    attempted = [run for run in runs if run.get('display_title') == RUN_TITLE + request]
    if not attempted:
        return True
    return len(attempted) == 1 and now - official.utc(attempted[0].get('updated_at'), now) >= timedelta(minutes=15)


def verify_publication(gh, payload, now):
    trigger = payload.get('workflow_run')
    official.require(payload.get('action') == 'completed' and type(trigger) is dict
                     and official.positive_id(trigger.get('id')), UNVERIFIED)
    path = f"{official.REPO_API}/actions/runs/{trigger['id']}"
    workflow_id = official.active_workflow(gh)
    run = official.metadata(gh, path)
    official.validate_run(run, workflow_id)
    keys = ('id', 'head_sha', 'run_attempt', 'event', 'path', 'conclusion')
    official.require(all(run.get(key) == trigger.get(key) for key in keys) and run['run_attempt'] == 1
                     and run['event'] in ('schedule', 'workflow_dispatch') and run.get('status') == 'completed'
                     and run.get('conclusion') == 'success', UNVERIFIED)
    day = now.astimezone(official.JST).date().isoformat()
    created, updated = (official.utc(run.get(key), now, UNVERIFIED) for key in ('created_at', 'updated_at'))
    official.require(updated.astimezone(official.JST).date().isoformat() == day, UNVERIFIED)
    jobs, total = official.listing(official.metadata(gh, path + '/attempts/1/jobs?per_page=100'), 'jobs', 100, UNVERIFIED)
    required = {official.CAPTURE_JOB, official.PUBLISH_JOB}
    selected = [job for job in jobs if job.get('name') in required]
    official.require(total == len(jobs) and len(selected) == 2 and {job['name'] for job in selected} == required
                     and all(job.get('run_id') == run['id'] and job.get('head_sha') == run['head_sha']
                             and job.get('run_attempt') == 1 and job.get('status') == 'completed'
                             and job.get('conclusion') == 'success' for job in selected), UNVERIFIED)
    windows = {job['name']: official.job_window(job, now, created, updated) for job in selected}
    started, finished = windows[official.PUBLISH_JOB]
    official.require(windows[official.CAPTURE_JOB][1] <= started, UNVERIFIED)
    proof = official.safe_job_report(gh, run, now, 'display', 'summary.json', started, finished)
    official.require(proof.get('day_jst') == day and proof.get('state') in
                     ('KEIRIN_NOTE_ENCRYPTED_GIT_READBACK_VERIFIED', 'EXISTING_NATIONWIDE_DISPLAY_REUSED')
                     and type(proof.get('provider_requests')) is int and proof['provider_requests'] == 0
                     and type(proof.get('source_requests')) is int and proof['source_requests'] == 0, UNVERIFIED)
    return day


def dispatch(gh, store, payload, *, checkout, clock):
    from scripts.keirin_publish_daily_racecards import ResultsGit, forecasts_for, pending_contests, previous_rows, source_state
    from scripts.keirin_publish_racecard_forecasts import checked

    now = clock()
    day = verify_publication(gh, payload, now)
    _, registry, prior = forecasts_for(store, day)
    if registry is None:
        return dict(day=day, state='WAIT_PUBLIC_RACECARD_REGISTRY')
    registered = {row['race_id']: row for row in registry['races']}
    _, seen = previous_rows(prior, day, registered, checked)
    if registered.keys() == seen.keys() and not pending_contests(store, day, registered, seen, now):
        return dict(day=day, state='PUBLIC_RACECARDS_CURRENT', registered=len(registered))

    request = request_key(day, registered)
    start = datetime.combine(now.astimezone(official.JST).date(), time.min, official.JST)
    params = urlencode(dict(branch='main', created='>=' + start.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                            per_page=100))
    runs, total = official.listing(official.metadata(gh, f'{PUBLIC_WORKFLOW}/runs?{params}'),
                                   'workflow_runs', 100, UNVERIFIED)
    official.require(total == len(runs), UNVERIFIED)
    if not dispatch_needed(runs, request, now):
        return dict(day=day, state='HOLD_PUBLIC_RACECARD_RUN_EXISTS', registered=len(registered))
    with TemporaryDirectory(prefix='keirin-public-racecard-wake-') as temporary:
        _, paused, _ = source_state(ResultsGit(store.repo), Path(temporary), clock(), day)
    if paused:
        return dict(day=day, state='HOLD_PUBLIC_RACECARD_PROVIDER_PAUSED', registered=len(registered))
    official.require(official.main_head(gh) == checkout and clock().astimezone(official.JST).date().isoformat() == day,
                     'HOLD_PUBLIC_RACECARD_MAIN_OR_DAY_CHANGED')
    unconfirmed = 'HOLD_PUBLIC_RACECARD_DISPATCH_UNCONFIRMED'
    payload = gh(('api', '--hostname', 'github.com', '-H', 'X-GitHub-Api-Version: 2022-11-28',
                  '--method', 'POST', PUBLIC_WORKFLOW + '/dispatches', '-f', 'ref=main',
                  '-F', 'return_run_details=true', '-f', f'inputs[racecard_request]={request}'))
    run_id = official.decode(payload, 4096, unconfirmed).get('workflow_run_id')
    official.require(official.positive_id(run_id), unconfirmed)
    return dict(day=day, state='PUBLIC_RACECARD_WOKEN', run_id=run_id, registered=len(registered))


def main():
    from race_ai.keirin_public_forecasts import PublicForecastGit

    env = os.environ
    expected = {'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_SERVER_URL': 'https://github.com',
                'GITHUB_REPOSITORY': official.REPO, 'GITHUB_REPOSITORY_ID': str(official.REPO_ID),
                'GITHUB_REF': 'refs/heads/main', 'GITHUB_REF_PROTECTED': 'true', 'GITHUB_WORKFLOW_REF': WATCH_REF,
                'GITHUB_JOB': 'trusted-fallback', 'GITHUB_EVENT_NAME': 'workflow_run', 'GITHUB_RUN_ATTEMPT': '1'}
    try:
        official.require(all(env.get(key) == value for key, value in expected.items()) and env.get('GH_TOKEN'), UNVERIFIED)
        checkout = env.get('GITHUB_SHA')
        store = PublicForecastGit(Path(env['GITHUB_WORKSPACE']))
        official.require(official.sha(checkout) and store.run(['rev-parse', 'HEAD']).decode().strip() == checkout,
                         UNVERIFIED)
        with Path(env['GITHUB_EVENT_PATH']).open('rb') as stream:
            payload = official.decode(stream.read(2_000_001), 2_000_000, UNVERIFIED)
        report = dispatch(official.call_gh, store, payload, checkout=checkout, clock=lambda: datetime.now(timezone.utc))
    except (ValueError, KeyError, OSError, SubprocessError) as error:
        report = {'state': str(error) if isinstance(error, official.Hold) else UNVERIFIED}
    print(json.dumps(report, sort_keys=True))


if __name__ == '__main__':
    main()
