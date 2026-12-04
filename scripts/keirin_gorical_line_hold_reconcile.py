"""Recover missed prospective line-hold outcomes into the existing encrypted Git history."""

from argparse import ArgumentParser
from datetime import datetime, timedelta, timezone
from functools import cache
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai import keirin_official_run_history as codec
from race_ai.gorical import line_hold_archive as keeper
from race_ai.gorical import score_privacy as privacy
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, digest
from scripts.keirin_dt_r1_line_hold_settle import RESULT_REF
from scripts.keirin_gorical_line_hold_prospective_outcomes import _owner_key, _score
from scripts.keirin_gorical_line_hold_result_plan import reconciliation_candidates
from scripts.keirin_gorical_line_hold_retain import _verify_event as _verify_retention
from scripts.keirin_gorical_nightly_admission import NIGHTLY_SOURCE
from scripts.keirin_gorical_score import GENUINE_RUNTIME, _verify_event as _verify_score_event


PREFIX = f'{keeper.PREFIX}-outcomes'
RESULT_TRACKING = 'refs/remotes/origin/' + RESULT_REF.removeprefix('refs/heads/')
SCHEMA = 'GORICAL_LINE_HOLD_OUTCOME_HISTORY_V1'
RECOVERY_DAYS = 7
PRIOR_PUBLIC_REVISIONS = 96
_ENTRY = {'result_commit', 'state_sha256', 'report_sha256', 'metrics_cipher_sha256'}
_SCOPE = privacy.OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE


def _need(condition, reason):
    if not condition:
        raise ValueError('GORICAL_LINE_HOLD_RECONCILIATION_' + reason)


def _json(value):
    return (json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':')) + '\n').encode()


def _paths(day, origin, result):
    base = f'{PREFIX}/{day}/{origin}/{result}'
    return f'{base}.summary.json', f'{base}.sealed.json'


def _index_at(repo, pin, day):
    empty = dict(schema=SCHEMA, day_jst=day, origins={})
    path = f'{PREFIX}/{day}/index.json'
    raw = archive.read_blob_bytes(repo, pin, path, max_bytes=524_288)
    if raw is None:
        return empty
    index = json.loads(raw)
    _need(type(index) is dict and index.keys() == empty.keys() and index.get('schema') == SCHEMA
          and index.get('day_jst') == day and type(index['origins']) is dict
          and len(index['origins']) <= official.MAX_RACES, 'INDEX')
    for origin, entry in index['origins'].items():
        _need(archive.RUN.fullmatch(origin) and type(entry) is dict and entry.keys() == _ENTRY
              and type(entry['result_commit']) is str and archive.COMMIT.fullmatch(entry['result_commit'])
              and all(type(entry[key]) is str and archive.SHA.fullmatch(entry[key])
                      for key in _ENTRY - {'result_commit'}), 'INDEX_ENTRY')
    return index


def _checked_metrics(day, origin, entry, summary, cipher):
    _need(type(summary) is bytes and len(summary) < 32_768
          and type(cipher) is bytes and len(cipher) < codec.MAX_CIPHER_BYTES
          and sha256(summary).hexdigest() == entry['report_sha256']
          and sha256(cipher).hexdigest() == entry['metrics_cipher_sha256'], 'OUTCOME_BYTES')
    report = json.loads(summary)
    _need(type(report) is dict, 'OUTCOME_REPORT')
    binding = {name: value for name, value in report.items()
               if name not in ('evidence_sha256', 'metrics_cipher_sha256')}
    evidence = digest(binding)
    _need((report.get('day_jst'), report.get('origin_run_id'), report.get('result_commit'))
          == (day, origin, entry['result_commit']) and report.get('evidence_sha256') == evidence
          and report.get('metrics_cipher_sha256') == entry['metrics_cipher_sha256'], 'OUTCOME_BINDING')
    privacy.check_score_metrics(cipher, day, report_ref=evidence, scope=_SCOPE)
    return evidence


def _fetch_results(repo):
    archive._cmd(repo, 'fetch', '--no-tags', '--filter=blob:none', '--no-recurse-submodules',
                 'origin', f'{RESULT_REF}:{RESULT_TRACKING}')
    result = archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', f'{RESULT_TRACKING}^{{commit}}')[1]
    _need(archive.COMMIT.fullmatch(result), 'RESULT_REF')
    return result


