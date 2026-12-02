"""Source-free checks for the protected first-race comparison policy."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import keirin_gorical_shadow as shadow


class GoricalShadowEntrypointTests(unittest.TestCase):
    def test_only_protected_automatic_triggers_request_the_daily_comparison(self):
        for event, expected in (('repository_dispatch', True), ('workflow_run', True), ('workflow_dispatch', False)):
            with (self.subTest(event=event), patch.dict(os.environ, {
                    'GITHUB_EVENT_NAME': event, 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture',
                }, clear=True), patch.object(shadow, '_trusted', return_value=('42', 'a' * 40)),
                  patch.object(shadow, '_freeze', return_value={}) as freeze, redirect_stdout(StringIO())):
                self.assertEqual(shadow.main(['freeze', '--repo', '.', '--output', '.']), 0)
                self.assertEqual(freeze.call_args.kwargs['automatic_comparison'], expected)
                self.assertFalse(freeze.call_args.kwargs['compare_existing'])

    def test_runner_pins_archive_and_provides_optional_preparation_only_for_automatic_mode(self):
        repo = Path(__file__).resolve().parents[1]
        with (TemporaryDirectory() as directory, patch.dict(os.environ, {'GITHUB_OUTPUT': f'{directory}/outputs'}),
              patch.object(shadow.official, 'fetch_partial_head', return_value='a' * 40),
              patch.object(shadow, 'resume_same_run', return_value=[]),
              patch.object(shadow, 'frozen_slots', return_value=set()) as slots,
              patch.object(shadow, 'freeze_official_day', return_value={}) as freeze):
            for automatic in (False, True):
                shadow._freeze(repo, Path(directory), '42', 'b' * 40, b'fixture', automatic_comparison=automatic)
                args = freeze.call_args.kwargs
                self.assertEqual(args['index_commit'], 'a' * 40)
                self.assertEqual(args['automatic_comparison'], automatic)
                self.assertEqual(args['existing_slots'], set())
                self.assertEqual(args['prepare_comparators'],
                                 shadow._prepare_automatic_comparators if automatic else None)
            slots.assert_called()

    def test_lazy_native_install_uses_pinned_public_wheel_and_survives_failure(self):
        with (patch.dict(os.environ, {'GITHUB_TOKEN': 'fixture-token',
                                    'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture-owner'}, clear=True),
              patch.object(shadow, 'find_spec', return_value=None, create=True),
              patch('subprocess.run', side_effect=subprocess.TimeoutExpired('pip', 25)) as run,
              redirect_stderr(StringIO()) as stderr):
            shadow._prepare_automatic_comparators()
        command, = run.call_args.args
        self.assertTrue({'--only-binary=:all:', '--no-deps', 'lightgbm==4.6.0'} <= set(command))
        self.assertEqual(run.call_args.kwargs['timeout'], 25)
        self.assertTrue({'GITHUB_TOKEN', 'GH_TOKEN', 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'}.isdisjoint(
            run.call_args.kwargs['env']))
        self.assertIn('GORICAL_AUTOMATIC_COMPARISON_CODEX_RUNTIME_HELD', stderr.getvalue())
