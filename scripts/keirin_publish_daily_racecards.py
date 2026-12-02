"""Publish today's four-model, result-unread racecards on the canonical GitHub job."""
import argparse
from base64 import b64decode
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from subprocess import SubprocessError
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_note_feed as feed
from race_ai import keirin_public_forecast_updates as updates
from race_ai import keirin_public_forecasts as public
from race_ai import keirin_secondary_result_consensus as consensus
from scripts import keirin_capture_public_two_sources as capture
from scripts import keirin_public_site_results as results


ARMS = ('a', 'b', 'dt-r1', 'gorione')
LANE = 'racecard-forecasts'
PAUSE_PATH = 'results/provider-pause.json'
CONTEST_CAPTURE_SCHEMA = 'RACE_AI_KEIRIN_PUBLIC_CONTEST_CAPTURE_V1'
CONTEST_CAPTURE_LIMIT = 2
CONTEST_CAPTURE_INTERVAL = timedelta(minutes=15)
OWNER_SECRET = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
REPO = 'haji84/RACE-AI'
WORKFLOW = '.github/workflows/keirin-public-site-results.yml'


class ResultsGit(feed.NoteFeedGit):
    ref = 'state/keirin-public-results'
    commit_message = b'Preserve public KEIRIN source pause\n'

    def read_public(self, head, path, limit):
        return archive.read_blob_bytes(self.repo, head, path, max_bytes=limit)


def utcnow():
    return datetime.now(timezone.utc)


def race_day(now):
    local = now.astimezone(results.JST)
    # The existing 00:10–00:55 JST runs are the previous race day's last sweep.
    return (local.date() - timedelta(days=int(local.hour == 0))).isoformat()


def gh_runtime(env, repo, forecast, *, operation):
    jobs = {'probe': 'publish-public-site-results', 'capture': 'publish-protected-daily-racecards',
            'odds': 'publish-public-site-measurements'}
    public.need(operation in jobs, 'DAILY_RACECARD_CANONICAL_RUNTIME')
    event = env.get('GITHUB_EVENT_NAME')
    public_refresh = (operation in ('probe', 'odds') and event == 'repository_dispatch' and
                      env.get('GITHUB_ACTOR_ID') == '41898282')
    expected = {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': REPO, 'GITHUB_REPOSITORY_ID': '1416489937',
                'GITHUB_REF': 'refs/heads/main', 'GITHUB_WORKFLOW_REF': f'{REPO}/{WORKFLOW}@refs/heads/main',
                'GITHUB_JOB': jobs[operation], 'GITHUB_WORKSPACE': str(repo)}
    public.need(all(env.get(k) == v for k, v in expected.items()) and
                (event in ('schedule', 'workflow_dispatch') or public_refresh),
                'DAILY_RACECARD_CANONICAL_RUNTIME')
    public.need(forecast.run(['rev-parse', 'HEAD']).decode().strip() == env.get('GITHUB_SHA'),
                'DAILY_RACECARD_CHECKOUT')


def forecasts_for(store, day):
    head = store.head()
    public.need(head is not None, 'DAILY_RACECARD_FORECAST_STATE_MISSING')
    store.run(['fetch', '--no-tags', '--depth=1', store.remote, head])
    registry = store.read_previous(head, f'forecasts/{day}.json')
    packet = public.checked(public._json(registry)) if registry is not None else None
    public.need(packet is None or packet['day'] == day, 'DAILY_RACECARD_REGISTRY_DAY')
    current = store.read_previous(head, f'{LANE}/{day}.json')
    return registry, packet, current


def counts(packet):
    rows = (packet or {}).get('races', [])
    return {'published_races': len(rows), 'arm_counts': {
        arm: sum(bool(row['models'][arm]['trifecta']) for row in rows) for arm in ARMS},
        'exacta_arm_counts': {arm: sum(bool(row['models'][arm]['exacta']) for row in rows) for arm in ARMS},
        'postcutoff_races': sum(public.when(row['generated_at']) >= public.when(row['cutoff_at']) for row in rows)}


def previous_rows(raw, day, registry, check):
    packet = check(public._json(raw)) if raw is not None else None
    rows = {row['race_id']: row for row in (packet or {}).get('races', [])}
    public.need(packet is None or (packet['day'] == day and rows.keys() <= registry.keys()),
                'DAILY_RACECARD_PRIOR_REGISTRY')
    return packet, rows


