"""Wake the existing official observer for verified GORICAL slots after a Site update."""

from argparse import ArgumentParser
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from enum import Enum, auto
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
RECHECK_WORKFLOW = 'keirin-pr71-watchdog.yml'
RECHECK_STEP = 'Recover missing GORICAL official results after the scheduled public Site update'
RECHECK_QUEUED = 'SITE_RESULT_RECOVERY_RECHECK_QUEUED'
MAX_SLOTS = 4
MAX_WITNESSES = 12
LOOKBACK = timedelta(minutes=30)
RECENT = timedelta(minutes=10)
API = github.REPO_API
INVALID = 'HOLD_SITE_RESULT_RECOVERY_EVIDENCE'
MAIN_DAY_OR_CLOCK_CHANGED = 'HOLD_SITE_RESULT_RECOVERY_MAIN_DAY_OR_CLOCK_CHANGED'
INVALID_RECHECK = 'HOLD_SITE_RESULT_RECOVERY_RECHECK_EVIDENCE'
SCOPE_CHANGED = 'HOLD_SITE_RESULT_RECOVERY_SCOPE_CHANGED'
RUNTIME = {
    'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_SERVER_URL': 'https://github.com',
    'GITHUB_REPOSITORY': github.REPO, 'GITHUB_REPOSITORY_ID': str(github.REPO_ID),
    'GITHUB_REF': 'refs/heads/main', 'GITHUB_REF_PROTECTED': 'true', 'GITHUB_WORKFLOW_REF': github.HOSTED_WORKFLOW_REF,
    'GITHUB_JOB': 'trusted-fallback', 'GITHUB_EVENT_NAME': 'workflow_run', 'GITHUB_RUN_ATTEMPT': '1',
    'RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED': 'true',
}



_RECOVERY_ERRORS = (OSError, ValueError, KeyError, TypeError, SubprocessError)


class _RecoveryStage(Enum):
    PUBLICATION = auto()
    SITE_READBACK = auto()
    OFFICIAL_ARCHIVE_LEASE = auto()
    ORIGIN = auto()
    DISPATCH_GUARD = auto()


class _GenericRecoveryHold(ValueError):
    def __init__(self, stage):
        super().__init__(INVALID)
        self.stage = stage


def _hold_state(error):
    if type(error) is github.Hold and re.fullmatch(r'HOLD_[A-Z0-9_]+', str(error)):
        return str(error)
    return INVALID


@contextmanager
def _diagnose(stage):
    try:
        yield
    except _RECOVERY_ERRORS as error:
        # Preserve the first known stage and every existing named hold.
        if not isinstance(error, _GenericRecoveryHold) and _hold_state(error) == INVALID:
            raise _GenericRecoveryHold(stage) from None
        raise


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


def _ahead(gh, before, after, reason):
    _need(before != after, reason)
    lineage = github.metadata(gh, f'{API}/compare/{before}...{after}?per_page=1')
    _need(lineage.get('status') == 'ahead' and lineage.get('merge_base_commit', {}).get('sha') == before, reason)


def _successful_step(gh, root, run, job_name, step_name, now, reason):
    jobs, total = github.listing(github.metadata(gh, root + '/jobs?per_page=100'), 'jobs', 100, reason)
    exact = [job for job in jobs if job.get('name') == job_name]
    _need(total == len(jobs) and len(exact) == 1, reason)
    job = exact[0]
    _need(github.positive_id(job.get('id')) and job.get('run_id') == run['id']
          and type(job.get('run_attempt')) is int and job['run_attempt'] == 1
          and job.get('head_sha') == run['head_sha'] and _completed(job), reason)
    created, updated = (github.utc(run.get(key), now, reason) for key in ('created_at', 'updated_at'))
    _need(created < updated <= now, reason)
    job_start, job_end = github.job_window(job, now, created, updated)
    steps = [step for step in job['steps'] if step.get('name') == step_name]
    _need(len(steps) == 1 and _completed(steps[0]), reason)
    start, end = github.job_window(steps[0], now, job_start, job_end)
    logs = gh(('api', '--hostname', 'github.com', '--allow-escape-sequences', f"{API}/actions/jobs/{job['id']}/logs"))
    return logs, start, end


