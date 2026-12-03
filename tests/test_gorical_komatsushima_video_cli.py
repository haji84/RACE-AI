from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from race_ai.gorical import score_privacy
from research.chatgpt_dt_r1.policy import digest
from scripts import keirin_gorical


DAY = '2026-11-26'
INDEX = 'b' * 40
MODULE = 'race_ai.gorical.komatsushima_video'
SCOPE = 'GORICAL_KOMATSUSHIMA_VIDEO_RESEARCH_METRICS'
SCHEMA = 'GORICAL_APPROVED_KOMATSUSHIMA_VIDEO_REPLAY_V1'


class KomatsushimaVideoCliTests(unittest.TestCase):
    def test_only_public_report_is_printed_and_exact_metrics_are_sealed(self):
        public = dict(schema=SCHEMA, day=DAY, state='SCORED_RETROSPECTIVE', video_race_clock_pairs=1)
        metrics = {'fixture_private_timing': 23.142857}
        module = ModuleType(MODULE)
        module.DAY = DAY
        module.audit_approved_komatsushima_video = Mock(return_value=(dict(public), metrics))
        sealed = b'fixture owner ciphertext'
        stdout, stderr = StringIO(), StringIO()

        with TemporaryDirectory() as directory:
            output = Path(directory) / 'metrics.sealed.json'
            argv = ['komatsushima-video-audit', '--repo', '.', '--day', DAY, '--index-commit', INDEX,
                    '--sealed-metrics', str(output)]
            with (patch.dict(sys.modules, {MODULE: module}),
                  patch.dict('os.environ', {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture'}),
                  patch.object(score_privacy, 'seal_score_metrics', return_value=sealed) as seal,
                  redirect_stdout(stdout), redirect_stderr(stderr)):
                self.assertEqual(keirin_gorical.main(argv), 0)
            self.assertEqual(output.read_bytes(), sealed)

        self.assertEqual(score_privacy.KOMATSUSHIMA_VIDEO_REVIEW_SCOPE, SCOPE)
        module.audit_approved_komatsushima_video.assert_called_once_with(Path('.'), INDEX, b'fixture')
        self.assertEqual(seal.call_args.kwargs['metrics'], metrics)
        self.assertEqual(seal.call_args.kwargs['scope'], SCOPE)
        self.assertEqual(seal.call_args.kwargs['report_ref'], digest(public))
        self.assertEqual(json.loads(stdout.getvalue()), dict(
            public, evidence_sha256=digest(public), metrics_cipher_sha256=sha256(sealed).hexdigest()))
        self.assertEqual(stderr.getvalue(), '')

    def test_wrong_day_exits_before_audit(self):
        module = ModuleType(MODULE)
        module.DAY = DAY
        module.audit_approved_komatsushima_video = Mock()
        with TemporaryDirectory() as directory:
            output = Path(directory) / 'metrics.sealed.json'
            argv = ['komatsushima-video-audit', '--repo', '.', '--day', '2026-11-25', '--index-commit', INDEX,
                    '--sealed-metrics', str(output)]
            with (patch.dict(sys.modules, {MODULE: module}), redirect_stdout(StringIO()),
                  redirect_stderr(StringIO())):
                self.assertEqual(keirin_gorical.main(argv), 2)
            self.assertFalse(output.exists())
        module.audit_approved_komatsushima_video.assert_not_called()
