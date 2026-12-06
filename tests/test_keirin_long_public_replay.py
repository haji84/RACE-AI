import unittest

from scripts import keirin_long_public_replay as replay


class LongReplayTests(unittest.TestCase):
    def test_one_hit_per_race_with_two_official_winning_orders(self):
        offer = {'ranked': [[1, 2, 3], [1, 2, 4], [2, 1, 3], [4, 2, 1]],
                 'shown': [[1, 2, 3], [1, 2, 4]], 'exactas': [[1, 2]]}
        score = replay.score(offer, [[1, 2, 3], [1, 2, 4]], [[1, 2]])
        self.assertEqual(score, {'shown': True, 'top1': True, 'top4': True, 'top8': None, 'exacta': True})
        self.assertEqual(replay.score(offer, [], [])['shown'], None)

    def test_only_a_proven_roster_partition_provides_lines(self):
        self.assertFalse(replay.exact_lines([[1, 2], [2, 3, 4, 5]], [1, 2, 3, 4, 5]))
        self.assertFalse(replay.exact_lines([[1, 2, 3, 4]], [1, 2, 3, 4, 5]))
        self.assertTrue(replay.exact_lines([[1, 2], [3, 4], [5]], [1, 2, 3, 4, 5]))

    def test_four_point_comparison_excludes_duplicate_tickets(self):
        offer = {'ranked': [[1, 2, 3], [1, 2, 3], [2, 1, 3], [4, 2, 1]],
                 'shown': [[1, 2, 3]], 'exactas': []}
        self.assertIsNone(replay.score(offer, [[1, 2, 3]], [])['top4'])

    def test_published_rankers_retain_known_validation_and_fit_rows(self):
        self.assertEqual(replay.exposure('gorione', '2026-07-10'), 'fit_or_calibration')
        self.assertEqual(replay.exposure('gorione', '2026-10-10'), 'previous_validation_period')
        self.assertEqual(replay.exposure('gorione', '2026-11-29'), 'other_retrospective')
        self.assertEqual(replay.exposure('dt-r1', '2026-02-15'), 'fit_or_calibration')
        self.assertEqual(replay.exposure('dt-r1', '2026-11-25'), 'previous_validation_period')


if __name__ == '__main__':
    unittest.main()
