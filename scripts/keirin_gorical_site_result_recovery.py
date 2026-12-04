"""Wake the existing official observer for verified GORICAL slots after a Site update."""

from argparse import ArgumentParser
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from subprocess import SubprocessError
from time import sleep
from urllib.parse import urlencode

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_source_continuation as continuation
from race_ai import keirin_secondary_result_consensus as consensus
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_github_origin_evidence import verify_origin_evidence
from race_ai.gorical.freeze import _slot
from race_ai.gorical.official import T15
from race_ai.gorical.shadow_archive import frozen_slots, verify_day_records
from research.chatgpt_dt_r1.policy import clock as timestamp, digest
from scripts import keirin_official_sp_watchdog as github
from scripts.keirin_public_site_results import validate_roster

SITE_WORKFLOW = '.github/workflows/keirin-public-site-results.yml'
SITE_RESULTS_NOTICE = 'keirin-gorical-line-hold-results-ready'
SITE_BRANCH = 'state/keirin-public-results'
SITE_JOB = 'publish-public-site-measurements'
SITE_STEP = 'Check and publish both payout markets for the public Site'
OBSERVER = 'keirin-result-live.yml'
OBSERVER_TITLE = 'KEIRIN official result observation'
MAX_SLOTS = 4
MAX_WITNESSES = 12
LOOKBACK = timedelta(minutes=30)
RECENT = timedelta(minutes=10)
API = github.REPO_API
INVALID = 'HOLD_SITE_RESULT_RECOVERY_EVIDENCE'
RUNTIME = {
    'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_SERVER_URL': 'https://github.com',
    'GITHUB_REPOSITORY': github.REPO, 'GITHUB_REPOSITORY_ID': str(github.REPO_ID),
    'GITHUB_REF': 'refs/heads/main', 'GITHUB_REF_PROTECTED': 'true', 'GITHUB_WORKFLOW_REF': github.HOSTED_WORKFLOW_REF,
    'GITHUB_JOB': 'trusted-fallback', 'GITHUB_EVENT_NAME': 'workflow_run', 'GITHUB_RUN_ATTEMPT': '1',
    'RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED': 'true',
}


def _need(ok, reason=INVALID):
    github.require(ok, reason)


def _repo_run(run, path):
    return (type(run) is dict and run.get('path') == path and run.get('head_branch') == 'main'
            and github.sha(run.get('head_sha')) and github.positive_id(run.get('id'))
            and github.positive_id(run.get('run_attempt'))
            and all(type(run.get(name)) is dict and run[name].get('id') == github.REPO_ID
                    and run[name].get('full_name') == github.REPO for name in ('repository', 'head_repository')))


def _completed(row):
    return row.get('status') == 'completed' and row.get('conclusion') == 'success'


def _publication_event(run, *, allow_bot_dispatch=False):
    if run.get('event') == 'schedule':
        return True
    actor = run.get('actor')
    return (allow_bot_dispatch and run.get('event') == 'repository_dispatch' and type(actor) is dict
            and (actor.get('id'), actor.get('login'), actor.get('type')) == (41898282, 'github-actions[bot]', 'Bot'))


def _dispatched_publication(gh, payload, *, need, wait):
    sender = payload.get('sender')
    request = payload.get('client_payload')
    repository = payload.get('repository')
    need(payload.get('action') == SITE_RESULTS_NOTICE and type(repository) is dict
         and repository.get('id') == github.REPO_ID and repository.get('full_name') == github.REPO
         and os.getenv('GITHUB_ACTOR') == 'github-actions[bot]' and os.getenv('GITHUB_ACTOR_ID') == '41898282'
         and _publication_event(dict(event='repository_dispatch', actor=sender), allow_bot_dispatch=True)
         and type(request) is dict and request.keys() == {'run_id', 'run_attempt', 'head_sha'}
         and type(request['run_attempt']) is int and request['run_attempt'] == 1
         and github.positive_id(request['run_id']) and github.sha(request['head_sha']), 'NOTICE')
    endpoint = f"{API}/actions/runs/{request['run_id']}/attempts/1"
    # The publisher can send the notice before Actions records its final status.
    for remaining in range(12, -1, -1):
        run = github.metadata(gh, endpoint)
        need(_repo_run(run, SITE_WORKFLOW) and run['run_attempt'] == 1
             and run['id'] == request['run_id'] and run['head_sha'] == request['head_sha']
             and run.get('event') == 'repository_dispatch'
             and _publication_event(run, allow_bot_dispatch=True), 'PUBLISHER_IDENTITY')
        if run.get('status') == 'completed':
            need(_completed(run), 'PUBLISHER_CONCLUSION')
            return dict(action='completed', workflow_run=run)
        need(remaining and run.get('status') in github.ACTIVE, 'PUBLISHER_PENDING')
        wait(5)


