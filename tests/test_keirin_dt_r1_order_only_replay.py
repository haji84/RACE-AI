"""Exact settlement readback of protected synthetic DT-R1 order-only originals."""
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from research.chatgpt_dt_r1 import order_only_future_candidate
from research.chatgpt_dt_r1 import test_official_inputs
from scripts import keirin_dt_r1_future_settle as settlement
from scripts import keirin_dt_r1_order_only_replay as replay
from tests import test_keirin_dt_r1_future_shadow as fixtures


class OrderOnlyReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.FutureShadowTests.setUpClass()

    def setUp(self):
        fixture = self.fixture = fixtures.FutureShadowTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        historical = test_official_inputs.OfficialInputTests()
        historical.setUp()
        self.history_args = dict(history_records=[historical.history(historical.project())],
                                 history_verifier=historical.verifier)
        self.base_clock = fixture.current.isoformat()
        self.history = SimpleNamespace(arguments=self._history_arguments)
        baseline_report = fixture.produce(official_history=self.history)
        self.baseline_manifest = fixture.manifest()
        self.baseline_entry = next(e for e in self.baseline_manifest['entries'] if e['cipher'])
        baseline_raw = (fixture.output / self.baseline_entry['cipher']['file']).read_bytes()
        self.client, self.cache = object(), {}
        trained, venues = fixture.api.load_frozen(fixtures.ROOT)
        rows = {}
        with patch.object(settlement, 'OfficialHistory', return_value=self.history):
            settlement._forecast_from_original(self.baseline_entry, baseline_raw, self.baseline_manifest,
                fixture.store, fixture.rid, fixture.private, trained, venues, self.client, self.cache,
                feature_rows=rows)
        self.baseline_row, _ = rows[fixture.rid]
        fixture.current += timedelta(seconds=1)
        fixture.output = fixture.root / 'order-only'
        with patch.dict(os.environ, {'GITHUB_RUN_ID': '789'}):
            fixture.produce(order_only=True, official_history=self.history,
                codex_peer=dict(dt_producer_run_id=baseline_report['reader_run_id'],
                                dt_manifest_sha256=baseline_report['manifest_sha256']),
                codex_inputs={self.baseline_entry['slot_sha256']: (
                    self.baseline_row['input_sha256'], self.baseline_entry['clocks']['cutoff_at'],
                    self.base_clock, fixtures.digest(self.baseline_row['history_evidence']['official_support']))})
        self.manifest = fixture.manifest()
        self.entry = next(e for e in self.manifest['entries'] if e['cipher'])
        self.raw = (fixture.output / self.entry['cipher']['file']).read_bytes()
        self.trained = order_only_future_candidate.load_frozen(fixtures.ROOT)
        self.saved = fixtures.codec.decrypt_evidence(self.raw, fixture.private)

    def _history_arguments(self, payload, original, at):
        self.assertEqual(at, self.base_clock)
        self.assertEqual(original['race_id'], self.fixture.rid)
        return self.history_args

    def _replay(self, **overrides):
        fixture = self.fixture
        kwargs = dict(entry=self.entry, raw=self.raw, manifest=self.manifest, source=fixture.store,
            rid=fixture.rid, private=fixture.private, trained=self.trained,
            client=self.client, cache=self.cache, baseline_entry=self.baseline_entry,
            baseline_manifest=self.baseline_manifest, baseline_row=self.baseline_row,
            official_history=self.history)
        return replay.replay_order_only(**dict(kwargs, **overrides))

    def test_restores_exact_forecast_without_result_reads(self):
        restored = self._replay()
        self.assertTrue(restored == self.saved['forecast'])
        self.assertEqual(restored['prediction_at'], self.entry['clocks']['prediction_at'])
        self.assertGreater(restored['prediction_at'], self.base_clock)
        self.assertEqual(self.saved['shared_material']['history']['status'], 'INDEPENDENTLY_VERIFIED')
        self.assertNotIn('result', self.fixture.reads)

    def test_rejects_cipher_and_wrong_manifest_model(self):
        with self.assertRaisesRegex(replay.OrderOnlyReplayError, 'CIPHER'):
            self._replay(raw=self.raw[:-1])
        manifest = dict(self.manifest, model=self.baseline_manifest['model'])
        with self.assertRaisesRegex(replay.OrderOnlyReplayError, 'MANIFEST'):
            self._replay(manifest=manifest)

    def test_rejects_wrong_baseline_manifest(self):
        manifest = deepcopy(self.baseline_manifest)
        manifest['summary']['reader_run_id'] = '123'
        with self.assertRaisesRegex(replay.OrderOnlyReplayError, 'BASELINE_PEER'):
            self._replay(baseline_manifest=manifest)

    def test_rejects_changed_cutoff_and_clock_order(self):
        fixture = self.fixture
        index = deepcopy(fixture.store.index)
        index['originals'][fixture.rid]['cutoff_at'] = fixture.current.isoformat()
        source = SimpleNamespace(day=fixture.day, head=fixture.store.head,
                                 index=index, read=fixture.store.read)
        with self.assertRaisesRegex(replay.OrderOnlyReplayError, 'CLOCK'):
            self._replay(source=source)
        manifest = deepcopy(self.manifest)
        entry = next(e for e in manifest['entries'] if e['cipher'])
        entry['clocks']['input_at'] = (fixture.current + timedelta(seconds=1)).isoformat()
        with self.assertRaisesRegex(replay.OrderOnlyReplayError, 'CLOCK'):
            self._replay(entry=entry, manifest=manifest)

    def test_rejects_changed_archived_source_and_history(self):
        fixture = self.fixture
        index = deepcopy(fixture.store.index)
        index['originals'][fixture.rid]['cipher_sha256'] = 'f' * 64
        source = SimpleNamespace(day=fixture.day, head=fixture.store.head,
                                 index=index, read=fixture.store.read)
        with self.assertRaisesRegex(replay.OrderOnlyReplayError, 'SOURCE'):
            self._replay(source=source)
        with self.assertRaisesRegex(replay.OrderOnlyReplayError, 'BASELINE_HISTORY'):
            self._replay(official_history=SimpleNamespace(arguments=lambda *_: {}))

    def test_rejects_unbound_decryption_callback(self):
        saved = deepcopy(self.saved)
        saved['forecast']['scope'] = 'CHANGED'
        with self.assertRaisesRegex(replay.OrderOnlyReplayError, 'PLAINTEXT'):
            self._replay(read_forecast_evidence=lambda _: saved)

    def test_rejects_a_resealed_candidate_with_a_modified_forecast(self):
        fixture = self.fixture
        saved = deepcopy(self.saved)
        saved['forecast']['scope'] = 'CHANGED'
        raw = fixtures.codec.seal_evidence(saved, fixture.public, fixture.day, saved['observed_at'])
        manifest = deepcopy(self.manifest)
        entry = next(e for e in manifest['entries'] if e['cipher'])
        entry['cipher'].update(sha256=sha256(raw).hexdigest(), bytes=len(raw),
            plaintext_sha256=fixtures.codec._checked_cipher(raw)['evidence_plaintext_sha256'])
        with self.assertRaisesRegex(replay.OrderOnlyReplayError, 'FORECAST_CHANGED'):
            self._replay(entry=entry, raw=raw, manifest=manifest)
