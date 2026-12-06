"""Production gates for the result observer, separate from forecast jobs."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import textwrap
from types import SimpleNamespace as NS
import unittest

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT/'.github/workflows/keirin-result-live.yml'
PROSPECTIVE_BASE = 'dt-r1-official-prospective-base'
PROSPECTIVE_FREEZES = ('dt-r1-official-line-relationship-freeze', 'dt-r1-official-back-third-freeze')
PROSPECTIVE_READERS = ('dt-r1-official-line-relationship-rescore', 'dt-r1-official-back-third-rescore')


class LiveWorkflowTests(unittest.TestCase):
    def text(self): return PATH.read_text()

    def job(self): return self.text().split('  observe-results:\n',1)[1].split('  publish-rider-dossiers:\n',1)[0]

    def test_sealed_stage_titles_identify_only_eligible_handoff_modes(self):
        title = ' '.join(self.text().split('run-name: >-', 1)[1].split('\non:', 1)[0].split())
        expression = title[3:-2].strip().replace('&&', ' and ').replace('||', ' or ')
        modes = ('dt-r1-shadow', 'codex-shadow', 'dt-r1-order-shadow', 'dt-r1-order-half-lap-shadow',
                 'dt-r1-readback', 'codex-readback', 'dt-r1-order-readback',
                 'dt-r1-retain', 'codex-retain', 'dt-r1-order-retain')
        cases = [('workflow_dispatch', mode, False, '456', f'KEIRIN sealed {mode} 123 456') for mode in modes]
        cases += [('workflow_dispatch', 'codex-primary-settle', False, '456', 'KEIRIN result updates'),
                  ('workflow_dispatch', 'gorione-readback', False, '',
                   'KEIRIN GORIONE gorione-readback 2026-12-01'),
                  ('workflow_dispatch', PROSPECTIVE_BASE, False, '',
                   'KEIRIN DT-R1 prospective baseline 2026-12-01'),
                  ('workflow_dispatch', PROSPECTIVE_BASE, True, '', f'KEIRIN sealed {PROSPECTIVE_BASE} - -'),
                  ('schedule', PROSPECTIVE_BASE, True, '', 'KEIRIN result updates'),
                  ('schedule', 'dt-r1-readback', False, '', 'KEIRIN result updates')]
        cases += [('workflow_dispatch', mode, False, '', f'KEIRIN sealed {mode} 123 -')
                  for mode in PROSPECTIVE_FREEZES]
        cases += [('workflow_dispatch', mode, False, '', f'KEIRIN sealed {mode} 123 789')
                  for mode in PROSPECTIVE_READERS]
        cases += [('workflow_dispatch', mode, True, '456', 'KEIRIN result updates')
                  for mode in PROSPECTIVE_READERS]
        cases = [(*case, '') for case in cases]
        cases += [('workflow_dispatch', mode, True, '456', f'KEIRIN registered result {mode} 456 ' + 'b'*64, 'b'*64)
                  for mode in PROSPECTIVE_READERS]
        cases.append(('workflow_dispatch', 'observe', False, '', 'KEIRIN official result observation', ''))
        for event, mode, enroll, reader, expected, digest in cases:
            with self.subTest(event=event, mode=mode, enroll=enroll, reader=reader):
                values = dict(github=NS(event_name=event, workflow='KEIRIN result updates'),
                              inputs=NS(mode=mode, dt_r1_producer_run='123', dt_r1_readback_run=reader,
                                        dt_r1_blind_base_run='789', dt_r1_prospective_followup=enroll,
                                        dt_r1_prospective_result_sha=digest,
                                        dossier_day='2026-12-01'),
                              startsWith=lambda value, key: value.startswith(key), fromJSON=json.loads,
                              contains=lambda items, value: value in items,
                              format=lambda template, *args: template.format(*args))
                self.assertEqual(eval(expression, {'__builtins__': {}}, values), expected)

    def test_prospective_followup_requires_explicit_opt_in(self):
        block = self.text().split('      dt_r1_prospective_followup:\n', 1)[1].split('\n  schedule:', 1)[0]
        own = re.split(r'\n      [a-z_]+:', block, maxsplit=1)[0]
        self.assertIn('type: boolean', own)
        self.assertIn('required: false', own)
        self.assertIn('default: false', own)

    def test_reviewed_numeric_replay_uses_existing_protected_receipt_job(self):
        mode = "dt-r1-reviewed-numeric-replay"
        self.assertIn(mode, self.text().split("options:", 1)[1].split("\n", 1)[0])
        self.assertIn(f"inputs.mode == '{mode}'", self.job().split("    steps:", 1)[0])
        section = self.job().split(f'if [[ "$RESULT_MODE" = {mode} ]]; then', 1)[1]
        body = section.split("\n            exit 0", 1)[0]
        self.assertIn("scripts.keirin_reviewed_numeric_replay verify", body)
        self.assertIn("60fa772f788bee3c51e7c86269a494961c9b2515", body)
        self.assertIn("state/keirin/research/dt-r1-video/v1", body)
        self.assertIn("archive_pin=5f40bc59ea314d0e0019f8e4b14d0b803630d2cd", body)
        self.assertIn("cipher_sha=af0973e91705eb1eec802366f72f726b374078ed758f9770ac8d22033ee01775", body)
        self.assertIn("""[[ "$DOSSIER_DAY" = '2026-12-01' ]]""", body)
        scheduling = self.text().split("\nconcurrency:", 1)[1].split("\njobs:", 1)[0]
        self.assertIn(f'"{mode}"', scheduling.split("'-settlement'", 1)[0])
        self.assertIn('> "$root/private/reviewed-replay.sealed.json"', body)
        self.assertIn('"$root/safe/summary.json"', body)
        self.assertNotIn('git push', body)

    def test_long_running_dt_r1_tools_have_bounded_manual_time(self):
        expression = self.job().split('    timeout-minutes: ', 1)[1].splitlines()[0]
        self.assertTrue(expression.startswith('${{ ') and expression.endswith(' }}'))
        expression = expression[4:-3].replace('&&', ' and ').replace('||', ' or ')
        for event, mode, limit in (
            ('workflow_dispatch', 'dt-r1-exact-settle', 22),
            ('workflow_dispatch', 'dt-r1-official-opponent-residual', 22),
            ('workflow_dispatch', 'dt-r1-official-back-residual', 15),
            ('workflow_dispatch', 'dt-r1-official-prior-back-head-replay', 22),
            ('workflow_dispatch', 'dt-r1-settle', 15),
            ('workflow_dispatch', 'codex-primary-settle', 15),
            ('workflow_dispatch', 'dt-r1-primary-numerics', 15),
            ('workflow_dispatch', 'dt-r1-order-profile-diagnose', 15),
            ('workflow_dispatch', 'dt-r1-order-profile-settle', 22),
            ('schedule', 'dt-r1-order-profile-settle', 15),
            ('workflow_dispatch', 'dt-r1-primary-profile-confirm', 15),
            ('workflow_dispatch', 'codex-primary-profile-settle', 22),
            ('schedule', 'codex-primary-profile-settle', 15),
            ('workflow_dispatch', 'dt-r1-shadow', 15),
            ('schedule', 'dt-r1-exact-settle', 15),
            ('schedule', 'dt-r1-official-opponent-residual', 15),
        ):
            with self.subTest(event=event, mode=mode):
                context = dict(github=NS(event_name=event), inputs=NS(mode=mode, dt_r1_codex_primary_avx2_archive=''))
                self.assertEqual(eval(expression, {'__builtins__': {}}, context), limit)

    def test_observer_runs_independently_of_forecast_capture_with_same_permissions(self):
        block = self.job()
        self.assertNotIn('github-only-owner-capture', block)
        self.assertIn('needs: tests', block)
        self.assertIn('contents: write', block)
        self.assertIn('actions: read', block)
        self.assertNotIn('id-token:', self.text())
        self.assertIn('cancel-in-progress: false', self.text())
        self.assertIn('scripts.keirin_result_watch', block)
        self.assertIn('--interval-seconds 60', block)
        self.assertIn('--duration-seconds 540', block)
        self.assertIn('--max-ticks 10', block)

    def test_existing_result_lanes_preserve_pending_runs(self):
        block = self.text().split('\nconcurrency:\n', 1)[1].split('\njobs:', 1)[0]
        self.assertIn('queue: max', block)

    def test_bot_readback_notifies_after_upload_and_cleanup(self):
        block = self.job()
        receipt = block.index('id: observer-receipt')
        cleanup = block.index('Destroy ephemeral plaintext')
        signal = block.index('Notify the sealed readback handoff')
        self.assertLess(receipt, cleanup)
        self.assertLess(cleanup, signal)
        step = block[signal:].split('      - name:', 1)[0]
        self.assertIn("github.actor == 'github-actions[bot]'", step)
        self.assertIn("steps.observer-receipt.outputs.artifact-id != ''", step)
        self.assertIn('event_type=keirin-sealed-readback-finished', step)
        self.assertIn('client_payload[run_id]=$GITHUB_RUN_ID', step)
        for mode in ('dt-r1-readback', 'codex-readback', 'dt-r1-order-readback'):
            self.assertIn(f"inputs.mode == '{mode}'", step)
        self.assertNotIn("inputs.mode == 'dt-r1-shadow'", step)
        self.assertNotIn('secrets.', step)

    def test_bot_prospective_completion_signals_a_non_cancelled_freeze_or_independent_readback(self):
        block = self.job()
        signal = block.index('Notify the prospective DT-R1 handoff')
        self.assertLess(block.index('id: observer-receipt'), block.index('Destroy ephemeral plaintext'))
        self.assertLess(block.index('Destroy ephemeral plaintext'), signal)
        step = block[signal:].split('      - name:', 1)[0]
        self.assertIn('GH_TOKEN: ${{ github.token }}', step)
        self.assertIn('event=keirin-dt-r1-prospective-finished', step)
        self.assertIn('event=keirin-dt-r1-registered-result-finished', step)
        self.assertIn('REGISTERED_RESULT: ${{ inputs.dt_r1_prospective_result_sha }}', step)
        self.assertEqual(re.findall(r'client_payload\[([^]]+)\]', step), ['run_id'])
        self.assertIn('\"client_payload[run_id]=$GITHUB_RUN_ID\"', step)
        self.assertNotIn('secrets.', step)
        expression = ' '.join(step.split('if: >-', 1)[1].split('continue-on-error:', 1)[0].split())
        expression = expression.replace('&&', ' and ').replace('||', ' or ').replace('!cancelled()', 'not cancelled()')
        expression = expression.replace('steps.observer-receipt.outputs.artifact-id', 'artifact_id')
        candidates = [({}, True, mode) for mode in (*PROSPECTIVE_FREEZES, *PROSPECTIVE_READERS)]
        candidates += [({'reader': '456'}, False, mode) for mode in PROSPECTIVE_READERS]
        candidates += [({'reader': '456', 'digest': 'b'*64}, True, mode) for mode in PROSPECTIVE_READERS]
        candidates += [({}, False, mode) for mode in (PROSPECTIVE_BASE, 'dt-r1-readback',
                        'dt-r1-official-line-relationship-audit', 'dt-r1-official-back-third-audit', 'observe')]
        candidates += [({key: value}, False, PROSPECTIVE_FREEZES[0]) for key, value in (
            ('actor', 'haji84'), ('event', 'schedule'), ('ref', 'refs/heads/feature'),
            ('cancelled', True), ('artifact', ''))]
        for changes, wanted, mode in candidates:
            with self.subTest(changes=changes, mode=mode):
                data = dict(actor='github-actions[bot]', event='workflow_dispatch', ref='refs/heads/main',
                            cancelled=False, artifact='123', reader='', digest='')
                data.update(changes)
                context = dict(github=NS(actor=data['actor'], event_name=data['event'], ref=data['ref']),
                               inputs=NS(mode=mode, dt_r1_readback_run=data['reader'],
                                         dt_r1_prospective_result_sha=data['digest']),
                               artifact_id=data['artifact'],
                               always=lambda: True, cancelled=lambda: data['cancelled'], fromJSON=json.loads,
                               contains=lambda items, value: value in items)
                self.assertEqual(eval(expression, {'__builtins__': {}}, context), wanted)

    def test_saved_dt_r1_settlement_uses_separate_concurrency_from_the_live_observer(self):
        group = self.text().split('\nconcurrency:\n', 1)[1].split('  group: ', 1)[1].split('  cancel-in-progress:', 1)[0]
        group = ' '.join(group.split()).removeprefix('>- ')
        saved = ('dt-r1-settle', 'dt-r1-exact-settle', 'codex-settle', 'codex-primary-settle', 'dt-r1-primary-numerics',
                 'dt-r1-primary-profile-confirm',
                 'codex-primary-profile-settle',
                 'dt-r1-order-profile-diagnose',
                 'dt-r1-order-profile-settle',
                 'dt-r1-order-numerics', 'dt-r1-order-half-lap-prospective-settle',
                 'dt-r1-official-prior-back-head-replay',
                 'dt-r1-official-blind-rescore', 'dt-r1-official-blind-supplement-rescore',
                 'dt-r1-official-back-third-audit', *PROSPECTIVE_FREEZES, *PROSPECTIVE_READERS)
        writers = ('observe', 'dt-r1-retain', 'codex-retain', 'dt-r1-shadow', 'dt-r1-official-blind-publish', 'dt-r1-note-publish')
        versions = ('dt-r1-official-blind-day', PROSPECTIVE_BASE, 'gorione-freeze', 'gorione-readback',
                    'gorione-publish', 'gorione-score')
        cases = [('workflow_dispatch', mode, '-settlement') for mode in saved]
        cases += [('workflow_dispatch', mode, '') for mode in writers]
        cases += [('workflow_dispatch', mode, '-gorione') for mode in versions]
        cases += [('schedule', '', ''), ('schedule', 'dt-r1-exact-settle', ''), ('push', '', ''),
                  ('workflow_run', '', '-settlement'), ('workflow_dispatch', 'dt-r1-note-score-auto', '-settlement'),
                  ('workflow_dispatch', 'measure-confidence', '-confidence'),
                  ('workflow_dispatch', 'measure-confidence-evidence', '-confidence')]
        for event, mode, suffix in cases:
            with self.subTest(event=event, mode=mode):
                context = dict(github=NS(ref='refs/heads/main', event_name=event, event=NS(inputs=NS(mode=mode))),
                               inputs=NS(mode=mode), contains=lambda values, item: item in values, fromJSON=json.loads,
                               startsWith=lambda value, prefix: value.startswith(prefix))

                def resolve(expression):
                    expression = expression.group(1).strip().replace('&&', ' and ').replace('||', ' or ')
                    return eval(expression, {'__builtins__': {}}, context)

                self.assertEqual(re.sub(r'\$\{\{(.*?)\}\}', resolve, group),
                                 'keirin-result-live-refs/heads/main' + suffix)

    def test_secret_job_only_admits_reviewed_main_for_independently_gated_sources(self):
        expression = self.job().split('    if: >-\n',1)[1].split('    runs-on:',1)[0]
        expression = ' '.join(expression.split()).replace('&&',' and ').replace('||',' or ').replace('!cancelled()', 'not cancelled()')
        for changes, wanted in [({},True),({'source':'false'},True),({'store':'false'},True),
                ({'event':'pull_request'},False),({'ref':'refs/heads/feature'},False),
                ({'repo':'fork/RACE-AI'},False),({'id':'0'},False),
                ({'event':'workflow_dispatch','mode':'saved-only','source':'false','store':'false'},True),
                ({'event':'workflow_dispatch','mode':'saved-only','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'observe','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dossier-context','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'combined-study','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'combined-study','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'learned-replay','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'learned-replay','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-holdout','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-holdout','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-day','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-day','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-rescore','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-rescore','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-supplement','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-supplement','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-supplement-rescore','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-supplement-rescore','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-publish','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-publish','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-tactics-audit','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-tactics-audit','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-tactics-back-audit','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-tactics-back-audit','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-exact-settle','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-exact-settle','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'codex-primary-settle','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'codex-primary-settle','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-primary-numerics','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-primary-numerics','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-primary-profile-confirm','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-primary-profile-confirm','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'codex-primary-profile-settle','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'codex-primary-profile-settle','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-order-profile-diagnose','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-order-profile-diagnose','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-order-profile-settle','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-order-profile-settle','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-back-residual','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-prior-back-head-replay','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-prior-back-head-replay','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-back-residual','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-opponent-residual','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-opponent-residual','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'test'},False),
                ({'event':'push'},False),({'cancelled':True},False),
                ({'prefix':'external-source'},False),
                ({'event':'workflow_dispatch','mode':'observe'},True),
                ({'event':'workflow_dispatch','mode':'dossier-context'},True),
                ({'event':'workflow_dispatch','mode':'combined-study'},True),
                ({'event':'workflow_dispatch','mode':'learned-replay'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-day'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-rescore'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-supplement'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-supplement-rescore'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-blind-publish'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-note-publish'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-note-publish','tests':'failure'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-note-publish','ref':'refs/heads/feature'},False),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-tactics-audit'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-tactics-back-audit'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-exact-settle'},True),
                ({'event':'workflow_dispatch','mode':'codex-primary-settle'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-primary-numerics'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-primary-profile-confirm'},True),
                ({'event':'workflow_dispatch','mode':'codex-primary-profile-settle'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-order-profile-diagnose'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-order-profile-settle'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-back-residual'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-prior-back-head-replay'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-opponent-residual'},True),
                ({'event':'workflow_dispatch','mode':'dt-r1-official-holdout'},True)]:
            v=dict(event='schedule',ref='refs/heads/main',repo='haji84/RACE-AI',id='1416489937',
                   source='true',store='true',mode='observe',tests='success',cancelled=False,prefix='');v.update(changes)
            context=dict(github=NS(event_name=v['event'],ref=v['ref'],repository=v['repo'],repository_id=v['id']),
                inputs=NS(mode=v['mode']),needs=NS(tests=NS(result=v['tests'])),
                vars=NS(RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED=v['store'],
                        RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED=v['source'],RACE_AI_AB_SOURCE_S3_PREFIX=v['prefix']),
                always=lambda:True,cancelled=lambda:v['cancelled'])
            with self.subTest(changes=changes):
                self.assertEqual(bool(eval(expression,{'__builtins__':{}},context)),wanted)

    def test_note_publication_exits_before_live_results(self):
        self.assertIn('dt-r1-note-score, dt-r1-note-publish,', self.text())
        branch = self.job().split('if [[ "$RESULT_MODE" = dt-r1-note-readback', 1)[1].split('exit 0', 1)[0]
        self.assertIn('"$RESULT_MODE" = dt-r1-note-publish', branch)
        self.assertIn('note_args+=(--publish-public)', branch)
        self.assertIn('python -m scripts.keirin_dt_r1_note_settle', branch)

    def test_codex_start_notice_is_limited_to_successful_first_dt_retention(self):
        job = self.job()
        step = job.split('Notify the archived DT-R1 batch', 1)[1].split('      - name:', 1)[0]
        for token in ("github.ref_protected", "github.actor == 'github-actions[bot]'",
                      "github.run_attempt == '1'", "inputs.mode == 'dt-r1-retain'",
                      'steps.observer-receipt.outputs.artifact-id', 'event_type=keirin-dt-r1-retained'):
            self.assertIn(token, step)
        self.assertNotIn("inputs.mode == 'codex-retain'", step)

    def test_public_result_completion_can_only_run_the_enrolled_snapshot_replay(self):
        text = self.text()
        self.assertIn("workflow_run:\n    workflows: ['KEIRIN public Site result updates']", text)
        self.assertIn("github.event_name != 'schedule' && github.event_name != 'workflow_run'", text)
        self.assertNotIn("github.event_name == 'workflow_run'", text.split('  publish-rider-dossiers:', 1)[1])
        job = self.job()
        gate = job.split('    if: >-\n', 1)[1].split('    runs-on:', 1)[0]
        gate = ' '.join(gate.split()).replace('&&', ' and ').replace('||', ' or ').replace('!cancelled()', 'not cancelled()')
        repo = NS(full_name='haji84/RACE-AI', id=1416489937)
        defaults = dict(path='.github/workflows/keirin-public-site-results.yml', conclusion='success',
                        display_title='KEIRIN public Site result updates',
                        head_branch='main', head_repository=repo, event='schedule', actor=NS(id=41898282))
        for changes, expected in (({}, True), ({'head_repository': NS(id=0, full_name='fork/RACE-AI')}, False),
                                  ({'head_branch': 'other'}, False), ({'conclusion': 'failure'}, False),
                                  ({'display_title': 'KEIRIN public racecards 2026-12-03-abc'}, False),
                                  ({'event': 'pull_request'}, False),
                                  ({'event': 'repository_dispatch', 'actor': NS(id=123)}, False)):
            source = NS(**(defaults | changes))
            github = NS(event_name='workflow_run', ref='refs/heads/main', ref_protected=True,
                        repository=repo.full_name, repository_id=str(repo.id), event=NS(workflow_run=source))
            ctx = dict(github=github, vars=NS(RACE_AI_AB_SOURCE_S3_PREFIX=''),
                       always=lambda: True, cancelled=lambda: False)
            self.assertEqual(bool(eval(gate, {'__builtins__': {}}, ctx)), expected)
        branch = job.split('if [[ "$RESULT_MODE" = dt-r1-note-score-auto ]]; then', 1)[1].split('exit 0', 1)[0]
        self.assertIn('env -u RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED', branch)
        self.assertIn('scripts.keirin_dt_r1_note_auto_score', branch)
        self.assertNotIn('scripts.keirin_result_watch', branch)

    def test_primary_codex_settlement_is_a_separate_saved_only_route(self):
        self.assertIn('codex-settle, codex-primary-settle, codex-primary-profile-settle]', self.text())
        branch = self.job().split('if [[ "$RESULT_MODE" = dt-r1-settle', 1)[1].split(
            '          if [[ "$RESULT_MODE" == dt-r1-official-holdout', 1)[0]
        self.assertIn('codex-primary-settle', branch.splitlines()[0])
        strict = branch.split('if [ "$RESULT_MODE" = codex-settle ]; then', 1)[1].split(
            'elif [ "$RESULT_MODE" = codex-primary-settle ]; then', 1)[0]
        self.assertIn('day_arg+=(--compare-codex)', strict)
        self.assertNotIn('--compare-codex-primary-only', strict)
        primary = branch.split('elif [ "$RESULT_MODE" = codex-primary-settle ]; then', 1)[1].split('elif [', 1)[0]
        self.assertIn('[[ -n "$DOSSIER_DAY" && "$DT_R1_COMPARE_PERSONAL" != true ]]', primary)
        self.assertIn('day_arg+=(--compare-codex-primary-only)', primary)
        self.assertIn('python -m scripts.keirin_dt_r1_future_settle', branch)
        self.assertIn(' | tee "$root/safe/summary.json" "$GITHUB_STEP_SUMMARY"', branch)
        self.assertIn('            exit 0', branch)

    def test_primary_codex_avx2_replay_is_an_explicit_archive_pinned_dispatch(self):
        block = self.job()
        self.assertIn('dt_r1_codex_primary_avx2_archive:\n', self.text())
        python_step = ' '.join(block.split('python-version: >-', 1)[1].split('- name:', 1)[0].split())
        pin = python_step.split("&& '3.12.16'", 1)[0]
        self.assertIn("(inputs.mode == 'codex-primary-settle' && inputs.dt_r1_codex_primary_avx2_archive != '')",
                      pin)
        self.assertIn("DT_R1_CODEX_PRIMARY_AVX2_ARCHIVE: ${{ inputs.dt_r1_codex_primary_avx2_archive }}", block)
        self.assertIn('[[ -z "$DT_R1_CODEX_PRIMARY_AVX2_ARCHIVE" || "$RESULT_MODE" = codex-primary-settle ]]',
                      block)
        route = block.split('elif [ "$RESULT_MODE" = codex-primary-settle ]; then', 1)[1].split('elif [', 1)[0]
        self.assertIn('[[ "$DT_R1_CODEX_PRIMARY_AVX2_ARCHIVE" =~ ^[0-9a-f]{40}$ ]]', route)
        self.assertIn('day_arg+=(--codex-primary-avx2-archive "$DT_R1_CODEX_PRIMARY_AVX2_ARCHIVE")', route)
        expression = block.split('    timeout-minutes: ', 1)[1].splitlines()[0]
        expression = expression[4:-3].replace('&&', ' and ').replace('||', ' or ')
        for event, mode, archive, expected in [
            ('workflow_dispatch', 'codex-primary-settle', 'a' * 40, 22),
            ('workflow_dispatch', 'codex-primary-settle', '', 15),
            ('schedule', 'codex-primary-settle', 'a' * 40, 15),
        ]:
            context = dict(github=NS(event_name=event),
                           inputs=NS(mode=mode, dt_r1_codex_primary_avx2_archive=archive))
            self.assertEqual(eval(expression, {'__builtins__': {}}, context), expected)

    def test_prospective_half_lap_avx2_is_an_opt_in_pinned_protected_replay(self):
        input_name = 'dt_r1_order_half_lap_avx2_archive'
        env_name = 'DT_R1_ORDER_HALF_LAP_AVX2_ARCHIVE'
        mode = 'dt-r1-order-half-lap-prospective-settle'
        definition = self.text().split(f'      {input_name}:\n', 1)[1]
        self.assertIn('type: string', definition.split('      dt_r1_', 1)[0])
        self.assertIn('required: false', definition.split('      dt_r1_', 1)[0])
        block = self.job()
        interpreter = ' '.join(block.split('python-version: >-', 1)[1].split('- name:', 1)[0].split())
        self.assertNotIn(input_name, interpreter)
        self.assertIn(f'{env_name}: ${{{{ inputs.{input_name} }}}}', block)
        early = block.split('      - name: Observe admitted results', 1)[1].split('          root=', 1)[0]
        self.assertIn(f'if [[ -n "${env_name}" ]]; then', early)
        self.assertIn(f'[[ "$RESULT_MODE" = {mode} && "${env_name}" =~ ^[0-9a-f]{{40}}$ ]] || exit 2', early)
        order_routes = block.split('if [[ "$RESULT_MODE" = dt-r1-order-settle', 1)[1]
        route = order_routes.split(f'elif [ "$RESULT_MODE" = {mode} ]; then', 1)[1].split('elif [', 1)[0]
        self.assertIn('day_arg+=(--settle-prospective-order-half-lap)', route)
        self.assertIn(f'if [[ -n "${env_name}" ]]; then', route)
        self.assertIn('env -u RACE_AI_KEIRIN_PRIVATE_RSA_PEM -u GITHUB_TOKEN -u GH_TOKEN', route)
        self.assertIn("-u NPY_DISABLE_CPU_FEATURES", route)
        self.assertIn("_profiles().get('numpy_without_avx512'", route)
        self.assertIn('[[ -z "$order_avx2_mask" || "$order_avx2_mask" =~ ^AVX512[A-Z0-9_]*(,AVX512[A-Z0-9_]*)*$ ]] || exit 2',
                      route)
        self.assertIn('export NPY_DISABLE_CPU_FEATURES="$order_avx2_mask"', route)
        self.assertIn('export OPENBLAS_CORETYPE=HASWELL OMP_NUM_THREADS=4 OPENBLAS_NUM_THREADS=4', route)
        self.assertIn('export OPENBLAS_DEFAULT_NUM_THREADS=4', route)
        self.assertIn(f'day_arg+=(--order-half-lap-avx2-archive "${env_name}")', route)
        self.assertLess(block.index('python -m pip install', block.index('if [[ "$RESULT_MODE" = dt-r1-settle')),
                        block.index('order_avx2_mask='))
        self.assertEqual(block.count('export NPY_DISABLE_CPU_FEATURES="$order_avx2_mask"'), 1)

    def test_history_avx2_replay_pins_the_strict_exact_settlement(self):
        block = self.job()
        self.assertIn('dt_r1_history_avx2_archive:\n', self.text())
        python_step = ' '.join(block.split('python-version: >-', 1)[1].split('- name:', 1)[0].split())
        self.assertIn("(inputs.mode == 'dt-r1-exact-settle' && inputs.dt_r1_history_avx2_archive != '')",
                      python_step.split("&& '3.12.16'", 1)[0])
        self.assertIn('DT_R1_HISTORY_AVX2_ARCHIVE: ${{ inputs.dt_r1_history_avx2_archive }}', block)
        self.assertIn('[[ -z "$DT_R1_HISTORY_AVX2_ARCHIVE" || "$RESULT_MODE" = dt-r1-exact-settle ]]', block)
        route = block.split('elif [ "$RESULT_MODE" = dt-r1-exact-settle ]; then', 1)[1].split('            fi', 1)[0]
        self.assertIn('[[ "$DT_R1_HISTORY_AVX2_ARCHIVE" =~ ^[0-9a-f]{40}$ &&', route)
        self.assertIn('-z "$DT_R1_PROBABILITY_ARCHIVE" && "$DT_R1_PROBABILITY_PRIMARY_ONLY" != true', route)
        self.assertIn('"$DT_R1_PROBABILITY_ARCHIVE" = "$DT_R1_HISTORY_AVX2_ARCHIVE" && "$DT_R1_PROBABILITY_PRIMARY_ONLY" == true', route)
        self.assertIn(']] || exit 2', route)
        self.assertIn('day_arg+=(--history-avx2-archive "$DT_R1_HISTORY_AVX2_ARCHIVE")', route)

    def test_primary_numerics_route_uses_only_fixed_day_and_saved_readback(self):
        python_step = self.job().split('python-version: >-', 1)[1].split('- name:', 1)[0]
        python_version = ' '.join(python_step.split())
        pin = python_version.split("&& '3.12.16'", 1)[0]
        for mode in ('dt-r1-primary-numerics', 'dt-r1-primary-profile-confirm', 'codex-primary-profile-settle',
                     'dt-r1-order-profile-diagnose', 'dt-r1-order-profile-settle'):
            self.assertIn(f"inputs.mode == '{mode}'", pin)
        self.assertIn("&& '3.12' || '3.11'", python_version)
        block = self.job().split('if [[ "$RESULT_MODE" = dt-r1-settle', 1)[1].split(
            '          if [[ "$RESULT_MODE" == dt-r1-official-holdout', 1)[0]
        self.assertIn('dt-r1-primary-numerics', block.splitlines()[0])
        mode = block.split('elif [ "$RESULT_MODE" = dt-r1-primary-numerics ]; then', 1)[1].split('elif [', 1)[0]
        self.assertIn('[[ "$DOSSIER_DAY" = 2026-11-30 && "$DT_R1_COMPARE_PERSONAL" != true ]]', mode)
        self.assertIn('day_arg+=(--diagnose-primary-numerics)', mode)
        self.assertNotIn('--recover-exact-numerics', mode)
        confirmation = block.split('elif [ "$RESULT_MODE" = dt-r1-primary-profile-confirm ]; then', 1)[1].split(
            'elif [', 1)[0]
        self.assertIn('[[ "$DOSSIER_DAY" = 2026-11-30 && "$DT_R1_COMPARE_PERSONAL" != true ]]', confirmation)
        self.assertIn('day_arg+=(--diagnose-primary-numerics --confirm-primary-profile)', confirmation)
        fixed_pair = block.split('elif [ "$RESULT_MODE" = codex-primary-profile-settle ]; then', 1)[1].split(
            'elif [', 1)[0]
        self.assertIn('[[ "$DOSSIER_DAY" = 2026-11-30 && "$DT_R1_COMPARE_PERSONAL" != true ]]', fixed_pair)
        self.assertIn('day_arg+=(--diagnose-primary-numerics --confirm-primary-profile --settle-codex-primary-profile)', fixed_pair)
        self.assertNotIn('--settle-codex-primary-profile', confirmation)
        order_profile = block.split('elif [ "$RESULT_MODE" = dt-r1-order-profile-diagnose ]; then', 1)[1].split(
            'elif [', 1)[0]
        self.assertIn('[[ "$DOSSIER_DAY" = 2026-11-30 && "$producer_run" = 46303930955 ]]', order_profile)
        self.assertIn('day_arg+=(--diagnose-order-profile)', order_profile)
        order_settle = block.split('elif [ "$RESULT_MODE" = dt-r1-order-profile-settle ]; then', 1)[1].split(
            '\n              fi', 1)[0]
        self.assertIn('[[ "$DOSSIER_DAY" = 2026-11-30 && "$producer_run" = 46303930955 ]]', order_settle)
        self.assertIn('day_arg+=(--settle-order-profile)', order_settle)
        self.assertNotIn('--settle-order-profile', order_profile)
        self.assertIn('python -m scripts.keirin_dt_r1_future_settle', block)
        self.assertIn('            exit 0', block)

    def test_continuation_does_not_turn_on_the_legacy_source_variable(self):
        block = self.job()
        self.assertIn("RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED: 'true'", block)
        self.assertIn('RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED: ${{ vars.RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED }}', block)
        self.assertNotIn("RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED: 'true'", block)
        self.assertIn('tests.test_keirin_official_source_continuation', self.text())
        self.assertIn('tests.test_keirin_official_nationwide_continuation', self.text())

    def test_only_safe_receipt_uploaded_and_plaintext_cleaned(self):
        job=self.job()
        paths=re.findall(r'^\s+path: (.+)$',job,flags=re.M)
        safe = '${{ runner.temp }}/keirin-result-live-${{ github.run_id }}/safe/'
        self.assertEqual(paths, [safe + 'summary.json', safe + 'dt-r1-fixed-one-probability.sealed.json',
                                 safe + 'dt-r1-blind-day.sealed.json',
                                 safe + 'combined-study-*.sealed.json',
                                 safe + 'official-learned-replay-forecasts.sealed.json',
                                 safe + 'dt-future-cipher/', safe + 'codex-future-cipher/',
                                 safe + 'dt-r1-order-future-cipher/'])
        self.assertIn('if: always()',job)
        self.assertIn('rm -rf -- "$root"',job)
        self.assertNotIn('RACE_AI_STATE_KEY',job)
        self.assertNotIn('contents: write',self.text().split('  observe-results:',1)[0])

    def test_legacy_result_job_cannot_be_a_second_provider_poller(self):
        text=(ROOT/'.github/workflows/keirin-nationwide-ab-auto.yml').read_text()
        block=text.split('  github-only-research-results:\n',1)[1].split('  form-canary-window:',1)[0]
        self.assertIn('false &&',block.split('    runs-on:',1)[0])
        self.assertIn('keirin-result-live.yml',block)

    def test_public_reconciliation_wakes_only_from_a_new_official_publication(self):
        block = self.job()
        signal = block.split('      - name: Request public reconciliation after newly published official results\n', 1)[1]
        signal = signal.split('      - name: ', 1)[0]
        self.assertIn('steps.result-task.outputs.public_results_updated', signal)
        self.assertIn('steps.observer-receipt.outputs.artifact-id', signal)
        self.assertIn("github.ref_protected && github.ref == 'refs/heads/main' && github.run_attempt == '1'", signal)
        self.assertIn("github.event_name == 'schedule'", signal)
        self.assertIn("inputs.mode == 'observe'", signal)
        self.assertNotIn('workflow_run', signal)
        self.assertIn('keirin-official-sp-settled', signal)
        self.assertIn('(.published_races | type == "number" and . > 0)', block)
        self.assertIn("github.event.workflow_run.display_title == 'KEIRIN public Site result updates'", block)

    @unittest.skipUnless(shutil.which('jq'), 'jq is required to execute the notice producer')
    def test_pace_notice_reuses_publication_step_only_in_early_jst_window(self):
        signal = self.job().split('      - name: Request public reconciliation after newly published official results\n', 1)[1]
        script = textwrap.dedent(signal.split('      - name: ', 1)[0].split('        run: |\n', 1)[1])
        shell = textwrap.dedent('''\
            date() {
              case "$*" in
                +%s) printf '%s\\n' "$TEST_EPOCH" ;;
                "-d @$TEST_EPOCH +%H%M") [[ "$TZ" = Asia/Tokyo ]] && printf '%s\\n' "$TEST_JST" ;;
                "-d @$TEST_PREVIOUS_EPOCH +%F") [[ "$TZ" = Asia/Tokyo ]] && printf '%s\\n' 2026-11-30 ;;
                *) return 2 ;;
              esac
            }
            gh() {
              printf '%s\\n' "$*"
              if [[ "${*: -2}" = '--input -' ]]; then cat; else return "$TEST_SETTLED_STATUS"; fi
            }
        ''')
        for clock, eligible, settled_status in (('0018', False, 0), ('0019', True, 0), ('0759', True, 0),
                                                ('0800', False, 0), ('1600', False, 0), ('0019', True, 23),
                                                ('0800', False, 23)):
            with self.subTest(clock=clock, settled_status=settled_status):
                epoch = int(datetime.fromisoformat(f'2026-12-01T{clock[:2]}:{clock[2:]}:00+09:00').timestamp())
                result = subprocess.run(['bash', '-e', '-c', shell + script], capture_output=True, text=True,
                                        env=dict(os.environ, TEST_JST=clock, TEST_EPOCH=str(epoch),
                                                 TEST_SETTLED_STATUS=str(settled_status),
                                                 TEST_PREVIOUS_EPOCH=str(epoch - 86400), GITHUB_RUN_ID='47537075537',
                                                 GITHUB_RUN_ATTEMPT='1', GITHUB_SHA='a' * 40), check=False)
                self.assertEqual(result.returncode, settled_status, result.stderr)
                lines = result.stdout.splitlines()
                self.assertEqual(len(lines), 3 if eligible else 1)
                self.assertTrue(lines[0].endswith('-f event_type=keirin-official-sp-settled'))
                if eligible:
                    self.assertTrue(lines[1].endswith('repos/haji84/RACE-AI/dispatches --input -'))
                    self.assertEqual(json.loads(lines[2]), {
                        'event_type': 'keirin-gorical-pace-late-results-ready',
                        'client_payload': {'run_id': 47537075537, 'run_attempt': 1,
                                           'head_sha': 'a' * 40, 'day': '2026-11-30'},
                    })

    def test_dossier_update_reuses_scheduled_result_run_or_source_free_dispatch(self):
        text = self.text()
        job = text.split('  publish-rider-dossiers:\n', 1)[1].split('  measured-results:\n', 1)[0]
        options = text.split('options: [', 1)[1].split(']', 1)[0].split(', ')
        self.assertIn('rider-dossiers', options)
        self.assertIn('dossier-context', options)
        self.assertIn('needs: [tests, observe-results]', job)
        self.assertIn('scripts.keirin_daily_rider_update', job)
        self.assertIn(
            '    concurrency:\n'
            '      group: keirin-public-rider-history\n'
            '      cancel-in-progress: false\n'
            '      queue: max\n',
            job,
        )
        self.assertIn("repository_dispatch:\n    types: [keirin-official-sp-settled, keirin-public-forecast-ready]", text)
        self.assertIn("github.event.action == 'keirin-official-sp-settled'", job)
        self.assertIn("github.actor == 'github-actions[bot]'", job)
        self.assertIn("github.event_name != 'repository_dispatch'", text.split('  tests:', 1)[1].split('  observe-results:', 1)[0])
        self.assertIn("(github.event_name == 'repository_dispatch' && '-rider-dossiers')", text)
        self.assertNotIn("github.event_name == 'repository_dispatch'", self.job())
        self.assertNotIn('scripts.keirin_result_watch', job)
        self.assertNotIn('RACE_AI_STATE_KEY', job)
        observer = self.job()
        manual = observer.split('if [ "$RESULT_MODE" = dossier-context ]; then',1)[1].split('          fi',1)[0]
        self.assertIn('scripts.keirin_publish_rider_context', manual)
        self.assertIn('exit 0', manual)
        self.assertNotIn('scripts.keirin_result_watch', manual)
        expression = job.split('    if: >-\n', 1)[1].split('    runs-on:', 1)[0]
        expression = ' '.join(expression.split()).replace('&&', ' and ').replace('||', ' or ').replace('!cancelled()', 'not cancelled()')
        for event, ref, mode, tests, expected in [
            ('schedule', 'refs/heads/main', '', 'skipped', True),
            ('pull_request', 'refs/heads/main', '', 'success', False),
            ('workflow_dispatch', 'refs/heads/main', 'rider-dossiers', 'success', True),
            ('workflow_dispatch', 'refs/heads/other', 'rider-dossiers', 'success', False),
            ('workflow_dispatch', 'refs/heads/main', 'rider-dossiers', 'failure', False),
            ('workflow_dispatch', 'refs/heads/main', 'saved-only', 'success', False),
        ]:
            with self.subTest(event=event, ref=ref, mode=mode, tests=tests):
                context = dict(github=NS(event_name=event, ref=ref, repository='haji84/RACE-AI',
                                         repository_id='1416489937'), inputs=NS(mode=mode),
                               needs=NS(tests=NS(result=tests)),
                               vars=NS(RACE_AI_AB_SOURCE_S3_PREFIX=''),
                               always=lambda: True, cancelled=lambda: False)
                self.assertEqual(bool(eval(expression, {'__builtins__': {}}, context)), expected)

    def test_measurement_is_a_separate_readback_on_existing_schedule(self):
        job = self.text().split('  measured-results:\n', 1)[1].split('  shortlist-confidence:\n', 1)[0]
        self.assertIn('needs: [tests, observe-results]', job)
        self.assertIn('github.ref == \'refs/heads/main\'', job)
        self.assertIn('inputs.mode == \'measure-results\'', job)
        self.assertIn('scripts.keirin_official_measured_outcomes', job)
        self.assertNotIn('scripts.keirin_result_watch', job)
        self.assertNotIn('RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED', job)
        self.assertNotIn('RACE_AI_STATE_KEY', job)
        self.assertNotIn('inputs.mode == \'measure-confidence\'', job)

    def test_shortlist_confidence_runs_independently_on_trusted_archive_updates(self):
        job = self.text().split('  shortlist-confidence:\n', 1)[1]
        guard = job.split('    if: >-\n', 1)[1].split('    runs-on:', 1)[0]
        guard = ' '.join(guard.split()).replace('&&', ' and ').replace('||', ' or ')
        guard = guard.replace('!cancelled()', 'not cancelled()')
        self.assertIn('needs: [tests]', job)
        self.assertIn('scripts.keirin_publish_shortlist_confidence', job)
        self.assertIn('scope=(--skip-current)', job)
        self.assertIn('scope+=(--evidence-only)', job)
        self.assertIn('"$CONFIDENCE_MODE" = measure-confidence-evidence', job)
        self.assertIn("'numpy==2.3.5'", job)
        self.assertNotIn('scripts.keirin_official_measured_outcomes', job)
        defaults = dict(event='repository_dispatch', notice='keirin-official-sp-settled',
                        actor='github-actions[bot]', actor_id='41898282', protected=True, attempt='1',
                        repo='haji84/RACE-AI', repo_id='1416489937', ref='refs/heads/main',
                        mode='', tests='skipped', cancelled=False)
        for change, expected in (
            ({}, True), ({'notice': 'keirin-public-forecast-ready'}, True),
            ({'notice': 'keirin-official-sp-source-ready'}, False),
            ({'event': 'schedule'}, True),
            ({'event': 'workflow_dispatch', 'mode': 'measure-confidence', 'tests': 'success'}, True),
            ({'event': 'workflow_dispatch', 'mode': 'measure-confidence', 'tests': 'failure'}, False),
            ({'event': 'workflow_dispatch', 'mode': 'measure-confidence-evidence', 'tests': 'success'}, True),
            ({'event': 'workflow_dispatch', 'mode': 'measure-confidence-evidence', 'tests': 'failure'}, False),
            ({'notice': 'unrelated'}, False), ({'actor': 'contributor'}, False), ({'actor_id': '1'}, False),
            ({'attempt': '2'}, False), ({'protected': False}, False),
            ({'repo': 'fork/RACE-AI'}, False), ({'repo_id': '1'}, False),
            ({'ref': 'refs/heads/unreviewed'}, False), ({'event': 'pull_request'}, False),
            ({'cancelled': True}, False),
        ):
            with self.subTest(change=change):
                v = defaults | change
                github = NS(repository=v['repo'], repository_id=v['repo_id'], ref=v['ref'],
                            ref_protected=v['protected'], run_attempt=v['attempt'], actor=v['actor'],
                            actor_id=v['actor_id'],
                            event_name=v['event'], event=NS(action=v['notice']))
                context = dict(github=github, inputs=NS(mode=v['mode']),
                               needs=NS(tests=NS(result=v['tests'])),
                               always=lambda: True, cancelled=lambda: v['cancelled'])
                self.assertEqual(bool(eval(guard, {'__builtins__': {}}, context)), expected)

    def test_combined_study_exits_before_the_live_poll(self):
        job = self.job()
        branch = job.split('if [ "$RESULT_MODE" = combined-study ]; then', 1)[1].split('          fi', 1)[0]
        self.assertIn('scripts.keirin_official_measured_outcomes', branch)
        self.assertIn('--combined-holdout-from', branch)
        self.assertNotIn('--publish', branch)
        self.assertIn('exit 0', branch)
        self.assertLess(job.index(branch), job.index('scripts.keirin_result_watch'))

    def test_learned_study_exits_before_the_live_poll(self):
        job = self.job()
        start = job.index('if [ "$RESULT_MODE" = learned-replay ]; then')
        poll = job.index('scripts.keirin_result_watch')
        self.assertLess(start, poll)
        branch = job[start:poll]
        self.assertIn('scripts.keirin_official_measured_outcomes', branch)
        self.assertIn('--official-learned-replay', branch)
        self.assertIn('env -u RACE_AI_KEIRIN_PRIVATE_RSA_PEM -u GITHUB_TOKEN', branch)
        self.assertNotIn('--publish', branch)
        self.assertIn('exit 0', branch)


if __name__=='__main__':unittest.main()
