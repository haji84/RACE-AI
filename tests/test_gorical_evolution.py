import unittest

from race_ai.gorical.evolution import choose_research_candidate, research_candidates
from race_ai.gorical.model import SimulationConfig


def candidate_report(*, proposed_loss=4.9, upper=-.02, days=5, hit4=24, ece=.02):
    def metrics(loss, n=120, top4=24, calibration=.02):
        return dict(races=n, log_loss=loss, hit1=4, hit4=top4,
                    brier=.98, ece_10_equal_width=calibration)

    return dict(
        period=dict(scored_days=days),
        scores={
            'dynamic': {'trifecta': metrics(5.0), 'back_leader': metrics(1.4)},
            'shorter_form_memory': {
                'trifecta': metrics(proposed_loss, top4=hit4, calibration=ece),
                'back_leader': metrics(1.38),
            },
        },
        candidate_minus_dynamic_log_loss_ci95={'shorter_form_memory': {'trifecta': [-.25, upper]}},
        simulation={'profiles': {'shorter_form_memory': {'recency_days': 7.0}}},
    )


class GoricalEvolutionTests(unittest.TestCase):
    def test_compare_finite_parameter_changes_from_same_control(self):
        config = SimulationConfig(trials=1000)
        candidates = research_candidates(config)
        self.assertEqual(candidates['shorter_form_memory'].recency_days, 7)
        self.assertEqual(candidates['lower_draft_strength'].draft_strength, .10)
        self.assertEqual(candidates['stronger_shrinkage'].shrinkage, 16)
        sequence = candidates['mean_reverting_form']
        self.assertEqual(sequence.forecast_config(), dict(config.forecast_config(), form_estimator='mean_reverting'))
        wider = candidates['wider_ability_uncertainty']
        self.assertEqual(wider.forecast_config(), dict(config.forecast_config(), ability_uncertainty_scale=1.25))
        self.assertNotIn('wider_ability_uncertainty', research_candidates(wider))
        self.assertNotIn('mean_reverting_form', research_candidates(sequence))
        self.assertTrue(all(candidate.trials == config.trials for candidate in candidates.values()))

    def test_retrospective_gain_only_qualifies_for_future_validation(self):
        decisions = choose_research_candidate(candidate_report())
        self.assertEqual(decisions['research_candidate'], 'shorter_form_memory')
        self.assertEqual(decisions['decisions']['shorter_form_memory']['state'], 'FUTURE_VALIDATION_REQUIRED')
        self.assertFalse(decisions['operational_model_changed'])

    def test_gate_rejects_uncertain_or_regressive_and_holds_undersized_sample(self):
        for modifications in ({'upper': .01}, {'hit4': 23}, {'ece': .03}, {'proposed_loss': 5.1}):
            with self.subTest(modifications=modifications):
                decisions = choose_research_candidate(candidate_report(**modifications))
                self.assertIsNone(decisions['research_candidate'])
                self.assertEqual(decisions['decisions']['shorter_form_memory']['state'], 'RETROSPECTIVE_REJECTED')
        decisions = choose_research_candidate(candidate_report(days=2))
        self.assertEqual(decisions['decisions']['shorter_form_memory']['state'], 'HOLD_INSUFFICIENT_MATCHED_HISTORY')
