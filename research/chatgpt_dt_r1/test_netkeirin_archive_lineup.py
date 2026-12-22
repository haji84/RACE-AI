import unittest

from research.chatgpt_dt_r1.netkeirin_archive_lineup import match_archived_lineup


RACE = '202401052505'


def roster():
    names = ['架空 太郎  群', '見本 花子  福', '例示 次郎  埼', '試験 山郎  群']
    return {'race_id': RACE, 'date': '2024-01-05', 'venue': '25', 'source': 'pinned_monthly_csv',
            'riders': [dict(car=i, name=name, pref=pref, rider_class='S2') for i, (name, pref) in
                       enumerate(zip(names, ('群馬', '福岡', '埼玉', '群馬')), 1)]}


def archive():
    return [dict(race_id=RACE, bike_number=i, rider_name=name, prefecture=pref, line_group=group, line_role=role)
            for i, name, pref, group, role in (
                (1, '架空太郎', '群馬', '1', '自力'), (2, '見本花', '福岡', '1', '番手'),
                (3, '例示次郎', '埼玉', '2', '自力'), (4, '試験山郎', '群馬', '2', '番手'))]


class NetkeirinArchiveLineupTest(unittest.TestCase):
    def test_exact_and_unique_published_short_names(self):
        status, rows = match_archived_lineup(roster(), archive())
        self.assertEqual(status, 'matched')
        self.assertEqual([(r['line_no'], r['position_in_line'], r['kumiban']) for r in rows],
                         [(1, 1, 1), (1, 2, 2), (2, 1, 3), (2, 2, 4)])
        self.assertEqual(rows[0]['role'], '自力')

    def test_legacy_prefecture_badge_split_across_columns(self):
        source = roster()
        for row, tail in zip(source['riders'], ('馬', '岡', '玉', '馬')):
            row['pref'] = tail
        status, rows = match_archived_lineup(source, archive())
        self.assertEqual(status, 'matched')
        self.assertEqual(len(rows), 4)
        source['riders'][1]['pref'] = '山'
        self.assertEqual(match_archived_lineup(source, archive()), ('roster_names', []))

    def test_no_guessing_tail_order(self):
        rows = archive()
        for row, role in zip(rows, ('自力', '番手', '3番手', '3番手')):
            row.update(line_group='1', line_role=role)
        self.assertEqual(match_archived_lineup(roster(), rows), ('ambiguous_order', []))

    def test_never_admit_car_only_or_an_ambiguous_short_name(self):
        rows = archive()
        rows[1]['prefecture'] = '佐賀'
        self.assertEqual(match_archived_lineup(roster(), rows), ('roster_names', []))
        source = roster()
        source['riders'][2].update(name='見本 花雄  福', pref='福岡')
        self.assertEqual(match_archived_lineup(source, archive()), ('roster_names', []))
        self.assertEqual(match_archived_lineup(roster(), archive()[:-1]), ('roster_cars', []))

    def test_different_race_and_noncooperating_riders(self):
        rows = archive()
        rows[0]['race_id'] = '202401052506'
        self.assertEqual(match_archived_lineup(roster(), rows), ('race_id_conflict', []))
        source = roster()
        for rider in source['riders']:
            rider['rider_class'] = 'L1'
        self.assertEqual(match_archived_lineup(source, archive()), ('not_applicable', []))
