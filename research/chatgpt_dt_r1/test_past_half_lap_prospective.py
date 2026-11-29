"""Checks for the independently blinded half-lap residual comparison."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from research.chatgpt_dt_r1 import past_half_lap_prospective as trial
from research.chatgpt_dt_r1.features import FEATURE_INDEX
from research.chatgpt_dt_r1.test_back_auxiliary_prospective import DAY, INPUT, REGISTRY, _card, _forecast


COMPUTED = f'{DAY}T07:00:00+09:00'


class PastHalfLapProspectiveTests(TestCase):
    def test_first_probability_only_and_exacta_is_marginal(self):
        row = _card()
        row['riders'] = row['riders'][1:]
        row['features'] = np.zeros((3, row['features'].shape[1]))
        row['features'][:, FEATURE_INDEX['history_half_lap_mean']] = [.6, .61, .62]
        timed = dict(_forecast('direct', REGISTRY[0], (3, 1, 2)), model_sha256=trial.MODEL_SHA256['timed_106'],
                     feature_input_sha256='d'*64, prediction_at=COMPUTED)
        with patch.object(trial.order_only_future_candidate, 'forecast', return_value=timed):
            forecasts = trial.predict((object(), .5), row, prediction_at=COMPUTED)
        before, after = (forecasts[key] for key in ('timed_106', 'past_half_lap'))
        def conditional(forecast):
            return {tuple(ticket['cars']): ticket['probability'] / sum(
                other['probability'] for other in forecast['trifectas'] if other['cars'][0] == ticket['cars'][0])
                for ticket in forecast['trifectas']}
        early, adjusted = conditional(before), conditional(after)
        self.assertTrue(all(abs(early[ticket] - adjusted[ticket]) < 1e-12 for ticket in early))
        self.assertNotEqual(before['trifectas'][0]['probability'], after['trifectas'][0]['probability'])
        self.assertEqual(after['feature_input_sha256'], before['feature_input_sha256'])
        self.assertEqual(after['model_sha256'], trial.MODEL_SHA256['past_half_lap'])
        self.assertEqual(after['inputs_as_of'], INPUT)
        self.assertEqual(after['prediction_at'], COMPUTED)

    def test_rejects_label_or_wrong_encrypted_artifact(self):
        with self.assertRaisesRegex(ValueError, 'PAST_HALF_LAP_BLIND_CARD_REQUIRED'):
            trial.predict((object(), .5), dict(_card(), top3=[1, 2, 3]), prediction_at=INPUT)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            artifact = root / trial.ENCRYPTED_FIT
            artifact.parent.mkdir(parents=True)
            artifact.write_bytes(b'wrong cipher')
            self.assertNotEqual(sha256(artifact.read_bytes()).hexdigest(), trial.CIPHER_SHA)
            with patch.object(trial, 'decrypt_evidence') as decrypt:
                with self.assertRaisesRegex(ValueError, 'PAST_HALF_LAP_ENCRYPTED_FIT_PIN'):
                    trial.load_models(root, b'fixture')
                decrypt.assert_not_called()

    def test_common_score_requires_same_timed_input_for_both_106_forecasts(self):
        race = REGISTRY[0]
        arms = {arm: {race: dict(_forecast('direct', race, (1, 2, 3)), model_sha256=pin,
                                feature_input_sha256=('f' if arm == 'frozen_dt_r1' else 'd')*64,
                                inputs_as_of=INPUT, prediction_at=INPUT if arm == 'frozen_dt_r1' else COMPUTED)}
                for arm, pin in trial.ARM_PINS.items()}
        outcome = dict(race_id=race, day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3])
        result = trial.score(arms, [outcome])
        self.assertEqual(result['common_scorable'], 1)
        self.assertEqual(result['paired_top1']['past_half_lap_minus_timed_106']['exacta']['both_hit'], 1)
        arms['past_half_lap'][race]['feature_input_sha256'] = 'e'*64
        with self.assertRaisesRegex(ValueError, 'PAST_HALF_LAP_COMMON_FEATURES_REQUIRED'):
            trial.score(arms, [outcome])