def _pushed_revision(raw, started, completed):
    _need(type(raw) is bytes and len(raw) <= 2_000_000)
    log = re.sub(rb'\x1b\[[0-?]*[ -/]*[@-~]', b'', raw).decode('utf-8')
    promotion = re.escape(SITE_BRANCH)
    pushes = re.findall(r'(?m)^(\S+Z)\s+([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})'
                         + r'\s+HEAD -> ' + promotion + r'[ \t\r]*$', log)
    if not pushes:
        return None
    _need(len(pushes) == 1)
    text, before, after = pushes[0]
    at = timestamp(text)
    # API step clocks are reported at whole-second precision.
    _need(started <= at < completed + timedelta(seconds=1) and before != after)
    return before, after, at


def _verify_publication(gh, payload, checkout, now, *, allow_bot_dispatch=False):
    event = payload.get('workflow_run')
    _need(payload.get('action') == 'completed' and _repo_run(event, SITE_WORKFLOW)
          and _completed(event) and event['run_attempt'] == 1
          and _publication_event(event, allow_bot_dispatch=allow_bot_dispatch))
    run_id = event['id']
    root = f'{API}/actions/runs/{run_id}/attempts/1'
    wire = github.metadata(gh, root)
    run_keys = ('id', 'head_sha', 'head_branch', 'event', 'path', 'run_attempt', 'status', 'conclusion', 'created_at')
    _need(_repo_run(wire, SITE_WORKFLOW) and all(wire.get(key) == event.get(key) for key in run_keys)
          and _publication_event(wire, allow_bot_dispatch=allow_bot_dispatch))
    created, updated = (github.utc(wire.get(key), now, INVALID) for key in ('created_at', 'updated_at'))
    _need(created < updated <= now)
    if wire['head_sha'] != checkout:
        lineage = github.metadata(gh, f"{API}/compare/{wire['head_sha']}...{checkout}?per_page=1")
        _need(lineage.get('status') == 'ahead'
              and lineage.get('merge_base_commit', {}).get('sha') == wire['head_sha'])
    jobs, total = github.listing(github.metadata(gh, root + '/jobs?per_page=100'), 'jobs', 100, INVALID)
    exact = [job for job in jobs if job.get('name') == SITE_JOB]
    _need(total == len(jobs) and len(exact) == 1)
    job = exact[0]
    _need(github.positive_id(job.get('id')) and job.get('run_id') == run_id and job.get('run_attempt') == 1
          and job.get('head_sha') == wire['head_sha'] and _completed(job))
    job_start, job_end = github.job_window(job, now, created, updated)
    steps = [step for step in job['steps'] if step.get('name') == SITE_STEP]
    _need(len(steps) == 1 and _completed(steps[0]))
    start, end = github.job_window(steps[0], now, job_start, job_end)
    endpoint = f"{API}/actions/jobs/{job['id']}/logs"
    publication = _pushed_revision(gh(('api', '--hostname', 'github.com', '--allow-escape-sequences', endpoint)),
                                   start, end)
    if publication is None:
        return None
    before, after, at = publication
    day = now.astimezone(github.JST).date().isoformat()
    _need(at.astimezone(github.JST).date().isoformat() == day and timedelta(0) <= now - at <= LOOKBACK,
          'HOLD_SITE_RESULT_RECOVERY_STALE_PUBLICATION')
    return day, run_id, before, after, at