def _contest_rechecks(store, head, day, targets, now, *, reserve):
    if not targets:
        return {}
    path = f'measurements/contest-capture-{day}.json'
    raw = store.read_previous(head, path)
    history = {}
    if raw is not None:
        packet = public._json(raw)
        public.need(set(packet) == {'schema', 'day', 'races'} and packet['schema'] == CONTEST_CAPTURE_SCHEMA and
                    packet['day'] == day and type(packet['races']) is list and
                    len(packet['races']) <= public.official.MAX_RACES, 'CONTEST_CAPTURE_STATE')
        for record in packet['races']:
            public.need(set(record) == {'race_id', 'attempts', 'attempted_at'} and
                        type(record['attempts']) is int and 1 <= record['attempts'] <= CONTEST_CAPTURE_LIMIT and
                        public.when(record['attempted_at']) <= now and record['race_id'] not in history,
                        'CONTEST_CAPTURE_RECEIPT')
            history[record['race_id']] = record
        public.official._ids(list(history), day)
    due = {}
    for rid, row in targets.items():
        record = history.get(rid)
        if record and (record['attempts'] >= CONTEST_CAPTURE_LIMIT or
                       now - public.when(record['attempted_at']) < CONTEST_CAPTURE_INTERVAL):
            continue
        due[rid] = row
        if reserve:
            history[rid] = dict(race_id=rid, attempts=1 + record['attempts'] if record else 1, attempted_at=now.isoformat())
    if reserve and due:
        packet = dict(schema=CONTEST_CAPTURE_SCHEMA, day=day, races=[history[rid] for rid in sorted(history)])
        commit, raw = public._commit_projection(store, head, path, packet)
        public._push_projection(store, head, path, commit, raw)
    return due


def pending_contests(store, day, registered, seen, now, *, reserve=False):
    possible = [row for rid, row in seen.items() if registered[rid]['status'] == 'pending' and
                not any(row['models']['b'].values()) and
                public.when(row['cutoff_at']) - now >= updates.CONTEST_WRITE_MARGIN]
    if not possible:
        return {}
    head, state = updates.day_state(store, day)
    return _contest_rechecks(store, head, day, updates.racecard_contest_targets(state, possible, now), now,
                            reserve=reserve)


def source_state(store, root, now, day):
    head = store.head()
    public.need(head is not None, 'DAILY_RACECARD_RESULTS_STATE_MISSING')
    store.run(['fetch', '--no-tags', '--depth=1', store.remote, head])
    pause = store.read_public(head, PAUSE_PATH, 1024)
    if pause is not None:
        capture._write_once(root / 'provider-pause.json', pause)
        if results.pause_is_active(root / 'provider-pause.json', now):
            return head, True, None
    roster = store.read_public(head, f'rosters/{day}.json', public.MAX_BYTES)
    return head, False, roster


def retain_pause(store, previous, pause):
    raw = json.dumps(pause, sort_keys=True).encode() + b'\n'
    commit = store.commit({PAUSE_PATH: raw}, previous)
    store.push(commit, previous)
    public.need(store.read_public(commit, PAUSE_PATH, 1024) == raw, 'DAILY_RACECARD_PAUSE_READBACK')


class CaptureBudgetEnded(Exception):
    pass


def capture_cards(day, registry, known, root, fetch, *, now, can_fetch):
    """Follow only approved, registered entry links and stop after a source denial."""
    observed = []
    linked = known.copy()
    failure = None

    def bounded_fetch(url):
        if not can_fetch():
            raise CaptureBudgetEnded
        return fetch(url)

    try:
        if registry.keys() - linked.keys():
            linked.update(results.discover_missing_links(day, registry.keys() - linked.keys(), bounded_fetch))
        raw_dir = root / 'raw'
        raw_dir.mkdir(mode=0o700)
        unknown_cutoff = datetime.max.replace(tzinfo=timezone.utc)
        for rid in sorted(linked, key=lambda rid: (public.when(registry[rid]) if registry[rid] else unknown_cutoff, rid)):
            url = capture._allow_url(linked[rid], 'kdreams', rid)
            approved = urlsplit(url)
            public.need(not approved.query and not approved.fragment, 'DAILY_RACECARD_PLAIN_ENTRY_URL')
            try:
                raw = bounded_fetch(url)
            except capture.SourceCaptureError as error:
                if error.http_status in (404, 410):
                    continue
                raise
            captured = now().isoformat()
            digest = sha256(raw).hexdigest()
            capture._write_once(raw_dir / f'{digest}.html', raw)
            observed.append(dict(race_id=rid, kdreams_receipt=dict(
                url=url, bytes_sha256=digest, bytes=len(raw), status=200, captured_at=captured)))
    except CaptureBudgetEnded:
        failure = 'CAPTURE_BUDGET_REACHED'
    except capture.SourceCaptureError as error:
        failure = error
    capture._write_once(root / 'cards-observed.json', json.dumps(observed).encode())
    return len(observed), failure


