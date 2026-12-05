"""Exercise the manual read-only research entry point without archive credentials."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai.gorical import official, profile_home_trial, retained_phase_audit, score_privacy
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


class MatchupReplayEntrypointTests(TestCase):
    def test_requires_sealed_output_and_emits_counts_instead_of_hit_rates(self):
        from race_ai.gorical.matchup_trial import MATCHUP_VERSION

        base = ['official-replay', '--repo', '.', '--day', official.MATCHUP_REPLAY_DAY,
                '--index-commit', official.MATCHUP_REPLAY_ARCHIVE, '--count', '96', '--compare-matchup']
        counts = dict.fromkeys(official._MATCHUP_COUNTS, 0)
        counts.update(candidate_inputs=1, candidate_forecasts=1, paired_official_results=1)
        report = dict(scope=official.OFFICIAL_REPLAY, day=official.MATCHUP_REPLAY_DAY,
                      archive_commit=official.MATCHUP_REPLAY_ARCHIVE, attempted=41, replayed_inputs=41,
                      genuine_gorical_pre_cutoff_originals=0,
                      matchup_comparison=dict(model_version=MATCHUP_VERSION, state='PAIRED_RETROSPECTIVE_RESULTS',
                                              coverage=counts, scores={'trifecta': {'hit1': .123456}}))
        with (patch.object(official, 'run_official_replay', return_value=report) as run,
              patch.object(keirin_gorical, '_seal_metrics_report', side_effect=lambda _, public, *rest: public) as seal,
              patch.dict(os.environ, {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture-only'}),
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO())):
            self.assertEqual(keirin_gorical.main(base), 2)
            run.assert_not_called()
            self.assertEqual(keirin_gorical.main(base + ['--sealed-matchup-metrics', 'encrypted.json']), 0)
        self.assertTrue(run.call_args.kwargs['compare_matchup'])
        self.assertEqual(seal.call_args.args[2:], (report, score_privacy.MATCHUP_METRICS_SCOPE))
        self.assertEqual(seal.call_args.args[0].sealed_metrics, Path('encrypted.json'))
        public = json.loads(output.getvalue())
        self.assertEqual(public['coverage']['paired_official_results'], 1)
        self.assertNotIn('hit1', output.getvalue())

    def test_common_opponents_use_the_separate_sealed_replay_arm(self):
        from race_ai.gorical.matchup_trial import COMMON_OPPONENT_VERSION

        argv = ['official-replay', '--repo', '.', '--day', official.MATCHUP_REPLAY_DAY,
                '--index-commit', official.MATCHUP_REPLAY_ARCHIVE, '--count', '96',
                '--matchup-common-opponents', '--sealed-matchup-metrics', 'encrypted.json']
        counts = dict.fromkeys(official._MATCHUP_COUNTS, 0)
        counts.update(candidate_inputs=1, candidate_forecasts=1, paired_official_results=1,
                      matchup_supported_pairs=1, matchup_supported_pair_days=2, matchup_common_opponent_links=1,
                      matchup_target_authenticated=1, matchup_target_after_t15_held=0, matchup_source_or_history_held=0)
        report = dict(scope=official.OFFICIAL_REPLAY, day=official.MATCHUP_REPLAY_DAY,
                      archive_commit=official.MATCHUP_REPLAY_ARCHIVE, attempted=1, replayed_inputs=1,
                      genuine_gorical_pre_cutoff_originals=0,
                      matchup_comparison=dict(model_version=COMMON_OPPONENT_VERSION,
                                              cohort='DEC02_COMMON_OPPONENT_MATCHUP_V1',
                                              state='PAIRED_RETROSPECTIVE_RESULTS', coverage=counts,
                                              scores={'trifecta': {'hit1': .123456}}))
        with (patch.object(official, 'run_official_replay', return_value=report) as run,
              patch.object(keirin_gorical, '_seal_metrics_report', side_effect=lambda _, public, *rest: public) as seal,
              patch.dict(os.environ, {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture-only'}),
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO())):
            self.assertEqual(keirin_gorical.main(argv), 2)
            run.assert_not_called()
            self.assertEqual(keirin_gorical.main(argv + ['--compare-matchup']), 0)
        self.assertTrue(run.call_args.kwargs['matchup_common_opponents'])
        self.assertEqual(seal.call_args.args[2:], (report, score_privacy.MATCHUP_METRICS_SCOPE))
        public = json.loads(output.getvalue())
        self.assertEqual(public['model_version'], COMMON_OPPONENT_VERSION)
        self.assertEqual(public['coverage']['matchup_common_opponent_links'], 1)
        self.assertNotIn('history_lookback_days', public)
        self.assertNotIn('hit1', output.getvalue())

        report['matchup_comparison'].update(cohort='DEC02_COMMON_OPPONENT_MATCHUP_14D_V1', history_lookback_days=14)
        window = ['--matchup-history-days', '14']
        with (patch.object(official, 'run_official_replay', return_value=report) as run,
              patch.object(keirin_gorical, '_seal_metrics_report', side_effect=lambda _, public, *rest: public) as seal,
              patch.dict(os.environ, {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture-only'}),
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO())):
            direct = [arg for arg in argv if arg != '--matchup-common-opponents']
            self.assertEqual(keirin_gorical.main(direct + ['--compare-matchup', *window]), 2)
            run.assert_not_called()
            self.assertEqual(keirin_gorical.main(argv + ['--compare-matchup', *window]), 0)
        self.assertEqual(run.call_args.kwargs['matchup_history_lookback_days'], 14)
        self.assertEqual(seal.call_args.args[2:], (report, score_privacy.MATCHUP_METRICS_SCOPE))
        public = json.loads(output.getvalue())
        self.assertEqual(public['cohort'], 'DEC02_COMMON_OPPONENT_MATCHUP_14D_V1')
        self.assertEqual(public['history_lookback_days'], 14)
        self.assertNotIn('hit1', output.getvalue())

    def test_workflow_keeps_existing_choices_and_separates_matchup_from_source_jobs(self):
        workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/keirin-gorical-research.yml').read_text()
        choice = workflow.split('      compare_line_formation_sensitivity:', 1)[1].split('\n      compare_historical', 1)[0]
        self.assertIn("default: 'false'", choice)
        for value in ("'false'", "'true'", 'late-following', 'matchup',
                      'matchup-common-opponents', 'matchup-common-opponents-14d'):
            self.assertIn('          - ' + value, choice)
        self.assertRegex(workflow, r'matchup\)\s*args\+=\(--compare-matchup')
        self.assertRegex(workflow, r'matchup-common-opponents\)\s*args\+=\(--compare-matchup --matchup-common-opponents')
        self.assertIn("        if: inputs.compare_line_formation_sensitivity == 'matchup'", workflow)
        self.assertRegex(workflow, r'matchup-common-opponents-14d\)\s*args\+=\(--compare-matchup '
                                   r'--matchup-common-opponents --matchup-history-days 14 --trials 1000')
        self.assertIn('DEC02_COMMON_OPPONENT_MATCHUP_14D_V1', workflow)
        self.assertIn('GORICAL_MATCHUP_PUBLIC_REPORT_REQUIRED', workflow)
        for name in ('parameter-screen', 'weather-observation', 'weather-trial-score'):
            job = workflow.split(f'  {name}:\n', 1)[1].split('    runs-on:', 1)[0]
            self.assertIn("inputs.compare_line_formation_sensitivity != 'matchup'", job)
            self.assertIn("inputs.compare_line_formation_sensitivity != 'matchup-common-opponents'", job)
            self.assertIn("inputs.compare_line_formation_sensitivity != 'matchup-common-opponents-14d'", job)


class ProfileHomeReplayEntrypointTests(TestCase):
    def test_private_comparison_requires_the_first_protected_attempt_and_prints_only_the_projection(self):
        workflow = '.github/workflows/keirin-gorical-research.yml'
        key = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
        head = 'b' * 40
        runtime = dict(GITHUB_ACTIONS='true', GITHUB_REPOSITORY='haji84/RACE-AI',
                       GITHUB_REPOSITORY_ID='1416489937', GITHUB_REF='refs/heads/main', GITHUB_REF_PROTECTED='true',
                       GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_JOB='official-replay', GITHUB_RUN_ATTEMPT='1',
                       GITHUB_WORKFLOW_REF=f'haji84/RACE-AI/{workflow}@refs/heads/main', GITHUB_SHA=head)
        day, archive = profile_home_trial.PROFILE_HOME_DAY, profile_home_trial.PROFILE_HOME_ARCHIVE
        argv = ['official-profile-home-replay', '--repo', '.', '--day', day,
                '--index-commit', archive, '--sealed-metrics', 'profile-home.metrics.sealed.json']
        projection = dict(schema=profile_home_trial.PROFILE_HOME_PUBLIC_SCHEMA, evidence_sha256='a' * 64)
        expected = dict(schema=profile_home_trial.PROFILE_HOME_PUBLIC_SCHEMA, study_evidence_sha256='a' * 64)
        details = dict(scores='private metrics sentinel')
        with (patch.object(profile_home_trial, 'run_profile_home_replay', return_value=(projection, details)) as run,
              patch.object(keirin_gorical, 'check_output', return_value=head),
              patch.object(keirin_gorical, '_seal_metrics_report', return_value=expected) as seal):
            for change in ({'GITHUB_REF_PROTECTED': 'false'}, {'GITHUB_RUN_ATTEMPT': '2'}):
                with (patch.dict(os.environ, (runtime | change) | {key: 'fixture-only'}, clear=True),
                      redirect_stderr(StringIO())):
                    self.assertEqual(keirin_gorical.main(argv), 2)
            run.assert_not_called()
            seal.assert_not_called()
            with (patch.dict(os.environ, runtime | {key: 'fixture-only'}, clear=True),
                  redirect_stdout(StringIO()) as output):
                self.assertEqual(keirin_gorical.main(argv), 0)
                self.assertNotIn(key, os.environ)
        run.assert_called_once_with(Path('.'), day, index_commit=archive, private_pem=b'fixture-only')
        self.assertEqual(seal.call_args.args[1:], (expected, details, score_privacy.PROFILE_HOME_METRICS_SCOPE))
        self.assertEqual(json.loads(output.getvalue()), expected)


class LineHoldReplayEntrypointTests(TestCase):
    module = 'race_ai.gorical.line_hold_replay'
    secret = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
    head = 'b' * 40
    workflow = '.github/workflows/keirin-gorical-line-hold-replay.yml'
    argv = ['official-line-hold-replay', '--repo', '.', '--day', '2026-12-04',
            '--index-commit', 'a' * 40, '--source-run-id', '47222093506',
            '--sealed-metrics', 'line-hold.metrics.sealed.json']
    runtime = dict(GITHUB_ACTIONS='true', GITHUB_REPOSITORY='haji84/RACE-AI',
                   GITHUB_REPOSITORY_ID='1416489937', GITHUB_REF='refs/heads/main', GITHUB_REF_PROTECTED='true',
                   GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_JOB='official-line-hold-replay',
                   GITHUB_WORKFLOW_REF=f'haji84/RACE-AI/{workflow}@refs/heads/main', GITHUB_SHA=head)

    def test_workflow_runs_only_from_protected_main_and_exports_safe_files(self):
        workflow = (Path(__file__).resolve().parents[1] / self.workflow).read_text()
        guard = workflow.split('    if: >-\n', 1)[1].split('    runs-on:', 1)[0]
        guard = ' '.join(guard.split()).replace('&&', ' and ')
        values = dict(event_name='workflow_dispatch', repository='haji84/RACE-AI', repository_id='1416489937',
                      ref='refs/heads/main', ref_protected=True)
        self.assertTrue(eval(guard, {'__builtins__': {}}, {'github': SimpleNamespace(**values)}))
        for change in (dict(event_name='pull_request'), dict(repository_id='1'),
                       dict(ref='refs/heads/topic'), dict(ref_protected=False)):
            with self.subTest(change=change):
                self.assertFalse(eval(guard, {'__builtins__': {}}, {'github': SimpleNamespace(**(values | change))}))
        self.assertIn('permissions:\n  contents: read\n  actions: read', workflow)
        self.assertNotIn(': write', workflow)
        sealed = workflow.split('      - uses: actions/upload-artifact@', 1)[1].split('          path: |\n', 1)[1]
        files = sealed.split('          if-no-files-found:', 1)[0].splitlines()
        self.assertEqual([Path(line.strip()).name for line in files], ['summary.json', 'metrics.sealed.json'])
        self.assertIn(".prospective_forecasts == 0 and .target_result_reads == 0 and .provider_source_requests == 0", workflow)

    def test_protected_line_hold_replay_seals_details_and_emits_only_the_aggregate(self):
        report = dict(schema='GORICAL_OFFICIAL_LINE_HOLD_REPLAY_V1',
                      state='REPLAYED_OFFICIAL_LINE_HOLD_INPUTS', replayed_races=4)
        private = dict(cases=[{'prediction': 'never print this'}])
        run = Mock(return_value=(report, private))
        with (patch.dict(sys.modules, {self.module: SimpleNamespace(run_line_hold_replay=run)}),
              patch.dict(os.environ, dict(self.runtime, **{self.secret: 'fixture-only'}), clear=True),
              patch.object(keirin_gorical, 'check_output', return_value=self.head + '\n'),
              patch.object(keirin_gorical, '_seal_metrics_report', return_value=dict(report, metrics_cipher_sha256='c' * 64)) as seal,
              redirect_stdout(StringIO()) as output):
            self.assertEqual(keirin_gorical.main(self.argv), 0)
            self.assertNotIn(self.secret, os.environ)
        run.assert_called_once()
        self.assertEqual(run.call_args.args, (Path('.'), '2026-12-04'))
        self.assertEqual(run.call_args.kwargs['config'].trials, 1000)
        self.assertEqual(run.call_args.kwargs['source_run_id'], '47222093506')
        self.assertEqual(run.call_args.kwargs['private_pem'], b'fixture-only')
        self.assertEqual(seal.call_args.args[2:], (private, 'GORICAL_OFFICIAL_LINE_HOLD_REPLAY_METRICS'))
        self.assertNotIn('never print', output.getvalue())

    def test_untrusted_context_and_checkout_cannot_read_private_inputs(self):
        for changes, head in (({'GITHUB_REF_PROTECTED': 'false'}, self.head),
                              ({'GITHUB_EVENT_NAME': 'pull_request'}, self.head),
                              ({'GITHUB_JOB': 'official-replay'}, self.head),
                              ({'GITHUB_REPOSITORY_ID': '1'}, self.head), ({}, 'c' * 40)):
            with self.subTest(changes=changes, head=head):
                run = Mock()
                with (patch.dict(sys.modules, {self.module: SimpleNamespace(run_line_hold_replay=run)}),
                      patch.dict(os.environ, dict(self.runtime | changes, **{self.secret: 'fixture-only'}), clear=True),
                      patch.object(keirin_gorical, 'check_output', return_value=head),
                      redirect_stderr(StringIO())):
                    self.assertEqual(keirin_gorical.main(self.argv), 2)
                    self.assertEqual(os.environ[self.secret], 'fixture-only')
                run.assert_not_called()

    def test_a_replay_hold_emits_no_forecast_artifact(self):
        report = dict(state='HELD_NO_VERIFIED_LINE_HOLD_REPLAY', replayed_races=0)
        run = Mock(return_value=(report, {}))
        with (patch.dict(sys.modules, {self.module: SimpleNamespace(run_line_hold_replay=run)}),
              patch.dict(os.environ, dict(self.runtime, **{self.secret: 'fixture-only'}), clear=True),
              patch.object(keirin_gorical, 'check_output', return_value=self.head),
              patch.object(keirin_gorical, '_seal_metrics_report') as seal,
              redirect_stdout(StringIO()) as output):
            self.assertEqual(keirin_gorical.main(self.argv), 2)
        self.assertEqual(json.loads(output.getvalue()), report)
        seal.assert_not_called()


class LineHoldOutcomesEntrypointTests(TestCase):
    module = 'race_ai.gorical.line_hold_outcomes'
    secret = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
    head = 'b' * 40
    replay_code = 'c' * 40
    result_commit = 'd' * 40
    workflow = '.github/workflows/keirin-gorical-line-hold-outcomes.yml'
    metrics_scope = 'GORICAL_OFFICIAL_LINE_HOLD_OUTCOMES_METRICS'
    receipt = dict(schema='GORICAL_OFFICIAL_LINE_HOLD_OUTCOMES_V1',
                   scope='RETROSPECTIVE_PUBLIC_TWO_PROVIDER_LINE_HOLD_OUTCOMES',
                   day_jst='2026-12-04', replay_run_id='47222093506', replay_attempt=1,
                   replay_code_sha=replay_code, replay_artifact_id=123, replay_zip_sha256='1' * 64,
                   replay_evidence_sha256='2' * 64, result_commit=result_commit,
                   result_sha256='3' * 64, roster_sha256='4' * 64, cutoff_policy='EXACT_MATCH',
                   evaluated_at='2026-12-04T03:35:00+00:00', result_checked_at='2026-12-04T03:30:00+00:00',
                   cohort_forecasts=4, scored_races=0, distinct_cutoff_scored=0,
                   result_states=dict(matched=0, held=0, pending=0, missing=4, malformed=0, roster_unverified=0),
                   prospective_forecasts=0, official_originals=0, provider_source_requests=0, state_writes=0)
    argv = ['official-line-hold-outcomes', '--repo', '.', '--day', '2026-12-04',
            '--replay-run-id', '47222093506', '--replay-code-sha', replay_code, '--result-commit', result_commit,
            '--sealed-metrics', 'line-hold-outcomes.metrics.sealed.json']
    runtime = dict(LineHoldReplayEntrypointTests.runtime, GITHUB_JOB='official-line-hold-outcomes',
                   GITHUB_WORKFLOW_REF=f'haji84/RACE-AI/{workflow}@refs/heads/main')

    def core(self, evaluate):
        return SimpleNamespace(evaluate=evaluate, SCORE_SCHEMA=self.receipt['schema'], SCOPE=self.receipt['scope'])

    def test_all_held_outcomes_still_seal_and_print_only_allowlisted_counts(self):
        owner = dict(scores={'private': 7.328})
        run = Mock(return_value=(dict(self.receipt, unknown='not public'), owner))
        sealed = dict(self.receipt, metrics_cipher_sha256='f' * 64, evidence_sha256='e' * 64)
        with (patch.dict(sys.modules, {self.module: self.core(run)}),
              patch.dict(os.environ, dict(self.runtime, **{self.secret: 'fixture-only'}), clear=True),
              patch.object(score_privacy, 'OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE', self.metrics_scope, create=True),
              patch.object(keirin_gorical, 'check_output', return_value=self.head),
              patch.object(keirin_gorical, '_seal_metrics_report', return_value=sealed) as seal,
              redirect_stdout(StringIO()) as output):
            self.assertEqual(keirin_gorical.main(self.argv), 0)
            self.assertNotIn(self.secret, os.environ)
        run.assert_called_once_with(Path('.'), '2026-12-04', replay_run_id='47222093506', replay_attempt=1,
                                    replay_code_sha=self.replay_code, result_commit=self.result_commit,
                                    cutoff_policy='EXACT_MATCH',
                                    private_pem=b'fixture-only')
        self.assertEqual(seal.call_args.args[1:], (self.receipt, owner, self.metrics_scope))
        observed = json.loads(output.getvalue())
        self.assertEqual(observed, sealed)
        workflow = (Path(__file__).resolve().parents[1] / self.workflow).read_text()
        keys = json.loads(re.search(r'keys == \(\s*(\[.*?\]) \| sort\)', workflow, re.S)[1])
        self.assertEqual(set(observed), set(keys))

    def test_bad_context_or_inputs_cannot_read_private_data(self):
        for changes, extra, head in (
            ({'GITHUB_REF_PROTECTED': 'false'}, [], self.head),
            ({'GITHUB_EVENT_NAME': 'pull_request'}, [], self.head),
            ({'GITHUB_JOB': 'official-line-hold-replay'}, [], self.head),
            ({'GITHUB_WORKFLOW_REF': 'haji84/RACE-AI/other.yml@refs/heads/main'}, [], self.head),
            ({}, [], '9' * 40),
            ({}, ['--replay-run-id', '0002'], self.head),
            ({}, ['--replay-attempt', '0'], self.head),
            ({}, ['--replay-code-sha', 'main'], self.head),
            ({}, ['--result-commit', 'HEAD'], self.head),
        ):
            with self.subTest(changes=changes, extra=extra, head=head):
                run = Mock()
                with (patch.dict(sys.modules, {self.module: self.core(run)}),
                      patch.dict(os.environ, dict(self.runtime | changes, **{self.secret: 'fixture-only'}), clear=True),
                      patch.object(score_privacy, 'OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE', self.metrics_scope, create=True),
                      patch.object(keirin_gorical, 'check_output', return_value=head), redirect_stderr(StringIO())):
                    self.assertEqual(keirin_gorical.main(self.argv + extra), 2)
                    self.assertEqual(os.environ[self.secret], 'fixture-only')
                run.assert_not_called()

    def test_workflow_only_uses_existing_read_permissions_and_fixed_state_ref(self):
        workflow = (Path(__file__).resolve().parents[1] / self.workflow).read_text()
        self.assertIn("github.event_name == 'workflow_dispatch' && github.repository == 'haji84/RACE-AI'", workflow)
        self.assertIn("github.ref == 'refs/heads/main' && github.ref_protected", workflow)
        self.assertIn('permissions:\n  contents: read\n  actions: read', workflow)
        self.assertNotIn(': write', workflow)
        self.assertIn('fetch-depth: 0', workflow)
        self.assertIn('refs/heads/state/keirin-public-results:refs/remotes/origin/state/keirin-public-results', workflow)
        self.assertIn('gorical-official-line-hold-outcomes-${{ github.run_id }}-${{ github.run_attempt }}', workflow)
