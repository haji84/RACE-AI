from copy import deepcopy
from math import fsum
import unittest

from race_ai.gorical import evolution
from race_ai.gorical.evolution import choose_research_candidate, research_candidates
from race_ai.gorical.model import SimulationConfig, predict
from tests.test_gorical_model import card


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

    def test_half_count_calibrates_one_joint_law_and_preserves_rank_ties(self):
        for size in (7, 9):
            with self.subTest(size=size):
                primary = predict(card(size), [], seed=112)
                original = deepcopy(primary)
                view = evolution.ordered_half_count_score_inputs(primary)
                baseline = primary['trifecta']
                zero = next(ticket for ticket, probability in baseline.items() if probability == 0)
                self.assertEqual(view['trifecta'][zero], 1 / (2000 + len(baseline)))
                self.assertEqual(set(view), {'trifecta', 'exacta', 'phases'})
                pairs = ((baseline, view['trifecta']), (primary['exacta'], view['exacta']),
                         (primary['phases']['GOAL']['leader'], view['phases']['GOAL']['leader']))
                for current, candidate in pairs:
                    self.assertEqual(candidate.keys(), current.keys())
                    self.assertAlmostEqual(fsum(candidate.values()), 1)
                    self.assertEqual(sorted(current, key=lambda k: (-current[k], k)),
                                     sorted(candidate, key=lambda k: (-candidate[k], k)))
                for prefix, probability in view['exacta'].items():
                    combined = fsum(value for ticket, value in view['trifecta'].items()
                                    if ticket.rsplit('-', 1)[0] == prefix)
                    self.assertAlmostEqual(probability, combined)
                for car, probability in view['phases']['GOAL']['leader'].items():
                    combined = fsum(value for ticket, value in view['exacta'].items()
                                    if ticket.split('-', 1)[0] == car)
                    self.assertAlmostEqual(probability, combined)
                self.assertEqual(view['phases']['FINAL_BACK']['leader'], primary['phases']['FINAL_BACK']['leader'])
                self.assertEqual(primary, original)

    def test_half_count_rejects_non_sampled_or_inconsistent_inputs(self):
        primary = predict(card(), [], seed=112)
        ticket = next(iter(primary['trifecta']))
        prefix = next(iter(primary['exacta']))
        for forecast in (
            dict(primary, simulation=dict(primary['simulation'], trials=999)),
            dict(primary, trifecta=dict(primary['trifecta'], **{ticket: .0003})),
            dict(primary, exacta=dict(primary['exacta'], **{prefix: -1})),
        ):
            with self.subTest(forecast_id=id(forecast)):
                with self.assertRaisesRegex(ValueError, 'GORICAL_ORDERED_MC_CALIBRATION_INPUT'):
                    evolution.ordered_half_count_score_inputs(forecast)
