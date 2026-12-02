import math
import unittest
from unittest.mock import patch

from race_ai.gorical.model import SimulationConfig, predict
from race_ai.gorical.replay import (
    ARCHIVE_SCOPE,
    archived_card,
    evaluation_cases,
    paired_day_interval,
    race_metrics,
    run_replay,
)


def archived(day, *, race_number=1, official=False, result_status='COMPLETE'):
    race_id = day.replace('-', '') + f'24{race_number:02}'
    riders = [
        dict(car=car, identity_key=str(car) * 64, identity_usable=True, competition_points=110 - car,
             age=30, style='NIGE', official_registration_id=f'01200{car}' if official else None)
        for car in range(1, 8)
    ]
    return dict(
        race_id=race_id, day=day, venue_code='24', race_type='A予選', race_class='A12',
        field_supported=True, field_size=7, riders=riders, lines_known=True, line_groups=[[1, 2], [3, 4, 5], [6, 7]],
        finish=list(range(1, 8)), result_status=result_status,
        result_rows=[dict(car=2, sb_mark='SB'), dict(car=3, sb_mark='S')],
        archived_weather=dict(wind_speed=12),
    )


class GoricalReplayTests(unittest.TestCase):
    def test_archive_projection_separates_card_and_result_and_excludes_unverified_target_features(self):
        target, result = archived_card(archived('2026-11-02', official=True))
        self.assertEqual(target['scope'], ARCHIVE_SCOPE)
        self.assertNotIn('finish', target)
        self.assertNotIn('back_leader', target)
        self.assertNotIn('lines', target)
        self.assertNotIn('pre_rating', target['entrants'][0])
        self.assertNotIn('wind_mps', target['context'])
        self.assertTrue(target['entrants'][0]['rider_id'].startswith('archive:'))
        self.assertEqual(result['back_leader'], 2)
        self.assertEqual(result['available_at'], '2026-11-03T00:00:00+09:00')

    def test_training_window_never_uses_same_day_next_day_or_target_labels(self):
        rows = [
            archived('2026-10-31'), archived('2026-11-01'), archived('2026-11-02'),
            archived('2026-11-02', race_number=2), archived('2026-11-03'),
        ]
        for day, target, finish, back, earlier in evaluation_cases(rows, '2026-11-02', '2026-11-02'):
            self.assertEqual(day, '2026-11-02')
            self.assertEqual(finish, list(range(1, 8)))
            self.assertEqual(back, 2)
            self.assertEqual([r['race_id'] for r in earlier], ['202610312401'])
            self.assertNotIn(target['race_id'], {r['race_id'] for r in earlier})

    def test_ties_ambiguous_back_and_ineligible_identity_are_preserved_as_missing(self):
        row = archived('2026-11-02')
        row['result_rows'].append(dict(car=4, sb_mark='B'))
        _, result = archived_card(row)
        self.assertIsNone(result['back_leader'])
        row['result_status'] = 'DEAD_HEAT'
        target, result = archived_card(row)
        self.assertEqual(len(target['entrants']), 7)
        self.assertIsNone(result)
        row['riders'][0]['identity_usable'] = False
        target, _ = archived_card(row)
        self.assertTrue(target['entrants'][0]['rider_id'].startswith('race:'))

    def test_metrics_use_declared_probability_space_and_fixed_zero_smoothing(self):
        distribution = {'1-2-3': 0.0, '1-3-2': 0.6, '3-2-1': 0.4}
        report = race_metrics(distribution, (1, 2, 3))
        self.assertEqual((report['hit1'], report['hit4']), (0, 1))
        self.assertAlmostEqual(report['log_loss'], -math.log(1e-6 / 3))
        self.assertAlmostEqual(report['brier'], 1+.6**2+.4**2, places=4)
        self.assertAlmostEqual(report['confidence'], .6 * (1-1e-6)+1e-6/3)

    def test_paired_interval_clusters_by_day(self):
        self.assertIsNone(paired_day_interval({'one': [(1.0, .3)]}))
        interval = paired_day_interval({'one': [(1.0, .8)]*3, 'two': [(2.0, 1.8)]*4})
        self.assertAlmostEqual(interval[0], .2)
        self.assertAlmostEqual(interval[1], .2)

    def test_research_replay_reports_ability_trend_coverage_only_for_enrolled_arm(self):
        rows = [archived(day) for day in ('2026-09-10', '2026-09-17', '2026-10-04',
                                          '2026-10-17', '2026-11-02')]
        for row in rows[:2]:
            row['finish'] = list(reversed(row['finish']))
        audit = dict(dataset_sha256='0' * 64, sources=[], unique_races=5, observed_days=5,
                     first_day=rows[0]['day'], last_day=rows[-1]['day'], line_statuses={},
                     fields={}, result_statuses={}, ambiguous_identity_riders=0)
        options = dict(first='2026-11-02', last='2026-11-02', predict=predict,
                       config=SimulationConfig(trials=16, max_trials=16))
        with patch('race_ai.gorical.replay.load_archives', return_value=(rows, audit)):
            plain = run_replay([], **options)
            report = run_replay([], **options, alternatives={
                'damped_ability_trend': SimulationConfig(trials=16, max_trials=16, ability_trend=True)})
        self.assertNotIn('ability_trend_by_arm', plain['coverage'])
        self.assertEqual(report['coverage']['ability_trend_by_arm'], {
            'damped_ability_trend': dict(eligible_rider_starts=7, adjusted_rider_starts=6,
                                         races_with_eligible_riders=1, races_with_adjustment=1)})
        self.assertEqual(plain['scores']['dynamic'], report['scores']['dynamic'])
