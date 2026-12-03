from dataclasses import replace
import unittest

from race_ai.gorical import model
from tests.test_gorical_model import card, completed


class RiderFinalPaceTests(unittest.TestCase):
    config = model.SimulationConfig(trials=256, max_trials=256)

    def forecast(self, size=7, **changes):
        options = dict(seed=441, config=self.config, include_half_lap_times=True) | changes
        result = model.predict(card(size), [completed()], **options)
        result['simulation'].pop('elapsed_seconds')
        return result

    def test_research_offset_preserves_default_and_only_changes_after_final_back(self):
        for size in (7, 9):
            with self.subTest(size=size):
                baseline = self.forecast(size)
                self.assertEqual(baseline, self.forecast(size, rider_final_speed_mps=None))
                self.assertNotIn('rider_final_speed_mps_sha256', baseline['config'])
                faster = self.forecast(size, rider_final_speed_mps={1: .5})
                slower = self.forecast(size, rider_final_speed_mps={1: -.5})
                self.assertEqual(faster, self.forecast(size, rider_final_speed_mps={1: .5}))
                for result in (faster, slower):
                    self.assertEqual(result['model_version'], model.RIDER_PACE_VERSION)
                    self.assertNotEqual(result['input_sha256'], baseline['input_sha256'])
                    self.assertEqual(result['training_sha256'], baseline['training_sha256'])
                    self.assertEqual(result['rider_state'], baseline['rider_state'])
                    self.assertEqual(result['simulation']['line_hypothesis_trials'],
                                     baseline['simulation']['line_hypothesis_trials'])
                    for phase in model.PHASES[:4]:
                        self.assertEqual(result['phases'][phase], baseline['phases'][phase])
                    self.assertNotEqual(result['phases']['GOAL'], baseline['phases']['GOAL'])
                mean = lambda result: result['half_lap_times']['1']['mean_seconds']
                self.assertLess(mean(faster), mean(baseline))
                self.assertLess(mean(baseline), mean(slower))

    def test_digest_uses_sorted_exact_adjustments_and_neutral_values_preserve_laws(self):
        first = self.forecast(rider_final_speed_mps={1: .15, 7: -.35})
        second = self.forecast(rider_final_speed_mps={7: -.35, 1: .15})
        self.assertEqual(first, second)
        key = 'rider_final_speed_mps_sha256'
        self.assertEqual(first['config'][key], model._sha({'1': .15, '7': -.35}))
        self.assertNotIn('rider_final_speed_mps', first['config'])
        baseline = self.forecast()
        neutral = self.forecast(rider_final_speed_mps={7: -0.0})
        self.assertEqual(neutral['config'][key], model._sha({'7': 0.0}))
        self.assertEqual(neutral['phases'], baseline['phases'])
        self.assertEqual(neutral['half_lap_times'], baseline['half_lap_times'])
        self.assertEqual(model.RIDER_FINAL_SPEED_BOUND, .5)
        self.assertEqual(model.RIDER_PACE_VERSION, 'gorical-rider-pace-v1')

    def test_validates_nonempty_active_car_offsets_and_incompatible_candidates(self):
        invalid = ({}, [], {'1': .23}, {True: .1}, {8: .1}, {1: True},
                   {1: float('nan')}, {1: float('inf')}, {1: -.50001}, {1: .51}, {1: '.1'})
        for value in invalid:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'GORICAL_RIDER_FINAL_SPEED_OFFSETS'):
                self.forecast(rider_final_speed_mps=value)
        for args in (dict(programmed_distance=(1625, 4)), dict(final_pace_scale=.99),
                     dict(line_role_form={1: .01}), dict(profile_finish_evidence={}),
                     dict(config=replace(self.config, form_estimator='mean_reverting')),
                     dict(config=replace(self.config, form_weight=.5)),
                     dict(config=replace(self.config, ability_uncertainty_scale=.8)),
                     dict(config=replace(self.config, ability_trend=True)),
                     dict(config=replace(self.config, max_trials=500, tolerance=.1)),
                     dict(config=model.SimulationConfig(trials=4097, max_trials=4097))):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, 'GORICAL_RIDER_FINAL_SPEED_REQUIRES'):
                self.forecast(rider_final_speed_mps={1: .3}, **args)