def _recheck_parent_at(gh, parent, site, child, checkout, now):
    root = f'{API}/actions/runs/{parent}/attempts/1'
    run = github.metadata(gh, root)
    _need(_repo_run(run, '.github/workflows/' + RECHECK_WORKFLOW) and run['id'] == parent
          and run['run_attempt'] == 1 and _completed(run)
          and (run.get('event') == 'workflow_run' or (run.get('event') == 'repository_dispatch'
               and _publication_event(run, allow_bot_dispatch=True))), INVALID_RECHECK)
    _ahead(gh, run['head_sha'], checkout, INVALID_RECHECK)
    raw, start, end = _successful_step(gh, root, run, 'trusted-fallback', RECHECK_STEP, now, INVALID_RECHECK)
    _need(type(raw) is bytes and len(raw) <= 2_000_000, INVALID_RECHECK)
    expected = dict(state=RECHECK_QUEUED, day_jst=now.astimezone(github.JST).date().isoformat(),
                    site_run_id=site, recheck_run_id=child, recheck_target_sha=checkout)
    matches = []
    for line in raw.splitlines():
        stamp, _, body = line.partition(b' ')
        if not body.startswith(b'{') or RECHECK_QUEUED.encode() not in body:
            continue
        receipt = github.decode(body, 4096, INVALID_RECHECK)
        at = timestamp(stamp.decode('ascii'))
        _need(receipt.keys() == expected.keys() | {'slots'}
              and all(type(receipt[key]) is type(value) and receipt[key] == value for key, value in expected.items())
              and type(receipt['slots']) is int and 1 <= receipt['slots'] <= MAX_SLOTS
              and at.astimezone(github.JST).date().isoformat() == expected['day_jst']
              and start <= at < end + timedelta(seconds=1) and at <= now, INVALID_RECHECK)
        matches.append(at)
    _need(len(matches) == 1, INVALID_RECHECK)
    return matches[0]


def _recheck_publication(gh, payload, checkout, now):
    repository, request = payload.get('repository'), payload.get('inputs')
    child = os.getenv('GITHUB_RUN_ID', '')
    _need(type(repository) is dict and repository.get('id') == github.REPO_ID
          and repository.get('full_name') == github.REPO
          and os.getenv('GITHUB_ACTOR') == 'github-actions[bot]' and os.getenv('GITHUB_ACTOR_ID') == '41898282'
          and _publication_event(dict(event='repository_dispatch', actor=payload.get('sender')), allow_bot_dispatch=True)
          and type(request) is dict and request.keys() == {
              'gorical_site_run_id', 'gorical_site_retry_head', 'gorical_site_recheck_origin'}
          and github.sha(request['gorical_site_retry_head']) and request['gorical_site_retry_head'] == checkout
          and all(type(request[key]) is str and archive.RUN.fullmatch(request[key])
                  for key in ('gorical_site_run_id', 'gorical_site_recheck_origin'))
          and archive.RUN.fullmatch(child) and request['gorical_site_recheck_origin'] != child,
          INVALID_RECHECK)
    run_id = int(request['gorical_site_run_id'])
    received = _recheck_parent_at(gh, int(request['gorical_site_recheck_origin']), run_id, int(child), checkout, now)
    run = github.metadata(gh, f'{API}/actions/runs/{run_id}/attempts/1')
    _need(_repo_run(run, SITE_WORKFLOW) and run['id'] == run_id and run['run_attempt'] == 1
          and _completed(run) and _publication_event(run, allow_bot_dispatch=True), INVALID_RECHECK)
    return dict(action='completed', workflow_run=run), received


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
    if wire['head_sha'] != checkout:
        _ahead(gh, wire['head_sha'], checkout, INVALID)
    publication = _pushed_revision(*_successful_step(gh, root, wire, SITE_JOB, SITE_STEP, now, INVALID))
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


def _site_revisions(repo, before, after, *, with_head=False):
    archive._cmd(repo, 'fetch', '--no-tags', '--depth=64', '--filter=blob:none', 'origin', f'refs/heads/{SITE_BRANCH}')
    _, log = archive._cmd(repo, '--no-replace-objects', 'rev-list', '--first-parent', '--max-count=64', 'FETCH_HEAD')
    history = log.splitlines()
    indexes = [[index for index, sha in enumerate(history) if sha.startswith(revision)] for revision in (before, after)]
    _need(all(len(index) == 1 for index in indexes) and indexes[0][0] == indexes[1][0] + 1)
    revisions = tuple(history[index[0]] for index in indexes)
    return (*revisions, history[0]) if with_head else revisions


def _same_current_market(old, old_roster, current, current_roster, meta, day, at):
    if current is None or current_roster != old_roster or current.get('state') != 'matched':
        return False
    if not _matches_market(current, current_roster, meta, day, at):
        return False

    def without_check_clocks(row):
        comparison = {key: value for key, value in row['comparison'].items() if key != 'observed_at'}
        comparison['sources'] = [{key: value for key, value in source.items() if key != 'checked_at'}
                                 for source in comparison['sources']]
        return dict(row, comparison=comparison)

    return without_check_clocks(old) == without_check_clocks(current)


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


