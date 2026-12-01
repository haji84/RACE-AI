"""Diagnose and recover exact forecast replays under isolated numerical settings."""

from collections import Counter
import ctypes
import json
import os
import re
import subprocess
import sys
from time import monotonic

import numpy as np
from numpy._core import _multiarray_umath as numpy_runtime
from numpy.lib.introspect import opt_func_info

from race_ai.keirin_official_nationwide_records import wire
from .model import RankModel
from .policy import digest


MARKETS = ('trifectas', 'exactas')
NUMERIC_ENV = ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'OPENBLAS_DEFAULT_NUM_THREADS',
               'OPENBLAS_CORETYPE', 'NPY_DISABLE_CPU_FEATURES')
MAX_DIAGNOSTIC_CASES = 3
MAX_RECOVERY_CASES = 6
FIXED_HASWELL_AVX2_MAX_CASES = 23
FIXED_HASWELL_AVX2_CONTROL_MAX_CASES = 13
RECOVERY_SECONDS = 40
RECOVERY_ATTEMPT_SECONDS = 5
RECOVERY_ROLES = ('forecast', 'no_history_control')
BACK_RECOVERY_ROLE = 'back_study'
HASWELL_AVX2_PROFILE = 'openblas_haswell_avx2'
HASWELL_AVX2_RUNTIME = dict(exp_kernel='AVX2', blas_kernel='Haswell', blas_threads=4)


def _profiles():
    profiles = {'default': {}, 'single_thread': {'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1',
                                                'OPENBLAS_DEFAULT_NUM_THREADS': '1'}}
    features = numpy_runtime.__cpu_features__
    avx512 = sorted(name for name in numpy_runtime.__cpu_dispatch__
                    if name.startswith('AVX512') and features.get(name))
    if avx512:
        existing = os.environ.get('NPY_DISABLE_CPU_FEATURES', '')
        mask = ','.join(filter(None, [existing, *avx512]))
        profiles['numpy_without_avx512'] = {'NPY_DISABLE_CPU_FEATURES': mask}
    if features.get('AVX2') and features.get('FMA3'):
        profiles['openblas_haswell'] = {'OPENBLAS_CORETYPE': 'HASWELL'}
    if features.get('SSE42'):
        profiles['openblas_nehalem'] = {'OPENBLAS_CORETYPE': 'NEHALEM'}
    return profiles


def _openblas_runtime():
    # The NumPy wheel uses the first spelling on Linux. Builds without
    # OpenBLAS need not expose any of these symbols.
    lib = ctypes.CDLL(numpy_runtime.__file__)
    for prefix, suffix in (('scipy_openblas_', '64_'), ('scipy_openblas_', ''), ('openblas_', '')):
        name = getattr(lib, f'{prefix}get_corename{suffix}', None)
        threads = getattr(lib, f'{prefix}get_num_threads{suffix}', None)
        if name is not None and threads is not None:
            name.restype, threads.restype = ctypes.c_char_p, ctypes.c_int
            value = (name() or b'').decode('ascii')
            if re.fullmatch(r'[A-Za-z0-9_-]{1,32}', value):
                return value, threads()
    return None, None


def numerical_runtime():
    """Return the numerical kernels used by the current inference process."""
    exp_kernel = opt_func_info(func_name='^exp$', signature='float64')['exp']['dd']['current']
    blas_kernel, blas_threads = _openblas_runtime()
    return dict(exp_kernel=exp_kernel, blas_kernel=blas_kernel, blas_threads=blas_threads)


def reported_runtime():
    try:
        return numerical_runtime()
    except (OSError, ValueError, TypeError, KeyError):
        return dict(exp_kernel=None, blas_kernel=None, blas_threads=None)


def _runtime_key(receipt):
    kernels = (receipt['exp_kernel'], receipt['blas_kernel'])
    threads = receipt['blas_threads']
    # NumPy can describe its actual baseline with the compiled feature names.
    kernel_pattern = r'[A-Za-z][A-Za-z0-9_-]{0,31}(?:\([A-Za-z][A-Za-z0-9_]*(?: [A-Za-z][A-Za-z0-9_]*)*\))?'
    if any(value is not None and (type(value) is not str or len(value) > 160 or not re.fullmatch(kernel_pattern, value))
           for value in kernels) or (threads is not None and (type(threads) is not int or not 1 <= threads <= 1024)):
        raise ValueError('NUMERIC_RUNTIME_RESPONSE')
    return (*kernels, threads)


