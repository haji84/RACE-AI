"""Admit one automatic rolling calibration for the same closed official inputs."""

from datetime import datetime, time, timedelta, timezone
from itertools import chain, islice
import json
import os
from pathlib import Path
import re
import sys

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical.origin import DISPATCH_ACTOR, DISPATCH_ACTOR_ID, verify_official_source_ready
from race_ai.gorical.pace_archive import EVENTS, WORKFLOW, _is_actions_bot, is_repository, read_pace_evidence
from race_ai.gorical.pace_calibration import EVALUATION_MIN_RACES
from race_ai.gorical.replay import JST
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient, PACE_WORKFLOW_RUNS
from research.chatgpt_dt_r1.official_history import LOOKBACK_DAYS
from research.chatgpt_dt_r1.policy import clock
from scripts.keirin_gorical_nightly_admission import in_recovery_window


RUNS = PACE_WORKFLOW_RUNS
RUNTIME = {
    'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'haji84/RACE-AI',
    'GITHUB_REPOSITORY_ID': '1416489937', 'GITHUB_REF': 'refs/heads/main',
    'GITHUB_REF_PROTECTED': 'true', 'GITHUB_JOB': 'fit',
    'GITHUB_WORKFLOW_REF': f'haji84/RACE-AI/{WORKFLOW}@refs/heads/main',
}
READY = 'READY_CLOSED_PACE_WINDOW'
READY_UNVERIFIED = 'READY_CLOSED_PACE_WINDOW_HISTORY_UNVERIFIED'
MAX_PRIOR_PROOFS = 8
MAX_PRIOR_RELEASE_PROOFS = 2
MAX_RELEASE_DIFF_PATHS = 24
RELEASE_HISTORY_DEPTH = 24
RELEASE_REMOTE = 'https://github.com/haji84/RACE-AI.git'
COVERAGE_HOLD = 'HELD_PAIRED_EVALUATION_COVERAGE'
# These workflows do not run pace. Their historical outputs are checked separately by exact
# official tree identity. The retained men's inventory only runs in its own research mode.
PACE_ISOLATED_PATHS = {
    '.github/workflows/keirin-gorical-research.yml',
    '.github/workflows/keirin-gorical-score.yml',
    '.github/workflows/keirin-nationwide-ab-auto.yml',
    'docs/KEIRIN_GORICAL_611.md',
    'race_ai/gorical/retained_mens_rider_venue.py',
}
EDITORIAL_REGISTRATION = re.compile(r'docs/evidence/gorical-611/editorial-winner/[0-9]{12}(?:\.sealed)?\.json')
MAX_LATE_APPEND_READBACKS = 16
CLOSED_VERDICTS = {'RETROSPECTIVE_REJECTED', 'FUTURE_VALIDATION_REQUIRED'}
LATE_RESULT_NOTICE = 'keirin-gorical-pace-late-results-ready'
RESULT_OBSERVER = '.github/workflows/keirin-result-live.yml'
RESULT_WRITER_STEP = 'Observe admitted results and publish each encrypted update'


def _need(condition, reason):
    if not condition:
        raise ValueError(reason)


def _dispatch_event(env):
    with Path(env['GITHUB_EVENT_PATH']).open('rb') as source:
        raw = source.read(262_145)
    _need(0 < len(raw) <= 262_144, 'GORICAL_PACE_DISPATCH_SIZE')
    event = json.loads(raw)
    _need(type(event) is dict, 'GORICAL_PACE_DISPATCH_OBJECT')
    return event


