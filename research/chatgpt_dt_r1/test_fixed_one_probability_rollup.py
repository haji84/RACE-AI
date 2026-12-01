"""Check population binding and the public boundary using invented outcomes."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1 import fixed_one_probability_audit as stored
from research.chatgpt_dt_r1.test_fixed_one_probability_audit import forecast, outcome
from scripts import keirin_dt_r1_probability_rollup as rollup


def sample(day, case, first_probability, *, hit):
    race_id = day.replace('-', '') + '24' + str(case).zfill(2)
    entry = dict(forecast(race_id), day=day, prediction_at=f'{day}T10:40:00+09:00',
                 cutoff_at=f'{day}T11:02:00+09:00')
    for ticket in entry['trifectas']:
        ticket['probability'] = first_probability if ticket['cars'] == [1, 2, 3] else (1 - first_probability) / 5
    entry['exactas'] = [dict(cars=t['cars'][:2], probability=t['probability']) for t in entry['trifectas']]
    result = dict(outcome(race_id), day=day, top3=[1, 2, 3] if hit else [3, 2, 1])
    result['probability_evidence'].update(result_at=f'{day}T11:07:00+09:00',
        official_result_observed_at=f'{day}T11:06:00+09:00', cipher_sha256=f'{case:064x}')
    return stored._observe(entry, result, f'{case + 100:064x}')


def packet(day, run, cases):
    safe = dict(day_jst=day, reader_run_id=run, model_sha256=rollup.MODEL_SHA, schema=stored.SCHEMA,
        registered_races=len(cases) + 1, replayed_forecasts=len(cases), scored_races=len(cases),
        state='SEALED', calibration_status='MEASUREMENT_ONLY')
    return dict(safe, safe_report=dict(safe), markets={market: stored._summarize(cases, market)
                                                       for market in stored.MARKETS})


class FixedOneRollupTests(unittest.TestCase):
    def setUp(self):
        self.first = '2026-11-28'
        self.last = '2026-11-29'
        self.pins = {self.first: rollup.AuditPin('first', '123', 2, 'a' * 64),
                     self.last: rollup.AuditPin('last', '456', 1, 'b' * 64)}
        self.packets = {
            self.first: packet(self.first, '123', [sample(self.first, 1, .91, hit=True),
                                                   sample(self.first, 2, .65, hit=False)]),
            self.last: packet(self.last, '456', [sample(self.last, 3, .82, hit=True)]),
        }

    def test_thresholds_and_brier_use_all_verified_rows_and_publish_only_aggregates(self):
        result = rollup.combine(self.packets, pins=self.pins)
        tri = result['markets']['trifecta']
        self.assertEqual(result['registered_races'], 5)
        self.assertEqual(result['scored_races'], 3)
        self.assertEqual(tri['hits'], 2)
        self.assertEqual(tri['raw_thresholds'], [{'at_least': .9, 'n': 1, 'hits': 1},
                                                 {'at_least': .8, 'n': 2, 'hits': 2},
                                                 {'at_least': .6, 'n': 3, 'hits': 2}])
        self.assertAlmostEqual(tri['binary_brier'], ((.91 - 1)**2 + .65**2 + (.82 - 1)**2) / 3, places=6)
        raw = json.dumps(result)
        for forbidden in ('observations', 'selected_tickets', 'race_id', '202611282401', '0.91', 'forecast_cipher_sha256'):
            self.assertNotIn(forbidden, raw)

    def test_rejects_missing_date_wrong_original_count_and_inconsistent_market_lineage(self):
        with self.assertRaisesRegex(ValueError, 'ROLLUP_DAYS'):
            rollup.combine({self.first: self.packets[self.first]}, pins=self.pins)
        for field, changed, reason in (
                ('reader_run_id', '789', 'ROLLUP_REPORT_IDENTITY'),
                ('scored_races', 2, 'ROLLUP_REPORT_IDENTITY')):
            modified = deepcopy(self.packets)
            modified[self.last][field] = modified[self.last]['safe_report'][field] = changed
            with self.assertRaisesRegex(ValueError, reason):
                rollup.combine(modified, pins=self.pins)
        modified = deepcopy(self.packets)
        modified[self.last]['markets']['exacta']['observations'][0]['forecast_cipher_sha256'] = 'f' * 64
        with self.assertRaisesRegex(ValueError, 'ROLLUP_SHARED_RESULT_AND_FORECAST'):
            rollup.combine(modified, pins=self.pins)

    def test_late_forecast_does_not_enter_the_frozen_cohort(self):
        self.packets[self.last]['markets']['exacta']['observations'][0]['prediction_at'] = f'{self.last}T10:55:00+09:00'
        with self.assertRaisesRegex(ValueError, 'ROLLUP_RESULT_CLOCK'):
            rollup.combine(self.packets, pins=self.pins)


class FixedOneRollupSourceTests(unittest.TestCase):
    DECEMBER_CODE = 'd549764bef9568e5b46c8f3d88d2a1ea9c7da24c'
    DECEMBER_PATH = 'research/chatgpt_dt_r1/evidence/20261201-blind-day/dt-r1-fixed-one-probability-1955.sealed.json'
    DECEMBER_SHA = '1e41eba7362c4af1821f7445a59d48995dfd109b0ef89523cb0dabb1ae34ec3b'

    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.pins = rollup.AUDITS
        self.ciphers = {day: f'synthetic ciphertext {day}'.encode() for day in self.pins}
        self.inputs = {day: packet(day, pin.run_id, [
            sample(day, number, .6 if day == '2026-12-01' else .2, hit=number == 1)
            for number in range(1, pin.scored + 1)
        ]) for day, pin in self.pins.items()}

    def _run(self, *, bad_commit=False, bad_digest=False):
        commits = []
        paths = {(pin.archive_commit, pin.path): day for day, pin in self.pins.items()}

        def cmd(_, command, *args):
            if command == 'fetch':
                commits.append(args[-1])
            if command == 'rev-parse':
                commit = commits[-1]
                return 0, '0' * 40 if bad_commit and commit == self.DECEMBER_CODE else commit
            return 0, ''

        def read(_, commit, path, **kwargs):
            day = paths[commit, path]
            return b'substitute' if bad_digest and day == '2026-12-01' else self.ciphers[day]

        decode = Mock(side_effect=lambda raw: self.inputs[next(day for day, value in self.ciphers.items() if value == raw)])
        with (patch.object(rollup.continuation, '_runtime', return_value=(None, self.root, None, None, 'c' * 40)),
              patch.object(rollup.codec, 'verified_evidence_reader', return_value=decode),
              patch.object(rollup.archive, '_cmd', side_effect=cmd),
              patch.object(rollup.archive, 'read_blob_bytes', side_effect=read) as blobs,
              patch.object(rollup, 'AUDITS', {day: type(pin)(pin.path, pin.run_id, pin.scored, sha256(
                  self.ciphers[day]).hexdigest(), pin.archive_commit) for day, pin in self.pins.items()}),
              patch.dict(rollup.os.environ, GITHUB_RUN_ID='123')):
            if bad_commit or bad_digest:
                error = 'ROLLUP_ARCHIVE_COMMIT' if bad_commit else 'ROLLUP_CIPHER_SHA'
                with self.assertRaisesRegex(ValueError, error):
                    rollup.run(repo=self.root, private_root=self.root, owner_public_pem=None, owner_private_pem=b'')
                self.assertNotIn(self.ciphers['2026-12-01'], [call.args[0] for call in decode.call_args_list])
                if bad_commit:
                    self.assertNotIn(self.DECEMBER_CODE, [call.args[1] for call in blobs.call_args_list])
                return None
            result = rollup.run(repo=self.root, private_root=self.root, owner_public_pem=None, owner_private_pem=b'')
        self.assertEqual(commits, [rollup.ARCHIVE_COMMIT, self.DECEMBER_CODE])
        self.assertEqual([(call.args[1], call.args[2]) for call in blobs.call_args_list], list(paths))
        return result

    def test_four_days_keep_fixed_population_and_report_each_verified_commit(self):
        pin = self.pins['2026-12-01']
        self.assertEqual((pin.archive_commit, pin.path, pin.cipher_sha256, pin.run_id, pin.scored),
                         (self.DECEMBER_CODE, self.DECEMBER_PATH, self.DECEMBER_SHA, '46628820764', 16))
        self.assertEqual(self.pins['2026-11-28'].cipher_sha256,
                         '289a9219d233cdbd4e4a9d73367ab49ed8efb0b9ad62ecb45e45fbb58b1b7366')
        self.assertEqual(self.pins['2026-11-29'].cipher_sha256,
                         '2d5c4ec5a21c007615a9ff7002a576135afa1da8a7cbbfe1b5efe731db7cb99b')
        self.assertEqual(self.pins['2026-11-30'].cipher_sha256,
                         'c5aa33cd22bfa6dfd7adb00966c96f27ac4340511e6a0a6fa88598241cd8d1fa')
        report = self._run()
        self.assertEqual(report['scored_races'], 127)
        self.assertEqual(report['source_archive_commit'], rollup.ARCHIVE_COMMIT)
        self.assertEqual(report['source_archive_commits'], {
            '2026-11-28': rollup.ARCHIVE_COMMIT, '2026-11-29': rollup.ARCHIVE_COMMIT,
            '2026-11-30': rollup.ARCHIVE_COMMIT, '2026-12-01': self.DECEMBER_CODE})
        self.assertEqual(report['state'], 'FIXED_ONE_RAW_RELIABILITY_MEASURED')
        self.assertEqual(report['calibration_status'], 'RAW_MEASUREMENT_ONLY')
        for market in report['markets'].values():
            self.assertEqual(market['raw_thresholds'], [{'at_least': .9, 'n': 0, 'hits': 0},
                                                        {'at_least': .8, 'n': 0, 'hits': 0},
                                                        {'at_least': .6, 'n': 16, 'hits': 1}])
        for field in ('observations', 'selected_tickets', 'forecast_cipher_sha256', '202612012401'):
            self.assertNotIn(field, json.dumps(report))

    def test_wrong_december_commit_holds_before_read(self):
        self._run(bad_commit=True)

    def test_wrong_december_digest_holds_before_decoding(self):
        self._run(bad_digest=True)
