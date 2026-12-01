"""Read dated result and rider facts from the ordinary WINTICKET results table."""

from collections import Counter
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from time import sleep
from unicodedata import normalize
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from race_ai.keirin_note_view import _create, _private_root
from scripts.keirin_capture_public_two_sources import SourceCaptureError
from scripts.keirin_video_replay_analysis import _approved_replay
from scripts.keirin_video_sources import PlayerUnavailable, check_title, load_source_approval
from scripts.keirin_winticket_archive import REFUSALS, publish_source_stop, source_is_stopped


HEADERS = ('着', '車', '選手名', '着差', '上り', '決', 'SB')
PROFILE = re.compile(r'/keirin/cyclist/([0-9]{6})/?')
GRADE = re.compile(r'(?<![A-Z0-9])(?:GP|G[123]|F[12]|GIII|GII|GI|FII|FI)(?![A-Z0-9])')
STAGES = re.compile(r'予備予選|初日特選|特別選抜|準決勝|敗者戦|予選|決勝|特選|選抜|一般')
NON_FINISH = {'欠': 'absent', '欠場': 'absent', '失': 'disqualified', '失格': 'disqualified',
              '落': 'crashed', '落車': 'crashed', '棄': 'retired', '棄権': 'retired',
              '落棄': 'crash_retirement', '落再': 'crash_restarted'}
SCHEMA = 'KEIRIN_WINTICKET_SETTLED_RIDERS_V1'


def _text(node):
    return normalize('NFKC', node.get_text(' ', strip=True))


def parse_result(raw, race, url):
    """Return source facts and keep missing ranks and marks explicit."""
    doc = BeautifulSoup(raw, 'lxml')
    if doc.title is None:
        raise ValueError('WINTICKET result has no race title')
    check_title(race.replace('-', ''), _text(doc.title), url=url, analysis_only=True)
    number = int(race[-2:])
    headings = {_text(header) for header in doc.select('h1')
                if re.match(rf'^0?{number}\s*R\b', _text(header))}
    name = next(iter(headings)) if len(headings) == 1 else ''
    tables = [table for table in doc.select('table') if tuple(map(_text, table.select('thead th'))) == HEADERS]
    if len(tables) != 1:
        raise ValueError('WINTICKET result table missing or ambiguous')

    riders = []
    for row in tables[0].select('tbody tr'):
        cells = row.find_all('td', recursive=False)
        collapsed = (len(cells) == 3 and cells[2].get('colspan') == '5' and _text(cells[0]) in NON_FINISH)
        if len(cells) == len(HEADERS):
            place, car, _, gap, last_200m, method, marks = map(_text, cells)
        elif collapsed:
            place, car = map(_text, cells[:2])
            gap = last_200m = method = marks = ''
        else:
            raise ValueError('WINTICKET rider result has an unexpected shape')
        links = cells[2].select('a[href]')
        if len(links) != 1 or not re.fullmatch(r'[1-9]', car):
            raise ValueError('WINTICKET rider number or identity link missing')
        href = urlsplit(links[0]['href'])
        registration = PROFILE.fullmatch(href.path)
        if (not registration or href.netloc not in ('', 'www.winticket.jp') or href.scheme not in ('', 'https')
                or href.query or href.fragment or registration[1] == '000000' or not _text(links[0])):
            raise ValueError('WINTICKET registration identity is invalid')
        rank = int(place) if re.fullmatch(r'[1-9]', place) else None
        if rank is None and place not in NON_FINISH and not re.fullmatch(r'[1-9]同着', place):
            raise ValueError('WINTICKET finishing status needs review')
        if place.endswith('同着'):
            rank = int(place[0])
        letters = re.sub(r'\s+', '', marks)
        riders.append(dict(car=int(car), name=_text(links[0]), registration=registration[1],
                           finish_rank=rank, status='finished' if rank is not None else NON_FINISH[place],
                           win_method=method if method in ('逃', '捲', '差', 'マ') else None,
                           marks=letters if (not collapsed and set(letters) <= set('SHB')
                           and len(set(letters)) == len(letters))
                           else None, gap=gap or None,
                           final_200m_s=float(last_200m) if re.fullmatch(r'[0-9]{1,2}\.[0-9]', last_200m)
                           and float(last_200m) > 0 else None))
    if not 3 <= len(riders) <= 9 or any(len({r[field] for r in riders}) != len(riders)
                                      for field in ('car', 'registration')):
        raise ValueError('WINTICKET result roster size or identity is inconsistent')
    winners = [r for r in riders if r['finish_rank'] == 1]
    if not winners:
        raise ValueError('WINTICKET result does not identify a winner')

    def lead(marker):
        starters = [r for r in riders if r['status'] != 'absent']
        hits = [r['car'] for r in starters if marker in (r['marks'] or '')]
        return hits[0] if len(hits) == 1 and all(r['marks'] is not None for r in starters) else None

    grade, stage = GRADE.search(name), STAGES.search(name)
    return dict(race_id=race, source_url=url, source_sha256=sha256(raw).hexdigest(),
                race_grade=grade[0] if grade else None, race_stage=stage[0] if stage else None,
                riders=sorted(riders, key=lambda r: r['car']), recorded_s=lead('S'), recorded_b=lead('B'),
                winners=[r['car'] for r in winners],
                winning_method=winners[0]['win_method'] if len(winners) == 1 else None)