def _late_result_writer_window(client, run_id, head, now):
    root = f'/actions/runs/{run_id}'
    origin = client.json(root + '/attempts/1')
    _need(origin.get('id') == run_id and type(origin.get('run_attempt')) is int and origin['run_attempt'] == 1
          and origin.get('head_sha') == head and origin.get('head_branch') == 'main'
          and origin.get('path') == RESULT_OBSERVER and origin.get('status') in ('in_progress', 'completed')
          and (origin.get('event') == 'schedule' or
               (origin.get('event') == 'workflow_dispatch'
                and origin.get('display_title') == 'KEIRIN official result observation'))
          and all(is_repository(origin.get(field)) for field in ('repository', 'head_repository')),
          'GORICAL_PACE_LATE_RESULT_RUN')
    inventory = client.json(root + '/jobs?per_page=100&filter=all')
    jobs = inventory.get('jobs')
    _need(type(jobs) is list and type(inventory.get('total_count')) is int
          and inventory['total_count'] == len(jobs) <= 100 and all(type(job) is dict for job in jobs),
          'GORICAL_PACE_LATE_RESULT_JOBS')
    writers = [job for job in jobs if job.get('name') == 'observe-results'
               and type(job.get('run_attempt')) is int and job['run_attempt'] == 1]
    _need(len(writers) == 1, 'GORICAL_PACE_LATE_RESULT_JOB')
    job, = writers
    _need(job.get('run_id') == run_id and job.get('head_sha') == head
          and job.get('status') in ('in_progress', 'completed') and type(job.get('steps')) is list,
          'GORICAL_PACE_LATE_RESULT_JOB')
    steps = [step for step in job['steps'] if type(step) is dict and step.get('name') == RESULT_WRITER_STEP]
    _need(len(steps) == 1 and steps[0].get('status') == 'completed' and steps[0].get('conclusion') == 'success',
          'GORICAL_PACE_LATE_RESULT_WRITER')
    started, finished = (clock(steps[0][key]) for key in ('started_at', 'completed_at'))
    _need(clock(origin['created_at']) <= clock(job['started_at']) <= started < finished <= now
          and (job.get('completed_at') is None or finished <= clock(job['completed_at']) <= now),
          'GORICAL_PACE_LATE_RESULT_WRITER_CLOCK')
    return started, finished


def _late_result_archive(repo, client, env, event, now):
    _need(env.get('GITHUB_RUN_ATTEMPT') == '1' and env.get('GITHUB_ACTOR') == DISPATCH_ACTOR
          and env.get('GITHUB_ACTOR_ID') == str(DISPATCH_ACTOR_ID)
          and _is_actions_bot(event.get('sender')) and is_repository(event.get('repository')),
          'GORICAL_PACE_LATE_RESULT_DISPATCH')
    payload = event.get('client_payload')
    day = (now.date() - timedelta(days=1)).isoformat()
    _need(type(payload) is dict and payload.keys() == {'day', 'head_sha', 'run_id', 'run_attempt'}
          and payload['day'] == day and type(payload['head_sha']) is str
          and archive.COMMIT.fullmatch(payload['head_sha'])
          and type(payload['run_id']) is int and 0 < payload['run_id'] < 10**15
          and type(payload['run_attempt']) is int and payload['run_attempt'] == 1,
          'GORICAL_PACE_LATE_RESULT_PAYLOAD')
    run_id, head = payload['run_id'], payload['head_sha']
    started, finished = _late_result_writer_window(client, run_id, head, now)
    midnight = datetime.combine(now.date(), time(), JST)
    index = official.fetch_partial_head(repo, with_ancestry=True)
    store = official.RecordStore(repo, day, index_commit=index)
    for revisions in store.index['results'].values():
        for row in revisions:
            if row['producer_run_id'] == str(run_id) and row['producer_commit'] == head:
                observed = clock(row['observed_at'])
                if max(started, midnight) <= observed <= now and observed < finished + timedelta(seconds=1):
                    store.read_cipher(row)
                    return index
    return None


def _official_scope_paths(fit_day, today):
    first = fit_day - timedelta(days=LOOKBACK_DAYS)
    return [f'{prefix}/{first + timedelta(days=offset)}'
            for prefix in (official.ROOT, archive.ROOT) for offset in range((today - first).days)]


def _official_scope(repo, pin, fit_day, today):
    paths = _official_scope_paths(fit_day, today)
    return archive._cmd(repo, '--no-replace-objects', 'ls-tree', '--full-tree', pin, '--', *paths)[1]


def _late_appended_results(before, after, cutoff):
    """Return a suffix of post-window additions from an otherwise identical index."""
    if {key: value for key, value in before.items() if key != 'results'} != {
            key: value for key, value in after.items() if key != 'results'}:
        return ()
    old, new = before['results'], after['results']
    if any(new.get(race, ())[:len(prior)] != prior for race, prior in old.items()):
        return ()
    appended = [row for race, revisions in new.items() for row in revisions[len(old.get(race, ())):]]
    if any(clock(row['observed_at']) < cutoff for row in appended):
        return ()
    return appended


