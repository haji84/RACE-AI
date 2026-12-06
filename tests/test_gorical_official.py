from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
from itertools import permutations
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from race_ai.gorical import official

from race_ai.gorical.official import official_history_record, official_race


class GoricalOfficialTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(
            race_id='202612012801', cutoff_at='2026-12-01T00:48:00+00:00', venue_code='28',
            day='2026-12-01', source_available_at_verified=True, pre_cutoff_authenticated=True,
            source_admission_status='ADMITTED', source_verified_at='2026-12-01T00:25:00+00:00',
            race_type='予選', meeting_grade='G3', lines_known=True, line_groups=[[1, 2], [3]],
            riders=[dict(car=c, official_registration_id=f'01200{c}',
                         competition_points=80+c, style='OI', age=30) for c in (1, 2, 3)],
            result_admission_status='ADMITTED', official_result_authenticated=True,
            result_at='2026-12-01T01:45:00+00:00', official_back_leader_car=2,
            result_rows=[dict(car=c, rank=c, status='FINISHED') for c in (1, 2, 3)],
        )

    def test_card_uses_registered_ids_without_target_result(self):
        card = official_race(self.row, '2026-12-01T00:30:00+00:00')
        self.assertEqual(card['entrants'][0]['rider_id'], 'official:012001')
        self.assertEqual(card['lines'], [[1, 2], [3]])
        self.assertNotIn('finish', card)
        self.assertNotIn('result', repr(card))

    def test_source_must_be_available_and_prediction_must_meet_deadline(self):
        for when in ('2026-12-01T00:20:00+00:00', '2026-12-01T00:34:00+00:00'):
            with self.subTest(when=when), self.assertRaises(ValueError):
                official_race(self.row, when)
        with self.assertRaises(ValueError):
            official_race(dict(self.row, pre_cutoff_authenticated=False), '2026-12-01T00:30:00+00:00')

    def test_rejects_unverified_or_future_results_and_preserves_strict_finish(self):
        after = '2026-12-02T00:00:00+00:00'
        projected = official_history_record(self.row, after)
        self.assertEqual(projected['finish'], [1, 2, 3])
        self.assertEqual(projected['back_leader_source'], 'official')
        self.assertIsNone(official_history_record(self.row, self.row['result_at']))
        self.assertIsNone(official_history_record(dict(self.row, official_result_authenticated=False), after))
        self.row['result_rows'][1]['rank'] = 1
        self.assertIsNone(official_history_record(self.row, after))

    def test_chiba_venue_label_cannot_admit_post_legacy_forecast_or_history(self):
        from research.chatgpt_dt_r1.venues import VenueStore

        for day in ('2018-01-01', '2025-07-13'):
            row = dict(self.row, day=day, venue_code='32', race_id=day.replace('-', '') + '3201',
                       cutoff_at=f'{day}T00:48:00+00:00', source_verified_at=f'{day}T00:25:00+00:00',
                       result_at=f'{day}T01:45:00+00:00')
            with self.subTest(day=day):
                with self.assertRaisesRegex(ValueError, 'GORICAL_CHIBA_STANDARD_VENUE_ERA_UNSUPPORTED'):
                    official_race(row, f'{day}T00:30:00+00:00', venues=VenueStore.load())
                self.assertIsNone(official.official_model_history_record(row, f'{day}T02:00:00+00:00'))

    def test_dated_legacy_chiba_shape_remains_eligible_without_a_default_lap(self):
        from research.chatgpt_dt_r1.venues import VenueStore

        day = '2017-12-17'
        row = dict(self.row, day=day, venue_code='32', race_id='201712173201',
                   cutoff_at=f'{day}T00:48:00+00:00', source_verified_at=f'{day}T00:25:00+00:00',
                   result_at=f'{day}T01:45:00+00:00')
        at = f'{day}T00:30:00+00:00'
        dated = VenueStore.from_records([dict(
            venue_code='32', name='historical fixture', source_url='https://example.com/chiba',
            source_sha256='1' * 64, retrieved_at='2017-10-01T00:00:00+00:00',
            effective_from='2017-10-01', effective_to='2018-01-01', geometry_scope='dated', circumference_m=500)])
        self.assertEqual(official_race(row, at, venues=dated)['context']['lap_m'], 500)
        self.assertIsNotNone(official.official_model_history_record(row, f'{day}T02:00:00+00:00'))
        with self.assertRaisesRegex(ValueError, 'GORICAL_CHIBA_LEGACY_GEOMETRY_REQUIRED'):
            official_race(row, at, venues=VenueStore.load())

    def test_six_entries_do_not_identify_a_standard_race_as_pist6(self):
        riders = [dict(self.row['riders'][0], car=car, official_registration_id=f'01200{car}')
                  for car in range(1, 7)]
        row = dict(self.row, riders=riders, lines_known=False,
                   result_rows=[dict(car=car, rank=car, status='FINISHED') for car in range(1, 7)])
        self.assertEqual(len(official_race(row, '2026-12-01T00:30:00+00:00')['entrants']), 6)
        self.assertIsNotNone(official.official_model_history_record(row, '2026-12-01T02:00:00+00:00'))


