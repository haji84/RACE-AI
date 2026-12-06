from dataclasses import replace
from datetime import datetime, timedelta
import itertools
from math import isfinite
import unittest

import numpy as np

from race_ai.gorical import model
from race_ai.gorical.model import PHASES, SimulationConfig, predict


def card(size=7):
    numbers = range(1, size + 1)
    return {
        'race_id': 'test-race',
        'cutoff_at': '2026-10-08T01:00:00Z',
        'entrants': [{'number': n, 'rider_id': str(100 + n)} for n in numbers],
        'lines': [[1, 2, 3], [4, 5, 6], list(range(7, size + 1))],
        'context': {'venue': 'synthetic', 'lap_m': 400},
    }


def completed(available_at='2026-10-07T02:00:00Z', race_id='test-past'):
    return {
        'race_id': race_id,
        'race_at': '2026-10-07T01:05:00Z',
        'available_at': available_at,
        'entrants': card()['entrants'],
        'finish': [7, 3, 4, 6, 2, 1, 5],
        'back_leader': 7,
    }


class GoricalModelTests(unittest.TestCase):
    config = SimulationConfig(trials=160, max_trials=160)

    def run_race(self, race=None, history=()):
        return predict(race or card(), history, seed=441, config=self.config)

    def test_probabilities_share_one_strict_order_distribution_in_7_and_9_fields(self):
        for size in (7, 9):
            with self.subTest(size=size):
                result = self.run_race(card(size))
                entries = set(range(1, size + 1))
                self.assertEqual(tuple(result['phases']), PHASES)
                self.assertEqual(result['order'], result['phases']['GOAL']['order'])
                self.assertEqual(set(result['trifecta']), {
                    '-'.join(map(str, choice)) for choice in itertools.permutations(entries, 3)
                })
                self.assertAlmostEqual(sum(result['trifecta'].values()), 1)
                for phase in result['phases'].values():
                    self.assertAlmostEqual(sum(phase['leader'].values()), 1)
                    self.assertAlmostEqual(sum(phase['order'].values()), 1)
                    for order in phase['order']:
                        cars = list(map(int, order.split('-')))
                        self.assertEqual(len(cars), size)
                        self.assertEqual(set(cars), entries)
                    for rider in phase['positions'].values():
                        self.assertAlmostEqual(sum(rider), 1)
                    for rank in zip(*phase['positions'].values()):
                        self.assertAlmostEqual(sum(rank), 1)
                self.assertNotEqual(result['phases']['INITIAL']['order'], result['order'])
                self.assertEqual(result['order'], self.run_race(card(size))['order'])

    def test_widened_capability_uncertainty_changes_simulated_motion_before_finish(self):
        baseline = self.run_race(card(), [completed()])
        widened = replace(self.config, ability_uncertainty_scale=1.25)
        trial = predict(card(), [completed()], seed=441, config=widened)
        self.assertNotIn('ability_uncertainty_scale', baseline['config'])
        self.assertEqual(trial['config']['ability_uncertainty_scale'], 1.25)
        self.assertEqual(trial['training_sha256'], baseline['training_sha256'])
        self.assertEqual(trial['rider_state'], baseline['rider_state'])
        self.assertNotEqual(trial['phases']['BELL']['simulated_means'], baseline['phases']['BELL']['simulated_means'])
        self.assertNotEqual(trial['trifecta'], baseline['trifecta'])
        self.assertAlmostEqual(sum(trial['trifecta'].values()), 1.0)
        self.assertEqual(trial['order'], trial['phases']['GOAL']['order'])
        for value in (False, 0, float('inf'), 2.1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                replace(self.config, ability_uncertainty_scale=value)

    def test_venue_affinity_uses_rider_history_at_each_geographic_level(self):
        race = card()
        same_venue = dict(completed(race_id='same-venue'), context=race['context'],
                          finish=[1, 2, 3, 4, 5, 6, 7])
        other_venue = dict(completed(race_id='same-lap'), context={'venue': 'peer', 'lap_m': 400},
                           finish=[7, 6, 5, 4, 3, 2, 1])
        other_lap = dict(completed(race_id='other-lap'), context={'venue': 'elsewhere', 'lap_m': 333.3},
                         finish=[2, 3, 4, 1, 5, 6, 7])
        history = [same_venue, other_venue, other_lap]

        def forecast(mode, history):
            return predict(race, history, seed=441, config=self.config, _venue_affinity_mode=mode)

        modes = ('nationwide', 'circumference', 'venue', 'hierarchical')
        outputs = {mode: forecast(mode, history) for mode in modes}
        affinity = {mode: output['rider_state']['1']['context_affinity']
                    for mode, output in outputs.items()}
        self.assertEqual(affinity['nationwide'], 0)
        self.assertAlmostEqual(affinity['circumference'], 0)
        self.assertGreater(affinity['hierarchical'], 0)
        self.assertGreater(affinity['venue'], affinity['hierarchical'])
        self.assertNotEqual(outputs['venue']['trifecta'], outputs['nationwide']['trifecta'])
        self.assertEqual(len({row['input_sha256'] for row in outputs.values()}), 4)
        self.assertEqual(len({row['training_sha256'] for row in outputs.values()}), 1)

        unavailable = dict(same_venue, race_id='late', available_at='2026-10-08T01:00:00Z')
        for mode, existing in outputs.items():
            after_cutoff = forecast(mode, history + [unavailable])
            self.assertEqual(after_cutoff['input_sha256'], existing['input_sha256'])
            self.assertEqual(after_cutoff['trifecta'], existing['trifecta'])

    def test_venue_affinity_fallback_and_default_retain_prediction_contracts(self):
        race = card()
        prior = dict(completed(), context={'venue': 'synthetic'})
        nationwide = predict(race, [prior], seed=441,
                             config=self.config, _venue_affinity_mode='nationwide')
        hierarchical = predict(race, [prior], seed=441,
                                config=self.config, _venue_affinity_mode='hierarchical')
        self.assertEqual(hierarchical['rider_state'], nationwide['rider_state'])
        self.assertEqual(hierarchical['trifecta'], nationwide['trifecta'])
        self.assertNotIn('venue_affinity_mode', self.run_race(race, [prior])['config'])
        for invalid in (True, None, 'unregistered'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                predict(race, [prior], seed=441, config=self.config, _venue_affinity_mode=invalid)

    def profile_card(self):
        return dict(card(), race_id='202610080101', inputs_as_of='2026-10-08T00:45:00Z')

    @staticmethod
    def profile_event(**changes):
        return dict({
            'car': 1, 'race_id': '202609300101', 'published_at': '2026-09-29T16:00:00Z',
            'rank': 1, 'field_size': 7, 'source_sha256': 'a' * 64,
        }, **changes)

    def profile_predict(self, events, history=(), *, proof='1' * 64, **kwargs):
        config = kwargs.pop('config', self.config)
        return predict(self.profile_card(), history, seed=441, config=config,
                       profile_finish_evidence={'proof_sha256': proof, 'events': events}, **kwargs)

    def test_personal_finish_evidence_only_changes_weighted_ability_and_form(self):
        race, history = self.profile_card(), [completed()]
        baseline = self.run_race(race, history)
        neutral = predict(race, history, seed=441, config=self.config, profile_finish_evidence=None)
        for report in (baseline, neutral):
            del report['simulation']['elapsed_seconds']
        self.assertEqual(model._sha(baseline), model._sha(neutral))
        self.assertNotIn('profile_finish_evidence', baseline['config'])
        self.assertNotIn('profile_finish_exposures', baseline['coverage'])

        tuned = self.profile_predict([self.profile_event()], history)
        self.assertEqual(tuned['coverage']['profile_finish_exposures'], 1)
        self.assertEqual(tuned['coverage']['profile_finish_riders'], 1)
        self.assertEqual(tuned['coverage']['training_races'], 1)
        previous, current = (r['rider_state']['1'] for r in (baseline, tuned))
        added_weight = .5 * 2 ** (-8 / self.config.baseline_days)
        self.assertAlmostEqual(current['effective_history'], previous['effective_history'] + added_weight)
        self.assertGreater(current['baseline'], previous['baseline'])
        self.assertGreater(current['form'], previous['form'])
        self.assertLess(current['uncertainty'], previous['uncertainty'])
        for name in ('observations', 'last_race_days', 'recent_load', 'early_tendency',
                     'attack_tendency', 'motion_support'):
            self.assertEqual(current[name], previous[name])
        self.assertEqual(tuned['rider_state']['2'], baseline['rider_state']['2'])
        self.assertNotEqual(tuned['order'], baseline['order'])
        self.assertEqual(set(tuned['config']['profile_finish_evidence']),
                         {'proof_sha256', 'effective_events_sha256'})
        for name in ('input_sha256', 'training_sha256'):
            self.assertNotEqual(tuned[name], baseline[name])
            self.assertNotEqual(tuned[name], self.profile_predict(
                [self.profile_event()], history, proof='2' * 64)[name])

    def test_personal_finish_uses_jst_date_and_deduplicates_only_admitted_full_races(self):
        event = self.profile_event()
        bound = self.profile_event(race_id='202609080203', published_at='2026-09-08T12:00:00+09:00')
        full = completed(race_id=event['race_id'])
        full.update(race_at='2026-09-30T01:00:00+09:00', available_at='2026-09-30T02:00:00+09:00')
        report = self.profile_predict([event, bound], [full])
        same = self.profile_predict([bound], [full])
        reversed_order = self.profile_predict([bound, event], [full])
        self.assertEqual(report['coverage']['profile_finish_exposures'], 1)
        self.assertEqual(report['coverage']['training_races'], 1)
        for field in ('training_sha256', 'input_sha256', 'rider_state', 'config'):
            self.assertTrue(report[field] == same[field] == reversed_order[field])
        unavailable = dict(full, available_at='2026-10-08T01:00:00Z')
        report = self.profile_predict([event, bound], [unavailable])
        self.assertEqual(report['coverage']['profile_finish_exposures'], 2)
        self.assertEqual(report['coverage']['profile_finish_riders'], 1)
        self.assertEqual(report['coverage']['training_races'], 0)
        self.assertIsNone(report['rider_state']['1']['last_race_days'])

    def test_personal_finish_rejects_malformed_or_incompatible_candidate_inputs(self):
        event = self.profile_event()
        for changed in (
            {'car': True}, {'car': 8}, {'race_id': '202610080101'}, {'race_id': '202610010101'},
            {'race_id': '202609070101'}, {'race_id': '202609300113'}, {'race_id': '202609300001'},
            {'race_id': '202609310101'}, {'published_at': '2026-09-29T12:00:00Z'},
            {'published_at': '2026-10-08T00:46:00Z'}, {'published_at': '2026-09-30T01:00:00'},
            {'rank': True}, {'rank': 8}, {'field_size': 4}, {'source_sha256': 'A' * 64},
            {'extra_field': 'unapproved'},
        ):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'PROFILE_FINISH'):
                self.profile_predict([dict(event, **changed)])
        for events, proof in (([event, event], '1' * 64), ([event], 'hello'), ([], '1' * 64)):
            with self.assertRaisesRegex(ValueError, 'PROFILE_FINISH'):
                self.profile_predict(events, proof=proof)
        for options in (dict(final_pace_scale=.99), dict(line_role_form={1: .01}),
                        dict(config=replace(self.config, form_estimator='mean_reverting'))):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'PROFILE_FINISH'):
                self.profile_predict([event], **options)

    def test_half_lap_telemetry_does_not_change_the_existing_simulation(self):
        lengths = []
        for field_size, lap_m in ((7, 333.33), (9, 500.0)):
            with self.subTest(field_size=field_size, lap_m=lap_m):
                race = card(field_size)
                race['context']['lap_m'] = lap_m
                config = SimulationConfig(trials=64, max_trials=128, tolerance=.08)
                normal = predict(race, [], seed=441, config=config)
                self.assertNotIn('half_lap_times', normal)
                optional = predict(race, [], seed=441, config=config, include_half_lap_times=True)
                timed = optional.pop('half_lap_times')
                optional['simulation'].pop('elapsed_seconds')
                normal['simulation'].pop('elapsed_seconds')
                self.assertTrue(optional == normal)
                self.assertEqual(set(timed), {str(n) for n in range(1, field_size + 1)})
                for values in timed.values():
                    mean, low, high = (values[key] for key in ('mean_seconds', 'p10_seconds', 'p90_seconds'))
                    self.assertTrue(all(isfinite(x) for x in (mean, low, high)))
                    self.assertLessEqual(lap_m / 45, low)
                    self.assertLess(low, mean)
                    self.assertLess(mean, high)
                    self.assertLess(high, lap_m / 12)
                lengths.append(sum(row['mean_seconds'] for row in timed.values()) / field_size)
        self.assertGreater(lengths[1], lengths[0] + 3)

    def test_final_pace_scale_changes_only_trajectories_after_the_back_checkpoint(self):
        for size, lap_m in ((7, 333.33), (9, 500.0)):
            with self.subTest(size=size, lap=lap_m):
                race = card(size)
                race['context']['lap_m'] = lap_m
                options = dict(seed=441, config=self.config, include_half_lap_times=True)
                normal = predict(race, [], **options)
                neutral = predict(race, [], **options, final_pace_scale=1.0)
                for result in (normal, neutral):
                    result['simulation'].pop('elapsed_seconds')
                self.assertTrue(neutral == normal)
                half_lap_means = []
                for scale in (model.MIN_FINAL_PACE_SCALE, model.MAX_FINAL_PACE_SCALE):
                    candidate = predict(race, [], **options, final_pace_scale=scale)
                    self.assertEqual(candidate['config']['final_pace_scale'], scale)
                    self.assertEqual(candidate['input_sha256'], normal['input_sha256'])
                    self.assertEqual(candidate['training_sha256'], normal['training_sha256'])
                    self.assertEqual(candidate['model_version'], normal['model_version'])
                    self.assertEqual(candidate['simulation']['line_hypothesis_trials'],
                                     normal['simulation']['line_hypothesis_trials'])
                    for phase in ('INITIAL', 'BELL', 'FINAL_HOME', 'FINAL_BACK'):
                        self.assertTrue(candidate['phases'][phase] == normal['phases'][phase])
                    self.assertFalse(candidate['phases']['GOAL'] == normal['phases']['GOAL'])
                    half_lap_means.append(sum(row['mean_seconds'] for row in candidate['half_lap_times'].values()))
                self.assertGreater(half_lap_means[0], sum(
                    row['mean_seconds'] for row in normal['half_lap_times'].values()
                ))
                self.assertGreater(half_lap_means[0], half_lap_means[1])

    def test_final_pace_scale_requires_finite_bounds_and_fixed_one_batch(self):
        for scale in (float('nan'), float('inf'), .93999, 1.06001, True, '1'):
            with self.subTest(scale=scale), self.assertRaisesRegex(
                    ValueError, '^GORICAL_FINAL_PACE_SCALE_INVALID$'):
                predict(card(), [], seed=44, config=self.config, final_pace_scale=scale)
        adaptive = SimulationConfig(trials=16, max_trials=64, tolerance=.10)
        multibatch = SimulationConfig(trials=4097, max_trials=4097)
        for config in (adaptive, multibatch):
            with self.subTest(config=config), self.assertRaisesRegex(
                    ValueError, '^GORICAL_FINAL_PACE_REQUIRES_FIXED_SINGLE_BATCH$'):
                predict(card(), [], seed=44, config=config, final_pace_scale=.98)
        baseline = predict(card(), [], seed=44, config=adaptive)
        explicit = predict(card(), [], seed=44, config=adaptive, final_pace_scale=1)
        for result in (baseline, explicit):
            result['simulation'].pop('elapsed_seconds')
        self.assertTrue(explicit == baseline)

    def test_late_line_following_changes_only_behavior_after_the_back_checkpoint(self):
        for size in (7, 9):
            with self.subTest(size=size):
                options = dict(seed=441, config=self.config, include_early_half_lap_times=True)
                race = card(size)
                base = predict(race, [completed()], **options)
                explicit_default = predict(race, [completed()], **options, weaken_late_line_following=False)
                candidate = predict(race, [completed()], **options, weaken_late_line_following=True)
                for forecast in (base, explicit_default):
                    forecast['simulation'].pop('elapsed_seconds')
                self.assertEqual(base, explicit_default)
                self.assertEqual(candidate['model_version'], model.MODEL_VERSION + '-late-line-following')
                self.assertEqual(candidate['config'], dict(base['config'], late_line_following_scale=0.5))
                for field in ('seed', 'input_sha256', 'training_sha256', 'rider_state', 'coverage'):
                    self.assertEqual(candidate[field], base[field])
                for stage in ('INITIAL', 'BELL', 'FINAL_HOME', 'FINAL_BACK'):
                    self.assertEqual(candidate['phases'][stage], base['phases'][stage])
                self.assertNotEqual(candidate['phases']['GOAL']['action_share'], base['phases']['GOAL']['action_share'])
                self.assertNotEqual(candidate['trifecta'], base['trifecta'])

    def test_late_line_following_requires_fixed_unchanged_inputs_and_supplied_adjacency(self):
        for invalid in (0, 1, None, 'true'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'GORICAL_LATE_LINE_FOLLOWING_FLAG'):
                predict(card(), [], seed=441, config=self.config, weaken_late_line_following=invalid)

        normal = card()
        unknown = dict(normal)
        del unknown['lines']
        inactive_pair = dict(normal, lines=[[car] for car in range(1, 6)] + [[6, 7]], scratches=[7])
        for race in (unknown, inactive_pair, dict(normal, line_hypotheses=[dict(lines=normal['lines'], weight=1.0)])):
            with self.subTest(race=race), self.assertRaisesRegex(ValueError, 'GORICAL_LATE_LINE_FOLLOWING_REQUIRES_LINES'):
                predict(race, [], seed=441, config=self.config, weaken_late_line_following=True)

        variants = (
            dict(config=replace(self.config, tolerance=.1)), dict(config=SimulationConfig(trials=4097, max_trials=4097)),
            dict(config=replace(self.config, form_estimator='mean_reverting')), dict(final_pace_scale=.98),
            dict(config=replace(self.config, ability_trend=True)), dict(line_role_form={1: .05}),
            dict(programmed_distance=(1625, 4)), dict(profile_finish_evidence={}),
            dict(rider_final_speed_mps={1: .1}),
        )
        for options in variants:
            with self.subTest(options=options), self.assertRaisesRegex(
                    ValueError, 'GORICAL_LATE_LINE_FOLLOWING_REQUIRES_SINGLE_UNPERTURBED_BATCH'):
                predict(normal, [], seed=441, weaken_late_line_following=True, **(dict(config=self.config) | options))

    def test_recent_race_load_ablation_changes_reserve_for_admitted_activity(self):
        options = dict(seed=441, config=self.config, include_half_lap_times=True)
        target = card()
        history = [completed()]
        baseline = predict(target, history, **options)
        candidate = predict(target, history, **options, omit_recent_race_load=True)
        explicit_default = predict(target, history, **options, omit_recent_race_load=False)
        for forecast in (baseline, explicit_default):
            forecast['simulation'].pop('elapsed_seconds')
        self.assertEqual(baseline, explicit_default)
        self.assertEqual(candidate['model_version'], model.MODEL_VERSION + '-no-recent-race-load')
        self.assertEqual(candidate['model_version'], model.RECENT_RACE_LOAD_ABLATION_VERSION)
        self.assertEqual(candidate['config'], dict(baseline['config'], recent_race_load_scale=0.0))
        self.assertEqual(candidate['coverage'], dict(baseline['coverage'], riders_with_recent_race_load=7))
        for key in ('seed', 'input_sha256', 'training_sha256', 'rider_state'):
            self.assertEqual(candidate[key], baseline[key])
        current_start, candidate_start = (forecast['phases']['INITIAL'] for forecast in (baseline, candidate))
        self.assertEqual(candidate_start['order'], current_start['order'])
        for car, actual in candidate_start['simulated_means'].items():
            current = current_start['simulated_means'][car]
            self.assertEqual(actual['speed_mps'], current['speed_mps'])
            self.assertEqual(actual['progress_m'], current['progress_m'])
            self.assertGreater(actual['reserve'], current['reserve'])
            self.assertLessEqual(actual['reserve'] - current['reserve'],
                                 .035 * baseline['rider_state'][car]['recent_load'] + 1e-12)
        self.assertNotEqual(candidate['trifecta'], baseline['trifecta'])

    def test_recent_race_load_ablation_without_admitted_load_preserves_the_forecast(self):
        dated = completed(available_at='2026-10-08T01:10:00Z')
        options = dict(seed=441, config=self.config, include_half_lap_times=True)
        baseline = predict(card(), [dated], **options)
        candidate = predict(card(), [dated], **options, omit_recent_race_load=True)
        self.assertEqual(candidate['coverage'].pop('riders_with_recent_race_load'), 0)
        self.assertEqual(candidate['config'].pop('recent_race_load_scale'), 0.0)
        candidate['model_version'] = baseline['model_version']
        for forecast in (baseline, candidate):
            forecast['simulation'].pop('elapsed_seconds')
        self.assertEqual(candidate, baseline)

    def test_completed_activity_adds_only_the_existing_load_penalty(self):
        options = dict(seed=441, config=self.config, include_half_lap_times=True)
        baseline = predict(card(), [completed()], **options)
        candidate = predict(card(), [completed()], **options, completed_activity_days={1: (1, 3)})
        self.assertEqual(candidate['model_version'], model.COMPLETED_ACTIVITY_VERSION)
        self.assertEqual(candidate['training_sha256'], baseline['training_sha256'])
        self.assertNotEqual(candidate['input_sha256'], baseline['input_sha256'])
        self.assertEqual(candidate['coverage']['riders_with_recent_race_load'], 1)
        self.assertEqual(candidate['coverage']['additional_verified_completions'], 2)
        left, right = baseline['rider_state']['1'], candidate['rider_state']['1']
        self.assertGreater(right['recent_load'], left['recent_load'])
        self.assertEqual({name: score for name, score in right.items() if name != 'recent_load'},
                         {name: score for name, score in left.items() if name != 'recent_load'})
        self.assertEqual(candidate['rider_state']['2'], baseline['rider_state']['2'])
        for invalid in ({}, {10: (1,)}, {1: (0,)}, {1: (7,)}, {1: (True,)}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'GORICAL_COMPLETED_ACTIVITY_INPUT'):
                predict(card(), [], **options, completed_activity_days=invalid)
        with self.assertRaisesRegex(ValueError, 'GORICAL_RECENT_RACE_LOAD_REQUIRES_SINGLE_UNPERTURBED_BATCH'):
            predict(card(), [], **options, completed_activity_days={1: (1,)}, omit_recent_race_load=True)

    def test_recent_race_load_ablation_requires_a_single_unperturbed_batch(self):
        for invalid in (0, 1, None, 'true'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'GORICAL_RECENT_RACE_LOAD_FLAG'):
                predict(card(), [], seed=441, config=self.config, omit_recent_race_load=invalid)
        for variant in (
            dict(config=replace(self.config, tolerance=.1)), dict(config=replace(self.config, max_trials=200)),
            dict(config=SimulationConfig(trials=4097, max_trials=4097)),
            dict(config=replace(self.config, form_estimator='mean_reverting')),
            dict(config=replace(self.config, draft_strength=.1)), dict(config=replace(self.config, ability_trend=True)),
            dict(final_pace_scale=.98), dict(line_role_form={1: .05}), dict(profile_finish_evidence={}),
            dict(programmed_distance=(1625, 4)), dict(rider_final_speed_mps={1: .1}),
            dict(weaken_late_line_following=True),
        ):
            with self.subTest(variant=variant), self.assertRaisesRegex(
                    ValueError, 'GORICAL_RECENT_RACE_LOAD_REQUIRES_SINGLE_UNPERTURBED_BATCH'):
                predict(card(), [], seed=441, omit_recent_race_load=True, **(dict(config=self.config) | variant))

    def test_half_lap_telemetry_requires_an_explicit_valid_lap_length(self):
        race = card()
        del race['context']['lap_m']
        self.assertNotIn('half_lap_times', predict(race, [], seed=8, config=self.config))
        with self.assertRaisesRegex(ValueError, '^GORICAL_HALF_LAP_GEOMETRY_REQUIRED$'):
            predict(race, [], seed=8, config=self.config, include_half_lap_times=True)

    def test_trailing_rider_crosses_back_line_after_truncated_leader_step(self):
        recorded = np.full((1, 2), np.inf)
        model._record_first_crossing(
            recorded, line=600, distance=np.array([[580., 575.]]),
            advanced=np.array([[620., 615.]]), step_fraction=np.array([[.5]]),
            elapsed=np.array([[30.]]), dt=np.array([[4.]]),
        )
        np.testing.assert_array_equal(recorded, [[32., np.inf]])
        model._record_first_crossing(
            recorded, line=600, distance=np.array([[600., 595.]]),
            advanced=np.array([[625., 635.]]), step_fraction=np.array([[1.]]),
            elapsed=np.array([[32.]]), dt=np.array([[4.]]),
        )
        np.testing.assert_array_equal(recorded, [[32., 32.5]])

    def test_goal_records_each_rider_at_an_actual_integrated_crossing(self):
        race = card(9)
        race['context'].update(lap_m=500, temperature_c=38, wind_mps=8, rain_mm=6)
        result = self.run_race(race)
        for movement in result['phases']['GOAL']['simulated_means'].values():
            self.assertAlmostEqual(movement['progress_m'], 1_000)
        self.assertEqual(result['simulation']['integrated_goal_crossings'], self.config.trials * 9)

    def test_official_styles_change_interaction_from_unknown_style(self):
        plain = self.run_race()
        race = card()
        race['entrants'][0]['style'] = 'NIGE'
        result = self.run_race(race)
        self.assertNotEqual(plain['phases']['FINAL_BACK']['order'], result['phases']['FINAL_BACK']['order'])

    def test_boundary_time_and_target_labels_cannot_improve_a_forecast(self):
        baseline = self.run_race(history=[completed()])
        blocked = self.run_race(history=[
            completed(),
            completed('2026-10-08T01:00:00Z', 'at-cutoff'),
            completed('2026-10-10T02:00:00Z', 'future'),
            completed(race_id='test-race'),
        ])
        self.assertEqual(baseline['order'], blocked['order'])
        self.assertEqual(baseline['input_sha256'], blocked['input_sha256'])
        self.assertEqual(blocked['coverage']['training_races'], 1)
        self.assertEqual(blocked['coverage']['excluded_history']['unavailable'], 2)
        self.assertEqual(blocked['coverage']['excluded_history']['target_race'], 1)
        self.assertNotEqual(baseline['order'], self.run_race()['order'])

    def test_observations_use_their_own_availability_and_retained_quality(self):
        history = completed()
        original = self.run_race(history=[history])
        history['phase_observations'] = {
            'INITIAL': {
                'source': 'reviewed_video', 'leader': 7, 'confidence': 0.8,
                'available_at': '2026-10-08T01:01:00Z',
            },
        }
        late = self.run_race(history=[history])
        self.assertEqual(late['training_sha256'], original['training_sha256'])
        history['phase_observations']['INITIAL']['available_at'] = '2026-10-07T02:15:00Z'
        eligible = self.run_race(history=[history])
        self.assertNotEqual(eligible['training_sha256'], original['training_sha256'])
        self.assertGreater(eligible['rider_state']['7']['early_tendency'], 0)
        self.assertEqual(eligible['coverage']['training_phase_races']['INITIAL'], 1)

    def test_calibrated_video_motion_is_an_uncertain_observation(self):
        history = completed()
        history['phase_observations'] = {
            'FINAL_HOME': {
                'source': 'reviewed_video', 'confidence': 0.9,
                'available_at': '2026-10-07T04:00:00Z',
                'measurements': {'7': {
                    'speed_mps': {'value': 18.5, 'error': 0.2},
                    'acceleration_mps2': {'value': 0.8},
                }},
            },
        }
        scored = self.run_race(history=[history])
        state = scored['rider_state']['7']
        self.assertEqual(state['motion_support']['speed_mps']['observations'], 1)
        self.assertEqual(state['motion_support']['acceleration_mps2']['observations'], 0)
        strict = self.run_race(history=[completed()])
        self.assertNotEqual(scored['training_sha256'], strict['training_sha256'])
        self.assertNotEqual(scored['phases']['FINAL_HOME']['simulated_means']['7']['speed_mps'],
                            strict['phases']['FINAL_HOME']['simulated_means']['7']['speed_mps'])

    def test_historical_back_leader_never_upgrades_secondary_evidence(self):
        secondary = completed()
        secondary['back_leader_source'] = 'secondary_archive'
        first = self.run_race(history=[secondary])
        self.assertEqual(first['coverage']['training_back_leader_races_by_source'], {'secondary_archive': 1})
        secondary['back_leader_source'] = 'unconfirmed'
        second = self.run_race(history=[secondary])
        self.assertEqual(second['coverage']['training_back_leader_races'], 0)
        self.assertEqual(second['coverage']['training_races'], 1)

    def trend_history(self):
        target = datetime.fromisoformat(card()['cutoff_at'])
        rows = []
        # The direction is intentionally opposite for the two tracked riders.
        for index, (age, rank1) in enumerate(((29, 6), (20, 5), (10, 3), (1, 2))):
            at = target - timedelta(days=age)
            finish = [2, 3, 4, 5, 6]
            finish.insert(7 - rank1, 7)
            finish.insert(rank1 - 1, 1)
            row = completed(available_at=(at + timedelta(minutes=5)).isoformat(), race_id=f'trend-{index}')
            rows.append(dict(row, race_at=at.isoformat(), finish=finish))
        return rows

    def test_damped_ability_trend_moves_only_long_baseline_and_preserves_default_wire(self):
        rows = self.trend_history()
        config = replace(self.config, ability_trend=True)
        baseline = predict(card(), rows, seed=441, config=self.config)
        neutral = predict(card(), rows, seed=441, config=replace(self.config, ability_trend=False))
        candidate = predict(card(), rows, seed=441, config=config)
        for report in (baseline, neutral):
            del report['simulation']['elapsed_seconds']
        self.assertEqual(model._sha(baseline), model._sha(neutral))
        self.assertNotIn('ability_trend', baseline['config'])
        self.assertEqual(candidate['config'], dict(baseline['config'], ability_trend=True))
        self.assertEqual(candidate['training_sha256'], baseline['training_sha256'])
        self.assertEqual(candidate['input_sha256'], baseline['input_sha256'])
        self.assertEqual(candidate['coverage']['ability_trend_eligible_rider_starts'], 7)
        positive = candidate['rider_state']['1']['ability_trend_adjustment']
        negative = candidate['rider_state']['7']['ability_trend_adjustment']
        self.assertGreater(positive, 0)
        self.assertLess(negative, 0)
        self.assertNotEqual(candidate['order'], baseline['order'])
        for car, values in candidate['rider_state'].items():
            expected = dict(baseline['rider_state'][car])
            adjustment = values['ability_trend_adjustment']
            self.assertLessEqual(abs(adjustment), .15)
            expected.update(baseline=expected['baseline'] + adjustment, ability_trend_adjustment=adjustment)
            self.assertEqual(values, expected)
        with self.assertRaisesRegex(ValueError, 'ability trend'):
            replace(self.config, ability_trend=1)

    def test_ability_trend_requires_independent_jst_dates_and_ignores_unadmitted_starts(self):
        low, *_ = self.trend_history()
        prior_dates = self.trend_history()[1:]
        duplicate = dict(prior_dates[0], race_id='same-day-at-other-hour',
                         race_at='2026-09-18T03:00:00Z', available_at='2026-09-18T04:00:00Z')
        no_date = dict(low, race_id='known-result-without-activity-day', race_at=None)
        late = dict(low, available_at=card()['cutoff_at'])
        config = replace(self.config, ability_trend=True)
        report = predict(card(), [*prior_dates, duplicate, no_date, late], seed=441, config=config)
        self.assertIsNone(report['rider_state']['1']['ability_trend_adjustment'])
        self.assertEqual(report['coverage']['ability_trend_eligible_rider_starts'], 0)
        self.assertEqual(report['coverage']['ability_trend_adjusted_rider_starts'], 0)
        self.assertEqual(report['coverage']['training_races'], 5)

        with_support = predict(card(), [*prior_dates, low], seed=441, config=config)
        with_duplicate = predict(card(), [*prior_dates, low, duplicate], seed=441, config=config)
        for car in ('1', '7'):
            self.assertEqual(with_support['rider_state'][car]['ability_trend_adjustment'],
                             with_duplicate['rider_state'][car]['ability_trend_adjustment'])

    def test_ability_trend_ridge_projection_matches_dated_linear_case_and_clamps(self):
        dates = (1, 29, 57, 85)
        # Exactly 0.2 linear units per four weeks; two starts on one day
        # contribute as a single average regardless of order.
        scores = {age: [.2 * (-age / 28) + noise for noise in (-.1, .1)] for age in dates}
        xs = [-age / 28 for age in dates]
        weights = [2 ** (-age / self.config.baseline_days) for age in dates]
        center = sum(x * w for x, w in zip(xs, weights)) / sum(weights)
        variance = sum(w * (x - center) ** 2 for x, w in zip(xs, weights))
        expected = .2 * variance / (variance + self.config.shrinkage) * min(1, -center)
        self.assertAlmostEqual(model._damped_ability_adjustment(scores, self.config), expected, places=14)
        steep = {1: [1], 10: [1], 20: [-1], 29: [-1]}
        self.assertEqual(model._damped_ability_adjustment(steep, replace(self.config, shrinkage=.1)), .15)
        self.assertEqual(model._damped_ability_adjustment({age: [.4] for age in dates}, self.config), 0)
        self.assertIsNone(model._damped_ability_adjustment({1: [1], 2: [1], 3: [1], 28: [1]},
                                                           self.config))

    def test_mean_reverting_form_updates_dated_state_against_the_same_baseline(self):
        config = replace(self.config, form_estimator='mean_reverting')
        older = dict(completed(race_id='older'), race_at='2026-09-28T01:00:00Z')
        recent = dict(completed(race_id='recent'), race_at='2026-10-07T01:00:00Z')
        recent['available_at'] = '2026-10-07T01:30:00Z'
        # Release order is the reverse of race order.
        older['finish'] = list(reversed(recent['finish']))
        rows = [recent, older]
        reference = self.run_race(history=rows)
        forecast = predict(card(), rows, seed=441, config=config)
        reverse = predict(card(), reversed(rows), seed=441, config=config)
        self.assertEqual(forecast['rider_state'], reverse['rider_state'])
        self.assertEqual(forecast['order'], reverse['order'])
        self.assertEqual(forecast['training_sha256'], reference['training_sha256'])
        self.assertEqual(forecast['seed'], reference['seed'])
        self.assertEqual(forecast['config'], dict(reference['config'], form_estimator='mean_reverting'))
        for car, baseline in reference['rider_state'].items():
            candidate = forecast['rider_state'][car]
            self.assertEqual({key: value for key, value in candidate.items() if key != 'form'},
                             {key: value for key, value in baseline.items() if key != 'form'})
        car_seven = forecast['rider_state']['7']
        self.assertGreater(car_seven['form'], 0)
        self.assertNotEqual(car_seven['form'], reference['rider_state']['7']['form'])
        self.assertNotEqual(forecast['order'], reference['order'])

    def test_mean_reverting_form_uses_dated_strict_pre_cutoff_evidence_only(self):
        config = replace(self.config, form_estimator='mean_reverting')
        time = '2026-10-07T01:00:00Z'
        dated = dict(completed(), race_at=time)
        pending = dict(completed('2026-10-08T01:00:00Z', 'pending'), race_at=time)
        missing = dict(completed(None, 'missing'), race_at=time)
        undated = completed(race_id='undated')
        del undated['race_at']
        known = predict(card(), [dated], seed=441, config=config)
        expected = (1 - known['rider_state']['7']['baseline']) / (1 + config.shrinkage) * 2 ** (-1 / config.recency_days)
        self.assertAlmostEqual(known['rider_state']['7']['form'], expected)
        blocked = predict(card(), [missing, pending, dated], seed=441, config=config)
        self.assertEqual(blocked['rider_state'], known['rider_state'])
        self.assertEqual(blocked['order'], known['order'])
        self.assertEqual(blocked['coverage']['excluded_history']['unavailable'], 2)
        unknown = predict(card(), [undated], seed=441, config=config)
        self.assertGreater(unknown['rider_state']['7']['baseline'], 0)
        self.assertEqual(unknown['rider_state']['7']['form'], 0)

    def test_mean_reverting_form_shrinks_through_inactivity(self):
        config = replace(self.config, form_estimator='mean_reverting')
        row = dict(completed(), race_at='2026-10-07T01:00:00Z')
        soon = predict(card(), [row], seed=441, config=config)
        later_card = dict(card(), cutoff_at='2026-11-19T01:00:00Z')
        later = predict(later_card, [row], seed=441, config=config)
        first, after = (outcome['rider_state']['7'] for outcome in (soon, later))
        self.assertGreater(after['form'], 0)
        self.assertAlmostEqual(after['form'] / (1 - after['baseline']),
                               first['form'] / (1 - first['baseline']) / 4)
        with self.assertRaises(ValueError):
            replace(self.config, form_estimator='arbitrary')

    def test_information_clock_precedes_cutoff(self):
        race = card()
        race['inputs_as_of'] = '2026-10-07T02:00:00Z'
        result = self.run_race(race, history=[completed()])
        self.assertEqual(result['coverage']['training_races'], 0)
        self.assertEqual(result['coverage']['excluded_history']['unavailable'], 1)

    def test_scratches_are_explicit_and_market_values_cannot_affect_output(self):
        race = card()
        race['scratches'] = [2]
        baseline = self.run_race(race)
        race['odds'] = {'1-3-4': 90.1}
        race['entrants'][0]['odds'] = 9
        self.assertEqual(self.run_race(race)['order'], baseline['order'])
        self.assertEqual(self.run_race(race)['input_sha256'], baseline['input_sha256'])
        self.assertEqual(baseline['scratch_cars'], [2])
        self.assertEqual(len(baseline['trifecta']), 120)
        self.assertNotIn('2', baseline['marginals'])

    def test_incomplete_and_duplicate_results_cannot_train(self):
        bad = completed(race_id='incomplete')
        bad['finish'][-1] = bad['finish'][0]
        rows = [completed(), completed(), bad]
        result = self.run_race(history=rows)
        self.assertEqual(result['coverage']['training_races'], 1)
        self.assertEqual(result['coverage']['excluded_history']['invalid_result'], 1)
        self.assertEqual(result['coverage']['excluded_history']['duplicate'], 1)

    def test_latest_non_strict_revision_withholds_an_earlier_result(self):
        old = completed()
        correction = completed('2026-10-07T09:00:00Z')
        correction['finish'][-1] = correction['finish'][0]
        for history in ([old, correction], [correction, old]):
            result = self.run_race(history=history)
            self.assertEqual(result['coverage']['training_races'], 0)
            self.assertEqual(result['coverage']['excluded_history']['invalid_result'], 1)

    def test_calendar_activity_does_not_invent_a_race_timestamp(self):
        observed = completed()
        del observed['race_at']
        observed['activity_day'] = '2026-10-07'
        observed['phase_observations'] = {'INITIAL': {
            'leader': 7, 'source': 'reviewed_video', 'confidence': 1,
            'available_at': '2026-10-06T01:00:00Z'}}
        result = self.run_race(history=[observed])
        self.assertEqual(result['rider_state']['7']['last_race_days'], 1)
        self.assertEqual(result['coverage']['training_races_with_calendar_activity'], 1)
        self.assertEqual(result['coverage']['training_phase_races']['INITIAL'], 0)

    def test_adaptive_budget_reports_joint_precision_and_can_stop_early(self):
        config = SimulationConfig(trials=64, max_trials=512, tolerance=0.20)
        report = predict(card(), [], seed=611, config=config)['simulation']
        self.assertLess(report['trials'], config.max_trials)
        self.assertTrue(report['precision_target_met'])
        self.assertLessEqual(report['observed_max_95pct_monte_carlo_half_width'], config.tolerance)
        strict = predict(card(), [], seed=611,
                         config=SimulationConfig(trials=64, max_trials=128, tolerance=.0001))['simulation']
        self.assertEqual(strict['trials'], 128)
        self.assertFalse(strict['precision_target_met'])
        self.assertIsNotNone(strict['convergence'][-1]['trifecta_max_delta'])

    def test_research_line_role_form_changes_only_the_requested_rider_state(self):
        race = card()
        history = [completed()]
        baseline = predict(race, history, seed=441, config=self.config)
        absent = predict(race, history, seed=441, config=self.config, line_role_form=None)
        for result in (baseline, absent):
            result['simulation'].pop('elapsed_seconds')
        self.assertEqual(absent, baseline)
        self.assertNotIn('line_role_form', baseline['config'])

        candidate = predict(race, history, seed=441, config=self.config, line_role_form={7: .25, 2: -.25})
        ordered = predict(race, history, seed=441, config=self.config, line_role_form={2: -.25, 7: .25})
        self.assertEqual(list(candidate['config']['line_role_form'].items()), [('2', -.25), ('7', .25)])
        self.assertEqual(candidate['input_sha256'], ordered['input_sha256'])
        self.assertNotEqual(candidate['input_sha256'], baseline['input_sha256'])
        self.assertEqual(candidate['training_sha256'], baseline['training_sha256'])
        self.assertEqual(candidate['seed'], baseline['seed'])
        self.assertEqual(candidate['simulation']['trials'], baseline['simulation']['trials'])
        self.assertEqual(candidate['order'], ordered['order'])
        self.assertNotEqual(candidate['order'], baseline['order'])
        self.assertEqual(candidate['phases']['INITIAL']['order'], baseline['phases']['INITIAL']['order'])
        for car, state in baseline['rider_state'].items():
            expected = dict(state)
            if car in ('2', '7'):
                expected['form'] += candidate['config']['line_role_form'][car]
            self.assertEqual(candidate['rider_state'][car], expected)

    def test_research_line_role_form_withholds_invalid_cars_values_and_lineups(self):
        race = card()
        scratched = dict(race, scratches=[7])
        hypothesis = dict(race, line_hypotheses=[{'lines': race['lines'], 'weight': 1.0}])
        for target, corrections in (
            (race, [(1, .1)]), (race, {'1': .1}), (race, {True: .1}), (race, {1.0: .1}),
            (race, {8: .1}), (race, {1: -.251}), (race, {1: .251}), (race, {1: float('inf')}),
            (race, {1: float('nan')}), (race, {1: True}), (race, {1: '0.1'}),
            (scratched, {7: .1}), (hypothesis, {1: .1}), (dict(race, lines=[]), {}),
        ):
            with self.subTest(corrections=corrections), self.assertRaisesRegex(ValueError, 'GORICAL_LINE_ROLE'):
                predict(target, [], seed=9, config=self.config, line_role_form=corrections)

    def test_ambiguity_is_sampled_and_adaptivity_stays_within_limits(self):
        race = card()
        race['line_hypotheses'] = [
            {'lines': race['lines'], 'weight': 1},
            {'lines': [[4, 1], [3, 2], [5, 7, 6]], 'weight': 1},
        ]
        config = SimulationConfig(trials=64, max_trials=256, tolerance=0.07)
        result = predict(race, [], seed=9, config=config)
        counts = result['simulation']['line_hypothesis_trials']
        self.assertEqual(len(counts), 2)
        self.assertTrue(all(count > 0 for count in counts))
        self.assertEqual(sum(counts), result['simulation']['trials'])
        self.assertLessEqual(sum(counts), 256)
        self.assertGreater(sum(counts), 64)


if __name__ == '__main__':
    unittest.main()
