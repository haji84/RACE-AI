"""Score enrolled DT-R1 Site originals when a public result snapshot changes."""

from argparse import ArgumentParser
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from race_ai import keirin_nationwide_cipher_history as git
from race_ai import keirin_public_forecasts as public
from research.chatgpt_dt_r1 import public_shortlists
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, checked_sha
from scripts import keirin_dt_r1_note_settle as settle
from scripts.keirin_dt_r1_line_hold_settle import RESULT_REF
from scripts.keirin_official_nationwide_continuation import WATCH_WORKFLOW, now_utc


SCHEMA = 'DT_R1_NOTE_AUTO_SCORE_V1'
PUBLISHER_PATH = '.github/workflows/keirin-public-site-results.yml'
ENROLLMENT = Path('config/keirin-dt-r1-note-score.json')


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def source_run(payload):
    run = payload.get('workflow_run')
    _require(type(run) is dict and all(type(run.get(key)) is dict for key in ('repository', 'head_repository')),
             'UNTRUSTED_PUBLIC_RESULT_RUN')
    repo = dict(full_name=git.REPO, id=int(git.REPO_ID))
    event = run.get('event')
    _require(payload.get('action') == 'completed' and type(run.get('id')) is int and run['id'] > 0
             and run.get('path') == PUBLISHER_PATH and run.get('head_branch') == 'main'
             and type(run.get('head_sha')) is str and git.COMMIT.fullmatch(run['head_sha'])
             and run.get('status') == 'completed'
             and run.get('conclusion') == 'success'
             and all(all(run[key].get(k) == v for k, v in repo.items())
                     for key in ('repository', 'head_repository'))
             and (event in ('schedule', 'workflow_dispatch')
                  or event == 'repository_dispatch' and run.get('actor', {}).get('id') == 41898282),
             'UNTRUSTED_PUBLIC_RESULT_RUN')
    return run['id']


def enrolled(path, now):
    records = public._json(path.read_bytes())
    _require(type(records) is dict and len(records) <= 366, 'INVALID_NOTE_SCORE_ENROLLMENT')
    today = now.astimezone(RACE_TIMEZONE).date()
    days = []
    for day, producer in records.items():
        race_day = checked_day(day)
        selector = settle._SELECTOR.fullmatch(producer) if type(producer) is str else None
        _require(selector is not None and selector.group(2) is not None, 'INVALID_NOTE_SCORE_PRODUCER')
        if race_day <= today:
            days.append((day, producer))
    return sorted(days, reverse=True)


def _snapshot(repo, days):
    git._cmd(repo, 'fetch', '--no-tags', '--depth=1', '--filter=blob:none', '--no-recurse-submodules', 'origin', RESULT_REF)
    pin = git._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'FETCH_HEAD^{commit}')[1]
    settle._commit(pin)
    snapshots = {}
    for day, _ in days:
        # Compare Git object identities before reading any result contents.
        paths = [f'{kind}/{day}.json' for kind in ('rosters', 'results')]
        rows = git._cmd(repo, '--no-replace-objects', 'ls-tree', pin, '--', *paths)[1].splitlines()
        blobs = {}
        for row in rows:
            header, path = row.split('\t')
            mode, kind, blob = header.split()
            _require(path in paths and path not in blobs and mode == '100644' and kind == 'blob',
                     'INVALID_NOTE_SCORE_RESULT_TREE')
            blobs[path] = settle._commit(blob)
        snapshots[day] = tuple(blobs[path] for path in paths) if len(blobs) == len(paths) else ()
    return pin, snapshots


def _previous(store, parent, path, day):
    _require(parent is not None, 'NOTE_SCORE_STATE_BRANCH_REQUIRED')
    store.fetch(parent)
    raw = store.read_previous(parent, path)
    if raw is None:
        return None
    previous = public._json(raw)
    _require(previous.get('schema') == SCHEMA and previous.get('day_jst') == day,
             'NOTE_SCORE_STATE_UNVERIFIED')
    return previous


def _same_input(previous, producer, blobs):
    return previous is not None and (previous['producer'], previous['result_blobs']) == (producer, list(blobs))


def _publish(store, path, record):
    for attempt in range(2):
        parent = store.head()
        previous = _previous(store, parent, path, record['day_jst'])
        if _same_input(previous, record['producer'], record['result_blobs']):
            return parent
        commit, raw = public._commit_projection(store, parent, path, record)
        try:
            public._push_projection(store, parent, path, commit, raw)
            return commit
        except ValueError:
            if attempt or store.head() == parent:
                raise


