from dataclasses import replace
import math
import unittest
from unittest.mock import patch

import numpy as np

from race_ai.gorical import model
from tests.test_gorical_model import card, completed


def programmed_card(size=7, lap=400, straight=55):
    race = card(size)
    race['context'].update(lap_m=lap, straight_m=straight)
    return race


class ProgrammedMotionTests(unittest.TestCase):
    config = model.SimulationConfig(trials=96, max_trials=96)

    def test_checkpoints_follow_exact_schedule_with_unchanged_terminal_spacing(self):
        for distance, laps, lap, straight in ((2025, 5, 400, 55), (1625, 4, 400, 55),
                                               (2040, 4, 500, 52), (2035, 6, 335, 45),
                                               (2025, 6, 333.3, 46), (2025, 6, 333, 46)):
            with self.subTest(schedule=(distance, laps), lap=lap):
                prefix, terminal = model._programmed_checkpoints((distance, laps), dict(lap_m=lap, straight_m=straight))
                self.assertEqual(len(prefix), laps - 2)
                self.assertEqual(prefix[0], distance - (laps - 1) * lap)
                self.assertEqual(prefix[-1], distance - 2 * lap)
                self.assertEqual(terminal, (distance - 1.5 * lap, distance - lap, distance - .5 * lap,
                                            distance - straight, distance))
                self.assertTrue(all(a < b for a, b in zip(prefix + terminal, (prefix + terminal)[1:])))
        _, capped = model._programmed_checkpoints((1625, 4), dict(lap_m=400, straight_m=150))
        self.assertEqual(capped[-2], 1625 - 0.3 * 400)
        with self.assertRaisesRegex(ValueError, 'HOME_GEOMETRY'):
            model._programmed_checkpoints((2220, 4), dict(lap_m=500, straight_m=52))

    def test_candidate_preserves_default_contract_and_carries_prefix_state_into_finish(self):
        for size in (7, 9):
            with self.subTest(size=size):
                race = programmed_card(size)
                kwargs = dict(seed=441, config=self.config, include_half_lap_times=True)
                baseline = model.predict(race, [completed()], **kwargs)
                implicit_default = model.predict(race, [completed()], programmed_distance=None, **kwargs)
                candidate = model.predict(race, [completed()], programmed_distance=(2025, 5), **kwargs)
                repeat = model.predict(race, [completed()], programmed_distance=(2025, 5), **kwargs)
                untimed = model.predict(race, [completed()], programmed_distance=(2025, 5),
                                        **dict(kwargs, include_half_lap_times=False))
                for report in (baseline, implicit_default, candidate, repeat, untimed):
                    report['simulation'].pop('elapsed_seconds')
                self.assertEqual(baseline, implicit_default)
                self.assertEqual(candidate, repeat)
                self.assertEqual(tuple(candidate['phases']), model.PHASES)
                self.assertEqual(candidate['model_version'], model.PROGRAMMED_MOTION_VERSION)
                self.assertEqual(baseline['model_version'], model.MODEL_VERSION)
                self.assertNotEqual(candidate['input_sha256'], baseline['input_sha256'])
                self.assertEqual(candidate['training_sha256'], baseline['training_sha256'])
                self.assertEqual(candidate['rider_state'], baseline['rider_state'])
                self.assertEqual(candidate['config'], dict(baseline['config'], programmed_distance=dict(distance_m=2025, laps=5)))
                self.assertNotEqual(candidate['trifecta'], baseline['trifecta'])
                self.assertEqual(untimed, {key: value for key, value in candidate.items() if key != 'half_lap_times'})
                for car, timing in candidate['half_lap_times'].items():
                    first_lap = candidate['phases']['INITIAL']['simulated_means'][car]['progress_m']
                    self.assertGreater(first_lap, 0)
                    self.assertLessEqual(first_lap, 425.0 + 1e-9)
                    self.assertLess(first_lap, candidate['phases']['BELL']['simulated_means'][car]['progress_m'])
                    self.assertAlmostEqual(candidate['phases']['GOAL']['simulated_means'][car]['progress_m'], 2025)
                    self.assertLess(candidate['phases']['BELL']['simulated_means'][car]['reserve'],
                                    baseline['phases']['BELL']['simulated_means'][car]['reserve'])
                    self.assertTrue(all(math.isfinite(value) and 8 < value < 35 for value in timing.values()))

    def test_added_prefix_draws_do_not_consume_the_first_terminal_draw(self):
        real_generator = np.random.default_rng
        streams = []

        class Trace:
            def __init__(self, seed):
                self.generator = real_generator(seed)
                self.motion_draws = []

            def normal(self, *args, **kwargs):
                data = self.generator.normal(*args, **kwargs)
                if args[:2] == (0, .19) and not self.motion_draws:
                    self.motion_draws.append(data.copy())
                return data

            def __getattr__(self, name):
                return getattr(self.generator, name)

        def traced(seed):
            stream = Trace(seed)
            streams.append(stream)
            return stream

        with patch.object(model.np.random, 'default_rng', traced):
            model.predict(programmed_card(), (), seed=441, config=self.config)
            model.predict(programmed_card(), (), seed=441, config=self.config, programmed_distance=(1625, 4))
        self.assertEqual(len(streams), 3)
        np.testing.assert_array_equal(streams[0].motion_draws[0], streams[1].motion_draws[0])
        self.assertFalse(np.array_equal(streams[1].motion_draws[0], streams[2].motion_draws[0]))

    def test_bad_distance_geometry_and_compound_modes_are_held(self):
        race = programmed_card()
        for value in ((True, 4), (1625, 4.0), (1625, 7), (1200, 4), (1800, 4), {}, (1625,)):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'GORICAL_PROGRAMMED_'):
                model.predict(race, (), seed=1, programmed_distance=value)
        for context in ({'lap_m': 400}, {'straight_m': 55}, {'lap_m': 250, 'straight_m': 55},
                        {'lap_m': 400, 'straight_m': 250}):
            with self.subTest(context=context), self.assertRaisesRegex(ValueError, 'GORICAL_PROGRAMMED_'):
                model.predict(dict(race, context=context), (), seed=1, programmed_distance=(1625, 4))
        for kwargs in (dict(config=replace(self.config, tolerance=.1)),
                       dict(config=model.SimulationConfig(trials=4097, max_trials=4097)),
                       dict(config=replace(self.config, ability_trend=True)), dict(final_pace_scale=.99),
                       dict(line_role_form={1: .01}), dict(profile_finish_evidence={})):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, 'GORICAL_PROGRAMMED_'):
                model.predict(race, (), seed=1, programmed_distance=(1625, 4), **kwargs)
