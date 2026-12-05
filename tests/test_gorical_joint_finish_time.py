from decimal import Decimal
import unittest

import numpy as np

from race_ai.gorical import joint_finish_time, model


class JointMotionTests(unittest.TestCase):
    def test_switching_trial_pairs_preserves_marginals_not_joint(self):
        finish = np.array([[1, 2], [2, 1], [1, 2], [2, 1]])
        times = np.array([[10, 11], [11, 10], [10, 11], [11, 10]])
        self.assertEqual(model._joint_finish_time((1, 2), finish, times),
                         dict(same_trial=1., factorized_exacta_timing=.5))
        self.assertEqual(model._joint_finish_time((1, 2), finish, times[::-1]),
                         dict(same_trial=0., factorized_exacta_timing=.5))

    def test_opt_in_preserves_default_trajectory_and_output(self):
        card = dict(race_id='202612022801', cutoff_at='2026-12-02T00:48:00Z',
                    inputs_as_of='2026-12-02T00:33:00Z', context={'lap_m': 400},
                    entrants=[dict(number=car, rider_id=str(car)) for car in range(1, 8)])
        kwargs = dict(seed=611, config=model.SimulationConfig(trials=64, max_trials=64),
                      include_half_lap_times=True)
        baseline = model.predict(card, [], **kwargs)
        replay = model.predict(card, [], include_joint_finish_time=True, **kwargs)
        paired = replay.pop('joint_finish_time')
        del replay['simulation']['elapsed_seconds'], baseline['simulation']['elapsed_seconds']
        self.assertEqual(replay, baseline)
        self.assertTrue(all(0 <= p <= 1 for p in paired.values()))
        with self.assertRaises(ValueError):
            model.predict(card, [], seed=611, include_joint_finish_time=True)
        sampled = model.predict(card, [], _include_joint_finish_samples=True, **kwargs)
        cars, top2, timing = sampled.pop('_joint_finish_samples')
        del sampled['simulation']['elapsed_seconds']
        self.assertEqual(sampled, baseline)
        self.assertEqual(cars, tuple(range(1, 8)))
        self.assertEqual(top2.shape, (64, 2))
        self.assertEqual(timing.shape, (64, 7))
        with self.assertRaises(ValueError):
            model.predict(card, [], seed=611, _include_joint_finish_samples=True)

    def test_interval_scores_both_arms_with_the_same_pair_and_timing_draws(self):
        top2 = np.array([[1, 2], [2, 1], [1, 2], [2, 1]])
        seconds = np.array([[11.6, 11.5, 11.9], [12., 11., 11.9],
                            [11.5, 11.6, 11.9], [12., 11., 11.9]])
        band = Decimal('-.1'), Decimal('.1')
        samples = (1, 2, 3), top2, seconds
        scored = joint_finish_time._interval_case_metrics(samples, (1, 2), band)
        reordered = joint_finish_time._interval_case_metrics((samples[0], top2, seconds[::-1]), (1, 2), band)
        self.assertEqual(scored['exacta_draws'], 2)
        self.assertEqual(scored['same_trial']['raw_mass'], .5)
        self.assertEqual(reordered['same_trial']['raw_mass'], 0.)
        self.assertEqual(scored['factorized_exacta_timing'], reordered['factorized_exacta_timing'])
        self.assertEqual(scored['factorized_exacta_timing']['raw_mass'], .25)
        self.assertLess(scored['same_trial']['log_loss'], scored['factorized_exacta_timing']['log_loss'])
        unsupported = joint_finish_time._interval_case_metrics(samples, (1, 3), band)
        self.assertEqual(unsupported['exacta_draws'], 0)
        self.assertEqual(unsupported['same_trial'], unsupported['factorized_exacta_timing'])
        self.assertEqual(unsupported['same_trial']['raw_mass'], 0.)