def _save(path, row):
    _create(path, (json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n').encode())


def _status(receipt, race, url, approval):
    if receipt.is_symlink():
        raise ValueError('saved race result cannot be a symbolic link')
    row = json.loads(receipt.read_bytes())
    if (row.get('schema') != SCHEMA or row.get('race_id') != race or row.get('source_url') != url
            or row.get('decision_sha256') != approval.decision_sha256
            or row.get('status') not in ('RESULT_OBSERVED', 'RESULT_NEEDS_REVIEW', 'SOURCE_REFUSED')):
        raise ValueError('saved race result did not match the approved race')
    return row['status']


def run_results(approval_path, queue, state, *, fetch, limit, pause=sleep, retry_review=False,
                stop_marker=None, newest_first=False):
    """Advance the date-linked results queue while keeping source evidence private."""
    if type(limit) is not int or limit < 1:
        raise ValueError('a positive result attempt limit is required')
    approval = load_source_approval(approval_path, continuous=False, analysis_only=True)
    state = _private_root(Path(state))
    races = {}
    with Path(queue).open(encoding='utf-8') as source:
        for line in source:
            entry = json.loads(line)
            race, url = entry['race_id'], entry['race_detail_url']
            if entry.get('status') != 'RESULT_URL_LINKED' or entry.get('calendar_race') is not True:
                raise ValueError('race has no dated calendar reconciliation')
            _approved_replay(approval, race, url)
            if races.setdefault(race, url) != url:
                raise ValueError('conflicting result URLs for the same race')

    stats = Counter()
    legacy_stop = state / 'source-stop.json'
    stop = stop_marker if stop_marker is not None else legacy_stop

    def stopped():
        return source_is_stopped(stop) or (stop != legacy_stop and source_is_stopped(legacy_stop))

    lock_fd = os.open(state / '.results.lock', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if stopped():
            return dict(queued=len(races), attempted=0, status='SOURCE_REFUSED')
        ordered = sorted(races.items())
        if newest_first:
            ordered.sort(key=lambda entry: entry[0][:8], reverse=True)
        pending = []
        for race, url in ordered:
            path = state / (race + '.json')
            if path.exists() or path.is_symlink():
                status = _status(path, race, url, approval)
                if status == 'SOURCE_REFUSED':
                    return dict(queued=len(races), attempted=0, status=status)
                if status != 'RESULT_NEEDS_REVIEW' or not retry_review:
                    stats[status] += 1
                    continue
            pending.append((race, url, path))
        for race, url, path in pending:
            if stats['attempted'] >= limit:
                break
            if stats['attempted']:
                pause(1)
            if stopped():
                break
            stats['attempted'] += 1
            row = dict(schema=SCHEMA, race_id=race, source_url=url, decision_sha256=approval.decision_sha256,
                       observed_at=datetime.now(timezone.utc).isoformat())
            try:
                fetched = fetch(url)
                raw = fetched[0] if isinstance(fetched, tuple) else fetched
                row.update(parse_result(raw, race, url), status='RESULT_OBSERVED')
            except SourceCaptureError as exc:
                status = 'SOURCE_REFUSED' if exc.http_status in REFUSALS else 'RESULT_NEEDS_REVIEW'
                row.update(status=status, http_status=exc.http_status, reason=str(exc))
            except (ValueError, PlayerUnavailable) as exc:
                row.update(status='RESULT_NEEDS_REVIEW', reason=str(exc))
            if row['status'] == 'SOURCE_REFUSED':
                publish_source_stop(stop, row)
            if path.exists():
                previous = path.read_bytes()
                attempts = _private_root(state / 'attempts')
                archived = attempts / (race + '.' + sha256(previous).hexdigest() + '.json')
                if not archived.exists():
                    _create(archived, previous)
                elif archived.is_symlink() or archived.read_bytes() != previous:
                    raise ValueError('saved race result attempt is inconsistent')
                replacement = attempts / (race + '.latest.json')
                _save(replacement, row)
                os.replace(replacement, path)
            else:
                _save(path, row)
            stats[row['status']] += 1
            if row['status'] == 'SOURCE_REFUSED':
                break
    return dict(queued=len(races), status='SOURCE_REFUSED' if stopped() else 'RESULT_QUEUE_CHECKED',
                **stats)
