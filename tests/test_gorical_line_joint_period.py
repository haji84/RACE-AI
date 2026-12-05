"""Pair the same published-line outcomes across a pre-registered group of race days."""

from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import line_joint_period as period
from race_ai.gorical.model import MODEL_VERSION, SimulationConfig
from race_ai.gorical.official import OFFICIAL_REPLAY


class LineJointPeriodTests(TestCase):
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)

    def report(self, day, count, same=.50, factor=.55):
        return dict(scope=OFFICIAL_REPLAY, day=day, archive_commit=period.ARCHIVE, attempted=35,
                    replayed_inputs=count, model_version=MODEL_VERSION if count else None,
                    line_joint_comparison=dict(coverage=dict(authenticated_line_races=count, paired_races=count),
                                               scores={name: dict(races=count, log_loss=loss)
                                                       for name, loss in (('same_trial', same),
                                                                          ('independent_marginals', factor))}
                                               if count else {}))

    def execute(self, reports):
        with patch.object(period, 'run_official_replay', side_effect=reports) as replay:
            public, metrics = period.run_line_joint_period('.', period.DAYS[0], index_commit=period.ARCHIVE,
                                                           private_pem=b'fixture', now=self.now)
        return public, metrics, replay

    def test_registered_days_reuse_original_strict_line_scoring_and_publish_counts_only(self):
        public, metrics, replay = self.execute([self.report(day, 29) for day in period.DAYS])
        self.assertEqual([call.kwargs['day'] for call in replay.call_args_list], list(period.DAYS))
        for call in replay.call_args_list:
            self.assertEqual(call.kwargs['count'], 96)
            self.assertEqual(call.kwargs['config'], SimulationConfig())
            self.assertTrue(call.kwargs['compare_line_joint'] and call.kwargs['_line_joint_period'])
        self.assertEqual((public['paired_days'], public['counts']['paired_races']), (4, 116))
        self.assertEqual(public['line_comparison'], 'SAME_TRIAL_FAVORED')
        self.assertNotIn('scores', public)
        self.assertFalse(any('scores' in row for row in public['per_day'].values()))
        interval = metrics['same_trial_minus_independent_log_loss_ci95']
        self.assertAlmostEqual(interval[0], -.05)
        self.assertAlmostEqual(interval[1], -.05)

    def test_predefined_coverage_prevents_a_direction_from_sparse_data(self):
        scenarios = ([0, 35, 35, 35], [24, 24, 24, 24], [0, 0, 0, 0])
        for counts in scenarios:
            reports = [self.report(day, count) for day, count in zip(period.DAYS, counts, strict=True)]
            with self.subTest(counts=counts):
                public, _, _ = self.execute(reports)
                self.assertEqual(public['line_comparison'], 'HELD_PAIRED_COVERAGE')

    def test_rejects_another_window_and_unmatched_arms(self):
        with self.assertRaisesRegex(ValueError, 'FIXED_ARCHIVE'):
            period.run_line_joint_period('.', period.DAYS[-1], index_commit=period.ARCHIVE,
                                         private_pem=b'fixture', now=self.now)
        reports = [self.report(day, 29) for day in period.DAYS]
        reports[1]['line_joint_comparison']['scores']['same_trial']['races'] = 28
        with self.assertRaisesRegex(ValueError, 'DAY_PAIRING'):
            self.execute(reports)
