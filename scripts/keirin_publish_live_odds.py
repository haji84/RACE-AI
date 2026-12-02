"""Refresh today's Site-only odds under the existing public-results schedule."""
import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
import json
import os
from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory
import time

from race_ai import keirin_public_forecast_odds as legacy
from race_ai import keirin_public_forecast_updates as updates
from race_ai import keirin_public_forecasts as public
from race_ai import keirin_public_live_odds as live
from race_ai import keirin_secondary_result_consensus as consensus
from research.chatgpt_dt_r1 import gorione, public_shortlists
from scripts import keirin_capture_public_two_sources as capture
from scripts import keirin_publish_daily_racecards as daily
from scripts import keirin_publish_forecast_odds as offered
from scripts import keirin_publish_racecard_forecasts as racecards
from scripts import keirin_public_site_results as results
from scripts.keirin_publish_result_unread import _source


REFRESH_WINDOW = timedelta(minutes=90)
REFRESH_INTERVAL = timedelta(minutes=10)
CLOSED_REFRESH_INTERVAL = timedelta(minutes=30)
CLOSED_REFRESH_WINDOW = timedelta(hours=3)
MAX_REQUESTS = 90
MAX_SECONDS = 145
LANE = 'live-odds'


@dataclass
class Target:
    cutoff: str | None
    starters: list[int] | None
    wanted: dict[str, set[str]]


def _keys(tickets, cars):
    return {'-'.join(map(str, ticket)) for ticket in tickets if set(ticket) <= cars}


def _add_gorical_targets(store, head, day, targets):
    from race_ai.gorical.publication import checked_packet

    try:
        raw = store.read_previous(head, f'gorical/{day}.json')
        packet = checked_packet(public._json(raw)) if raw is not None else None
    except (OSError, SubprocessError, KeyError, TypeError, ValueError):
        return
    if packet is None or packet['day'] != day:
        return
    for row in packet['races']:
        target = targets.get(row['race_id'])
        if (target is None or not target.cutoff or row['starter_cars'] != target.starters
                or live.when(row['cutoff_at']) != live.when(target.cutoff)):
            continue
        for market, field in (('3t', 'trifecta'), ('2t', 'exacta')):
            target.wanted[market].update(row[field])


def public_targets(store, head, day, roster):
    documents = (
        ('forecasts', public.checked), ('references', public.checked_reference),
        ('research', public.checked_research), ('updates', updates.checked),
        (racecards.LANE, racecards.checked), ('dt-r1', public_shortlists.checked), ('gorione', gorione.checked),
    )
    state = {}
    for lane, check in documents:
        raw = store.read_previous(head, f'{lane}/{day}.json')
        if raw:
            packet = check(public._json(raw))
            public.need(packet['day'] == day, 'LIVE_ODDS_FORECAST_DAY')
            state[lane] = packet
        else:
            state[lane] = None
    registry = (state['forecasts'] or {}).get('races', [])
    targets = {row['race_id']: Target(row['cutoff_at'], None, {k: set() for k in live.MARKETS}) for row in registry}
    rosters = {row['race_id']: row for row in (roster or {}).get('races', [])}
    for rid, target in targets.items():
        pinned = rosters.get(rid)
        if pinned:
            target.starters = sorted(rider['number'] for rider in pinned['observed_riders'])
            target.cutoff = min(filter(None, (target.cutoff, pinned['published_cutoff_at'])), key=live.when)
    inconsistent = set()
    rows_by_lane = {lane: (doc or {}).get('races', []) for lane, doc in state.items()}
    for lane, rows in rows_by_lane.items():
        for row in rows:
            rid = row['race_id']
            target = targets.get(rid)
            if target is None or not row.get('starter_cars'):
                continue
            cars = sorted(row['starter_cars'])
            if target.starters and cars != target.starters:
                inconsistent.add(rid)
                continue
            target.starters = cars
            cutoff = row.get('cutoff_at')
            if cutoff and (not target.cutoff or live.when(cutoff) < live.when(target.cutoff)):
                target.cutoff = cutoff
    for rid in inconsistent:
        targets.pop(rid)
    legacy_tickets = offered._displayed_tickets(state)
    for rid, target in targets.items():
        if target.starters and target.cutoff:
            cars = set(map(str, target.starters))
            target.wanted['3t'].update(ticket for ticket in legacy_tickets.get(rid, ()) if set(ticket.split('-')) <= cars)
    for row in rows_by_lane['updates']:
        target = targets.get(row['race_id'])
        if target is not None and target.starters:
            for case in (row['b'] or {}).get('hypotheses', []):
                target.wanted['2t'].update(_keys(case.get('exacta', []), set(target.starters)))
    for row in rows_by_lane[racecards.LANE]:
        target = targets.get(row['race_id'])
        if target is not None and target.starters:
            for arm in row['models'].values():
                for key, field in (('2t', 'exacta'), ('3t', 'trifecta')):
                    target.wanted[key].update(_keys(arm[field], set(target.starters)))
    for lane in ('dt-r1', 'gorione'):
        for row in rows_by_lane[lane]:
            target = targets.get(row['race_id'])
            if target is not None and target.starters:
                for arm in (row, row.get('dt_r1', {})):
                    target.wanted['2t'].update(_keys(arm.get('exacta_top2', ()), set(target.starters)))
    _add_gorical_targets(store, head, day, targets)
    return {rid: t for rid, t in targets.items() if t.starters and t.cutoff and any(t.wanted.values())}, len(inconsistent)


