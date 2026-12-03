"""Exercise the manual read-only research entry point without archive credentials."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import official, retained_phase_audit, score_privacy
from scripts import keirin_gorical


class RetainedPhaseEntrypointTests(TestCase):
    def test_default_study_pin_and_safe_aggregate_status(self):
        key = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
        for state, status in (('SCORED', 0), ('HELD_INCOMPLETE_COHORT', 2)):
            report = {'schema': 'GORICAL_RETAINED_VISUAL_PHASE_AUDIT_V1', 'state': state}
            with self.subTest(state=state):
                with (patch.object(retained_phase_audit, 'run_retained_phase_audit', return_value=report) as run,
                      patch.dict(os.environ, {key: 'fixture-only'}),
                      redirect_stdout(StringIO()) as output):
                    code = keirin_gorical.main(['retained-phase-audit', '--repo', '.', '--observations', 'fixed.json'])
                    self.assertNotIn(key, os.environ)
                self.assertEqual(code, status)
                self.assertEqual(json.loads(output.getvalue()), report)
                run.assert_called_once_with(
                    Path('.'), retained_phase_audit.INDEX, b'fixture-only', Path('fixed.json'))


class LateLineFollowingEntrypointTests(TestCase):
    def replay(self):
        current = dict(races=2, log_loss=6.2, brier=1.0, ece_10_equal_width=.01, hit4=1)
        candidate = dict(races=2, log_loss=6.1, brier=1.1, ece_10_equal_width=.01, hit4=0)
        return dict(day='2026-12-02', scope=official.OFFICIAL_REPLAY, archive_commit='a' * 40,
                    model_version='fixture-baseline', attempted=4, replayed_inputs=4,
                    scores={'PRIVATE_EXACT_MARKER': 'winner values'},
                    line_evidence=dict(target_races=4, target_races_with_known_lineup=3, target_adjacent_pairs=10,
                        target_pairs_with_1plus_prior_days=2, target_pairs_with_2plus_prior_days=1,
                        sensitive_rider_identifiers=['fixture-rider']),
                    late_line_following_comparison=dict(
                        state='PAIRED_RETROSPECTIVE_RESULTS', model_version='fixture-late',
                        feature_rule='fixed-following-after-final-back', independent_future_races=0,
                        coverage=dict(candidate_inputs=3, candidate_forecasts=2, paired_official_results=2,
                            authenticated_line_races=3, authenticated_adjacent_pairs=10,
                            through_final_back_invariance_verified=2, changed_post_back_races=2, timed_races=2),
                        timings=dict(current=dict(starts=12, absolute_error=6.1),
                                     candidate=dict(starts=12, absolute_error=7.2)),
                        scores=dict(current={'trifecta': current}, candidate={'trifecta': candidate})))

    def test_public_projection_keeps_only_counts_and_metric_directions(self):
        report = self.replay()
        public = score_privacy.public_late_line_following_replay(report)
        self.assertEqual(public['schema'], 'GORICAL_LATE_LINE_FOLLOWING_REPLAY_PUBLIC_V1')
        comparison = public['late_line_following_comparison']
        self.assertEqual(comparison['timed_rider_starts'], 12)
        self.assertEqual(comparison['directions'], dict(trifecta_log_loss='LOWER', trifecta_brier='HIGHER',
            trifecta_ece='UNCHANGED', trifecta_top4='LOWER', official_half_lap_mae='HIGHER'))
        output = json.dumps(public)
        for private in ['PRIVATE_EXACT_MARKER', 'fixture-rider', '6.2', '7.2', 'absolute_error']:
            self.assertNotIn(private, output)
        invalid = deepcopy(report)
        invalid['late_line_following_comparison']['coverage']['through_final_back_invariance_verified'] = 1
        with self.assertRaisesRegex(ValueError, 'LATE_LINE_FOLLOWING_PUBLIC_COVERAGE'):
            score_privacy.public_late_line_following_replay(invalid)

    def test_challenger_requires_and_writes_owner_encrypted_output(self):
        base = ['official-replay', '--repo', '.', '--day', '2026-12-02', '--index-commit', 'a' * 40,
                '--compare-late-line-following']
        secret = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
        report = self.replay()
        with (patch.object(official, 'run_official_replay', return_value=report) as runner,
              patch.dict(os.environ, {secret: 'fixture-only'}), redirect_stderr(StringIO())):
            self.assertEqual(keirin_gorical.main(base), 2)
            runner.assert_not_called()
        with (patch.object(official, 'run_official_replay', return_value=report) as runner,
              patch.object(keirin_gorical, '_seal_metrics_report', side_effect=lambda _, public, *rest: public) as seal,
              patch.dict(os.environ, {secret: 'fixture-only'}), redirect_stdout(StringIO()) as stream):
            self.assertEqual(keirin_gorical.main(base + ['--sealed-late-line-metrics', 'encrypted.json']), 0)
        runner.assert_called_once()
        self.assertTrue(runner.call_args.kwargs['compare_late_line_following'])
        self.assertEqual(seal.call_args.args[2:], (report, score_privacy.LATE_LINE_FOLLOWING_METRICS_SCOPE))
        self.assertEqual(seal.call_args.args[0].sealed_metrics, Path('encrypted.json'))
        self.assertNotIn('PRIVATE_EXACT_MARKER', stream.getvalue())
