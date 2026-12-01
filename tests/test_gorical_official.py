import unittest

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
