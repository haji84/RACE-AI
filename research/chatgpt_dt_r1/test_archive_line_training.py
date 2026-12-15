import unittest

from research.chatgpt_dt_r1.archive_line_training import attach_archive_lineup, fit_line_arm
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.features import FEATURE_INDEX, FeatureBuilder
from research.chatgpt_dt_r1.model import pair_features


def card(race_id='202510012801', race_class='S'):
    result = {'race_id': race_id, 'day': '2025-10-01', 'venue_code': '28', 'race_class': race_class,
              'field_size': 4, 'field_supported': True, 'cohort': 'retrospective',
              'lines_known': False, 'line_groups': [], 'lines_applicable': race_class != 'L1',
              'riders': [{'car': car, 'competition_points': 92 + car} for car in range(1, 5)]}
    result['input_sha256'] = input_digest(result)
    return result


def publication(race=1):
    return [{'race_date': '20251001', 'venue_code': '28', 'rno': race, 'line_no': line,
             'position_in_line': place, 'line_size': 2, 'kumiban': car,
             'role': '先行' if place == 1 else '追込'}
            for line, place, car in ((1, 1, 2), (1, 2, 1), (2, 1, 3), (2, 2, 4))]


class ArchiveLineTrainingTest(unittest.TestCase):
    def test_read_line_roles_and_bind_features(self):
        original = card()
        observed = attach_archive_lineup(original, publication(), source_sha256='1' * 64)
        self.assertEqual(observed['line_groups'], [[2, 1], [3, 4]])
        self.assertTrue(observed['lines_known'])
        self.assertFalse(observed['pre_cutoff_authenticated'])
        self.assertEqual(observed['line_archive_sha256'], '1' * 64)
        self.assertNotEqual(observed['input_sha256'], original['input_sha256'])
        self.assertEqual(observed['input_sha256'], input_digest(observed))
        self.assertFalse(original['lines_known'])
        row = FeatureBuilder().transform(observed)
        self.assertEqual(row['features'][0, FEATURE_INDEX['line_second']], 1)
        self.assertEqual(pair_features(row)[0, 1, 0], 1)
        self.assertEqual(pair_features(row)[0, 2, 0], 0)

    def test_unknown_and_noncooperating_rows_are_retained(self):
        contested = publication()
        contested[0]['role'] = '競り'
        for base, rows in ((card(), publication()[:-1]), (card(), contested),
                           (card(race_class='L1'), publication()), (card(), [])):
            observed = attach_archive_lineup(base, rows, source_sha256='1' * 64)
            self.assertEqual(len(observed['riders']), 4)
            self.assertFalse(observed['lines_known'])
            self.assertFalse(pair_features(observed).any())

    def test_reject_different_race_and_prospective_input(self):
        with self.assertRaisesRegex(ValueError, 'ARCHIVED_LINE_RACE_MISMATCH'):
            attach_archive_lineup(card(), publication(2), source_sha256='1' * 64)
        with self.assertRaisesRegex(ValueError, 'RETROSPECTIVE_LINEUP_REQUIRED'):
            attach_archive_lineup(dict(card(), cohort='prospective'), publication(), source_sha256='1' * 64)

    def test_train_same_races_with_and_without_observed_lines(self):
        builder = FeatureBuilder()
        rows = []
        for n in range(1, 33):
            entry = attach_archive_lineup(card(f'2025100128{n:02}'), publication(n), source_sha256='1' * 64)
            rows.append(dict(builder.transform(entry), top3=[2, 1, 3], finish=None))
        baseline = fit_line_arm(rows, before='2026-01-01', use_lines=False, max_iter=12)
        candidate = fit_line_arm(rows, before='2026-01-01', use_lines=True, max_iter=12)
        self.assertEqual(baseline.fit_meta['training_races'], candidate.fit_meta['training_races'])
        self.assertFalse(baseline.pair_weights.any())
        self.assertTrue(candidate.pair_weights.any())
        self.assertFalse(baseline.weights[:, FEATURE_INDEX['line_leader']].any())
        self.assertTrue(candidate.weights[:, FEATURE_INDEX['line_leader']].any())