def _only_late_result_appends(repo, previous, current, fit_day, today):
    status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', previous, current, okay=True)
    if status != 0:
        return False
    paths = _official_scope_paths(fit_day, today)
    cutoff = datetime.combine(today, time(), JST)
    _, delta = archive._cmd(repo, '--no-replace-objects', 'diff-tree', '--no-commit-id', '--name-status', '-r',
                            '--no-renames', previous, current, '--', *paths)
    changed = set(delta.splitlines())
    expected = set()
    late_receipts = []
    for folder in paths:
        index_update = f'M\t{folder}/index.json'
        if not folder.startswith(official.ROOT + '/') or index_update not in changed:
            continue
        day = folder.rsplit('/', 1)[-1]
        before = official.RecordStore(repo, day, index_commit=previous).index
        after = official.RecordStore(repo, day, index_commit=current)
        appended = _late_appended_results(before, after.index, cutoff)
        if not appended:
            return False
        result_changes = {f"A\t{folder}/{row['evidence_sha256']}.sealed.json" for row in appended}
        if len(result_changes) != len(appended):
            return False
        expected.add(index_update)
        expected.update(result_changes)
        late_receipts.extend((after, row) for row in appended)
    if changed != expected or not 0 < len(late_receipts) <= MAX_LATE_APPEND_READBACKS:
        return False
    for store, row in late_receipts:
        store.read_cipher(row)
    return True


def _coverage_releases_compatible(repo, previous_head, head):
    if not all(type(sha) is str and archive.COMMIT.fullmatch(sha) for sha in (previous_head, head)):
        return False
    safe_git = ('--no-replace-objects', '--no-lazy-fetch')
    ancestor = (*safe_git, 'merge-base', '--is-ancestor', previous_head, head)
    if archive._cmd(repo, *ancestor, okay=True, timeout=5)[0]:
        if archive._cmd(repo, *safe_git, 'rev-parse', '--is-shallow-repository', timeout=5)[1] != 'true':
            return False
        # Checkout has no persisted credentials. Fetch only bounded history of the trusted release,
        # without moving branch refs or searching/fetching any untrusted SHA from the run list.
        archive._cmd(repo, *safe_git, 'fetch', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head',
                     '--filter=blob:none', f'--deepen={RELEASE_HISTORY_DEPTH}', RELEASE_REMOTE, head, timeout=12)
        if archive._cmd(repo, *ancestor, okay=True, timeout=5)[0]:
            return False
    _, delta = archive._cmd(repo, *safe_git, 'diff-tree', '--no-commit-id', '--raw', '--no-abbrev',
                            '--no-renames', '-r', '-z', previous_head, head, '--', timeout=8)
    if not delta:
        return True
    fields = delta.split('\0', 2 * MAX_RELEASE_DIFF_PATHS + 1)
    if fields[-1] or len(fields) % 2 != 1 or len(fields) > 2 * MAX_RELEASE_DIFF_PATHS + 1:
        return False
    for metadata, path in zip(fields[:-1:2], fields[1::2]):
        regular_file = re.fullmatch(r':(?:100644|000000) (?:100644|000000) [0-9a-f]{40} [0-9a-f]{40} [AMD]',
                                    metadata)
        isolated = path in PACE_ISOLATED_PATHS or re.fullmatch(r'tests/test_[a-z0-9_]+\.py', path)
        editorial_addition = metadata.endswith(' A') and EDITORIAL_REGISTRATION.fullmatch(path)
        if not (regular_file and (isolated or editorial_addition)):
            return False
    return True


def _completed_rolling_pins(client, head, current_id, now, fit_day, evaluation_days):
    history = client.json(RUNS)
    rows, total = history.get('workflow_runs'), history.get('total_count')
    _need(type(rows) is list and type(total) is int and len(rows) == min(100, total)
          and all(type(row) is dict for row in rows), 'GORICAL_PACE_HISTORY')
    dated = [(clock(row['created_at']), row) for row in rows]
    today = now.date()
    _need(total <= len(dated) or min(at for at, _ in dated).astimezone(JST).date() < today,
          'GORICAL_PACE_HISTORY_INCOMPLETE')
    recent = sorted(dated, key=lambda item: item[0], reverse=True)
    comparable = [row for at, row in recent if at <= now and at.astimezone(JST).date() == today
                  and row.get('id') != current_id and type(row.get('head_sha')) is str
                  and archive.COMMIT.fullmatch(row['head_sha'])
                  and row.get('head_branch') == 'main' and row.get('event') in EVENTS
                  and row.get('status') == 'completed' and row.get('conclusion') == 'success']
    same_release = (row for row in comparable if row['head_sha'] == head)
    earlier_release = (row for row in comparable if row['head_sha'] != head)
    for row in chain(islice(same_release, MAX_PRIOR_PROOFS), islice(earlier_release, MAX_PRIOR_RELEASE_PROOFS)):
        producer_head = row['head_sha']
        proof = read_pace_evidence(client, str(row['id']), str(row['run_attempt']), producer_head)
        if proof is None:
            continue
        report = proof['report']
        bound = report.get('paired_races_upper_bound')
        closed_shortfall = (report['state'] == COVERAGE_HOLD
                            and type(bound) is int and 0 <= bound < EVALUATION_MIN_RACES)
        closed_verdict = producer_head == head and report['state'] in CLOSED_VERDICTS
        if (report['kind'] == 'verdict' and (closed_verdict or closed_shortfall)
                and report['missing_days'] == [] and report['fit_day'] == fit_day.isoformat()
                and report['evaluation_days'] == evaluation_days):
            yield report['official_index_commit'], report['state'], producer_head