def _ancestor(repo, older, newer, reason):
    if older != newer:
        status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', older, newer, okay=True)
        _need(status == 0, reason)


def _existing(repo, pin, day, origin, entry):
    summary, sealed = _paths(day, origin, entry['result_commit'])
    parts = (archive.read_blob_bytes(repo, pin, summary, max_bytes=32_768),
             archive.read_blob_bytes(repo, pin, sealed, max_bytes=codec.MAX_CIPHER_BYTES))
    _checked_metrics(day, origin, entry, *parts)


def _previous_matches(repo, pin, result, day, now, wanted):
    # Limit the walk to authentic public state revisions for this race day.
    _, log = archive._cmd(repo, '--no-replace-objects', 'log', '--first-parent',
                          f'--max-count={PRIOR_PUBLIC_REVISIONS}', '--format=%H', result, '--',
                          f'results/{day}.json', f'rosters/{day}.json')
    seen = set()
    for earlier in log.splitlines():
        if earlier == result:
            continue
        previous = reconciliation_candidates(repo, pin, earlier, day, now=now)
        for origin in sorted(wanted & previous.keys(), key=int):
            revision = previous[origin]
            pair = origin, revision.state_sha256
            if revision.matched and pair not in seen:
                seen.add(pair)
                yield origin, earlier, revision.state_sha256


def _outcome(repo, pin, day, origin, result, state_sha, folder, private):
    summary_path, cipher_path = _paths(day, origin, result)
    output = Path(folder) / f'{origin}.{result}.sealed.json'
    args = SimpleNamespace(repo=repo, day=day, archive_commit=pin, origin_run_id=origin,
                           result_commit=result, sealed_metrics=output)
    report = _score(args, private)
    scored = report.get('scored_races')
    _need(type(scored) is int and 0 <= scored <= official.MAX_RACES, 'SCORE_COUNT')
    summary, cipher = _json(report), output.read_bytes()
    entry = dict(result_commit=result, state_sha256=state_sha, report_sha256=sha256(summary).hexdigest(),
                 metrics_cipher_sha256=sha256(cipher).hexdigest())
    evidence = _checked_metrics(day, origin, entry, summary, cipher)
    privacy.open_score_metrics(cipher, private, day, report_ref=evidence, scope=_SCOPE)
    return entry, {summary_path: summary, cipher_path: cipher}, scored


def _reconcile_day(repo, pin, day, result, now, read_private, *, origin_run, synthetic_local):
    for _ in range(3):
        index = _index_at(repo, pin, day)
        candidates = reconciliation_candidates(repo, pin, result, day, now=now)
        _need(index['origins'].keys() <= candidates.keys(), 'RETAINED_ORIGIN_MISSING')
        if origin_run is not None:
            _need(origin_run in candidates, 'RETAINED_ORIGIN_MISSING')
            candidates = {origin_run: candidates[origin_run]}
        files = {}
        unresolved = {}
        with TemporaryDirectory(prefix='gorical-line-hold-reconcile-') as folder:
            for origin, revision in candidates.items():
                prior = index['origins'].get(origin)
                if prior is not None:
                    _ancestor(repo, prior['result_commit'], result, 'RESULT_HISTORY_REGRESSION')
                    _existing(repo, pin, day, origin, prior)
                    if revision.state_sha256 == prior['state_sha256']:
                        continue
                    _need(prior['result_commit'] != result, 'RESULT_REVISION_UNCHANGED')
                elif not revision.matched:
                    if revision.cutoff_passed:
                        unresolved[origin] = None
                    continue
                entry, pending, scored = _outcome(
                    repo, pin, day, origin, result, revision.state_sha256, folder, read_private())
                if not scored and prior is None:
                    unresolved[origin] = (entry, pending)
                    continue
                files.update(pending)
                index['origins'][origin] = entry
            history = _previous_matches(repo, pin, result, day, now, unresolved.keys()) if unresolved else ()
            for origin, earlier, state_sha in history:
                if origin not in unresolved:
                    continue
                private = read_private()
                _, old_files, confirmed = _outcome(repo, pin, day, origin, earlier, state_sha, folder, private)
                if not confirmed:
                    continue
                current = unresolved.pop(origin)
                if current is None:
                    state_sha = candidates[origin].state_sha256
                    entry, pending, _ = _outcome(repo, pin, day, origin, result, state_sha, folder, private)
                else:
                    entry, pending = current
                files.update(old_files)
                files.update(pending)
                index['origins'][origin] = entry
                if not unresolved:
                    break
        if not files:
            return pin, 0
        n = len(files) // 2
        index_path = f'{PREFIX}/{day}/index.json'
        files[index_path] = _json(index)
        status, saved = archive._push_archive_files(repo, pin, files, 'archive(keirin): reconcile GORICAL line-hold outcomes',
                                                    replace_path=index_path)
        tip = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        if status == 0:
            _ancestor(repo, saved, tip, 'ARCHIVE_WRITE_LINEAGE')
            _need(all(archive.read_blob_bytes(repo, saved, path, max_bytes=codec.MAX_CIPHER_BYTES) == raw
                      for path, raw in files.items()), 'ARCHIVE_READBACK')
            return tip, n
        _need(pin != tip, 'ARCHIVE_PUSH_FAILED')
        pin = tip
    raise ValueError('GORICAL_LINE_HOLD_RECONCILIATION_CONCURRENT_WRITES')


