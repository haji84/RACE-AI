"""Inspect one approved ordinary WINTICKET replay and keep only private numeric evidence."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import fcntl
from hashlib import sha256
from io import BytesIO
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import NamedTemporaryFile
from time import monotonic
from urllib.parse import urlsplit

from race_ai.keirin_note_view import _private_root
from scripts import keirin_video_sources as source
from scripts.keirin_winticket_archive import FOLLOWING, JST, REFUSALS, publish_source_stop, source_is_stopped, source_stop_marker


SCHEMA = 'KEIRIN_REPLAY_NUMERIC_REVIEW_V1'
MAX_SECONDS = 180
MAX_SEEK_REPLAY_SECONDS = 900
SEEK_SAMPLING_SECONDS = 180
MAX_SAMPLES = 16
ARCHIVE_ATTEMPT_SECONDS = 300
ARCHIVE_BROWSER_CLOSE_SECONDS = 8
ARCHIVE_SAMPLING_METHOD = 'ordinary_pause_capture_resume'
SEEK_SAMPLING_METHOD = 'ordinary_seek_pause_capture'
OLD_DURATION_HOLD = 'visible replay exceeds the supported inspection duration'
OLD_TIMING_HOLDS = frozenset({
    'ordinary replay images did not visibly advance',
    'ordinary replay sample time is unverified',
    'ordinary replay did not open at the start',
    source.REPLAY_FRAME_UNOBSERVED,
})
RETRY_AFTER = timedelta(hours=6)
RETRYABLE_PLAYBACK = OLD_TIMING_HOLDS | frozenset({
    source.DIGEST_BUTTON_UNAVAILABLE,
    source.RESULT_PAGE_UNPUBLISHED,
    'no source response',
    'ordinary browser error',
    'ordinary player timeout',
    'ordinary replay browser exceeded its runtime limit',
    'ordinary replay could not restart',
    'ordinary replay player declined to play',
    'replay button could not be clicked',
    'replay player did not become visible',
    'result page application did not finish loading',
    'result page did not finish loading',
    'visible replay did not start decoding',
    'visible replay metadata could not be read',
})
PROTECTED = 'v => !!(v.mediaKeys || window.__raceEncrypted)'
LIVE = 'v => v.isConnected && !v.error && v.readyState >= 2 && v.videoWidth > 0'
PAUSED = 'v => v.paused && !v.ended'
TAKEO_SAMPLE = '202611258401'
HTTP_REFUSAL_REASONS = {f'source HTTP {code}' for code in REFUSALS}


def _check_source_stop(marker):
    if marker is not None and source_is_stopped(marker):
        raise source.AccessDenied('shared WINTICKET source stop')


def _resume_ordinary_playback(video, stop_marker):
    _check_source_stop(stop_marker)
    started = video.evaluate("""async v => {
        if (v.mediaKeys || window.__raceEncrypted) return 'protected';
        return Promise.race([
            v.play().then(() => 'playing', () => 'unavailable'),
            new Promise(resolve => setTimeout(() => resolve('unavailable'), 5000))
        ]);
    }""")
    if started == 'protected':
        raise source.AccessDenied('protected player')
    if started != 'playing':
        raise source.PlayerUnavailable('ordinary replay could not restart')


def _restart_ordinary_playback(video, stop_marker):
    _check_source_stop(stop_marker)
    if video.evaluate(PROTECTED):
        raise source.AccessDenied('protected player')
    clock = video.evaluate(source.SEEK, 0)
    if clock is None or not math.isfinite(clock) or not 0 <= clock <= .10:
        raise source.PlayerUnavailable('ordinary replay could not rewind to its start')
    _resume_ordinary_playback(video, stop_marker)


def _sample(page, video, url, duration, refused, cars, stop_marker=None):
    from PIL import Image
    import numpy as np

    # Use the ordinary player and never supply a screenshot path.
    start = video.evaluate('v => v.currentTime')
    scheduled = stop_marker is not None
    seek_points = scheduled and duration > MAX_SECONDS
    deadline = monotonic() + SEEK_SAMPLING_SECONDS if seek_points else None
    if not math.isfinite(start) or start < 0 or (not scheduled and start > 2):
        raise source.PlayerUnavailable('ordinary replay did not open at the start')
    first = 1.0 if seek_points else max(1.0, start + .5)
    last = duration - .8
    if last - first < 2:
        raise source.PlayerUnavailable('ordinary replay was too short for inspection')
    spacing = max(.5, (last-first)/(MAX_SAMPLES-1))
    clocks = [first + n*spacing for n in range(MAX_SAMPLES) if first+n*spacing <= last + .001]
    previous = None
    numbers, takeo_frames = [], []
    for clock in clocks:
        _check_source_stop(stop_marker)
        if seek_points:
            if monotonic() >= deadline:
                break
            if video.evaluate(PROTECTED):
                raise source.AccessDenied('protected player')
            lead = clock - .55
            seeked = video.evaluate(source.SEEK, lead)
            if refused:
                raise source.AccessDenied(f'source HTTP {refused[0]}')
            _check_source_stop(stop_marker)
            if seeked is None or not abs(seeked-lead) <= .15:
                continue
        elif scheduled and video.evaluate('v => v.currentTime') > clock + .35:
            continue
        if scheduled and video.evaluate(PAUSED):
            _resume_ordinary_playback(video, stop_marker)
        timing = {'target': clock, 'hold': True} if scheduled else clock
        actual = video.evaluate(source.OBSERVE_RENDERED_REPLAY, timing)
        if refused:
            raise source.AccessDenied(f'source HTTP {refused[0]}')
        if video.evaluate(PROTECTED):
            raise source.AccessDenied('protected player')
        if actual is None or not clock - .06 <= actual <= clock + .35:
            if scheduled and video.evaluate(LIVE):
                continue
            raise source.PlayerUnavailable(source.REPLAY_FRAME_UNOBSERVED)
        still = video.screenshot(animations='allow', timeout=9000)
        if refused:
            raise source.AccessDenied(f'source HTTP {refused[0]}')
        if video.evaluate(PROTECTED):
            raise source.AccessDenied('protected player')
        _check_source_stop(stop_marker)
        if page.url != url or not video.evaluate(LIVE):
            raise source.PlayerUnavailable('ordinary replay changed during inspection')
        after = video.evaluate('v => v.currentTime')
        time_verified = actual <= after <= duration and after - actual <= source.MAX_REPLAY_STILL_WINDOW
        if scheduled:
            time_verified = time_verified and video.evaluate(PAUSED)
        if not time_verified:
            if scheduled:
                continue
            raise source.PlayerUnavailable('ordinary replay sample time is unverified')
        at_ms = round((actual + after)*500)
        with Image.open(BytesIO(still)) as frame:
            tiny = np.asarray(frame.convert('L').resize((32, 18)), dtype=np.int16)
            if cars:
                takeo_frames.append((at_ms, np.asarray(frame.convert('RGB').resize((640, 360)))))
        variation = None if previous is None else round(float(np.abs(tiny-previous).mean()), 4)
        numbers.append(dict(at_ms=at_ms, mean_luma=round(float(tiny.mean()), 4), frame_change=variation))
        previous = tiny
    if len(numbers) < 2 or not any(row['frame_change'] for row in numbers):
        raise source.PlayerUnavailable('ordinary replay images did not visibly advance')
    result = {'duration_ms': round(duration*1000), 'samples': numbers}
    if scheduled:
        result.update(planned_samples=len(clocks), unverified_samples=len(clocks)-len(numbers),
                      observed_start_ms=numbers[0]['at_ms'], observed_end_ms=numbers[-1]['at_ms'])
    if seek_points:
        result['sampling_method'] = SEEK_SAMPLING_METHOD
    if takeo_frames:
        from scripts.keirin_video_tracking import track_frames
        result['takeo_candidate_tracks'] = track_frames(takeo_frames, cars)
    return result


def observe(key, url, *, executable=None, cars=(), headless=False, stop_marker=None, on_outcome=None):
    from playwright.sync_api import Error, TimeoutError, sync_playwright

    refused = []
    try:
        _check_source_stop(stop_marker)
        with sync_playwright() as api:
            browser = api.chromium.launch(executable_path=executable, headless=headless, chromium_sandbox=True)
            try:
                context = browser.new_context(
                    locale='ja-JP', timezone_id='Asia/Tokyo', viewport={'width': 1360, 'height': 860},
                    service_workers='block', accept_downloads=False,
                )

                # Routing disables Chromium's HTTP cache and stops new requests on a shared source refusal.
                def route_request(route):
                    if stop_marker is not None and source_is_stopped(stop_marker):
                        route.abort()
                    else:
                        route.continue_()

                context.route('**/*', route_request)
                page = context.new_page()
                page.add_init_script(
                    "document.addEventListener('encrypted', () => { window.__raceEncrypted = true; }, true);")
                video, _, refused = source.open_player(page, key, url, analysis_only=True)
                video = video.element_handle()
                duration = video.evaluate('v => v.duration')
                if stop_marker is None and not 1 < duration <= MAX_SECONDS:
                    raise source.PlayerUnavailable(OLD_DURATION_HOLD)
                if stop_marker is not None and not 1 < duration <= MAX_SEEK_REPLAY_SECONDS:
                    raise source.PlayerUnavailable('ordinary replay duration is outside the extended inspection range')
                if stop_marker is None and video.evaluate('v => v.currentTime') > 2:
                    _restart_ordinary_playback(video, stop_marker)
                observed = _sample(page, video, url, duration, refused, cars, stop_marker)
                _check_source_stop(stop_marker)
                if refused:
                    raise source.AccessDenied(f'source HTTP {refused[0]}')
            except source.PlayerUnavailable as exc:
                if on_outcome is not None:
                    on_outcome(issue=exc)
                raise
            else:
                if on_outcome is not None:
                    on_outcome(observed=observed)
                return observed
            finally:
                browser.close()
    except TimeoutError as exc:
        operation = str(exc).partition(':')[0].strip()
        reason = {
            'Page.goto': 'result page did not finish loading',
            'Page.wait_for_load_state': 'result page application did not finish loading',
            'Locator.click': 'replay button could not be clicked',
            'Locator.wait_for': 'replay player did not become visible',
            'Page.wait_for_function': 'visible replay did not start decoding',
            'Locator.evaluate': 'visible replay metadata could not be read',
            'ElementHandle.screenshot': 'in-memory replay sample timed out',
        }.get(operation, 'ordinary player timeout')
        raise source.PlayerUnavailable(reason) from None
    except Error as exc:
        if source.BROWSER_REFUSAL.search(str(exc)):
            raise source.AccessDenied('browser access refused') from None
        raise source.PlayerUnavailable('ordinary browser error') from None
    finally:
        if refused:
            raise source.AccessDenied(f'source HTTP {refused[0]}')
        _check_source_stop(stop_marker)


def _approved_replay(approval, race, url):
    match = source.RACE.fullmatch(race)
    if not match or urlsplit(url).netloc != source.WINTICKET_HOST:
        raise ValueError('a single dated WINTICKET replay is required')
    row = dict(race_id=race, race_date=date.fromisoformat(match[1]).isoformat(), race_detail_url=url)
    key, link = source.target(row, analysis_only=True)
    if not approval.covers(row) or approval.settled_replay_url not in (None, link):
        raise ValueError('race outside approved replay analysis scope')
    return key, link


def _receipt(approval, race, link):
    return dict(
        schema=SCHEMA, race_id=race, source_ref=link, decision_sha256=approval.decision_sha256,
        rights_sha256=approval.rights_sha256, permission_basis=approval.permission_basis,
        source_media_saved=False, eligible_for_training=False, started_at_utc=datetime.now(timezone.utc).isoformat(),
    )


def _save_receipt(output, result):
    result['observed_at_utc'] = datetime.now(timezone.utc).isoformat()
    raw = (json.dumps(result, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
    with NamedTemporaryFile(dir=output.parent, prefix='.replay-', delete=False) as saved:
        temporary = Path(saved.name)
        try:
            saved.write(raw)
            saved.flush()
            os.fsync(saved.fileno())
            os.link(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
    return result


def run(approval_path, race, url, output, *, executable=None, cars=(), headless=False, stop_marker=None):
    approval = source.load_source_approval(approval_path, continuous=False, analysis_only=True)
    key, link = _approved_replay(approval, race, url)
    if cars and (key != TAKEO_SAMPLE or tuple(cars) != (1, 2, 3, 4, 5, 6)):
        raise ValueError('the available rider tracker is calibrated only for the reviewed Takeo replay')
    output = Path(output)
    if output.suffix != '.json':
        raise ValueError('an absolute private JSON output path is required')
    _private_root(output.parent)
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)

    result = _receipt(approval, race, link)
    if stop_marker is not None:
        result['sampling_method'] = ARCHIVE_SAMPLING_METHOD
    saved = None

    def record(*, observed=None, issue=None):
        nonlocal saved
        if isinstance(issue, source.AccessDenied) and stop_marker is not None and str(issue) in HTTP_REFUSAL_REASONS:
            publish_source_stop(stop_marker, dict(result, status='SOURCE_REFUSED', reason=str(issue),
                                                   observed_at_utc=datetime.now(timezone.utc).isoformat()))
        if saved is not None:
            return saved
        if issue is not None:
            per_race_protection = stop_marker is not None and str(issue) == 'protected player'
            refused = isinstance(issue, source.AccessDenied) and not per_race_protection
            result.update(status='SOURCE_REFUSED' if refused else 'REPLAY_UNAVAILABLE', reason=str(issue))
        else:
            result.update(status='NEEDS_INDEPENDENT_REVIEW', **observed)
        saved = _save_receipt(output, result)
        return saved

    try:
        observed = observe(key, link, executable=executable, cars=cars, headless=headless, stop_marker=stop_marker,
                           on_outcome=record if stop_marker is not None else None)
    except source.PlayerUnavailable as exc:
        return record(issue=exc)
    return record(observed=observed)


def _stop_worker(worker):
    if worker.poll() is None:
        try:
            os.killpg(worker.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    worker.wait()


def _run_archive_clip(approval_path, approval, race, link, output, *, executable, headless, stop_marker):
    """Bound the lifetime of each replay browser and preserve the queue on timeout."""
    command = [sys.executable, '-B', '-m', 'scripts.keirin_video_replay_analysis',
               '--source-approval', str(approval_path), '--race-id', race, '--source-url', link,
               '--output', str(output), '--archive-stop-marker', str(stop_marker)]
    if executable is not None:
        command.extend(('--browser', executable))
    if headless:
        command.append('--headless')
    result = _receipt(approval, race, link)
    result['sampling_method'] = ARCHIVE_SAMPLING_METHOD
    worker = subprocess.Popen(command, stdout=subprocess.DEVNULL, start_new_session=True)
    deadline = monotonic() + ARCHIVE_ATTEMPT_SECONDS
    try:
        while not output.exists() and monotonic() < deadline:
            try:
                worker.wait(timeout=min(1., max(0., deadline - monotonic())))
            except subprocess.TimeoutExpired:
                continue
            break
        if output.exists():
            try:
                worker.wait(timeout=ARCHIVE_BROWSER_CLOSE_SECONDS)
            except subprocess.TimeoutExpired:
                _stop_worker(worker)
        elif worker.poll() is None:
            _stop_worker(worker)
            if source_is_stopped(stop_marker):
                result.update(status='SOURCE_REFUSED', reason='shared WINTICKET source stop')
            else:
                result.update(status='REPLAY_UNAVAILABLE', reason='ordinary replay browser exceeded its runtime limit')
            return _save_receipt(output, result)
    finally:
        if worker.poll() is None:
            _stop_worker(worker)
    if not output.is_file() or output.is_symlink():
        raise RuntimeError('ordinary replay worker exited without a private receipt')
    return json.loads(output.read_bytes())


def run_queue(approval_path, queue, output_dir, *, limit=1, executable=None,
              headless=False, stop_marker=None, archive_queue=False, settled_results=None, now=None):
    """Advance an existing dated race queue with private, resumable receipts."""
    if type(limit) is not int or limit < 1:
        raise ValueError('a positive replay attempt limit is required')
    output_dir = Path(output_dir)
    _private_root(output_dir)
    approval = source.load_source_approval(approval_path, continuous=False, analysis_only=True)
    entries = {}
    excluded_current_day = 0
    today = (now or datetime.now(timezone.utc)).astimezone(JST).strftime('%Y%m%d')
    with Path(queue).open(encoding='utf-8') as lines:
        for line in lines:
            if line.strip():
                row = json.loads(line)
                if archive_queue and (row.get('status') != 'RESULT_URL_LINKED' or row.get('calendar_race') is not True):
                    raise ValueError('replay queue entry has no verified archive link')
                race, url = row['race_id'], row['race_detail_url']
                _, link = _approved_replay(approval, race, url)
                if archive_queue and race[:8] >= today:
                    excluded_current_day += 1
                    continue
                if entries.setdefault(race, link) != link:
                    raise ValueError('one queue race has conflicting replay URLs')
    ordered = sorted(entries.items())
    if archive_queue:
        # Prefer newer race dates without changing same-day venue/race order.
        ordered.sort(key=lambda entry: entry[0][:8], reverse=True)
    lock_fd = os.open(output_dir / '.replay-analysis.lock', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = _advance_queue(approval_path, approval, ordered, output_dir, limit, executable,
                                headless, stop_marker, settled_results=settled_results)
    if excluded_current_day:
        report['excluded_current_or_future'] = excluded_current_day
    return report


def _advance_queue(approval_path, approval, entries, output_dir, limit, executable, headless, stop_marker,
                   *, settled_results=None):
    report = dict(queued=len(entries), attempted=0, analyzed=0, unavailable=0, source_refused=0,
                  already_processed=0, retried=0, status='IN_PROGRESS', races=[])
    pending, retries = [], []
    retry_after = datetime.now(timezone.utc) - RETRY_AFTER
    for race, link in entries:
        output = output_dir / (race + '.json')
        if output.is_symlink():
            raise ValueError('existing replay receipt may not be a symbolic link')
        if not output.exists():
            pending.append((race, link, output, None))
            continue
        previous_bytes = output.read_bytes()
        previous = json.loads(previous_bytes)
        if (previous.get('schema') != SCHEMA or previous.get('race_id') != race
                or previous.get('source_ref') != link or previous.get('decision_sha256') != approval.decision_sha256
                or previous.get('source_media_saved') is not False or previous.get('eligible_for_training') is not False
                or previous.get('status') not in ('SOURCE_REFUSED', 'REPLAY_UNAVAILABLE', 'NEEDS_INDEPENDENT_REVIEW')):
            raise ValueError('existing replay receipt does not match the approved queue race')
        if (stop_marker is not None and previous['status'] == 'REPLAY_UNAVAILABLE'
                and ((previous.get('sampling_method') != ARCHIVE_SAMPLING_METHOD
                      and previous.get('reason') in OLD_TIMING_HOLDS)
                     or previous.get('reason') == OLD_DURATION_HOLD)):
            pending.append((race, link, output, previous_bytes))
            continue
        if stop_marker is not None and previous['status'] == 'REPLAY_UNAVAILABLE':
            if previous.get('reason') in RETRYABLE_PLAYBACK:
                stamp = datetime.fromisoformat(previous.get('observed_at_utc') or previous['started_at_utc'])
                if stamp <= retry_after:
                    retries.append((race, link, output, previous_bytes))
                    continue
                report['retry_cooldown'] = report.get('retry_cooldown', 0) + 1
            else:
                report['held_unavailable'] = report.get('held_unavailable', 0) + 1
        report['already_processed'] += 1
        if previous['status'] == 'NEEDS_INDEPENDENT_REVIEW' and previous.get('samples'):
            newest_review = report.get('latest_numeric_review_date')
            if newest_review is None or race[:8] >= newest_review:
                report['latest_numeric_review_date'] = race[:8]
                report['latest_numeric_review_candidates'] = (
                    report.get('latest_numeric_review_candidates', 0) + 1 if newest_review == race[:8] else 1)
        if previous['status'] == 'SOURCE_REFUSED':
            if stop_marker is not None and previous.get('reason') == 'protected player':
                report['held_unavailable'] = report.get('held_unavailable', 0) + 1
            else:
                report['source_refused'] += 1
    if report['source_refused']:
        report['status'] = 'SOURCE_REFUSED'
    else:
        if settled_results is not None:
            from scripts.keirin_winticket_result import _status as result_status

            held = 0
            for partition in (pending, retries):
                proven = []
                for race, link, output, old in partition:
                    receipt = settled_results / (race + '.json')
                    if (receipt.exists() or receipt.is_symlink()) and result_status(
                            receipt, race, link, approval) == 'RESULT_OBSERVED':
                        proven.append((race, link, output, old))
                    else:
                        held += 1
                partition[:] = proven
            if held:
                report['waiting_for_confirmed_result'] = held
        # Keep fresh attempts ahead of retries within the same date.
        work = sorted(pending + retries, key=lambda entry: entry[0][:8], reverse=True)
        for race, link, output, previous_bytes in work[:limit]:
            if stop_marker is not None and source_is_stopped(stop_marker):
                report['status'] = 'SOURCE_REFUSED'
                report['source_refused'] += 1
                break
            if previous_bytes is not None:
                attempts = _private_root(output_dir / 'attempts')
                archived = attempts / f'{race}.{sha256(previous_bytes).hexdigest()}.json'
                try:
                    os.link(output, archived, follow_symlinks=False)
                except FileExistsError:
                    if archived.is_symlink() or archived.read_bytes() != previous_bytes:
                        raise ValueError('conflicting preserved replay attempt') from None
                output.unlink()
                report['retried'] += 1
            if stop_marker is None:
                result = run(approval_path, race, link, output, executable=executable, headless=headless)
            else:
                result = _run_archive_clip(approval_path, approval, race, link, output, executable=executable,
                                           headless=headless, stop_marker=stop_marker)
            report['attempted'] += 1
            report['races'].append(dict(race_id=race, status=result['status'],
                                        numeric_samples=len(result.get('samples', ()))))
            if result['status'] == 'SOURCE_REFUSED':
                report['status'] = 'SOURCE_REFUSED'
                report['source_refused'] += 1
                break
            if result['status'] == 'NEEDS_INDEPENDENT_REVIEW':
                report['analyzed'] += 1
            else:
                report['unavailable'] += 1
    report['remaining'] = len(pending) + len(retries) - report['attempted']
    if stop_marker is not None and source_is_stopped(stop_marker):
        report['status'] = 'SOURCE_REFUSED'
        report['source_refused'] = max(1, report['source_refused'])
    elif not report['remaining'] and report['status'] != 'SOURCE_REFUSED':
        if report.get('retry_cooldown'):
            report['status'] = 'WAITING_FOR_REPLAY_RETRY'
        elif report.get('waiting_for_confirmed_result'):
            report['status'] = 'WAITING_FOR_CONFIRMED_RESULTS'
        elif report.get('held_unavailable') or report['unavailable']:
            report['status'] = 'QUEUE_REVIEW_REQUIRED'
        else:
            report['status'] = 'QUEUE_INSPECTION_FINISHED'
    return report


def run_archive_queue(approval_path, state, *, limit=1, executable=None, headless=True,
                      require_settled_result=False, now=None):
    """Use the existing producer's atomically published dated links."""
    if type(limit) is not int or limit < 1:
        raise ValueError('a positive replay attempt limit is required')
    state = _private_root(Path(state))
    queue = state / 'replay-queue.jsonl'
    marker = source_stop_marker(state)
    if source_is_stopped(marker):
        return dict(status='SOURCE_REFUSED', attempted=0)
    if queue.is_symlink():
        raise ValueError('archive replay queue may not be a symbolic link')
    if not queue.exists():
        return dict(status='WAITING_FOR_REPLAY_LINKS', attempted=0)
    return run_queue(approval_path, queue, state / 'replay-analysis', limit=limit,
                     executable=executable, headless=headless, stop_marker=marker, archive_queue=True,
                     settled_results=state / 'observed-results' if require_settled_result else None, now=now)


