import unittest
from unittest.mock import patch

import numpy as np

from race_ai.gorical import model
from tests.test_gorical_model import card
from tests.test_gorical_programmed_motion import programmed_card


class EarlyHalfLapClockTests(unittest.TestCase):
    def test_early_half_lap_summarizes_paired_trials_and_preserves_existing_output(self):
        for race, scheduling, config in (
            (card(7), {}, model.SimulationConfig(trials=32, max_trials=64, tolerance=.001)),
            (programmed_card(9, lap=333.3, straight=46), {'programmed_distance': (2025, 6)},
             model.SimulationConfig(trials=32, max_trials=32)),
        ):
            with self.subTest(scheduling=scheduling):
                def forecast(**options):
                    report = model.predict(race, [], seed=441, config=config, **scheduling, **options)
                    report['simulation'].pop('elapsed_seconds')
                    return report

                plain = forecast()
                pair = dict(include_half_lap_times=True, include_final_lap_times=True)
                baseline = forecast(**pair)
                measured = forecast(include_early_half_lap_times=True)
                batches = []
                run_motion = model._motion_batch

                def remember(*args, **kwargs):
                    result = run_motion(*args, **kwargs)
                    batches.append(kwargs['final_lap_seconds'] - kwargs['half_lap_seconds'])
                    return result

                with patch.object(model, '_motion_batch', side_effect=remember):
                    together = forecast(**pair, include_early_half_lap_times=True)
                early = together.pop('early_half_lap_times')
                self.assertEqual(early, measured.pop('early_half_lap_times'))
                self.assertEqual(measured, plain)
                self.assertEqual(together, baseline)

                seconds = np.concatenate(batches)
                expected = np.stack((seconds.mean(axis=0), *np.quantile(seconds, (.1, .9), axis=0)))
                self.assertTrue((seconds > 0).all())
                actual = []
                for car, summary in early.items():
                    self.assertEqual(set(summary), {'mean_seconds', 'p10_seconds', 'p90_seconds'})
                    actual.append([summary[key] for key in ('mean_seconds', 'p10_seconds', 'p90_seconds')])
                    self.assertAlmostEqual(summary['mean_seconds'] + baseline['half_lap_times'][car]['mean_seconds'],
                                           baseline['final_lap_times'][car]['mean_seconds'])
                np.testing.assert_allclose(np.array(actual).T, expected, atol=1e-12, rtol=0)
                mixed_p10 = [baseline['final_lap_times'][car]['p10_seconds']
                             - baseline['half_lap_times'][car]['p10_seconds'] for car in early]
                self.assertFalse(np.allclose(mixed_p10, expected[1]))

    def test_early_half_lap_requires_geometry_and_both_individual_crossings(self):
        race = programmed_card()
        options = dict(seed=441, config=model.SimulationConfig(trials=4, max_trials=4),
                       include_early_half_lap_times=True)
        missing_geometry = dict(race, context={})
        with self.assertRaisesRegex(ValueError, '^GORICAL_EARLY_HALF_LAP_GEOMETRY_REQUIRED$'):
            model.predict(missing_geometry, [], **options)
        crossing = model._record_first_crossing
        for missed_line in (400, 600):
            def omit_crossing(recorded, **segment):
                if segment['line'] != missed_line:
                    crossing(recorded, **segment)

            with (self.subTest(missed_line=missed_line),
                  patch.object(model, '_record_first_crossing', side_effect=omit_crossing),
                  self.assertRaisesRegex(ValueError, '^GORICAL_EARLY_HALF_LAP_CROSSING_UNAVAILABLE$')):
                model.predict(race, [], **options, allow_missing_final_lap_times=True)

    def test_optional_early_failure_keeps_other_results_from_same_motion(self):
        race = programmed_card()
        kwargs = dict(seed=441, config=model.SimulationConfig(trials=4, max_trials=4),
                      include_half_lap_times=True, include_final_lap_times=True)
        expected = model.predict(race, [], **kwargs)
        real_motion = model._motion_batch

        def fail_early_only(*args, **options):
            result = real_motion(*args, **options)
            options['early_half_lap_seconds'][0, 0] = np.inf
            return result

        with patch.object(model, '_motion_batch', side_effect=fail_early_only) as motion:
            actual = model.predict(race, [], **kwargs, include_early_half_lap_times=True,
                                   allow_missing_early_half_lap_times=True)
        self.assertEqual(motion.call_count, 1)
        for forecast in (expected, actual):
            del forecast['simulation']['elapsed_seconds']
        self.assertEqual(actual, expected)
