"""Exact settlement readback of protected synthetic DT-R1 order-only originals."""
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
from itertools import permutations
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from research.chatgpt_dt_r1 import order_only_future_candidate, replay_numerics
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
        self.baseline_report = baseline_report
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
        self.trained = order_only_future_candidate.load_frozen(fixtures.ROOT)
        self._produce_order_only()

    def _produce_order_only(self, output='order-only', **options):
        fixture = self.fixture
        fixture.current += timedelta(seconds=1)
        fixture.output = fixture.root / output
        with patch.dict(os.environ, {'GITHUB_RUN_ID': '789'}):
            report = fixture.produce(order_only=True, official_history=self.history,
                codex_peer=dict(dt_producer_run_id=self.baseline_report['reader_run_id'],
                                dt_manifest_sha256=self.baseline_report['manifest_sha256']),
                codex_inputs={self.baseline_entry['slot_sha256']: (
                    self.baseline_row['input_sha256'], self.baseline_entry['clocks']['cutoff_at'],
                    self.base_clock, fixtures.digest(self.baseline_row['history_evidence']['official_support']))},
                **options)
        self.manifest = fixture.manifest()
        self.entry = next((e for e in self.manifest['entries'] if e['cipher']), None)
        self.raw = (fixture.output / self.entry['cipher']['file']).read_bytes() if self.entry else None
        self.saved = fixtures.codec.decrypt_evidence(self.raw, fixture.private) if self.raw else None
        return report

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

    def test_numerical_diagnosis_compares_the_full_saved_forecast_without_admitting_a_mismatch(self):
        native_forecast = order_only_future_candidate.forecast

        def change_only_expected_rank(*args, **kwargs):
            forecast = native_forecast(*args, **kwargs)
            forecast['riders'][0]['expected_rank'] += 1e-13
            return forecast

        with (patch.object(replay_numerics, '_profiles', return_value={'default': {}}),
              patch.object(order_only_future_candidate, 'forecast', side_effect=change_only_expected_rank)):
            probe = replay_numerics.OrderNumericalProbe(fixtures.ROOT, order_only=True)
            with self.assertRaisesRegex(replay.OrderOnlyReplayError, 'ORDER_ONLY_REPLAY_FORECAST_CHANGED'):
                self._replay(numerical_probe=probe)

        report = probe.report()
        self.assertEqual(report['probed_forecasts'], 1)
        self.assertEqual(report['profiles']['default']['expected_matches'], 1)
        self.assertEqual(report['profiles']['default']['native_matches'], 0)
        self.assertNotIn(self.fixture.rid, str(report))
        self.assertNotIn('expected_rank', str(report))
        self.assertNotIn('result', self.fixture.reads)

    def _half_lap_variant(self):
        data = dict(self.history_args, history_records=deepcopy(self.history_args['history_records']))
        prior = data['history_records'][0]
        prior['result_rows'][0]['half_lap_seconds'] = 13.7
        return data

    def test_half_lap_research_reuses_exact_clock_and_preserves_retained_forecast(self):
        def from_pinned_history(payload, original, at):
            self.assertEqual(at, self.base_clock)
            self.assertEqual(original['race_id'], self.fixture.rid)
            return self._half_lap_variant()

        trials = {}
        restored = self._replay(half_lap_history=SimpleNamespace(arguments=from_pinned_history),
                                half_lap_trials=trials)
        self.assertEqual(restored, self.saved['forecast'])
        plan = trials[self.fixture.rid]
        self.assertIsNone(plan.get('hold'))
        self.assertEqual(plan['prior_timed_race_exposures'], 1)
        self.assertEqual(plan['prior_timed_rider_finish_exposures'], 1)
        self.assertTrue(plan['features_changed'])
        self.assertEqual(plan['forecast']['input_sha256'], restored['input_sha256'])
        self.assertNotIn('result', self.fixture.reads)

    def test_sealed_half_lap_pair_replays_and_tampering_holds_only_the_study(self):
        def from_pinned_history(payload, original, at):
            self.assertEqual(at, self.base_clock)
            self.assertEqual(original['race_id'], self.fixture.rid)
            return self._half_lap_variant()

        timed = SimpleNamespace(arguments=from_pinned_history)
        with patch.object(self.history, 'with_half_lap', create=True, return_value=timed) as prepare:
            report = self._produce_order_only('order-half-lap', seal_order_half_lap=True)
        prepare.assert_called_once_with(self.fixture.store)
        pair = self.saved['shared_material']['half_lap_trial']
        self.assertEqual(pair['state'], 'READY')
        self.assertEqual(pair['prior_timed_rider_finish_exposures'], 1)
        self.assertEqual(report['half_lap_trial_counts'], {'ready': 1, 'holds': {}})
        self.assertNotIn('half_lap_trial', self.entry)
        trials = {}
        restored = self._replay(half_lap_history=timed, half_lap_trials=trials, prospective_half_lap=True)
        self.assertEqual(restored, self.saved['forecast'])
        self.assertEqual(trials[self.fixture.rid]['forecast'], pair['forecast'])
        self.assertNotIn('result', self.fixture.reads)

        saved = deepcopy(self.saved)
        saved['shared_material']['half_lap_trial']['forecast']['trifectas'][0]['probability'] = 0
        trials.clear()
        recovered = self._replay(**self._reseal_material(saved), half_lap_history=timed,
                                  half_lap_trials=trials, prospective_half_lap=True)
        self.assertEqual(restored, recovered)
        self.assertEqual(trials[self.fixture.rid], {'hold': 'ORDER_ONLY_REPLAY_HALF_LAP_MATERIAL_CHANGED'})

    def test_held_or_older_half_lap_original_cannot_become_prospective(self):
        timed = SimpleNamespace(arguments=lambda *_: self._half_lap_variant())
        trials = {}
        self._replay(half_lap_history=timed, half_lap_trials=trials, prospective_half_lap=True)
        self.assertEqual(trials[self.fixture.rid], {'hold': 'ORDER_ONLY_REPLAY_HALF_LAP_NOT_SEALED'})
        report = self._produce_order_only('order-half-lap-held', half_lap_history=self.history)
        self.assertEqual(report['half_lap_trial_counts'],
                         {'ready': 0, 'holds': {'ORDER_ONLY_REPLAY_HALF_LAP_HISTORY_UNAVAILABLE': 1}})
        tried_late = SimpleNamespace(arguments=lambda *_: self.fail('Must honor the fixed HOLD'))
        trials.clear()
        self._replay(half_lap_history=tried_late, half_lap_trials=trials, prospective_half_lap=True)
        self.assertEqual(trials[self.fixture.rid], {'hold': 'ORDER_ONLY_REPLAY_HALF_LAP_HISTORY_UNAVAILABLE'})
        self.assertNotIn('result', self.fixture.reads)

    def test_half_lap_upload_budget_preserves_the_base_original(self):
        timed = SimpleNamespace(arguments=lambda *_: self._half_lap_variant())
        cap_with_space_for_hold = len(self.raw) + 1024
        report = self._produce_order_only('order-half-lap-limited', half_lap_history=timed,
                                          _ciphertext_byte_cap=cap_with_space_for_hold)
        self.assertEqual(report['locally_saved_before_t15'], 1)
        self.assertEqual(report['half_lap_trial_counts'],
                         {'ready': 0, 'holds': {'ORDER_ONLY_REPLAY_HALF_LAP_UPLOAD_RESERVE': 1}})
        self.assertEqual(self._replay(), self.saved['forecast'])

    def test_half_lap_does_not_start_at_the_base_seal_deadline(self):
        cutoff = datetime.fromisoformat(self.baseline_entry['clocks']['cutoff_at'])
        self.fixture.current = cutoff - timedelta(minutes=15, seconds=1)
        arguments = unittest.mock.Mock(side_effect=AssertionError('Should reserve time for the base seal'))
        report = self._produce_order_only('order-half-lap-deadline',
                                          half_lap_history=SimpleNamespace(arguments=arguments))
        arguments.assert_not_called()
        self.assertEqual(report['locally_saved_before_t15'], 1)
        self.assertEqual(report['half_lap_trial_counts'],
                         {'ready': 0, 'holds': {'ORDER_ONLY_REPLAY_HALF_LAP_DEADLINE_RESERVE': 1}})

    def test_half_lap_history_initialization_error_preserves_the_base_original(self):
        with patch.object(self.history, 'with_half_lap', create=True, side_effect=ValueError('synthetic history failure')):
            report = self._produce_order_only('order-half-lap-no-init', seal_order_half_lap=True)
        self.assertEqual(report['locally_saved_before_t15'], 1)
        self.assertEqual(report['half_lap_trial_counts'],
                         {'ready': 0, 'holds': {'ORDER_ONLY_REPLAY_HALF_LAP_UNVERIFIED': 1}})
        self.assertEqual(self._replay(), self.saved['forecast'])

    def test_slow_half_lap_history_cannot_seal_either_forecast_after_t15(self):
        cutoff = datetime.fromisoformat(self.baseline_entry['clocks']['cutoff_at'])

        def slow_history(*_):
            self.fixture.current = cutoff - timedelta(minutes=15) + timedelta(seconds=1)
            return self._half_lap_variant()

        report = self._produce_order_only('order-half-lap-too-late',
                                          half_lap_history=SimpleNamespace(arguments=slow_history))
        self.assertEqual(report['locally_saved_before_t15'], 0)
        self.assertEqual(report['hold_reasons']['POST_GENERATION_T15_MARGIN'], 1)
        self.assertEqual(report['half_lap_trial_counts'], {'ready': 0, 'holds': {}})
        self.assertIsNone(self.raw)

    def test_half_lap_optional_support_change_holds_only_the_extra_comparison(self):
        def changed_placement(*_):
            data = self._half_lap_variant()
            data['history_records'][0]['result_rows'][0]['rank'] = 9
            return data

        trials, prefix = {}, {}
        restored = self._replay(half_lap_history=SimpleNamespace(arguments=changed_placement),
                                half_lap_trials=trials, prefix_trials=prefix)
        self.assertEqual(restored, self.saved['forecast'])
        self.assertEqual(trials, {self.fixture.rid: dict(hold='ORDER_ONLY_REPLAY_HALF_LAP_HISTORY_CHANGED')})
        self.assertEqual(prefix[self.fixture.rid], self.saved['shared_material']['trifecta_prefix_trial'])
        self.assertNotIn('result', self.fixture.reads)

    def test_half_lap_does_not_allow_changes_to_any_other_feature(self):
        prepare = order_only_future_candidate.prepare

        def corrupted(*args, **kwargs):
            row = prepare(*args, **kwargs)
            if kwargs['history_records'][0]['result_rows'][0]['half_lap_seconds']:
                row['features'][0, 0] += 1
            return row

        trials = {}
        with patch.object(order_only_future_candidate, 'prepare', side_effect=corrupted):
            restored = self._replay(
                half_lap_history=SimpleNamespace(arguments=lambda *_: self._half_lap_variant()),
                half_lap_trials=trials)
        self.assertEqual(restored, self.saved['forecast'])
        self.assertEqual(trials[self.fixture.rid]['hold'], 'ORDER_ONLY_REPLAY_HALF_LAP_FEATURES_CHANGED')

    def test_prefix_choice_is_private_and_independently_reproducible(self):
        trials = {}
        restored = self._replay(prefix_trials=trials)
        expected = self.saved['shared_material']['trifecta_prefix_trial']
        self.assertEqual(restored, self.saved['forecast'])
        self.assertEqual(trials, {self.fixture.rid: expected})
        self.assertEqual(expected['policy'], 'dt-r1-best-exacta-then-third-v1')
        self.assertEqual(expected['joint_best'], restored['trifectas'][0]['cars'])
        self.assertEqual(expected['exacta_first'][:2], restored['exactas'][0]['cars'])
        self.assertNotIn('trifecta_prefix_trial', self.entry)
        self.assertNotIn('result', self.fixture.reads)

    def test_prefix_policy_uses_exacta_marginal_and_ascending_third_tie(self):
        special = {(2, 1, 3): .35, (1, 2, 3): .25, (1, 2, 4): .25}
        triples = {order: special.get(order, .15 / 21)
                   for order in permutations(range(1, 5), 3)}
        pairs = {order: sum(probability for triple, probability in triples.items() if triple[:2] == order)
                 for order in permutations(range(1, 5), 2)}
        forecast = dict(self.saved['forecast'], field_size=4,
            trifectas=[dict(cars=list(order), probability=p) for order, p in triples.items()],
            exactas=[dict(cars=list(order), probability=p) for order, p in pairs.items()])
        choice = order_only_future_candidate.prefix_trial(forecast)
        self.assertEqual((choice['joint_best'], choice['exacta_first']), ([2, 1, 3], [1, 2, 3]))

    def _reseal_material(self, saved):
        fixture = self.fixture
        raw = fixtures.codec.seal_evidence(saved, fixture.public, fixture.day, saved['observed_at'])
        manifest = deepcopy(self.manifest)
        entry = next(item for item in manifest['entries'] if item['cipher'])
        entry['cipher'].update(sha256=sha256(raw).hexdigest(), bytes=len(raw),
            plaintext_sha256=fixtures.codec._checked_cipher(raw)['evidence_plaintext_sha256'])
        material = saved['shared_material']
        entry['bindings']['shared_material_sha256'] = fixtures.digest(material)
        return dict(entry=entry, raw=raw, manifest=manifest)

    def test_older_original_replays_without_inventing_a_prefix_choice(self):
        saved = deepcopy(self.saved)
        saved['shared_material'].pop('trifecta_prefix_trial')
        trials = {}
        restored = self._replay(**self._reseal_material(saved), prefix_trials=trials)
        self.assertEqual(restored, saved['forecast'])
        self.assertEqual(trials, {})

    def test_rejects_a_resealed_wrong_prefix_choice(self):
        saved = deepcopy(self.saved)
        choice = saved['shared_material']['trifecta_prefix_trial']
        choice['exacta_first'] = list(reversed(choice['exacta_first']))
        with self.assertRaisesRegex(replay.OrderOnlyReplayError, 'MATERIAL_CHANGED'):
            self._replay(**self._reseal_material(saved))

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
        with self.assertRaisesRegex(replay.OrderOnlyReplayError, 'FORECAST_CHANGED') as held:
            self._replay(entry=entry, raw=raw, manifest=manifest)
        self.assertEqual(held.exception.diagnostic, 'FORECAST_METADATA_CHANGED')