def run_scheduled_queue(approval, state, *, following_approval, limit, executable):
    if following_approval is None:
        return run_archive_queue(approval, state, limit=limit, executable=executable, require_settled_result=True)
    try:
        # Exhaust the newer eligible dates before spending recording-free attempts on older dates.
        new = run_archive_queue(following_approval, state / FOLLOWING, limit=limit, executable=executable)
        remaining = limit - new['attempted']
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        new = dict(status='FOLLOWING_REPLAY_ERROR', attempted=0, error_type=type(error).__name__)
        remaining = limit - 1
    if new['status'] == 'SOURCE_REFUSED' or source_is_stopped(source_stop_marker(state)):
        return dict(status='SOURCE_REFUSED', attempted=0, following=new)
    if not remaining:
        return dict(status=new['status'], attempted=0, following=new)
    old = run_archive_queue(approval, state, limit=remaining, executable=executable, require_settled_result=True)
    return dict(old, following=new)


def _shutdown_archive(signum, _frame):
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--source-approval', type=Path, required=True)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--race-id')
    selection.add_argument('--queue', type=Path, help='Existing JSONL queue of dated WINTICKET result pages')
    selection.add_argument('--archive-state', type=Path, help='Follow the archive queue and keep private replay receipts beside it')
    parser.add_argument('--source-url')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--output-directory', type=Path, help='Private directory of per-race queue receipts')
    parser.add_argument('--limit', type=int, default=1, help='Maximum queued races to inspect in this invocation')
    parser.add_argument('--browser', help='Existing isolated Chromium or Chrome executable')
    parser.add_argument('--headless', action='store_true', help='Use the ordinary player without opening a browser window')
    parser.add_argument('--archive-stop-marker', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--following-source-approval', type=Path)
    parser.add_argument('--cars', nargs='+', type=int, default=[],
                        help='Only the independently reviewed Takeo 1R replay has calibrated bib candidates.')
    args = parser.parse_args()
    if args.following_source_approval and (args.archive_state is None or args.limit < 2):
        parser.error('following replays need a shared archive worker with at least two slots')
    if args.archive_state is not None:
        if args.output_directory or args.source_url or args.output or args.cars or args.archive_stop_marker:
            parser.error('--archive-state uses its own verified queue and private replay receipt directory')
        signal.signal(signal.SIGTERM, _shutdown_archive)
        report = run_scheduled_queue(args.source_approval, args.archive_state,
                                     following_approval=args.following_source_approval,
                                     limit=args.limit, executable=args.browser)
        print(json.dumps(report))
        return 2 if report['status'] == 'SOURCE_REFUSED' else 0
    if args.queue is not None:
        if not args.output_directory or args.source_url or args.output or args.cars or args.archive_stop_marker:
            parser.error('--queue requires --output-directory and uses only queue race URLs')
        report = run_queue(args.source_approval, args.queue, args.output_directory,
                           limit=args.limit, executable=args.browser, headless=args.headless)
        print(json.dumps(report))
        return 2 if report['status'] == 'SOURCE_REFUSED' else 0
    if not args.source_url or not args.output or args.output_directory or args.limit != 1:
        parser.error('--race-id requires --source-url and --output')
    if args.archive_stop_marker is not None:
        expected = source_stop_marker(args.output.parent.parent)
        if args.output.parent.name != 'replay-analysis' or args.archive_stop_marker != expected:
            parser.error('archive replay stop marker must be in the same archive state')
    result = run(args.source_approval, args.race_id, args.source_url, args.output,
                 executable=args.browser, cars=args.cars, headless=args.headless, stop_marker=args.archive_stop_marker)
    print(json.dumps({key: result[key] for key in ('race_id', 'status', 'source_media_saved', 'eligible_for_training')}
                     | {'sample_count': len(result.get('samples', ())), 'reason': result.get('reason')}))
    return 0 if result['status'] == 'NEEDS_INDEPENDENT_REVIEW' else 2


if __name__ == '__main__':
    raise SystemExit(main())