class JointOfficialLabelTests(unittest.TestCase):
    def test_native_display_step_ties_touch_missing_and_strict_sign(self):
        self.assertTrue(joint_finish_time._official_faster((1, 2), {1: (11.5, .1), 2: (12., .1)}))
        self.assertFalse(joint_finish_time._official_faster((1, 2), {1: (12., .1), 2: (11.5, .1)}))
        for times in ({1: (11.6, .1), 2: (11.8, .1)}, {1: (11.5, .1), 2: (11.5, .1)},
                      {1: (11.5, .1)}, {1: (11.5, .1), 2: (11.7, .2)}):
            with self.subTest(times=times):
                self.assertIsNone(joint_finish_time._official_faster((1, 2), times))

    def test_signed_interval_combines_native_display_units_and_keeps_touching_zero(self):
        observed = {1: (11.5, .1), 2: (11.7, .1)}
        self.assertEqual(joint_finish_time._official_interval((1, 2), observed),
                         (Decimal('-.4'), Decimal('0')))
        self.assertEqual(joint_finish_time._official_interval((2, 1), {1: (11.5, .1), 2: (11.7, .01)}),
                         (Decimal('.09'), Decimal('.31')))
        self.assertIsNone(joint_finish_time._official_interval((1, 3), observed))

    def test_exact_timing_revision_and_native_result_projection(self):
        from unittest.mock import patch
        from research.chatgpt_dt_r1 import official_history, official_phase_source_audit

        stamp = '2026-12-02T01:00:00Z'
        revision = dict(evidence_sha256='a' * 64, observed_at=stamp)
        row = dict(race_id='202612022801', cutoff_at='2026-12-02T00:48:00Z', result_at=stamp,
                   source_original_evidence_sha256='b' * 64, result_revision_evidence_sha256='a' * 64,
                   result_source_sha256='c' * 64, riders=[], result_rows=[])
        fixture_times = {1: (11.5, .1), 2: (12., .1)}
        with (patch.object(official_history, '_project_authenticated',
                           return_value=((row, None, None), {'raw_result': 'fixture'}, {})) as read,
              patch.object(official_phase_source_audit, 'verified_half_lap_measurements',
                           return_value=fixture_times) as timing):
            self.assertEqual(joint_finish_time._bound_official_timing('.', {}, [revision], row, b'fixture'),
                             fixture_times)
            read.assert_called_once_with('.', {}, revision, b'fixture')
            timing.assert_called_once_with('fixture', {})
            for invalid in ([], [revision, revision], [dict(revision, observed_at='2026-12-02T01:01:00Z')]):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'REVISION'):
                    joint_finish_time._bound_official_timing('.', {}, invalid, row, b'fixture')
            read.return_value = ((dict(row, result_rows=[{'rank': 2}]), None, None), {}, {})
            with self.assertRaisesRegex(ValueError, 'TIMING_BINDING'):
                joint_finish_time._bound_official_timing('.', {}, [revision], row, b'fixture')
            timing.assert_called_once()