def capture_and_publish(repo, day, registry_raw, registry, current_raw, root, forecast, result_store,
                        producer, weight_path, *, fetch=capture.fetch_once, now=utcnow):
    public.need(public.when(registry['published_at']) <= now(), 'DAILY_RACECARD_REGISTRY_CLOCK')
    registered = {row['race_id']: row for row in registry['races']}
    prior, seen = previous_rows(current_raw, day, registered, producer.checked)
    missing = registered.keys() - seen.keys()
    contests = pending_contests(forecast, day, registered, seen, now())
    remaining = {rid: registered[rid]['cutoff_at'] for rid in missing}
    summary = dict(day=day, registered=len(registered), captured=0, **counts(prior))
    if not remaining and not contests:
        return dict(summary, state='CURRENT')
    head, paused, roster_raw = source_state(result_store, root, now(), day)
    if paused:
        return dict(summary, state='PROVIDER_PAUSED')
    if contests:
        contests = pending_contests(forecast, day, registered, contests, now(), reserve=True)
        remaining.update({rid: row['cutoff_at'] for rid, row in contests.items()})
        if not remaining:
            return dict(summary, state='CURRENT')

    known, verified_roster = {}, None
    if roster_raw is not None:
        roster = public._json(roster_raw)
        results.validate_roster(roster, consensus)
        public.need(roster['date'] == day, 'DAILY_RACECARD_ROSTER_DAY')
        known = {row['race_id']: row['source_url'] for row in roster['races'] if row['race_id'] in remaining}
        if roster['forecast_asset_sha256'] == sha256(registry_raw).hexdigest():
            verified_roster = roster_raw
    deadline = time.monotonic() + 360
    captured, failure = capture_cards(day, remaining, known, root, fetch, now=now,
                                      can_fetch=lambda: time.monotonic() < deadline)
    summary['captured'] = captured
    if isinstance(failure, capture.SourceCaptureError):
        pause = results.provider_pause(failure, now())
        if pause is not None:
            retain_pause(result_store, head, pause)
        summary['capture_stop'] = 'PROVIDER_PAUSED' if pause is not None else 'PROVIDER_SOURCE_FAILED'
    elif failure:
        summary['capture_stop'] = failure
    if not captured:
        return dict(summary, state=summary.get('capture_stop', 'ENTRY_CARDS_UNAVAILABLE'))

    if missing:
        body, report = producer.prepare(repo, registry_raw, verified_roster, root, weight_path, race_ids=missing, now=now)
        if body['races']:
            receipt = public._append_candidates(repo, body, LANE, producer.checked, 'PUBLIC_RACECARD_FORECASTS', forecast)
            commit = receipt['commit']
            raw = forecast.read_previous(commit, f'{LANE}/{day}.json')
            final, stored = previous_rows(raw, day, registered, producer.checked)
            public.need(final is not None and all(stored.get(rid) == row for rid, row in seen.items()),
                        'DAILY_RACECARD_HISTORY_READBACK')
            summary.update(counts(final), state=receipt['state'], commit=commit, held=captured - report['projected'])
            contests.update(pending_contests(forecast, day, registered,
                                             {rid: row for rid, row in stored.items() if rid not in seen}, now()))
    if contests:
        proposals, holds, evidence = producer.prepare_contests(root, contests, now=now)
        summary.update(contested_b_saved=0, contest_holds=holds)
        if proposals:
            body = dict(schema=updates.SCHEMA, day=day, published_at=now().isoformat(), races=proposals)
            receipt = updates.publish(repo, body, store=forecast, racecard_check=producer.checked, clock=now)
            timely = receipt.get('read_back_before_cutoff') is not False
            summary.update(contest_publication=receipt, contested_b_saved=receipt['changed_races'] if timely else 0,
                           contest_evidence=evidence)
            summary.setdefault('state', receipt['state'] if timely else 'CONTEST_READBACK_AFTER_CUTOFF')
    summary.setdefault('state', 'CANDIDATES_HELD')
    return summary


