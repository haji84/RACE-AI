"""Checks for the sealed fit and matched official third-place forecasts."""

from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import json
from math import fsum
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from research.chatgpt_dt_r1 import back_third_trial as trial, order_only_future_candidate as order
from research.chatgpt_dt_r1 import test_order_only_future_candidate as input_fixtures
from research.chatgpt_dt_r1.features import _bind_feature_input
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.official_tactics_input_audit import CARD_COLUMNS
from research.chatgpt_dt_r1.policy import clock, validate_forecast


ROOT = Path(__file__).resolve().parents[2]


class BackThirdTrialTests(TestCase):
    def setUp(self):
        fixture = input_fixtures.OrderOnlyFutureCandidateTests()
        fixture.setUp()
        payload, original = fixture._ordered_original()
        self.row = order.prepare(payload, original, prediction_at=fixture.at, source_verifier=fixture.verifier)
        self.at = (clock(fixture.at) + timedelta(seconds=30)).isoformat()
        self.ranker = order.load_frozen(ROOT)
        self.auxiliary = RankModel.zero(CARD_COLUMNS)
        self.auxiliary.fit_meta['back_leader_auxiliary'] = {
            'residual_weights': [8.] + [0.] * (len(CARD_COLUMNS) - 1),
        }
        self.models = dict(order_106=self.ranker, back_auxiliary=self.auxiliary, coefficients=(0.3, -0.4, 0.9))

    def _predict(self):
        pin = self.auxiliary.to_dict()['model_sha256']
        with patch.object(trial, 'AUXILIARY_MODEL_SHA256', pin):
            return trial.predict(self.models, self.row, prediction_at=self.at)

    def test_model_identities_pin_policy_fit_and_both_source_models(self):
        self.assertEqual(trial.MODEL_SHA256['order_106'], order.MODEL_SHA)
        self.assertEqual(trial.ARCHIVE_COMMIT, '70984491df96d6490b35404ad6ecbcd1620829a0')
        self.assertEqual(set(trial.ARM_PINS),
                         {'frozen_dt_r1', 'order_106', 'third_back_uniform', 'third_back_predicted'})
        self.assertEqual(len(set(trial.ARM_PINS.values())), 4)
        self.assertEqual(trial.MODEL_SHA256['third_back_uniform'], trial._model_identity('uniform'))
        with patch.object(trial, 'COEFFICIENT_SHA256', 'e' * 64):
            self.assertNotEqual(trial.MODEL_SHA256['third_back_uniform'], trial._model_identity('uniform'))
        with patch.object(trial, 'AUXILIARY_MODEL_SHA256', 'f' * 64):
            self.assertNotEqual(trial.MODEL_SHA256['third_back_predicted'], trial._model_identity('predicted'))

    def test_checked_in_cipher_is_pinned_and_rejects_symlink_or_changed_bytes(self):
        source = ROOT / trial.COEFFICIENT_FILE
        self.assertEqual(sha256(source.read_bytes()).hexdigest(), trial.COEFFICIENT_CIPHER_SHA256)
        with TemporaryDirectory() as temp:
            path = Path(temp) / trial.COEFFICIENT_FILE
            path.parent.mkdir(parents=True)
            path.symlink_to(source)
            with patch.object(trial, 'decrypt_evidence') as decrypted:
                with self.assertRaisesRegex(ValueError, 'BACK_THIRD_WEIGHT_PATH'):
                    trial.load_models(Path(temp), b'fixture')
                path.unlink()
                path.write_bytes(source.read_bytes() + b' ')
                with self.assertRaisesRegex(ValueError, 'BACK_THIRD_WEIGHT_CIPHERTEXT'):
                    trial.load_models(Path(temp), b'fixture')
                decrypted.assert_not_called()

    def test_pin_binds_decrypted_receipt_original_canonical_bytes_and_provenance(self):
        fit = dict(trial.FIT_PROVENANCE, coefficients=[0.3, -0.4, 0.9],
                   baseline_conditional_loss=4.0, fitted_conditional_loss=3.0)
        digest = sha256((json.dumps(fit, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
                         + '\n').encode()).hexdigest()
        payload = dict(schema=trial.EVIDENCE_SCHEMA, day_jst=trial.FIT_DAY, coefficients=fit,
                       safe_report=dict(day_jst=trial.FIT_DAY, code_commit=trial.FIT_COMMIT,
                                        coefficient_sha256=digest, fit_races=6682, common_evaluation=2244))
        with (patch.object(trial, 'COEFFICIENT_SHA256', digest),
              patch.object(trial, 'decrypt_evidence', return_value=payload),
              patch.object(trial.comparison, 'load_models', return_value={'back_auxiliary': self.auxiliary}),
              patch.object(trial, 'AUXILIARY_MODEL_SHA256', self.auxiliary.to_dict()['model_sha256'])):
            models = trial.load_models(ROOT, b'fixture')
            self.assertEqual(models['coefficients'], (0.3, -0.4, 0.9))
            self.assertEqual(models['order_106'].to_dict()['model_sha256'], order.MODEL_SHA)
            payload['safe_report']['fit_races'] = 6683
            with self.assertRaisesRegex(ValueError, 'BACK_THIRD_WEIGHT_RECEIPT'):
                trial.load_models(ROOT, b'fixture')
            payload['safe_report']['fit_races'] = 6682
            fit['coefficients'][0] += 0.01
            with self.assertRaisesRegex(ValueError, 'BACK_THIRD_FIT_FILE_SHA'):
                trial.load_models(ROOT, b'fixture')
            fit['code_commit'] = 'a' * 40
            with self.assertRaisesRegex(ValueError, 'BACK_THIRD_FIT_PROVENANCE'):
                trial.load_models(ROOT, b'fixture')

    def test_complete_forecasts_share_official_clocks_and_keep_exactas_exactly(self):
        forecasts = self._predict()
        fixed = forecasts['order_106']
        self.assertEqual(fixed['exactas'], order.forecast(self.ranker, self.row, prediction_at=self.at)['exactas'])
        for arm, forecast in forecasts.items():
            self.assertEqual(forecast, validate_forecast(forecast))
            self.assertEqual(forecast['prediction_at'], self.at)
            self.assertEqual(forecast['inputs_as_of'], self.row['context_as_of'])
            self.assertEqual(forecast['model_sha256'], trial.MODEL_SHA256[arm])
            self.assertEqual(forecast['exactas'], fixed['exactas'])
            self.assertNotIn('riders', forecast)
            self.assertAlmostEqual(fsum(ticket['probability'] for ticket in forecast['trifectas']), 1.)
        self.assertNotEqual(forecasts['third_back_predicted']['trifectas'],
                            forecasts['third_back_uniform']['trifectas'])

    def test_rejects_outcomes_and_changed_source_before_computing_candidate(self):
        for changes in (dict(result_rows=[{}]), dict(finish=[1, 2, 3]), dict(top3=[1, 2, 3]),
                        dict(source_admission_status='HOLD'), dict(context_as_of=self.at)):
            bad = dict(self.row, **changes)
            if 'context_as_of' in changes:
                bad = _bind_feature_input(bad)
                prediction = (clock(self.at) - timedelta(seconds=5)).isoformat()
            else:
                prediction = self.at
            with self.subTest(changes=changes), patch.object(trial, 'adjust_thirds') as adjust:
                with self.assertRaises(ValueError):
                    trial.predict(self.models, bad, prediction_at=prediction)
                adjust.assert_not_called()

    def test_four_way_scoring_requires_exactas_clocks_and_same_official_card(self):
        forecasts = self._predict()
        rid = self.row['race_id']
        original = dict(forecasts['order_106'], model_sha256=trial.ARM_PINS['frozen_dt_r1'],
                        prediction_at=self.row['context_as_of'])
        arms = {arm: {rid: forecast} for arm, forecast in dict(frozen_dt_r1=original, **forecasts).items()}
        outcome = dict(day=self.row['day'], race_id=rid, result_status='VERIFIED_NORMAL',
                       top3=forecasts['order_106']['trifectas'][0]['cars'])
        self.assertEqual(trial.score(arms, [outcome])['common_scorable'], 1)
        for key, value, reason in (
                ('exactas', list(reversed(forecasts['order_106']['exactas'])), 'BACK_THIRD_EXACTAS_CHANGED'),
                ('prediction_at', (clock(self.at) + timedelta(seconds=1)).isoformat(),
                 'BACK_THIRD_COMMON_CALCULATION_CLOCK'),
                ('feature_input_sha256', 'd' * 64, 'BACK_THIRD_SHARED_FEATURES'),
                ('input_sha256', 'c' * 64, 'BACK_AUXILIARY_COMMON_INPUT_REQUIRED')):
            changed = deepcopy(arms)
            changed['third_back_uniform'][rid][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, reason):
                trial.score(changed, [outcome])
        changed = deepcopy(arms)
        changed['order_106'][rid]['exactas'].reverse()
        with self.assertRaisesRegex(ValueError, 'BACK_THIRD_EXACTAS_CHANGED'):
            trial.validate_arms(changed)

        changed = deepcopy(arms)
        tickets = changed['third_back_predicted'][rid]['trifectas']
        first = tickets[0]
        other = next(ticket for ticket in tickets if ticket['cars'][:2] != first['cars'][:2])
        first['probability'] += 1e-9
        other['probability'] -= 1e-9
        validate_forecast(changed['third_back_predicted'][rid])
        with self.assertRaisesRegex(ValueError, 'BACK_THIRD_EXACTAS_CHANGED'):
            trial.validate_arms(changed)