class GoricalOfficialTimeBandTests(unittest.TestCase):
    def setUp(self):
        GoricalOfficialTests.setUp(self)
        self.as_of = '2026-12-01T00:33:00+00:00'
        self.history_row = dict(
            self.row, race_id='202611302801', day='2026-11-30',
            cutoff_at='2026-11-30T00:48:00+00:00', result_at='2026-11-30T09:45:00+00:00',
            source_verified_at='2026-11-30T00:25:00+00:00',
        )
        self.row['published_cutoff_at'] = self.row['cutoff_at']
        self.meta = dict(race_id=self.row['race_id'], cutoff_at=self.row['cutoff_at'])
        self.inputs = official.OfficialInputs(
            official_race(self.row, self.as_of),
            [official_history_record(self.history_row, self.as_of)],
            dict(target=self.row, history_args=dict(history_records=[self.history_row])),
        )

    def test_uses_jst_cutoff_hours_and_strict_source_day(self):
        for cutoff, expected in (
            ('2026-11-30T20:59:59Z', 'late'),
            ('2026-11-30T21:00:00Z', 'morning'),
            ('2026-12-01T02:59:59Z', 'morning'),
            ('2026-12-01T03:00:00Z', 'afternoon'),
            ('2026-12-01T08:59:59Z', 'afternoon'),
            ('2026-12-01T09:00:00Z', 'evening'),
            ('2026-12-01T11:59:59Z', 'evening'),
            ('2026-12-01T12:00:00Z', 'late'),
        ):
            with self.subTest(cutoff=cutoff):
                self.assertEqual(official._cutoff_band('2026-12-01', cutoff), expected)
        with self.assertRaises(ValueError):
            official._cutoff_band('2026-12-01', '2026-12-02T00:00:00Z')
        with self.assertRaises(ValueError):
            official._cutoff_band('2026-12-01', '2026-12-01T09:00:00')

    def _run(self, *, compare=True, inputs=None, result=True, verify_half_lap=False, corrected=False,
             profile_uses=1, venue_store=None, zero_true=False, ablation_fixture=False,
             late_line_prefix_changed=False, recent_load_starts=2, recent_load_input_changed=False,
             recent_load_timing_held=False, acceleration_steps=(100, 130), use_real_acceleration=False,
             completed_activity_fixture=None, matchup_evidence=None, matchup_day='2026-12-02',
             matchup_source_error=None, **options):
        from race_ai import keirin_official_nationwide_records as records
        from race_ai import keirin_github_evidence_client as gh
        from research.chatgpt_dt_r1 import official_history, venues
        from race_ai.gorical import completed_activity, matchup_trial

        acceleration_study = options.get('compare_acceleration_crossings')
        completed_activity_study = options.get('include_completed_activity')
        matchup_study = options.get('compare_matchup')
        common_opponents = options.get('matchup_common_opponents')
        screened = matchup_study and (common_opponents or matchup_day == '2026-11-28')
        fixed_study = acceleration_study or completed_activity_study or matchup_study
        study_pin = 'dc9dd255ff5d2f595977f4b242ce97768ab5538a'
        store = SimpleNamespace(head=study_pin if fixed_study else 'a' * 40, index={
            'originals': {self.row['race_id']: self.meta}, 'results': {self.row['race_id']: [object()]},
        })
        reader = Mock()
        timed_reader = Mock()
        config, observed = SimpleNamespace(trials=1000, max_trials=1000, tolerance=None), []
        if options.get('compare_late_line_following') or options.get('compare_recent_race_load') or acceleration_study or matchup_study:
            from race_ai.gorical.model import SimulationConfig

            config = SimulationConfig()
        result_opened = False

        def predict(card, history, *, seed, config, include_half_lap_times=False, line_role_form=None,
                    profile_finish_evidence=None, programmed_distance=None, rider_final_speed_mps=None,
                    weaken_late_line_following=False, omit_recent_race_load=False, acceleration_aware_crossings=False,
                    completed_activity_days=None, _matchup_evidence=None):
            self.assertFalse(result_opened)
            observed.append((deepcopy(card), deepcopy(history), seed, config))
            if use_real_acceleration:
                from race_ai.gorical.model import predict as simulate

                return simulate(card, history, seed=seed, config=config, include_half_lap_times=include_half_lap_times,
                                acceleration_aware_crossings=acceleration_aware_crossings)
            candidate = (any(key in card['context'] for key in ('time_band', 'meeting_day'))
                         or any('lap_m' in row['context'] for row in history)
                         or line_role_form is not None or profile_finish_evidence is not None
                         or programmed_distance is not None or rider_final_speed_mps is not None
                         or weaken_late_line_following or omit_recent_race_load or acceleration_aware_crossings
                         or completed_activity_days is not None or _matchup_evidence is not None
                         or (ablation_fixture and 'lines' not in card))
            main = 0.0 if zero_true else 0.4 if candidate else 0.2
            orders = tuple(permutations((1, 2, 3)))
            trifecta = {'-'.join(map(str, order)): main if order == orders[0] else (1 - main) / 5
                        for order in orders}
            prediction = {'model_version': 'fixture-version', 'trifecta': trifecta,
                    'exacta': {ticket[:3]: mass for ticket, mass in trifecta.items()},
                    'phases': {'GOAL': {'leader': {'1': 0.4, '2': 0.35, '3': 0.25}},
                               'FINAL_BACK': {'leader': {'1': 0.2, '2': 0.5, '3': 0.3}}}}
            if programmed_distance is not None:
                self.assertEqual(programmed_distance, (2025, 5))
                prediction['model_version'] = 'gorical-programmed-motion-v1'
            if matchup_study:
                prediction.update(seed=seed, training_sha256='a' * 64, input_sha256='b' * 64)
                if _matchup_evidence is not None:
                    version = matchup_trial.COMMON_OPPONENT_VERSION if common_opponents else matchup_trial.MATCHUP_VERSION
                    prediction.update(schema=matchup_trial.MATCHUP_SCHEMA, model_version=version,
                                      input_sha256='c' * 64, config={'matchup_evidence_sha256': 'f' * 64},
                                      coverage={'matchup_supported_pairs': 1, 'matchup_supported_pair_days': 2},
                                      )
                    if common_opponents:
                        prediction['coverage']['matchup_common_opponent_links'] = 1
            if options.get('compare_rider_pace'):
                from race_ai.gorical.model import RIDER_PACE_VERSION

                prediction.update(seed=seed, training_sha256='a' * 64, input_sha256='b' * 64)
                prediction['phases'].update({name: {} for name in ('INITIAL', 'BELL', 'FINAL_HOME')})
                if rider_final_speed_mps is not None:
                    self.assertEqual(rider_final_speed_mps, {1: .25})
                    prediction['model_version'] = RIDER_PACE_VERSION
                    prediction['input_sha256'] = 'e' * 64
                    prediction['config'] = {'rider_final_speed_mps_sha256': official.digest({'1': .25})}
            if options.get('compare_late_line_following'):
                from race_ai.gorical.model import LATE_LINE_FOLLOWING_VERSION

                prediction.update(seed=seed, input_sha256='b' * 64, training_sha256='a' * 64)
                prediction['phases'].update({name: {} for name in ('INITIAL', 'BELL', 'FINAL_HOME', 'FOURTH_CORNER')})
                if weaken_late_line_following:
                    prediction['model_version'] = LATE_LINE_FOLLOWING_VERSION
                    prediction['phases']['FOURTH_CORNER']['changed'] = True
                    if late_line_prefix_changed:
                        prediction['phases']['FINAL_HOME']['changed'] = True
            if options.get('compare_recent_race_load'):
                from race_ai.gorical.model import COMPLETED_ACTIVITY_VERSION, RECENT_RACE_LOAD_ABLATION_VERSION

                prediction.update(seed=seed, input_sha256='b' * 64, training_sha256='a' * 64)
                if omit_recent_race_load:
                    if recent_load_timing_held and include_half_lap_times:
                        raise ValueError('GORICAL_HALF_LAP_CROSSING_UNAVAILABLE')
                    prediction['model_version'] = RECENT_RACE_LOAD_ABLATION_VERSION
                    prediction['coverage'] = dict(riders_with_recent_race_load=recent_load_starts)
                    if recent_load_input_changed:
                        prediction['input_sha256'] = 'c' * 64
                if completed_activity_days is not None:
                    self.assertFalse(omit_recent_race_load)
                    self.assertEqual(completed_activity_days, completed_activity_fixture)
                    if recent_load_timing_held and include_half_lap_times:
                        raise ValueError('GORICAL_HALF_LAP_CROSSING_UNAVAILABLE')
                    prediction.update(model_version=COMPLETED_ACTIVITY_VERSION, input_sha256='c' * 64,
                                      coverage=dict(riders_with_recent_race_load=len(completed_activity_days),
                                                    additional_verified_completions=sum(map(len, completed_activity_days.values()))))
            if acceleration_study:
                prediction.update(seed=seed, input_sha256='b' * 64, training_sha256='a' * 64)
                if acceleration_aware_crossings:
                    prediction['model_version'] = 'gorical-motion-v3-acceleration-crossings'
                    prediction['coverage'] = dict(acceleration_aware_rider_steps=acceleration_steps[0],
                                                  acceleration_eligible_rider_steps=acceleration_steps[1])
            if zero_true:
                prediction['simulation'] = {'trials': 1000}
                prediction['phases']['GOAL']['leader'] = {'1': .2, '2': .4, '3': .4}
            if profile_finish_evidence is not None:
                prediction['coverage'] = dict(profile_finish_exposures=profile_uses,
                                              profile_finish_riders=int(profile_uses > 0))
            if include_half_lap_times:
                self.assertEqual(card['context']['lap_m'], 400)
                forecast = dict(mean_seconds=12, p10_seconds=11, p90_seconds=13)
                if programmed_distance is not None or rider_final_speed_mps is not None:
                    forecast = dict(mean_seconds=14.5, p10_seconds=13, p90_seconds=15)
                if weaken_late_line_following or omit_recent_race_load or acceleration_aware_crossings:
                    forecast = dict(mean_seconds=13, p10_seconds=12, p90_seconds=14)
                prediction['half_lap_times'] = {str(car): forecast for car in (1, 2, 3)}
            return prediction

        baseline_row = dict(self.row, result_revision_evidence_sha256='b' * 64)

        def official_result(*_):
            nonlocal result_opened
            self.assertTrue(observed)
            result_opened = True
            return baseline_row if result else None

        def admit_timing(_):
            self.assertEqual(bool(observed), not options.get('compare_rider_pace'))
            return timed_reader

        def official_timing(*args):
            self.assertTrue(result_opened)
            self.assertEqual(args, reader._latest.call_args.args)
            return dict(
                baseline_row, result_revision_evidence_sha256=('d' if corrected else 'b') * 64,
                result_rows=[dict(row, half_lap_seconds=seconds)
                             for row, seconds in zip(self.row['result_rows'], (11, 14, None), strict=True)],
            )

        reader._latest.side_effect = official_result
        reader.with_half_lap.side_effect = admit_timing
        timed_reader._latest.side_effect = official_timing
        with (
            patch.object(records, 'RecordStore', return_value=store),
            patch.object(records, 'prefetch_original_sources'),
            patch.object(gh, 'GitHubEvidenceClient'),
            patch.object(official_history, 'OfficialHistory', return_value=reader),
            patch.object(venues.VenueStore, 'load', return_value=venue_store),
            patch.object(official, '_source_bundle', return_value=self.inputs if inputs is None else inputs,
                         side_effect=matchup_source_error) as source,
            patch.object(official, '_scores', wraps=official._scores) as scores,
            patch.object(completed_activity, 'completed_activity_days', return_value=completed_activity_fixture),
            patch.object(matchup_trial, '_evidence', return_value=matchup_evidence),
        ):
            output = official.run_official_replay(
                repo='.', day=matchup_day if matchup_study else '2026-12-01',
                index_commit=store.head, private_pem=b'fixture',
                count=96 if fixed_study else 1, predict=predict, config=config, compare_cutoff_time_band=compare,
                verify_half_lap_time=verify_half_lap, **options,
            )
        self.assertEqual(source.call_count, 1)
        if 14 in (options.get('round_history_lookback_days'), options.get('matchup_history_lookback_days')):
            self.assertEqual(source.call_args.kwargs['history_lookback_days'], 14)
        else:
            self.assertNotIn('history_lookback_days', source.call_args.kwargs)
        if not (verify_half_lap or options.get('compare_programmed_motion') or options.get('compare_rider_pace')
                or options.get('compare_late_line_following') or options.get('compare_recent_race_load')
                or acceleration_study):
            reader.with_half_lap.assert_not_called()
        self.assertEqual(reader._latest.call_count, 0 if screened and not observed else 1)
        return output, observed, [call.args[1:] for call in scores.call_args_list], config

    def geometry_fixture(self, *, retrieved='2026-11-30T00:33:00+00:00', complete=True):
        from research.chatgpt_dt_r1.venues import VenueStore

        records = [
            dict(venue_code='19', name='historical fixture', source_url='https://example.com/19',
                 source_sha256='a' * 64, retrieved_at=retrieved, circumference_m=333.3,
                 straight_m=30, cant_deg=30 if complete else None),
            dict(venue_code='19', name='later equivalent identity', source_url='https://example.com/19',
                 source_sha256='b' * 64, retrieved_at='2026-11-30T00:33:01+00:00',
                 circumference_m=400, straight_m=60, cant_deg=25),
            dict(venue_code='28', name='target fixture', source_url='https://example.com/28',
                 source_sha256='c' * 64, retrieved_at='2026-11-30T12:00:00+00:00',
                 circumference_m=400, straight_m=50, cant_deg=25),
        ]
        venues = VenueStore.from_records(records)
        prior = dict(self.history_row, race_id='202611301901', venue_code='19',
                     source_original_evidence_sha256='d' * 64, result_revision_evidence_sha256='e' * 64,
                     result_source_sha256='f' * 64)
        card = official_race(self.row, self.as_of, venues=venues)
        inputs = official.OfficialInputs(card, [official_history_record(prior, self.as_of)],
            dict(target=self.row, history_args=dict(history_records=[prior])))
        return venues, inputs, prior

    def test_rider_pace_scores_both_arms_on_the_same_official_timing_revision(self):
        from race_ai.gorical import rider_pace
        from race_ai.gorical.model import RIDER_PACE_VERSION

        _, inputs, _ = self.geometry_fixture()
        for corrected in (False, True):
            with self.subTest(corrected=corrected), patch.object(
                rider_pace, 'update_rider_pace',
                return_value=SimpleNamespace(state=SimpleNamespace(state_sha256='c' * 64, observations=(None,)),
                    rider_final_speed_mps={1: .25}, coverage={'adjusted_rider_starts': 1},
                    training_sha256='a' * 64, input_sha256='d' * 64),
            ) as learn:
                report, observed, scores, _ = self._run(
                    compare=False, inputs=inputs, corrected=corrected, compare_rider_pace=True,
                )
            learn.assert_called_once()
            self.assertEqual(observed, [observed[0], observed[0]])
            self.assertEqual(len(scores), 2)
            comparison = report['rider_pace_comparison']
            self.assertEqual(comparison['model_version'], RIDER_PACE_VERSION)
            self.assertEqual(comparison['coverage']['through_final_back_invariance_verified'], 1)
            self.assertEqual(comparison['coverage']['rider_state_predictions_verified'], 1)
            self.assertEqual(comparison['state_use_bindings'][0]['state_sha256'], 'c' * 64)
            self.assertEqual(comparison['state_use_bindings'][0]['simulation_input_sha256'], 'e' * 64)
            self.assertEqual(comparison['coverage']['paired_official_results'], 1)
            self.assertEqual(comparison['coverage']['matched_time_held'], int(corrected))
            self.assertEqual(comparison['timings']['current']['starts'], 0 if corrected else 2)
            self.assertEqual(comparison['timings']['candidate']['starts'], 0 if corrected else 2)

    def test_ordered_mc_calibration_uses_one_baseline_simulation_and_paired_sufficient_totals(self):
        from race_ai.gorical import evolution, pace_calibration

        with patch.object(evolution, 'ordered_half_count_score_inputs',
                          wraps=evolution.ordered_half_count_score_inputs) as arm:
            report, simulation_calls, outcomes, _ = self._run(
                compare=False, zero_true=True, compare_ordered_mc_calibration=True)
        arm.assert_called_once()
        self.assertEqual(arm.call_args.args[0]['trifecta']['1-2-3'], 0)
        self.assertEqual(len(simulation_calls), 1)
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(outcomes[0], outcomes[1])
        comparison = report['ordered_mc_calibration_comparison']
        self.assertEqual(comparison['true_trifecta_zero_counts_before_scoring_floor'], {'current': 1, 'candidate': 0})
        self.assertNotIn('1-2-3', repr(comparison))
        self.assertEqual(comparison['coverage']['candidate_inputs'], 1)
        self.assertEqual(comparison['coverage']['candidate_forecasts'], 1)
        self.assertEqual(comparison['coverage']['paired_official_results'], 1)
        self.assertLess(comparison['candidate_minus_current_log_loss']['trifecta'], 0)
        expected_markets = {'trifecta', 'exacta', 'winner', 'back_leader'}
        for name in ('current', 'candidate'):
            self.assertEqual(set(comparison['outcome_totals'][name]), expected_markets)
            for market, totals in comparison['outcome_totals'][name].items():
                self.assertEqual(pace_calibration._summarize_outcomes([totals]), comparison['scores'][name][market])
        self.assertEqual(comparison['outcome_totals']['current']['back_leader'],
                         comparison['outcome_totals']['candidate']['back_leader'])
        plain, one, _, _ = self._run(compare=False, zero_true=True)
        self.assertEqual(len(one), 1)
        self.assertEqual(plain['scores'], report['scores'])
        self.assertNotIn('ordered_mc_calibration_comparison', plain)

    def test_ordered_mc_calibration_holds_the_candidate_and_keeps_baseline_on_invalid_law(self):
        from race_ai.gorical import evolution
        with patch.object(evolution, 'ordered_half_count_score_inputs',
                          wraps=evolution.ordered_half_count_score_inputs) as arm:
            report, simulation_calls, outcomes, _ = self._run(compare=False, compare_ordered_mc_calibration=True)
        arm.assert_called_once()
        self.assertEqual((len(simulation_calls), len(outcomes)), (1, 1))
        comparison = report['ordered_mc_calibration_comparison']
        self.assertEqual(comparison['coverage']['candidate_forecast_held'], 1)
        self.assertEqual(comparison['coverage']['paired_official_results'], 0)
        self.assertEqual(comparison['true_trifecta_zero_counts_before_scoring_floor'], {'current': 0, 'candidate': 0})
        self.assertEqual(comparison['outcome_totals'], {'current': {}, 'candidate': {}})
        with self.assertRaisesRegex(ValueError, 'COMPARE_ONE_CANDIDATE'):
            self._run(compare_ordered_mc_calibration=True)

    def test_historical_geometry_enriches_only_strict_prior_as_of_on_same_seed(self):
        venues, inputs, _ = self.geometry_fixture()
        untouched = deepcopy(inputs)
        report, calls, outcomes, config = self._run(compare=False, inputs=inputs, venue_store=venues,
                                                   compare_historical_geometry=True)
        self.assertEqual(inputs, untouched)
        current, candidate = calls
        self.assertEqual(current[0], candidate[0])
        self.assertEqual(current[2:], candidate[2:])
        self.assertIs(candidate[3], config)
        prior, augmented = current[1][0], candidate[1][0]
        self.assertEqual(augmented, dict(prior, context=dict(prior['context'], lap_m=333.3,
                                                            straight_m=30, bank_angle_deg=30)))
        self.assertEqual(outcomes[0], outcomes[1])
        comparison = report['historical_geometry_comparison']
        count = comparison['coverage']
        for key in ('candidate_inputs', 'candidate_forecasts', 'paired_official_results',
                    'prior_race_references_with_geometry'):
            self.assertEqual(count[key], 1)
        self.assertEqual(count['target_rider_starts_with_prior_geometry'], 3)
        self.assertEqual(count['paired_target_rider_starts_with_prior_geometry'], 3)
        self.assertEqual(count['target_rider_starts_with_same_geometry'], 0)
        self.assertLess(comparison['candidate_minus_current_log_loss']['trifecta'], 0)
        self.assertNotIn('202611301901', repr(comparison))
        plain, plain_calls, plain_outcomes, _ = self._run(compare=False, inputs=inputs, venue_store=venues)
        self.assertNotIn('historical_geometry_comparison', plain)
        self.assertEqual(plain['scores'], report['scores'])
        self.assertEqual(plain_calls[0][:3], current[:3])
        self.assertEqual(plain_outcomes, outcomes[:1])
        with self.assertRaisesRegex(ValueError, 'COMPARE_ONE_CANDIDATE'):
            self._run(inputs=inputs, venue_store=venues, compare_historical_geometry=True)

    def test_historical_geometry_holds_unavailable_target_or_prior_and_unbound_projection(self):
        for kind in ('late', 'incomplete', 'target', 'link', 'unrelated'):
            with self.subTest(kind=kind):
                venues, inputs, raw = self.geometry_fixture(
                    retrieved='2026-11-30T01:00:00+00:00' if kind == 'late' else '2026-11-30T00:33:00+00:00',
                    complete=kind != 'incomplete')
                if kind == 'target':
                    del inputs.card['context']['straight_m']
                elif kind == 'link':
                    raw['venue_code'] = '28'
                elif kind == 'unrelated':
                    for rider in raw['riders']:
                        rider['official_registration_id'] = '19100' + str(rider['car'])
                    inputs.history[0] = official_history_record(raw, self.as_of)
                report, calls, _, _ = self._run(compare=False, inputs=inputs, venue_store=venues,
                                                compare_historical_geometry=True)
                self.assertEqual(len(calls), 1)
                comparison = report['historical_geometry_comparison']
                self.assertEqual(comparison['coverage']['candidate_inputs'], 0)
                self.assertEqual(comparison['coverage']['paired_official_results'], 0)
                self.assertTrue(report['scores'])
                hold = ('target_geometry_held' if kind == 'target' else
                        'historical_geometry_provenance_held' if kind == 'link' else
                        'prior_geometry_support_held')
                self.assertEqual(comparison['coverage'][hold], 1)

    def test_pairs_exact_source_inputs_seeds_actual_outcomes_and_config(self):
        original = deepcopy(self.inputs)
        report, calls, outcomes, config = self._run()
        self.assertEqual(self.inputs, original)
        self.assertEqual(len(calls), 2)
        current, candidate = calls
        self.assertTrue(all(call[3] is config for call in calls))
        self.assertEqual(current[2], candidate[2])
        self.assertEqual(outcomes, [([1, 2, 3], 2), ([1, 2, 3], 2)])
        self.assertEqual(candidate[0]['context'].pop('time_band'), 'morning')
        self.assertEqual(candidate[1][0]['context'].pop('time_band'), 'morning')
        self.assertEqual(candidate, current)
        paired = report['cutoff_time_band_comparison']
        self.assertEqual(paired['state'], 'PAIRED_RETROSPECTIVE_RESULTS')
        self.assertEqual(paired['coverage']['rider_starts_with_same_band_history'], 3)
        self.assertEqual(paired['scores']['current'], report['scores'])
        self.assertEqual(paired['scores']['candidate']['trifecta']['races'], 1)
        self.assertLess(paired['candidate_minus_current_log_loss']['trifecta'], 0)
        self.assertIsNone(paired['paired_jst_day_log_loss_ci95']['trifecta'])
        self.assertNotIn(self.row['race_id'], str(paired))
        self.assertNotIn(self.history_row['race_id'], str(paired))

    def test_default_or_missing_historical_link_preserves_current_replay(self):
        default, calls, _, _ = self._run(compare=False)
        self.assertNotIn('cutoff_time_band_comparison', default)
        self.assertEqual(len(calls), 1)
        broken = deepcopy(self.inputs)
        broken.comparison_args['history_args']['history_records'][0]['published_cutoff_at'] = (
            '2026-11-30T00:49:00+00:00'
        )
        compared, calls, _, _ = self._run(inputs=broken)
        self.assertEqual(len(calls), 1)
        self.assertEqual(default['scores'], compared['scores'])
        diagnostic = compared['cutoff_time_band_comparison']
        self.assertEqual(diagnostic['state'], 'HOLD_NO_VALIDATED_CANDIDATE_INPUTS')
        self.assertEqual(diagnostic['coverage']['official_cutoff_linkage_held'], 1)

    def _line_row(self, row, *, groups):
        return dict(row, available_at=row['source_verified_at'], source_attestation_sha256='c' * 64,
                    lines_known=True, lines_applicable=True, line_status='KNOWN',
                    line_groups=groups, published_line_groups=groups)

    def back_tactics_inputs(self):
        prior = dict(self.history_row, source_original_evidence_sha256='d' * 64,
                     result_revision_evidence_sha256='e' * 64, result_source_sha256='f' * 64)
        projected = official_history_record(prior, self.as_of)
        projected['phase_observations'] = {
            'INITIAL': dict(source='official', confidence=.9, available_at=prior['result_at'], leader=3),
            'FINAL_BACK': dict(source='reviewed_video', confidence=.8, available_at=prior['result_at'], leader=1),
        }
        return official.OfficialInputs(self.inputs.card, [projected],
                                       dict(target=self.row, history_args=dict(history_records=[prior])))

    def test_historical_back_tactics_removes_only_admitted_official_marker(self):
        from race_ai.gorical.model import _admit_history
        from race_ai.gorical.pace_calibration import _summarize_outcomes

        inputs = self.back_tactics_inputs()
        untouched = deepcopy(inputs)
        report, calls, outcomes, config = self._run(compare=False, inputs=inputs,
                                                    compare_historical_back_tactics=True)
        self.assertEqual(inputs, untouched)
        self.assertEqual(len(calls), 2)
        base, candidate = calls
        self.assertEqual(base[0], candidate[0])
        self.assertEqual(base[2:], candidate[2:])
        self.assertIs(candidate[3], config)
        prior = base[1][0]
        self.assertEqual(candidate[1], [{key: value for key, value in prior.items() if key != 'back_leader'}])
        initial, ablated = [_admit_history(call[1], inputs.card['race_id'], official.clock(self.as_of))[0][0][5]
                           for call in (base, candidate)]
        self.assertEqual(ablated['INITIAL'], initial['INITIAL'])
        self.assertEqual(initial['FINAL_BACK'][:3], (2, 1.0, 'official'))
        self.assertEqual(ablated['FINAL_BACK'][:3], (1, .8, 'reviewed_video'))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[1][1], self.row['official_back_leader_car'])
        comparison = report['historical_back_tactics_comparison']
        self.assertEqual(comparison['coverage']['historical_official_back_marks_used'], 1)
        self.assertEqual(comparison['coverage']['historical_official_back_rider_starts'], 3)
        self.assertEqual(comparison['coverage']['target_rider_starts_with_historical_official_back'], 3)
        self.assertEqual(comparison['coverage']['paired_official_results'], 1)
        self.assertEqual(comparison['interpretation'], 'RETROSPECTIVE_MODEL_INPUT_SENSITIVITY')
        self.assertNotIn(prior['race_id'], repr(comparison))
        for market, total in comparison['outcome_totals']['candidate'].items():
            self.assertEqual(_summarize_outcomes([total]), comparison['scores']['candidate'][market])

        plain, one, _, _ = self._run(compare=False, inputs=inputs)
        self.assertEqual(len(one), 1)
        self.assertEqual(plain['scores'], report['scores'])
        self.assertNotIn('historical_back_tactics_comparison', plain)
        with self.assertRaisesRegex(ValueError, 'COMPARE_ONE_CANDIDATE'):
            self._run(inputs=inputs, compare_historical_back_tactics=True)

    def test_historical_back_tactics_holds_unavailable_bad_and_mismatched_marks(self):
        for key, value, hold in (
            ('available_at', self.as_of, 'no_historical_official_back_marks_held'),
            ('back_leader_source', 'secondary_archive', 'no_historical_official_back_marks_held'),
            ('back_leader', None, 'no_historical_official_back_marks_held'),
            ('back_leader', 9, 'no_historical_official_back_marks_held'),
            ('back_leader', 3, 'historical_back_provenance_held'),
        ):
            with self.subTest(key=key, value=value):
                inputs = self.back_tactics_inputs()
                inputs.history[0][key] = value
                report, calls, _, _ = self._run(compare=False, inputs=inputs,
                                                compare_historical_back_tactics=True)
                self.assertEqual(len(calls), 1)
                self.assertTrue(report['scores'])
                comparison = report['historical_back_tactics_comparison']
                self.assertEqual(comparison['coverage'][hold], 1)
                self.assertEqual(comparison['coverage']['historical_official_back_marks_used'], 0)
                self.assertEqual(comparison['coverage']['candidate_inputs'], 0)

    def test_matchup_same_seed_and_one_truth_with_weak_support_held(self):
        evidence = SimpleNamespace(official_sha256='f' * 64)
        report, calls, truth, _ = self._run(compare=False, compare_matchup=True, matchup_evidence=evidence)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(truth[0], truth[1])
        paired = report['matchup_comparison']
        self.assertEqual(paired['coverage']['paired_official_results'], 1)
        self.assertEqual(paired['coverage']['matchup_supported_pair_days'], 2)
        self.assertIn('hit1', paired['scores']['candidate']['trifecta'])
        self.assertIn('hit1', paired['scores']['current']['trifecta'])
        self.assertEqual(paired['independent_future_races'], 0)

        held, calls, truth, _ = self._run(compare=False, compare_matchup=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(truth), 1)
        self.assertEqual(held['matchup_comparison']['coverage']['matchup_insufficient_support_held'], 1)
        self.assertEqual(held['matchup_comparison']['coverage']['paired_official_results'], 0)
        self.assertEqual(held['scores'], report['scores'])

    def test_nov28_matchup_screen_precedes_both_mc_and_outcome_lookup(self):
        options = dict(compare=False, compare_matchup=True, matchup_day='2026-11-28')
        no_support, calls, truth, _ = self._run(**options)
        self.assertEqual(calls, [])
        self.assertEqual(truth, [])
        comparable = official.public_matchup_replay(no_support)
        self.assertEqual(comparable['cohort'], 'NOV28_MATCHUP_SUPPORT_V1')
        self.assertEqual(comparable['coverage']['matchup_insufficient_support_held'], 1)
        self.assertEqual(comparable['coverage']['matchup_target_authenticated'], 1)
        self.assertEqual(comparable['replayed_inputs'], 0)
        legacy, calls, truth, _ = self._run(compare=False, compare_matchup=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(truth), 1)
        self.assertNotIn('cohort', official.public_matchup_replay(legacy))
        self.assertNotIn('matchup_target_authenticated', legacy['matchup_comparison']['coverage'])

        evidence = SimpleNamespace(official_sha256='f' * 64)
        paired, calls, truth, _ = self._run(**options, matchup_evidence=evidence)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(truth[0], truth[1])
        self.assertEqual(official.public_matchup_replay(paired)['coverage']['paired_official_results'], 1)

    def test_common_opponents_screen_and_score_only_the_registered_retrospective_arm(self):
        flags = dict(compare=False, compare_matchup=True, matchup_common_opponents=True)
        held, calls, truth, _ = self._run(**flags)
        self.assertEqual((calls, truth), ([], []))
        public = official.public_matchup_replay(held)
        self.assertEqual(public['coverage']['matchup_insufficient_support_held'], 1)
        self.assertEqual(public['cohort'], 'DEC02_COMMON_OPPONENT_MATCHUP_V1')

        supported, calls, truth, _ = self._run(**flags, matchup_evidence=SimpleNamespace(official_sha256='f' * 64))
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(truth[0], truth[1])
        public = official.public_matchup_replay(supported)
        self.assertEqual(public['coverage']['paired_official_results'], 1)
        self.assertEqual(public['coverage']['matchup_common_opponent_links'], 1)
        with self.assertRaisesRegex(ValueError, 'MATCHUP_REQUIRES_REGISTERED'):
            self._run(**flags, matchup_day='2026-11-28')

    def test_extended_common_opponents_reuse_one_history_for_both_arms(self):
        flags = dict(compare=False, compare_matchup=True, matchup_common_opponents=True,
                     matchup_history_lookback_days=14)
        report, calls, truth, _ = self._run(**flags, matchup_evidence=SimpleNamespace(official_sha256='f' * 64))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(truth[0], truth[1])
        public = official.public_matchup_replay(report)
        self.assertEqual(public['cohort'], 'DEC02_COMMON_OPPONENT_MATCHUP_14D_V1')
        self.assertEqual(public['history_lookback_days'], 14)
        for horizon in (None, 7, True):
            broken = deepcopy(report)
            broken['matchup_comparison']['history_lookback_days'] = horizon
            with self.subTest(horizon=horizon), self.assertRaisesRegex(ValueError, 'MATCHUP_PUBLIC_BINDING'):
                official.public_matchup_replay(broken)
        for changes in ({'matchup_common_opponents': False}, {'matchup_history_lookback_days': 13},
                        {'matchup_day': '2026-11-28'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self._run(**(flags | changes))

    def test_nov28_matchup_hold_categories_are_separate_safe_counts(self):
        options = dict(compare=False, compare_matchup=True, matchup_day='2026-11-28')
        for failure, kind in ((official._MatchupTargetAfterT15(), 'matchup_target_after_t15_held'),
                              (ValueError('fixture not authenticated'), 'matchup_source_or_history_held')):
            with self.subTest(kind=kind):
                held, calls, truth, _ = self._run(**options, matchup_source_error=failure)
                self.assertEqual(calls, [])
                self.assertEqual(truth, [])
                self.assertEqual(official.public_matchup_replay(held)['coverage'][kind], 1)
                self.assertEqual(held['coverage']['official_source_or_history_held'], 1)
                self.assertNotIn('fixture not authenticated', repr(held))

    def test_nov28_late_target_classification_requires_native_original_authentication(self):
        from race_ai import keirin_official_nationwide_records as records
        from research.chatgpt_dt_r1 import official_inputs
        from scripts import keirin_dt_r1_future_shadow as runtime

        race, cutoff = self.row['race_id'], self.row['cutoff_at']
        at = '2026-12-01T00:33:00+00:00'
        origin = dict(race_id=race, official_cutoff_at=cutoff, latest_server_evidence_at=at)
        original = dict(race_id=race, origin_receipts={'baseline_origin': origin})
        store = SimpleNamespace(index={'originals': {race: {'cutoff_at': cutoff}}}, read=Mock(return_value={}))
        flags = dict(private_pem=b'fixture', client=Mock(), cache={}, at=at, classify_late_target=True)
        with (patch.object(records, 'admit_original', return_value=(original, None)) as admit,
              patch.object(runtime, '_source_verifier'), patch.object(official_inputs, 'project') as project):
            official._read_official_target(store, race, **flags)
            project.assert_called_once()
            project.reset_mock()
            origin['latest_server_evidence_at'] = '2026-12-01T00:33:01+00:00'
            with self.assertRaises(official._MatchupTargetAfterT15):
                official._read_official_target(store, race, **flags)
            project.assert_not_called()
            origin['race_id'] = '202612012802'
            with self.assertRaisesRegex(ValueError, 'TARGET_CLOCK_BINDING'):
                official._read_official_target(store, race, **flags)
            admit.side_effect = ValueError('invalid source witness')
            with self.assertRaisesRegex(ValueError, 'invalid source witness'):
                official._read_official_target(store, race, **flags)

    def test_matchup_refuses_nonregistered_day_or_other_study(self):
        args = dict(repo='.', day='2026-12-03', index_commit='a' * 40, private_pem=b'fixture',
                    count=96, predict=Mock(), config=SimpleNamespace())
        with self.assertRaisesRegex(ValueError, 'MATCHUP_REQUIRES_REGISTERED'):
            official.run_official_replay(**args, compare_matchup=True)
        with self.assertRaisesRegex(ValueError, 'COMPARE_ONE'):
            official.run_official_replay(**args, compare_matchup=True, compare_rider_pace=True)

    def test_line_formation_sensitivity_ablates_only_verified_line_input(self):
        from race_ai.gorical.pace_calibration import _summarize_outcomes

        target = self._line_row(dict(self.row, source_verified_at=self.as_of), groups=[[1, 2], [3]])
        inputs = official.OfficialInputs(official_race(target, self.as_of), self.inputs.history,
                                        dict(target=target))
        untouched = deepcopy(inputs)
        report, calls, outcomes, config = self._run(compare=False, inputs=inputs, ablation_fixture=True,
                                                   compare_line_formation_sensitivity=True)
        self.assertEqual(inputs, untouched)
        self.assertEqual(len(calls), 2)
        base, candidate = calls
        self.assertEqual({key: value for key, value in base[0].items() if key != 'lines'}, candidate[0])
        self.assertEqual(base[1:], candidate[1:])
        self.assertIs(candidate[3], config)
        self.assertEqual(outcomes[0], outcomes[1])
        comparison = report['line_formation_sensitivity_comparison']
        for key in ('authenticated_line_races', 'authenticated_adjacent_pairs', 'candidate_inputs',
                    'candidate_forecasts', 'paired_official_results'):
            self.assertEqual(comparison['coverage'][key], 1)
        self.assertEqual(comparison['independent_future_races'], 0)
        self.assertNotIn(target['race_id'], repr(comparison))
        for arm in ('current', 'candidate'):
            for market, total in comparison['outcome_totals'][arm].items():
                self.assertEqual(_summarize_outcomes([total]), comparison['scores'][arm][market])
        plain, one, _, _ = self._run(compare=False, inputs=inputs, ablation_fixture=True)
        self.assertEqual(len(one), 1)
        self.assertEqual(plain['scores'], report['scores'])
        self.assertNotIn('line_formation_sensitivity_comparison', plain)
        with self.assertRaisesRegex(ValueError, 'COMPARE_ONE_CANDIDATE'):
            self._run(inputs=inputs, compare_line_formation_sensitivity=True)

    def test_line_formation_sensitivity_holds_unknown_late_singleton_or_substituted_card(self):
        original = self._line_row(self.row, groups=[[1, 2], [3]])
        for field, value, hold in (
            ('target.line_status', 'CONTESTED', 'line_provenance_or_unknown_held'),
            ('target.source_verified_at', '2026-12-01T00:33:01Z', 'line_provenance_or_unknown_held'),
            ('target.published_line_groups', [[1, 3], [2]], 'line_provenance_or_unknown_held'),
            ('both.line_groups', [[1], [2], [3]], 'all_singleton_line_held'),
            ('card.lines', [[2, 1], [3]], 'line_card_binding_held'),
            ('card.lines', None, 'line_card_binding_held'),
            ('card.line_hypotheses', [{'lines': [[1, 2], [3]], 'weight': 1}], 'line_card_binding_held'),
            ('card.inputs_as_of', '2026-12-01T00:32:59Z', 'line_card_binding_held'),
        ):
            with self.subTest(field=field, value=value):
                target = deepcopy(original)
                if field == 'both.line_groups':
                    target['line_groups'] = target['published_line_groups'] = value
                card = official_race(target, self.as_of)
                if field.startswith('target.'):
                    target[field.removeprefix('target.')] = value
                if field.startswith('card.'):
                    card[field.removeprefix('card.')] = value
                inputs = official.OfficialInputs(card, self.inputs.history, dict(target=target))
                report, calls, _, _ = self._run(compare=False, inputs=inputs,
                                                compare_line_formation_sensitivity=True)
                self.assertEqual(len(calls), 1)
                self.assertTrue(report['scores'])
                comparison = report['line_formation_sensitivity_comparison']
                self.assertEqual(comparison['coverage']['candidate_inputs'], 0)
                self.assertEqual(comparison['coverage'][hold], 1)
                self.assertEqual(comparison['outcome_totals'], dict(current={}, candidate={}))

    def test_recent_race_load_pairs_same_admitted_inputs_and_official_revision(self):
        card = dict(self.inputs.card, context={'lap_m': 400})
        inputs = official.OfficialInputs(card, self.inputs.history, dict(target=self.row))
        report, calls, outcomes, _ = self._run(compare=False, inputs=inputs, compare_recent_race_load=True)
        comparison = report['recent_race_load_comparison']
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(comparison['coverage']['paired_official_results'], 1)
        self.assertEqual(comparison['coverage']['paired_rider_starts_with_recent_race_load'], 2)
        self.assertEqual(comparison['coverage']['timed_races'], 1)
        self.assertEqual(comparison['timings']['current']['starts'], 2)
        self.assertEqual(comparison['timings']['candidate']['starts'], 2)
        self.assertEqual(comparison['independent_future_races'], 0)

        for flags, held in ((dict(recent_load_starts=0), 'no_recent_race_load_held'),
                            (dict(recent_load_input_changed=True), 'candidate_forecast_held')):
            report, _, _, _ = self._run(compare=False, inputs=inputs, compare_recent_race_load=True, **flags)
            coverage = report['recent_race_load_comparison']['coverage']
            self.assertEqual(coverage.get('paired_official_results', 0), 0)
            self.assertEqual(coverage[held], 1)

        for flags in (dict(corrected=True), dict(recent_load_timing_held=True)):
            report, _, _, _ = self._run(compare=False, inputs=inputs, compare_recent_race_load=True, **flags)
            comparison = report['recent_race_load_comparison']
            self.assertEqual(comparison['coverage']['paired_official_results'], 1)
            self.assertEqual(comparison['coverage']['matched_time_held'], 1)
            self.assertEqual(comparison['timings']['candidate']['starts'], 0)

    def test_completed_activity_uses_bound_sources_and_keeps_both_scoring_inputs_paired(self):
        from race_ai.gorical.score_privacy import public_recent_race_load_replay

        card = dict(self.inputs.card, context={'lap_m': 400})
        inputs = official.OfficialInputs(card, self.inputs.history, dict(target=self.row, history_args=dict(history_records=[])))
        options = dict(compare=False, inputs=inputs, compare_recent_race_load=True, include_completed_activity=True)
        for timing_held in (False, True):
            for activity in ({1: (1, 3)}, {}):
                with self.subTest(timing_held=timing_held, activity=activity):
                    report, calls, outcomes, _ = self._run(**options, recent_load_timing_held=timing_held,
                                                           completed_activity_fixture=activity)
                    comparison = public_recent_race_load_replay(report)['recent_race_load_comparison']
                    self.assertEqual(comparison['feature_rule'], official.COMPLETED_ACTIVITY_RULE)
                    coverage = comparison['coverage']
                    self.assertEqual(coverage['candidate_inputs'], 1)
                    self.assertEqual(coverage['paired_official_results'], int(bool(activity)))
                    self.assertEqual(coverage['paired_additional_verified_completions'], 2 if activity else 0)
                    self.assertEqual(coverage['timed_races'], int(bool(activity) and not timing_held))
                    self.assertTrue(all(call == calls[0] for call in calls))
                    self.assertTrue(all(outcome == outcomes[0] for outcome in outcomes))

    def test_completed_activity_rejects_a_different_cohort_or_standalone_flag(self):
        from race_ai.gorical.model import SimulationConfig

        request = dict(repo='.', day='2026-12-01', index_commit=official.ACCELERATION_CROSSINGS_ARCHIVE,
                       private_pem=b'fixture', count=96, predict=Mock(), config=SimulationConfig(),
                       compare_recent_race_load=True, include_completed_activity=True)
        for changed in (dict(day='2026-12-03'), dict(index_commit='a' * 40), dict(count=95),
                        dict(compare_recent_race_load=False)):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'GORICAL_COMPLETED_ACTIVITY_REQUIRES_REGISTERED_REPLAY'):
                official.run_official_replay(**(request | changed))

    def test_acceleration_crossings_pairs_only_shared_geometry_and_official_timing(self):
        card = dict(self.inputs.card, context={'lap_m': 400})
        inputs = official.OfficialInputs(card, self.inputs.history, dict(target=self.row))
        options = dict(compare=False, inputs=inputs, compare_acceleration_crossings=True)
        report, calls, outcomes, _ = self._run(**options, acceleration_steps=(0, 130))
        comparison = report['acceleration_crossings_comparison']
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(comparison['coverage']['timed_races'], 1)
        self.assertEqual(comparison['coverage']['paired_official_results'], 1)
        self.assertEqual(comparison['coverage']['acceleration_aware_rider_steps'], 0)
        self.assertEqual(comparison['coverage']['acceleration_eligible_rider_steps'], 130)
        self.assertEqual(comparison['timings']['current']['starts'], 2)
        self.assertEqual(comparison['timings']['candidate']['starts'], 2)
        self.assertEqual(comparison['independent_future_races'], 0)

        for flags, reason in ((dict(corrected=True), 'matched_time_held'),
                              (dict(acceleration_steps=(131, 130)), 'candidate_forecast_held'),
                              (dict(inputs=self.inputs), 'geometry_missing_held')):
            report, _, _, _ = self._run(**(options | flags))
            coverage = report['acceleration_crossings_comparison']['coverage']
            self.assertEqual(coverage['paired_official_results'], 0)
            self.assertEqual(coverage[reason], 1)
            self.assertTrue(report['scores'])

        real, _, _, _ = self._run(**options, use_real_acceleration=True)
        coverage = real['acceleration_crossings_comparison']['coverage']
        self.assertEqual(coverage['paired_official_results'], 1)
        self.assertGreater(coverage['acceleration_eligible_rider_steps'], 0)

    def test_acceleration_crossings_requires_exact_registered_replay(self):
        from race_ai.gorical.model import SimulationConfig

        request = dict(repo='.', day='2026-12-01', index_commit=official.ACCELERATION_CROSSINGS_ARCHIVE,
                       private_pem=b'fixture', count=96, predict=Mock(), config=SimulationConfig(),
                       compare_acceleration_crossings=True)
        for changed in (dict(day='2026-12-03'), dict(index_commit='a'*40), dict(count=95),
                        dict(config=SimulationConfig(trials=200, max_trials=200))):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'REQUIRES_REGISTERED_REPLAY'):
                official.run_official_replay(**(request | changed))
        with self.assertRaisesRegex(ValueError, 'COMPARE_ONE_CANDIDATE'):
            official.run_official_replay(**request, compare_recent_race_load=True)

    def test_late_line_following_scores_same_line_and_official_revision_with_fixed_prefix(self):
        target = self._line_row(self.row, groups=[[1, 2], [3]])
        card = official_race(target, self.as_of)
        card['context']['lap_m'] = 400
        inputs = official.OfficialInputs(card, self.inputs.history, dict(target=target))
        report, calls, outcomes, _ = self._run(compare=False, inputs=inputs, compare_late_line_following=True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(outcomes[0], outcomes[1])
        comparison = report['late_line_following_comparison']
        self.assertEqual(comparison['coverage']['through_final_back_invariance_verified'], 1)
        self.assertEqual(comparison['coverage']['changed_post_back_races'], 1)
        self.assertEqual(comparison['coverage']['paired_official_results'], 1)
        self.assertEqual(comparison['coverage']['timed_races'], 1)
        self.assertEqual(comparison['timings']['current']['starts'], 2)
        self.assertEqual(comparison['timings']['candidate']['starts'], 2)
        self.assertEqual(comparison['scores']['current']['back_leader'], comparison['scores']['candidate']['back_leader'])
        altered, _, _, _ = self._run(compare=False, inputs=inputs, compare_late_line_following=True,
                                     late_line_prefix_changed=True)
        held = altered['late_line_following_comparison']['coverage']
        self.assertEqual(held['candidate_forecast_held'], 1)
        self.assertEqual(held['paired_official_results'], 0)
        corrected, _, _, _ = self._run(compare=False, inputs=inputs, compare_late_line_following=True,
                                       corrected=True)
        compared = corrected['late_line_following_comparison']
        self.assertEqual(compared['coverage']['paired_official_results'], 1)
        self.assertEqual(compared['coverage']['matched_time_held'], 1)
        self.assertEqual(compared['timings']['current']['starts'], 0)

    def test_late_line_following_requires_authenticated_line_and_allows_missing_geometry(self):
        target = self._line_row(self.row, groups=[[1, 2], [3]])
        card = official_race(target, self.as_of)
        inputs = official.OfficialInputs(card, self.inputs.history, dict(target=target))
        for bound, expected in ((True, 1), (False, 0)):
            source = inputs if bound else official.OfficialInputs(
                dict(card, lines=[[2, 1], [3]]), self.inputs.history, inputs.comparison_args)
            report, _, _, _ = self._run(compare=False, inputs=source, compare_late_line_following=True)
            coverage = report['late_line_following_comparison']['coverage']
            self.assertEqual(coverage['paired_official_results'], expected)
            self.assertEqual(coverage['timed_races'], 0)
        with self.assertRaisesRegex(ValueError, 'COMPARE_ONE_CANDIDATE'):
            self._run(inputs=inputs, compare_late_line_following=True)

    def test_line_evidence_tracks_directed_official_ids_and_distinct_jst_days(self):
        target = self._line_row(self.row, groups=[[1, 2], [3]])

        def prior(day, rid_suffix, groups, *, source_time='00:33:00', strict=True):
            row = dict(self.history_row, race_id=day.replace('-', '') + rid_suffix, day=day,
                       cutoff_at=f'{day}T00:48:00Z', result_at=f'{day}T01:48:00Z',
                       source_verified_at=f'{day}T{source_time}Z')
            row['riders'] = [dict(rider, official_registration_id=target['riders'][index]['official_registration_id'])
                             for rider, index in zip(row['riders'], (2, 0, 1), strict=True)]
            row['result_rows'] = deepcopy(row['result_rows'])
            if not strict:
                row['result_rows'][1]['rank'] = row['result_rows'][0]['rank']
            return self._line_row(row, groups=groups)

        history = [
            prior('2026-11-30', '2801', [[2, 3], [1]]),
            prior('2026-11-30', '2802', [[2, 3], [1]]),
            prior('2026-11-29', '2801', [[3, 2], [1]]),
            prior('2026-11-28', '2801', [[2, 3], [1]], source_time='00:33:01'),
            prior('2026-11-27', '2801', [[2, 3], [1]], strict=False),
        ]
        inputs = official.OfficialInputs(
            self.inputs.card, [item for row in history if (item := official_history_record(row, self.as_of))],
            dict(target=target, history_args=dict(history_records=history)),
        )
        output, enabled_calls, _, _ = self._run(compare=False, inputs=inputs, verify_line_evidence=True)
        default, default_calls, _, _ = self._run(compare=False, inputs=inputs)
        self.assertNotIn('line_evidence', default)
        self.assertEqual([call[:3] for call in enabled_calls], [call[:3] for call in default_calls])
        self.assertEqual(default['scores'], output['scores'])
        expected = dict(scope='AUTHENTICATED_PUBLISHED_LINEUP_T15_STRICT_PRIOR_RESULTS',
                        target_races=1, target_races_with_known_lineup=1, target_adjacent_pairs=1,
                        target_pairs_with_1plus_prior_days=1, target_pairs_with_2plus_prior_days=0,
                        target_role_starts=3, target_role_starts_with_1plus_prior_days=3,
                        target_role_starts_with_2plus_prior_days=1,
                        strict_prior_race_references=4, eligible_prior_race_references=3)
        self.assertEqual(output['line_evidence'], expected)

        other_date = prior('2026-11-26', '2801', [[2, 3], [1]])
        history.append(other_date)
        inputs.history.append(official_history_record(other_date, self.as_of))
        output, _, _, _ = self._run(compare=False, inputs=inputs, verify_line_evidence=True)
        expected.update(strict_prior_race_references=5, eligible_prior_race_references=4,
                        target_pairs_with_2plus_prior_days=1, target_role_starts_with_2plus_prior_days=3)
        self.assertEqual(output['line_evidence'], expected)
        self.assertNotIn(target['race_id'], str(output['line_evidence']))
        self.assertNotIn('012001', str(output['line_evidence']))

    def test_line_evidence_holds_unknown_or_late_lineups(self):
        target = self._line_row(self.row, groups=[[1, 2], [3]])
        prior = self._line_row(self.history_row, groups=[[1, 2], [3]])
        for changed_target, changed_prior in (
            (dict(target, line_status='CONTESTED'), prior),
            (dict(target, source_verified_at='2026-12-01T00:33:01Z'), prior),
            (target, dict(prior, published_line_groups=[[1, 3], [2]])),
            (target, dict(prior, source_available_at_verified=False)),
        ):
            with self.subTest(changed_target=changed_target, changed_prior=changed_prior):
                inputs = official.OfficialInputs(self.inputs.card, self.inputs.history, dict(
                    target=changed_target, history_args=dict(history_records=[changed_prior])))
                output, _, _, _ = self._run(compare=False, inputs=inputs, verify_line_evidence=True)
                evidence = output['line_evidence']
                self.assertEqual(evidence['target_pairs_with_1plus_prior_days'], 0)
                self.assertEqual(evidence['target_races_with_known_lineup'], int(changed_target == target))
                self.assertEqual(evidence['target_role_starts'], 3 if changed_target == target else 0)
                self.assertEqual(evidence['target_role_starts_with_1plus_prior_days'], 0)
                self.assertEqual(evidence['target_role_starts_with_2plus_prior_days'], 0)
                self.assertEqual(evidence['eligible_prior_race_references'], int(changed_prior == prior))

    def test_role_form_pools_pre_cutoff_top_three_residuals_with_neutral_shrinkage(self):
        groups = [[1, 2], [3], [4]]
        target = self._line_row(self.row, groups=groups)
        prior = self._line_row(self.history_row, groups=groups)
        for row in (target, prior):
            row['riders'] = [*row['riders'], dict(row['riders'][0], car=4, official_registration_id='012004')]
            row['result_rows'] = [
                dict(status='FINISHED', car=car, rank=car) for car in (1, 2, 3, 4)
            ]
        inputs = official.OfficialInputs(
            official.official_race(target, self.as_of),
            [official_history_record(prior, self.as_of)],
            dict(target=target, history_args=dict(history_records=[prior])),
        )
        counts, adjustment = official._line_evidence_counts(inputs, learn_role_form=True)
        self.assertEqual(counts['eligible_prior_race_references'], 1)
        self.assertEqual(adjustment, {1: 0.25 / 9, 2: 0.25 / 9, 3: -0.5 / 10, 4: -0.5 / 10})

    def test_role_form_replay_scores_only_matched_research_forecasts(self):
        with patch.object(official, '_line_evidence_counts', return_value=({}, {1: 0.04})):
            report, forecasts, outcomes, _ = self._run(compare=False, compare_line_role_form=True)
        self.assertEqual(forecasts[0], forecasts[1])
        self.assertEqual(outcomes, [([1, 2, 3], 2), ([1, 2, 3], 2)])
        comparison = report['line_role_form_comparison']
        self.assertEqual(comparison['coverage']['paired_official_results'], 1)
        self.assertLess(comparison['candidate_minus_current_log_loss']['trifecta'], 0)

    def test_meeting_day_replay_uses_same_seeds_and_holds_without_rider_history(self):
        card = dict(self.inputs.card, context=dict(self.inputs.card['context'], meeting_day=2))
        history = list(self.inputs.history)
        for starts in (0, 3):
            supporting = dict(target_races_with_meeting_day=1, rider_starts_with_meeting_day_history=starts)
            with self.subTest(starts=starts), patch.object(
                official, '_with_meeting_day_form', return_value=(card, history, 2, supporting), create=True,
            ):
                report, forecasts, outcomes, config = self._run(compare=False, compare_meeting_day_form=True)
            evaluation = report['meeting_day_form_comparison']
            self.assertEqual(evaluation['target_input_races_by_meeting_day'], {'2': 1})
            self.assertEqual(evaluation['coverage']['rider_starts_with_meeting_day_history'], starts)
            if starts:
                self.assertEqual(evaluation['coverage']['paired_official_results'], 1)
                self.assertEqual(evaluation['independent_future_races'], 0)
                self.assertEqual(outcomes, [([1, 2, 3], 2), ([1, 2, 3], 2)])
                self.assertEqual(forecasts[0][2:], forecasts[1][2:])
                self.assertIs(forecasts[1][3], config)
                self.assertEqual(forecasts[1][0]['context']['meeting_day'], 2)
            else:
                self.assertEqual(evaluation['state'], 'HOLD_NO_VALIDATED_CANDIDATE_INPUTS')
                self.assertEqual(len(forecasts), 1)

    def test_meeting_day_replay_reports_only_bounded_provenance_stage(self):
        from race_ai.gorical.meeting_day import MeetingDayEvidenceHold

        for error, stage in ((MeetingDayEvidenceHold('WRAPPER_SHA'), 'WRAPPER_SHA'),
                             (OSError('private fixture detail'), 'ARCHIVE_OR_LINKAGE')):
            with self.subTest(stage=stage), patch.object(official, '_with_meeting_day_form', side_effect=error):
                report, forecasts, _, _ = self._run(compare=False, compare_meeting_day_form=True)
            comparison = report['meeting_day_form_comparison']
            self.assertEqual(comparison['provenance_holds'], {stage: 1})
            self.assertEqual(comparison['coverage']['meeting_day_provenance_held'], 1)
            self.assertEqual(len(forecasts), 1)
            self.assertNotIn('private fixture detail', str(report))

    def test_round_stage_replay_pairs_the_same_target_and_seed_only_with_same_round_support(self):
        history = [dict(self.inputs.history[0], context=dict(self.inputs.history[0]['context'], round_type='予選'))]
        for supported in (0, 3):
            with self.subTest(supported=supported), patch.object(
                official, '_with_round_stage_form',
                return_value=(history, '予選', {'target_rider_starts_with_same_round_stage': supported}),
            ):
                report, predictions, outcomes, _ = self._run(compare=False, compare_round_stage_form=True)
            result = report['round_stage_form_comparison']
            self.assertEqual(result['target_input_races_by_round_stage'], {'予選': 1})
            self.assertEqual(result['coverage']['paired_official_results'], bool(supported))
            self.assertEqual(len(predictions), 1 + bool(supported))
            if supported:
                self.assertEqual(predictions[0][0], predictions[1][0])
                self.assertEqual(predictions[0][2:], predictions[1][2:])
                self.assertEqual(predictions[1][1], history)
                self.assertEqual(outcomes[0], outcomes[1])

    def test_expanded_round_history_holds_the_existing_baseline_candidate_pairing(self):
        support = {'target_rider_starts_with_same_round_stage': 3,
                   'target_rider_starts_with_same_round_stage_only_beyond_default': 3}
        with patch.object(official, '_with_round_stage_form', return_value=(self.inputs.history, '予選', support)):
            report, predictions, _, _ = self._run(compare=False, compare_round_stage_form=True,
                                                  round_history_lookback_days=14)
        comparison = report['round_stage_form_comparison']
        self.assertEqual(comparison['history_lookback_days'], 14)
        self.assertEqual(comparison['coverage']['candidate_races_supported_only_beyond_default'], 1)
        self.assertEqual(predictions[0], predictions[1])

    def test_expanded_official_history_is_scoped_to_the_round_research(self):
        for options in (dict(round_history_lookback_days=14),
                        dict(compare_round_stage_form=True, round_history_lookback_days=30)):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'ROUND_HISTORY_LOOKBACK'):
                official.run_official_replay(repo='.', day='2026-12-01', index_commit='a' * 40,
                                            private_pem=b'fixture', count=1, predict=Mock(), config=Mock(), **options)

    def test_round_stage_form_supplements_only_strict_prior_rounds_available_by_their_own_t15(self):
        target_payload = {'producer_run_id': '42'}
        prior = dict(self.history_row, race_type=None, source_verified_at='2026-11-30T00:33:00+00:00')
        history = [official_history_record(prior, self.as_of)]
        options = dict(reader=Mock(), private_pem=b'fixture', cache={}, producer_packets={'42': {'producer': 'target'}})
        inputs = official.OfficialInputs(self.inputs.card, history,
            dict(target=self.row, payload=target_payload, history_args=dict(history_records=[prior])))
        before = deepcopy(inputs)
        with (patch('race_ai.gorical.round_stage.verified_scheduled_round_stage', return_value='予選') as target,
              patch.object(official, '_prior_scheduled_feature', return_value='予選') as previous):
            enriched, stage, counts = official._with_round_stage_form(inputs, self.meta, **options)
            self.assertEqual(stage, '予選')
            self.assertEqual(enriched[0]['context'], dict(history[0]['context'], round_type='予選'))
            self.assertEqual(counts['target_rider_starts_with_same_round_stage'], 3)
            previous.assert_called_once()
            self.assertEqual(inputs, before)
            prior['source_verified_at'] = '2026-11-30T00:33:00.000001+00:00'
            not_admitted, _, counts = official._with_round_stage_form(inputs, self.meta, **options)
            self.assertEqual(not_admitted, history)
            self.assertEqual(counts['target_rider_starts_with_same_round_stage'], 0)
            previous.assert_called_once()
            target.return_value = '決勝'
            with self.assertRaisesRegex(ValueError, 'ROUND_STAGE_TARGET'):
                official._with_round_stage_form(inputs, self.meta, **options)

    def test_older_round_support_counts_only_new_rider_starts(self):
        recent = dict(self.history_row, race_type=None)
        older = dict(recent, race_id='202611222801', day='2026-11-22', cutoff_at='2026-11-22T00:48:00+00:00',
                     source_verified_at='2026-11-22T00:25:00+00:00', result_at='2026-11-22T09:45:00+00:00')
        for raw_history, new_starts in (([older], 3), ([older, recent], 0)):
            with self.subTest(new_starts=new_starts):
                history = [official_history_record(row, self.as_of) for row in raw_history]
                inputs = official.OfficialInputs(self.inputs.card, history, dict(
                    target=self.row, payload={'producer_run_id': '42'}, history_args=dict(history_records=raw_history)))
                with (patch('race_ai.gorical.round_stage.verified_scheduled_round_stage', return_value='予選'),
                      patch.object(official, '_prior_scheduled_feature', return_value='予選')):
                    _, _, support = official._with_round_stage_form(
                        inputs, self.meta, reader=Mock(), private_pem=b'fixture', cache={},
                        producer_packets={'42': {'producer': 'target'}})
                self.assertEqual(support['history_race_references_beyond_default_with_verified_round_stage'], 1)
                self.assertEqual(support['target_rider_starts_with_same_round_stage'], 3)
                self.assertEqual(support['target_rider_starts_with_same_round_stage_only_beyond_default'], new_starts)

    def test_round_stage_cli_seals_even_single_race_scores_before_exposing_coverage(self):
        from race_ai.gorical.score_privacy import ROUND_STAGE_METRICS_SCOPE, check_score_metrics
        from scripts import keirin_gorical

        pin = 'a' * 40
        exact = dict(scope=official.OFFICIAL_REPLAY, day='2026-12-01', archive_commit=pin, model_version='fixture',
                     attempted=1, replayed_inputs=1, scores={'goal': {'log_loss': 8.7654}},
                     round_stage_form_comparison=dict(state='PAIRED_RETROSPECTIVE_RESULTS',
                         feature_rule='OFFICIAL_PRIOR_ROUND_STAGE_OWN_T15_V1', independent_future_races=0,
                         history_lookback_days=14,
                         coverage={'paired_official_results': 1, 'private_result_weight': 9831},
                         scores={'candidate': {'goal': {'log_loss': 7.6543}}}))
        args = ['official-replay', '--repo', str(Path(__file__).resolve().parents[1]),
                '--day', exact['day'], '--index-commit', pin, '--compare-round-stage-form', '--round-history-days', '14']
        with (TemporaryDirectory() as temp, patch.object(official, 'run_official_replay', return_value=exact) as replay,
              patch.dict('os.environ', {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'test-key'})):
            with redirect_stderr(StringIO()):
                self.assertEqual(keirin_gorical.main(args), 2)
            replay.assert_not_called()
            path, output = Path(temp) / 'round-form.sealed.json', StringIO()
            with redirect_stdout(output):
                self.assertEqual(keirin_gorical.main(args + ['--sealed-round-stage-metrics', str(path)]), 0)
            replay.assert_called_once()
            self.assertTrue(replay.call_args.kwargs['compare_round_stage_form'])
            self.assertEqual(replay.call_args.kwargs['round_history_lookback_days'], 14)
            public = json.loads(output.getvalue())
            self.assertEqual(public['history_lookback_days'], 14)
            self.assertEqual(public['coverage']['paired_official_results'], 1)
            self.assertEqual(sha256(path.read_bytes()).hexdigest(), public['metrics_cipher_sha256'])
            check_score_metrics(path.read_bytes(), exact['day'], report_ref=public['evidence_sha256'],
                                scope=ROUND_STAGE_METRICS_SCOPE)
        self.assertNotIn('scores', public)
        self.assertNotIn('private_result_weight', str(public))
        self.assertNotIn('7.6543', str(public))
        self.assertNotIn('8.7654', str(public))

    def test_recent_race_load_cli_seals_exact_scores_and_exposes_paired_directions(self):
        from race_ai.gorical.score_privacy import RECENT_RACE_LOAD_METRICS_SCOPE, check_score_metrics
        from scripts import keirin_gorical

        comparison = dict(
            state='PAIRED_RETROSPECTIVE_RESULTS', model_version='fixture-no-recent-race-load',
            feature_rule='OMIT_INITIAL_RESERVE_PENALTY_FOR_RECENT_OFFICIAL_STARTS_V1', independent_future_races=0,
            coverage=dict(candidate_inputs=2, candidate_forecasts=2, paired_official_results=2, timed_races=2,
                          paired_rider_starts_with_recent_race_load=5, private_result_weight=9831),
            scores=dict(current={'trifecta': {'races': 2, 'log_loss': 8.7654}},
                        candidate={'trifecta': {'races': 2, 'log_loss': 7.6543}}),
            timings=dict(current=dict(starts=4, absolute_error=3.25), candidate=dict(starts=4, absolute_error=4.5)),
        )
        exact = dict(scope=official.OFFICIAL_REPLAY, day='2026-12-01', archive_commit='a' * 40,
                     model_version='fixture', attempted=2, replayed_inputs=2, recent_race_load_comparison=comparison)
        args = ['official-replay', '--repo', str(Path(__file__).resolve().parents[1]),
                '--day', exact['day'], '--index-commit', exact['archive_commit'], '--compare-recent-race-load']
        with (TemporaryDirectory() as temp, patch.object(official, 'run_official_replay', return_value=exact) as replay,
              patch.dict('os.environ', {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'test-key'})):
            with redirect_stderr(StringIO()):
                self.assertEqual(keirin_gorical.main(args), 2)
            replay.assert_not_called()
            path, output = Path(temp) / 'recent-race-load.sealed.json', StringIO()
            with redirect_stdout(output):
                self.assertEqual(keirin_gorical.main(args + ['--sealed-recent-race-load-metrics', str(path)]), 0)
            self.assertTrue(replay.call_args.kwargs['compare_recent_race_load'])
            public = json.loads(output.getvalue())
            self.assertEqual(public['recent_race_load_comparison']['directions'],
                             dict(trifecta_log_loss='LOWER', official_half_lap_mae='HIGHER'))
            self.assertEqual(sha256(path.read_bytes()).hexdigest(), public['metrics_cipher_sha256'])
            check_score_metrics(path.read_bytes(), exact['day'], report_ref=public['evidence_sha256'],
                                scope=RECENT_RACE_LOAD_METRICS_SCOPE)
        for private_value in ('scores', 'private_result_weight', '7.6543', '8.7654', 'absolute_error'):
            self.assertNotIn(private_value, str(public))

    def test_acceleration_crossings_cli_seals_metrics_without_public_values(self):
        from race_ai.gorical.model import ACCELERATION_CROSSINGS_VERSION, MODEL_VERSION
        from race_ai.gorical.score_privacy import ACCELERATION_CROSSINGS_METRICS_SCOPE, check_score_metrics
        from scripts import keirin_gorical

        comparison = dict(
            state='PAIRED_RETROSPECTIVE_RESULTS', model_version=ACCELERATION_CROSSINGS_VERSION,
            feature_rule=official.ACCELERATION_CROSSINGS_RULE, independent_future_races=0,
            coverage=dict(candidate_inputs=2, candidate_forecasts=2, paired_official_results=2, timed_races=2,
                          acceleration_aware_rider_steps=15, acceleration_eligible_rider_steps=20,
                          races_with_acceleration_aware_crossings=1, private_result_weight=9831),
            scores=dict(current={'trifecta': {'races': 2, 'log_loss': 8.7654}},
                        candidate={'trifecta': {'races': 2, 'log_loss': 7.6543}}),
            timings=dict(current=dict(starts=5, absolute_error=3.25, squared_error=4.9, inside_80=3),
                         candidate=dict(starts=5, absolute_error=4.5, squared_error=5.5, inside_80=4)),
        )
        exact = dict(scope=official.OFFICIAL_REPLAY, day='2026-12-01',
                     archive_commit=official.ACCELERATION_CROSSINGS_ARCHIVE, model_version=MODEL_VERSION,
                     attempted=2, replayed_inputs=2, acceleration_crossings_comparison=comparison)
        args = ['official-replay', '--repo', str(Path(__file__).resolve().parents[1]), '--day', exact['day'],
                '--index-commit', exact['archive_commit'], '--compare-acceleration-crossings']
        with (TemporaryDirectory() as temp, patch.object(official, 'run_official_replay', return_value=exact) as replay,
              patch.dict('os.environ', {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'test-key'})):
            with redirect_stderr(StringIO()):
                self.assertEqual(keirin_gorical.main(args), 2)
            replay.assert_not_called()
            path, output = Path(temp) / 'acceleration-crossings.sealed.json', StringIO()
            with redirect_stdout(output):
                self.assertEqual(keirin_gorical.main(args + ['--sealed-acceleration-crossings-metrics', str(path)]), 0)
            self.assertTrue(replay.call_args.kwargs['compare_acceleration_crossings'])
            public = json.loads(output.getvalue())
            self.assertEqual(public['acceleration_crossings_comparison']['directions'],
                             dict(trifecta_log_loss='LOWER', official_half_lap_mae='HIGHER',
                                  official_half_lap_rmse='HIGHER', official_half_lap_interval_80_gap='LOWER'))
            self.assertEqual(sha256(path.read_bytes()).hexdigest(), public['metrics_cipher_sha256'])
            check_score_metrics(path.read_bytes(), exact['day'], report_ref=public['evidence_sha256'],
                                scope=ACCELERATION_CROSSINGS_METRICS_SCOPE)
        for private_value in ('scores', 'private_result_weight', '7.6543', '8.7654', 'absolute_error'):
            self.assertNotIn(private_value, str(public))

    def test_meeting_day_history_uses_the_saved_result_original_not_a_different_retained_result(self):
        original_sha, revision_sha = 'b' * 64, 'c' * 64
        row = dict(self.history_row, source_original_evidence_sha256=original_sha,
                   result_revision_evidence_sha256=revision_sha)
        prior_original = {'evidence_sha256': original_sha}
        prior_result = {'evidence_sha256': revision_sha}
        store = SimpleNamespace(index={'originals': {row['race_id']: prior_original},
                                       'results': {row['race_id']: [prior_result]}}, read=Mock())
        reader = SimpleNamespace(_store=Mock(return_value=store))
        store.read.side_effect = [dict(original_evidence_sha256='d' * 64)]
        self.assertIsNone(official._prior_meeting_day(row, reader, b'fixture', {}))
        store.read.assert_called_once_with(prior_result, b'fixture')

    def test_meeting_day_history_archive_failure_is_neither_missing_data_nor_cached(self):
        from race_ai.keirin_nationwide_cipher_history import GitCipherArchiveError

        row = dict(self.history_row, source_original_evidence_sha256='b' * 64,
                   result_revision_evidence_sha256='c' * 64)
        cache = {}
        for error in (GitCipherArchiveError('ARCHIVE_BLOB_READ_UNAVAILABLE'), OSError()):
            with self.subTest(error=error), self.assertRaises(type(error)):
                reader = SimpleNamespace(_store=Mock(side_effect=error))
                official._prior_meeting_day(row, reader, b'fixture', cache)
        self.assertFalse(cache)

    def test_meeting_day_copy_joins_exact_originals_and_caches_prior_by_revision(self):
        from race_ai.gorical import meeting_day

        original_sha, revision_sha = 'b' * 64, 'c' * 64
        prior = dict(self.history_row, source_original_evidence_sha256=original_sha,
                     result_revision_evidence_sha256=revision_sha)
        target_payload = {'producer_run_id': '42'}
        inputs = official.OfficialInputs(self.inputs.card, self.inputs.history,
            dict(target=self.row, payload=target_payload, history_args=dict(history_records=[prior])))
        before = deepcopy(inputs)
        original_meta = {'evidence_sha256': original_sha}
        result_meta = {'evidence_sha256': revision_sha}
        prior_payload = object()
        result = dict(original_evidence_sha256=original_sha, origin_packets={'producer': 'prior-producer'})
        store = SimpleNamespace(index={'originals': {prior['race_id']: original_meta},
                                       'results': {prior['race_id']: [result_meta]}},
                                read=Mock(side_effect=[result, prior_payload]))
        reader, cache = SimpleNamespace(_store=Mock(return_value=store)), {}
        with patch.object(meeting_day, 'verified_scheduled_meeting_day', side_effect=[2, 3, 2]) as verify:
            options = dict(reader=reader, private_pem=b'fixture', cache=cache,
                           producer_packets={'42': {'producer': 'target-producer'}})
            projected = official._with_meeting_day_form(inputs, self.meta, **options)
            self.assertEqual(official._with_meeting_day_form(inputs, self.meta, **options), projected)
        self.assertEqual(inputs, before)
        reader._store.assert_called_once_with(prior['day'])
        self.assertEqual([call.args for call in verify.call_args_list], [
            (target_payload, self.meta, 'target-producer'), (prior_payload, original_meta, 'prior-producer'),
            (target_payload, self.meta, 'target-producer'),
        ])
        card, history, day, support = projected
        self.assertEqual((card['context']['meeting_day'], history[0]['context']['meeting_day'], day), (2, 3, 2))
        self.assertEqual(support['rider_starts_with_meeting_day_history'], 3)

    def test_profile_finish_uses_the_same_admitted_original_and_maps_the_individual_identity(self):
        from research.chatgpt_dt_r1 import official_personal_history as profiles

        target = dict(self.row, riders=[dict(row, identity_key=f'{row["car"]:064x}') for row in self.row['riders']])
        original = dict(status='fixture-original')
        source = official.OfficialInputs(self.inputs.card, self.inputs.history, dict(target=target, original=original))
        event = dict(identity_key=target['riders'][0]['identity_key'], race_id='202611162801',
                     rank=2, field_size=7, source_sha256='d' * 64, published_at='2026-11-16T12:30:00Z')
        proved = dict(policy=profiles.POLICY, status=profiles.READY, proof_sha256='a' * 64, events=[event])
        with patch.object(profiles, 'profile_finishes', return_value=proved) as select:
            evidence, status = official._profile_finish_evidence(source)
        select.assert_called_once_with(original, target, prediction_at=self.as_of)
        self.assertEqual(status, profiles.READY)
        self.assertEqual(evidence, {'proof_sha256': 'a' * 64,
                                   'events': [dict({k: v for k, v in event.items() if k != 'identity_key'}, car=1)]})
        self.assertIn('identity_key', event)

    def test_personal_finish_pairs_only_when_novel_evidence_affects_the_forecast(self):
        packet = {'proof_sha256': 'a' * 64, 'events': [{}]}
        for used, state in ((1, 'PAIRED_RETROSPECTIVE_RESULTS'), (0, 'HOLD_NO_CANDIDATE_FORECASTS')):
            with self.subTest(used=used), patch.object(official, '_profile_finish_evidence',
                                                       return_value=(packet, 'READY'), create=True):
                report, forecast, _, _ = self._run(compare=False, profile_uses=used, compare_profile_finish_form=True)
            comparison = report['profile_finish_form_comparison']
            self.assertEqual(comparison['coverage']['candidate_inputs'], 1)
            self.assertEqual(comparison['coverage']['paired_official_results'], used)
            self.assertEqual(comparison['state'], state)
            self.assertEqual(forecast[0], forecast[1])

    def test_personal_finish_without_authenticated_profile_never_runs_the_candidate(self):
        with patch.object(official, '_profile_finish_evidence', return_value=(None, 'NO_AUTHENTICATED_PROFILE'), create=True):
            report, forecast, _, _ = self._run(compare=False, compare_profile_finish_form=True)
        comparison = report['profile_finish_form_comparison']
        self.assertEqual(comparison['profile_source_states'], {'NO_AUTHENTICATED_PROFILE': 1})
        self.assertEqual(comparison['coverage']['candidate_inputs'], 0)
        self.assertEqual(len(forecast), 1)

    def test_ready_inputs_without_official_result_are_reported_separately(self):
        report, calls, outcomes, _ = self._run(result=False)
        self.assertEqual(len(calls), 2)
        self.assertEqual(outcomes, [])
        compared = report['cutoff_time_band_comparison']
        self.assertEqual(compared['state'], 'HOLD_NO_PAIRED_OFFICIAL_RESULTS')
        self.assertEqual(compared['coverage']['candidate_forecasts'], 1)
        self.assertEqual(compared['coverage']['candidate_official_result_held'], 1)


    def test_half_lap_uses_only_same_official_revision_and_aggregates(self):
        self.inputs.card['context']['lap_m'] = 400
        default, _, _, _ = self._run(compare=False)
        self.assertNotIn('official_half_lap_verification', default)
        report, _, _, _ = self._run(compare=True, verify_half_lap=True)
        self.assertEqual(report['scores'], default['scores'])
        self.assertEqual(report['cutoff_time_band_comparison']['coverage']['paired_official_results'], 1)
        half_lap = report['official_half_lap_verification']
        self.assertEqual(half_lap['coverage']['matched_rider_starts'], 2)
        self.assertEqual(half_lap['coverage']['missing_official_rider_times'], 1)
        self.assertAlmostEqual(half_lap['mean_absolute_error_seconds'], 1.5)
        self.assertAlmostEqual(half_lap['mean_error_seconds'], -0.5)
        self.assertAlmostEqual(half_lap['empirical_80pct_interval_coverage'], 0.5)
        self.assertNotIn(self.row['race_id'], str(half_lap))
        corrected, _, _, _ = self._run(compare=False, verify_half_lap=True, corrected=True)
        self.assertEqual(corrected['official_half_lap_verification']['coverage']['timing_revision_held'], 1)
        self.assertEqual(corrected['official_half_lap_verification']['coverage']['matched_rider_starts'], 0)

    def test_missing_geometry_keeps_the_order_score_and_holds_timing(self):
        report, _, _, _ = self._run(compare=False, verify_half_lap=True)
        self.assertTrue(report['scores'])
        half_lap = report['official_half_lap_verification']
        self.assertEqual(half_lap['coverage']['geometry_missing'], 1)
        self.assertEqual(half_lap['coverage']['matched_rider_starts'], 0)


    def _programmed_inputs(self):
        detail_header = dict(resultCd=0, C0201data=dict(
            selRaceNo=1, txtEventDate='2026/12/01', kyori='2025', syukai='5'))
        detail = ('<html><body><script>var jsonData = {}; jsonData["SC0201"] = ' + json.dumps(detail_header)
                  + ';</script><script src="/sp/static/js/SC0201_v.js"></script></body></html>').encode()
        source_sha = sha256(detail).hexdigest()
        source_at = '2026-12-01T00:20:00+00:00'
        snapshot = dict(race_id=self.row['race_id'], published_cutoff_at=self.row['cutoff_at'], as_of=source_at,
                        cutoff_source=dict(captured_at=source_at, bytes_sha256=source_sha))
        target = dict(self.row, source_sha256=source_sha)
        proof = dict(state='GITHUB_PRE_CUTOFF_ORIGIN_VERIFIED', race_id=self.row['race_id'],
                     official_cutoff_at=self.row['cutoff_at'], latest_server_evidence_at=self.row['source_verified_at'])
        payload = dict(race_id=self.row['race_id'], snapshot=snapshot, baseline_arguments=dict(
            card_arguments=dict(detail_raw=detail, detail_sha256=source_sha, detail_observed_at=source_at)))
        card = dict(self.inputs.card, context={'venue': '28', 'lap_m': 400, 'straight_m': 55})
        return official.OfficialInputs(card, self.inputs.history,
            dict(target=target, payload=payload, original=dict(snapshot=snapshot,
                 origin_receipts={'baseline_origin': proof})))

    def test_programmed_motion_joins_exact_distance_and_same_result_times_for_both_arms(self):
        inputs = self._programmed_inputs()
        report, calls, outcomes, _ = self._run(compare=False, inputs=inputs, compare_programmed_motion=True)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(outcomes[0], outcomes[1])
        comparison = report['programmed_motion_comparison']
        self.assertEqual(comparison['model_version'], 'gorical-programmed-motion-v1')
        self.assertEqual(comparison['coverage']['timed_races'], 1)
        self.assertEqual(comparison['coverage']['paired_official_results'], 1)
        self.assertEqual(comparison['timings']['current']['starts'], 2)
        self.assertAlmostEqual(comparison['timings']['current']['absolute_error'], 3.0)
        self.assertAlmostEqual(comparison['timings']['candidate']['absolute_error'], 4.0)
        self.assertNotIn(self.row['race_id'], json.dumps(comparison))
        self.assertNotIn('official_half_lap_verification', report)

    def test_programmed_motion_does_not_pair_wrong_timing_revision_or_unbound_distance(self):
        inputs = self._programmed_inputs()
        corrected, _, _, _ = self._run(compare=False, inputs=inputs, corrected=True, compare_programmed_motion=True)
        comparison = corrected['programmed_motion_comparison']
        self.assertEqual(comparison['coverage']['paired_official_results'], 1)
        self.assertEqual(comparison['coverage']['timed_races'], 0)
        self.assertEqual(comparison['timings']['current']['starts'], 0)
        inputs.comparison_args['target']['source_sha256'] = '0' * 64
        held, calls, _, _ = self._run(compare=False, inputs=inputs, compare_programmed_motion=True)
        comparison = held['programmed_motion_comparison']
        self.assertEqual(len(calls), 1)
        self.assertEqual(comparison['coverage']['candidate_forecasts'], 0)
        self.assertEqual(comparison['source_holds'], {'OFFICIAL_SOURCE_BINDING': 1})
