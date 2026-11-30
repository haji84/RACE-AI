from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from scripts.keirin_capture_public_two_sources import SourceCaptureError
from scripts.keirin_winticket_result import SCHEMA, parse_result, run_results
from scripts.keirin_video_sources import load_source_approval


RACE = '20240101-24-01'
URL = 'https://www.winticket.jp/keirin/utsunomiya/raceresult/2024010124/1/1'


def detail(third_status='3', third_path='/keirin/cyclist/010003'):
    return f"""
        <html><head><title>宇都宮競輪 第４４回下野新聞社杯（2024年1月1日)1レース 結果【ウィンチケット競輪】</title></head>
        <body><h1>1 R F2 A級チャレンジ予選 終了 2024年1月1日</h1>
        <table><thead><tr><th>着</th><th>車</th><th>選手名</th><th>着差</th>
        <th>上り</th><th>決</th><th>SB</th></tr></thead><tbody>
        <tr><td>2</td><td>4</td><td><a href="/keirin/cyclist/010004">青選手</a></td>
        <td>３車身</td><td>15.2</td><td>逃</td><td>B</td></tr>
        <tr><td>1</td><td>1</td><td><a href="/keirin/cyclist/010001">白選手</a></td>
        <td></td><td>14.5</td><td>捲</td><td>S</td></tr>
        <tr><td>{third_status}</td><td>3</td><td><a href="{third_path}">赤選手</a></td>
        <td></td><td></td><td></td><td></td></tr></tbody></table></body></html>
    """.encode()


class WinticketResultTest(TestCase):
    def test_registration_and_finish_keep_their_race_car(self):
        received = parse_result(detail(third_status='欠'), RACE, URL)
        self.assertEqual(received['winning_method'], '捲')
        self.assertEqual(received['recorded_b'], 4)
        self.assertEqual(received['race_grade'], 'F2')
        self.assertEqual(received['race_stage'], '予選')
        self.assertEqual(received['winners'], [1])
        self.assertEqual(received['riders'][0]['registration'], '010001')
        self.assertEqual(received['riders'][1]['status'], 'absent')

    def test_foreign_and_duplicated_profile_ids_are_rejected(self):
        for path in ('https://other.example/keirin/cyclist/010003', '/keirin/cyclist/010001'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                parse_result(detail(third_path=path), RACE, URL)

    def test_two_winners_have_no_single_deciding_method(self):
        received = parse_result(detail(third_status='1同着'), RACE, URL)
        self.assertEqual(received['winners'], [1, 3])
        self.assertIsNone(received['winning_method'])

    def test_disqualified_rider_keeps_registration_when_detail_cells_are_collapsed(self):
        crowded = detail(third_status='失').decode().replace(
            '<td><a href="/keirin/cyclist/010003">赤選手</a></td>\n        '
            '<td></td><td></td><td></td><td></td>',
            '<td colspan="5"><a href="/keirin/cyclist/010003">赤選手</a></td>',
        )
        received = parse_result(crowded.encode(), RACE, URL)
        third = received['riders'][1]
        self.assertEqual(third['registration'], '010003')
        self.assertEqual(third['status'], 'disqualified')
        self.assertIsNone(third['finish_rank'])
        self.assertIsNone(third['marks'])
        self.assertIsNone(received['recorded_b'])


class WinticketResultStopTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        rights = root / 'rights.txt'
        rights.write_bytes(b'fictional offline receipt')
        self.approval = root / 'approval.json'
        self.approval.write_text(json.dumps({
            'source_host': 'www.winticket.jp',
            'reviewer': 'fixture',
            'permission_basis': 'owner_attestation',
            'rights_ref': rights.name,
            'rights_sha256': sha256(rights.read_bytes()).hexdigest(),
            'first_race_date': '2024-01-01',
            'last_race_date': '2024-01-01',
            'will_write_source_media': False,
            'allowed_uses': ['ordinary_playback_analysis', 'history_analysis', 'private_model_training'],
        }))
        self.state = root / 'observed-results'
        self.state.mkdir(mode=0o700)
        self.stop = self.state / 'source-stop.json'
        self.queue = root / 'queue.jsonl'
        self.queue.write_text(''.join(
            json.dumps({'race_id': race, 'race_detail_url': url,
                        'status': 'RESULT_URL_LINKED', 'calendar_race': True}) + '\n'
            for race, url in ((RACE, URL), (RACE[:-1] + '2', URL[:-1] + '2'))
        ))

    def test_newest_result_first_does_not_bypass_saved_older_refusal(self):
        config = json.loads(self.approval.read_bytes())
        self.approval.write_text(json.dumps(dict(config, last_race_date='2024-01-02')))
        later, later_url = '20240102-24-01', URL.replace('/1/1', '/2/1')
        with self.queue.open('a') as out:
            out.write(json.dumps(dict(race_id=later, race_detail_url=later_url,
                                      status='RESULT_URL_LINKED', calendar_race=True)) + '\n')
        calls = []

        def fetch(url):
            calls.append(url)
            return detail().decode().replace('2024年1月1日', '2024年1月2日').encode()

        first = run_results(self.approval, self.queue, self.state, fetch=fetch, limit=1, newest_first=True)
        self.assertEqual(calls, [later_url])
        self.assertEqual(first['RESULT_OBSERVED'], 1)
        approved = load_source_approval(self.approval, continuous=False, analysis_only=True)
        old = self.state / (RACE + '.json')
        old.write_text(json.dumps(dict(schema=SCHEMA, race_id=RACE, source_url=URL,
                                       decision_sha256=approved.decision_sha256, status='SOURCE_REFUSED')))
        refused = run_results(self.approval, self.queue, self.state, fetch=fetch, limit=2, newest_first=True)
        self.assertEqual((refused['status'], refused['attempted']), ('SOURCE_REFUSED', 0))
        self.assertEqual(calls, [later_url])

    def test_shared_stop_during_pause_preserves_completed_result(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return detail()

        def refuse_from_replay(_):
            self.stop.write_bytes(b'original replay refusal\n')

        report = run_results(self.approval, self.queue, self.state, fetch=fetch, limit=2, pause=refuse_from_replay)
        self.assertEqual(calls, [URL])
        self.assertEqual(report['status'], 'SOURCE_REFUSED')
        self.assertEqual(report['attempted'], 1)
        self.assertEqual(report['RESULT_OBSERVED'], 1)
        self.assertTrue((self.state / (RACE + '.json')).exists())
        self.assertEqual(self.stop.read_bytes(), b'original replay refusal\n')

    def test_concurrent_provider_denial_preserves_both_evidence_records(self):
        def fetch(_):
            self.stop.write_bytes(b'original replay refusal\n')
            raise SourceCaptureError('fixture denial', http_status=429)

        report = run_results(self.approval, self.queue, self.state, fetch=fetch, limit=2)
        self.assertEqual(report['status'], 'SOURCE_REFUSED')
        self.assertEqual(report['attempted'], 1)
        self.assertEqual(self.stop.read_bytes(), b'original replay refusal\n')
        self.assertEqual(json.loads((self.state / (RACE + '.json')).read_bytes())['http_status'], 429)
