"""Join dated WINTICKET result links to the existing historical KEIRIN calendar."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import csv
from datetime import date, datetime, timedelta, timezone
import fcntl
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from time import sleep
from unicodedata import normalize
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from race_ai.keirin_note_view import _private_root
from scripts.keirin_capture_public_two_sources import SourceCaptureError, fetch_once
from scripts.keirin_video_sources import WINTICKET_DETAIL, WINTICKET_HOST, WINTICKET_HTTP_REFUSALS, load_source_approval, target

BASE = f'https://{WINTICKET_HOST}'
SCHEMA = 'KEIRIN_WINTICKET_DATED_LINKS_V1'
REFUSALS = WINTICKET_HTTP_REFUSALS
EMPTY_NOTICE = re.compile(r'(?:(?:本日|この日)の)?(?:競輪)?開催(?:は|が)?(?:ありません|ございません)[。.]?')


def board_url(day):
    return f'{BASE}/keirin/results/{day:%Y%m%d}'


def _race_day(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError('calendar day must be YYYY-MM-DD')
    return parsed


def _label(node):
    return re.sub(r'\s+', '', normalize('NFKC', node.get_text(' ', strip=True)))


def _result_link(url, day):
    parsed = urlsplit(url)
    match = WINTICKET_DETAIL.fullmatch(parsed.path)
    if not (parsed.scheme == 'https' and parsed.netloc == WINTICKET_HOST and match
            and not parsed.query and not parsed.fragment):
        raise ValueError('unrecognized public WINTICKET race result URL')
    _, meeting_start, venue, meeting_day, number = match.groups()
    if venue == '00':
        raise ValueError('invalid race venue in dated result link')
    key = f'{day:%Y%m%d}-{venue}-{int(number):02d}'
    _, link = target(dict(race_id=key, race_date=day.isoformat(), race_detail_url=url), analysis_only=True)
    return dict(race_id=key, race_date=day.isoformat(), race_detail_url=link,
                venue_code=venue, meeting_start=date.fromisoformat(meeting_start).isoformat(),
                meeting_day=int(meeting_day), race_number=int(number))


def parse_board(raw, day):
    """Require a matching date heading and explicit race links or empty notice."""
    soup = BeautifulSoup(raw.decode('utf-8'), 'lxml')
    scope = soup.find('main') or soup.body
    heading = rf'{day.year}年0?{day.month}月0?{day.day}日競輪結果'
    if scope is None or sum(re.fullmatch(heading, _label(h)) is not None for h in scope.select('h1')) != 1:
        raise ValueError('date heading did not match WINTICKET result board')
    result = {}
    for anchor in scope.select('a[href]'):
        label = _label(anchor)
        parts = urlsplit(urljoin(BASE, anchor['href']))
        if '/raceresult/' not in parts.path or not re.fullmatch(r'[0-9]{1,2}R', label):
            continue
        if anchor.get('aria-disabled') == 'true' or anchor.has_attr('hidden'):
            continue
        row = _result_link(parts.geturl(), day)
        if label != f"{row['race_number']}R":
            raise ValueError('result link and displayed race number disagree')
        if result.setdefault(row['race_id'], row) != row:
            raise ValueError('multiple result URLs for the same dated race')
    if not result and not any(EMPTY_NOTICE.fullmatch(_label(node)) for node in scope.select('p, [role=status]')):
        raise ValueError('no verified result links or explicit no-race notice')
    return result


def _expand(numbers):
    races = set()
    for token in numbers.split():
        if not re.fullmatch(r'[0-9]{1,2}(?:-[0-9]{1,2})?', token):
            raise ValueError('unrecognized calendar race range')
        first, _, last = token.partition('-')
        lo, hi = int(first), int(last or first)
        if not 1 <= lo <= hi <= 12 or races.intersection(range(lo, hi + 1)):
            raise ValueError('invalid or duplicate calendar race numbers')
        races.update(range(lo, hi + 1))
    return races


def _calendar(raw, first, last):
    dates = defaultdict(dict)
    table = csv.DictReader(StringIO(raw.decode('utf-8-sig'), newline=''))
    if not {'date_jst', 'venue_code', 'all_races', 'cancelled_races'} <= set(table.fieldnames or ()):
        raise ValueError('unsupported historical calendar headers')
    for row in table:
        day = _race_day(row['date_jst'])
        if not first <= day <= last:
            continue
        venue = row['venue_code']
        if not re.fullmatch(r'[0-9]{2}', venue) or venue == '00':
            raise ValueError('invalid calendar venue code')
        races, cancelled = _expand(row['all_races']), _expand(row['cancelled_races'])
        if not cancelled <= races:
            raise ValueError('cancelled race absent from the calendar')
        for number in sorted(races):
            key = f'{day:%Y%m%d}-{venue}-{number:02d}'
            if key in dates[day]:
                raise ValueError('duplicate dated race in calendar')
            dates[day][key] = number in cancelled
    return dates


@contextmanager
def board_browser(executable, *, headless=False):
    """Reuse an unsigned-in browser for one bounded batch of public date boards."""
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as api:
        browser = api.chromium.launch(executable_path=executable, headless=headless, chromium_sandbox=True)
        try:
            context = browser.new_context(accept_downloads=False, service_workers='block', locale='ja-JP',
                                          timezone_id='Asia/Tokyo')
            page = context.new_page()
            target = None

            def restrict(route):
                request = route.request
                if (request.resource_type == 'media'
                        or request.is_navigation_request() and request.frame == page.main_frame
                        and request.url != target):
                    route.abort()
                else:
                    route.continue_()

            page.route('**/*', restrict)

            def fetch(url):
                nonlocal target
                target = url
                try:
                    response = page.goto(url, wait_until='commit', timeout=20000)
                    if response is None or response.url != url:
                        raise SourceCaptureError('DATE_BOARD_REDIRECT_OR_UNAVAILABLE')
                    if response.status != 200:
                        raise SourceCaptureError('DATE_BOARD_HTTP_STATUS', http_status=response.status)
                    if 'text/html' not in response.headers.get('content-type', '').lower():
                        raise SourceCaptureError('DATE_BOARD_NON_HTML')
                    page.wait_for_load_state('load', timeout=14000)
                    if page.url != url:
                        raise SourceCaptureError('DATE_BOARD_REDIRECT_OR_UNAVAILABLE')
                    links = page.locator('a[href*="/raceresult/"]:visible').evaluate_all(
                        """links => links.filter(a => a.getAttribute('aria-disabled') !== 'true')
                        .map(a => [a.getAttribute('href'), a.innerText])""")
                    visible = {(urljoin(BASE, href), re.sub(r'\s+', '', normalize('NFKC', label)))
                               for href, label in links}
                    return page.content().encode('utf-8'), visible
                except Error:
                    raise SourceCaptureError('DATE_BOARD_BROWSER_UNAVAILABLE') from None

            yield fetch
        finally:
            browser.close()


def _witness(day, approval, fetch):
    record = dict(schema=SCHEMA, date=day.isoformat(), board=board_url(day),
                  decision_sha256=approval.decision_sha256,
                  observed_at=datetime.now(timezone.utc).isoformat(), links={})
    try:
        fetched = fetch(record['board'])
        raw, visible = fetched if isinstance(fetched, tuple) else (fetched, None)
        record['board_sha256'] = sha256(raw).hexdigest()
        links = parse_board(raw, day)
        if visible is not None:
            displayed = {key: row for key, row in links.items()
                         if (row['race_detail_url'], f"{row['race_number']}R") in visible}
            if links and not displayed:
                raise ValueError('no linked races visible on date board')
            links = displayed
        record.update(status='VERIFIED_BOARD', links=links)
    except SourceCaptureError as exc:
        record.update(status='SOURCE_REFUSED' if exc.http_status in REFUSALS else 'DATE_UNRESOLVED',
                      reason=str(exc), http_status=exc.http_status)
    except ValueError as exc:
        record.update(status='DATE_UNRESOLVED', reason=str(exc))
    return record


def _reuse(folder, approval):
    records = {}
    for path in sorted(folder.glob('*.json')):
        if path.is_symlink():
            raise ValueError('date evidence cannot be a symbolic link')
        record = json.loads(path.read_bytes())
        day = _race_day(record['date'])
        if (path.stem != day.isoformat() or record['schema'] != SCHEMA or record['board'] != board_url(day)
                or not approval.first <= day <= approval.last
                or record['decision_sha256'] != approval.decision_sha256
                or record['status'] not in ('VERIFIED_BOARD', 'DATE_UNRESOLVED', 'SOURCE_REFUSED')):
            raise ValueError('saved date witness does not match current archive approval')
        for key, row in record['links'].items():
            if key != row['race_id'] or row != _result_link(row['race_detail_url'], day):
                raise ValueError('saved link does not match dated WINTICKET board')
        if record['status'] != 'VERIFIED_BOARD' and record['links']:
            raise ValueError('unverified date witness contains candidate links')
        records[day] = record
    return records


def _atomic(path, rows, *, replace=True):
    with NamedTemporaryFile(dir=path.parent, delete=False, mode='w', encoding='utf-8') as out:
        temp = Path(out.name)
        try:
            for row in rows:
                out.write(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n')
            out.flush()
            os.fsync(out.fileno())
            if replace:
                os.replace(temp, path)
            else:
                os.link(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def source_is_stopped(path):
    return path.exists() or path.is_symlink()


def publish_source_stop(path, row):
    """Publish the first explicit source refusal across archive workers."""
    _private_root(path.parent)
    try:
        _atomic(path, [row], replace=False)
    except FileExistsError:
        pass


def _reconcile(days, calendar, witnesses):
    for day in days:
        official = calendar[day]
        witness = witnesses.get(day, {})
        links = witness.get('links', {})
        day_status = witness.get('status', 'DATE_NOT_CHECKED')
        for key in sorted(official.keys() | links.keys()):
            if key not in official:
                status = 'WINTICKET_ONLY_UNVERIFIED'
            elif official[key]:
                status = 'CANCELLED'
            elif key in links:
                status = 'RESULT_URL_LINKED'
            else:
                status = 'NOT_LISTED' if day_status == 'VERIFIED_BOARD' else day_status
            yield {**links.get(key, {}), 'race_id': key, 'race_date': day.isoformat(),
                   'calendar_race': key in official, 'status': status,
                   'date_board': board_url(day), 'board_sha256': witness.get('board_sha256'),
                   'replay_playable_verified': False}


def run_archive(approval_path, calendar_path, state_dir, first, last, *, limit_days=1,
                fetch=fetch_once, pause=sleep, retry_unresolved=False, newest_first=False):
    if type(limit_days) is not int or limit_days < 0:
        raise ValueError('limit-days must be nonnegative')
    approval = load_source_approval(approval_path, continuous=False, analysis_only=True)
    if (approval.first is None or not approval.first <= first <= last <= approval.last
            or approval.race_ids is not None or approval.settled_replay_url is not None):
        raise ValueError('dated archive range exceeds the calendar-wide analysis approval')
    state = _private_root(state_dir)
    checkpoints = _private_root(state / 'days')
    stop = state / 'observed-results' / 'source-stop.json'
    calendar_bytes = Path(calendar_path).read_bytes()
    calendar = _calendar(calendar_bytes, first, last)
    days = [first + timedelta(days=i) for i in range((last-first).days + 1)]
    flags = os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW
    with os.fdopen(os.open(state / '.date-inventory.lock', flags, 0o600), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        witnesses = _reuse(checkpoints, approval)
        prior_refusal = next((r for r in witnesses.values() if r['status'] == 'SOURCE_REFUSED'), None)
        if prior_refusal is not None and not source_is_stopped(stop):
            publish_source_stop(stop, prior_refusal)
        source_calls = 0
        pending = [day for day in (reversed(days) if newest_first else days) if day not in witnesses]
        if retry_unresolved:
            pending.extend(day for day in days if witnesses.get(day, {}).get('status') == 'DATE_UNRESOLVED')
        for day in pending:
            if source_is_stopped(stop) or source_calls >= limit_days:
                break
            if source_calls:
                pause(1)
            if not approval.covers({'race_date': day.isoformat(), 'race_detail_url': board_url(day)}):
                raise ValueError('date outside current analysis approval')
            path = checkpoints / f'{day.isoformat()}.json'
            if day in witnesses:
                archived = _private_root(state / 'attempts')
                prior = path.read_bytes()
                preserved = archived / f'{day.isoformat()}.{sha256(prior).hexdigest()}.json'
                try:
                    os.link(path, preserved, follow_symlinks=False)
                except FileExistsError:
                    if preserved.is_symlink() or preserved.read_bytes() != prior:
                        raise ValueError('conflicting archived date attempt') from None
            if source_is_stopped(stop):
                break
            record = _witness(day, approval, fetch)
            if record['status'] == 'SOURCE_REFUSED':
                publish_source_stop(stop, record)
            _atomic(path, [record])
            witnesses[day] = record
            source_calls += 1
        counts = Counter()
        queue = []

        def rows():
            for row in _reconcile(days, calendar, witnesses):
                counts[row['status']] += 1
                if row['status'] == 'RESULT_URL_LINKED':
                    queue.append(row)
                yield row

        _atomic(state / 'reconciliation.jsonl', rows())
        _atomic(state / 'replay-queue.jsonl', queue)
        date_counts = Counter(witnesses.get(day, {}).get('status', 'DATE_NOT_CHECKED') for day in days)
        counts_by_coverage = dict(
            calendar_dates_with_entries=sum(bool(calendar[day]) for day in days),
            calendar_races=sum(len(calendar[day]) for day in days),
            dates_with_verified_board_but_no_calendar=sum(not calendar[day] and
                witnesses.get(day, {}).get('status') == 'VERIFIED_BOARD' for day in days),
        )
        status = ('SOURCE_REFUSED' if source_is_stopped(stop) else
                  'PENDING_DATES' if date_counts['DATE_NOT_CHECKED'] else
                  'DATES_UNRESOLVED' if date_counts['DATE_UNRESOLVED'] else 'DATED_INVENTORY_FINISHED')
        report = dict(schema=SCHEMA, status=status, first=first.isoformat(), last=last.isoformat(),
                      calendar_sha256=sha256(calendar_bytes).hexdigest(),
                      decision_sha256=approval.decision_sha256, source_calls=source_calls,
                      date_counts=dict(date_counts), race_status_counts=dict(counts),
                      queued_candidates=len(queue), **counts_by_coverage)
        _atomic(state / 'summary.json', [report])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-approval', required=True, type=Path)
    parser.add_argument('--calendar', required=True, type=Path)
    parser.add_argument('--state-dir', required=True, type=Path)
    parser.add_argument('--start', required=True, type=_race_day)
    parser.add_argument('--end', required=True, type=_race_day)
    parser.add_argument('--limit-days', type=int, default=1, help='maximum new date boards in this run')
    parser.add_argument('--limit-results', type=int, default=0,
                        help='maximum linked settled result tables to inspect after date boards')
    parser.add_argument('--daily-ledger-config', type=Path,
                        help='pin the four inputs used to reconcile the private history once per JST day')
    parser.add_argument('--browser', help='existing Chromium binary for ordinary dated-board browsing')
    parser.add_argument('--headless', action='store_true', help='read date boards without opening a window')
    parser.add_argument('--retry-unresolved', action='store_true',
                        help='revisit unresolved dates after unchecked dates and preserve prior attempts')
    parser.add_argument('--retry-result-review', action='store_true',
                        help='retry held result tables while retaining their original receipts')
    parser.add_argument('--newest-first', action='store_true', help='check the newest outstanding dates first')
    args = parser.parse_args()

    if args.headless and not args.browser:
        parser.error('--headless requires --browser')
    if args.limit_days < 0 or args.limit_results < 0:
        parser.error('archive limits must be nonnegative')
    if args.daily_ledger_config and not args.limit_results:
        parser.error('--daily-ledger-config requires --limit-results')

    def scan(fetch):
        result_dir = args.state_dir / 'observed-results'
        stop = result_dir / 'source-stop.json'
        if source_is_stopped(stop):
            return dict(status='SOURCE_REFUSED', source_calls=0)
        report = run_archive(args.source_approval, args.calendar, args.state_dir,
                             args.start, args.end, limit_days=args.limit_days, fetch=fetch,
                             retry_unresolved=args.retry_unresolved, newest_first=args.newest_first)
        if args.limit_results and report['status'] != 'SOURCE_REFUSED':
            from scripts.keirin_winticket_result import run_results
            report['settled_results'] = run_results(
                args.source_approval, args.state_dir / 'replay-queue.jsonl', result_dir,
                fetch=fetch, limit=args.limit_results, retry_review=args.retry_result_review,
            )
            if report['settled_results']['status'] == 'SOURCE_REFUSED':
                report['status'] = 'SOURCE_REFUSED'
            if args.daily_ledger_config and report['status'] != 'SOURCE_REFUSED':
                from scripts.keirin_race_history_ledger import refresh_daily
                report['daily_history'] = refresh_daily(args.daily_ledger_config, args.source_approval,
                                                        result_dir, args.state_dir / 'daily-ledgers')
        return report

    if args.browser and (args.limit_days or args.limit_results):
        with board_browser(args.browser, headless=args.headless) as fetch:
            report = scan(fetch)
    else:
        report = scan(fetch_once)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 2 if report['status'] == 'SOURCE_REFUSED' else 0


if __name__ == '__main__':
    raise SystemExit(main())