def _rows(repo, ref, path, day, *, roster=False):
    raw = archive.read_blob_bytes(repo, ref, path, max_bytes=1_048_576)
    if raw is None:
        _need(not roster)
        return {}
    packet = json.loads(raw)
    _need(type(packet) is dict and packet.get('date') == day
          and type(packet.get('races')) is list and len(packet['races']) <= 300)
    if roster:
        validate_roster(packet, consensus)
    else:
        _need(packet.get('schema') == 'KEIRIN_PUBLISHED_RESULTS_V1')
    rows = {}
    for row in packet['races']:
        race = row['race_id']
        _need(type(race) is str and re.fullmatch(day.replace('-', '') + r'[0-9]{4}', race) and race not in rows)
        rows[race] = row
    return rows


def _matches_market(row, roster, meta, day, published_at):
    cutoff = timestamp(meta['cutoff_at'])
    if not (meta['race_id'] == row['race_id'] == roster['race_id']
            and cutoff == timestamp(roster['published_cutoff_at']) < published_at
            and cutoff.astimezone(github.JST).date().isoformat() == day
            and timestamp(meta['observed_at']) <= cutoff - T15):
        return False
    bound = dict(race_id=row['race_id'], cutoff_at=meta['cutoff_at'],
                 starters=[rider['number'] for rider in roster['observed_riders']])
    result, _ = consensus.checked_published_result(row, bound, published_at)
    evidence = row['comparison']
    sources = evidence['sources']
    if result != 'matched' or type(sources) is not list or len(sources) != 2:
        return False
    expected = {'kdreams': 'Kdreams', 'netkeirin': 'netkeirin'}
    if {source['source_id'] for source in sources} != expected.keys():
        return False
    observed = timestamp(evidence['observed_at'])
    times = []
    for source in sources:
        consensus.check_race_url(provider=expected[source['source_id']], url=source['url'], race_id=row['race_id'])
        times.append(timestamp(source['checked_at']))
    payouts = evidence['payouts_100yen']
    return (all(cutoff < at <= observed <= published_at and at.astimezone(github.JST).date().isoformat() == day
                for at in times) and observed == max(times)
            and type(payouts) is dict and payouts.keys() == {'2t', '3t'}
            and all(type(value) is int and 100 <= value <= 10**9 for value in payouts.values()))


def plan_slots(day, rows, previous, rosters, official, *, published_at, verify):
    """Select a few exact post-cutoff official gaps; the payout is only a wake."""
    selected = []
    for race in sorted(rows):
        row = rows[race]
        meta = official.index['originals'].get(race)
        if (row.get('state') != 'matched' or row == previous.get(race) or not meta or race not in rosters
                or official.index['results'].get(race)):
            continue
        if _matches_market(row, rosters[race], meta, day, published_at) and verify(race, meta):
            selected.append(digest(dict(race_id=race, day_jst=day)))
            if len(selected) == MAX_SLOTS:
                break
    return tuple(selected)


def _site_revisions(repo, before, after):
    archive._cmd(repo, 'fetch', '--no-tags', '--depth=64', '--filter=blob:none', 'origin', f'refs/heads/{SITE_BRANCH}')
    _, log = archive._cmd(repo, '--no-replace-objects', 'rev-list', '--first-parent', '--max-count=64', 'FETCH_HEAD')
    history = log.splitlines()
    indexes = [[index for index, sha in enumerate(history) if sha.startswith(revision)] for revision in (before, after)]
    _need(all(len(index) == 1 for index in indexes) and indexes[0][0] == indexes[1][0] + 1)
    return tuple(history[index[0]] for index in indexes)