def score_snapshot(store, *, day, producer, pin, blobs, parent_run_id, replay, publish=_publish):
    path = f'measurements/dt-r1-note-score-{day}.json'
    base = dict(schema=SCHEMA, day_jst=day, producer=producer, result_blobs=list(blobs),
                trigger_run_id=parent_run_id, result_snapshot_commit=pin)
    if not blobs:
        return dict(base, state='DT_R1_NOTE_AUTO_SCORE_WAIT_PUBLIC_SNAPSHOT')
    if _same_input(_previous(store, store.head(), path, day), producer, blobs):
        return dict(base, state='DT_R1_NOTE_AUTO_SCORE_UNCHANGED')

    report = replay(day, producer, pin)
    expected_run, expected_attempt = producer.split('@')
    _require(report.get('schema') == settle.SCHEMA and report.get('day_jst') == day
             and report.get('result_snapshot_commit') == pin and report.get('producer_run_id') == expected_run
             and report.get('producer_run_attempt') == int(expected_attempt)
             and report.get('result_snapshot_read') is True and report.get('production_promoted') is False
             and all(report.get(key) == 0 for key in ('provider_source_requests', 'state_writes',
                                                      'target_result_reads_before_readback')),
             'NOTE_SCORE_REPLAY_BINDING_MISMATCH')
    _require(report['state'] in ('DT_R1_NOTE_ORIGINALS_SCORED', 'DT_R1_NOTE_ORIGINALS_WAIT_PUBLIC_RESULTS'),
             'NOTE_SCORE_REPLAY_STATE')
    metrics = report['metrics']
    matched = metrics['common_scorable']
    n = report['readback_forecasts']
    states = {state: metrics['result_states'].get(state, 0) for state in (
        'matched', 'missing', 'pending', 'held', 'malformed', 'roster_unverified')}
    tri, exacta, adaptive = metrics['trifecta']['1']['hits'], metrics['exacta']['1']['hits'], metrics['adaptive_trifecta']
    counts = (matched, n, tri, exacta, adaptive['hits'], adaptive['scored_points'], *states.values())
    _require(all(type(value) is int and 0 <= value <= 12 * public_shortlists.MAX_RACES for value in counts)
             and 0 < n <= public_shortlists.MAX_RACES and n == sum(states.values()) and matched == states['matched']
             and max(tri, exacta, adaptive['hits']) <= matched <= n
             and matched <= adaptive['scored_points'] <= 12 * matched, 'NOTE_SCORE_INVALID_COUNTS')
    record = dict(base, state=report['state'], score_run_id=int(report['reader_run_id']),
        reader_code_commit=settle._commit(report['reader_code_commit']),
        archive_commit=settle._commit(report['archive_commit']), result_states=states,
        result_snapshot_sha256=checked_sha(report['result_snapshot_sha256']),
        roster_snapshot_sha256=checked_sha(report['roster_snapshot_sha256']),
        origin_cipher_set_sha256=checked_sha(report['origin_cipher_set_sha256']),
        model_sha256=checked_sha(report['model_sha256']), scope='KDREAMS_NETKEIRIN_POST_CUTOFF_CORROBORATION',
        readback_forecasts=n, matched=matched, trifecta_one_hits=tri, exacta_one_hits=exacta,
        adaptive_hits=adaptive['hits'], adaptive_points=adaptive['scored_points'],
        provider_source_requests=0, new_forecasts=0, production_promoted=False)
    return dict(record, published_commit=publish(store, path, record))


def run(repo, private_root, owner_public_pem, owner_private_pem):
    env = os.environ
    _require(env.get('GITHUB_REPOSITORY') == git.REPO and env.get('GITHUB_REPOSITORY_ID') == git.REPO_ID
             and env.get('GITHUB_ACTIONS') == 'true' and env.get('GITHUB_REF_PROTECTED') == 'true'
             and env.get('GITHUB_WORKFLOW_REF') == WATCH_WORKFLOW and env.get('GITHUB_JOB') == 'observe-results'
             and env.get('GITHUB_REF') == 'refs/heads/main'
             and env.get('GITHUB_SHA') == git._cmd(repo, 'rev-parse', 'HEAD')[1], 'NOTE_SCORE_PROTECTED_MAIN_REQUIRED')
    event = env['GITHUB_EVENT_NAME']
    _require(event in ('workflow_run', 'workflow_dispatch'), 'INVALID_NOTE_SCORE_EVENT')
    event_body = public._json(Path(env['GITHUB_EVENT_PATH']).read_bytes())
    if event == 'workflow_run':
        parent = source_run(event_body)
    else:
        _require(event_body.get('inputs', {}).get('mode') == 'dt-r1-note-score-auto', 'INVALID_NOTE_SCORE_MODE')
        parent = None
    days = enrolled(repo / ENROLLMENT, now_utc())
    if not days:
        return {'schema': SCHEMA, 'state': 'DT_R1_NOTE_AUTO_SCORE_NO_ACTIVE_ENROLLMENT'}

    store = public.PublicForecastGit(repo)
    with TemporaryDirectory(prefix='dt-r1-note-result-tree-', dir=private_root) as folder:
        result_repo = Path(folder)
        git._cmd(result_repo, 'init', '--quiet', '--template=')
        git._cmd(result_repo, 'remote', 'add', 'origin', 'https://github.com/' + git.REPO + '.git')
        git._cmd(result_repo, 'config', '--local', 'remote.origin.promisor', 'true')
        git._cmd(result_repo, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        pin, snapshots = _snapshot(result_repo, days)

        def replay(day, producer, pin):
            return settle.run(repo=repo, private_root=private_root, owner_public_pem=owner_public_pem,
                owner_private_pem=owner_private_pem, day=day, producer_run=producer,
                score_public=True, pinned_results=(result_repo, pin))

        for day, producer in days:
            report = score_snapshot(store, day=day, producer=producer, pin=pin, blobs=snapshots[day],
                                    parent_run_id=parent, replay=replay)
            if 'published_commit' in report:
                return report
    return {'schema': SCHEMA, 'state': 'DT_R1_NOTE_AUTO_SCORE_NO_NEW_SNAPSHOT',
            'active_enrollments': len(days), 'trigger_run_id': parent, 'result_snapshot_commit': pin}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--private-root', required=True, type=Path)
    parser.add_argument('--owner-public-pem', required=True, type=Path)
    args = parser.parse_args()
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(args), owner_private_pem=private)
    except (ValueError, OSError, TypeError, KeyError, subprocess.SubprocessError) as err:
        reason = str(err)
        if not reason.isascii() or len(reason) > 120 or not reason.replace('_', '').isalnum() or not reason.isupper():
            reason = 'NOTE_SCORE_AUTO_UNVERIFIED'
        print(json.dumps({'schema': SCHEMA, 'state': 'HOLD_DT_R1_NOTE_AUTO_SCORE', 'reason': reason}))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