def automatic_pace_decision(repo, client, env, *, now):
    now = now.astimezone(JST)
    event = env['GITHUB_EVENT_NAME']
    _need(event in ('schedule', 'repository_dispatch'), 'GORICAL_PACE_AUTOMATIC_EVENT')
    current = None
    if event == 'repository_dispatch':
        if not in_recovery_window(now):
            return 'SKIP_SOURCE_NOTICE_OUTSIDE_NIGHT'
        notice = _dispatch_event(env)
        if notice.get('action') == LATE_RESULT_NOTICE:
            current = _late_result_archive(repo, client, env, notice, now)
            if current is None:
                return 'SKIP_NO_LATE_OFFICIAL_RESULT'
        else:
            if now.hour == 0:
                return 'SKIP_SOURCE_NOTICE_OUTSIDE_NIGHT'
            verify_official_source_ready(client, env, now=now)
    head, run_id = env['GITHUB_SHA'], env['GITHUB_RUN_ID']
    _need(archive.COMMIT.fullmatch(head) and re.fullmatch(r'[1-9][0-9]{0,17}', run_id),
          'GORICAL_PACE_AUTOMATIC_IDENTITY')
    today = now.date()
    fit_day = today - timedelta(days=5)
    dates = [(fit_day + timedelta(days=offset)).isoformat() for offset in range(1, 5)]
    try:
        current_scope = None
        for pin, state, producer_head in _completed_rolling_pins(client, head, int(run_id), now, fit_day, dates):
            if current_scope is None:
                if current is None:
                    current = official.fetch_partial_head(repo, with_ancestry=True)
                current_scope = _official_scope(repo, current, fit_day, today)
            if current_scope == _official_scope(repo, pin, fit_day, today):
                if producer_head == head or (current_scope and _coverage_releases_compatible(repo, producer_head, head)):
                    return 'SKIP_IDENTICAL_CLOSED_PACE_WINDOW'
                # An incompatible release must compute. Do not deepen the checkout for further runs.
                return READY
            # A coverage hold is eligible for another evaluation whenever its official inputs change.
            if state in CLOSED_VERDICTS and _only_late_result_appends(repo, pin, current, fit_day, today):
                return 'SKIP_IDENTICAL_CLOSED_PACE_WINDOW'
    except (KeyError, ValueError, TypeError, OSError, OverflowError):
        return READY_UNVERIFIED
    return READY


def main():
    try:
        _need(all(os.getenv(key) == value for key, value in RUNTIME.items()) and os.getenv('GITHUB_TOKEN'),
              'GORICAL_PACE_AUTOMATIC_RUNTIME')
        repo = Path(os.environ['GITHUB_WORKSPACE']).resolve()
        _need(archive._cmd(repo, 'rev-parse', '--verify', 'HEAD')[1] == os.environ['GITHUB_SHA'],
              'GORICAL_PACE_AUTOMATIC_CHECKOUT')
        decision = automatic_pace_decision(repo, GitHubEvidenceClient(), os.environ, now=datetime.now(timezone.utc))
        with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
            print(f'ready={"true" if decision in (READY, READY_UNVERIFIED) else "false"}', file=output)
        print(decision)
    except (KeyError, ValueError, TypeError, OSError, OverflowError) as error:
        print(f'GORICAL_PACE_AUTOMATIC_HELD {type(error).__name__}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