class JointFinishStudyTests(unittest.TestCase):
    def test_counts_all_strict_matches_and_scores_only_unambiguous_timing(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        from race_ai import keirin_official_nationwide_records
        from race_ai.gorical.official import OfficialInputs

        date = '2026-12-02'
        cutoff = date + 'T00:48:00Z'
        result_at = date + 'T01:00:00Z'
        identities = ['20261202280' + str(i) for i in range(1, 6)]
        roster = [dict(number=car, rider_id=f'official:{car:06d}', pre_rating=None, style=None, age=None)
                  for car in range(1, 8)]
        originals = {race: dict(race_id=race, cutoff_at=cutoff, evidence_sha256='a' * 64) for race in identities}
        store = SimpleNamespace(index=dict(originals=originals, results={}))

        def source(_store, race, *, at, **_):
            return OfficialInputs(dict(race_id=race, cutoff_at=cutoff, inputs_as_of=at, entrants=roster,
                                       context={} if race.endswith('5') else {'lap_m': 400}), [])

        def read(_store, meta, _versions, _as_of):
            return dict(race_id=meta['race_id'], cutoff_at=cutoff, day=date, venue_code='28',
                        result_at=result_at, source_admission_status='ADMITTED',
                        result_admission_status='ADMITTED', official_result_authenticated=True,
                        source_original_evidence_sha256='a' * 64, result_revision_evidence_sha256='b' * 64,
                        riders=[dict(car=car, official_registration_id=f'{car:06d}', competition_points=None)
                                for car in range(1, 8)],
                        result_rows=[dict(car=car, rank=car, status='FINISHED') for car in range(1, 8)])

        def timing(_store, meta, _versions, _row, _key):
            case = meta['race_id'][-1]
            if case == '4':
                raise ValueError('wrong revision fixture')
            return {'1': {1: (11.5, .1), 2: (12., .1)},
                    '2': {1: (11.5, .1), 2: (11.7, .1)},
                    '3': {1: (11.5, .1)}}[case]

        reader = Mock()
        reader._latest.side_effect = read
        with (patch.object(keirin_official_nationwide_records, 'prefetch_original_sources'),
              patch.object(joint_finish_time, '_source_bundle', side_effect=source),
              patch.object(joint_finish_time, '_bound_official_timing', side_effect=timing),
              patch.object(joint_finish_time, 'predict', wraps=model.predict) as forecast):
            def read_after_forecasts(*args):
                self.assertEqual(forecast.call_count, 4)
                return read(*args)

            reader._latest.side_effect = read_after_forecasts
            config = model.SimulationConfig(trials=64, max_trials=64)
            counts, paired, evidence = joint_finish_time._pairs_for_day(store, reader, b'fixture', None, {}, None, config)
            self.assertEqual(forecast.call_count, 4)
            forecast.reset_mock()
            counts_interval, interval_rows, _ = joint_finish_time._pairs_for_day(
                store, reader, b'fixture', None, {}, None, config, timing_intervals=True)
        self.assertEqual(counts['strict_matches'], 5)
        self.assertEqual(counts['simulated'], 4)
        self.assertEqual(forecast.call_count, 4)
        for hold in ('ambiguous_top2_timing', 'missing_top2_timing', 'exact_timing_revision_held',
                     'geometry_or_forecast_held'):
            self.assertEqual(counts[hold], 1)
        self.assertEqual(counts['paired_outcomes'], 1)
        self.assertEqual(set(paired[0]), {'same_trial', 'factorized_exacta_timing'})
        self.assertEqual(len(evidence), 64)
        self.assertEqual(counts_interval['strict_matches'], 5)
        self.assertEqual(counts_interval['ambiguous_top2_timing'], 1)
        self.assertEqual(counts_interval['paired_outcomes'], 2)
        self.assertEqual(len(interval_rows), 2)
        self.assertEqual(set(interval_rows[0]), {'same_trial', 'factorized_exacta_timing', 'exacta_draws'})

    def test_rejects_outside_fixed_december_cohort(self):
        with self.assertRaisesRegex(ValueError, 'FIXED_ARCHIVE'):
            joint_finish_time.run_joint_finish_time('.', '2026-12-03', index_commit=joint_finish_time.ARCHIVE,
                                                   private_pem=b'fixture')

    def test_fixed_days_pool_metrics_without_public_score_values(self):
        from collections import Counter
        from types import SimpleNamespace
        from unittest.mock import patch

        from race_ai import keirin_github_evidence_client, keirin_official_nationwide_records
        from research.chatgpt_dt_r1 import official_history, venues

        scores = {
            arm: joint_finish_time.race_metrics({'1': mass, '2': 1 - mass}, [1], top_k=1)
            for arm, mass in (('same_trial', .8), ('factorized_exacta_timing', .4))
        }
        pin = joint_finish_time.ARCHIVE
        with (patch.object(keirin_official_nationwide_records, 'RecordStore',
                           return_value=SimpleNamespace(head=pin)) as store,
              patch.object(keirin_github_evidence_client, 'GitHubEvidenceClient'),
              patch.object(official_history, 'OfficialHistory'),
              patch.object(venues.VenueStore, 'load'),
              patch.object(joint_finish_time, '_pairs_for_day',
                           return_value=(Counter(strict_matches=2, paired_outcomes=1), [scores], 'a' * 64))):
            public, private = joint_finish_time.run_joint_finish_time(
                '.', joint_finish_time.DAYS[0], index_commit=pin, private_pem=b'fixture')
        self.assertEqual([call.args[1] for call in store.call_args_list], list(joint_finish_time.DAYS))
        self.assertEqual(public['counts']['strict_matches'], 8)
        self.assertEqual(public['counts']['paired_outcomes'], 4)
        self.assertEqual(public['state'], 'SCORED_RESEARCH_ONLY')
        self.assertEqual(public['timing_comparison'], 'SAME_TRIAL_FAVORED')
        self.assertEqual(public['independent_future_races'], 0)
        self.assertNotIn('log_loss', repr(public))
        self.assertEqual(private['scores']['same_trial']['races'], 4)
        self.assertLess(private['same_trial_minus_factorized_log_loss_ci95'][1], 0)

    def test_interval_mode_keeps_mass_and_support_scores_owner_only(self):
        from collections import Counter
        from types import SimpleNamespace
        from unittest.mock import patch

        from race_ai import keirin_github_evidence_client, keirin_official_nationwide_records
        from research.chatgpt_dt_r1 import official_history, venues

        identical = dict(raw_mass=0., log_loss=4.)
        rows = [
            dict(exacta_draws=3, same_trial=dict(raw_mass=.4, log_loss=1.),
                 factorized_exacta_timing=dict(raw_mass=.2, log_loss=2.)),
            dict(exacta_draws=0, same_trial=identical, factorized_exacta_timing=identical),
        ]
        counts = Counter(strict_matches=2, paired_outcomes=2, ambiguous_top2_timing=1)
        pin = joint_finish_time.ARCHIVE
        with (patch.object(keirin_official_nationwide_records, 'RecordStore',
                           return_value=SimpleNamespace(head=pin)),
              patch.object(keirin_github_evidence_client, 'GitHubEvidenceClient'),
              patch.object(official_history, 'OfficialHistory'),
              patch.object(venues.VenueStore, 'load'),
              patch.object(joint_finish_time, '_pairs_for_day', return_value=(counts, rows, 'a' * 64)) as evaluate):
            public, private = joint_finish_time.run_joint_finish_time(
                '.', joint_finish_time.DAYS[0], index_commit=pin, private_pem=b'fixture', timing_intervals=True)
        self.assertTrue(all(call.kwargs['timing_intervals'] for call in evaluate.call_args_list))
        self.assertEqual(public['schema'], joint_finish_time.INTERVAL_PUBLIC_SCHEMA)
        self.assertEqual(public['counts']['paired_outcomes'], 8)
        self.assertEqual(public['counts']['ambiguous_top2_timing'], 4)
        self.assertEqual(public['timing_comparison'], 'SAME_TRIAL_FAVORED')
        self.assertNotIn('log_loss', repr(public))
        self.assertNotIn('support', repr(public))
        self.assertEqual(private['zero_exacta_support_races'], 4)
        self.assertEqual(private['scores']['same_trial'], dict(races=8, mean_log_loss=2.5, zero_raw_mass_races=4))