def _state_slots(repo, day, before, after, published_at, *, current_at=None, state_pins=None):
    with _diagnose(_RecoveryStage.SITE_READBACK):
        if current_at is None:
            before_sha, after_sha = _site_revisions(repo, before, after)
            current_sha = None
        else:
            before_sha, after_sha, current_sha = _site_revisions(repo, before, after, with_head=True)
        result_path = f'results/{day}.json'
        rows = _rows(repo, after_sha, result_path, day)
        previous = _rows(repo, before_sha, result_path, day)
        if not any(row.get('state') == 'matched' and row != previous.get(race) for race, row in rows.items()):
            return ()
        rosters = _rows(repo, after_sha, f'rosters/{day}.json', day, roster=True)
    with _diagnose(_RecoveryStage.OFFICIAL_ARCHIVE_LEASE):
        pin = records.fetch_partial_head(repo, with_ancestry=True)
        store = records.RecordStore(repo, day, index_commit=pin)
        if state_pins is not None:
            _need(github.sha(current_sha), SCOPE_CHANGED)
            state_pins.update({SITE_BRANCH: current_sha, archive.BRANCH: pin})
    with _diagnose(_RecoveryStage.SITE_READBACK):
        if current_at is not None and current_sha != after_sha:
            current_rows = _rows(repo, current_sha, result_path, day)
            current_rosters = _rows(repo, current_sha, f'rosters/{day}.json', day, roster=True)
            rows = {race: row for race, row in rows.items() if row_is_new(row, previous.get(race))
                    and race in rosters and race in store.index['originals']
                    and _same_current_market(row, rosters[race], current_rows.get(race), current_rosters.get(race),
                                             store.index['originals'][race], day, current_at)}
    with _diagnose(_RecoveryStage.OFFICIAL_ARCHIVE_LEASE):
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
    with _diagnose(_RecoveryStage.ORIGIN):
        p1 = {row['slot_sha256']: row for row, _, _ in verify_day_records(repo, pin, day, slots=wanted)}
        client, producer_packets = GitHubEvidenceClient(token=os.environ.get('GH_TOKEN', '')), {}

    def verify(race, meta):
        with _diagnose(_RecoveryStage.ORIGIN):
            return _official_check(repo, pin, store, race, meta, p1, client, producer_packets)

    with _diagnose(_RecoveryStage.SITE_READBACK):
        return plan_slots(day, rows, previous, rosters, store, published_at=published_at, verify=verify)


def row_is_new(row, previous):
    return row.get('state') == 'matched' and row != previous


def _fresh(day, published, now):
    return now.astimezone(github.JST).date().isoformat() == day and timedelta(0) <= now - published <= LOOKBACK


def _recheck_state_fence(gh, pins):
    _need(pins.keys() == {SITE_BRANCH, archive.BRANCH}, SCOPE_CHANGED)
    for branch, sha in pins.items():
        ref = github.metadata(gh, f'{API}/git/ref/heads/{branch}')
        obj = ref.get('object')
        _need(github.sha(sha) and ref.get('ref') == f'refs/heads/{branch}'
              and type(obj) is dict and obj.get('type') == 'commit' and obj.get('sha') == sha, SCOPE_CHANGED)


def _dispatch_guard(gh, checkout, day, published, now, *, clock=None, state_pins=None):
    _need(github.main_head(gh) == checkout and _fresh(day, published, now), MAIN_DAY_OR_CLOCK_CHANGED)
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
    if state_pins is not None:
        _recheck_state_fence(gh, state_pins)
    if clock is not None:
        _need(github.main_head(gh) == checkout and _fresh(day, published, clock()), MAIN_DAY_OR_CLOCK_CHANGED)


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


def _queue_recheck(gh, checkout, day, published, site_run_id, clock):
    now = clock()
    updated = github.main_head(gh)
    _need(_fresh(day, published, now), MAIN_DAY_OR_CLOCK_CHANGED)
    _ahead(gh, checkout, updated, MAIN_DAY_OR_CLOCK_CHANGED)
    _dispatch_guard(gh, updated, day, published, clock(), clock=clock)
    parent = os.getenv('GITHUB_RUN_ID', '')
    _need(archive.RUN.fullmatch(parent), INVALID_RECHECK)
    response = gh(('api', '--hostname', 'github.com', '-H', 'X-GitHub-Api-Version: 2022-11-28',
                   '--method', 'POST', f'{API}/actions/workflows/{RECHECK_WORKFLOW}/dispatches', '-f', 'ref=main',
                   '-F', 'return_run_details=true', '-f', f'inputs[gorical_site_run_id]={site_run_id}',
                   '-f', f'inputs[gorical_site_retry_head]={updated}', '-f', f'inputs[gorical_site_recheck_origin]={parent}'))
    denied = 'HOLD_SITE_RESULT_RECOVERY_RECHECK_DISPATCH_UNCONFIRMED'
    run = github.decode(response, 4096, denied).get('workflow_run_id')
    _need(github.positive_id(run), denied)
    return run, updated


