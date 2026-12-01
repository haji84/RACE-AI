import unittest

from scripts.keirin_race_history_analysis import RiderLeadOutcomes, analyze_race


class RaceHistoryAnalysisTest(unittest.TestCase):
    def setUp(self):
        self.card = dict(race_id='202401017302', day='2024-01-01', input_sha256='a' * 64,
                         race_class='A3', meeting_grade='F2', race_type='general',
                         lines_known=True, line_groups=[[5, 1], [2, 4], [3]],
                         riders=[dict(car=n) for n in range(1, 6)])
        self.names = {1: '田村光昭', 2: '山中貴雄', 3: '眞鍋伸也', 4: '柴田昌樹', 5: '龍門慎太郎'}
        self.result = dict(self.card, result_rows=[
            dict(car=car, rank=rank, absence=False, cancelled=False, incident=False)
            for rank, car in enumerate((1, 2, 5, 4, 3), 1)
        ])
        self.result['finish'] = [1, 2, 5, 4, 3]

    def test_observed_lead_and_published_finish_are_both_retained(self):
        analysis = analyze_race(self.card, self.result, self.names, registered={5: '014550'},
                                recorded_b=5, corner_pair=(5, 1), visual_back=5, deciding_method='差')
        self.assertEqual(analysis['pace_events'], [
            {'kind': 'BACK_LEAD_RETAINED_AT_CORNER', 'cars': [5], 'source': 'reviewed_video'},
            {'kind': 'WINNER_DIFFERED_FROM_CORNER_LEADER', 'cars': [5, 1],
             'source': 'reviewed_video_and_result'},
        ])
        self.assertEqual(analysis['riders'][-1]['registration'], '014550')
        self.assertEqual(analysis['riders'][-1]['finish_rank'], 3)
        self.assertEqual(analysis['deciding_method'], '差')
        self.assertEqual(analysis['checkpoints']['GOAL']['cars'], [1, 2, 5, 4, 3])

    def test_missing_positions_and_absences_are_not_invented(self):
        rows = self.result['result_rows'][:-1] + [
            dict(car=3, rank=None, absence=True, cancelled=False, incident=False)
        ]
        analysis = analyze_race(self.card, dict(self.result, result_rows=rows), self.names, recorded_b=5)
        self.assertEqual(analysis['checkpoints']['FOURTH_CORNER']['state'], 'unobserved')
        self.assertEqual(analysis['pace_events'], [])
        self.assertFalse(analysis['riders'][2]['started'])
        self.assertEqual(analysis['checkpoints']['GOAL']['state'], 'conflicting')

    def test_shared_winner_and_conflicting_back_are_preserved(self):
        rows = [dict(row, rank=1) if row['car'] == 2 else row for row in self.result['result_rows']]
        analysis = analyze_race(self.card, dict(self.result, result_rows=rows), self.names,
                                recorded_b=5, visual_back=1, corner_pair=(5, 1), deciding_method='差')
        self.assertEqual(analysis['winners'], [1, 2])
        self.assertIsNone(analysis['deciding_method'])
        self.assertEqual(analysis['checkpoints']['FINAL_BACK']['state'], 'conflicting')
        self.assertEqual(analysis['pace_events'], [])

    def test_rejects_another_card_and_a_nonstarter_visual_claim(self):
        with self.assertRaisesRegex(ValueError, 'RACE_INPUT_MISMATCH'):
            analyze_race(self.card, dict(self.result, input_sha256='b' * 64), self.names)
        with self.assertRaisesRegex(ValueError, 'RACE_OBSERVATION_CARS'):
            analyze_race(self.card, self.result, self.names, corner_pair=(6, 1))

    def test_lead_outcome_features_only_use_matched_prior_days(self):
        history = RiderLeadOutcomes()
        self.assertEqual(history.features('2024-01-01', 'rider-a'), (0.0, 0.0))
        history.update_day('2024-01-01', [('rider-a', 'rider-b', 'rider-b'), ('rider-c', None, 'rider-c')])
        with self.assertRaisesRegex(ValueError, 'prior'):
            history.features('2024-01-01', 'rider-a')
        self.assertLess(history.features('2024-01-02', 'rider-a')[0], 0)
        self.assertGreater(history.features('2024-01-02', 'rider-b')[1], 0)
        self.assertEqual(history.features('2024-01-02', 'unseen'), (0.0, 0.0))

    def test_reviewed_actions_positions_and_line_roles_reach_later_forecast_features(self):
        from scripts.keirin_race_history_analysis import MOVEMENT_FEATURES, RiderMovementHistory

        registrations = {car: f'{car:06d}' for car in self.names}
        current = dict(self.card, line_groups=[[5, 1, 3], [2, 4]])
        account = analyze_race(current, self.result, self.names, registered=registrations, recorded_b=5,
                               report=dict(race_id=current['race_id'], day=current['day'], source_url='official',
                                           source_sha256='b' * 64,
                                           events=[dict(car=5, kind='KAMASHI', phase='BELL'),
                                                   dict(car=2, kind='TSUPPARI', phase=None)]))
        review = dict(race_id=current['race_id'], day=current['day'],
                      registrations={str(car): reg for car, reg in registrations.items()},
                      positions={'INITIAL': {'5': 1, '1': 2}, 'BELL': {'5': 1, '1': 3},
                                 'FINAL_BACK': {'5': 1, '1': 2}},
                      contacts=[dict(car=1, target=5, outcome='held', phase='FINAL_BACK'),
                                dict(car=3, target=1, outcome='lost', phase='BELL')],
                      responses=[dict(car=5, opponent=2, trigger='OSAE', outcome='resisted', phase='BELL')])
        history = RiderMovementHistory()
        history.update_day(current['day'], [(account, registrations, review)])
        next_day = dict(current, day='2024-01-02')
        with self.assertRaisesRegex(ValueError, 'earlier'):
            history.features(dict(current, riders=[dict(car=n, line_relationship_identity=reg)
                                                  for n, reg in registrations.items()]))
        def forecast(card):
            rows = [dict(car=n, line_relationship_identity=reg) for n, reg in registrations.items()]
            return {row['car']: dict(zip(MOVEMENT_FEATURES, features, strict=True))
                    for row, features in zip(rows, history.features(dict(card, riders=rows)), strict=True)}

        result = forecast(next_day)
        self.assertGreater(result[5]['motion_documented_kamashi'], 0)
        self.assertGreater(result[2]['motion_documented_tsuppari'], 0)
        self.assertEqual(result[2]['motion_tsuppari_timing_support'], 0)
        self.assertGreater(result[1]['motion_follow_predecessor'], 0)
        self.assertLess(result[3]['motion_follow_predecessor'], 0)
        self.assertGreater(result[3]['motion_follow_lost_phase_support'], 0)
        self.assertGreater(result[5]['motion_response_rival_retained'], 0)
        self.assertGreater(result[5]['motion_response_to_osae'], 0)
        self.assertEqual(result[5]['motion_response_to_makuri_support'], 0)
        self.assertLess(result[1]['motion_bell_position_change'], 0)
        self.assertEqual(result[1]['motion_final_home_position_support'], 0)
        self.assertEqual(result[1]['motion_documented_action_support'], 0)
        self.assertEqual(forecast(dict(next_day, line_groups=[[2, 1], [5, 3], [4]]))
                         [1]['motion_follow_predecessor_support'], 0)
        self.assertEqual(history.counts['2024']['following_role_3_lost'], 1)
        self.assertEqual(history.counts['2024']['full_six_phase_races'], 0)

    def test_unbound_or_conflicting_movement_does_not_enter_training(self):
        from scripts.keirin_race_history_analysis import RiderMovementHistory

        registrations = {car: f'{car:06d}' for car in self.names}
        account = analyze_race(self.card, self.result, self.names, registered=registrations, recorded_b=5)
        review = dict(race_id=self.card['race_id'], day=self.card['day'],
                      registrations={'1': registrations[1]}, positions={'FINAL_BACK': {'1': 1}},
                      contacts=[], responses=[])
        history = RiderMovementHistory()
        history.update_day(self.card['day'], [(account, registrations, review)])
        counts = history.counts['2024']
        self.assertEqual(counts['held_movement_races'], 1)
        self.assertEqual(counts['riders_at_FINAL_BACK'], 1)
        self.assertEqual(counts['riders_at_BELL'], 0)

    def test_complete_six_phase_order_and_ambiguous_contact_are_counted_exactly(self):
        from scripts.keirin_race_history_analysis import MOVEMENT_PHASES, RiderMovementHistory

        registrations = {car: f'{car:06d}' for car in self.names}
        account = analyze_race(self.card, self.result, self.names, registered=registrations)
        order = {str(car): index for index, car in enumerate(self.result['finish'], 1)}
        review = dict(race_id=self.card['race_id'], day=self.card['day'],
                      registrations={str(car): reg for car, reg in registrations.items()},
                      positions={phase: order for phase in MOVEMENT_PHASES},
                      contacts=[dict(car=1, target=5, outcome=outcome, phase='FINAL_BACK')
                                for outcome in ('held', 'lost')], responses=[])
        history = RiderMovementHistory()
        history.update_day(self.card['day'], [(account, registrations, review)])
        counts = history.counts['2024']
        self.assertEqual(counts['full_six_phase_races'], 1)
        for phase in MOVEMENT_PHASES:
            self.assertEqual(counts[f'riders_at_{phase}'], 5)
        self.assertEqual(counts['held_following_conflicts'], 1)
        self.assertEqual(counts['following_role_2_held'] + counts['following_role_2_lost'], 0)

    def test_reported_third_wheel_break_uses_bound_line_at_the_event(self):
        from scripts.keirin_race_history_analysis import MOVEMENT_FEATURES, RiderMovementHistory

        registrations = {car: f'{car:06d}' for car in self.names}
        account = analyze_race(dict(self.card, lines_known=False), self.result, self.names,
                               registered=registrations)
        review = dict(race_id=self.card['race_id'], day=self.card['day'],
                      registrations={str(car): registrations[car] for car in (5, 1, 3)},
                      positions={}, responses=[],
                      contacts=[dict(car=3, target=1, outcome='lost', phase=None, line_at_event=[5, 1, 3])])
        history = RiderMovementHistory()
        history.update_day(self.card['day'], [(account, registrations, review)])
        forecast = dict(self.card, day='2024-01-02', line_groups=[[5, 1, 3], [2, 4]],
                        riders=[dict(car=n, line_relationship_identity=reg) for n, reg in registrations.items()])
        profiles = history.features(forecast)
        self.assertLess(profiles[2][MOVEMENT_FEATURES.index('motion_follow_predecessor')], 0)
        self.assertEqual(history.counts['2024']['following_role_3_lost'], 1)
        self.assertEqual(history.counts['2024']['following_with_observed_line'], 1)