def _official_check(repo, pin, store, race, meta, p1, client, producers):
    row = p1.get(_slot(store.day, race))
    if row is None or timestamp(row['cutoff_at']) != timestamp(meta['cutoff_at']):
        return False
    from_p1 = records.RecordStore(repo, store.day, index_commit=row['archive_commit'])
    if from_p1.index['originals'].get(race) != meta:
        return False
    store.read_cipher(meta)
    run = meta['producer_run_id']
    if run not in producers:
        producers[run] = client.read_run_bundle(run, policy=records.POLICY)
    raw = archive.read_blob_bytes(repo, pin, archive._refs(race)[0])
    verify_origin_evidence(race_id=race, raw_cipher=raw, expected_cipher_sha256=meta['baseline_cipher_sha256'],
                           official_cutoff_at=meta['cutoff_at'], expected_producer_run_id=run,
                           expected_producer_commit=meta['producer_commit'], policy=records.POLICY, **producers[run])
    return True


def _state_slots(repo, day, before, after, published_at):
    before_sha, after_sha = _site_revisions(repo, before, after)
    result_path = f'results/{day}.json'
    rows = _rows(repo, after_sha, result_path, day)
    previous = _rows(repo, before_sha, result_path, day)
    if not any(row.get('state') == 'matched' and row != previous.get(race) for race, row in rows.items()):
        return ()
    rosters = _rows(repo, after_sha, f'rosters/{day}.json', day, roster=True)
    pin = records.fetch_partial_head(repo, with_ancestry=True)
    store = records.RecordStore(repo, day, index_commit=pin)
    frozen = frozen_slots(repo, pin, day)
    wanted = [_slot(day, race) for race in sorted(rows)
              if row_is_new(rows[race], previous.get(race)) and race in store.index['originals']
              and not store.index['results'].get(race) and _slot(day, race) in frozen][:MAX_WITNESSES]
    if not wanted:
        return ()
    # The lower-level official observer still decrypts and checks the complete
    # original before its own per-job lease and provider access.
    continuation.legacy._fixed_marker(repo, pin, sole=True)
    continuation._reconciliation_proof(repo, pin, datetime.now(timezone.utc))
    claim = continuation._paths(day, os.environ['GITHUB_RUN_ID'], 'observe-results')[0]
    continuation._check_run_namespace(repo, pin, day, datetime.now(timezone.utc), claim,
                                      expected_job='observe-results')
    p1 = {row['slot_sha256']: row for row, _, _ in verify_day_records(repo, pin, day, slots=wanted)}
    client, producer_packets = GitHubEvidenceClient(token=os.environ.get('GH_TOKEN', '')), {}
    return plan_slots(day, rows, previous, rosters, store, published_at=published_at,
                      verify=lambda race, meta: _official_check(repo, pin, store, race, meta, p1, client, producer_packets))


def row_is_new(row, previous):
    return row.get('state') == 'matched' and row != previous


def _dispatch_guard(gh, checkout, day, published, now):
    _need(github.main_head(gh) == checkout and now.astimezone(github.JST).date().isoformat() == day
          and timedelta(0) <= now - published <= LOOKBACK, 'HOLD_SITE_RESULT_RECOVERY_MAIN_DAY_OR_CLOCK_CHANGED')
    github.require_idle(gh, github.active_workflow(gh))
    observer = f'{API}/actions/workflows/{OBSERVER}/runs'
    for state in github.ACTIVE:
        runs, total = github.listing(github.metadata(gh, observer + f'?branch=main&status={state}&per_page=100'),
                                     'workflow_runs', 100, INVALID)
        _need(len(runs) == total and all(_repo_run(run, '.github/workflows/' + OBSERVER) for run in runs))
        _need(not any(_observer(run) for run in runs), 'HOLD_SITE_RESULT_RECOVERY_ACTIVE_OBSERVER')
    params = urlencode(dict(branch='main', per_page=100,
                            created='>=' + (now - LOOKBACK).strftime('%Y-%m-%dT%H:%M:%SZ')))
    runs, total = github.listing(github.metadata(gh, observer + '?' + params), 'workflow_runs', 100, INVALID)
    _need(len(runs) == total and all(_repo_run(run, '.github/workflows/' + OBSERVER) for run in runs))
    for run in runs:
        if not _observer(run):
            continue
        created = github.utc(run.get('created_at'), now, INVALID)
        _need(created < now - RECENT
              and (run['event'] != 'workflow_dispatch' or created < published), 'HOLD_SITE_RESULT_RECOVERY_RECENT_OBSERVER')


