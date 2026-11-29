"""Compare exact control-market hashes under isolated numerical settings."""

from collections import Counter
import ctypes
import json
import os
import re
import subprocess
import sys

import numpy as np
from numpy._core import _multiarray_umath as numpy_runtime
from numpy.lib.introspect import opt_func_info

from race_ai.keirin_official_nationwide_records import wire
from .model import RankModel
from .policy import digest


MARKETS = ('trifectas', 'exactas')
NUMERIC_ENV = ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'OPENBLAS_DEFAULT_NUM_THREADS',
               'OPENBLAS_CORETYPE', 'NPY_DISABLE_CPU_FEATURES')
MAX_CONTROLS = 3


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


def _worker():
    payload = json.load(sys.stdin)
    row = payload['row']
    row['features'] = np.asarray(row['features'], dtype=np.float64)
    forecast = RankModel.from_dict(payload['model']).distribution(row)
    markets = digest({market: forecast[market] for market in MARKETS})
    exp_kernel = opt_func_info(func_name='^exp$', signature='float64')['exp']['dd']['current']
    blas_kernel, blas_threads = _openblas_runtime()
    return dict(markets_sha256=markets, exp_kernel=exp_kernel,
                blas_kernel=blas_kernel, blas_threads=blas_threads)


class OrderNumericalProbe:
    def __init__(self, repo):
        self.repo = repo
        self.profiles = _profiles()
        self.environment = {name: os.environ[name] for name in NUMERIC_ENV if name in os.environ}
        self.counts = {profile: Counter() for profile in self.profiles}
        self.runtimes = {profile: Counter() for profile in self.profiles}
        self.eligible_controls = 0
        self.probed_controls = 0

    def observe(self, model, row, expected_hash, native_hash):
        self.eligible_controls += 1
        if self.probed_controls >= MAX_CONTROLS:
            return
        self.probed_controls += 1
        feature_row = wire(dict(row, features=row['features'].tolist()))
        data = json.dumps(dict(model=model.to_dict(), row=feature_row), allow_nan=False).encode()
        for name, overrides in self.profiles.items():
            counts = self.counts[name]
            environment = dict(self.environment, **overrides)
            environment.update(PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
            try:
                child = subprocess.run([sys.executable, '-m', 'research.chatgpt_dt_r1.replay_numerics'],
                                       cwd=self.repo, input=data, env=environment, timeout=12,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
                receipt = json.loads(child.stdout)
                checksum = receipt['markets_sha256']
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
            runtimes = [dict(exp_kernel=exp, blas_kernel=blas, blas_threads=threads, cases=cases)
                        for (exp, blas, threads), cases in self.runtimes[name].items()]
            profiles[name] = dict({field: stats[field] for field in
                                   ('evaluated', 'expected_matches', 'native_matches', 'errors')},
                                  runtimes=runtimes)
        return dict(eligible_controls=self.eligible_controls, probed_controls=self.probed_controls,
                    max_controls=MAX_CONTROLS, profiles=profiles)


if __name__ == '__main__':
    try:
        receipt = _worker()
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit(2) from None
    print(json.dumps(receipt, sort_keys=True, allow_nan=False))
