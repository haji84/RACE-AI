from datetime import datetime, timezone
from itertools import permutations
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from .features import FEATURE_NAMES
from . import joint_trifecta_tree_study as study
from .history_mix_study import exacta_marginal
from .data import load_archives
from .joint_trifecta_tree_study import _development_archive, joint_design, joint_law
from .test_data_features import archive


class JointTrifectaTests(unittest.TestCase):
    def test_bounded_archive_matches_normalization_and_limits_every_table(self):
        period = ('2026-03-01', '2026-07-31')
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'dated.db'
            pins = archive(path, [{'day': day} for day in ('20260228', '20260301', '20260731', '20260801')])
            rows, audit = _development_archive(path, day_range=period, expected=pins)
            all_rows, full_audit = load_archives([path], expected_sha256=pins)
            with self.assertRaisesRegex(ValueError, 'JOINT_ARCHIVE_DAY_RANGE'):
                _development_archive(path, day_range=period[::-1], expected=pins)
        self.assertEqual([row['day'] for row in rows], list(period))
        self.assertEqual(rows, all_rows[1:3])
        self.assertEqual(audit['query_rows'], dict(races=2, entries=6, line_predictions=6, results=6))
        self.assertNotEqual(audit['dataset_sha256'], full_audit['dataset_sha256'])

    def test_all_lexical_tickets_with_rank_specific_and_directional_inputs(self):
        cars = [4, 1, 2]
        riders = [dict(car=car, competition_points=70 + car) for car in cars]
        x = np.zeros((3, len(FEATURE_NAMES)))
        x[:, FEATURE_NAMES.index('points_relative')] = cars
        row = dict(riders=riders, features=x, feature_names=FEATURE_NAMES,
                   lines_known=True, line_groups=[[4, 1], [2]])
        tickets, matrix = joint_design(row)
        self.assertEqual(tickets, tuple(permutations([1, 2, 4], 3)))
        self.assertEqual(matrix.shape, (6, 34))
        self.assertEqual(matrix.dtype, np.float32)
        row_index = tickets.index((4, 1, 2))
        np.testing.assert_array_equal(matrix[row_index, [0, 8, 16, 24, 25, 26, 33]],
                                      [4, 1, 2, 1, 1, 0, 3])
        reverse = [2, 1, 0]
        same_tickets, same_matrix = joint_design(dict(row, riders=[riders[i] for i in reverse],
                                                       features=x[reverse]))
        self.assertEqual(tickets, same_tickets)
        np.testing.assert_array_equal(matrix, same_matrix)

    def test_one_archived_day_reaches_both_frozen_controls(self):
        class FlatTree:
            def predict(self, matrix, **kwargs):
                return np.zeros(len(matrix))

        repo = Path(__file__).resolve().parents[2]
        frozen, venues = study.frozen_source.load_frozen(repo)
        order = study.order_only_future_candidate.load_frozen(repo)
        at = datetime(2026, 11, 30, 18, 26, 20, tzinfo=timezone.utc)
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'development.db'
            pins = archive(path, [{'day': '20260601', 'n': 7}])
            rows, _ = _development_archive(path, expected=pins)
            with patch.dict(study.EXPECTED_COMMON, june=1):
                result = study._evaluate(rows, 'june', FlatTree(), 1., frozen, order, venues, at)
        self.assertEqual(result['coverage']['common'], 1)
        self.assertEqual(set(result['metrics']), set(study.PEERS))
        self.assertTrue(all(row['hits']['tri1'] in (0, 1) for row in result['metrics'].values()))

    def test_full_support_normalized_with_prefix_marginal_and_invalid_input_held(self):
        tickets = tuple(permutations([1, 2, 3, 4], 3))
        logits = np.arange(len(tickets), dtype=float) - 12
        law = joint_law(tickets, logits, 2.)
        self.assertEqual(tuple(law), tickets)
        self.assertAlmostEqual(sum(law.values()), 1.)
        prefix = exacta_marginal(law)
        self.assertEqual(len(prefix), 12)
        self.assertAlmostEqual(prefix[(1, 2)], law[(1, 2, 3)] + law[(1, 2, 4)])
        with self.assertRaisesRegex(ValueError, 'JOINT_LOGITS_INVALID'):
            joint_law(tickets, np.full_like(logits, np.nan), 2.)
