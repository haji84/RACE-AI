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
