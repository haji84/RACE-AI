"""Synthetic checks for the source-free inference subprocess."""

from pathlib import Path
from types import SimpleNamespace
import json
import unittest
from unittest.mock import patch

import numpy as np

from research.chatgpt_dt_r1 import replay_numerics
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.pipeline import forecast_row
from research.chatgpt_dt_r1.policy import digest
from research.chatgpt_dt_r1.replay_numerics import OrderNumericalProbe


class OrderNumericalProbeTests(unittest.TestCase):
    def test_default_subprocess_reproduces_exact_market_with_no_values_in_report(self):
        model = RankModel.zero(('synthetic',))
        model.weights[:, 0] = [1., 2., -1., .25]
        row = dict(riders=[{'car': car} for car in (1, 2, 3, 4)],
                   feature_names=model.feature_names, features=np.arange(4.).reshape(-1, 1),
                   lines_known=False)
        markets = model.distribution(row)
        expected = digest({market: markets[market] for market in ('trifectas', 'exactas')})
        repo = Path(__file__).resolve().parents[2]
        with patch.dict('os.environ', {'GITHUB_TOKEN': 'fixture_token',
                                      'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture_key'}):
            probe = OrderNumericalProbe(repo)
            probe.observe(model, row, expected, expected)
        report = probe.report()
        self.assertEqual(report['probed_controls'], 1)
        self.assertEqual(report['profiles']['default']['expected_matches'], 1)
        self.assertEqual(report['profiles']['default']['native_matches'], 1)
        rendered = str(report)
        for value in ('fixture_token', 'fixture_key', expected, 'cars', 'probability'):
            self.assertNotIn(value, rendered)


class ExactReplayRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(__file__).resolve().parents[2]
        self.model = RankModel.zero(('synthetic',))
        self.model.weights[:, 0] = [1., 2., -1., .25]
        self.model.fit_meta.update(created_at='2029-01-01T00:00:00+00:00', training_last_day='2028-12-31')
        self.row = dict(race_id='203001159801', day='2030-01-15', cohort='prospective',
                        riders=[{'car': car} for car in (1, 2, 3, 4)],
                        feature_names=self.model.feature_names, features=np.arange(4.).reshape(-1, 1),
                        lines_known=False, input_sha256='a' * 64, source_attestation_sha256='b' * 64,
                        cutoff_at='2030-01-15T03:00:00+00:00', available_at='2030-01-15T01:00:00+00:00')
        self.start = '2030-01-15T02:00:00+00:00'
        self.sealed = '2030-01-15T02:01:00+00:00'

    def test_subprocess_matches_each_original_role_using_its_own_clock_and_shape(self):
        with (
            patch.object(replay_numerics, '_profiles', return_value={
                'default': {}, 'alternative': {'OPENBLAS_NUM_THREADS': '1'}
            }),
            patch.object(replay_numerics.numpy_runtime, '__cpu_features__', {}),
            patch.dict('os.environ', {'OPENBLAS_NUM_THREADS': '2', 'GITHUB_TOKEN': 'fixture_token',
                                      'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture_key'}),
        ):
            recovery = replay_numerics.ExactReplayRecovery(self.repo)
            for role in ('forecast', 'no_history_control'):
                with self.subTest(role=role):
                    expected = forecast_row(self.model, self.row, prediction_at=self.start, full=role == 'forecast')
                    if role == 'forecast':
                        expected.update(prediction_at=self.sealed,
                                        scope='DT_ONLY_FUTURE_SHADOW_PENDING_INDEPENDENT_READBACK',
                                        forecast_original_independently_read_back=False, production_promoted=False)
                    recovered = recovery.recover(self.model, self.row, role=role,
                                                 prediction_started_at=self.start, prediction_at=self.sealed,
                                                 matches=lambda candidate: digest(candidate) == digest(expected))
                    self.assertEqual(recovered, expected)
        report = str(recovery.report())
        for value in ('fixture_token', 'fixture_key', self.row['race_id'], 'probability'):
            self.assertNotIn(value, report)

    def test_nonmatching_attempts_use_only_alternate_profiles_and_stop_after_six_cases(self):
        with (
            patch.object(replay_numerics, '_profiles', return_value={
                'default': {}, 'alternative': {'OPENBLAS_NUM_THREADS': '1'}
            }),
            patch.object(replay_numerics.numpy_runtime, '__cpu_features__', {}),
            patch.dict('os.environ', {'OPENBLAS_NUM_THREADS': '2', 'GITHUB_TOKEN': 'fixture_token',
                                      'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture_key'}),
            patch.object(replay_numerics.subprocess, 'run',
                         return_value=SimpleNamespace(stdout=b'{"status":"READY"}')) as run,
        ):
            recovery = replay_numerics.ExactReplayRecovery(self.repo)
            for _ in range(7):
                self.assertIsNone(recovery.recover(self.model, self.row, role='forecast',
                                                   prediction_started_at=self.start, prediction_at=self.sealed,
                                                   matches=lambda _: False))
            self.assertEqual(run.call_count, 6)
            for attempt in run.call_args_list:
                self.assertEqual(attempt.kwargs['env']['OPENBLAS_NUM_THREADS'], '1')
                self.assertNotIn('GITHUB_TOKEN', attempt.kwargs['env'])
                self.assertNotIn('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', attempt.kwargs['env'])

    def test_diagnostic_classifies_case_limit_and_keeps_only_effective_runtime_and_counts(self):
        candidate = {'status': 'READY', 'private_fixture_value': self.row['race_id']}
        runtime = dict(exp_kernel='AVX2', blas_kernel='Haswell', blas_threads=1)
        other_runtime = dict(runtime, blas_kernel='Nehalem')
        replies = [SimpleNamespace(stdout=json.dumps(dict(forecast=candidate, runtime=value)).encode())
                   for value in (runtime, *([other_runtime] * 5))]
        with (patch.object(replay_numerics, '_profiles', return_value={'alternative': {'OPENBLAS_NUM_THREADS': '1'}}),
              patch.object(replay_numerics.numpy_runtime, '__cpu_features__', {}),
              patch.dict('os.environ', {'OPENBLAS_NUM_THREADS': '2'}),
              patch.object(replay_numerics.subprocess, 'run', side_effect=replies) as run):
            recovery = replay_numerics.ExactReplayRecovery(self.repo, report_profiles=True)
            for case in range(7):
                recovery.recover(self.model, self.row, role='forecast', prediction_started_at=self.start,
                                 prediction_at=self.sealed, matches=lambda _: case == 0)
        self.assertEqual(run.call_count, 6)
        self.assertEqual(run.call_args.args[0][-1], '--recover-with-runtime')
        report = recovery.report()
        self.assertEqual(report['skip_reasons'], {'case_limit': 1})
        self.assertEqual(report['profiles']['alternative'], dict(attempted=6, evaluated=6,
            exact_matches=1, errors=0, runtimes=[dict(runtime, cases=1), dict(other_runtime, cases=5)],
            exact_match_runtimes=[dict(runtime, cases=1)]))
        self.assertNotIn(self.row['race_id'], str(report))
        self.assertNotIn('private_fixture_value', str(report))

    def test_fixed_confirmation_uses_one_pinned_profile_and_rejects_other_effective_runtimes(self):
        candidate = {'status': 'READY'}
        runtime = dict(exp_kernel='AVX2', blas_kernel='Haswell', blas_threads=4)
        replies = [dict(forecast=candidate, runtime=dict(runtime, blas_threads=2)),
                   dict(forecast=candidate, runtime=runtime),
                   dict(forecast=candidate, runtime=runtime)]
        profiles = {'openblas_haswell': {'OPENBLAS_CORETYPE': 'HASWELL'},
                    'numpy_without_avx512': {'NPY_DISABLE_CPU_FEATURES': 'AVX512F'},
                    'alternative': {'OPENBLAS_NUM_THREADS': '1'}}
        with (patch.object(replay_numerics, '_profiles', return_value=profiles),
              patch.object(replay_numerics.numpy_runtime, '__cpu_features__', {}),
              patch.object(replay_numerics.subprocess, 'run', side_effect=[
                  SimpleNamespace(stdout=json.dumps(reply).encode()) for reply in replies]) as run):
            recovery = replay_numerics.ExactReplayRecovery(self.repo, confirm_haswell_avx2=True)
            for checksum_exact, expected in ((True, None), (False, None), (True, candidate)):
                self.assertEqual(recovery.recover(self.model, self.row, role='forecast',
                    prediction_started_at=self.start, prediction_at=self.sealed, matches=lambda _: checksum_exact), expected)
            with self.assertRaisesRegex(ValueError, 'INVALID_RECOVERY_REQUEST'):
                recovery.recover(self.model, self.row, role='no_history_control', prediction_started_at=self.start,
                                 prediction_at=self.sealed, matches=lambda _: True)
        self.assertEqual(run.call_count, 3)
        for call in run.call_args_list:
            environment = call.kwargs['env']
            self.assertEqual((environment['OPENBLAS_CORETYPE'], environment['NPY_DISABLE_CPU_FEATURES'],
                              environment['OPENBLAS_NUM_THREADS']), ('HASWELL', 'AVX512F', '4'))
        report = recovery.report()
        self.assertEqual((report['max_cases'], report['max_seconds']), (23, 40))
        self.assertEqual(report['runtime_unconfirmed'], 1)
        self.assertEqual(report['required_runtime'], runtime)
        self.assertEqual(set(report['profiles']), {'openblas_haswell_avx2'})
        self.assertEqual(report['profiles']['openblas_haswell_avx2']['exact_match_runtimes'], [dict(runtime, cases=1)])

    def test_fixed_no_history_confirmation_has_an_independent_role_and_case_budget(self):
        profiles = {'openblas_haswell': {'OPENBLAS_CORETYPE': 'HASWELL'},
                    'numpy_without_avx512': {'NPY_DISABLE_CPU_FEATURES': 'AVX512F'}}
        runtime = dict(exp_kernel='AVX2', blas_kernel='Haswell', blas_threads=4)
        candidate = dict(status='READY', markets_sha256='f' * 64)
        good = dict(forecast=candidate, runtime=runtime)
        wrong_runtime = dict(good, runtime=dict(runtime, blas_threads=2))
        wrong_hash = dict(good, forecast=dict(candidate, markets_sha256='e' * 64))
        cases = [wrong_runtime, wrong_hash, *([good] * 12)]
        responses = [SimpleNamespace(stdout=json.dumps(case).encode()) for case in cases]
        expected = digest(candidate)

        def attempt(recovery, role, matches=lambda forecast: digest(forecast) == expected):
            return recovery.recover(self.model, self.row, role=role, prediction_started_at=self.start,
                                    prediction_at=self.sealed, matches=matches)

        with (patch.object(replay_numerics, '_profiles', return_value=profiles),
              patch.object(replay_numerics.numpy_runtime, '__cpu_features__', {}),
              patch.object(replay_numerics.subprocess, 'run', side_effect=responses) as run,
              patch.object(replay_numerics, 'monotonic', return_value=0)):
            cold = replay_numerics.ExactReplayRecovery(self.repo, confirm_haswell_avx2=True,
                                                       confirmed_role='no_history_control')
            warm = replay_numerics.ExactReplayRecovery(self.repo, confirm_haswell_avx2=True,
                                                       confirmed_role='forecast')
            with self.assertRaisesRegex(ValueError, 'INVALID_RECOVERY_REQUEST'):
                attempt(cold, 'forecast')
            with self.assertRaisesRegex(ValueError, 'INVALID_RECOVERY_REQUEST'):
                attempt(cold, 'no_history_control', matches=None)
            for index in range(14):
                self.assertEqual(attempt(cold, 'no_history_control'), candidate if 2 <= index < 13 else None)
            self.assertEqual(run.call_count, 13)
            self.assertEqual(warm.cases, 0)
            self.assertEqual(attempt(warm, 'forecast'), candidate)
        report = cold.report()
        self.assertEqual((report['max_cases'], report['max_seconds'], report['matched']), (13, 40, 11))
        self.assertEqual(report['runtime_unconfirmed'], 1)
        self.assertEqual(report['skip_reasons'], {'case_limit': 1})
        self.assertEqual(warm.report()['max_cases'], 23)
        self.assertEqual([json.loads(call.kwargs['input'])['role'] for call in run.call_args_list],
                         ['no_history_control'] * 13 + ['forecast'])
        with self.assertRaisesRegex(ValueError, 'INVALID_CONFIRMED_RECOVERY_ROLE'):
            replay_numerics.ExactReplayRecovery(self.repo, confirmed_role='no_history_control')
        with self.assertRaisesRegex(ValueError, 'INVALID_CONFIRMED_RECOVERY_ROLE'):
            replay_numerics.ExactReplayRecovery(self.repo, confirm_haswell_avx2=True, confirmed_role='other')

    def test_configured_limit_covers_seven_no_history_controls(self):
        response = SimpleNamespace(stdout=json.dumps(dict(status='READY', value='exact')).encode())
        with (
            patch.object(replay_numerics, '_profiles', return_value={'alternative': {'OPENBLAS_NUM_THREADS': '1'}}),
            patch.object(replay_numerics, '_openblas_runtime', return_value=('Haswell', 4)),
            patch.object(replay_numerics.numpy_runtime, '__cpu_features__', {}),
            patch.dict('os.environ', {'OPENBLAS_NUM_THREADS': '4'}),
            patch.object(replay_numerics.subprocess, 'run', return_value=response) as run,
        ):
            recovery = replay_numerics.ExactReplayRecovery(self.repo, case_limit=7)
            for case in range(8):
                actual = recovery.recover(self.model, self.row, role='no_history_control',
                    prediction_started_at=self.start, prediction_at=self.sealed,
                    matches=lambda trial: trial['value'] == 'exact')
                self.assertEqual(actual, dict(status='READY', value='exact') if case < 7 else None)
        self.assertEqual(run.call_count, 7)
        self.assertEqual(recovery.report(), dict(
            cases=7, max_cases=7, max_seconds=40, attempted=7, matched=7, errors=0, skipped=1))
        with self.assertRaisesRegex(ValueError, 'INVALID_RECOVERY_CASE_LIMIT'):
            replay_numerics.ExactReplayRecovery(self.repo, case_limit=24)
        with self.assertRaisesRegex(ValueError, 'INVALID_RECOVERY_CASE_LIMIT'):
            replay_numerics.ExactReplayRecovery(self.repo, case_limit=7, confirm_haswell_avx2=True)

    def test_back_pair_recovery_has_a_fixed_runtime_and_passes_only_prepared_input(self):
        profiles = {'openblas_haswell': {'OPENBLAS_CORETYPE': 'HASWELL'},
                    'numpy_without_avx512': {'NPY_DISABLE_CPU_FEATURES': 'AVX512F'}}
        runtime = dict(exp_kernel='AVX2', blas_kernel='Haswell', blas_threads=4)
        candidate = {'status': 'READY', 'synthetic_pair': 1}
        good = dict(forecast=candidate, runtime=runtime)
        wrong = dict(good, runtime=dict(runtime, exp_kernel='AVX512_SKX'))
        responses = [SimpleNamespace(stdout=json.dumps(item).encode()) for item in (wrong, good)]
        prepared = {'history': [{'fixture': 1}], 'prediction_at': self.start}
        with (patch.object(replay_numerics, '_profiles', return_value=profiles),
              patch.object(replay_numerics.numpy_runtime, '__cpu_features__', {}),
              patch.dict('os.environ', {'GITHUB_TOKEN': 'fixture_token',
                                        'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture_key'}),
              patch.object(replay_numerics.subprocess, 'run', side_effect=responses) as run):
            recovery = replay_numerics.ExactReplayRecovery(self.repo, confirm_haswell_avx2=True,
                                                           confirmed_role='back_study')
            self.assertIsNone(recovery.recover_back_pair(prepared, matches=lambda pair: pair == candidate))
            self.assertEqual(recovery.recover_back_pair(prepared, matches=lambda pair: pair == candidate), candidate)
        self.assertEqual(recovery.report()['matched'], 1)
        self.assertEqual(recovery.report()['runtime_unconfirmed'], 1)
        self.assertEqual((recovery.report()['max_cases'], recovery.report()['max_seconds']), (23, 40))
        for call in run.call_args_list:
            self.assertEqual(json.loads(call.kwargs['input']), {'role': 'back_study', 'request': prepared})
            self.assertNotIn('GITHUB_TOKEN', call.kwargs['env'])
            self.assertNotIn('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', call.kwargs['env'])
        self.assertNotIn('synthetic_pair', str(recovery.report()))

    def test_fixed_confirmation_stops_at_twenty_three_cases_or_the_shared_time_budget(self):
        profile = {'openblas_haswell': {'OPENBLAS_CORETYPE': 'HASWELL'},
                   'numpy_without_avx512': {'NPY_DISABLE_CPU_FEATURES': 'AVX512F'}}
        runtime = dict(exp_kernel='AVX2', blas_kernel='Haswell', blas_threads=4)
        stdout = json.dumps(dict(forecast={'status': 'READY'}, runtime=runtime)).encode()
        with (patch.object(replay_numerics, '_profiles', return_value=profile),
              patch.object(replay_numerics.numpy_runtime, '__cpu_features__', {}),
              patch.object(replay_numerics.subprocess, 'run', return_value=SimpleNamespace(stdout=stdout)) as run,
              patch.object(replay_numerics, 'monotonic', return_value=0)):
            recovery = replay_numerics.ExactReplayRecovery(self.repo, confirm_haswell_avx2=True)
            def check():
                return recovery.recover(self.model, self.row, role='forecast', prediction_started_at=self.start,
                                        prediction_at=self.sealed, matches=lambda _: False)

            for _ in range(24):
                self.assertIsNone(check())
            self.assertEqual(run.call_count, 23)
            self.assertEqual(recovery.report()['skip_reasons'], {'case_limit': 1})
            recovery = replay_numerics.ExactReplayRecovery(self.repo, confirm_haswell_avx2=True)
            run.reset_mock()
            with patch.object(replay_numerics, 'monotonic', side_effect=(0., 39., 41.)):
                self.assertIsNone(check())
                self.assertIsNone(check())
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.kwargs['timeout'], 1.)
            self.assertEqual(recovery.report()['skip_reasons'], {'time_limit': 1})

    def test_diagnostic_worker_reports_its_runtime_without_changing_the_exact_match(self):
        with (patch.object(replay_numerics, '_profiles', return_value={'alternate': {'OMP_NUM_THREADS': '1'}}),
              patch.object(replay_numerics.numpy_runtime, '__cpu_features__', {}),
              patch.dict('os.environ', {'OMP_NUM_THREADS': '2'})):
            recovery = replay_numerics.ExactReplayRecovery(self.repo, report_profiles=True)
            expected = forecast_row(self.model, self.row, prediction_at=self.start, full=True)
            expected.update(prediction_at=self.sealed, scope='DT_ONLY_FUTURE_SHADOW_PENDING_INDEPENDENT_READBACK',
                            forecast_original_independently_read_back=False, production_promoted=False)
            result = recovery.recover(self.model, self.row, role='forecast', prediction_started_at=self.start,
                prediction_at=self.sealed, matches=lambda candidate: digest(candidate) == digest(expected))
        self.assertEqual(result, expected)
        profile = recovery.report()['profiles']['alternate']
        self.assertEqual(profile['exact_matches'], 1)
        self.assertEqual(len(profile['runtimes']), 1)
        self.assertEqual(set(profile['runtimes'][0]), {'exp_kernel', 'blas_kernel', 'blas_threads', 'cases'})

    def test_timeout_spends_recovery_budget_without_admitting_a_result(self):
        with (
            patch.object(replay_numerics, 'RECOVERY_SECONDS', 1),
            patch.object(replay_numerics, 'monotonic', side_effect=[10., 10., 11.]),
            patch.object(replay_numerics, '_profiles', return_value={'alternate': {'OPENBLAS_NUM_THREADS': '1'}}),
            patch.object(replay_numerics.numpy_runtime, '__cpu_features__', {}),
            patch.dict('os.environ', {'OPENBLAS_NUM_THREADS': '2'}),
            patch.object(replay_numerics.subprocess, 'run',
                         side_effect=replay_numerics.subprocess.TimeoutExpired('fixture', 1)) as run,
        ):
            recovery = replay_numerics.ExactReplayRecovery(self.repo)
            for _ in range(2):
                self.assertIsNone(recovery.recover(self.model, self.row, role='forecast',
                                                   prediction_started_at=self.start, prediction_at=self.sealed,
                                                   matches=lambda _: self.fail('no candidate produced')))
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs['timeout'], 1)
        self.assertEqual(recovery.report()['errors'], 1)
        self.assertEqual(recovery.report()['skipped'], 1)

    def test_hosts_with_both_kernels_can_replay_in_avx2_for_both_libraries(self):
        with (patch.object(replay_numerics, '_profiles', return_value={
                'default': {}, 'numpy_without_avx512': {'NPY_DISABLE_CPU_FEATURES': 'AVX512_SKX'},
                'openblas_haswell': {'OPENBLAS_CORETYPE': 'HASWELL'}}),
              patch.object(replay_numerics, '_openblas_runtime', return_value=('SkylakeX', 4)),
              patch.object(replay_numerics.numpy_runtime, '__cpu_features__', {}),
              patch.dict('os.environ', {}, clear=True)):
            recovery = replay_numerics.ExactReplayRecovery(self.repo)
        self.assertEqual(recovery.profiles['openblas_haswell_avx2'], {
            'NPY_DISABLE_CPU_FEATURES': 'AVX512_SKX', 'OPENBLAS_CORETYPE': 'HASWELL'})

    def test_rejects_failed_and_malformed_subprocess_replies_before_matching(self):
        with (
            patch.object(replay_numerics, '_profiles', return_value={
                'alternate': {'OPENBLAS_NUM_THREADS': '1'}, 'another': {'OMP_NUM_THREADS': '1'}
            }),
            patch.object(replay_numerics.numpy_runtime, '__cpu_features__', {}),
            patch.dict('os.environ', {'OPENBLAS_NUM_THREADS': '2', 'OMP_NUM_THREADS': '2'}),
            patch.object(replay_numerics.subprocess, 'run', side_effect=[
                SimpleNamespace(stdout=b'{"status":"HOLD"}'), SimpleNamespace(stdout=b'invalid JSON')
            ]),
        ):
            recovery = replay_numerics.ExactReplayRecovery(self.repo)
            self.assertIsNone(recovery.recover(self.model, self.row, role='forecast',
                                               prediction_started_at=self.start, prediction_at=self.sealed,
                                               matches=lambda _: self.fail('reply was not a READY forecast')))
        self.assertEqual(recovery.report()['errors'], 2)
