"""Source-free regression tests for the protected GORICAL settlement signals."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import patch


WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/keirin-gorical-score.yml'
RESULT_PATH = '.github/workflows/keirin-result-live.yml'
OFFICIAL_PATH = '.github/workflows/keirin-nationwide-ab-auto.yml'
PACE_PATH = '.github/workflows/keirin-gorical-pace.yml'
WEATHER_PATH = '.github/workflows/keirin-gorical-research.yml'
LINE_HOLD_PATH = '.github/workflows/keirin-gorical-line-hold-shadow.yml'
SCORE_PATH = '.github/workflows/keirin-gorical-score.yml'
PACE_WORKFLOW = WORKFLOW.with_name('keirin-gorical-pace.yml')
PACE_FIT_STEP = 'Fit a bounded pace coefficient on earlier official results'
REPO_ID = 1416489937
REPO = 'haji84/RACE-AI'
BOT_ID = 41898282
BOT = 'github-actions[bot]'
ACTION = 'keirin-official-sp-settled'
EARLY_ACTION = 'keirin-official-sp-result-ready'
NIGHTLY_ACTION = 'keirin-official-sp-source-ready'
HEAD = 'b' * 40
RUN = 123456
ATTEMPT = 2
RESULT_STEP = 'Observe admitted results and publish each encrypted update'
MATCHED_REVIEW_CRON = '19 15 * * *'


def job_block(workflow, name):
    block = rf'^  {re.escape(name)}:\n(.*?)(?=^  [\w-]+:[ \t]*$|\Z)'
    return re.search(block, workflow, re.MULTILINE | re.DOTALL).group(1)


def notice(**changes):
    baseline = dict(action=ACTION, branch='main', repository={'id': REPO_ID, 'full_name': REPO},
                    sender={'id': BOT_ID, 'login': BOT, 'type': 'Bot'}, client_payload={})
    return dict(baseline, **changes)


def early_notice(*, day=None, **payload_changes):
    payload = dict(day=day or datetime.now(timezone(timedelta(hours=9))).date().isoformat(),
                   archive_commit='f' * 40, head_sha=HEAD, result_sha256='c' * 64,
                   run_id=RUN, run_attempt=ATTEMPT)
    return notice(action=EARLY_ACTION, client_payload=dict(payload, **payload_changes))


def observer_run(**changes):
    repo = dict(id=REPO_ID, full_name=REPO)
    return dict(dict(id=RUN, run_attempt=ATTEMPT, head_sha=HEAD, path=RESULT_PATH, event='schedule',
                     head_branch='main', repository=repo, head_repository=repo, status='in_progress'), **changes)


def _unit(**changes):
    row = dict(id=333, name='official-sp-settle', status='completed', conclusion='success',
               run_id=RUN, run_attempt=ATTEMPT, head_sha=HEAD)
    return dict(row, **changes)


class GoricalScoreWorkflowTests(unittest.TestCase):
    def test_checkout_actions_in_the_score_workflow_use_full_commit_shas(self):
        revisions = re.findall(r'^\s+- uses: actions/checkout@(\S+)', WORKFLOW.read_text(), re.M)
        self.assertTrue(revisions)
        for revision in revisions:
            self.assertRegex(revision, r'^[0-9a-f]{40}$')

    def test_nightly_rider_audit_has_independent_protected_schedule_source_and_late_result_gates(self):
        text = WORKFLOW.read_text()
        audit = text.split('  nightly-rider-state:\n', 1)[1].split('\n  weather-result-score:', 1)[0]
        guard = audit.split('${{', 1)[1].split('}}', 1)[0]
        guard = ' '.join(guard.split()).replace('&&', ' and ').replace('||', ' or ')

        def allowed(event, *, action='', cron=MATCHED_REVIEW_CRON, protected=True, ready='true', nightly='', late=''):
            github = SimpleNamespace(repository_id=str(REPO_ID), ref='refs/heads/main', ref_protected=protected,
                                     event_name=event, event=SimpleNamespace(action=action, schedule=cron))
            needs = SimpleNamespace(signal=SimpleNamespace(result='success',
                outputs=SimpleNamespace(ready=ready, nightly_source=nightly, nightly_rider_result=late)))
            return eval(guard, {'__builtins__': {}}, dict(github=github, needs=needs))

        admitted = dict(action=NIGHTLY_ACTION, nightly='2026-12-06T00:24:00+09:00')
        self.assertTrue(allowed('schedule'))
        self.assertTrue(allowed('repository_dispatch', **admitted))
        self.assertFalse(allowed('repository_dispatch', action=NIGHTLY_ACTION))
        self.assertFalse(allowed('repository_dispatch', **(admitted | {'action': EARLY_ACTION})))
        self.assertTrue(allowed('repository_dispatch', action=EARLY_ACTION, late='2026-12-05T15:24:00Z'))
        self.assertFalse(allowed('repository_dispatch', action=ACTION, late='2026-12-05T15:24:00Z'))
        self.assertFalse(allowed('repository_dispatch', action=EARLY_ACTION, late='2026-12-05T15:24:00Z', ready=''))
        self.assertFalse(allowed('repository_dispatch', protected=False, **admitted))
        self.assertFalse(allowed('schedule', cron='0 15 * * *'))
        self.assertFalse(allowed('schedule', ready='false'))
        self.assertFalse(allowed('workflow_dispatch'))
        self.assertIn('contents: read', audit)
        self.assertNotIn('contents: write', audit)
        self.assertIn('cancel-in-progress: false', audit)
        self.assertIn('GORICAL_NIGHTLY_SOURCE_ADMITTED_AT: ${{ needs.signal.outputs.nightly_source }}', audit)
        self.assertIn('GORICAL_NIGHTLY_RIDER_RESULT_ADMITTED_AT: ${{ needs.signal.outputs.nightly_rider_result }}', audit)
        self.assertIn('GORICAL_RESULT_WRITER_WINDOW: ${{ needs.signal.outputs.writer_window }}', audit)
        self.assertEqual(text.count('GORICAL_NIGHTLY_RIDER_RESULT_ADMITTED_AT:'), 1)
        self.assertNotIn('TICKET_POLICY_REPLAY', audit)

    def test_rider_audit_selection_is_never_exported_into_a_step_environment(self):
        workflow = WORKFLOW.read_text()
        self.assertIn('      rider_state_audit_slots:', workflow)
        self.assertNotIn('${{ inputs.rider_state_audit_slots }}', workflow)
        self.assertIn("jq -e '(.inputs.rider_state_audit_slots", workflow)
        self.assertIn('      rider_state_audit_result_revision:', workflow)
        self.assertNotIn('${{ inputs.rider_state_audit_result_revision }}', workflow)
        self.assertIn('rider_state_audit_result_revision requires rider_state_audit_slots.', workflow)

    def test_champion_monitor_audit_input_is_read_only_and_has_a_single_dispatch_gate(self):
        workflow = WORKFLOW.read_text()
        self.assertIn('      champion_score_revision:', workflow)
        score_jobs = workflow.split('  comparison-period:\n', 1)[0]
        comparison_job = job_block(workflow, 'comparison-period')
        self.assertIn("${{ inputs.champion_score_revision }}", comparison_job)
        self.assertEqual(score_jobs.count('GORICAL_CHAMPION_SCORE_REVISION'), 0)
        self.assertIn('CHAMPION_SCORE_REVISION: ${{ inputs.champion_score_revision }}', score_jobs)
        self.assertIn('Champion monitor requires one comparison date and one daily score revision.', score_jobs)
        self.assertIn('contents: read', comparison_job)
        self.assertNotIn('contents: write', comparison_job)

    def test_revision_screen_uses_only_the_manual_comparison_reader(self):
        workflow = WORKFLOW.read_text()
        self.assertIn('      rider_state_revision_screen:', workflow)
        score_job = workflow.split('  comparison-period:\n', 1)[0]
        period_job = job_block(workflow, 'comparison-period')
        self.assertNotIn('GORICAL_RIDER_STATE_REVISION_SCREEN:', score_job)
        self.assertEqual(period_job.count('GORICAL_RIDER_STATE_REVISION_SCREEN:'), 1)
        self.assertIn('${{ inputs.rider_state_revision_screen }}', period_job)

    def test_authenticated_result_updates_have_their_own_serial_queue(self):
        text = WORKFLOW.read_text().split('  official-score:\n', 1)[1].split('  pages-refresh:\n', 1)[0]
        group = text.split('      group: >-\n', 1)[1].split('      cancel-in-progress:', 1)[0].strip()
        expr = ' '.join(group.removeprefix('${{').removesuffix('}}').split())
        expr = expr.replace('&&', ' and ').replace('||', ' or ')

        def queue(event_name, *, action='', path='', nightly='', line_hold='', weather='', humidity=''):
            github = SimpleNamespace(event_name=event_name,
                                     event=SimpleNamespace(action=action, workflow_run=SimpleNamespace(path=path)))
            inputs = SimpleNamespace(weather_retain_run=weather, weather_score_retain_run=humidity)
            needs = SimpleNamespace(signal=SimpleNamespace(
                outputs=SimpleNamespace(nightly_source=nightly, line_hold_run=line_hold)))
            return eval(expr, {'__builtins__': {}}, dict(github=github, inputs=inputs, needs=needs))

        self.assertEqual(queue('repository_dispatch', action=EARLY_ACTION), 'gorical-official-result-ready')
        self.assertEqual(queue('workflow_run', action='completed', path=RESULT_PATH), 'gorical-official-score')
        self.assertEqual(queue('workflow_run', action='completed', path=OFFICIAL_PATH), 'gorical-official-score')
        self.assertEqual(queue('repository_dispatch', action=ACTION), 'gorical-official-score')
        self.assertEqual(queue('repository_dispatch', action=NIGHTLY_ACTION, nightly='2026-12-05T00:00:00Z'),
                         'gorical-matched-period-review')
        self.assertEqual(queue('workflow_dispatch', humidity='1'), 'gorical-weather-score-retention')
        self.assertEqual(queue('workflow_run', path=WEATHER_PATH), 'gorical-weather-evidence')
        self.assertEqual(queue('workflow_run', path=PACE_PATH), 'gorical-pace-evidence')
        self.assertIn('      cancel-in-progress: false\n      queue: max\n', text)

    def test_protected_lap_approval_push_reaches_only_the_research_audit(self):
        caller = WORKFLOW.read_text()
        callee = WORKFLOW.with_name('keirin-gorical-lap-segment-audit.yml').read_text()
        self.assertIn("'docs/evidence/gorical-611/lap-video/*.approvals.json'",
                      caller.split('  workflow_dispatch:', 1)[0])
        job = caller.split('  lap-segment-audit:', 1)[1].split('  retained-pace-replay:', 1)[0]
        self.assertIn("github.event_name == 'push'", job)
        self.assertIn('!github.event.forced', job)
        self.assertIn("github.event_name == 'push'", callee)
        self.assertIn('!github.event.forced', callee)
        refresh = caller.split('  pages-refresh:', 1)[1].split('  ordered-result-review:', 1)[0]
        self.assertNotIn("github.event_name == 'push'", refresh)

    def test_job_guard_requires_protected_main_and_trusted_source_repositories(self):
        text = WORKFLOW.read_text()
        guard = text.split('    if: >-\n', 1)[1].split('    permissions:', 1)[0]
        guard = ' '.join(guard.split()).replace('&&', ' and ').replace('||', ' or ')
        guard = re.sub(r'!(?!=)', ' not ', guard)

        def allowed(*, event='workflow_run', ref='refs/heads/main', protected=True,
                    source_repo=REPO_ID, head_repo=REPO_ID, repo=REPO_ID, branch='main',
                    status='completed', path=OFFICIAL_PATH, upstream='workflow_dispatch',
                    actor=BOT, actor_id=BOT_ID, run_actor=BOT, run_actor_id=BOT_ID, run_actor_type='Bot',
                    cron=MATCHED_REVIEW_CRON, conclusion='success', run_attempt=1, created=False,
                    deleted=False, forced=False):
            run = SimpleNamespace(path=path, event=upstream, head_branch=branch, status=status,
                                  conclusion=conclusion, run_attempt=run_attempt,
                                  repository=SimpleNamespace(id=source_repo),
                                  head_repository=SimpleNamespace(id=head_repo),
                                  actor=SimpleNamespace(id=run_actor_id, login=run_actor, type=run_actor_type))
            github = SimpleNamespace(repository=REPO, repository_id=str(repo), ref=ref,
                                     ref_protected=protected, event_name=event, actor_id=str(actor_id),
                                     actor=actor, event=SimpleNamespace(workflow_run=run, schedule=cron,
                                                                       created=created, deleted=deleted, forced=forced))
            return bool(eval(guard, {'__builtins__': {}}, {'github': github}))

        self.assertTrue(allowed())
        self.assertTrue(allowed(event='workflow_dispatch'))
        self.assertTrue(allowed(event='schedule'))
        self.assertFalse(allowed(event='schedule', cron='0 0 * * *'))
        self.assertFalse(allowed(event='schedule', protected=False))
        self.assertFalse(allowed(event='schedule', repo=0))
        self.assertTrue(allowed(event='push'))
        for change in (dict(created=True), dict(deleted=True), dict(forced=True),
                       dict(protected=False), dict(repo=0), dict(ref='refs/heads/topic')):
            with self.subTest(event='push', change=change):
                self.assertFalse(allowed(event='push', **change))
        self.assertTrue(allowed(event='repository_dispatch'))
        self.assertFalse(allowed(event='repository_dispatch', actor_id=999))
        self.assertFalse(allowed(event='repository_dispatch', actor='not-the-bot'))
        self.assertTrue(allowed(path=RESULT_PATH, upstream='schedule'))
        self.assertTrue(allowed(path=RESULT_PATH, upstream='workflow_dispatch'))
        self.assertFalse(allowed(path=RESULT_PATH, upstream='workflow_run'))
        self.assertTrue(allowed(path=PACE_PATH, upstream='schedule'))
        self.assertTrue(allowed(path=PACE_PATH))
        self.assertTrue(allowed(path=PACE_PATH, upstream='repository_dispatch'))
        self.assertTrue(allowed(path=WEATHER_PATH, upstream='workflow_dispatch'))
        self.assertTrue(allowed(path=WEATHER_PATH, upstream='workflow_run'))
        self.assertTrue(allowed(path=WEATHER_PATH, conclusion='failure'))
        self.assertTrue(allowed(path=LINE_HOLD_PATH))
        self.assertTrue(allowed(path=LINE_HOLD_PATH, upstream='repository_dispatch'))
        self.assertFalse(allowed(path=LINE_HOLD_PATH, upstream='repository_dispatch', run_actor_type='User'))
        for change in (dict(run_attempt=2), dict(upstream='schedule'), dict(conclusion='failure')):
            self.assertFalse(allowed(path=LINE_HOLD_PATH, **change))
        self.assertFalse(allowed(path=SCORE_PATH, upstream='workflow_run'))
        for changes in (dict(conclusion='cancelled'), dict(conclusion='timed_out'),
                        dict(run_attempt=2), dict(upstream='schedule'),
                        dict(head_repo=0), dict(source_repo=0), dict(status='in_progress')):
            self.assertFalse(allowed(path=WEATHER_PATH, **changes))
        for change in (dict(run_actor='different'), dict(run_actor_id=99), dict(run_actor_type='User')):
            self.assertFalse(allowed(path=PACE_PATH, upstream='repository_dispatch', **change))
        for changes in ({'ref': 'refs/heads/topic'}, {'protected': False},
                        {'source_repo': 0}, {'head_repo': 0}, {'repo': 0}, {'branch': 'topic'},
                        {'status': 'in_progress'}, {'path': '.github/workflows/other.yml'},
                        {'upstream': 'schedule'}, {'path': RESULT_PATH, 'upstream': 'pull_request'},
                        {'path': PACE_PATH, 'upstream': 'pull_request'}):
            with self.subTest(changes=changes):
                self.assertFalse(allowed(**changes))
        self.assertIn('KEIRIN nationwide automated A and B research', text.split('permissions:', 1)[0])
        read_only, score = text.split('  official-score:\n', 1)
        score, rest = score.split('  pages-refresh:\n', 1)
        pages, rest = rest.split('  ordered-result-review:\n', 1)
        period = job_block(rest, 'comparison-period')
        self.assertNotIn('concurrency:', read_only)
        self.assertNotIn('contents: write', read_only)
        self.assertNotIn('secrets.', read_only)
        self.assertIn("needs: signal\n    if: >-\n      (needs.signal.outputs.ready == 'true' || "
                      "needs.signal.outputs.line_hold_run != '')", score)
        self.assertIn("needs.signal.result == 'success' && needs.signal.outputs.ready == 'true'", period)
        self.assertIn("'gorical-pace-evidence' || 'gorical-official-score'", score)
        self.assertIn("(github.event_name == 'push' && 'gorical-video-review')", score)
        self.assertNotIn("'push'", pages)
        self.assertIn(f"schedule:\n    - cron: '{MATCHED_REVIEW_CRON}'", read_only)
        self.assertIn("(github.event_name == 'schedule' || needs.signal.outputs.nightly_source != '') && "
                      "'gorical-matched-period-review'", score)
        writer = score.split('- name: Retain official pace research evidence', 1)[1]
        writer, scoring = writer.split('- name: Score exact GORICAL originals', 1)
        self.assertNotIn('secrets.', writer)
        self.assertIn('python -m scripts.keirin_gorical_retain_pace', writer)
        self.assertIn('GORICAL_PACE_CLOSED_CHECK:', scoring)
        self.assertIn("github.event_name == 'workflow_dispatch' && 'gorical-official-comparison-period'", period)
        self.assertIn('    permissions:\n      contents: read\n      actions: read', period)
        self.assertIn('persist-credentials: false', period)
        self.assertNotIn('contents: write', period)
        self.assertNotIn('GORICAL_COMPARISON_', score)
        self.assertIn('needs: official-score', pages)
        self.assertIn("needs.official-score.result == 'success'", pages)
        self.assertIn("needs.official-score.outputs.pages_refresh != ''", pages)
        self.assertNotIn('workflow_dispatch', pages)
        self.assertNotIn('contents: write', pages)
        self.assertIn("github.event.action == 'keirin-official-sp-result-ready'", pages)
        self.assertIn('needs.official-score.outputs.score_owner_display_day', pages)
        upload = pages.split('      - uses: actions/upload-artifact@', 1)[1]
        self.assertIn("if: steps.result-preview.outputs.owner_display_ready == 'true'", upload)
        self.assertEqual(re.findall(r'^\s+path: (.+)$', upload, re.M),
                         ['${{ runner.temp }}/gorical-owner-display.sealed.json'])
        self.assertIn('retention-days: 1', upload)
        self.assertNotIn('deploy-pages', pages)
        self.assertIn('persist-credentials: false', pages)
        for event, first, last, ready, retention, expected in (
                ('workflow_dispatch', '2026-12-01', '2026-12-02', 'true', '', (False, True)),
                ('workflow_dispatch', '', '', 'true', '', (True, False)),
                ('repository_dispatch', '2026-12-01', '2026-12-02', 'true', '', (True, False)),
                ('schedule', '', '', 'true', '', (True, True)),
                ('workflow_run', '', '', 'true', '', (True, False)),
                ('workflow_run', '', '', '', str(RUN), (True, False)),
                ('workflow_run', '', '', '', '', (False, False))):
            values = dict(github=SimpleNamespace(event_name=event, repository_id=str(REPO_ID),
                                                 ref='refs/heads/main', ref_protected=True,
                                                 event=SimpleNamespace(action=ACTION, schedule=MATCHED_REVIEW_CRON)),
                          inputs=SimpleNamespace(comparison_from=first, comparison_to=last),
                          needs=SimpleNamespace(signal=SimpleNamespace(result='success',
                              outputs=SimpleNamespace(ready=ready, line_hold_run=retention, nightly_source=''))))
            active = []
            for job in (score, period):
                rule = job.split('    if: >-\n', 1)[1].split('    permissions:', 1)[0]
                rule = ' '.join(rule.split()).replace('&&', ' and ').replace('||', ' or ')
                active.append(eval(rule, {'__builtins__': {}}, values))
            self.assertEqual(tuple(active), expected)
        self.assertIn("GORICAL_SCORE_DAY: ${{ github.event_name == 'workflow_dispatch' && inputs.day || '' }}", score)
        self.assertIn('types: [keirin-official-sp-settled, keirin-official-sp-result-ready, '
                      'keirin-official-sp-source-ready]', read_only)
        self.assertNotIn('client_payload', score + pages + period)

    def test_nightly_ticket_review_accepts_only_the_protected_cron_or_verified_source_and_retains_one_artifact(self):
        job = job_block(WORKFLOW.read_text(), 'comparison-period')

        def expression(raw):
            return (' '.join(raw.strip().removeprefix('${{').removesuffix('}}').split())
                    .replace('&&', ' and ').replace('||', ' or '))

        guard = expression(job.split('    if: >-\n', 1)[1].split('    permissions:', 1)[0])
        group = expression(job.split('      group: ', 1)[1].splitlines()[0])
        mode = expression(job.split('GORICAL_TICKET_POLICY_REPLAY: ', 1)[1].splitlines()[0])
        self.assertIn('GORICAL_NIGHTLY_SOURCE_ADMITTED_AT: ${{ needs.signal.outputs.nightly_source }}', job)
        self.assertIn('    permissions:\n      contents: read\n      actions: read', job)
        self.assertIn('cancel-in-progress: false', job)
        self.assertNotIn('queue: max', job)
        self.assertIn('    timeout-minutes: 25', job)
        self.assertIn('        timeout-minutes: 20', job)
        self.assertIn('persist-credentials: false', job)

        def plan(*, event='repository_dispatch', action=NIGHTLY_ACTION, cron=MATCHED_REVIEW_CRON,
                 admitted='2026-12-10T00:29:00+09:00', signal='success', ready='true', protected=True,
                 repo=str(REPO_ID), ref='refs/heads/main', first='', last='', ticket=False):
            github = SimpleNamespace(event_name=event, repository_id=repo, ref=ref, ref_protected=protected,
                                     event=SimpleNamespace(action=action, schedule=cron))
            needs = SimpleNamespace(signal=SimpleNamespace(result=signal,
                                     outputs=SimpleNamespace(ready=ready, nightly_source=admitted)))
            inputs = SimpleNamespace(comparison_from=first, comparison_to=last, ticket_policy_replay=ticket)
            context = dict(github=github, needs=needs, inputs=inputs)
            return tuple(eval(rule, {'__builtins__': {}}, context) for rule in (guard, group, mode))

        nightly, manual = 'gorical-nightly-ticket-review', 'gorical-official-comparison-period'
        self.assertEqual(plan(), (True, nightly, True))
        self.assertEqual(plan(event='schedule', admitted=''), (True, nightly, True))
        self.assertEqual(plan(event='workflow_dispatch', admitted='', first='2026-12-01'), (True, manual, False))
        self.assertEqual(plan(event='workflow_dispatch', admitted='', last='2026-12-02', ticket=True),
                         (True, manual, True))
        for invalid in (dict(admitted=''), dict(action=EARLY_ACTION), dict(signal='failure'), dict(ready='false'),
                        dict(protected=False), dict(repo='9'), dict(ref='refs/heads/topic'), dict(event='workflow_run'),
                        dict(event='schedule', cron='20 15 * * *'), dict(event='workflow_dispatch')):
            with self.subTest(invalid=invalid):
                self.assertFalse(plan(**invalid)[0])

        upload = job.split('      - uses: actions/upload-artifact@', 1)[1]
        upload_guard = expression(upload.split('        if:', 1)[1].split('        with:', 1)[0].removeprefix(' >-\n'))
        name = expression(upload.split('          name:', 1)[1].split('          path:', 1)[0].removeprefix(' >-\n'))
        self.assertIn('path: ${{ runner.temp }}/gorical-comparison.metrics.sealed.json', upload)
        self.assertIn('retention-days: 21', upload)
        verified = 'gorical-nightly-ticket-review-2026-12-05'
        for event, artifact, metrics, expected in (
                ('workflow_dispatch', '', '', (True, f'gorical-comparison-metrics-{RUN}')),
                ('schedule', '', 'true', (True, f'gorical-comparison-metrics-{RUN}')),
                ('schedule', verified, '', (False, verified)),
                ('schedule', verified, 'true', (True, verified)),
                ('repository_dispatch', verified, 'true', (True, verified)),
                ('repository_dispatch', '', 'true', (True, f'gorical-comparison-metrics-{RUN}'))):
            with self.subTest(event=event, artifact=artifact, metrics=metrics):
                github = SimpleNamespace(event_name=event, run_id=RUN)
                steps = SimpleNamespace(comparison=SimpleNamespace(outputs=SimpleNamespace(
                    verified_artifact=artifact, has_metrics=metrics)))
                context = dict(github=github, steps=steps, format=lambda template, run_id: template.format(run_id))
                self.assertEqual(tuple(eval(rule, {'__builtins__': {}}, context) for rule in (upload_guard, name)), expected)

    def test_ordered_calibration_review_requires_a_protected_exact_result_notice_or_cron(self):
        text = WORKFLOW.read_text()
        self.assertIn('ordered_result_review: ${{ steps.score.outputs.ordered_result_review }}', text)
        job = text.split('  ordered-result-review:\n', 1)[1].split('  comparison-period:\n', 1)[0]
        self.assertIn('needs: [signal, official-score]', job)
        self.assertIn("github.repository_id == '1416489937' && github.ref == 'refs/heads/main' && github.ref_protected", job)
        self.assertIn("github.event_name == 'repository_dispatch' && github.event.action == 'keirin-official-sp-result-ready'", job)
        self.assertIn(f"github.event_name == 'schedule' && github.event.schedule == '{MATCHED_REVIEW_CRON}'", job)
        self.assertIn('GORICAL_RESULT_WRITER_WINDOW: ${{ needs.signal.outputs.writer_window }}', job)
        self.assertIn('permissions:\n      contents: write\n      actions: read', job)
        self.assertIn('group: gorical-pace-evidence', job)
        self.assertIn('cancel-in-progress: false', job)
        self.assertEqual(set(re.findall(r'secrets\.([A-Z_]+)', job)), {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'})
        self.assertIn('python -m scripts.keirin_gorical_score', job)
        pages = text.split('  pages-refresh:\n', 1)[1].split('  ordered-result-review:\n', 1)[0]
        self.assertIn('needs: official-score', pages)
        self.assertNotIn('ordered_result_review', pages)
        guard = job.split('${{ !cancelled()', 1)[1].split(' }}', 1)[0]
        guard = ('not cancelled' + ' '.join(guard.split())).replace('&&', ' and ').replace('||', ' or ')
        guard = guard.replace('needs.official-score', 'needs.score')

        def allowed(*, kind='schedule', cron=MATCHED_REVIEW_CRON, ready='true', parent='failure', plan='',
                    action=EARLY_ACTION, protected=True, cancelled=False, nightly='', signal='success'):
            github = SimpleNamespace(repository_id=str(REPO_ID), ref='refs/heads/main', ref_protected=protected,
                                     event_name=kind, event=SimpleNamespace(schedule=cron, action=action))
            needs = SimpleNamespace(signal=SimpleNamespace(result=signal,
                                                            outputs=SimpleNamespace(ready=ready, nightly_source=nightly)),
                                    score=SimpleNamespace(result=parent, outputs=SimpleNamespace(
                                        ordered_result_review=plan)))
            return eval(guard, {'__builtins__': {}}, dict(github=github, needs=needs, cancelled=cancelled))

        self.assertTrue(allowed())
        self.assertTrue(allowed(plan='true'))
        self.assertFalse(allowed(plan='false'))
        self.assertFalse(allowed(cron='0 0 * * *'))
        self.assertFalse(allowed(ready='false'))
        self.assertFalse(allowed(protected=False))
        self.assertFalse(allowed(cancelled=True))
        self.assertFalse(allowed(kind='repository_dispatch', plan='true'))
        self.assertFalse(allowed(kind='repository_dispatch', parent='success', plan='true', action=ACTION))
        self.assertTrue(allowed(kind='repository_dispatch', parent='success', plan='true'))
        native = dict(kind='repository_dispatch', action=NIGHTLY_ACTION, nightly='2026-12-10T00:29:00+09:00')
        self.assertTrue(allowed(**native))
        self.assertFalse(allowed(**native, plan='false'))
        self.assertFalse(allowed(**native, signal='failure'))
        self.assertFalse(allowed(**(native | {'nightly': ''})))

    def test_editorial_archive_worker_has_an_independent_protected_job_and_budget(self):
        workflow = WORKFLOW.read_text()
        editorial = job_block(workflow, 'editorial-winner-reconciliation')
        official = job_block(workflow, 'official-score')
        pages = job_block(workflow, 'pages-refresh')
        self.assertIn('    needs: official-score', editorial)
        self.assertIn("github.ref == 'refs/heads/main' && github.ref_protected", editorial)
        self.assertIn("needs.official-score.outputs.editorial_result_plan != ''", editorial)
        permissions = '    permissions:\n      contents: write\n      actions: read'
        self.assertIn(permissions, official)
        self.assertIn(permissions, editorial)
        self.assertIn('    timeout-minutes: 4', editorial)
        self.assertNotIn('keirin_gorical_reconcile_editorial', official)
        self.assertNotIn('editorial-winner-reconciliation', pages)

    def test_authenticated_result_notice_routes_independent_calibration_and_matched_jobs(self):
        jobs = WORKFLOW.read_text().split('  ordered-result-review:\n', 1)[1].split('  comparison-period:\n', 1)[0]
        ordered, matched = jobs.split('  matched-result-review:\n', 1)

        def gate(block):
            raw = block.split('${{ !cancelled()', 1)[1].split(' }}', 1)[0]
            return ('not cancelled' + ' '.join(raw.split())).replace('&&', ' and ').replace('||', ' or ').replace(
                'needs.official-score', 'needs.score')

        for block, group in ((ordered, 'gorical-pace-evidence'), (matched, 'gorical-matched-period-review')):
            self.assertIn('needs: [signal, official-score]\n', block)
            self.assertIn(f'group: {group}\n      cancel-in-progress: false\n      queue: max', block)
            self.assertIn('timeout-minutes: 35', block)
            self.assertIn('GORICAL_RESULT_WRITER_WINDOW: ${{ needs.signal.outputs.writer_window }}', block)
            self.assertEqual(set(re.findall(r'secrets\.([A-Z_]+)', block)), {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'})
        ordered_gate, matched_gate = map(gate, (ordered, matched))
        for action, ordered_plan, matched_plan, parent, ready, protected, cancelled, expected in (
                (EARLY_ACTION, 'true', 'true', 'success', 'true', True, False, (True, True)),
                (EARLY_ACTION, 'true', '', 'success', 'true', True, False, (True, False)),
                (EARLY_ACTION, 'false', 'true', 'success', 'true', True, False, (False, True)),
                (EARLY_ACTION, '', '', 'success', 'true', True, False, (False, False)),
                (EARLY_ACTION, 'true', 'true', 'failure', 'true', True, False, (False, False)),
                (EARLY_ACTION, '', 'true', 'success', 'false', True, False, (False, False)),
                (EARLY_ACTION, 'true', 'true', 'success', 'true', False, False, (False, False)),
                (EARLY_ACTION, 'true', 'true', 'success', 'true', True, True, (False, False)),
                (ACTION, 'true', 'true', 'success', 'true', True, False, (False, False))):
            with self.subTest(action=action, ordered=ordered_plan, matched=matched_plan, parent=parent, ready=ready,
                              protected=protected, cancelled=cancelled):
                github = SimpleNamespace(repository_id=str(REPO_ID), ref='refs/heads/main', ref_protected=protected,
                                         event_name='repository_dispatch', event=SimpleNamespace(action=action))
                signal = SimpleNamespace(result='success', outputs=SimpleNamespace(ready=ready, nightly_source=''))
                score = SimpleNamespace(result=parent, outputs=SimpleNamespace(
                    ordered_result_review=ordered_plan, matched_observer_review=matched_plan))
                context = dict(github=github, needs=SimpleNamespace(signal=signal, score=score), cancelled=cancelled)
                actual = tuple(eval(value, {'__builtins__': {}}, context) for value in (ordered_gate, matched_gate))
                self.assertEqual(actual, expected)

    def test_source_ready_notice_runs_read_only_admission_and_has_no_pages_refresh(self):
        text = WORKFLOW.read_text()
        signal, jobs = text.split('  official-score:\n', 1)
        nightly, other = signal.split('      - name: Confirm the exact upstream evidence producer', 1)
        dispatch_guard = "github.event_name == 'repository_dispatch' && github.event.action == 'keirin-official-sp-source-ready'"
        self.assertEqual(nightly.count(dispatch_guard), 2)
        self.assertIn("if: github.event_name != 'repository_dispatch' || "
                      "github.event.action != 'keirin-official-sp-source-ready'", other)
        self.assertIn('python3 -m scripts.keirin_gorical_nightly_admission', nightly)
        self.assertIn('persist-credentials: false', nightly)
        self.assertNotIn('contents: write', nightly)
        self.assertNotIn('secrets.', nightly)
        writer, jobs = jobs.split('  pages-refresh:\n', 1)
        pages, ordered = jobs.split('  ordered-result-review:\n', 1)
        marker = 'GORICAL_NIGHTLY_SOURCE_ADMITTED_AT: ${{ needs.signal.outputs.nightly_source }}'
        self.assertIn(marker, writer)
        self.assertIn(marker, ordered)
        self.assertIn("github.event.action != 'keirin-official-sp-source-ready'", pages)

    def test_checkpoint_audit_is_an_independent_read_only_consumer(self):
        text = WORKFLOW.read_text()
        self.assertIn('checkpoint_audit: ${{ steps.score.outputs.checkpoint_audit }}', text)
        job = text.split('  checkpoint-audit:\n', 1)[1].split('  lap-segment-audit:\n', 1)[0]
        self.assertIn('needs: official-score', job)
        self.assertIn("github.ref == 'refs/heads/main' && github.ref_protected", job)
        self.assertIn("needs.official-score.result == 'success' && needs.official-score.outputs.checkpoint_audit != ''", job)
        self.assertIn('permissions:\n      contents: read\n      actions: read', job)
        self.assertIn('persist-credentials: false', job)
        self.assertIn('prospective-checkpoint-audit', job)
        self.assertIn('--as-of "$as_of" --result-set-sha256 "$result_set"', job)
        self.assertNotIn('pages_refresh', job)
        self.assertIn('--sealed-metrics "$metrics"', job)
        self.assertIn('GORICAL_PROSPECTIVE_CHECKPOINT_AUDIT_PUBLIC_V2', job)
        self.assertIn('GORICAL_PROSPECTIVE_CHECKPOINT_REUSED_V1', job)
        self.assertIn('if: steps.checkpoint.outputs.artifact_scope !=', job)
        self.assertIn('${{ runner.temp }}/gorical-checkpoint-evidence/gorical-checkpoint.metrics.sealed.json', job)
        self.assertIn('${{ runner.temp }}/gorical-checkpoint-evidence/checkpoint-receipt.json', job)
        self.assertNotIn('contents: write', job)

        manual = WORKFLOW.with_name('keirin-gorical-research.yml').read_text()
        self.assertIn('args+=(--sealed-metrics "$RUNNER_TEMP/gorical-checkpoint.metrics.sealed.json")', manual)
        self.assertIn('if: inputs.audit_prospective_checkpoints', manual)
        self.assertIn('path: ${{ runner.temp }}/gorical-checkpoint.metrics.sealed.json', manual)

    def test_lap_audit_reuses_the_read_only_workflow_only_with_an_authentic_result_plan(self):
        caller = WORKFLOW.read_text()
        self.assertIn('lap_segment_audits: ${{ steps.score.outputs.lap_segment_audits }}', caller)
        job = caller.split('  lap-segment-audit:\n', 1)[1].split('  retained-pace-replay:\n', 1)[0]
        self.assertIn('needs: official-score', job)
        self.assertIn("needs.official-score.result == 'success' && needs.official-score.outputs.lap_segment_audits != ''", job)
        self.assertIn('permissions:\n      contents: read\n      actions: read', job)
        self.assertIn('name: lap-segment-audit [${{ matrix.day }}]', job)
        self.assertIn('fail-fast: false', job)
        self.assertIn('include: ${{ fromJSON(needs.official-score.outputs.lap_segment_audits) }}', job)
        self.assertIn('official_request: ${{ toJSON(matrix) }}', job)
        self.assertNotIn('workflow_dispatch', job)
        self.assertNotIn('secrets: inherit', job)
        workflow = WORKFLOW.with_name('keirin-gorical-lap-segment-audit.yml').read_text()
        self.assertIn('uses: ./.github/workflows/keirin-gorical-lap-segment-audit.yml', job)
        self.assertIn('workflow_call:', workflow)
        self.assertIn('workflow_dispatch:', workflow)
        self.assertIn("github.ref == 'refs/heads/main' && github.ref_protected", workflow)
        self.assertIn("github.workflow_ref == 'haji84/RACE-AI/.github/workflows/keirin-gorical-score.yml@refs/heads/main'", workflow)
        self.assertIn('--as-of "$as_of" --result-set-sha256 "$result_set"', workflow)
        self.assertIn('artifact_name+="-$JST_DAY"', workflow)
        self.assertIn('if: steps.segment.outputs.artifact_name !=', workflow)
        self.assertIn('name: Upload encrypted lap audit evidence', workflow)
        self.assertNotIn('contents: write', workflow)

    def test_lap_audit_action_refs_are_complete_pins_shared_with_the_protected_scorer(self):
        uses = re.compile(r'^\s*-\s+uses:\s+(actions/\S+@\S+)$', re.MULTILINE)
        protected_actions = set(uses.findall(WORKFLOW.read_text()))
        workflow = WORKFLOW.with_name('keirin-gorical-lap-segment-audit.yml').read_text()
        lap_actions = uses.findall(workflow)
        self.assertEqual(len(lap_actions), 3)
        for action in lap_actions:
            self.assertRegex(action, r'^actions/[a-z0-9-]+@[0-9a-f]{40}$')
            self.assertIn(action, protected_actions)

    def test_round_stage_replay_uses_protected_read_only_official_inputs(self):
        workflow = WORKFLOW.with_name('keirin-gorical-round-form.yml').read_text()
        self.assertIn("github.event_name == 'workflow_dispatch' && github.repository_id == '1416489937'", workflow)
        self.assertIn("github.ref == 'refs/heads/main' && github.ref_protected", workflow)
        self.assertIn('permissions:\n  contents: read\n  actions: read', workflow)
        self.assertIn('persist-credentials: false', workflow)
        self.assertIn('--compare-round-stage-form', workflow)
        self.assertIn("options: ['7', '14']", workflow)
        self.assertIn('[[ "$HISTORY_DAYS" == 7 || "$HISTORY_DAYS" == 14 ]] || exit 2', workflow)
        self.assertIn('--round-history-days "$HISTORY_DAYS"', workflow)
        self.assertIn('and .history_lookback_days == $history_days', workflow)
        self.assertIn('--sealed-round-stage-metrics "$sealed"', workflow)
        self.assertIn('and .feature_rule == "OFFICIAL_PRIOR_ROUND_STAGE_OWN_T15_V1"', workflow)
        self.assertIn('and .metrics_cipher_sha256 == $sha', workflow)
        self.assertIn('path: ${{ runner.temp }}/gorical-round-form.metrics.sealed.json', workflow)
        uses = re.compile(r'^\s*-\s+uses:\s+(actions/\S+@[0-9a-f]{40})$', re.MULTILINE)
        actions = uses.findall(workflow)
        self.assertEqual(len(set(actions)), 3)
        self.assertTrue(set(actions) <= set(uses.findall(WORKFLOW.read_text())))

    def test_recent_race_load_replay_only_uploads_the_bound_encrypted_metrics(self):
        workflow = WORKFLOW.with_name('keirin-gorical-round-form.yml').read_text()
        self.assertIn(
            "options: ['round-form', 'recent-race-load', 'completed-activity', "
            "'acceleration-crossings', 'grade-round-form', 'venue-affinity', 'venue-affinity-pool', 'venue-transition']",
            workflow,
        )
        self.assertIn("default: 'round-form'", workflow)
        self.assertIn("inputs.study != 'round-form' && format('-{0}', inputs.study) || ''", workflow)
        self.assertEqual(workflow.count("if: inputs.study == 'recent-race-load' || inputs.study == 'completed-activity'"), 2)
        trial = workflow.split('      - name: Measure pre-cutoff recent race load', 1)[1]
        self.assertIn('--compare-recent-race-load --sealed-recent-race-load-metrics "$sealed"', trial)
        self.assertIn('--include-completed-activity', trial)
        self.assertIn('"$INDEX_COMMIT" == dc9dd255ff5d2f595977f4b242ce97768ab5538a && "$REPLAY_COUNT" == 96', trial)
        self.assertIn('INITIAL_RESERVE_WITH_VERIFIED_COMPLETIONS_OUTSIDE_STRICT_HISTORY_V1', trial)
        self.assertIn('and (.recent_race_load_comparison |', trial)
        self.assertIn('and .metrics_cipher_sha256 == $sha', trial)
        self.assertIn('and .independent_future_races == 0', trial)
        self.assertIn('path: ${{ runner.temp }}/gorical-recent-race-load.metrics.sealed.json', trial)
        self.assertNotIn('contents: write', workflow)

    def test_retained_venue_affinity_shard_reuses_the_protected_encrypted_replay(self):
        from scripts.keirin_gorical import _parser

        workflow = WORKFLOW.with_name('keirin-gorical-round-form.yml').read_text()
        self.assertIn("if: inputs.retained_shard != ''", workflow)
        self.assertIn('[[ "$STUDY" == venue-affinity && "$RETAINED_SHARD" =~ ^[0-2]$ ]]', workflow)
        self.assertIn('options+=(--retained-shard "$RETAINED_SHARD")', workflow)
        self.assertIn('path: |\n            ${{ runner.temp }}/gorical-venue-affinity.json\n'
                      '            ${{ runner.temp }}/gorical-venue-affinity.sealed.json', workflow)
        replay, pool = workflow.split('  venue-affinity-pool:\n', 1)
        self.assertIn("inputs.study != 'venue-affinity-pool'", replay)
        self.assertIn("github.ref_protected && github.run_attempt == '1'", pool)
        self.assertIn('official-venue-affinity-pool --repo', pool)
        self.assertIn('path: ${{ runner.temp }}/gorical-venue-affinity-pool.json', pool)
        args = ['official-venue-affinity', '--repo', '.', '--index-commit', 'a' * 40,
                '--day', '2026-12-02', '--sealed-metrics', '/tmp/metrics.sealed.json']
        self.assertIsNone(_parser().parse_args(args).retained_shard)
        self.assertEqual(_parser().parse_args([*args, '--retained-shard', '0']).retained_shard, 0)

    def test_acceleration_crossings_replay_checks_the_fixed_cohort_and_only_uploads_sealed_metrics(self):
        workflow = WORKFLOW.with_name('keirin-gorical-round-form.yml').read_text()
        self.assertEqual(workflow.count("if: inputs.study == 'acceleration-crossings'"), 2)
        trial = workflow.split('      - name: Compare acceleration-aware checkpoint crossings', 1)[1]
        self.assertIn('dc9dd255ff5d2f595977f4b242ce97768ab5538a', trial)
        self.assertIn('"$REPLAY_COUNT" == 96 && "$HISTORY_DAYS" == 7', trial)
        self.assertIn('--compare-acceleration-crossings --sealed-acceleration-crossings-metrics "$sealed"', trial)
        self.assertIn('and .metrics_cipher_sha256 == $sha', trial)
        self.assertIn('and .independent_future_races == 0', trial)
        self.assertIn('path: ${{ runner.temp }}/gorical-acceleration-crossings.metrics.sealed.json', trial)
        self.assertNotIn('contents: write', workflow)

    def test_normal_official_notifications_recover_pace_evidence_after_scoring(self):
        score = WORKFLOW.read_text().split('  official-score:\n', 1)[1].split('  pages-refresh:\n', 1)[0]
        scoring, recovery = score.split('- name: Reconcile recent authenticated pace results', 1)
        self.assertIn('- name: Score exact GORICAL originals', scoring)
        self.assertIn('continue-on-error: true', recovery)
        self.assertIn('timeout-minutes: 2', recovery)
        self.assertIn('python -m scripts.keirin_gorical_retain_pace', recovery)
        self.assertIn('--reconcile-recent', recovery)
        self.assertIn("github.event_name == 'repository_dispatch'", recovery)
        self.assertIn("github.event_name == 'workflow_run'", recovery)
        self.assertIn(f"github.event.workflow_run.path != '{PACE_PATH}'", recovery)
        self.assertNotIn('workflow_dispatch', recovery)
        self.assertNotIn('secrets.', recovery)

        condition = recovery.split('        if: >-\n', 1)[1].split('        continue-on-error:', 1)[0]
        condition = ' '.join(condition.split()).replace('&&', ' and ').replace('||', ' or ')
        for event, upstream, partial, retention, nightly, permitted in (
                ('workflow_run', OFFICIAL_PATH, '', '', '', True),
                ('workflow_run', OFFICIAL_PATH, 'partial-window', '', '', False),
                ('workflow_run', RESULT_PATH, '', '', '', True),
                ('workflow_run', PACE_PATH, '', '', '', False),
                ('workflow_run', WEATHER_PATH, '', '', '', False),
                ('workflow_run', LINE_HOLD_PATH, '', str(RUN), '', False),
                ('repository_dispatch', '', '', '', '', True),
                ('repository_dispatch', '', '', '', '2026-12-10T00:29:00+09:00', False)):
            with self.subTest(event=event, upstream=upstream, partial=partial):
                github = SimpleNamespace(event_name=event, event=SimpleNamespace(workflow_run=SimpleNamespace(path=upstream)))
                needs = SimpleNamespace(signal=SimpleNamespace(outputs=SimpleNamespace(
                    partial_settlement_window=partial, line_hold_run=retention, nightly_source=nightly)))
                self.assertEqual(eval(condition, {'__builtins__': {}}, dict(github=github, needs=needs)), permitted)

    def test_retained_pace_replay_is_optional_read_only_and_bound_to_the_nightly_plan(self):
        text = WORKFLOW.read_text()
        self.assertIn('retained_pace_replay: ${{ steps.score.outputs.retained_pace_replay }}', text)
        job = text.split('  retained-pace-replay:\n', 1)[1].split('  nightly-future-pace-review:\n', 1)[0]
        self.assertIn('needs: official-score', job)
        self.assertIn('    permissions:\n      contents: read\n      actions: read', job)
        self.assertIn('persist-credentials: false', job)
        self.assertNotIn('contents: write', job)
        guard = job.split('    if: >-\n', 1)[1].split('    permissions:', 1)[0]
        guard = ' '.join(guard.split()).replace('&&', ' and ').replace('official-score.', 'official_score.')

        def allowed(*, event='workflow_run', upstream=PACE_PATH, protected=True, plan='fixture'):
            github = SimpleNamespace(repository_id=str(REPO_ID), ref='refs/heads/main', ref_protected=protected,
                                     event_name=event, event=SimpleNamespace(workflow_run=SimpleNamespace(path=upstream)))
            needs = SimpleNamespace(official_score=SimpleNamespace(outputs=SimpleNamespace(retained_pace_replay=plan)))
            return eval(guard, {'__builtins__': {}}, {'github': github, 'needs': needs})

        self.assertTrue(allowed())
        for invalid in (dict(plan=''), dict(event='workflow_dispatch'), dict(protected=False),
                        dict(upstream=RESULT_PATH), dict(upstream=OFFICIAL_PATH)):
            self.assertFalse(allowed(**invalid))

        block = job.split('      - name: Replay the retained pace selection\n', 1)[1]
        command = textwrap.dedent(block.split('        run: |\n', 1)[1])
        plan = dict(day='2026-12-11', study_first_day='2026-12-03', archive_commit='f' * 40, count=4,
                    review_evidence_sha256='c' * 64)
        with TemporaryDirectory() as folder:
            tmp = Path(folder)
            output, args = tmp / 'summary', tmp / 'args'
            fake = tmp / 'python'
            fake.write_text("#!/bin/bash\n"
                            "printf '%s\\n' \"$@\" >> \"$MOCK_ARGS\"\n"
                            "printf '%s\\n' \"$MOCK_REPORT\"\n"
                            "exit \"$MOCK_EXIT\"\n")
            fake.chmod(0o700)
            selection = dict(scope='RETAINED_PACE_RESEARCH_REPLAY', state='RESEARCH_PACE_ROLLED_BACK',
                             review_evidence_sha256=plan['review_evidence_sha256'], operational_model_changed=False)
            report = dict(schema='GORICAL_OFFICIAL_REPLAY_V1', scope='REPLAY_OF_AUTHENTICATED_OFFICIAL_INPUTS',
                          day=plan['day'], archive_commit=plan['archive_commit'], genuine_gorical_pre_cutoff_originals=0,
                          scores={}, research_pace_selection=selection)
            env = dict(os.environ, PATH=str(tmp) + os.pathsep + os.environ['PATH'],
                       GITHUB_STEP_SUMMARY=str(output), GITHUB_WORKSPACE=str(tmp), RUNNER_TEMP=str(tmp),
                       MOCK_ARGS=str(args), MOCK_REPORT=json.dumps(report), MOCK_EXIT='2')

            def run(request, **overrides):
                return subprocess.run(['bash', '-c', command],
                                      env=dict(dict(env, RETAINED_PACE_REPLAY=json.dumps(request)), **overrides),
                                      capture_output=True, text=True, check=False)

            for invalid in (dict(plan, unexpected=True), dict(plan, archive_commit='A' * 40),
                            dict(plan, day='2026-12-11\n'), dict(plan, study_first_day='wrong'),
                            dict(plan, count=5), dict(plan, count='4'), dict(plan, count=3.5)):
                self.assertNotEqual(run(invalid).returncode, 0)
            self.assertFalse(args.exists())
            self.assertEqual(run(plan).returncode, 0)
            self.assertIn('--count\n4\n', args.read_text())
            self.assertIn('--index-commit\n' + plan['archive_commit'], args.read_text())
            self.assertIn('--retained-pace-study-first\n' + plan['study_first_day'], args.read_text())
            self.assertIn('GORICAL_AUTO_RETAINED_PACE_REPLAY', output.read_text())
            altered = dict(report, genuine_gorical_pre_cutoff_originals=1)
            self.assertNotEqual(run(plan, MOCK_REPORT=json.dumps(altered), MOCK_EXIT='0').returncode, 0)
            for flags in (dict(review_evidence_sha256='d' * 64),
                          dict(operational_model_changed=True), dict(state='RESEARCH_PACE_REJECTED')):
                altered = dict(report, research_pace_selection=dict(selection, **flags))
                self.assertNotEqual(run(plan, MOCK_REPORT=json.dumps(altered)).returncode, 0)

    def run_gate(self, *, jobs=(), path=OFFICIAL_PATH, upstream='workflow_dispatch',
                 event='workflow_run', attempt=str(ATTEMPT), pages=None, event_payload=None,
                 actor=BOT, actor_id=BOT_ID, ref='refs/heads/main', protected='true', run_metadata=None,
                 conclusion='success', backfill='', score_backfill='', line_hold_backfill='',
                 day='', comparison_from='', comparison_to='', line_contest_review='',
                 run_statuses='', job_statuses='', include_diagnostics=False, clock_at=None, receiver_attempt=''):
        text = WORKFLOW.read_text()
        block = text.split('        id: source\n', 1)[1]
        script = re.search(r'^        run: \|\n((?:          .*\n)+)', block, re.M).group(1)
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            inventory, request, output, event_file, run_file = (folder / name for name in
                                                      ('inventory', 'request', 'output', 'event', 'run'))
            if event_payload is not None:
                event_file.write_text(json.dumps(event_payload))
            if pages is None:
                pages = [dict(total_count=len(jobs), jobs=list(jobs))]
            inventory.write_text('\n'.join(json.dumps(page) for page in pages))
            run_file.write_text(json.dumps(run_metadata))
            fake_gh = folder / 'gh'
            fake_gh.write_text(textwrap.dedent("""\
                #!/bin/bash
                printf '%s\\n' "$@" >> "$MOCK_REQUEST"
                case "$*" in
                  */jobs*) response="$MOCK_INVENTORY"; statuses="$MOCK_JOB_STATUSES" ;;
                  *) response="$MOCK_RUN"; statuses="$MOCK_RUN_STATUSES" ;;
                esac
                slot="$response.requests"
                attempt=0
                if [[ -f "$slot" ]]; then read -r attempt < "$slot"; fi
                printf '%s\\n' "$((attempt+1))" > "$slot"
                IFS=, read -ra sequence <<< "$statuses"
                status="${sequence[attempt]:-200}"
                if [[ "$status" == timeout ]]; then exit 124; fi
                if [[ "$status" != 200 ]]; then
                  head -n 1 "$response"
                  printf 'gh: Fixture response (HTTP %s)\\n' "$status" >&2
                  exit 1
                fi
                cat "$response"
                """))
            fake_gh.chmod(0o700)
            for command, body in (
                    ('sleep', 'exit 0\n'),
                    ('timeout', '[ "$1" = --kill-after=2s ] && [ "$2" = 22s ] || exit 2\nshift 2\nexec "$@"\n')):
                path_shim = folder / command
                path_shim.write_text('#!/bin/sh\n' + body)
                path_shim.chmod(0o700)
            if clock_at is not None:
                date = folder / 'date'
                jst_day = clock_at.astimezone(timezone(timedelta(hours=9))).date()
                date.write_text(f'#!/bin/sh\nif [ "$1" = +%F ]; then\n'
                                f'  printf "%s\\n" "{jst_day}"\nelse\n'
                                f'  printf "%s\\n" "{int(clock_at.timestamp())}"\nfi\n')
                date.chmod(0o700)
            env = dict(os.environ, PATH=str(folder) + os.pathsep + os.environ['PATH'],
                       GITHUB_EVENT_NAME=event, GITHUB_REPOSITORY=REPO, GITHUB_EVENT_PATH=str(event_file),
                       GITHUB_ACTOR=actor, GITHUB_ACTOR_ID=str(actor_id),
                       GITHUB_RUN_ATTEMPT=receiver_attempt,
                       GITHUB_REF=ref, GITHUB_REF_PROTECTED=protected,
                       GITHUB_OUTPUT=str(output), MOCK_REQUEST=str(request), MOCK_INVENTORY=str(inventory),
                       MOCK_RUN=str(run_file), MOCK_RUN_STATUSES=run_statuses, MOCK_JOB_STATUSES=job_statuses,
                       WEATHER_RETAIN_RUN=backfill, WEATHER_SCORE_RETAIN_RUN=score_backfill,
                       LINE_HOLD_RETAIN_RUN=line_hold_backfill, SCORE_DAY=day,
                       LINE_CONTEST_REVIEW=line_contest_review,
                       COMPARISON_FROM=comparison_from, COMPARISON_TO=comparison_to,
                       UPSTREAM_WORKFLOW_PATH=path, UPSTREAM_EVENT=upstream, UPSTREAM_RUN_ID=str(RUN),
                       UPSTREAM_RUN_ATTEMPT=attempt, UPSTREAM_HEAD_SHA=HEAD, UPSTREAM_CONCLUSION=conclusion)
            run = subprocess.run(['bash', '-e', '-c', textwrap.dedent(script)], env=env, capture_output=True,
                                 text=True, check=False)
            outcome = (run.returncode, output.read_text() if output.exists() else '',
                       request.read_text() if request.exists() else '')
            return outcome + (run.stderr,) if include_diagnostics else outcome

    def test_only_exact_path_event_and_job_make_the_gate_ready(self):
        exit_code, output, request = self.run_gate(jobs=[_unit(), _unit(id=334, name='official-sp-capture')])
        self.assertEqual((exit_code, output), (0, 'ready=true\n'))
        self.assertIn(f'/actions/runs/{RUN}/attempts/{ATTEMPT}/jobs?per_page=100', request)
        for event in ('schedule', 'workflow_dispatch'):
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

    def test_note_scores_do_not_query_job_inventory_or_unlock_official_scoring(self):
        self.assertEqual(self.run_gate(path=RESULT_PATH, upstream='workflow_run',
                                      jobs=[_unit(name='observe-results')]), (0, '', ''))

    def test_manual_weather_backfill_admits_one_canonical_run_without_other_inputs(self):
        self.assertEqual(self.run_gate(event='workflow_dispatch', backfill='47072646079'), (0, 'ready=true\n', ''))
        for value in ('0', '01', '-1', '+1', '1.0', ' 42', '42 ', '1\n2', '1,2', '123456789012345678'):
            with self.subTest(value=value):
                self.assertEqual(self.run_gate(event='workflow_dispatch', backfill=value), (1, '', ''))
        for conflict in (dict(day='2026-12-04'), dict(comparison_from='2026-12-03'), dict(comparison_to='2026-12-04')):
            with self.subTest(conflict=conflict):
                self.assertEqual(self.run_gate(event='workflow_dispatch', backfill='42', **conflict), (1, '', ''))
                self.assertEqual(self.run_gate(event='workflow_dispatch', **conflict), (0, 'ready=true\n', ''))

    def test_contest_review_manual_mode_does_not_admit_other_scoring(self):
        def manual(**inputs):
            payload = {'inputs': {'line_contest_review': 'true', **inputs}}
            return self.run_gate(event='workflow_dispatch', line_contest_review='true', event_payload=payload)

        self.assertEqual(manual(ticket_policy_replay='false', day=''), (0, 'line_contest_review=true\n', ''))
        for conflict in (dict(day='false'), dict(line_hold_retain_run='101'), dict(ticket_policy_replay='true'),
                         dict(rider_state_audit_slots='f' * 64)):
            with self.subTest(conflict=conflict):
                self.assertEqual(manual(**conflict), (1, '', ''))

    def test_contest_review_piggybacks_on_the_first_closed_jst_night(self):
        from scripts.keirin_gorical_line_contest_review import review_opens_at

        opens = review_opens_at()
        for delta, expected in ((-1, 'ready=true\n'), (0, 'line_contest_review=true\nready=true\n'), (1, 'ready=true\n')):
            with self.subTest(delta=delta):
                self.assertEqual(self.run_gate(event='schedule', clock_at=opens + timedelta(days=delta)), (0, expected, ''))

    def test_weather_writers_pass_exact_bound_run_arguments(self):
        workflow = WORKFLOW.read_text()
        with TemporaryDirectory() as folder:
            fake_python = Path(folder) / 'python'
            fake_python.write_text('#!/bin/bash\nprintf "%s\\n" "$@"\n')
            fake_python.chmod(0o700)
            env = dict(os.environ, PATH=folder + os.pathsep + os.environ['PATH'],
                       GITHUB_WORKSPACE=folder, UPSTREAM_RUN_ID=str(RUN), UPSTREAM_RUN_ATTEMPT='1',
                       UPSTREAM_HEAD_SHA=HEAD)
            for step, module, variable in (
                    ('Retain authenticated weather research evidence', 'scripts.keirin_gorical_retain_weather',
                     'WEATHER_RETAIN_RUN'),
                    ('Retain authenticated humidity scores', 'scripts.keirin_gorical_retain_weather_score',
                     'WEATHER_SCORE_RETAIN_RUN')):
                block = workflow.split(f'- name: {step}\n', 1)[1]
                script = re.search(r'^        run: \|\n((?:          .*\n)+)', block, re.M).group(1)
                for event, backfill, expected in (
                        ('workflow_dispatch', '47072646079', ['--backfill-run', '47072646079']),
                        ('workflow_run', '', ['--upstream-run', str(RUN), '--upstream-attempt', '1', '--upstream-sha', HEAD])):
                    if variable == 'WEATHER_SCORE_RETAIN_RUN' and event == 'workflow_run':
                        continue
                    with self.subTest(step=step, event=event):
                        run = subprocess.run(['bash', '-e', '-c', textwrap.dedent(script)],
                                             env=dict(env, GITHUB_EVENT_NAME=event, **{variable: backfill}),
                                             check=True, text=True, capture_output=True)
                        self.assertEqual(run.stdout.splitlines(), ['-m', module, '--repo', folder] + expected)

    def test_weather_score_backfill_allows_one_native_run_without_other_modes(self):
        self.assertEqual(self.run_gate(event='workflow_dispatch', score_backfill='47154704247'),
                         (0, 'ready=true\n', ''))
        for value in ('0', '001', '-1', '1e2', '42\n', '1,2', '123456789012345678'):
            with self.subTest(value=value):
                self.assertEqual(self.run_gate(event='workflow_dispatch', score_backfill=value), (1, '', ''))
        for conflict in (dict(day='2026-12-04'), dict(comparison_from='2026-12-03'),
                         dict(comparison_to='2026-12-04'), dict(backfill='47072646079')):
            with self.subTest(conflict=conflict):
                self.assertEqual(self.run_gate(event='workflow_dispatch', score_backfill='42', **conflict), (1, '', ''))

    def test_weather_score_recovery_is_bounded_and_uses_existing_events(self):
        workflow = WORKFLOW.read_text()
        name = workflow.splitlines()[0].removeprefix('name: ')
        triggers = re.search(r'^    workflows: (.+)$', workflow, re.M).group(1)
        self.assertNotIn(name, triggers)
        score = workflow.split('  official-score:\n', 1)[1].split('  pages-refresh:\n', 1)[0]
        recovery = score.split('- name: Reconcile recent authenticated humidity scores\n', 1)[1]
        recovery = recovery.split('      - name:', 1)[0]
        self.assertIn('continue-on-error: true', recovery)
        self.assertIn('timeout-minutes: 3', recovery)
        self.assertIn('python -m scripts.keirin_gorical_retain_weather_score --repo "$GITHUB_WORKSPACE" --reconcile-recent',
                      recovery)
        rule = recovery.split('        if: >-\n', 1)[1].split('        continue-on-error:', 1)[0]
        rule = ' '.join(rule.split()).removeprefix('${{ ').removesuffix(' }}')
        rule = (rule.replace('!cancelled()', 'not cancelled').replace('&&', ' and ').replace('||', ' or ')
                .replace('score-runtime', 'runtime'))
        for event, plan, nightly, cancelled, outcome, expected in (
                ('schedule', '', '', False, 'success', True),
                ('workflow_run', 'plan', '', False, 'success', True),
                ('repository_dispatch', 'plan', '', False, 'success', True),
                ('repository_dispatch', '', '2026-12-10T00:29:00+09:00', False, 'success', True),
                ('workflow_run', '', '', False, 'success', False),
                ('workflow_dispatch', 'plan', '', False, 'success', False),
                ('schedule', '', '', True, 'success', False),
                ('schedule', '', '', False, 'failure', False)):
            with self.subTest(event=event, plan=plan, cancelled=cancelled, outcome=outcome):
                steps = SimpleNamespace(runtime=SimpleNamespace(outcome=outcome),
                                        score=SimpleNamespace(outputs=SimpleNamespace(weather_result_plan=plan)))
                needs = SimpleNamespace(signal=SimpleNamespace(outputs=SimpleNamespace(nightly_source=nightly)))
                context = dict(github=SimpleNamespace(event_name=event), needs=needs, steps=steps, cancelled=cancelled)
                self.assertEqual(eval(rule, {'__builtins__': {}}, context), expected)

    def test_weather_signal_authenticates_the_exact_first_attempt_attestation(self):
        attestation = _unit(name='weather-attest', run_attempt=1)
        unrelated = _unit(id=334, name='weather-readback', run_attempt=1)
        pages = [dict(total_count=2, jobs=[unrelated]), dict(total_count=2, jobs=[attestation])]
        for upstream in ('workflow_dispatch', 'workflow_run'):
            with self.subTest(upstream=upstream):
                code, output, request = self.run_gate(path=WEATHER_PATH, upstream=upstream, attempt='1', pages=pages)
                self.assertEqual((code, output), (0, 'ready=true\n'))
                self.assertIn(f'/actions/runs/{RUN}/attempts/1/jobs?per_page=100', request)
        for jobs in ([], [unrelated], [dict(attestation, conclusion='failure')],
                     [dict(attestation, run_attempt=2)], [dict(attestation, run_attempt='1')],
                     [dict(attestation, run_id=str(RUN))], [dict(attestation, head_sha='a' * 40)],
                     [attestation, dict(attestation, id=334)]):
            with self.subTest(jobs=jobs):
                self.assertEqual(self.run_gate(path=WEATHER_PATH, attempt='1', jobs=jobs)[1], '')
        for changes in (dict(attempt='2'), dict(conclusion='cancelled'), dict(conclusion='timed_out'),
                        dict(upstream='schedule')):
            with self.subTest(changes=changes):
                options = dict(path=WEATHER_PATH, attempt='1', jobs=[attestation])
                self.assertEqual(self.run_gate(**dict(options, **changes)), (0, '', ''))

    def test_failed_weather_run_requires_its_attestation_to_have_succeeded(self):
        attestation = _unit(name='weather-attest', run_attempt=1)
        failed_sidecar = _unit(id=334, name='weather-trial-producer', run_attempt=1, conclusion='failure')
        options = dict(path=WEATHER_PATH, attempt='1', conclusion='failure')
        self.assertEqual(self.run_gate(**options, jobs=[attestation, failed_sidecar])[:2], (0, 'ready=true\n'))
        for jobs in ([failed_sidecar], [dict(attestation, conclusion='failure'), failed_sidecar]):
            with self.subTest(jobs=jobs):
                self.assertEqual(self.run_gate(**options, jobs=jobs)[:2], (0, ''))

    def test_non_successful_ambiguous_or_other_attempt_never_unlocks_secrets(self):
        for jobs in ([_unit(name='official-sp-capture')], [_unit(conclusion='failure')],
                     [_unit(conclusion='skipped')], [_unit(status='in_progress')],
                     [_unit(run_attempt=1)], [_unit(run_id=RUN + 1)], [_unit(head_sha='a' * 40)],
                     [_unit(), _unit(id=334)]):
            with self.subTest(jobs=jobs):
                self.assertEqual(self.run_gate(jobs=jobs)[1], '')
        self.assertEqual(self.run_gate(jobs=[_unit()], attempt='')[1:], ('', ''))

    def test_successful_nationwide_settlement_exports_only_the_exact_writer_window(self):
        step = dict(name='Compare due authenticated originals through the admitted official form path',
                    status='completed', conclusion='success', started_at='2026-12-09T15:20:00Z',
                    completed_at='2026-12-09T15:21:00Z')
        job = _unit(started_at='2026-12-09T15:19:57Z', completed_at='2026-12-09T15:21:10Z', steps=[step])
        code, output, _ = self.run_gate(jobs=[job])
        self.assertEqual(code, 0)
        outputs = dict(line.split('=', 1) for line in output.splitlines())
        self.assertEqual(set(outputs), {'ready', 'writer_window'})
        self.assertEqual(outputs['ready'], 'true')
        self.assertEqual(json.loads(outputs['writer_window']), {
            'started_at': step['started_at'], 'completed_at': step['completed_at'],
        })

        for steps in ([], [step, step], [dict(step, name=RESULT_STEP)], [dict(step, conclusion='skipped')],
                      [dict(step, started_at='2026-12-09T15:19:00Z')],
                      [dict(step, completed_at='2026-12-09T15:21:11Z')],
                      [dict(step, completed_at='2026-12-09T15:19:59Z')],
                      [dict(step, completed_at='malformed')]):
            with self.subTest(steps=steps):
                self.assertEqual(self.run_gate(jobs=[dict(job, steps=steps)])[:2], (0, 'ready=true\n'))

    def test_interrupted_nationwide_settlement_exports_only_the_exact_writer_window(self):
        writer = dict(name='Compare due authenticated originals through the admitted official form path',
                      status='completed', started_at='2026-12-04T02:27:35Z',
                      completed_at='2026-12-04T02:42:39Z')
        job = _unit(started_at='2026-12-04T02:27:27Z', completed_at='2026-12-04T02:42:43Z')
        for conclusion in ('cancelled', 'timed_out'):
            step = dict(writer, conclusion=conclusion)
            interrupted = dict(job, conclusion=conclusion, steps=[step])
            with self.subTest(conclusion=conclusion):
                code, output, _ = self.run_gate(conclusion=conclusion, jobs=[interrupted])
                self.assertEqual(code, 0)
                outputs = dict(line.split('=', 1) for line in output.splitlines())
                self.assertEqual(outputs, dict(ready='true', partial_settlement_window=json.dumps({
                    'started_at': writer['started_at'], 'completed_at': writer['completed_at'],
                }, separators=(',', ':'))))
        for jobs in (
                [dict(interrupted, started_at='2026-12-04T02:35:00Z')],
                [dict(interrupted, completed_at='2026-12-04T02:42:38Z')],
                [dict(interrupted, steps=[])],
                [dict(interrupted, steps=[dict(step, name=RESULT_STEP)])],
                [dict(interrupted, steps=[dict(step, conclusion='skipped')])],
                [dict(interrupted, steps=[step, step])],
                [dict(interrupted, run_attempt=ATTEMPT + 1)],
                [dict(interrupted, head_sha='a' * 40)],
                [interrupted, dict(interrupted, id=334)]):
            with self.subTest(jobs=jobs):
                self.assertEqual(self.run_gate(conclusion='timed_out', jobs=jobs)[1], '')
        self.assertEqual(self.run_gate(conclusion='failure', jobs=[interrupted])[1], '')
        self.assertEqual(self.run_gate(path=RESULT_PATH, conclusion='timed_out',
                                      jobs=[dict(interrupted, name='observe-results')])[1], '')

    def test_interrupted_live_observer_exports_the_exact_writer_window(self):
        window = dict(started_at='2026-12-04T10:01:40Z', completed_at='2026-12-04T10:16:48Z')
        expected = dict(ready='true', partial_settlement_window=json.dumps(window, separators=(',', ':')))
        writer = dict(name=RESULT_STEP, status='completed', **window)
        observer = _unit(name='observe-results', started_at='2026-12-04T10:01:36Z',
                         completed_at='2026-12-04T10:16:52Z', conclusion='cancelled',
                         steps=[dict(writer, conclusion='cancelled')])
        for event, conclusion in (('workflow_dispatch', 'cancelled'), ('schedule', 'timed_out')):
            step = dict(writer, conclusion=conclusion)
            job = dict(observer, conclusion=conclusion, steps=[step])
            with self.subTest(event=event, conclusion=conclusion):
                code, output, _ = self.run_gate(path=RESULT_PATH, upstream=event,
                                                conclusion=conclusion, jobs=[job])
                self.assertEqual(code, 0)
                self.assertEqual(dict(line.split('=', 1) for line in output.splitlines()), expected)

        cancelled = observer['steps'][0]
        short = dict(observer, started_at='2026-12-04T10:02:00Z',
                     steps=[dict(cancelled, started_at='2026-12-04T10:02:04Z')])
        for jobs in ([short], [dict(observer, steps=[])],
                     [dict(observer, steps=[dict(cancelled, name='Unrelated step')])],
                     [dict(observer, steps=[dict(cancelled, status='in_progress')])],
                     [dict(observer, steps=[cancelled, cancelled])],
                     [dict(observer, conclusion='timed_out')],
                     [dict(observer, run_attempt=ATTEMPT + 1)], [dict(observer, head_sha='a' * 40)],
                     [observer, dict(observer, id=334)]):
            with self.subTest(jobs=jobs):
                self.assertEqual(self.run_gate(path=RESULT_PATH, conclusion='cancelled', jobs=jobs)[1], '')

    def test_pace_retention_requires_an_exact_research_job_and_expected_event(self):
        step = dict(name=PACE_FIT_STEP, status='completed', conclusion='success')
        for upstream in ('schedule', 'workflow_dispatch', 'repository_dispatch'):
            with self.subTest(upstream=upstream):
                self.assertEqual(self.run_gate(path=PACE_PATH, upstream=upstream,
                                               jobs=[_unit(name='fit', steps=[step])])[:2], (0, 'ready=true\n'))
                self.assertEqual(self.run_gate(path=PACE_PATH, upstream=upstream,
                                               jobs=[_unit(name='aggregate')])[:2], (0, 'ready=true\n'))
                self.assertEqual(self.run_gate(path=PACE_PATH, upstream=upstream,
                                               jobs=[_unit(name='fit', steps=0), _unit(name='aggregate', id=334)])[:2],
                                 (0, 'ready=true\n'))
                self.assertEqual(self.run_gate(path=PACE_PATH, upstream=upstream,
                                               jobs=[_unit(name='aggregate', run_attempt=1)])[1], '')
                for notes in ([], {'step': step}, [dict(step, conclusion='skipped')], [dict(step, conclusion='failure')],
                              [dict(step, status='in_progress')], [dict(step, name='Different step')], [step, step]):
                    self.assertEqual(self.run_gate(path=PACE_PATH, upstream=upstream,
                                                   jobs=[_unit(name='fit', steps=notes)])[1], '')
        self.assertEqual(self.run_gate(path=PACE_PATH, upstream='pull_request', jobs=[_unit(name='fit')])[1], '')

    def test_nightly_source_notice_admission_is_serial_and_precedes_private_fit(self):
        pace = PACE_WORKFLOW.read_text()
        self.assertIn('types: [keirin-official-sp-source-ready, keirin-gorical-pace-late-results-ready]', pace)
        self.assertIn('queue: max', pace)
        self.assertIn("github.repository_id == '1416489937' && github.ref == 'refs/heads/main' && github.ref_protected", pace)
        self.assertIn("github.actor_id == '41898282'", pace)
        self.assertIn("github.actor == 'github-actions[bot]'", pace)
        before_fit, fit = pace.split('      - id: fit\n', 1)
        _, admission = before_fit.split('        id: admission\n', 1)
        self.assertIn("github.event_name == 'schedule' || (github.event_name == 'repository_dispatch'", admission)
        self.assertIn("steps.notice_clock.outputs.eligible == 'true'", admission)
        self.assertIn('GITHUB_TOKEN: ${{ github.token }}', admission)
        self.assertIn('python -m scripts.keirin_gorical_pace_admission', admission)
        self.assertNotIn('secrets.', admission)
        self.assertIn("github.event_name == 'workflow_dispatch' || steps.admission.outputs.ready == 'true'", fit)
        self.assertIn('[ "$GITHUB_EVENT_NAME" = repository_dispatch ]', fit)

    def test_pace_notice_clocks_skip_checkout_and_fit_dependencies_outside_their_windows(self):
        workflow = PACE_WORKFLOW.read_text()
        before_fit = workflow.split('      - id: fit\n', 1)[0]
        self.assertEqual(before_fit.count("if: github.event_name != 'repository_dispatch' || steps.notice_clock.outputs.eligible == 'true'"), 3)
        clock = before_fit.split('        id: notice_clock\n', 1)[1].split('      - uses:', 1)[0]
        self.assertIn("if: github.event_name == 'repository_dispatch'", clock)
        self.assertIn('NOTICE_ACTION: ${{ github.event.action }}', clock)
        script = textwrap.dedent(clock.split('        run: |\n', 1)[1])
        source_ready = 'keirin-official-sp-source-ready'
        pace_late = 'keirin-gorical-pace-late-results-ready'
        cases = ((source_ready, '0019', False), (source_ready, '0059', False), (source_ready, '0100', True),
                 (source_ready, '0759', True), (source_ready, '0800', False), (source_ready, '1600', False),
                 (pace_late, '0018', False), (pace_late, '0019', True), (pace_late, '0759', True),
                 (pace_late, '0800', False), (pace_late, '1600', False), ('unexpected', '0100', False))
        for action, jst_clock, admitted in cases:
            with self.subTest(action=action, jst_clock=jst_clock), TemporaryDirectory() as temp:
                folder = Path(temp)
                source, output = folder / 'date', folder / 'output'
                source.write_text('#!/bin/sh\n[ "$1" = +%H%M ] && [ "$TZ" = Asia/Tokyo ] && printf "%s\\n" "$MOCK_CLOCK"\n')
                source.chmod(0o700)
                run = subprocess.run(['bash', '-e', '-c', script], capture_output=True, text=True,
                                     env=dict(os.environ, PATH=str(folder) + os.pathsep + os.environ['PATH'],
                                              NOTICE_ACTION=action, MOCK_CLOCK=jst_clock, GITHUB_OUTPUT=str(output)), check=False)
                self.assertEqual(run.returncode, 0)
                self.assertEqual(output.read_text() if output.exists() else '', 'eligible=true\n' if admitted else '')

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

    def test_github_signal_recovers_transient_reads_and_discards_failed_partial_pages(self):
        step = dict(name=RESULT_STEP, status='in_progress', started_at='2026-12-02T01:49:11Z')
        observer = _unit(name='observe-results', status='in_progress', conclusion=None, steps=[step])
        pages = [dict(total_count=2, jobs=[observer]),
                 dict(total_count=2, jobs=[_unit(id=334, name='note-score')])]
        code, output, requests, _ = self.run_gate(
            event='repository_dispatch', event_payload=early_notice(), run_metadata=observer_run(), pages=pages,
            run_statuses='502,200', job_statuses='503,504,200', include_diagnostics=True)
        self.assertEqual(code, 0)
        self.assertIn('ready=true\n', output)
        self.assertIn('writer_window=', output)
        self.assertEqual(requests.count(f'/attempts/{ATTEMPT}\n'), 2)
        self.assertEqual(requests.count(f'/attempts/{ATTEMPT}/jobs?per_page=100'), 3)

    def test_github_signal_distinguishes_exhausted_and_hard_errors_from_semantic_holds(self):
        for statuses, attempts, marker in (
                ('502,503,504,200', 3, 'GORICAL_SIGNAL_GITHUB_API_RETRIES_EXHAUSTED'),
                ('403,200', 1, 'GORICAL_SIGNAL_GITHUB_API_HARD_FAILURE'),
                ('timeout,200', 1, 'GORICAL_SIGNAL_GITHUB_API_HARD_FAILURE')):
            with self.subTest(statuses=statuses):
                code, output, requests, stderr = self.run_gate(
                    jobs=[_unit()], job_statuses=statuses, include_diagnostics=True)
                self.assertNotEqual(code, 0)
                self.assertEqual(output, '')
                self.assertEqual(requests.count('/jobs?per_page=100'), attempts)
                self.assertIn(marker, stderr)
        for source, requested_jobs in ((observer_run(head_sha='9' * 40), 0), (observer_run(), 1)):
            with self.subTest(requested_jobs=requested_jobs):
                code, output, requests = self.run_gate(
                    event='repository_dispatch', event_payload=early_notice(), run_metadata=source,
                    jobs=[_unit(name='observe-results', status='in_progress', steps=[])])
                self.assertEqual((code, output), (0, ''))
                self.assertEqual(requests.count(f'/attempts/{ATTEMPT}\n'), 1)
                self.assertEqual(requests.count('/jobs?per_page=100'), requested_jobs)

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

    def test_line_hold_retention_signal_is_exclusive_and_requires_exact_successful_native_attestation(self):
        source = observer_run(path=LINE_HOLD_PATH, run_attempt=1, event='workflow_dispatch',
                              status='completed', conclusion='success')
        job = _unit(name='attest', run_attempt=1)
        ready = f'line_hold_run={RUN}\nline_hold_source_sha={HEAD}\n'
        for inputs in (dict(event='workflow_dispatch', line_hold_backfill=str(RUN)), dict(path=LINE_HOLD_PATH)):
            self.assertEqual(self.run_gate(jobs=[job], run_metadata=source, **inputs)[:2], (0, ready))
            self.assertEqual(self.run_gate(jobs=[dict(job, conclusion='skipped')], run_metadata=source,
                                           **inputs)[1], '')
            self.assertEqual(self.run_gate(jobs=[job, dict(job, id=199)], run_metadata=source, **inputs)[1], '')
            self.assertEqual(self.run_gate(jobs=[job], run_metadata=dict(source, path=RESULT_PATH), **inputs)[1], '')
        bot_source = dict(source, event='repository_dispatch', actor=dict(id=BOT_ID, login=BOT, type='Bot'))
        self.assertEqual(self.run_gate(path=LINE_HOLD_PATH, jobs=[job], run_metadata=bot_source)[:2], (0, ready))
        self.assertEqual(self.run_gate(path=LINE_HOLD_PATH, jobs=[job],
                                       run_metadata=dict(bot_source, actor=dict(id=432)))[1], '')
        self.assertEqual(self.run_gate(event='workflow_dispatch', line_hold_backfill=str(RUN),
                                       day='2026-12-04'), (1, '', ''))

    def test_early_notice_requires_exact_started_official_observer_attempt(self):
        step = dict(name=RESULT_STEP, status='in_progress', started_at='2026-12-02T01:49:11Z')
        job = _unit(name='observe-results', status='in_progress', conclusion=None, steps=[step])
        inputs = dict(event='repository_dispatch', event_payload=early_notice(), jobs=[job])
        for source in (observer_run(), observer_run(event='workflow_dispatch', status='completed')):
            with self.subTest(source=source):
                _, ready, requests = self.run_gate(**inputs, run_metadata=source)
                result = dict(line.split('=', 1) for line in ready.splitlines())
                self.assertEqual(result.get('ready'), 'true')
                self.assertEqual(json.loads(result['writer_window']), {'started_at': step['started_at'],
                                                                      'completed_at': None})
                self.assertIn(f'/attempts/{ATTEMPT}\n', requests)
                self.assertIn(f'/attempts/{ATTEMPT}/jobs?per_page=100', requests)
        completed = dict(step, status='completed', conclusion='cancelled', completed_at='2026-12-02T02:04:17Z')
        late = dict(inputs, jobs=[dict(job, status='completed', steps=[completed])])
        _, ready, _ = self.run_gate(**late, run_metadata=observer_run(status='completed'))
        self.assertIn(f'"completed_at":"{completed["completed_at"]}"', ready)
        for invalid_run in (observer_run(event='workflow_run'), observer_run(path=OFFICIAL_PATH),
                            observer_run(head_branch='topic'), observer_run(head_repository={'id': REPO_ID}),
                            observer_run(head_sha='9' * 40), observer_run(run_attempt=5),
                            observer_run(status='queued')):
            with self.subTest(invalid_run=invalid_run):
                self.assertFalse(self.run_gate(**inputs, run_metadata=invalid_run)[1])
        for invalid_job in (dict(job, run_id=RUN + 1), dict(job, run_attempt=1), dict(job, head_sha='9' * 40),
                            dict(job, name='official-sp-capture'), dict(job, steps=[]),
                            dict(job, steps=[dict(step, status='skipped')]),
                            dict(job, steps=[dict(step, started_at=None)])):
            with self.subTest(invalid_job=invalid_job):
                changes = dict(inputs, jobs=[invalid_job], run_metadata=observer_run())
                self.assertFalse(self.run_gate(**changes)[1])

    def test_early_notice_strictly_types_and_bounds_payload_before_querying_native_run(self):
        tomorrow = (datetime.now(timezone(timedelta(hours=9))).date() + timedelta(days=1)).isoformat()
        for payload in (early_notice(unexpected='extra'), early_notice(day='2026-11-31'),
                        early_notice(day=tomorrow), early_notice(day='2026-11-30\n'),
                        early_notice(run_id=str(RUN)), early_notice(run_id=True), early_notice(run_attempt=1024),
                        early_notice(archive_commit='not-a-sha'), early_notice(head_sha='2' * 41),
                        early_notice(result_sha256='c' * 64 + '\n'), early_notice(result_sha256='f' * 63),
                        early_notice(run_id=10 ** 15), notice(action=EARLY_ACTION, client_payload=[])):
            with self.subTest(payload=payload):
                self.assertEqual(self.run_gate(event='repository_dispatch', event_payload=payload)[1:], ('', ''))

    def test_late_notice_and_observer_completion_export_the_authenticated_writer_window(self):
        today = datetime.now(timezone(timedelta(hours=9))).date()
        day = (today - timedelta(days=2)).isoformat()
        step = dict(name=RESULT_STEP, status='completed', conclusion='success',
                    started_at='2026-12-02T01:49:11Z', completed_at='2026-12-02T01:59:11Z')
        job = _unit(name='observe-results', steps=[step])
        for result in (
            self.run_gate(event='repository_dispatch', event_payload=early_notice(day=day),
                          jobs=[job], run_metadata=observer_run(status='completed')),
            self.run_gate(path=RESULT_PATH, upstream='schedule', jobs=[job]),
        ):
            lines = dict(line.split('=', 1) for line in result[1].splitlines())
            self.assertEqual(lines.get('ready'), 'true')
            self.assertEqual(json.loads(lines['writer_window']),
                             {'started_at': step['started_at'], 'completed_at': step['completed_at']})

    def test_only_the_previous_days_result_within_the_overnight_window_wakes_rider_audit(self):
        jst = timezone(timedelta(hours=9))
        midnight = datetime.now(jst).replace(hour=0, minute=0, second=0, microsecond=0)
        prior = midnight.date() - timedelta(days=1)
        step = dict(name=RESULT_STEP, status='in_progress', started_at=midnight.isoformat())
        job = _unit(name='observe-results', status='in_progress', conclusion=None, steps=[step])
        for minute, day, attempt, eligible in (
                (18, prior, '1', False), (19, prior, '1', True), (479, prior, '1', True),
                (480, prior, '1', False), (19, midnight.date(), '1', False),
                (19, prior - timedelta(days=1), '1', False), (19, prior, '2', False)):
            with self.subTest(minute=minute, day=day, attempt=attempt):
                at = midnight + timedelta(minutes=minute)
                result = self.run_gate(event='repository_dispatch', event_payload=early_notice(day=day.isoformat()),
                                       jobs=[job], run_metadata=observer_run(), clock_at=at, receiver_attempt=attempt)
                self.assertEqual(result[0], 0)
                lines = dict(line.split('=', 1) for line in result[1].splitlines())
                self.assertEqual(lines['ready'], 'true')
                expected = at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ') if eligible else None
                self.assertEqual(lines.get('nightly_rider_result'), expected)


class GoricalAutomaticComparisonTests(unittest.TestCase):
    index = 'a' * 40
    code = 'b' * 40
    scope = 'c' * 64
    repo = Path.cwd()
    matched_opening = datetime(2026, 12, 9, 15, 19, tzinfo=timezone.utc)
    closed = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)

    def test_dated_venue_score_uses_an_optional_distinct_job_and_existing_serial_queue(self):
        workflow = WORKFLOW.read_text()
        parent = workflow.split('  official-score:\n', 1)[1].split('  pages-refresh:\n', 1)[0]
        legacy, dated = workflow.split('  certified-history-registered-score:\n', 1)[1].split(
            '  certified-history-dated-venue-score:\n', 1)
        dated = dated.split('  joint-finish-interval-score:\n', 1)[0]
        self.assertIn('dated_venue_history_request: ${{ steps.score.outputs.dated_venue_history_request }}', parent)
        self.assertIn('needs.official-score.outputs.registered_history_request', legacy)
        self.assertNotIn('--dated-venue', legacy)
        self.assertIn('--dated-venue --official-request', dated)
        self.assertIn('permissions:\n      contents: read\n      actions: read', dated)
        self.assertIn('group: gorical-rider-training-extension-score', legacy)
        self.assertIn('group: gorical-rider-training-extension-score', dated)
        self.assertIn('cancel-in-progress: false\n      queue: max', dated)
        self.assertIn('gorical-dated-venue-history/score.sealed.json', dated)
        for step in ('Score the registered older-history forecasts', 'Upload registered older-history evidence'):
            self.assertIn(step, legacy)
            self.assertIn(step, dated)

        guard = dated.split('    if: >-\n', 1)[1].split('    permissions:', 1)[0]
        guard = ' '.join(guard.split()).replace('&&', ' and ').replace('||', ' or ')
        guard = guard.replace('needs.official-score', 'needs.score')

        def allowed(*, event='schedule', protected=True, attempt='1', parent='success', request='frozen'):
            github = SimpleNamespace(repository_id=str(REPO_ID), ref='refs/heads/main', ref_protected=protected,
                                     run_attempt=attempt, event_name=event)
            needs = SimpleNamespace(score=SimpleNamespace(result=parent,
                                                           outputs=SimpleNamespace(dated_venue_history_request=request)))
            return eval(guard, {'__builtins__': {}}, dict(github=github, needs=needs))

        for event in ('repository_dispatch', 'workflow_run', 'schedule'):
            self.assertTrue(allowed(event=event))
        for invalid in (dict(protected=False), dict(attempt='2'), dict(request=''), dict(parent='failure'),
                        dict(event='workflow_dispatch')):
            self.assertFalse(allowed(**invalid))

    def test_nightly_closed_future_pace_runs_as_a_separate_guarded_sibling(self):
        workflow = WORKFLOW.read_text()
        parent = workflow.split('  official-score:\n', 1)[1].split('  pages-refresh:\n', 1)[0]
        child = workflow.split('  nightly-future-pace-review:\n', 1)[1]
        self.assertIn('nightly_future_pace_plan: ${{ steps.score.outputs.nightly_future_pace_plan }}', parent)
        self.assertIn('&& 35 || 20', parent)
        self.assertIn('needs: [signal, official-score]', child)
        self.assertIn('timeout-minutes: 35', child)
        self.assertIn('continue-on-error: true', child)
        self.assertIn('permissions:\n      contents: write\n      actions: read', child)
        self.assertIn('group: gorical-nightly-future-pace-review', child)
        self.assertIn('GORICAL_NIGHTLY_FUTURE_PACE_PLAN: ${{ needs.official-score.outputs.nightly_future_pace_plan }}', child)
        self.assertNotIn('GORICAL_PACE_CLOSED_CHECK', child)
        guard = child.split('    if: >-\n', 1)[1].split('    permissions:', 1)[0]
        guard = ' '.join(guard.strip().removeprefix('${{').removesuffix('}}').split())
        guard = guard.replace('&&', ' and ').replace('||', ' or ').replace('!cancelled()', 'not cancelled')
        guard = guard.replace('needs.official-score', 'needs.score')

        def allowed(*, event='schedule', action='', cron=MATCHED_REVIEW_CRON, plan='signed-scope',
                    parent='success', signal='success', ready='true', admitted='', protected=True, cancelled=False):
            github = SimpleNamespace(repository_id=str(REPO_ID), ref='refs/heads/main', ref_protected=protected,
                                     event_name=event, event=SimpleNamespace(action=action, schedule=cron))
            needs = SimpleNamespace(signal=SimpleNamespace(result=signal,
                                                            outputs=SimpleNamespace(ready=ready, nightly_source=admitted)),
                                    score=SimpleNamespace(result=parent,
                                                          outputs=SimpleNamespace(nightly_future_pace_plan=plan)))
            return eval(guard, {'__builtins__': {}}, dict(github=github, needs=needs, cancelled=cancelled))

        self.assertTrue(allowed())
        native = dict(event='repository_dispatch', action=NIGHTLY_ACTION, admitted='2026-12-10T00:29:00+09:00')
        self.assertTrue(allowed(**native))
        for invalid in (dict(plan=''), dict(parent='failure'), dict(signal='failure'), dict(ready='false'),
                        dict(cron='0 15 * * *'), dict(protected=False), dict(cancelled=True),
                        dict(event='workflow_run'), native | {'admitted': ''},
                        native | {'action': EARLY_ACTION}):
            with self.subTest(invalid=invalid):
                self.assertFalse(allowed(**invalid))

    def test_scheduled_observer_preserves_matched_review_without_coupling_normal_outputs(self):
        workflow = WORKFLOW.read_text()
        daily = workflow.split('  official-score:', 1)[1].split('\n  pages-refresh:', 1)[0]
        child = workflow.split('  matched-result-review:', 1)[1].split('\n  comparison-period:', 1)[0]
        self.assertIn('GORICAL_MATCHED_OBSERVER_SIGNAL: ${{ needs.signal.outputs.matched_observer_review }}', daily)
        for gate in ("github.event_name == 'workflow_run'", RESULT_PATH, 'run_attempt == 1',
                     "needs.signal.outputs.matched_observer_review", "needs.signal.result == 'success'",
                     "needs.official-score.outputs.matched_observer_review != 'false'",
                     'gorical-matched-period-review'):
            self.assertIn(gate, child)
        guard = child.split('${{ !cancelled()', 1)[1].split(' }}', 1)[0]
        guard = ('not cancelled' + ' '.join(guard.split())).replace('&&', ' and ').replace('||', ' or ')
        guard = guard.replace('needs.official-score', 'needs.score')
        observer = SimpleNamespace(path=RESULT_PATH, event='schedule', run_attempt=1)
        github = SimpleNamespace(repository_id=str(REPO_ID), ref='refs/heads/main', ref_protected=True,
                                 event_name='workflow_run', event=SimpleNamespace(workflow_run=observer))
        for daily, plan, signal, cancelled, expected in (
            ('success', 'true', 'success', False, True), ('failure', 'true', 'success', False, True),
            ('failure', '', 'success', False, True), ('failure', 'false', 'success', False, False),
            ('failure', '', 'failure', False, False), ('success', 'true', 'success', True, False),
        ):
            with self.subTest(daily=daily, plan=plan, signal=signal, cancelled=cancelled):
                needs = SimpleNamespace(signal=SimpleNamespace(result=signal,
                    outputs=SimpleNamespace(ready='true', matched_observer_review='true')),
                    score=SimpleNamespace(result=daily, outputs=SimpleNamespace(matched_observer_review=plan)))
                self.assertEqual(eval(guard, {'__builtins__': {}}, dict(github=github, needs=needs, cancelled=cancelled)),
                                 expected)

    def test_writer_completion_after_study_wakes_matched_review_once_per_native_run(self):
        gate = GoricalScoreWorkflowTests().run_gate
        step = dict(name=RESULT_STEP, status='completed', conclusion='success',
                    started_at='2026-12-09T15:10:00Z', completed_at='2026-12-09T15:19:00Z')
        for upstream, attempt, changed, expected in (
            ('schedule', '1', {}, True), ('workflow_dispatch', '1', {}, False), ('schedule', '2', {}, False),
            ('schedule', '1', {'completed_at': '2026-12-09T15:18:59Z'}, False),
            ('schedule', '1', {'conclusion': 'failure'}, False),
        ):
            with self.subTest(upstream=upstream, attempt=attempt, changed=changed):
                writer = dict(_unit(name='observe-results', steps=[dict(step, **changed)]), run_attempt=int(attempt))
                result = gate(path=RESULT_PATH, upstream=upstream, attempt=attempt, jobs=[writer])
                self.assertEqual(result[0], 0)
                self.assertEqual('matched_observer_review=true\n' in result[1], expected)

    def _check(self, at, *, existing=None, last_results=True, retry=False, save=None):
        from scripts import keirin_gorical_score as score
        from tests.test_gorical_matched_period_archive import evaluation as matched_fixture

        evaluation = matched_fixture(self.index, at=at.isoformat())
        if retry:
            evaluation['report']['days'][-1]['settlement_holds']['official_result_archive_or_admission_held'] = 1
        with (patch.object(score, 'period_review_scope', return_value=self.scope) as scope,
              patch.object(score, 'read_matched_period_review', return_value=existing) as read,
              patch.object(score.official, 'RecordStore') as store,
              patch.object(score, '_evaluate_period', return_value=evaluation) as evaluate,
              patch.object(score.score_privacy, 'seal_score_metrics', return_value=b'fixture-cipher') as seal,
              patch.object(score, 'append_matched_period_review', return_value=save or {'written': True}) as append):
            store.return_value.index = {'results': {'fixture': [{'source': 'synthetic'}]} if last_results else {}}
            result = score._review_matched_period(self.repo, self.index, self.code, b'fixture', at)
            if 'saved' in result:
                self.assertEqual(seal.call_args.kwargs['metrics'], evaluation)
                self.assertEqual(seal.call_args.kwargs['report_ref'], result['evaluation_sha256'])
            else:
                seal.assert_not_called()
            return result, (scope, read, store, evaluate, append), evaluation

    def test_jst_boundary_precedes_storage_and_retains_only_registered_range(self):
        open_result, mocks, _ = self._check(self.matched_opening - timedelta(seconds=1))
        self.assertEqual(open_result['state'], 'HELD_MATCHED_COMPARISON_WINDOW_OPEN')
        for mock in mocks:
            mock.assert_not_called()
        result, (scope, read, store, evaluate, append), evaluation = self._check(self.matched_opening)
        study = scope.call_args.args[2]
        self.assertEqual((study['first_day'], study['last_day'], study['registration_issue_comment']),
                         ('2026-12-03', '2026-12-09', 7340130917))
        read.assert_called_once_with(self.repo, self.index, study, self.scope)
        store.assert_called_once_with(self.repo, '2026-12-09', index_commit=self.index)
        evaluate.assert_called_once_with(self.repo, self.index, self.code, b'fixture',
                                        tuple(f'2026-12-{day:02}' for day in range(3, 10)), self.matched_opening,
                                        strict_result_clock=True)
        from race_ai.gorical.score_privacy import public_matched_evaluation

        public = public_matched_evaluation(evaluation)
        append.assert_called_once_with(self.repo, self.index, study, self.scope, public,
                                       encrypted_metrics=b'fixture-cipher')
        self.assertEqual(result['evaluation_sha256'], public['evaluation_sha256'])
        self.assertNotIn('log_loss', str(result['report']))
        self.assertEqual(result['saved'], {'written': True})

    def test_identical_scope_and_missing_final_day_return_before_scoring(self):
        retained = {'evidence_sha256': 'd' * 64}
        result, (_, _, store, evaluate, append), _ = self._check(self.matched_opening, existing=retained)
        self.assertEqual(result['state'], 'MATCHED_COMPARISON_PERIOD_ALREADY_REVIEWED')
        self.assertEqual(result['retained_evidence_sha256'], retained['evidence_sha256'])
        for mock in (store, evaluate, append):
            mock.assert_not_called()
        result, (_, _, _, evaluate, append), _ = self._check(self.matched_opening, last_results=False)
        self.assertEqual(result['state'], 'HELD_MATCHED_COMPARISON_FINAL_DAY_RESULTS')
        evaluate.assert_not_called()
        append.assert_not_called()

    def test_readback_failures_leave_same_scope_eligible_to_retry(self):
        result, (_, _, _, evaluate, append), _ = self._check(self.matched_opening, retry=True)
        self.assertEqual(result['state'], 'HELD_MATCHED_COMPARISON_READBACK')
        self.assertEqual(result['readback_held_days'], ['2026-12-09'])
        evaluate.assert_called_once()
        append.assert_not_called()
        self.assertNotIn('log_loss', str(result['report']))

    def test_not_yet_eligible_result_revision_cannot_seal_a_stale_scope(self):
        from scripts import keirin_gorical_score as score
        from race_ai.gorical.settlement import OfficialResultClockPending

        with (patch.object(score, 'period_review_scope', return_value=self.scope),
              patch.object(score, 'read_matched_period_review', return_value=None),
              patch.object(score, 'append_matched_period_review') as append,
              patch.object(score.official, 'RecordStore') as store,
              patch.object(score, '_evaluate_period', side_effect=OfficialResultClockPending(
                  'GORICAL_FUTURE_RESULT_CLOCK_PENDING'))):
            store.return_value.index = {'results': {'fixture': [{'source': 'synthetic'}]}}
            report = score._review_matched_period(self.repo, self.index, self.code, b'fixture', self.matched_opening)
        self.assertEqual(report['state'], 'HELD_MATCHED_COMPARISON_RESULT_CLOCK')
        append.assert_not_called()

    def _run_nightly(self, *, upstream_attempt=ATTEMPT, replay_plan=None, plan_failure=None):
        from scripts import keirin_gorical_retain_pace as retention
        from scripts import keirin_gorical_score as score

        repository = dict(id=REPO_ID, full_name=REPO)
        producer = dict(id=RUN, run_attempt=ATTEMPT, head_sha=HEAD, path=PACE_PATH, event='repository_dispatch',
                        head_branch='main', status='completed', repository=repository, head_repository=repository,
                        actor=dict(id=BOT_ID, login=BOT, type='Bot'))
        env = dict(score.GENUINE_RUNTIME, GITHUB_EVENT_NAME='workflow_run', GITHUB_SHA=self.code,
                   GITHUB_WORKSPACE=str(self.repo), GORICAL_PACE_CLOSED_CHECK='true',
                   RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture', UPSTREAM_PACE_RUN_ID=str(RUN),
                   UPSTREAM_PACE_RUN_ATTEMPT=str(upstream_attempt), UPSTREAM_PACE_HEAD_SHA=HEAD)
        with (TemporaryDirectory() as temp,
              patch.dict(os.environ, env, clear=True),
              patch.object(score, 'datetime') as date,
              patch.object(score.official, 'fetch_partial_head', return_value=self.index),
              patch.object(score, '_cmd', return_value=(0, self.code)),
              patch.object(retention.archive, '_cmd', return_value=(0, self.code)),
              patch.object(score, '_review_future_pace', return_value={'result': 'existing_pace'}) as pace,
              patch.object(score, '_review_ordered_mc_period', return_value={'result': 'existing_calibration'}),
              patch.object(score, '_review_matched_period', return_value={'result': 'matched'}) as matched,
              patch.object(score, 'plan_retained_pace_replay') as plan,
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO())):
            event = Path(temp) / 'event.json'
            event.write_text(json.dumps(dict(action='completed', repository=repository, workflow_run=producer)))
            os.environ['GITHUB_EVENT_PATH'] = str(event)
            output = Path(temp) / 'github-output'
            os.environ['GITHUB_OUTPUT'] = str(output)

            def plan_after_reviews(*_args, **_kwargs):
                pace.assert_called_once()
                matched.assert_called_once()
                if plan_failure is not None:
                    raise plan_failure
                return replay_plan

            plan.side_effect = plan_after_reviews
            date.now.return_value = self.closed
            exit_code = score.main()
            output = output.read_text() if output.exists() else ''
        return exit_code, out.getvalue(), matched, plan, output

    def test_real_nightly_entry_requires_trusted_signal_for_automatic_review(self):
        exit_code, out, matched, plan, output = self._run_nightly()
        self.assertEqual(exit_code, 0)
        self.assertEqual(output, '')
        plan.assert_called_once_with(self.repo, self.index, self.code, at=self.closed, private_pem=b'fixture')
        matched.assert_called_once_with(self.repo, self.index, self.code, b'fixture', self.closed)
        self.assertEqual([json.loads(line) for line in out.splitlines()],
                         [{'result': 'existing_pace'},
                          {'ordered_mc_calibration_review': {'result': 'existing_calibration'}},
                          {'matched_comparison_review': {'result': 'matched'}}])
        exit_code, _, matched, plan, output = self._run_nightly(upstream_attempt=ATTEMPT + 1)
        self.assertEqual(exit_code, 2)
        self.assertEqual(output, '')
        plan.assert_not_called()
        matched.assert_not_called()

    def _run_scheduled_review(self, *, cron=MATCHED_REVIEW_CRON, overrides=None, native=None, at=None):
        from scripts import keirin_gorical_score as score

        env = dict(score.GENUINE_RUNTIME, GITHUB_EVENT_NAME='schedule', GITHUB_SHA=self.code,
                   GITHUB_WORKSPACE=str(self.repo), RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture')
        env.update(overrides or {})
        with (TemporaryDirectory() as temp, patch.dict(os.environ, env, clear=True),
              patch.object(score, 'datetime') as date,
              patch.object(score, '_cmd', return_value=(0, self.code)),
              patch.object(score.official, 'fetch_partial_head', return_value=self.index) as fetch,
              patch.object(score, '_review_matched_period', return_value={'state': 'fixture-saved'}) as review,
              patch.object(score, 'verify_day_records') as daily,
              patch.object(score, '_verify_future_review_trigger') as nightly,
              patch('race_ai.gorical.comparators._bounded_worker', return_value=None),
              patch.object(score, 'ordered_mc_review_scope', return_value=self.scope),
              patch.object(score, 'read_ordered_mc_review', return_value={'retained': True}),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as error):
            event = Path(temp) / 'event.json'
            event.write_text(json.dumps({'schedule': cron} if native is None else native))
            os.environ['GITHUB_EVENT_PATH'] = str(event)
            os.environ['GITHUB_OUTPUT'] = str(Path(temp) / 'github-output')
            date.now.return_value = self.closed if at is None else at
            exit_code = score.main()
            daily.assert_not_called()
            nightly.assert_not_called()
        return exit_code, out.getvalue(), error.getvalue(), fetch, review

    def test_scheduled_closed_comparison_runs_independently_of_daily_scoring_and_pace(self):
        exit_code, out, error, fetch, review = self._run_scheduled_review(at=self.matched_opening)
        self.assertEqual(exit_code, 0, error)
        fetch.assert_called_once_with(self.repo, with_ancestry=True)
        review.assert_called_once_with(self.repo, self.index, self.code, b'fixture', self.matched_opening)
        self.assertEqual(json.loads(out), {'matched_comparison_review': {'state': 'fixture-saved'}})

    def test_scheduled_closed_comparison_rejects_other_crons_and_scopes(self):
        for changes in (
                {'cron': '0 15 * * *'},
                {'overrides': {'GORICAL_SCORE_DAY': '2026-12-09'}},
                {'overrides': {'GORICAL_PACE_CLOSED_CHECK': 'true'}},
                {'overrides': {'GITHUB_REF_PROTECTED': 'false'}},
                {'overrides': {'GITHUB_JOB': 'comparison-period'}}):
            with self.subTest(changes=changes):
                exit_code, _, _, fetch, review = self._run_scheduled_review(**changes)
                self.assertEqual(exit_code, 2)
                fetch.assert_not_called()
                review.assert_not_called()

    def test_native_nightly_review_recovers_queued_work_without_starting_daily_scores(self):
        native = notice(action=NIGHTLY_ACTION, client_payload={
            'run_id': RUN, 'run_attempt': ATTEMPT, 'head_sha': HEAD, 'day': '2026-12-10',
        })
        admitted = self.closed + timedelta(hours=7, minutes=56)
        when = admitted + timedelta(minutes=15)
        environment = dict(GITHUB_EVENT_NAME='repository_dispatch', GITHUB_ACTOR=BOT, GITHUB_ACTOR_ID=str(BOT_ID),
                           GITHUB_RUN_ATTEMPT='1', GORICAL_NIGHTLY_SOURCE_ADMITTED_AT=admitted.isoformat())
        status, out, error, fetch, review = self._run_scheduled_review(native=native, overrides=environment, at=when)
        self.assertEqual(status, 0, error)
        fetch.assert_called_once_with(self.repo, with_ancestry=True)
        review.assert_called_once_with(self.repo, self.index, self.code, b'fixture', when)
        self.assertEqual(json.loads(out), {'matched_comparison_review': {'state': 'fixture-saved'}})

        for event, changes, at in (
                (native, {'GORICAL_NIGHTLY_SOURCE_ADMITTED_AT': ''}, when),
                (native, {'GORICAL_NIGHTLY_SOURCE_ADMITTED_AT': self.closed.isoformat()}, when),
                (native, {'GORICAL_NIGHTLY_SOURCE_ADMITTED_AT': (when + timedelta(minutes=1)).isoformat()}, when),
                (native, {'GITHUB_ACTOR_ID': '100'}, when),
                (native, {'GITHUB_RUN_ATTEMPT': '2'}, when),
                (native, {}, admitted + timedelta(hours=2, seconds=1)),
                (dict(native, action=ACTION), {}, when),
                (dict(native, client_payload=dict(native['client_payload'], day='2026-12-09')), {}, when)):
            with self.subTest(event=event, changes=changes, at=at):
                status, _, _, fetch, review = self._run_scheduled_review(
                    native=event, overrides=environment | changes, at=at)
                self.assertEqual(status, 2)
                fetch.assert_not_called()
                review.assert_not_called()

    def test_only_successful_optional_nightly_plan_emits_compact_job_output(self):
        fixture = dict(day='2026-12-09', study_first_day='2026-11-29', archive_commit=self.index, count=4,
                       review_evidence_sha256='f' * 64)
        exit_code, _, _, _, output = self._run_nightly(replay_plan=fixture)
        self.assertEqual(exit_code, 0)
        self.assertEqual(output, 'retained_pace_replay=' + json.dumps(fixture, separators=(',', ':')) + '\n')
        exit_code, out, _, _, output = self._run_nightly(plan_failure=ValueError('private-lookup-context'))
        self.assertEqual(exit_code, 0)
        self.assertEqual(output, '')
        self.assertIn({'state': 'HELD_RETAINED_PACE_REPLAY_PLAN', 'error_type': 'ValueError'},
                      [json.loads(line) for line in out.splitlines()])
        self.assertNotIn('private-lookup-context', out)


if __name__ == '__main__':
    unittest.main()
