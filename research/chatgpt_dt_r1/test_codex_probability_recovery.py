"""Source-free exact Codex probability retry checks."""

from copy import deepcopy
from dataclasses import replace
import json
from math import nextafter
import os
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1 import codex_probability_recovery as recovery
from research.chatgpt_dt_r1 import replay_numerics
from research.chatgpt_dt_r1.policy import digest
from research.chatgpt_dt_r1 import test_codex_future_candidate as fixture_module


NATIVE = dict(exp_kernel='AVX512_SKX', blas_kernel='SkylakeX', blas_threads=4)
ALTERNATE = dict(NATIVE, exp_kernel='AVX2')
MASK = {'numpy_without_avx512': {'NPY_DISABLE_CPU_FEATURES': 'AVX512_SKX'}}
MODULE = 'research.chatgpt_dt_r1.codex_probability_recovery'


class CodexProbabilityRecoveryTests(unittest.TestCase):
    def setUp(self):
        fixture = fixture_module.CodexFutureCandidateTests()
        fixture.setUp()
        self.row, self.candidate = fixture.project(), fixture.load()
        self.forecast = recovery.codex_future_candidate.forecast(
            self.candidate, self.row, generated_or_started_at=fixture.at)
        self.markets = {key: self.forecast[key] for key in replay_numerics.MARKETS}
        self.native = deepcopy(self.forecast)
        ticket = self.native['exactas'][0]
        ticket['probability'] = nextafter(ticket['probability'], 1.)

    def probe(self, native=NATIVE, profiles=MASK):
        with (patch.object(replay_numerics, '_profiles', return_value=profiles),
              patch.object(replay_numerics, 'reported_runtime', return_value=native)):
            return recovery.CodexProbabilityRecovery(fixture_module.ROOT)

    def try_recover(self, probe, *, matches=None):
        return probe.recover(self.candidate, self.row, self.native,
                             matches=matches or (lambda rebuilt: digest(rebuilt) == digest(self.forecast)))

    def response(self, *, runtime=ALTERNATE, markets=None):
        return SimpleNamespace(stdout=json.dumps(dict(runtime=runtime, markets=self.markets if markets is None
                                                     else markets)).encode())

    def test_measured_alternate_recovers_only_the_exact_full_digest_and_isolates_stdin(self):
        secrets = {'GITHUB_TOKEN': 'fixture-token', 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture-key',
                   'OPENBLAS_NUM_THREADS': '4'}
        with patch.dict(os.environ, secrets, clear=True):
            probe = self.probe()
        with patch.object(recovery.subprocess, 'run', return_value=self.response()) as run:
            self.assertEqual(self.try_recover(probe), self.forecast)
        command, = run.call_args.args
        self.assertEqual(command, [sys.executable, '-m', MODULE])
        options = run.call_args.kwargs
        self.assertEqual(options['env'], dict(OPENBLAS_NUM_THREADS='4', NPY_DISABLE_CPU_FEATURES='AVX512_SKX',
                                              PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1'))
        self.assertEqual(set(json.loads(options['input'])), {'cars', 'logits', 'groups', 'offsets', 'temperature'})
        self.assertEqual(options['stderr'], subprocess.DEVNULL)
        self.assertLessEqual(options['timeout'], replay_numerics.RECOVERY_ATTEMPT_SECONDS)
        self.assertEqual(probe.report()['matched'], 1)
        for value in ('fixture-key', 'fixture-token', self.row['race_id'], self.row['input_sha256']):
            self.assertNotIn(value, str(probe.report()))

    def test_unsupported_runtime_never_attempts_to_run_a_child(self):
        for native, profiles in ((dict(NATIVE, exp_kernel='AVX2'), MASK), (NATIVE, {})):
            with self.subTest(native=native, profiles=profiles), patch.object(recovery.subprocess, 'run') as run:
                probe = self.probe(native, profiles)
                self.assertIsNone(self.try_recover(probe))
                run.assert_not_called()
                self.assertEqual(probe.report()['skipped'], 1)

    def test_failed_native_runtime_introspection_disables_only_the_retry(self):
        with patch.object(replay_numerics, 'reported_runtime', side_effect=RuntimeError):
            failed = recovery.CodexProbabilityRecovery(fixture_module.ROOT)
        for probe in (failed, self.probe(native={}), self.probe(native=dict(NATIVE, blas_threads='unsafe'))):
            with self.subTest(report=probe.report()):
                self.assertIsNone(self.try_recover(probe))
                self.assertFalse(probe.report()['profile_available'])
                self.assertEqual(probe.report()['native_runtime'],
                                 dict(exp_kernel=None, blas_kernel=None, blas_threads=None))

    def test_timeout_spends_the_remaining_budget_without_a_second_attempt(self):
        probe = self.probe()
        timeout = subprocess.TimeoutExpired(MODULE, replay_numerics.RECOVERY_ATTEMPT_SECONDS)
        with (patch.object(recovery.subprocess, 'run', side_effect=timeout) as run,
              patch.object(recovery, 'monotonic', side_effect=[0., 0., replay_numerics.RECOVERY_SECONDS])):
            self.assertIsNone(self.try_recover(probe))
            self.assertIsNone(self.try_recover(probe))
        run.assert_called_once()
        self.assertEqual(probe.report()['errors'], 1)
        self.assertEqual(probe.report()['skipped'], 1)

    def test_wrong_runtime_or_malformed_markets_never_reach_full_digest_matcher(self):
        extra_field = json.dumps(dict(runtime=ALTERNATE, markets=self.markets, unknown=True)).encode()
        for response, counter in ((self.response(runtime=NATIVE), 'runtime_unconfirmed'),
                                  (self.response(runtime=dict(ALTERNATE, blas_threads=1)), 'runtime_unconfirmed'),
                                  (self.response(markets={'exactas': []}), 'errors'),
                                  (SimpleNamespace(stdout=extra_field), 'errors'),
                                  (SimpleNamespace(stdout=b'{invalid'), 'errors')):
            with self.subTest(counter=counter), patch.object(recovery.subprocess, 'run', return_value=response):
                probe, matches = self.probe(), Mock(return_value=True)
                self.assertIsNone(self.try_recover(probe, matches=matches))
                matches.assert_not_called()
                self.assertEqual(probe.report()[counter], 1)

    def test_full_mismatch_cannot_recover_and_attempts_stop_at_shared_budget(self):
        probe, matches = self.probe(), Mock(return_value=False)
        with patch.object(recovery.subprocess, 'run', return_value=self.response()) as run:
            for _ in range(replay_numerics.MAX_RECOVERY_CASES + 1):
                self.assertIsNone(self.try_recover(probe, matches=matches))
        self.assertEqual(run.call_count, replay_numerics.MAX_RECOVERY_CASES)
        self.assertEqual(probe.report()['matched'], 0)
        self.assertEqual(probe.report()['skipped'], 1)

    def test_real_worker_returns_only_markets_and_measured_runtime_for_a_synthetic_basis(self):
        request = json.dumps(recovery._basis_request(self.candidate, self.row), allow_nan=False).encode()
        environment = dict(OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1',
                           OPENBLAS_DEFAULT_NUM_THREADS='1', PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
        kwargs = dict(cwd=fixture_module.ROOT, env=environment, timeout=15,
                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        child = subprocess.run([sys.executable, '-m', MODULE], input=request, check=True, **kwargs)
        result = json.loads(child.stdout)
        self.assertEqual(set(result), {'markets', 'runtime'})
        self.assertEqual(set(result['runtime']), {'exp_kernel', 'blas_kernel', 'blas_threads'})
        self.assertEqual(set(result['markets']), set(self.markets))
        for market, tickets in result['markets'].items():
            self.assertEqual({tuple(ticket['cars']) for ticket in tickets},
                             {tuple(ticket['cars']) for ticket in self.markets[market]})
            self.assertAlmostEqual(sum(ticket['probability'] for ticket in tickets), 1.0, places=12)
        malformed = subprocess.run([sys.executable, '-m', MODULE], input=b'{}', **kwargs)
        self.assertEqual((malformed.returncode, malformed.stdout, malformed.stderr), (2, b'', b''))

    def test_real_measured_alternate_recovers_a_synthetic_original(self):
        probe = recovery.CodexProbabilityRecovery(fixture_module.ROOT)
        if not probe.report()['profile_available']:
            self.skipTest('Measured AVX512_SKX and an alternate NumPy mask are required')
        candidate = replace(self.candidate, temperature=1.1)
        native = recovery.codex_future_candidate.forecast(
            candidate, self.row, generated_or_started_at=self.forecast['prediction_at'])
        request = json.dumps(recovery._basis_request(candidate, self.row), allow_nan=False).encode()
        child = subprocess.run([sys.executable, '-m', MODULE], input=request,
                               cwd=fixture_module.ROOT, env=probe.environment, timeout=15,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
        result = json.loads(child.stdout)
        expected_runtime = dict(probe.report()['native_runtime'], exp_kernel='AVX2')
        if result['runtime'] != expected_runtime:
            self.skipTest('The child did not measure AVX2 with the original BLAS profile')
        alternate = recovery.validate_forecast(dict(native, **result['markets']))
        expected = digest(alternate)
        if digest(native) == expected:
            self.skipTest('The two measured kernels agreed on this fixture')
        rebuilt = probe.recover(candidate, self.row, native, matches=lambda forecast: digest(forecast) == expected)
        self.assertEqual(rebuilt, alternate)
        self.assertEqual(probe.report()['matched'], 1)
