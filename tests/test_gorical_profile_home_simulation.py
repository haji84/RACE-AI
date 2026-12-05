"""Exercise the first surge choice used by the official profile study."""

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from race_ai.gorical import model
from tests.test_gorical_model import card


class GoricalProfileHomeSimulationTests(unittest.TestCase):
    def test_same_t15_state_and_draws_with_one_later_tactical_input(self):
        target = dict(card(), race_id='202610080101', inputs_as_of='2026-10-08T00:45:00Z')
        config = model.SimulationConfig(trials=1000, max_trials=1000)
        baseline = model.predict(target, [], seed=441, config=config)
        evidence = SimpleNamespace(evidence_sha256='a' * 64)
        with patch('race_ai.gorical.profile_home_trial.profile_home_shifts',
                   return_value={1: -0.11, 2: 0.13, 3: 0.09, 4: -0.06, 5: -0.05}):
            candidate = model.predict(target, [], seed=441, config=config, _profile_home_evidence=evidence)
        self.assertEqual(candidate['config']['profile_home_evidence_sha256'], evidence.evidence_sha256)
        self.assertEqual(candidate['training_sha256'], baseline['training_sha256'])
        self.assertNotEqual(candidate['input_sha256'], baseline['input_sha256'])
        self.assertEqual(candidate['simulation']['trials'], baseline['simulation']['trials'])
        for phase in ('INITIAL', 'BELL'):
            self.assertEqual(candidate['phases'][phase], baseline['phases'][phase])
        self.assertNotEqual(candidate['phases']['FINAL_HOME']['action_share'], baseline['phases']['FINAL_HOME']['action_share'])
        self.assertNotEqual(candidate['trifecta'], baseline['trifecta'])
        self.assertNotIn('tactical_reviewed_opportunities', candidate['coverage'])

    def test_candidate_cannot_be_combined_with_another_input_or_adaptive_sampling(self):
        target = dict(card(), race_id='202610080101', inputs_as_of='2026-10-08T00:45:00Z')
        for config, options in (
            (model.SimulationConfig(trials=1000, max_trials=1200, tolerance=.05), {}),
            (model.SimulationConfig(trials=1000, max_trials=1000), {'tactical_evidence': {}}),
            (model.SimulationConfig(trials=1000, max_trials=1000), {'reviewed_start': True}),
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'GORICAL_PROFILE_HOME_FIXED_RESEARCH'):
                model.predict(target, [], seed=441, config=config, _profile_home_evidence=object(), **options)
