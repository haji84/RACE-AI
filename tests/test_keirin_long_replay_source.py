from collections import Counter
from unittest import TestCase

from race_ai import keirin_long_replay_source as source


class LongReplaySourceTests(TestCase):
    def test_meeting_date_and_actual_date_resolve_same_december_boundary(self):
        row = dict(race_id='7420261130020001', race_no='1', date='2026-11-30')
        self.assertEqual(source._event(row), ('202612017401', '20261201', '74', 1))
        self.assertEqual(source._event(dict(row, date='2026-12-01')), source._event(row))
        self.assertIsNone(source._event(dict(row, date='2026-12-02')))
        self.assertIsNone(source._event(dict(row, race_no='2')))

    def test_csv_mark_labels_do_not_become_lines_or_guess_unknown_marks(self):
        rows = self.rows('1 2 3 4 5', marks='○２ ◎１ △４')
        result = source._record(('202312077401', '20231207', '74', 1), rows, 'a' * 64, Counter())
        self.assertEqual(result['marks'], {1: 1, 2: 2, 3: 'UNMARKED', 4: 4, 5: 'UNMARKED'})
        self.assertEqual(result['line_groups'], [])
        self.assertFalse(result['lines_known'])
        self.assertFalse(result['pre_cutoff_authenticated'])
        self.assertEqual(source._marks('◎１ ２－３', {1, 2, 3}), {})
        self.assertEqual(source._marks('', {1, 2, 3}), {})

    def test_dead_heat_payouts_are_unique_and_agree_with_the_displayed_finish(self):
        rows = self.rows('1 2 2 4 5',
                         trifecta='1-2-3 1,420円(2) 1-3-2 820円(7)',
                         exacta='1-2 320円(1) 1-3 610円(4)')
        result = source._record(('202312077401', '20231207', '74', 1), rows, 'a' * 64, Counter())
        self.assertEqual(result['result_status'], 'DEAD_HEAT')
        self.assertEqual(result['winners'], [(1, 2, 3), (1, 3, 2)])
        self.assertEqual(result['exacts'], [(1, 2), (1, 3)])
        self.assertEqual(result['payouts_3t_100yen'], {'1-2-3': 1420, '1-3-2': 820})

    def test_inconsistent_payout_is_held_for_its_market_and_results_stay_separate(self):
        rows = self.rows('1 2 3 4 棄', trifecta='1-4-3 800円(2)', exacta='1-2 320円(1)')
        audit = Counter()
        result = source._record(('202312077401', '20231207', '74', 1), rows, 'a' * 64, audit)
        self.assertEqual(result['result_status'], 'PARTIAL_VALID_TOP3')
        self.assertEqual(result['winners'], [])
        self.assertEqual(result['exacts'], [(1, 2)])
        self.assertEqual(audit['trifecta_payout_unverified'], 1)

    def test_all_l1_is_female_without_assuming_lines(self):
        rows = self.rows('1 2 3 4 5', rider_class='L1', marks='◎1 ○2')
        result = source._record(('202312077401', '20231207', '74', 1), rows, 'a' * 64, Counter())
        self.assertEqual(result['sex'], 'female')
        self.assertFalse(result['lines_applicable'])

    def test_malformed_car_retains_a_held_record_without_assigned_marks(self):
        rows = self.rows('1 2 3 4 5', marks='◎1 ○2')
        rows[-1]['banum'] = 'unknown'
        audit = Counter()
        result = source._record(('202312077401', '20231207', '74', 1), rows, 'a' * 64, audit)
        self.assertFalse(result['field_supported'])
        self.assertEqual(result['marks'], {})
        self.assertEqual(audit['archive_field_unsupported'], 1)

    @staticmethod
    def rows(ranks, *, marks='', trifecta='', exacta='', rider_class='A1'):
        return [dict(banum=str(car), rank=rank, player_class=rider_class, lineup=marks,
                     san_ren_tan=trifecta, ni_sha_tan=exacta, venue_slug='kochi',
                     player_name=f'fixture {car}', pref='高知', age='37', term='99',
                     running_style='追', gear='3.92', race_score='89.0', agari='12.0')
                for car, rank in enumerate(ranks.split(), 1)]
