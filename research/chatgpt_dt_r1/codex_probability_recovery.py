"""Retry the Codex market transform under an independently measured NumPy kernel."""

from collections import Counter
import json
import os
import subprocess
import sys
from time import monotonic

import numpy as np

from race_ai import keirin_learned_order as learned

from . import codex_future_candidate, replay_numerics
from .policy import validate_forecast


def _basis_request(candidate, row):
    context = learned.context(row['codex_features'])
    basis, = learned.bases(candidate.trained, [context])
    return dict(cars=basis.cars, logits=basis.logits.tolist(), groups=basis.groups,
                offsets=basis.offsets.tolist(), temperature=candidate.temperature)


def _worker(request):
    basis = learned.Basis(tuple(request['cars']), np.asarray(request['logits'], dtype=np.float64),
                          tuple((tuple(prefix), tuple(options)) for prefix, options in request['groups']),
                          np.asarray(request['offsets'], dtype=np.int64))
    joint = basis.joint(request['temperature'])
    markets = dict(trifectas=codex_future_candidate._tickets(joint.trifectas()),
                   exactas=codex_future_candidate._tickets(joint.exactas()))
    return dict(markets=markets, runtime=replay_numerics.reported_runtime())


class CodexProbabilityRecovery:
    """Change only NumPy's exp profile, preserving the approved Codex tree and exact check."""

    def __init__(self, repo):
        self.repo = repo
        self.environment = None
        try:
            self.native_runtime = replay_numerics._runtime_key(replay_numerics.reported_runtime())
            if self.native_runtime[0] == 'AVX512_SKX' and None not in self.native_runtime:
                mask = replay_numerics._profiles().get('numpy_without_avx512')
                if mask:
                    numeric = {key: os.environ[key] for key in replay_numerics.NUMERIC_ENV if key in os.environ}
                    self.environment = dict(numeric, NPY_DISABLE_CPU_FEATURES=mask['NPY_DISABLE_CPU_FEATURES'],
                                            PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            self.native_runtime = (None, None, None)
        self.cases = 0
        self.remaining_seconds = replay_numerics.RECOVERY_SECONDS
        self.counts = Counter()

    @property
    def profile_available(self):
        return self.environment is not None

    def recover(self, candidate, row, reproduced, *, matches):
        if (not self.profile_available or self.cases >= replay_numerics.MAX_RECOVERY_CASES
                or self.remaining_seconds <= 0):
            self.counts['skipped'] += 1
            return None
        self.cases += 1
        started = monotonic()
        try:
            # The tree stays in this process. Only its market inputs cross a private pipe.
            request = json.dumps(_basis_request(candidate, row), allow_nan=False).encode()
            remaining = self.remaining_seconds - (monotonic() - started)
            if remaining <= 0:
                self.counts['skipped'] += 1
                return None
            self.counts['attempted'] += 1
            child = subprocess.run([sys.executable, '-m', __name__], cwd=self.repo, env=self.environment,
                                   input=request, timeout=min(replay_numerics.RECOVERY_ATTEMPT_SECONDS, remaining),
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
            receipt = json.loads(child.stdout)
            if not isinstance(receipt, dict) or set(receipt) != {'markets', 'runtime'}:
                raise ValueError('INVALID_CODEX_PROBABILITY_RESPONSE')
            measured = replay_numerics._runtime_key(receipt['runtime'])
            if measured != ('AVX2', *self.native_runtime[1:]):
                self.counts['runtime_unconfirmed'] += 1
                return None
            markets = receipt['markets']
            if not isinstance(markets, dict) or set(markets) != set(replay_numerics.MARKETS):
                raise ValueError('INVALID_CODEX_PROBABILITY_MARKETS')
            compared = validate_forecast(dict(reproduced, **markets))
            if matches(compared) is True and monotonic() - started < self.remaining_seconds:
                self.counts['matched'] += 1
                return compared
        except (AttributeError, KeyError, OSError, OverflowError, RuntimeError, TypeError, ValueError,
                subprocess.SubprocessError):
            self.counts['errors'] += 1
        finally:
            self.remaining_seconds -= monotonic() - started
        return None

    def report(self):
        exp_kernel, blas_kernel, blas_threads = self.native_runtime
        return dict(cases=self.cases, max_cases=replay_numerics.MAX_RECOVERY_CASES,
                    max_seconds=replay_numerics.RECOVERY_SECONDS, profile_available=self.profile_available,
                    native_runtime=dict(exp_kernel=exp_kernel, blas_kernel=blas_kernel, blas_threads=blas_threads),
                    **{name: self.counts[name] for name in
                       ('attempted', 'matched', 'errors', 'skipped', 'runtime_unconfirmed')})


if __name__ == '__main__':
    try:
        response = _worker(json.load(sys.stdin))
        print(json.dumps(response, allow_nan=False))
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        raise SystemExit(2) from None