def _observer(run):
    return run.get('event') == 'schedule' or (run.get('event') == 'workflow_dispatch'
                                              and run.get('display_title') == OBSERVER_TITLE)


def _dispatch(gh, day, slots):
    endpoint = f'{API}/actions/workflows/{OBSERVER}/dispatches'
    response = gh(('api', '--hostname', 'github.com', '-H', 'X-GitHub-Api-Version: 2022-11-28',
                   '--method', 'POST', endpoint, '-f', 'ref=main', '-F', 'return_run_details=true',
                   '-f', 'inputs[mode]=observe', '-f', f'inputs[dossier_day]={day}',
                   '-f', 'inputs[dt_r1_observe_slots]=' + ','.join(slots)))
    run = github.decode(response, 4096, 'HOLD_SITE_RESULT_RECOVERY_DISPATCH_UNCONFIRMED').get('workflow_run_id')
    _need(github.positive_id(run), 'HOLD_SITE_RESULT_RECOVERY_DISPATCH_UNCONFIRMED')
    return run


def run_recovery(repo, gh, payload, checkout, *, clock, dispatch=False):
    bot_notice = payload.get('action') == SITE_RESULTS_NOTICE
    if bot_notice:
        payload = _dispatched_publication(gh, payload, wait=sleep,
            need=lambda valid, reason: _need(valid, 'HOLD_SITE_RESULT_RECOVERY_' + reason))
    publication = _verify_publication(gh, payload, checkout, clock(), allow_bot_dispatch=bot_notice)
    if publication is None:
        return {'state': 'SITE_RESULT_RECOVERY_NO_PUBLICATION'}
    day, run_id, before, after, pushed_at = publication
    slots = _state_slots(repo, day, before, after, pushed_at)
    context = dict(day_jst=day, site_run_id=run_id, slots=len(slots))
    if not slots:
        return dict(context, state='SITE_RESULT_RECOVERY_NO_ELIGIBLE_SLOTS')
    if dispatch:
        if _state_slots(repo, day, before, after, pushed_at) != slots:
            return dict(context, state='HOLD_SITE_RESULT_RECOVERY_SCOPE_CHANGED')
        _dispatch_guard(gh, checkout, day, pushed_at, clock())
        return dict(context, state='SITE_RESULT_RECOVERY_DISPATCHED', observer_run_id=_dispatch(gh, day, slots))
    _dispatch_guard(gh, checkout, day, pushed_at, clock())
    return dict(context, state='SITE_RESULT_RECOVERY_READY')


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--dispatch', action='store_true')
    args = parser.parse_args(argv)
    try:
        env = os.environ
        checkout = env.get('GITHUB_SHA')
        event = env.get('GITHUB_EVENT_NAME')
        _need(event in ('workflow_run', 'repository_dispatch')
              and all(env.get(key) == value for key, value in (RUNTIME | {'GITHUB_EVENT_NAME': event}).items())
              and env.get('GH_TOKEN') and github.sha(checkout)
              and archive.RUN.fullmatch(env.get('GITHUB_RUN_ID', '')), 'HOLD_SITE_RESULT_RECOVERY_RUNTIME')
        repo = archive._remote(args.repo, synthetic_local=False)
        _need(archive._cmd(repo, '--no-replace-objects', 'rev-parse', 'HEAD')[1] == checkout,
              'HOLD_SITE_RESULT_RECOVERY_RUNTIME')
        with Path(env['GITHUB_EVENT_PATH']).open('rb') as stream:
            payload = github.decode(stream.read(262145), 262144, INVALID)
        _need(payload.get('action') == (SITE_RESULTS_NOTICE if event == 'repository_dispatch' else 'completed'))
        report = run_recovery(repo, github.call_gh, payload, checkout,
                              clock=lambda: datetime.now(timezone.utc), dispatch=args.dispatch)
    except (OSError, ValueError, KeyError, TypeError, SubprocessError) as error:
        state = str(error) if type(error) is github.Hold and re.fullmatch(r'HOLD_[A-Z0-9_]+', str(error)) else INVALID
        report = {'state': state}
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
