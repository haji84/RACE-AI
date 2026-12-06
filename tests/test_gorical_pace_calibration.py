from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from race_ai.gorical import pace_calibration as pace
from research.chatgpt_dt_r1.venues import VenueStore


def _rolling_source(day, count, *, late=False):
    prefix = day.replace('-', '')
    venues = ('11', '12', '13', '21')
    ids = [f'{prefix}{venues[i // 12]}{i % 12 + 1:02}' for i in range(count)]
    observed = '2026-12-05T23:59:59+09:00' if late else f'{day}T13:00:00+09:00'
    return SimpleNamespace(head='a' * 40, index={
        'originals': {rid: {'cutoff_at': f'{day}T12:00:00+09:00'} for rid in ids},
        'results': {rid: [{'observed_at': observed}] for rid in ids},
    })


class PaceStudyTests(unittest.TestCase):
    def setUp(self):
        self.plan = pace.study_plan('2026-11-26', 'a' * 40, 'b' * 40,
                                   now=datetime(2026, 12, 2, tzinfo=timezone.utc))

    def test_plan_freezes_temporally_ordered_disjoint_cohorts(self):
        self.assertEqual(self.plan['fit_results_before'], '2026-11-27T00:00:00+09:00')
        self.assertEqual(self.plan['evaluation_days'], ['2026-11-27', '2026-11-28', '2026-11-29', '2026-11-30'])
        self.assertEqual(self.plan['evaluation_results_before'], '2026-12-01T00:00:00+09:00')
        with self.assertRaises(ValueError):
            pace.study_plan('2026-11-26', 'a' * 40, 'b' * 40,
                            now=datetime(2026, 11, 30, tzinfo=timezone.utc))

    def test_rolling_plan_selects_latest_closed_jst_dates(self):
        from race_ai import keirin_official_nationwide_records as records

        at = datetime.fromisoformat('2026-12-01T15:00:00+00:00')
        calls = []

        def load(_, day, *, index_commit):
            self.assertEqual(index_commit, 'a' * 40)
            calls.append(day)
            return _rolling_source(day, 40)

        geometry = VenueStore.from_records([
            dict(venue_code=code, name=code, source_url='https://example.test/venue',
                 source_sha256='c' * 64, retrieved_at='2026-11-27T02:45:00+00:00', circumference_m=400)
            for code in ('11', '12', '13', '21')
        ])
        with (patch.object(records, 'RecordStore', side_effect=load),
              patch.object(VenueStore, 'load', return_value=geometry),
              patch.object(geometry, 'features', wraps=geometry.features) as features):
            outcome = pace.rolling_study_plan('.', 'a' * 40, 'b' * 40, now=at)
        self.assertEqual(calls, ['2026-11-27', '2026-11-28', '2026-11-29', '2026-11-30', '2026-12-01'])
        self.assertEqual(outcome['state'], 'READY_FOR_AUTHENTICATED_FIT')
        self.assertEqual(outcome['plan']['evaluation_results_before'], '2026-12-02T00:00:00+09:00')
        self.assertEqual(outcome['training_races_upper_bound'], 24)
        self.assertEqual(outcome['evaluation_races_upper_bound'], 144)
        self.assertEqual(outcome['training_geometry_races_upper_bound'], 24)
        self.assertEqual(outcome['evaluation_geometry_races_upper_bound'], 144)
        features.assert_any_call('11', '2026-11-27', '2026-11-27T02:45:00+00:00')
        with patch.object(records, 'RecordStore', side_effect=lambda _, day, **_kw:
                          _rolling_source(day, 40, late=day == '2026-12-01')):
            held = pace.rolling_study_plan('.', 'a' * 40, 'b' * 40, now=at)
        self.assertEqual(held['state'], 'HELD_INDEXED_EVALUATION_COVERAGE')
        self.assertEqual(held['evaluation_races_upper_bound'], 108)
        self.assertEqual(held['indexed_evaluation_days'], 3)

        with patch.object(records, 'RecordStore', side_effect=lambda _, day, **_kw:
                          _rolling_source(day, 7 if day == '2026-11-27' else 40)):
            held = pace.rolling_study_plan('.', 'a' * 40, 'b' * 40, now=at)
        self.assertEqual(held['state'], 'HELD_INDEXED_TRAINING_COVERAGE')

    def test_known_fixture_cannot_supply_earlier_closed_fit_day(self):
        from race_ai import keirin_official_nationwide_records as records

        counts = {'2026-11-27': 23, '2026-11-28': 36, '2026-11-29': 36, '2026-11-30': 30, '2026-12-01': 20}
        at = datetime.fromisoformat('2026-12-01T15:00:00+00:00')
        with patch.object(records, 'RecordStore', side_effect=lambda _, day, **kwargs:
                          _rolling_source(day, counts[day])):
            held = pace.rolling_study_plan('.', 'a' * 40, 'b' * 40, now=at)
        self.assertEqual(held['state'], 'HELD_TRAINING_GEOMETRY')
        self.assertEqual(held['training_races_upper_bound'], 23)
        self.assertEqual(held['training_geometry_races_upper_bound'], 0)
        self.assertEqual(held['evaluation_races_upper_bound'], 122)
        self.assertEqual(held['evaluation_geometry_races_upper_bound'], 122)

    def test_evaluation_requires_geometry_on_every_jst_day_even_above_race_threshold(self):
        from race_ai import keirin_official_nationwide_records as records

        at = datetime.fromisoformat('2026-12-01T15:00:00+00:00')
        geometry = Mock()
        geometry.features.side_effect = lambda venue, day, at: {
            'venue_circumference_m': None if day == '2026-11-29' else 400,
        }
        with (patch.object(records, 'RecordStore', side_effect=lambda _, day, **kwargs: _rolling_source(day, 40)),
              patch.object(VenueStore, 'load', return_value=geometry)):
            held = pace.rolling_study_plan('.', 'a' * 40, 'b' * 40, now=at)
        self.assertEqual(held['state'], 'HELD_EVALUATION_GEOMETRY')
        self.assertEqual(held['geometry_evaluation_days'], 3)
        self.assertEqual(held['evaluation_geometry_races_upper_bound'], 108)
        self.assertEqual(held['geometry_races_upper_bound_by_day']['2026-11-29'], 0)

    def test_scale_is_fit_from_earlier_data_with_hold_and_bounds(self):
        enough = dict(paired_races=10, measured_starts=70, simulated_seconds=840,
                      official_seconds=868)
        profile = pace.fit_profile(self.plan, enough)
        self.assertEqual(profile['state'], 'READY')
        self.assertGreater(profile['final_pace_scale'], 840 / 868)
        self.assertLess(profile['final_pace_scale'], 1)
        bounded = pace.fit_profile(self.plan, dict(enough, simulated_seconds=240))
        self.assertEqual(bounded['final_pace_scale'], 0.94)
        thin = pace.fit_profile(self.plan, dict(enough, paired_races=7))
        self.assertEqual(thin['state'], 'HELD_TRAINING_COVERAGE')
        self.assertIsNone(thin['final_pace_scale'])
        self.assertNotIn('simulated_to_official_ratio', thin['training'])
        self.assertNotIn('simulated_seconds', profile['training'])
        stable = pace.fit_profile(self.plan, dict(enough, simulated_seconds=868))
        self.assertEqual(stable['state'], 'NO_PARAMETER_CHANGE')
        with self.assertRaises(ValueError):
            pace.combine_reports(pace._seal(dict(thin, training=dict(
                thin['training'], simulated_to_official_ratio=0.9))), [])
        with self.assertRaises(ValueError):
            pace.combine_reports(pace._seal(dict(thin, training=dict(thin['training'], official_seconds=13))), [])

    def test_combines_only_complete_same_profile_reports(self):
        profile = pace.fit_profile(self.plan, dict(paired_races=10, measured_starts=70,
                                                   simulated_seconds=840, official_seconds=868))
        timings = {
            'current': pace._timing_totals([(1.0, False)] * 175),
            'candidate': pace._timing_totals([(0.5, True)] * 175),
        }
        def outcomes(log_loss):
            return {market: pace._outcome_totals([
                {'log_loss': log_loss, 'brier': 0.1, 'confidence': 0.8, 'hit1': 1, 'hit4': 1}
            ] * 25) for market in ('trifecta', 'back_leader')}
        reports = [
            pace._seal({'schema': pace.DAY_SCHEMA, 'day': day, 'profile_sha256': profile['evidence_sha256'],
                        'paired_races': 25, 'timings': timings,
                        'outcomes': {'current': outcomes(1.0), 'candidate': outcomes(0.9)}})
            for day in self.plan['evaluation_days']
        ]
        result = pace.combine_reports(profile, reports)
        self.assertEqual(result['state'], 'FUTURE_VALIDATION_REQUIRED')
        self.assertEqual(result['paired_races'], 100)
        self.assertEqual(result['paired_rider_starts'], 700)
        self.assertEqual(result['candidate_minus_current_mae_ci95_seconds'], [-0.5, -0.5])
        self.assertAlmostEqual(result['arms']['current']['scores']['trifecta']['ece_10_equal_width'], 0.2)
        valid_coverage = dict(attempted=30, simulated=28, indexed_result_held=1, source_held=1,
                              strict_official_result_held=3, strict_finish_held=1,
                              official_result_verification_held=1, official_timing_held=1)
        complete = [pace._seal(dict(report, coverage=valid_coverage)) for report in reports]
        self.assertEqual(pace.combine_reports(profile, complete)['paired_races_upper_bound'], 112)
        self.assertNotIn('paired_races_upper_bound', pace.combine_reports(profile, complete[1:]))
        bad_coverage = dict(valid_coverage, source_held=2)
        unaccounted = [pace._seal(dict(complete[0], coverage=bad_coverage)), *complete[1:]]
        self.assertNotIn('paired_races_upper_bound', pace.combine_reports(profile, unaccounted))
        self.assertEqual(pace.combine_reports(profile, reports[1:])['state'], 'HELD_EVALUATION_DAYS')
        with self.assertRaises(ValueError):
            pace.combine_reports(profile, reports + reports[:1])
        with self.assertRaises(ValueError):
            pace.combine_reports(profile, [dict(reports[0], paired_races=99), *reports[1:]])
        bad_arms = {'current': outcomes(1.0), 'candidate': outcomes(1.1)}
        worse = [pace._seal(dict(report, outcomes=bad_arms)) for report in reports]
        self.assertIn('TRIFECTA_LOG_LOSS_REGRESSION', pace.combine_reports(profile, worse)['reasons'])
        diagnostic = pace.study_plan('2026-11-26', 'a' * 40, 'b' * 40, last_day='2026-11-29')
        early_profile = pace.fit_profile(diagnostic, dict(
            paired_races=10, measured_starts=70, simulated_seconds=840, official_seconds=868))
        three = [pace._seal(dict(report, paired_races=35, profile_sha256=early_profile['evidence_sha256'],
                                outcomes={arm: {key: dict(metrics, races=35) for key, metrics in markets.items()}
                                          for arm, markets in report['outcomes'].items()}))
                 for report in reports[:3]]
        partial = pace.combine_reports(early_profile, three)
        self.assertEqual(partial['paired_races'], 105)
        self.assertEqual(partial['state'], 'HELD_PAIRED_EVALUATION_COVERAGE')


    def test_fit_only_forecasts_targets_with_a_result_indexed_strictly_before_freeze(self):
        from race_ai import keirin_github_evidence_client as github, keirin_official_nationwide_records as records
        from research.chatgpt_dt_r1 import official_history, venues

        race_ids = [f'20261126280{number}' for number in range(1, 6)]
        cutoff = '2026-11-26T02:00:00Z'
        originals = {race_id: {'race_id': race_id, 'cutoff_at': cutoff} for race_id in race_ids}
        versions = {
            race_ids[0]: [{'observed_at': '2026-11-26T14:59:59Z'}, {'observed_at': '2026-11-26T15:00:00Z'},
                          {'observed_at': '2026-11-26T15:00:01Z'}],
            race_ids[1]: [{'observed_at': '2026-11-26T15:00:00Z'}],
            race_ids[2]: [{'observed_at': '2026-11-26T15:00:01Z'}],
            race_ids[3]: [{'observed_at': cutoff}],
        }
        store = SimpleNamespace(index={'originals': originals, 'results': versions})
        reader, timed, forecasts = Mock(), Mock(), []
        reader.with_half_lap.return_value = timed

        def prepare(_, race_id, *, at, **_options):
            self.assertEqual(at, '2026-11-26T01:45:00+00:00')
            self.assertEqual(race_id, race_ids[0])
            return SimpleNamespace(card={'race_id': race_id, 'context': {'lap_m': 400}}, history=[])

        def predict(card, history, **options):
            self.assertFalse(history)
            self.assertTrue(options['include_half_lap_times'])
            forecasts.append(card['race_id'])
            return {'half_lap_times': {str(car): {'mean_seconds': 12} for car in (1, 2, 3)}}

        def truth(_store, meta, history, as_of):
            self.assertEqual(forecasts, [race_ids[0]])
            self.assertEqual(history, versions[race_ids[0]][:1])
            self.assertEqual(as_of.isoformat(), '2026-11-26T15:00:00+00:00')
            race_id = meta['race_id']
            return {
                'race_id': race_id, 'day': '2026-11-26', 'venue_code': '28', 'cutoff_at': cutoff,
                'source_admission_status': 'ADMITTED', 'result_admission_status': 'ADMITTED',
                'official_result_authenticated': True,
                'result_at': '2026-11-26T14:59:59Z',
                'riders': [{'car': car, 'official_registration_id': str(car), 'competition_points': 80}
                           for car in (1, 2, 3)],
                'result_rows': [{'car': car, 'rank': car, 'status': 'FINISHED', 'half_lap_seconds': 13}
                                for car in (1, 2, 3)],
            }

        timed._latest.side_effect = truth
        with (
            patch.object(records, 'RecordStore', return_value=store),
            patch.object(records, 'prefetch_original_sources') as prefetch,
            patch.object(official_history, 'OfficialHistory', return_value=reader),
            patch.object(github, 'GitHubEvidenceClient'),
            patch.object(venues.VenueStore, 'load'),
            patch.object(pace, '_source_bundle', side_effect=prepare),
            patch.object(pace, 'predict', side_effect=predict),
        ):
            fit = pace.run_fit('.', self.plan, b'fixture')
        prefetch.assert_called_once_with(store, [race_ids[0]])
        timed._latest.assert_called_once()
        self.assertEqual(fit['training']['paired_races'], 1)
        self.assertEqual(fit['training']['measured_starts'], 3)
        self.assertNotIn('official_seconds', fit['training'])
        self.assertEqual(fit['training']['coverage']['strict_official_result_held'], 4)
        self.assertEqual(fit['training']['coverage']['indexed_result_held'], 4)
        self.assertEqual(fit['training']['coverage']['attempted'], 5)
        self.assertEqual(fit['training']['coverage']['simulated'], 1)
        self.assertTrue(all(race_id not in str(fit) for race_id in race_ids))

    def test_distinguishes_unverified_results_from_authenticated_non_strict_finishes(self):
        from race_ai import keirin_github_evidence_client as github, keirin_official_nationwide_records as records
        from research.chatgpt_dt_r1 import official_history, venues

        race_id = '202611262801'
        store = SimpleNamespace(index={
            'originals': {race_id: {'cutoff_at': '2026-11-26T02:00:00Z'}},
            'results': {race_id: [{'observed_at': '2026-11-26T02:05:00Z'}]},
        })
        card = SimpleNamespace(card={'context': {'lap_m': 400}}, history=[])
        cases = (
            (official_history._HistoryHold('FIXTURE'), 'official_result_verification_held'),
            ({'result_rows': []}, 'strict_finish_held'),
        )
        for result, outcome in cases:
            with (
                self.subTest(outcome=outcome),
                patch.object(records, 'RecordStore', return_value=store),
                patch.object(records, 'prefetch_original_sources'),
                patch.object(official_history, 'OfficialHistory') as reader,
                patch.object(github, 'GitHubEvidenceClient'),
                patch.object(venues.VenueStore, 'load'),
                patch.object(pace, '_source_bundle', return_value=card),
                patch.object(pace, 'predict'),
                patch.object(pace, 'official_history_record', return_value=None),
            ):
                reader.return_value.with_half_lap.return_value._latest.side_effect = [result]
                samples, coverage = pace._day_samples('.', self.plan, self.plan['fit_day'], b'fixture')
                self.assertFalse(samples)
                self.assertEqual(coverage['strict_official_result_held'], 1)
                self.assertEqual(coverage[outcome], 1)
