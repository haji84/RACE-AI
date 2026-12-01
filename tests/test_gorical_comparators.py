"""Source-free tests of the shared pre-cutoff comparator adapter."""

from copy import deepcopy
from datetime import timedelta
from itertools import permutations
from math import fsum
from multiprocessing import active_children
from pathlib import Path
from time import sleep
import unittest
from unittest.mock import patch

from race_ai.gorical import comparators
from race_ai.gorical.official import _VerifiedHistoryReceipt
from research.chatgpt_dt_r1 import codex_future_candidate, gorione, official_inputs, pipeline
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.policy import clock
from research.chatgpt_dt_r1 import test_codex_future_candidate as codex_fixture
from research.chatgpt_dt_r1 import test_official_inputs as official_fixture
from scripts import keirin_dt_r1_future_shadow as dt_shadow


ROOT = Path(__file__).resolve().parents[1]
FIELDS = {'model_id', 'model_sha256', 'model_file_sha256', 'feature_input_sha256', 'trifecta', 'exacta'}


def _stall(_output):
    sleep(10)


class GoricalComparatorTests(unittest.TestCase):
    def setUp(self):
        case = codex_fixture.CodexFutureCandidateTests()
        case.setUp()
        self.official_fixture = official_fixture.OfficialInputTests()
        self.official_fixture.setUp()
        self.payload, self.original, self.original_meta = case.payload, case.original, case.meta
        self.input_at = case.at
        self.prediction_at = (clock(case.at) + timedelta(seconds=1)).isoformat()
        self.target = official_inputs.project(self.payload, self.original, prediction_at=self.input_at,
                                              source_verifier=self.official_fixture.verifier)
        self.day = case.day
        self.codex = case.load()

    def predict(self, model_map, **overrides):
        args = dict(payload=self.payload, original=self.original, original_meta=self.original_meta,
                    target=self.target, input_at=self.input_at, prediction_at=self.prediction_at,
                    history_args={'history_records': [], 'history_verifier': None})
        return comparators.predict_comparators(model_map, **dict(args, **overrides))

    def test_fixed_native_adapters_return_complete_numeric_market_laws(self):
        # DT uses its actual fixed public artefact. Codex uses the same
        # fixed metadata but a test booster standing in for the owner key.
        with patch.object(codex_future_candidate, 'load_frozen', return_value=self.codex) as load:
            loaded = comparators.load_comparators(ROOT, b'fixture-only', self.day)
        load.assert_called_once_with(ROOT, b'fixture-only', self.day)
        actual = self.predict(loaded)
        self.assertEqual(set(actual), {'dt_r1', 'codex'})
        for key, row in actual.items():
            self.assertEqual(set(row), FIELDS)
            cars = tuple(sorted(r['car'] for r in self.target['riders']))
            for name, length in (('trifecta', 3), ('exacta', 2)):
                self.assertAlmostEqual(fsum(row[name].values()), 1.0)
                self.assertEqual(list(row[name]), ['-'.join(map(str, ticket)) for ticket in permutations(cars, length)])
            expected = dt_shadow.shadow_identity() if key == 'dt_r1' else codex_future_candidate.model_identity()
            self.assertEqual(row['model_file_sha256'], expected['model_file_sha256'])
            self.assertEqual(row['model_sha256'], expected['model_sha256'])

    def test_same_verified_history_is_passed_to_dt_but_not_claimed_by_codex(self):
        loaded = dict(dt_r1=dt_shadow.load_frozen(ROOT), codex=self.codex)
        before = self.predict(loaded)
        history = dict(history_records=[self.official_fixture.history(self.target)],
                       history_verifier=self.official_fixture.verifier)
        actual = self.predict(loaded, history_args=history)
        self.assertEqual(actual['codex'], before['codex'])
        self.assertNotEqual(actual['dt_r1']['feature_input_sha256'], before['dt_r1']['feature_input_sha256'])

    def test_source_or_information_clock_mismatch_holds_both_without_inference(self):
        target = dict(self.target, context_as_of=self.prediction_at)
        wrong_pin = dict(self.original_meta, baseline_cipher_sha256='f' * 64)
        changed_entrants = deepcopy(self.target)
        changed_entrants['riders'][0]['official_registration_id'] = '000001'
        changed_entrants['input_sha256'] = input_digest(changed_entrants)
        holds = ({'target': target}, {'original_meta': wrong_pin}, {'target': changed_entrants},
                 {'prediction_at': (clock(self.input_at) - timedelta(seconds=1)).isoformat()},
                 {'prediction_at': self.target['cutoff_at']})
        with patch.object(codex_future_candidate, 'forecast') as forecast:
            for changed in holds:
                with self.subTest(changed=set(changed)):
                    self.assertEqual(self.predict({'codex': self.codex}, **changed), {})
            self.assertEqual(forecast.call_count, 0)

    def test_missing_or_malformed_arm_leaves_the_other_usable(self):
        with patch.object(codex_future_candidate, 'load_frozen', side_effect=ImportError('optional fixture')):
            loaded = comparators.load_comparators(ROOT, b'fixture-only', self.day)
            self.assertEqual(set(loaded), {'dt_r1'})
        loaded['codex'] = self.codex
        genuine = codex_future_candidate.forecast
        def duplicate_market(*args, **kwargs):
            forecast = genuine(*args, **kwargs)
            forecast['trifectas'][-1] = forecast['trifectas'][0]
            return forecast
        with patch.object(codex_future_candidate, 'forecast', side_effect=duplicate_market):
            self.assertEqual(set(self.predict(loaded)), {'dt_r1'})
        with patch.object(official_inputs, '_prepare_verified_target', side_effect=ValueError('held input')):
            self.assertEqual(set(self.predict(loaded)), {'codex'})

    def test_bounded_worker_keeps_the_verified_history_binding(self):
        recorded = []

        def verify(packet):
            receipt = self.official_fixture.verifier(packet)
            recorded.append(receipt)
            return receipt

        history, _ = official_inputs._history([self.official_fixture.history(self.target)],
                                               self.target, self.input_at, verify)
        args = dict(payload=self.payload, original=self.original, original_meta=self.original_meta,
                    target=self.target, history_args={'history_records': history,
                        'history_verifier': _VerifiedHistoryReceipt(recorded[0])})
        available, predictions = comparators.compare_with_budget(
            ROOT, b'fixture-only', self.day, args, self.input_at, self.prediction_at)
        self.assertEqual(available, ('dt_r1',))
        dt, = predictions.values()
        self.assertEqual(dt['model_sha256'], dt_shadow.MODEL_SHA)
        self.assertEqual(len(dt['trifecta']), 210)

    def test_compute_timeout_disposes_the_worker(self):
        children = {process.pid for process in active_children()}
        with self.assertRaisesRegex(TimeoutError, 'COMPUTE_BUDGET'):
            comparators._bounded_worker(_stall, (), 0.1)
        self.assertEqual({process.pid for process in active_children()}, children)

    def test_gorione_uses_native_gates_and_shares_the_original_dt_features(self):
        history = dict(history_records=[self.official_fixture.history(self.target)],
                       history_verifier=self.official_fixture.verifier)
        dt_model = dt_shadow.load_frozen(ROOT)
        dt = self.predict({'dt_r1': dt_model}, history_args=history)['dt_r1']
        original_forecast = pipeline.forecast_row

        def candidate_forecast(model, row, *, prediction_at):
            self.assertIs(model, dt_model[0])
            self.assertEqual(row['feature_input_sha256'], dt['feature_input_sha256'])
            self.assertEqual(row['context_as_of'], self.input_at)
            self.assertEqual(prediction_at, self.prediction_at)
            return dict(original_forecast(model, row, prediction_at=prediction_at), model_sha256=gorione.MODEL_SHA)

        args = dict(payload=self.payload, original=self.original, original_meta=self.original_meta,
                    target=self.target, history_args=history)
        with (patch.object(comparators.dt_shadow, 'load_frozen', return_value=dt_model),
              patch.object(gorione, 'load_encrypted_model', return_value=dt_model[0]) as load,
              patch.object(gorione, 'checked_arms', wraps=gorione.checked_arms) as check,
              patch.object(pipeline, 'forecast_row', side_effect=candidate_forecast) as infer):
            arm = comparators._gorione_forecast(ROOT, b'fixture-only', self.day, args,
                                                self.input_at, self.prediction_at, dt['feature_input_sha256'])
            self.assertEqual(set(arm), FIELDS)
            self.assertEqual(arm['model_id'], dt['model_id'])
            self.assertEqual(arm['model_sha256'], gorione.MODEL_SHA)
            self.assertEqual(arm['model_file_sha256'], gorione.MODEL_FILE_SHA)
            self.assertEqual(arm['feature_input_sha256'], dt['feature_input_sha256'])
            self.assertEqual(arm['trifecta'], dt['trifecta'])
            load.assert_called_once_with(ROOT / 'config/keirin-gorione-20261130.sealed.json', b'fixture-only')
            infer.assert_called_once()
            control, native = check.call_args.args
            self.assertEqual(control[self.target['race_id']]['prediction_at'], self.input_at)
            self.assertEqual(native[self.target['race_id']]['prediction_at'], self.prediction_at)
            for changed_args, observed, feature in (
                (args, self.prediction_at, 'e' * 64),
                (args, (clock(self.target['cutoff_at']) - timedelta(minutes=15)).isoformat(),
                 dt['feature_input_sha256']),
                (dict(args, original_meta=dict(self.original_meta, baseline_cipher_sha256='f' * 64)),
                 self.prediction_at, dt['feature_input_sha256']),
            ):
                with self.assertRaises(ValueError):
                    comparators._gorione_forecast(ROOT, b'fixture-only', self.day, changed_args,
                                                  self.input_at, observed, feature)
            infer.assert_called_once()
        with (patch.object(comparators.dt_shadow, 'load_frozen', return_value=dt_model),
              patch.object(gorione, 'load_encrypted_model', return_value=dt_model[0])):
            with self.assertRaisesRegex(ValueError, 'COMMON_INPUT'):
                comparators._gorione_forecast(ROOT, b'fixture-only', self.day, args,
                                              self.input_at, self.prediction_at, dt['feature_input_sha256'])
        with patch.object(gorione, 'load_encrypted_model', side_effect=OSError('missing encrypted model')):
            with self.assertRaises(OSError):
                comparators._gorione_forecast(ROOT, b'fixture-only', self.day, args,
                                              self.input_at, self.prediction_at, dt['feature_input_sha256'])

    def test_separate_budget_holds_only_gorione_and_does_not_run_without_dt(self):
        originals = {'dt_r1': {'feature_input_sha256': 'a' * 64}, 'codex': {}}
        initial = ('dt_r1', 'codex'), originals
        with patch.object(comparators, '_bounded_worker', side_effect=[initial, TimeoutError()]) as worker:
            self.assertEqual(comparators.compare_with_budget(ROOT, b'fixture-only', gorione.FIRST_DAY, {},
                                                             self.input_at, self.prediction_at), initial)
            self.assertEqual([call.args[2] for call in worker.call_args_list], [25, 12])
            self.assertEqual(worker.call_args.args[1][-1], originals['dt_r1']['feature_input_sha256'])
        with patch.object(comparators, '_bounded_worker', side_effect=[initial, (('gorione',), {'gorione': {}})]):
            loaded, results = comparators.compare_with_budget(ROOT, b'fixture-only', gorione.FIRST_DAY, {},
                                                              self.input_at, self.prediction_at)
            self.assertEqual(loaded, ('dt_r1', 'codex', 'gorione'))
            self.assertEqual(set(results), {'dt_r1', 'codex', 'gorione'})
            self.assertNotIn('gorione', originals)
        for day, first in (('2026-11-30', initial), (gorione.FIRST_DAY, (('codex',), {'codex': {}}))):
            with patch.object(comparators, '_bounded_worker', return_value=first) as worker:
                self.assertEqual(comparators.compare_with_budget(ROOT, b'fixture-only', day, {},
                                                                 self.input_at, self.prediction_at), first)
                worker.assert_called_once()
