from pathlib import Path
from math import fsum
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from research.chatgpt_dt_r1 import official_line_relationship_trial as trial
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.official_line_relationships import augment
from research.chatgpt_dt_r1.test_back_auxiliary_prospective import DAY, INPUT, REGISTRY, _forecast
from research.chatgpt_dt_r1.test_official_line_relationships import AT, card, target, verifier


class OfficialLineRelationshipTrialTests(TestCase):
    def test_unpinned_weights_are_rejected_before_decryption(self):
        name, _, _ = trial.ARTIFACTS['two_year_106']
        with TemporaryDirectory() as folder:
            artifact = Path(folder) / name
            artifact.parent.mkdir(parents=True)
            artifact.write_bytes(b'unpinned ciphertext')
            with patch.object(trial, 'decrypt_evidence') as decrypt:
                with self.assertRaisesRegex(ValueError, 'LINE_RELATIONSHIP_WEIGHT_CIPHERTEXT'):
                    trial.load_models(Path(folder), b'fixture')
                decrypt.assert_not_called()

    def test_keeps_same_weight_ablation_and_matches_both_clocks(self):
        race = REGISTRY[0]
        at = f'{DAY}T07:00:00+09:00'
        arms = {arm: {race: dict(_forecast('direct', race, (1, 2, 3)), model_sha256=pin,
                                feature_input_sha256='d' * 64, inputs_as_of=INPUT,
                                prediction_at=INPUT if arm == 'frozen_dt_r1' else at)}
                for arm, pin in trial.ARM_PINS.items()}
        self.assertEqual(trial.MODEL_SHA256['line_113'], trial.MODEL_SHA256['line_113_zero'])
        outcome = dict(race_id=race, day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3])
        report = trial.score(arms, [outcome])
        self.assertEqual(report['common_scorable'], 1)
        self.assertEqual(report['paired_top1']['line_113_minus_line_113_zero']['trifecta']['both_hit'], 1)
        arms['line_113_zero'][race]['prediction_at'] = f'{DAY}T07:01:00+09:00'
        with self.assertRaisesRegex(ValueError, 'LINE_RELATIONSHIP_COMMON_CALCULATION_CLOCK'):
            trial.score(arms, [outcome])

    def test_real_ranker_uses_only_extra_columns_for_the_matched_ablation(self):
        rows = [card('2026-11-28', [[3, 2], [1, 4]])]
        base = target(rows)
        enriched = augment(base, prediction_at=AT, history_records=rows, history_verifier=verifier)
        control = RankModel.zero(trial.FEATURE_NAMES)
        candidate = RankModel.zero(trial.RELATIONSHIP_FEATURES)
        meta = dict(created_at='2026-11-01T00:00:00+09:00', training_last_day='2025-12-31')
        control.fit_meta = candidate.fit_meta = meta
        candidate.weights[0, -1] = -12.
        control_sha = control.to_dict()['model_sha256']
        candidate_sha = candidate.to_dict()['model_sha256']
        with patch.dict(trial.MODEL_SHA256, two_year_106=control_sha, line_113_zero=candidate_sha,
                        line_113=candidate_sha):
            forecasts = trial.predict(dict(two_year_106=control, line_113=candidate), base, enriched,
                                       prediction_at=AT)
        baseline, masked, signal = (forecasts[arm] for arm in ('two_year_106', 'line_113_zero', 'line_113'))
        self.assertEqual(baseline['trifectas'], masked['trifectas'])
        self.assertEqual(masked['model_sha256'], signal['model_sha256'])
        self.assertNotEqual(masked['feature_input_sha256'], signal['feature_input_sha256'])
        self.assertNotEqual(masked['trifectas'][0]['cars'], signal['trifectas'][0]['cars'])
        self.assertAlmostEqual(fsum(ticket['probability'] for ticket in signal['trifectas']), 1.0)
        self.assertEqual(signal['line_relationship_support']['adjacent'], 2)