def run_recovery(repo, gh, payload, checkout, *, clock, dispatch=False, recheck=False):
    with _diagnose(_RecoveryStage.PUBLICATION):
        bot_notice = payload.get('action') == SITE_RESULTS_NOTICE
        if recheck:
            payload, received = _recheck_publication(gh, payload, checkout, clock())
        elif bot_notice:
            payload = _dispatched_publication(gh, payload, wait=sleep,
                need=lambda valid, reason: _need(valid, 'HOLD_SITE_RESULT_RECOVERY_' + reason))
        publication = _verify_publication(gh, payload, checkout, clock(), allow_bot_dispatch=bot_notice or recheck)
        if publication is None:
            return {'state': 'SITE_RESULT_RECOVERY_NO_PUBLICATION'}
        day, run_id, before, after, pushed_at = publication
        if recheck:
            _need(pushed_at <= received, INVALID_RECHECK)
    state_args = (repo, day, before, after, pushed_at)
    slots = _state_slots(*state_args, **({'current_at': clock()} if recheck else {}))
    context = dict(day_jst=day, site_run_id=run_id, slots=len(slots))
    if not slots:
        return dict(context, state='SITE_RESULT_RECOVERY_NO_ELIGIBLE_SLOTS')
    if dispatch:
        pins = {} if recheck else None
        if _state_slots(*state_args, **({'current_at': clock(), 'state_pins': pins} if recheck else {})) != slots:
            return dict(context, state=SCOPE_CHANGED)
        with _diagnose(_RecoveryStage.DISPATCH_GUARD):
            try:
                _dispatch_guard(gh, checkout, day, pushed_at, clock(), clock=clock, state_pins=pins)
            except github.Hold as error:
                if recheck or str(error) != MAIN_DAY_OR_CLOCK_CHANGED:
                    raise
                recheck_id, target = _queue_recheck(gh, checkout, day, pushed_at, run_id, clock)
                return dict(context, state=RECHECK_QUEUED, recheck_run_id=recheck_id, recheck_target_sha=target)
            return dict(context, state='SITE_RESULT_RECOVERY_DISPATCHED', observer_run_id=_dispatch(gh, day, slots))
    with _diagnose(_RecoveryStage.DISPATCH_GUARD):
        _dispatch_guard(gh, checkout, day, pushed_at, clock())
    return dict(context, state='SITE_RESULT_RECOVERY_READY')


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--dispatch', action='store_true')
    args = parser.parse_args(argv)
    try:
        with _diagnose(_RecoveryStage.PUBLICATION):
            env = os.environ
            checkout = env.get('GITHUB_SHA')
            event = env.get('GITHUB_EVENT_NAME')
            _need(event in ('workflow_run', 'repository_dispatch', 'workflow_dispatch')
                  and all(env.get(key) == value for key, value in (RUNTIME | {'GITHUB_EVENT_NAME': event}).items())
                  and env.get('GH_TOKEN') and github.sha(checkout)
                  and archive.RUN.fullmatch(env.get('GITHUB_RUN_ID', '')), 'HOLD_SITE_RESULT_RECOVERY_RUNTIME')
            repo = archive._remote(args.repo, synthetic_local=False)
            _need(archive._cmd(repo, '--no-replace-objects', 'rev-parse', 'HEAD')[1] == checkout,
                  'HOLD_SITE_RESULT_RECOVERY_RUNTIME')
            with Path(env['GITHUB_EVENT_PATH']).open('rb') as stream:
                payload = github.decode(stream.read(262145), 262144, INVALID)
            if event != 'workflow_dispatch':
                _need(payload.get('action') == (SITE_RESULTS_NOTICE if event == 'repository_dispatch' else 'completed'))
        report = run_recovery(repo, github.call_gh, payload, checkout,
                              clock=lambda: datetime.now(timezone.utc), dispatch=args.dispatch,
                              recheck=event == 'workflow_dispatch')
    except _GenericRecoveryHold as error:
        report = {'state': INVALID, 'stage': error.stage.name}
    except _RECOVERY_ERRORS as error:
        report = {'state': _hold_state(error)}
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
