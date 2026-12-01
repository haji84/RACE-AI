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
from research.chatgpt_dt_r1 import codex_future_candidate, official_inputs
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
