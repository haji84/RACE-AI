from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts import keirin_race_history_ledger as ledger


class DailyRaceHistoryTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.args = (self.root/'config.json', self.root/'approval.json', self.root/'results', self.root/'history')
        self.args[0].write_text(json.dumps({
            key: dict(path=str(self.root/key), sha256='a'*64) for key in ledger.PIN_TYPES
        }))
        self.day = datetime(2026, 11, 29, 20, tzinfo=ZoneInfo('Asia/Tokyo'))

    def test_daily_snapshot_is_reused_after_readback(self):
        data = b'private derived evidence'
        digest = sha256(data).hexdigest()

        def reconcile(opts):
            opts.output.write_bytes(data)
            return dict(sha256=digest, stats=dict(rows=3))

        with patch.object(ledger, 'reconcile_files', side_effect=reconcile) as mocked:
            first = ledger.refresh_daily(*self.args, now=self.day)
            reused = ledger.refresh_daily(*self.args, now=self.day)
        self.assertEqual(first['status'], 'UPDATED_DAILY_LEDGER')
        self.assertEqual(reused['status'], 'REUSED_DAILY_LEDGER')
        self.assertEqual(reused['sha256'], digest)
        self.assertEqual(mocked.call_count, 1)

    def test_uncommitted_snapshot_is_preserved_and_rebuilt(self):
        state = self.args[-1]
        state.mkdir(mode=0o700)
        old = b'prior snapshot'
        path = state/'2026-11-29.private.jsonl.gz'
        path.write_bytes(old)

        def reconcile(opts):
            opts.output.write_bytes(b'rebuilt snapshot')
            return dict(sha256=sha256(b'rebuilt snapshot').hexdigest(), stats=dict(rows=3))

        with patch.object(ledger, 'reconcile_files', side_effect=reconcile):
            ledger.refresh_daily(*self.args, now=self.day)
        self.assertEqual(path.read_bytes(), b'rebuilt snapshot')
        prior = state/f'2026-11-29.{sha256(old).hexdigest()}.uncommitted.private.jsonl.gz'
        self.assertEqual(prior.read_bytes(), old)

    def test_supplement_preserves_full_source_facts_with_limited_independent_podium(self):
        row = dict(result_state='ended_cross_source', published_car_numbers=[1, 2, 3, 4],
                   published_podium=[4, 3, 2])
        observed = dict(riders=[dict(car=car, finish_rank=5-car) for car in (1, 2, 3, 4)],
                        source_url='https://www.winticket.jp/example', source_sha256='a'*64,
                        recorded_b=3, recorded_s=2, winning_method='差', race_grade='F1', race_stage='決勝')
        count = ledger.enrich_record(row, None, observed)
        self.assertEqual(count['winticket_two_source_podium_matched'], 1)
        self.assertEqual(len(row['winticket_result_observation']['riders']), 4)
        self.assertFalse(row['winticket_result_observation']['eligible_for_training'])
        row['published_podium'] = [4, 2, 3]
        count = ledger.enrich_record(row, None, observed)
        self.assertEqual(count['winticket_podium_disagreement'], 1)
