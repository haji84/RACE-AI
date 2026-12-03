import math
import unittest
from unittest.mock import patch

import numpy as np

from race_ai.gorical import model
from tests.test_gorical_model import card
from tests.test_gorical_programmed_motion import programmed_card


class FinalLapClockTests(unittest.TestCase):
    def test_final_lap_is_independent_of_half_lap_and_keeps_race_law(self):
        cases = (
            (card(7), {}, model.SimulationConfig(trials=32, max_trials=64, tolerance=.001)),
            (programmed_card(9, lap=333.3, straight=46), {'programmed_distance': (2025, 6)},
             model.SimulationConfig(trials=32, max_trials=32)),
        )
        for race, options, config in cases:
            with self.subTest(programmed=bool(options)):
                def forecast(**timings):
                    result = model.predict(race, [], seed=441, config=config, **options, **timings)
                    result['simulation'].pop('elapsed_seconds')
                    return result

                plain = forecast()
                half = forecast(include_half_lap_times=True)
                final = forecast(include_final_lap_times=True)
                both = forecast(include_half_lap_times=True, include_final_lap_times=True)
                self.assertEqual(final, dict(plain, final_lap_times=both['final_lap_times']))
                self.assertEqual(both, dict(half, final_lap_times=final['final_lap_times']))
                if not options:
                    self.assertEqual(both['simulation']['trials'], 64)
                self.assertEqual(set(both['final_lap_times']), set(both['half_lap_times']))
                for car, timing in both['final_lap_times'].items():
                    self.assertEqual(set(timing), {'mean_seconds', 'p10_seconds', 'p90_seconds'})
                    for metric, seconds in timing.items():
                        self.assertTrue(math.isfinite(seconds))
                        self.assertGreater(seconds, both['half_lap_times'][car][metric])
                        self.assertGreaterEqual(seconds, race['context']['lap_m'] / 22.5)
                    self.assertLessEqual(timing['p10_seconds'], timing['p90_seconds'])

    def test_individual_final_home_clock_continues_after_leader_checkpoint(self):
        observed = []
        real_crossing = model._record_first_crossing

        def observe(recorded, **segment):
            real_crossing(recorded, **segment)
            if segment['line'] == 400:
                observed.append(recorded.copy())

        with patch.object(model, '_record_first_crossing', side_effect=observe):
            model.predict(programmed_card(), [], seed=441,
                          config=model.SimulationConfig(trials=1, max_trials=1),
                          include_final_lap_times=True)
        first = next(clock for clock in observed if np.isfinite(clock).any())
        self.assertEqual(np.isfinite(first).sum(), 1)
        self.assertTrue(np.isfinite(observed[-1]).all())
        self.assertTrue((observed[-1][np.isinf(first)] > first.min()).all())

    def test_incomplete_optional_final_home_leaves_the_same_forecast_and_half_lap(self):
        race = programmed_card()
        options = dict(seed=441, config=model.SimulationConfig(trials=4, max_trials=4),
                       include_half_lap_times=True)
        expected = model.predict(race, [], **options)
        crossing = model._record_first_crossing

        def omit_home(recorded, **segments):
            if segments['line'] != 400:
                crossing(recorded, **segments)

        with patch.object(model, '_record_first_crossing', side_effect=omit_home):
            with self.assertRaisesRegex(ValueError, 'GORICAL_FINAL_LAP_CROSSING_UNAVAILABLE'):
                model.predict(race, [], **options, include_final_lap_times=True)
            retained = model.predict(race, [], **options, include_final_lap_times=True,
                                     allow_missing_final_lap_times=True)
        for forecast in (retained, expected):
            del forecast['simulation']['elapsed_seconds']
        self.assertEqual(retained, expected)

    def test_shared_step_landing_on_a_rounded_line_records_only_that_rider(self):
        recorded = np.full((2, 1), np.inf)
        distance = np.array([[399.], [399.]])
        advanced = np.array([[401.], [401.]])
        fractions = np.array([[math.nextafter(.5, 0.)], [.49]])
        elapsed = np.array([[1.], [1.]])
        dt = np.array([[2.], [2.]])
        self.assertEqual((distance + (advanced - distance) * fractions)[0, 0], 400.)
        model._record_first_crossing(recorded, line=400., distance=distance, advanced=advanced,
                                     step_fraction=fractions, elapsed=elapsed, dt=dt)
        self.assertEqual(recorded[0, 0], (elapsed + dt * fractions)[0, 0])
        self.assertTrue(np.isinf(recorded[1, 0]))

    def test_requires_explicit_valid_nominal_geometry(self):
        for lap_m in (None, 0, float('nan')):
            with self.subTest(lap_m=lap_m):
                race = card()
                race['context']['lap_m'] = lap_m
                with self.assertRaisesRegex(ValueError, '^GORICAL_FINAL_LAP_GEOMETRY_REQUIRED$'):
                    model.predict(race, [], seed=8, include_final_lap_times=True)