def restore_weights(repo, root, private):
    from research.chatgpt_dt_r1 import gorione

    public.need(bool(private), 'DAILY_RACECARD_OWNER_KEY_REQUIRED')
    cipher = repo / 'config' / 'keirin-gorione-20261130.sealed.json'
    public.need(cipher.is_file() and not cipher.is_symlink() and 0 < cipher.stat().st_size <= gorione.MAX_CIPHER_BYTES,
                'DAILY_RACECARD_WEIGHT_FILE')
    packet = gorione.decrypt_evidence(cipher.read_bytes(), private)
    raw = b64decode(packet['model_b64'], validate=True)
    public.need(packet == gorione.weight_packet(raw), 'DAILY_RACECARD_WEIGHT_PROVENANCE')
    path = root / 'weight.json'
    capture._write_once(path, raw)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--probe', action='store_true')
    mode.add_argument('--day')
    parser.add_argument('--also-live-odds', action='store_true')
    args = parser.parse_args()
    if args.probe and args.also_live_odds:
        parser.error('--also-live-odds requires --day')
    private = os.environ.pop(OWNER_SECRET, '').encode()
    repo = args.repo.resolve()
    try:
        from scripts import keirin_publish_racecard_forecasts as producer
        from scripts.keirin_public_racecard_wake import request_key

        forecast = public.PublicForecastGit(repo)
        gh_runtime(os.environ, repo, forecast, operation='probe' if args.probe else 'capture')
        now = utcnow()
        request = os.environ.get('RACECARD_REQUEST', '')
        day = race_day(now) if args.probe else public.official._day(args.day)
        if request:
            today = now.astimezone(results.JST).date().isoformat()
            public.need(os.environ['GITHUB_EVENT_NAME'] == 'workflow_dispatch' and request.startswith(today + '-')
                        and (args.probe or args.day == today), 'DAILY_RACECARD_REQUEST_DAY')
            day = today
        registry_raw, registry, prior_raw = forecasts_for(forecast, day)
        if request:
            public.need(registry is not None and request == request_key(day, (row['race_id'] for row in registry['races'])),
                        'DAILY_RACECARD_REQUEST_REGISTRY_CHANGED')
        if args.probe:
            registered = {row['race_id']: row for row in registry['races']} if registry is not None else {}
            prior, seen = previous_rows(prior_raw, day, registered, producer.checked)
            completed = (bool(registered) and registered.keys() == seen.keys() and
                         not pending_contests(forecast, day, registered, seen, now))
            with Path(os.environ['GITHUB_OUTPUT']).open('a') as stream:
                print(f'day={day}', f'registry_ready={str(registry is not None).lower()}',
                      f'capture_required={str(registry is not None and not completed).lower()}', sep='\n', file=stream)
            report = dict(day=day, state='CURRENT' if completed else
                          'CAPTURE_REQUIRED' if registry is not None else 'WAITING_FOR_PUBLIC_REGISTRY',
                          registered=len(registry['races']) if registry else 0, **counts(prior))
        else:
            public.need(registry is not None and
                        (utcnow().astimezone(results.JST).date() - datetime.fromisoformat(day).date()).days in (0, 1),
                        'DAILY_RACECARD_CAPTURE_DAY')
            runner_temp = Path(os.environ['RUNNER_TEMP']).resolve()
            public.need(not runner_temp.is_relative_to(repo), 'DAILY_RACECARD_PRIVATE_TEMP_REQUIRED')
            with TemporaryDirectory(prefix='keirin-daily-racecards-', dir=runner_temp) as path:
                root = Path(path)
                weight_path = restore_weights(repo, root, private)
                del private
                result_store = ResultsGit(repo)
                if args.also_live_odds:
                    with Path(os.environ['GITHUB_OUTPUT']).open('a') as stream:
                        print('source_started=true', file=stream)
                report = capture_and_publish(repo, day, registry_raw, registry, prior_raw, root, forecast,
                                             result_store, producer, weight_path)
                stop = report.get('capture_stop', report['state'])
                source_stopped = stop in ('PROVIDER_PAUSED', 'PROVIDER_SOURCE_FAILED')
                if args.also_live_odds and not source_stopped:
                    from scripts import keirin_publish_live_odds as odds

                    odds_scratch = root / 'odds-scratch'
                    odds_scratch.mkdir(mode=0o700)
                    report['live_odds'] = odds.run(day, forecast, result_store, odds_scratch, captured_from=root)
                    source_stopped = odds.provider_stopped(report['live_odds'])
                if source_stopped:
                    with Path(os.environ['GITHUB_OUTPUT']).open('a') as stream:
                        print('source_stopped=true', file=stream)
        print(json.dumps(report, sort_keys=True))
        with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as stream:
            fence = chr(96) * 3
            print('KEIRIN four-model racecards', fence + 'json', json.dumps(report, sort_keys=True), fence, sep='\n', file=stream)
    except (KeyError, OSError, SubprocessError, TypeError, ValueError) as error:
        code = str(error)
        print(json.dumps({'state': 'DAILY_RACECARD_FAILED', 'reason': code if code.startswith(
            ('DAILY_RACECARD_', 'KEIRIN_PUBLIC_', 'KEIRIN_NOTE_FEED_', 'GORIONE_')) and code.isascii() and
            code.replace('_', '').isalnum() else type(error).__name__}))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