def _fresh(target, row, now):
    if row is None or row['starter_cars'] != target.starters or row['cutoff_at'] != target.cutoff:
        return False
    cutoff = live.when(target.cutoff)
    for key, wanted in target.wanted.items():
        if not wanted:
            continue
        market = row['markets'].get(key)
        if market is None or not wanted <= set(market['checked_tickets']):
            return False
        if market['state'] == 'final':
            continue
        observed = live.when(market['observed_at'])
        if now >= cutoff and observed < cutoff:
            return False
        if now < cutoff:
            if observed <= now - REFRESH_INTERVAL and (market['quotes'] or cutoff - now <= REFRESH_WINDOW):
                return False
        elif now - cutoff <= CLOSED_REFRESH_WINDOW and observed <= now - CLOSED_REFRESH_INTERVAL:
            return False
    return True


def _merge_market(previous, current):
    if previous is None:
        return current
    previous_source, current_source = previous['source_at'], current['source_at']
    if ((previous['state'] == 'final' and current['state'] != 'final') or
            (previous_source is not None and (current_source is None or
             live.when(previous_source) > live.when(current_source))) or
            live.when(previous['observed_at']) > live.when(current['observed_at'])):
        return previous
    if previous['state'] == 'final' and all(current[k] == previous[k] for k in current if k != 'observed_at'):
        return previous
    return current


def _merge_rows(before, incoming):
    rows = {r['race_id']: r for r in before}
    for candidate in incoming:
        old = rows.get(candidate['race_id'])
        if old and old['starter_cars'] == candidate['starter_cars'] and old['cutoff_at'] == candidate['cutoff_at']:
            markets = old['markets'].copy()
            for key, market in candidate['markets'].items():
                markets[key] = _merge_market(markets.get(key), market)
            candidate = dict(candidate, markets=markets)
        rows[candidate['race_id']] = candidate
    return [rows[rid] for rid in sorted(rows)]


def _read_previous(store, head, path, day):
    raw = store.read_previous(head, path)
    if raw is None:
        return []
    previous = live.checked(public._json(raw))
    public.need(previous['day'] == day, 'LIVE_ODDS_PRIOR_DAY')
    return previous['races']


def publish(store, day, candidates, *, now):
    path = f'{LANE}/{day}.json'
    for attempt in range(2):
        head = store.head()
        store.fetch(head)
        previous = _read_previous(store, head, path, day)
        merged = _merge_rows(previous, candidates)
        if merged == previous:
            return dict(state='LIVE_ODDS_CURRENT', commit=head, published_races=len(previous))
        body = live.checked(dict(schema=live.SCHEMA, day=day, published_at=now().isoformat(), races=merged))
        commit, raw = public._commit_projection(store, head, path, body)
        try:
            public._push_projection(store, head, path, commit, raw)
        except ValueError as error:
            if attempt or str(error) not in ('KEIRIN_NOTE_FEED_CONCURRENT_UPDATE', 'KEIRIN_NOTE_FEED_REMOTE_READBACK'):
                raise
        else:
            return dict(state='LIVE_ODDS_UPDATED', commit=commit, published_races=len(merged))


def _capture_receipts(root):
    path = root / 'cards-observed.json'
    if not path.is_file():
        return {}
    stored = public._json(path.read_bytes())
    return {row['race_id']: row['kdreams_receipt'] for row in stored}


