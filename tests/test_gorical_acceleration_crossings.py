import math
import unittest
from unittest.mock import patch

import numpy as np

from race_ai.gorical import model
from tests.test_gorical_model import card


class AccelerationCrossingTests(unittest.TestCase):
    def test_crossing_time_solves_the_distance_integral(self):
        travel = np.array([[150., 150., 150., 150.]])
        curvature = np.array([[50., -50., 0., 50.]])
        remaining = np.array([[75., 75., 75., 150.]])
        fraction = model._crossing_fraction(remaining, travel, curvature, np.ones(travel.shape, dtype=bool))
        np.testing.assert_allclose(fraction, [[math.sqrt(2.5) - 1, 2 - math.sqrt(2.5), .5, 1.0]], atol=1e-14)
        np.testing.assert_allclose(model._step_progress(travel, curvature, fraction), remaining, atol=1e-12)
        self.assertEqual(fraction[0, -1], 1.0)

    def test_interval_clearance_and_lane_caps_preserve_the_constrained_path(self):
        distance = np.array([[0., 2.1, 0.], [0., 3., 0.], [0., 3., 0.]])
        travel = np.full(distance.shape, 100.)
        curvature = np.array([[0., 1., 12.], [0., 1., 12.], [0., 1., 12.]])
        lanes = np.array([[0, 0, 1], [0, 0, 1], [0, 0, 1]])
        limited = np.array([[False, False, False], [True, False, False], [False, False, False]])
        np.testing.assert_array_equal(
            model._safe_step_curvature(distance, travel, curvature, lanes, limited),
            [[0., 0., 12.], [0., 0., 12.], [0., 1., 12.]],
        )

    def test_fractional_step_records_only_riders_that_really_reached_the_line(self):
        recorded = np.full((2, 1), np.inf)
        distance = np.zeros_like(recorded)
        advanced = np.full_like(recorded, 150)
        curvature = np.full_like(recorded, 50)
        model._record_first_crossing(recorded, line=75., distance=distance, advanced=advanced, curvature=curvature,
                                     step_fraction=np.array([[.6], [.5]]), elapsed=np.ones((2, 1)), dt=10.)
        self.assertAlmostEqual(recorded[0, 0], 1 + 10 * (math.sqrt(2.5) - 1))
        self.assertTrue(np.isinf(recorded[1, 0]))

    def test_research_requires_geometry_and_a_matching_fixed_batch(self):
        race = card(7)
        for base, changes in (
            (dict(race, context={}), {}),
            (race, {'config': model.SimulationConfig(trials=32, max_trials=64, tolerance=.1)}),
            (race, {'omit_recent_race_load': True}),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(
                ValueError, 'ACCELERATION_CROSSINGS_REQUIRES_FIXED_OFFICIAL_GEOMETRY',
            ):
                model.predict(base, [], seed=441, acceleration_aware_crossings=True, **changes)

    def test_opt_in_uses_same_inputs_and_common_per_rider_lap_clock(self):
        race = card(7)
        options = dict(seed=441, config=model.SimulationConfig(trials=32, max_trials=32),
                       include_half_lap_times=True, include_final_lap_times=True, include_early_half_lap_times=True)
        current = model.predict(race, [], **options)
        observed = []
        crossing = model._record_first_crossing

        def observe(recorded, **segment):
            crossing(recorded, **segment)
            if segment['line'] == 400:
                observed.append(recorded.copy())

        with patch.object(model, '_record_first_crossing', side_effect=observe):
            candidate = model.predict(race, [], **options, acceleration_aware_crossings=True)
        self.assertEqual(candidate['model_version'], model.ACCELERATION_CROSSINGS_VERSION)
        self.assertEqual(candidate['input_sha256'], current['input_sha256'])
        self.assertEqual(candidate['training_sha256'], current['training_sha256'])
        self.assertTrue(candidate['config']['acceleration_aware_crossings'])
        self.assertNotIn('acceleration_aware_crossings', current['config'])
        coverage = candidate['coverage']
        self.assertGreater(coverage['acceleration_aware_rider_steps'], 0)
        self.assertLessEqual(coverage['acceleration_aware_rider_steps'], coverage['acceleration_eligible_rider_steps'])
        self.assertTrue(np.isfinite(observed[-1]).all())
        self.assertTrue(any(np.isfinite(item).any() and not np.isfinite(item).all() for item in observed))
        for car, metric in candidate['early_half_lap_times'].items():
            self.assertAlmostEqual(metric['mean_seconds'] + candidate['half_lap_times'][car]['mean_seconds'],
                                   candidate['final_lap_times'][car]['mean_seconds'])
        self.assertAlmostEqual(sum(candidate['trifecta'].values()), 1.0)
