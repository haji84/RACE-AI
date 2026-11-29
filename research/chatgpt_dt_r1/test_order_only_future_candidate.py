"""Synthetic source admission checks for the pinned 106-feature research arm."""
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from race_ai import keirin_github_origin_evidence as origin
from race_ai import keirin_nationwide_auto_generator as baseline
from race_ai import keirin_official_nationwide_extension as extension
from race_ai import keirin_official_nationwide_records as records
from research.chatgpt_dt_r1 import official_inputs, order_only_future_candidate as candidate
from research.chatgpt_dt_r1 import test_official_inputs as fixtures
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.policy import clock, digest, validate_forecast
from tests import test_keirin_official_nationwide_extension as card_fixtures


ROOT = Path(__file__).resolve().parents[2]


class OrderOnlyFutureCandidateTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.OfficialInputTests()
        self.fixture.setUp()
        self.at = self.fixture.at
        self.verifier = self.fixture.verifier

    def _ordered_original(self):
        args = card_fixtures.NationwideExtensionTests().labelled_arguments('S級選抜', 'S')
        now = args.pop('now')
        snapshot = extension.build_baseline_candidate(**args, now=now)['snapshot']
        rid, cutoff = snapshot['race_id'], snapshot['published_cutoff_at']
        proof = dict(schema=origin.SCHEMA, state='GITHUB_PRE_CUTOFF_ORIGIN_VERIFIED', race_id=rid,
                     official_cutoff_at=cutoff, cipher_sha256='a' * 64,
                     latest_server_evidence_at=(now + timedelta(seconds=1)).isoformat())
        proof['evidence_sha256'] = digest(proof)
        original = dict(schema=records.PRE_SCHEMA, day_jst=args['card_arguments']['expected_day'], race_id=rid,
                        snapshot=snapshot, baseline=baseline.generate_A_B(snapshot, generated_at=now.isoformat()),
                        baseline_cipher_sha256='a' * 64, baseline_sealed_at=now.isoformat())
        payload = dict(deepcopy(original), baseline_arguments=args)
        return payload, dict(original, origin_receipts={'baseline_origin': proof})

    def test_pinned_model_file_normal_and_tampered(self):
        identity = candidate.model_identity()
        self.assertEqual(identity, dict(model_id='chatgpt-dt-r1', feature_count=106, venue_file_sha256=None,
            model_sha256='293e3a99dc6a870cc38ec22b57aec3853c77fca3064df81e5bcddcee79d13ac0',
            model_file_sha256='0979984ac363a0caff20f51cfd06d2653622e073f2e33ad869e67881a5e71eae'))
        trained = candidate.load_frozen(ROOT)
        self.assertEqual(trained.to_dict()['model_sha256'], identity['model_sha256'])
        with TemporaryDirectory() as temp:
            alternate = Path(temp) / candidate.MODEL_FILE
            alternate.parent.mkdir(parents=True)
            alternate.write_bytes((ROOT / candidate.MODEL_FILE).read_bytes() + b' ')
            with self.assertRaisesRegex(ValueError, 'ORDER_ONLY_MODEL'):
                candidate.load_frozen(temp)

    def test_independent_projection_preserves_order_and_uses_bound_history(self):
        payload, original = self._ordered_original()
        target = official_inputs.project(payload, original, prediction_at=self.at, source_verifier=self.verifier)
        history = self.fixture.history(target)
        args = dict(prediction_at=self.at, source_verifier=self.verifier,
                    history_records=[history], history_verifier=self.verifier)
        row = candidate.prepare(payload, original, **args)
        self.assertEqual(row['line_groups'], original['snapshot']['line_groups'])
        self.assertTrue(row['lines_known'])
        self.assertTrue(all(rider['published_line_role'] is None for rider in row['riders']))
        self.assertEqual(row['history_evidence']['official_support']['history_races'], 1)
        self.assertEqual(row['features'].shape, (7, 106))
        prepared = official_inputs.prepare(payload, original, **args)
        self.assertEqual(row['feature_input_sha256'], prepared['feature_input_sha256'])
        trained = candidate.load_frozen(ROOT)
        forecast = candidate.forecast(trained, row, prediction_at=self.at)
        self.assertEqual(forecast['status'], 'READY')
        self.assertEqual(forecast['cutoff_at'], original['snapshot']['published_cutoff_at'])
        self.assertEqual(forecast['model_sha256'], candidate.model_identity()['model_sha256'])
        self.assertEqual(len(validate_forecast(forecast)['starters']), 7)

    def test_stale_history_bad_receipt_and_forecast_tampering_fail_closed(self):
        payload, original = self.fixture.payload, self.fixture.original
        row = candidate.prepare(payload, original, prediction_at=self.at, source_verifier=self.verifier)
        target = official_inputs.project(payload, original, prediction_at=self.at, source_verifier=self.verifier)
        history = self.fixture.history(target)
        history.update(day='2030-01-07', race_id='203001079801')
        for field in ('available_at', 'source_available_at', 'source_verified_at', 'cutoff_at',
                      'published_cutoff_at', 'result_at', 'result_source_observed_at'):
            history[field] = (clock(history[field]) - timedelta(days=7)).isoformat()
        history['input_sha256'] = input_digest(history)
        with self.assertRaisesRegex(ValueError, 'ORDER_ONLY_HISTORY_WINDOW'):
            candidate.prepare(payload, original, prediction_at=self.at, source_verifier=self.verifier,
                              history_records=[history], history_verifier=self.verifier)
        with self.assertRaises(ValueError):
            candidate.prepare(payload, original, prediction_at=self.at, source_verifier=lambda packet: False)
        trained = candidate.load_frozen(ROOT)
        for changed in (dict(row, features=row['features'][:, :-1]), dict(row, result_rows=[{}]),
                        dict(row, riders=[dict(rider, published_line_role='まくり') for rider in row['riders']])):
            with self.subTest(change=changed.keys()), self.assertRaises(ValueError):
                candidate.forecast(trained, changed, prediction_at=self.at)
        trained.weights[0, 0] += 1.
        with self.assertRaisesRegex(ValueError, 'ORDER_ONLY_MODEL'):
            candidate.forecast(trained, row, prediction_at=self.at)