def _runtime_counts(runtimes):
    return [dict(exp_kernel=exp, blas_kernel=blas, blas_threads=threads, cases=cases)
            for (exp, blas, threads), cases in runtimes.items()]


def _worker():
    payload = json.load(sys.stdin)
    row = payload['row']
    row['features'] = np.asarray(row['features'], dtype=np.float64)
    model = RankModel.from_dict(payload['model'])
    if payload.get('order_only') is True:
        from scripts.keirin_dt_r1_order_only_replay import _candidate_wire_forecast

        forecast = _candidate_wire_forecast(model, row, prediction_started_at=payload['prediction_started_at'],
                                            prediction_at=payload['prediction_at'])
        checksum = digest(forecast)
    else:
        forecast = model.distribution(row)
        checksum = digest({market: forecast[market] for market in MARKETS})
    return dict(sha256=checksum, **numerical_runtime())


class OrderNumericalProbe:
    def __init__(self, repo, *, order_only=False):
        self.repo = repo
        self.order_only = order_only
        self.profiles = _profiles()
        self.environment = {name: os.environ[name] for name in NUMERIC_ENV if name in os.environ}
        self.counts = {profile: Counter() for profile in self.profiles}
        self.runtimes = {profile: Counter() for profile in self.profiles}
        self.eligible_cases = 0
        self.probed_cases = 0

    def observe(self, model, row, expected_hash, native_hash, *, prediction_started_at=None, prediction_at=None):
        self.eligible_cases += 1
        if self.probed_cases >= MAX_DIAGNOSTIC_CASES:
            return
        self.probed_cases += 1
        feature_row = wire(dict(row, features=row['features'].tolist()))
        request = dict(model=model.to_dict(), row=feature_row)
        if self.order_only:
            request.update(order_only=True, prediction_started_at=prediction_started_at, prediction_at=prediction_at)
        data = json.dumps(request, allow_nan=False).encode()
        for name, overrides in self.profiles.items():
            counts = self.counts[name]
            environment = dict(self.environment, **overrides)
            environment.update(PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
            try:
                child = subprocess.run([sys.executable, '-m', 'research.chatgpt_dt_r1.replay_numerics'],
                                       cwd=self.repo, input=data, env=environment, timeout=12,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
                receipt = json.loads(child.stdout)
                checksum = receipt['sha256']
                if not re.fullmatch(r'[0-9a-f]{64}', checksum):
                    raise ValueError('NUMERIC_PROBE_RESPONSE')
                runtime = (receipt['exp_kernel'], receipt['blas_kernel'], receipt['blas_threads'])
            except (OSError, TypeError, ValueError, KeyError, subprocess.SubprocessError):
                counts['errors'] += 1
                continue
            counts.update(evaluated=1, expected_matches=checksum == expected_hash,
                          native_matches=checksum == native_hash)
            self.runtimes[name][runtime] += 1

    def report(self):
        profiles = {}
        for name, stats in self.counts.items():
            profiles[name] = dict({field: stats[field] for field in
                                   ('evaluated', 'expected_matches', 'native_matches', 'errors')},
                                  runtimes=_runtime_counts(self.runtimes[name]))
        cases = 'forecasts' if self.order_only else 'controls'
        return {f'eligible_{cases}': self.eligible_cases, f'probed_{cases}': self.probed_cases,
                f'max_{cases}': MAX_DIAGNOSTIC_CASES, 'profiles': profiles}


def _recovery_worker():
    payload = json.load(sys.stdin)
    role = payload['role']
    if role == BACK_RECOVERY_ROLE:
        from .back_official_shadow import replay_pair

        return wire(replay_pair(payload['request']))
    if role not in RECOVERY_ROLES:
        raise ValueError('INVALID_RECOVERY_ROLE')
    from .pipeline import forecast_row

    row = payload['row']
    row['features'] = np.asarray(row['features'], dtype=np.float64)
    forecast = forecast_row(RankModel.from_dict(payload['model']), row,
                            prediction_at=payload['prediction_started_at'], full=role == 'forecast')
    if role == 'forecast':
        forecast.update(prediction_at=payload['prediction_at'],
                        scope='DT_ONLY_FUTURE_SHADOW_PENDING_INDEPENDENT_READBACK',
                        forecast_original_independently_read_back=False, production_promoted=False)
    return wire(forecast)


class ExactReplayRecovery:
    """Try alternate inference settings while retaining the caller's exact admission check."""

    def __init__(self, repo, *, report_profiles=False, confirm_haswell_avx2=False, case_limit=None,
                 confirmed_role='forecast'):
        if (confirmed_role not in (*RECOVERY_ROLES, BACK_RECOVERY_ROLE)
                or (not confirm_haswell_avx2 and confirmed_role != 'forecast')):
            raise ValueError('INVALID_CONFIRMED_RECOVERY_ROLE')
        if case_limit is not None and (confirm_haswell_avx2 or type(case_limit) is not int
                                        or not 1 <= case_limit <= FIXED_HASWELL_AVX2_MAX_CASES):
            raise ValueError('INVALID_RECOVERY_CASE_LIMIT')
        self.repo = repo
        self.environment = {key: os.environ[key] for key in NUMERIC_ENV if key in os.environ}
        profiles = _profiles()
        features = numpy_runtime.__cpu_features__
        if all(features.get(key) for key in ('AVX512F', 'AVX512CD', 'AVX512DQ', 'AVX512BW', 'AVX512VL')):
            profiles = {'openblas_skylakex': {'OPENBLAS_CORETYPE': 'SKYLAKEX'}, **profiles}
        if 'openblas_haswell' in profiles and 'numpy_without_avx512' in profiles:
            profiles[HASWELL_AVX2_PROFILE] = dict(profiles['openblas_haswell'], **profiles['numpy_without_avx512'])
        self.profiles = {}
        self.required_runtime = None
        self.confirmed_role = confirmed_role if confirm_haswell_avx2 else None
        self.case_limit = MAX_RECOVERY_CASES if case_limit is None else case_limit
        if confirm_haswell_avx2:
            self.required_runtime = _runtime_key(HASWELL_AVX2_RUNTIME)
            self.case_limit = (FIXED_HASWELL_AVX2_CONTROL_MAX_CASES if confirmed_role == 'no_history_control'
                               else FIXED_HASWELL_AVX2_MAX_CASES)
            overrides = profiles.get(HASWELL_AVX2_PROFILE)
            if overrides is not None:
                self.profiles[HASWELL_AVX2_PROFILE] = dict(overrides, OMP_NUM_THREADS='4',
                    OPENBLAS_NUM_THREADS='4', OPENBLAS_DEFAULT_NUM_THREADS='4')
        else:
            try:
                native_blas, native_threads = _openblas_runtime()
            except OSError:
                native_blas, native_threads = None, None
            for name, overrides in profiles.items():
                if not overrides or all(self.environment.get(key) == value for key, value in overrides.items()):
                    continue
                core = overrides.get('OPENBLAS_CORETYPE')
                if name == 'single_thread' and native_threads == 1:
                    continue
                if core and native_blas and core.casefold() == native_blas.casefold():
                    continue
                self.profiles[name] = overrides
        self.preferred_profile = None
        self.remaining_seconds = RECOVERY_SECONDS
        self.cases = 0
        self.counts = Counter()
        self.report_profiles = report_profiles or confirm_haswell_avx2
        self.profile_counts = {name: Counter() for name in self.profiles}
        self.profile_runtimes = {name: Counter() for name in self.profiles}
        self.exact_match_runtimes = {name: Counter() for name in self.profiles}
        self.skip_reasons = Counter()

    def recover(self, model, row, *, role, prediction_started_at, prediction_at, matches):
        if role not in RECOVERY_ROLES:
            raise ValueError('INVALID_RECOVERY_REQUEST')

        def payload():
            serialized_row = wire(dict(row, features=row['features'].tolist()))
            return dict(model=model.to_dict(), row=serialized_row, role=role,
                        prediction_started_at=prediction_started_at, prediction_at=prediction_at)

        return self._recover(role, payload, matches)

    def recover_back_pair(self, request, *, matches):
        if self.confirmed_role != BACK_RECOVERY_ROLE or not isinstance(request, dict):
            raise ValueError('INVALID_RECOVERY_REQUEST')
        return self._recover(BACK_RECOVERY_ROLE, lambda: dict(role=BACK_RECOVERY_ROLE, request=wire(request)), matches)

    def _recover(self, role, payload, matches):
        if not callable(matches) or (self.confirmed_role is not None and role != self.confirmed_role):
            raise ValueError('INVALID_RECOVERY_REQUEST')
        if self.cases >= self.case_limit or self.remaining_seconds <= 0 or not self.profiles:
            self.counts['skipped'] += 1
            if self.report_profiles:
                reason = 'fixed_profile_unavailable' if self.required_runtime else 'no_alternate_profiles'
                if self.cases >= self.case_limit:
                    reason = 'case_limit'
                elif self.remaining_seconds <= 0:
                    reason = 'time_limit'
                self.skip_reasons[reason] += 1
            return None
        self.cases += 1
        started = monotonic()
        try:
            request = json.dumps(payload(), allow_nan=False).encode()
            profiles = sorted(self.profiles, key=lambda name: name != self.preferred_profile)
            for position, profile in enumerate(profiles):
                remaining = self.remaining_seconds - (monotonic() - started)
                if remaining <= 0:
                    if self.report_profiles:
                        self.counts['profile_attempts_skipped_for_time'] += len(profiles) - position
                    break
                environment = dict(self.environment, **self.profiles[profile])
                environment.update(PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
                self.counts['attempted'] += 1
                stats = self.profile_counts[profile]
                if self.report_profiles:
                    stats['attempted'] += 1
                try:
                    mode = '--recover-with-runtime' if self.report_profiles else '--recover'
                    child = subprocess.run(
                        [sys.executable, '-m', 'research.chatgpt_dt_r1.replay_numerics', mode],
                        cwd=self.repo, input=request, env=environment,
                        timeout=min(RECOVERY_ATTEMPT_SECONDS, remaining), stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, check=True)
                    candidate = json.loads(child.stdout)
                    if self.report_profiles:
                        runtime = _runtime_key(candidate['runtime'])
                        candidate = candidate['forecast']
                    if type(candidate) is not dict or candidate.get('status') != 'READY':
                        raise ValueError('INVALID_RECOVERY_RESPONSE')
                    if self.report_profiles:
                        stats['evaluated'] += 1
                        self.profile_runtimes[profile][runtime] += 1
                    if self.required_runtime and runtime != self.required_runtime:
                        self.counts['runtime_unconfirmed'] += 1
                        continue
                    if matches(candidate) is True:
                        self.preferred_profile = profile
                        self.counts['matched'] += 1
                        if self.report_profiles:
                            stats['exact_matches'] += 1
                            self.exact_match_runtimes[profile][runtime] += 1
                        return candidate
                except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
                    self.counts['errors'] += 1
                    if self.report_profiles:
                        stats['errors'] += 1
        except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
            self.counts['errors'] += 1
        finally:
            self.remaining_seconds -= monotonic() - started
        return None

    def report(self):
        report = dict(cases=self.cases, max_cases=self.case_limit, max_seconds=RECOVERY_SECONDS,
                      **{name: self.counts[name] for name in ('attempted', 'matched', 'errors', 'skipped')})
        if self.report_profiles:
            report.update(skip_reasons=dict(self.skip_reasons),
                profile_attempts_skipped_for_time=self.counts['profile_attempts_skipped_for_time'],
                profiles={name: dict({key: count[key] for key in ('attempted', 'evaluated', 'exact_matches', 'errors')},
                                     runtimes=_runtime_counts(self.profile_runtimes[name]),
                                     exact_match_runtimes=_runtime_counts(self.exact_match_runtimes[name]))
                          for name, count in self.profile_counts.items()})
        if self.required_runtime:
            report.update(required_runtime=dict(HASWELL_AVX2_RUNTIME), runtime_unconfirmed=self.counts['runtime_unconfirmed'])
        return report


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['--recover']:
            receipt = _recovery_worker()
        elif sys.argv[1:] == ['--recover-with-runtime']:
            receipt = dict(forecast=_recovery_worker(), runtime=reported_runtime())
        elif not sys.argv[1:]:
            receipt = _worker()
        else:
            raise ValueError('INVALID_REPLAY_MODE')
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit(2) from None
    print(json.dumps(receipt, sort_keys=True, allow_nan=False))
