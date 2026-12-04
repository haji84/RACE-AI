from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest import TestCase

from scripts.keirin_gorical_site_result_recovery import _pushed_revision


WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/keirin-public-site-results.yml'
RESULT = 'Check and publish both payout markets for the public Site'
NOTICE = 'Notify GORICAL of newly published line-hold results'
FAST_FORWARD = '   abcdef1..bcdef12  HEAD -> state/keirin-public-results'
PUSH_OUTPUT = 'canonical_result_pushed=true\n'
HEAD = 'a' * 40
RUN = '47289221366'


def step(name):
    block = WORKFLOW.read_text().split(f'      - name: {name}\n', 1)[1].split('      - name:', 1)[0]
    return dedent(re.search(r'^        run: \|\n((?:          .*\n)+)', block, re.M)[1])


class GORICALSiteResultNoticeTests(TestCase):
    def test_only_a_single_fast_forward_enables_the_notice_and_existing_audit(self):
        for output, notice in ((FAST_FORWARD, True), ('Everything up-to-date', False),
                               (' + abcdef1...bcdef12 HEAD -> state/keirin-public-results (forced update)', False),
                               (FAST_FORWARD.replace('public-results', 'other'), False),
                               (FAST_FORWARD.replace('bcdef12', 'abcdef1'), False),
                               ((FAST_FORWARD + '\n') * 2, False)):
            with self.subTest(output=output), TemporaryDirectory() as temp:
                folder = Path(temp)
                (folder / 'scripts').mkdir()
                (folder / 'scripts/keirin_publish_public_site_results.sh').write_text(
                    '#!/bin/bash\nprintf "%s\\n" "$FIXTURE_PUSH" >&2\nexit "${FIXTURE_EXIT:-0}"\n')
                python = folder / 'python'
                python.write_text('#!/bin/sh\nexit 0\n')
                python.chmod(0o700)
                marker = folder / 'output'
                env = dict(os.environ, PATH=f'{folder}:{os.environ["PATH"]}', GITHUB_OUTPUT=str(marker),
                           GORICAL_RESULT_NOTICE_ELIGIBLE='true', FIXTURE_PUSH=output, FIXTURE_EXIT='0')
                run = subprocess.run(['bash', '-c', step(RESULT)], cwd=folder, env=env, text=True, capture_output=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(marker.read_text() if marker.exists() else '', PUSH_OUTPUT if notice else '')
                if notice:
                    self.assertIn(FAST_FORWARD, run.stdout)
                    at = datetime(2026, 12, 4, tzinfo=timezone.utc)
                    self.assertEqual(_pushed_revision(f'2026-12-04T00:00:00Z {run.stdout}'.encode(), at, at)[:2],
                                     ('abcdef1', 'bcdef12'))
                    marker.unlink()
                    failed = subprocess.run(['bash', '-c', step(RESULT)], cwd=folder,
                                            env=dict(env, FIXTURE_EXIT='75'), text=True, capture_output=True)
                    self.assertEqual(failed.returncode, 75)
                    self.assertFalse(marker.exists())
                    skipped = subprocess.run(['bash', '-c', step(RESULT)], cwd=folder,
                                             env=dict(env, GORICAL_RESULT_NOTICE_ELIGIBLE='false'),
                                             text=True, capture_output=True)
                    self.assertEqual(skipped.returncode, 0)
                    self.assertFalse(marker.exists())

    def test_notice_sends_only_exact_trusted_native_identifiers(self):
        event = dict(action='keirin-official-sp-settled', repository={'id': 1416489937, 'full_name': 'haji84/RACE-AI'},
                     sender={'id': 41898282, 'login': 'github-actions[bot]', 'type': 'Bot'})
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            timeout = folder / 'timeout'
            timeout.write_text('#!/bin/sh\n[ "$1" = 15s ] || exit 2\nshift\nexec "$@"\n')
            timeout.chmod(0o700)
            gh = folder / 'gh'
            gh.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$FIXTURE_GH_ARGS"\ncat > "$FIXTURE_GH_INPUT"\n')
            gh.chmod(0o700)
            path = folder / 'event'
            output = folder / 'json'
            gh_args = folder / 'args'
            env = dict(os.environ, PATH=f'{folder}:{os.environ["PATH"]}', GITHUB_EVENT_PATH=str(path),
                       FIXTURE_GH_INPUT=str(output), FIXTURE_GH_ARGS=str(gh_args), GITHUB_SHA=HEAD,
                       GITHUB_REPOSITORY='haji84/RACE-AI', GITHUB_REF='refs/heads/main', GITHUB_REF_PROTECTED='true',
                       GITHUB_EVENT_NAME='repository_dispatch', GITHUB_RUN_ID=RUN, GITHUB_RUN_ATTEMPT='1',
                       GITHUB_ACTOR_ID='41898282', GITHUB_ACTOR='github-actions[bot]')
            for wire, changes in ((event, {}), (dict(event, action='other'), {}),
                                  (dict(event, sender=dict(event['sender'], type='User')), {}),
                                  (event, {'GITHUB_RUN_ATTEMPT': '2'}), (event, {'GITHUB_RUN_ID': '001'}),
                                  (event, {'GITHUB_SHA': 'HEAD'}), (event, {'GITHUB_EVENT_NAME': 'schedule'})):
                with self.subTest(wire=wire, changes=changes):
                    path.write_text(json.dumps(wire))
                    run = subprocess.run(['bash', '-c', step(NOTICE)], cwd=folder, env=env | changes,
                                         text=True, capture_output=True)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    if wire == event and not changes:
                        self.assertEqual(json.loads(output.read_text()),
                                         dict(event_type='keirin-gorical-line-hold-results-ready',
                                              client_payload=dict(run_id=int(RUN), run_attempt=1, head_sha=HEAD)))
                        self.assertIn('repos/haji84/RACE-AI/dispatches', gh_args.read_text())
                        output.unlink()
                    else:
                        self.assertFalse(output.exists())

    def test_notice_is_last_optional_step_with_existing_write_permission(self):
        workflow = WORKFLOW.read_text()
        block = workflow.split(f'      - name: {NOTICE}\n', 1)[1]
        self.assertNotIn('      - name:', block)
        self.assertIn("steps.result-reconciliation.outcome == 'success'", block)
        self.assertIn("steps.result-reconciliation.outputs.canonical_result_pushed == 'true'", block)
        self.assertIn('continue-on-error: true', block)
        self.assertIn('GH_TOKEN: ${{ github.token }}', block)
