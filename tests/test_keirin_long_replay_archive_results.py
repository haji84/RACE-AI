import unittest

from scripts import keirin_long_replay_archive_results as supplement


class LongReplayResultSupplementTests(unittest.TestCase):
    def test_archived_rank_requires_a_unique_complete_top_three_and_receipt(self):
        row = dict(result_state='resolved', recorded_result_source_sha256='a'*64,
                   riders=[dict(car=car, started=True, finish_rank=car) for car in range(1, 6)])
        self.assertEqual(supplement.overall_finish(row), ([1, 2, 3, 4, 5], [1, 2, 3]))
        row['riders'][3]['finish_rank'] = 3
        self.assertEqual(supplement.overall_finish(row), ([1, 2, 3, 4, 5], []))
        row.pop('recorded_result_source_sha256')
        self.assertEqual(supplement.overall_finish(row), ([1, 2, 3, 4, 5], []))


if __name__ == '__main__':
    unittest.main()