def run(day, store, result_store, scratch, *, captured_from=None, fetch=capture.fetch_once, now=daily.utcnow):
    result_head, paused, roster_raw = daily.source_state(result_store, scratch, now(), day)
    summary = dict(day=day, state='LIVE_ODDS_PROVIDER_PAUSED' if paused else 'LIVE_ODDS_WAITING')
    if paused:
        return summary
    roster = public._json(roster_raw) if roster_raw else None
    if roster:
        results.validate_roster(roster, consensus)
        public.need(roster['date'] == day and live.when(roster['generated_at']) <= now(), 'LIVE_ODDS_ROSTER_DAY')
    head = store.head()
    store.run(['fetch', '--no-tags', '--depth=1', store.remote, head])
    candidates, mismatched = public_targets(store, head, day, roster)
    path = f'{LANE}/{day}.json'
    previous = {r['race_id']:r for r in _read_previous(store, head, path, day)}
    summary.update(target_races=len(candidates), roster_conflicts=mismatched, published_races=len(previous))
    at = now()
    needed = {rid: t for rid, t in candidates.items() if not _fresh(t, previous.get(rid), at)}
    if not needed:
        return dict(summary, state='LIVE_ODDS_CURRENT' if candidates else 'LIVE_ODDS_WAITING_FOR_TICKETS')

    links = {r['race_id']:r['source_url'] for r in (roster or {}).get('races', []) if r['race_id'] in needed}
    reused = _capture_receipts(captured_from) if captured_from is not None else {}
    for rid in reused.keys() & needed.keys():
        links.setdefault(rid, reused[rid]['url'])
    deadline = time.monotonic() + MAX_SECONDS
    requests = 0

    def bounded(url):
        nonlocal requests
        if requests >= MAX_REQUESTS or time.monotonic() >= deadline:
            raise daily.CaptureBudgetEnded
        requests += 1
        return fetch(url)

    incoming, held = [], Counter()
    reused_count = 0
    try:
        if needed.keys() - links.keys():
            links.update(results.discover_missing_links(day, needed.keys() - links.keys(), bounded))
        def priority(rid):
            cutoff = live.when(needed[rid].cutoff)
            return (abs(at - cutoff) > REFRESH_WINDOW, rid in previous, abs(at - cutoff), rid)
        for rid in sorted(links, key=priority):
            target, url = needed[rid], links[rid]
            legacy._source_url(rid, url)
            try:
                receipt = reused.get(rid)
                if receipt is not None and receipt['url'] == url:
                    content, _ = _source(captured_from, receipt, generated_at=now())
                    observed_at = receipt['captured_at']
                    reused_count += 1
                else:
                    content = bounded(url)
                    observed_at = now().isoformat()
                row, issues = live.parse(content, race_id=rid, url=url, starters=target.starters,
                                         cutoff_at=target.cutoff, observed_at=observed_at, wanted=target.wanted)
                held.update(issues.values())
                if row['markets']:
                    incoming.append(row)
            except capture.SourceCaptureError as error:
                if error.http_status not in (404, 410):
                    raise
                held['ENTRY_UNAVAILABLE'] += 1
            except (ValueError, KeyError, TypeError) as error:
                code = str(error)
                held[code if code.startswith(('KEIRIN_PUBLIC_', 'KDREAMS_', 'RACECARD_')) and code.isascii()
                     else 'INVALID_ENTRY'] += 1
    except daily.CaptureBudgetEnded:
        summary['stop'] = 'ACQUISITION_BUDGET_REACHED'
    except capture.SourceCaptureError as error:
        pause = results.provider_pause(error, now())
        if pause is not None:
            daily.retain_pause(result_store, result_head, pause)
        summary['stop'] = 'PROVIDER_PAUSED' if pause is not None else 'PROVIDER_UNAVAILABLE'
    summary.update(requests=requests, captured_reused=reused_count, held=dict(held),
                   markets={key: sum(key in row['markets'] for row in incoming) for key in live.MARKETS},
                   numeric_quotes={key: sum(len(row['markets'].get(key, {}).get('quotes', {}))
                                   for row in incoming) for key in live.MARKETS})
    if incoming:
        summary.update(publish(store, day, incoming, now=now))
    return summary


def provider_stopped(report):
    return (report['state'] == 'LIVE_ODDS_PROVIDER_PAUSED' or
            report.get('stop') in ('PROVIDER_PAUSED', 'PROVIDER_UNAVAILABLE'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--day', required=True)
    parser.add_argument('--fail-if-provider-stopped', action='store_true')
    args = parser.parse_args()
    repo = args.repo.resolve()
    try:
        store = public.PublicForecastGit(repo)
        daily.gh_runtime(os.environ, repo, store, operation='odds')
        day = public.official._day(args.day)
        today = daily.utcnow().astimezone(results.JST).date()
        public.need((today - date.fromisoformat(day)).days in (0, 1), 'LIVE_ODDS_CAPTURE_DAY')
        runner_temp = Path(os.environ['RUNNER_TEMP']).resolve()
        public.need(not runner_temp.is_relative_to(repo), 'LIVE_ODDS_PRIVATE_TEMP')
        with TemporaryDirectory(prefix='keirin-live-odds-', dir=runner_temp) as temp:
            report = run(day, store, daily.ResultsGit(repo), Path(temp))
    except (KeyError, OSError, SubprocessError, TypeError, ValueError) as error:
        code = str(error)
        report = {'state':'LIVE_ODDS_FAILED','reason': code if code.startswith('KEIRIN_PUBLIC_') and code.isascii()
                  and code.replace('_', '').isalnum() else type(error).__name__}
        print(json.dumps(report, sort_keys=True))
        return 1
    print(json.dumps(report, sort_keys=True))
    with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as stream:
        print(json.dumps(report, sort_keys=True), file=stream)
    return 75 if args.fail_if_provider_stopped and provider_stopped(report) else 0


if __name__ == '__main__':
    raise SystemExit(main())