def reconcile(repo, *, now, read_private, origin_run=None, synthetic_local=False):
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    pin = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
    if origin_run is None:
        today = now.astimezone(RACE_TIMEZONE).date()
        days = [(today - timedelta(days=offset)).isoformat() for offset in range(RECOVERY_DAYS)]
        days = [day for day in days if keeper.retained_slots(repo, pin, day)]
    else:
        origin = keeper._read_at(repo, pin, origin_run)
        _need(origin is not None, 'ORIGIN_MISSING')
        days = [checked_day(origin['day_jst']).isoformat()]
    result = _fetch_results(repo) if days else None
    read_private = cache(read_private)
    written = 0
    for day in days:
        pin, count = _reconcile_day(repo, pin, day, result, now, read_private, origin_run=origin_run,
                                    synthetic_local=synthetic_local)
        written += count
    return dict(schema=SCHEMA, days_checked=len(days), outcomes_written=written, result_commit=result,
                archive_commit=pin, provider_source_requests=0)


def _runtime(repo, run, source_sha, now):
    context = dict(GENUINE_RUNTIME, RUNNER_ENVIRONMENT='github-hosted', GITHUB_SERVER_URL='https://github.com',
                   GITHUB_RUN_ATTEMPT='1')
    _need(all(os.getenv(key) == value for key, value in context.items()), 'RUNTIME')
    head = os.getenv('GITHUB_SHA', '')
    _need(repo.resolve() == Path(os.environ['GITHUB_WORKSPACE']).resolve() and archive.COMMIT.fullmatch(head)
          and archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1] == head, 'CHECKOUT')
    name = os.getenv('GITHUB_EVENT_NAME')
    if name == 'schedule' or os.getenv(NIGHTLY_SOURCE):
        _need(not run and not source_sha, 'SCHEDULE_SCOPE')
        _verify_score_event(now)
        return
    _need(name in ('workflow_dispatch', 'workflow_run') and archive.RUN.fullmatch(run)
          and archive.COMMIT.fullmatch(source_sha), 'RETENTION_SCOPE')
    _verify_retention(run, source_sha)
    _ancestor(repo, source_sha, head, 'SOURCE_ANCESTRY')


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--origin-run', default='')
    parser.add_argument('--source-sha', default='')
    args = parser.parse_args()
    try:
        now = datetime.now(timezone.utc)
        _runtime(args.repo, args.origin_run, args.source_sha, now)
        report = reconcile(args.repo, now=now, read_private=_owner_key, origin_run=args.origin_run or None)
        print(json.dumps(report, sort_keys=True, allow_nan=False))
        return 0
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        label = str(error) if str(error).startswith('GORICAL_LINE_HOLD_RECONCILIATION_') else type(error).__name__
        print(json.dumps(dict(state='GORICAL_LINE_HOLD_RECONCILIATION_HELD', error=label)))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
