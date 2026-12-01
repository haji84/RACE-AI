"""Source-free regression tests for the protected GORICAL settlement signals."""

import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import textwrap
from types import SimpleNamespace
import unittest


WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/keirin-gorical-score.yml'
RESULT_PATH = '.github/workflows/keirin-result-live.yml'
OFFICIAL_PATH = '.github/workflows/keirin-nationwide-ab-auto.yml'
PACE_PATH = '.github/workflows/keirin-gorical-pace.yml'
REPO_ID = 1416489937
REPO = 'haji84/RACE-AI'
BOT_ID = 41898282
BOT = 'github-actions[bot]'
ACTION = 'keirin-official-sp-settled'
HEAD = 'b' * 40
RUN = 123456
ATTEMPT = 2


def notice(**changes):
    baseline = dict(action=ACTION, branch='main', repository={'id': REPO_ID, 'full_name': REPO},
                    sender={'id': BOT_ID, 'login': BOT, 'type': 'Bot'}, client_payload={})
    return dict(baseline, **changes)


def _unit(**changes):
    row = dict(id=333, name='official-sp-settle', status='completed', conclusion='success',
               run_id=RUN, run_attempt=ATTEMPT, head_sha=HEAD)
    return dict(row, **changes)


class GoricalScoreWorkflowTests(unittest.TestCase):
    def test_job_guard_requires_protected_main_and_trusted_source_repositories(self):
        text = WORKFLOW.read_text()
        guard = text.split('    if: >-\n', 1)[1].split('    permissions:', 1)[0]
        guard = ' '.join(guard.split()).replace('&&', ' and ').replace('||', ' or ')

        def allowed(*, event='workflow_run', ref='refs/heads/main', protected=True,
                    source_repo=REPO_ID, head_repo=REPO_ID, repo=REPO_ID, branch='main',
                    status='completed', path=OFFICIAL_PATH, upstream='workflow_dispatch',
                    actor=BOT, actor_id=BOT_ID):
            run = SimpleNamespace(path=path, event=upstream, head_branch=branch, status=status,
                                  repository=SimpleNamespace(id=source_repo),
                                  head_repository=SimpleNamespace(id=head_repo))
            github = SimpleNamespace(repository=REPO, repository_id=str(repo), ref=ref,
                                     ref_protected=protected, event_name=event, actor_id=str(actor_id),
                                     actor=actor, event=SimpleNamespace(workflow_run=run))
            return bool(eval(guard, {'__builtins__': {}}, {'github': github}))

        self.assertTrue(allowed())
        self.assertTrue(allowed(event='workflow_dispatch'))
        self.assertTrue(allowed(event='repository_dispatch'))
        self.assertFalse(allowed(event='repository_dispatch', actor_id=999))
        self.assertFalse(allowed(event='repository_dispatch', actor='not-the-bot'))
        self.assertTrue(allowed(path=RESULT_PATH, upstream='schedule'))
        self.assertTrue(allowed(path=PACE_PATH, upstream='schedule'))
        self.assertTrue(allowed(path=PACE_PATH))
        for changes in ({'event': 'push'}, {'ref': 'refs/heads/topic'}, {'protected': False},
                        {'source_repo': 0}, {'head_repo': 0}, {'repo': 0}, {'branch': 'topic'},
                        {'status': 'in_progress'}, {'path': '.github/workflows/other.yml'},
                        {'upstream': 'schedule'}, {'path': RESULT_PATH, 'upstream': 'pull_request'},
                        {'path': PACE_PATH, 'upstream': 'pull_request'}):
            with self.subTest(changes=changes):
                self.assertFalse(allowed(**changes))
        self.assertIn('KEIRIN nationwide automated A and B research', text.split('permissions:', 1)[0])
        read_only, score = text.split('  official-score:\n', 1)
        score, rest = score.split('  pages-refresh:\n', 1)
        pages, period = rest.split('  comparison-period:\n', 1)
        self.assertNotIn('concurrency:', read_only)
        self.assertNotIn('contents: write', read_only)
        self.assertNotIn('secrets.', read_only)
        self.assertIn("needs: signal\n    if: >-\n      needs.signal.outputs.ready == 'true'", score)
        self.assertIn("needs: signal\n    if: >-\n      needs.signal.outputs.ready == 'true'", period)
        self.assertIn("'gorical-pace-evidence' || 'gorical-official-score'", score)
        writer = score.split('- name: Retain official pace research evidence', 1)[1]
        self.assertNotIn('secrets.', writer)
        self.assertIn('python -m scripts.keirin_gorical_retain_pace', writer)
        self.assertIn('    concurrency:\n      group: gorical-official-comparison-period', period)
        self.assertIn('    permissions:\n      contents: read\n      actions: read', period)
        self.assertIn('persist-credentials: false', period)
        self.assertNotIn('contents: write', period)
        self.assertNotIn('GORICAL_COMPARISON_', score)
        self.assertIn('needs: official-score', pages)
        self.assertIn("needs.official-score.result == 'success'", pages)
        self.assertIn("needs.official-score.outputs.pages_refresh != ''", pages)
        self.assertNotIn('workflow_dispatch', pages)
        self.assertNotIn('contents: write', pages)
        self.assertNotIn('upload-artifact', pages)
        self.assertIn('persist-credentials: false', pages)
        for event, first, last, expected in (
                ('workflow_dispatch', '2026-12-01', '2026-12-02', (False, True)),
                ('workflow_dispatch', '', '', (True, False)),
                ('repository_dispatch', '2026-12-01', '2026-12-02', (True, False)),
                ('workflow_run', '', '', (True, False))):
            values = dict(github=SimpleNamespace(event_name=event),
                          inputs=SimpleNamespace(comparison_from=first, comparison_to=last),
                          needs=SimpleNamespace(signal=SimpleNamespace(outputs=SimpleNamespace(ready='true'))))
            active = []
            for job in (score, period):
                rule = job.split('    if: >-\n', 1)[1].split('    permissions:', 1)[0]
                rule = ' '.join(rule.split()).replace('&&', ' and ').replace('||', ' or ')
                active.append(eval(rule, {'__builtins__': {}}, values))
            self.assertEqual(tuple(active), expected)
        self.assertIn("GORICAL_SCORE_DAY: ${{ github.event_name == 'workflow_dispatch' && inputs.day || '' }}", score)
        self.assertIn('repository_dispatch:\n    types: [keirin-official-sp-settled]', read_only)
        self.assertNotIn('client_payload', text)

    def run_gate(self, *, jobs=(), path=OFFICIAL_PATH, upstream='workflow_dispatch',
                 event='workflow_run', attempt=str(ATTEMPT), pages=None, event_payload=None,
                 actor=BOT, actor_id=BOT_ID, ref='refs/heads/main', protected='true'):
        text = WORKFLOW.read_text()
        block = text.split('        id: source\n', 1)[1]
        script = re.search(r'^        run: \|\n((?:          .*\n)+)', block, re.M).group(1)
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            inventory, request, output, event_file = (folder / name for name in
                                                      ('inventory', 'request', 'output', 'event'))
            if event_payload is not None:
                event_file.write_text(json.dumps(event_payload))
            if pages is None:
                pages = [dict(total_count=len(jobs), jobs=list(jobs))]
            inventory.write_text('\n'.join(json.dumps(page) for page in pages))
            fake_gh = folder / 'gh'
            fake_gh.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$MOCK_REQUEST"\ncat "$MOCK_INVENTORY"\n')
            fake_gh.chmod(0o700)
            env = dict(os.environ, PATH=str(folder) + os.pathsep + os.environ['PATH'],
                       GITHUB_EVENT_NAME=event, GITHUB_REPOSITORY=REPO, GITHUB_EVENT_PATH=str(event_file),
                       GITHUB_ACTOR=actor, GITHUB_ACTOR_ID=str(actor_id),
                       GITHUB_REF=ref, GITHUB_REF_PROTECTED=protected,
                       GITHUB_OUTPUT=str(output), MOCK_REQUEST=str(request), MOCK_INVENTORY=str(inventory),
                       UPSTREAM_WORKFLOW_PATH=path, UPSTREAM_EVENT=upstream, UPSTREAM_RUN_ID=str(RUN),
                       UPSTREAM_RUN_ATTEMPT=attempt, UPSTREAM_HEAD_SHA=HEAD)
            run = subprocess.run(['bash', '-e', '-c', textwrap.dedent(script)], env=env, capture_output=True,
                                 text=True, check=False)
            return (run.returncode, output.read_text() if output.exists() else '',
                    request.read_text() if request.exists() else '')

    def test_only_exact_path_event_and_job_make_the_gate_ready(self):
        exit_code, output, request = self.run_gate(jobs=[_unit(), _unit(id=334, name='official-sp-capture')])
        self.assertEqual((exit_code, output), (0, 'ready=true\n'))
        self.assertIn(f'/actions/runs/{RUN}/attempts/{ATTEMPT}/jobs?per_page=100', request)
        for event in ('schedule', 'workflow_run', 'workflow_dispatch'):
            with self.subTest(event=event):
                self.assertEqual(self.run_gate(path=RESULT_PATH, upstream=event,
                                              jobs=[_unit(name='observe-results')])[:2], (0, 'ready=true\n'))
        for changes in ({'path': RESULT_PATH, 'jobs': [_unit()]},
                        {'path': OFFICIAL_PATH, 'jobs': [_unit(name='observe-results')]},
                        {'path': '.github/workflows/other.yml', 'jobs': [_unit()]},
                        {'upstream': 'schedule', 'jobs': [_unit()]},
                        {'upstream': 'pull_request', 'jobs': [_unit()]}):
            with self.subTest(changes=changes):
                self.assertEqual(self.run_gate(**changes)[1], '')

    def test_non_successful_ambiguous_or_other_attempt_never_unlocks_secrets(self):
        for jobs in ([_unit(name='official-sp-capture')], [_unit(conclusion='failure')],
                     [_unit(conclusion='skipped')], [_unit(status='in_progress')],
                     [_unit(run_attempt=1)], [_unit(run_id=RUN + 1)], [_unit(head_sha='a' * 40)],
                     [_unit(), _unit(id=334)]):
            with self.subTest(jobs=jobs):
                self.assertEqual(self.run_gate(jobs=jobs)[1], '')
        self.assertEqual(self.run_gate(jobs=[_unit()], attempt='')[1:], ('', ''))

    def test_pace_retention_requires_an_exact_research_job_and_expected_event(self):
        for upstream in ('schedule', 'workflow_dispatch'):
            with self.subTest(upstream=upstream):
                self.assertEqual(self.run_gate(path=PACE_PATH, upstream=upstream,
                                               jobs=[_unit(name='fit')])[:2], (0, 'ready=true\n'))
                self.assertEqual(self.run_gate(path=PACE_PATH, upstream=upstream,
                                               jobs=[_unit(name='aggregate')])[:2], (0, 'ready=true\n'))
                self.assertEqual(self.run_gate(path=PACE_PATH, upstream=upstream,
                                               jobs=[_unit(name='aggregate', run_attempt=1)])[1], '')
        self.assertEqual(self.run_gate(path=PACE_PATH, upstream='pull_request', jobs=[_unit(name='fit')])[1], '')

    def test_requires_complete_well_formed_job_pages(self):
        settlement = dict(total_count=2, jobs=[_unit()])
        capture = _unit(id=334, name='official-sp-capture')
        pages = [settlement, dict(total_count=2, jobs=[capture])]
        self.assertEqual(self.run_gate(pages=pages)[1], 'ready=true\n')
        invalid = ([], [settlement],
                   [settlement, dict(total_count=3, jobs=[capture])],
                   [settlement, dict(total_count=2, jobs=[dict(capture, id=333)])],
                   [settlement, dict(total_count=2, jobs={'unexpected': capture})])
        for pages in invalid:
            with self.subTest(pages=pages):
                self.assertEqual(self.run_gate(pages=pages)[1], '')

    def test_only_authentic_settlement_notification_unlocks_signal_without_api_lookup(self):
        untrusted = dict(day='2001-01-01', ref='refs/heads/topic', private_pem='unexpected')
        for branch in ('main', 'refs/heads/main', None):
            payload = notice(branch=branch, client_payload=untrusted)
            self.assertEqual(self.run_gate(event='repository_dispatch', event_payload=payload),
                             (0, 'ready=true\n', ''))
        for payload in (None, {}, notice(action='other'),
                        notice(repository={'id': REPO_ID, 'full_name': 'other/RACE-AI'}),
                        notice(repository={'id': 0, 'full_name': REPO}),
                        notice(sender={'id': 0, 'login': BOT, 'type': 'Bot'}),
                        notice(sender={'id': BOT_ID, 'login': BOT, 'type': 'User'}),
                        {'client_payload': notice()}):
            with self.subTest(payload=payload):
                self.assertEqual(self.run_gate(event='repository_dispatch', event_payload=payload)[1:], ('', ''))
        for changes in ({'actor_id': 0}, {'ref': 'refs/heads/other'}, {'protected': 'false'}):
            with self.subTest(changes=changes):
                self.assertEqual(self.run_gate(event='repository_dispatch', event_payload=notice(),
                                              **changes)[1:], ('', ''))

    def test_manual_gate_keeps_its_existing_input_without_querying_upstream(self):
        self.assertEqual(self.run_gate(event='workflow_dispatch', path='', upstream='', attempt=''),
                         (0, 'ready=true\n', ''))


if __name__ == '__main__':
    unittest.main()
