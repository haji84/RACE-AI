from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from scripts.keirin_capture_public_two_sources import SourceCaptureError
from scripts import keirin_winticket_archive as archive

DAY = date(2024, 1, 1)
NEXT = date(2024, 1, 2)
BASE = 'https://www.winticket.jp'
RESULT = '/keirin/komatsushima/raceresult/2023123173/2/'
CALENDAR = ('date_jst,venue_code,all_races,cancelled_races\n'
            '2024-01-01,73,1-3,3\n'
            '2024-01-02,73,1,\n')


def board(day, anchors):
    return (f'<main><h1>{day.year}年{day.month}月{day.day}日 競輪 結果</h1>'
            + ''.join(f'<a href="{url}">{label}</a>' for url, label in anchors)
            + '</main>').encode()


def read_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


class WinticketArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        rights = self.root / 'rights.txt'
        rights.write_bytes(b'fictional offline receipt')
        self.approval = self.root / 'approval.json'
        self.approval.write_text(json.dumps({
            'source_host': 'www.winticket.jp',
            'reviewer': 'fixture',
            'permission_basis': 'owner_attestation',
            'rights_ref': rights.name,
            'rights_sha256': sha256(rights.read_bytes()).hexdigest(),
            'first_race_date': DAY.isoformat(),
            'last_race_date': NEXT.isoformat(),
            'will_write_source_media': False,
            'allowed_uses': ['ordinary_playback_analysis', 'history_analysis', 'private_model_training'],
        }))
        self.calendar = self.root / 'calendar.csv'
        self.calendar.write_text(CALENDAR)
        self.state = self.root / 'state'

    def run_archive(self, fetch, **kwargs):
        return archive.run_archive(self.approval, self.calendar, self.state, DAY, NEXT,
                                   limit_days=kwargs.pop('limit_days', 1), fetch=fetch, **kwargs)

    def test_exact_visible_link_reconciles_to_calendar_and_result_url(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return board(DAY, [(RESULT + '1', '1R'), (RESULT + '3', '3R'),
                               (RESULT + '4', '4R'), (RESULT + '1', '1R')])

        stats = self.run_archive(fetch)
        self.assertEqual(calls, [BASE + '/keirin/results/20240101'])
        self.assertEqual(stats['source_calls'], 1)
        rows = {r['race_id']: r for r in read_rows(self.state / 'reconciliation.jsonl')}
        self.assertEqual({k: r['status'] for k, r in rows.items()}, {
            '20240101-73-01': 'RESULT_URL_LINKED',
            '20240101-73-02': 'NOT_LISTED',
            '20240101-73-03': 'CANCELLED',
            '20240101-73-04': 'WINTICKET_ONLY_UNVERIFIED',
            '20240102-73-01': 'DATE_NOT_CHECKED',
        })
        queue = read_rows(self.state / 'replay-queue.jsonl')
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]['race_detail_url'], BASE + RESULT + '1')
        self.assertEqual(queue[0]['meeting_start'], '2023-12-31')
        self.assertEqual(queue[0]['meeting_day'], 2)
        self.assertFalse(queue[0]['replay_playable_verified'])
        self.assertEqual((self.state / 'replay-queue.jsonl').stat().st_mode & 0o777, 0o600)

        result = self.run_archive(lambda url: board(NEXT, [(RESULT.replace('/2/', '/3/') + '1', '1R')]))
        self.assertEqual(result['source_calls'], 1)
        self.assertEqual(len(read_rows(self.state / 'replay-queue.jsonl')), 2)

        result = self.run_archive(lambda url: self.fail(f'duplicate request {url}'))
        self.assertEqual(result['source_calls'], 0)
        self.assertEqual(result['date_counts']['VERIFIED_BOARD'], 2)

    def test_cli_reuses_one_browser_for_pending_dates_without_launching_when_idle(self):
        args = [
            'keirin_winticket_archive', '--source-approval', str(self.approval),
            '--calendar', str(self.calendar), '--state-dir', str(self.state),
            '--start', DAY.isoformat(), '--end', NEXT.isoformat(), '--limit-days', '2',
            '--browser', 'offline-fixture-browser', '--headless',
        ]
        fetch = Mock(side_effect=[
            board(DAY, [(RESULT + '1', '1R')]),
            board(NEXT, [(RESULT.replace('/2/', '/3/') + '1', '1R')]),
        ])
        with patch('sys.argv', args), patch.object(archive, 'board_browser') as browser:
            context = browser.return_value
            context.__enter__.return_value = fetch
            source_calls = []
            for _ in range(2):
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(archive.main(), 0)
                source_calls.append(json.loads(output.getvalue())['source_calls'])

        self.assertEqual(source_calls, [2, 0])
        browser.assert_called_once_with('offline-fixture-browser', headless=True)
        context.__exit__.assert_called_once()
        self.assertEqual(fetch.call_args_list, [
            call(BASE + '/keirin/results/20240101'),
            call(BASE + '/keirin/results/20240102'),
        ])

    def test_ambiguous_dates_and_links_remain_unresolved(self):
        html = board(DAY, [(RESULT + '1', '2R')])
        stats = self.run_archive(lambda _: html)
        self.assertEqual(stats['date_counts']['DATE_UNRESOLVED'], 1)
        self.assertEqual(stats['race_status_counts']['DATE_UNRESOLVED'], 2)
        self.assertFalse(read_rows(self.state / 'replay-queue.jsonl'))
        for invalid in (
            board(NEXT, [(RESULT + '1', '1R')]),
            board(DAY, [(RESULT.replace('/2/', '/3/') + '1', '1R')]),
            board(DAY, [(RESULT + '1', '1R'), (RESULT.replace('komatsushima', 'other') + '1', '1R')]),
        ):
            with self.assertRaises(ValueError):
                archive.parse_board(invalid, DAY)

    def test_refusal_is_durable_and_prevents_further_requests(self):
        calls = []

        def refused(url):
            calls.append(url)
            raise SourceCaptureError('PROVIDER_DENIED_OR_RATE_LIMITED_STOP', http_status=429)

        stats = self.run_archive(refused, limit_days=2)
        self.assertEqual(stats['status'], 'SOURCE_REFUSED')
        self.assertEqual(len(calls), 1)
        witness = self.state / 'days' / '2024-01-01.json'
        marker = self.state / 'observed-results' / 'source-stop.json'
        self.assertEqual(marker.read_bytes(), witness.read_bytes())
        stats = self.run_archive(lambda url: self.fail(f'request after refusal {url}'))
        self.assertEqual(stats['status'], 'SOURCE_REFUSED')
        self.assertEqual(stats['source_calls'], 0)

    def test_replay_refusal_during_date_pause_blocks_the_next_page(self):
        self.state.mkdir(mode=0o700)
        marker = self.state / 'observed-results' / 'source-stop.json'
        marker.parent.mkdir(parents=True, mode=0o700)
        calls = []

        def fetch(url):
            calls.append(url)
            return board(DAY, [(RESULT + '1', '1R')])

        def refuse_from_replay(_):
            marker.write_bytes(b'original replay refusal\n')

        stats = self.run_archive(fetch, limit_days=2, pause=refuse_from_replay)
        self.assertEqual(calls, [archive.board_url(DAY)])
        self.assertEqual(stats['source_calls'], 1)
        self.assertEqual(stats['status'], 'SOURCE_REFUSED')
        self.assertEqual(stats['date_counts'], {'VERIFIED_BOARD': 1, 'DATE_NOT_CHECKED': 1})
        self.assertEqual(marker.read_bytes(), b'original replay refusal\n')
        self.assertEqual(len(read_rows(self.state / 'replay-queue.jsonl')), 1)

    def test_shared_refusal_during_the_final_date_fetch_holds_the_result_phase(self):
        self.state.mkdir(mode=0o700)
        marker = self.state / 'observed-results' / 'source-stop.json'
        marker.parent.mkdir(parents=True, mode=0o700)

        def fetch(_):
            marker.write_bytes(b'original replay refusal\n')
            return board(DAY, [(RESULT + '1', '1R')])

        report = self.run_archive(fetch)
        self.assertEqual(report['source_calls'], 1)
        self.assertEqual(report['status'], 'SOURCE_REFUSED')
        self.assertEqual(read_rows(self.state / 'summary.json'), [report])
        self.assertEqual(marker.read_bytes(), b'original replay refusal\n')

    def test_outside_approval_never_calls_source(self):
        with self.assertRaisesRegex(ValueError, 'approval'):
            archive.run_archive(self.approval, self.calendar, self.state,
                                date(2023, 12, 31), DAY, limit_days=1,
                                fetch=lambda url: self.fail(str(url)))

    def test_an_empty_page_without_an_explicit_no_race_notice_is_unresolved(self):
        with self.assertRaises(ValueError):
            archive.parse_board(board(DAY, []), DAY)
        self.assertEqual(archive.parse_board(
            '<main><h1>2024年1月1日 競輪 結果</h1><p>開催はありません</p></main>'.encode(), DAY), {})

    def test_unresolved_retry_preserves_old_witness_and_does_not_retry_verified_dates(self):
        self.run_archive(lambda _: board(DAY, []))
        original = (self.state / 'days/2024-01-01.json').read_bytes()
        result = self.run_archive(
            lambda url: board(NEXT, [(RESULT.replace('/2/', '/3/') + '1', '1R')]) if url.endswith('20240102')
            else board(DAY, [(RESULT + '1', '1R')]), limit_days=2, retry_unresolved=True, pause=lambda _: None)
        self.assertEqual(result['date_counts']['VERIFIED_BOARD'], 2)
        self.assertEqual(result['source_calls'], 2)
        seen = list((self.state / 'attempts').glob('*.json'))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].read_bytes(), original)
        result = self.run_archive(lambda url: self.fail(f'retried successful date {url}'), retry_unresolved=True)
        self.assertEqual(result['source_calls'], 0)

    def test_new_result_and_a_new_jst_day_enter_the_same_following_queue(self):
        config = json.loads(self.approval.read_bytes())
        del config['last_race_date']
        self.approval.write_text(json.dumps(dict(config, rolling_calendar=True)))
        ledger = self.root / 'corpus.sqlite'
        stamp = '2024-01-01T11:00:00+09:00'
        with sqlite3.connect(ledger) as db:
            db.execute('CREATE TABLE replay_calendar (id, day, state, result_commit, result_observed_at)')
            db.executemany('INSERT INTO replay_calendar VALUES (?,?,?,?,?)', [
                ('20240101-73-01', DAY.isoformat(), 'ended_cross_source', 'a'*40, stamp),
                ('20240101-73-02', DAY.isoformat(), 'scheduled', None, None),
                ('20240101-73-03', DAY.isoformat(), 'cancelled', None, None),
            ])
        calls = []

        def fetch(url):
            calls.append(url)
            if url == archive.board_url(DAY):
                return board(DAY, [(RESULT+str(n), f'{n}R') for n in range(1, 4)])
            self.assertEqual(url, archive.board_url(NEXT))
            return board(NEXT, [(RESULT.replace('/2/', '/3/')+'1', '1R')])

        result = archive.run_following_archive(
            self.approval, ledger, self.state, fetch=fetch, limit_days=1, limit_results=0,
            now=datetime.fromisoformat('2024-01-02T00:05:00+09:00'),
        )
        self.assertEqual(result['published_calendar_states'], {'ended_cross_source': 1, 'scheduled': 1, 'cancelled': 1})
        queue = self.state / archive.FOLLOWING / 'replay-queue.jsonl'
        self.assertEqual([row['race_id'] for row in read_rows(queue)], ['20240101-73-01'])
        with sqlite3.connect(ledger) as db:
            db.execute("UPDATE replay_calendar SET state='ended_cross_source', result_commit=?, result_observed_at=? "
                       "WHERE id='20240101-73-02'", ('b'*40, stamp))
            db.execute('INSERT INTO replay_calendar VALUES (?,?,?,?,?)',
                       ('20240102-73-01', NEXT.isoformat(), 'ended_cross_source', 'c'*40, '2024-01-02T11:00:00+09:00'))
        result = archive.run_following_archive(
            self.approval, ledger, self.state, fetch=fetch, limit_days=1, limit_results=0,
            now=datetime.fromisoformat('2024-01-02T12:00:00+09:00'),
        )
        self.assertEqual(calls, [archive.board_url(DAY)])
        self.assertEqual(result['last'], DAY.isoformat())
        self.assertEqual([row['race_id'] for row in read_rows(queue)], ['20240101-73-01', '20240101-73-02'])
        result = archive.run_following_archive(
            self.approval, ledger, self.state, fetch=fetch, limit_days=1, limit_results=0,
            now=datetime.fromisoformat('2024-01-03T00:05:00+09:00'),
        )
        self.assertEqual(calls, [archive.board_url(DAY), archive.board_url(NEXT)])
        self.assertEqual(result['last'], NEXT.isoformat())
        self.assertEqual([row['race_id'] for row in read_rows(queue)],
                         ['20240101-73-01', '20240101-73-02', '20240102-73-01'])
        marker = archive.source_stop_marker(self.state)
        archive.publish_source_stop(marker, {'status':'SOURCE_REFUSED'})
        blocked = archive.run_following_archive(
            self.approval, ledger, self.state, fetch=lambda url: self.fail(url), limit_days=1, limit_results=0,
            now=datetime.fromisoformat('2024-01-02T12:01:00+09:00'),
        )
        self.assertEqual(blocked['status'], 'SOURCE_REFUSED')

    def test_gap_retry_keeps_the_existing_route_if_the_updated_board_is_incomplete(self):
        self.run_archive(lambda _: board(DAY, [(RESULT+'1', '1R')]))
        path = self.state / 'days' / (DAY.isoformat()+'.json')
        old = path.read_bytes()
        stats = self.run_archive(
            lambda _: board(DAY, [(RESULT+'2', '2R')]), gap_retry_after=timedelta(days=1),
            now=datetime.now(timezone.utc)+timedelta(days=2),
        )
        self.assertEqual(stats['source_calls'], 1)
        self.assertEqual(read_rows(path)[0]['last_refresh_status'], 'VERIFIED_BOARD')
        self.assertEqual([r['race_id'] for r in read_rows(self.state/'replay-queue.jsonl')], ['20240101-73-01'])
        self.assertEqual(list((self.state/'attempts').glob('*.json'))[0].read_bytes(), old)
