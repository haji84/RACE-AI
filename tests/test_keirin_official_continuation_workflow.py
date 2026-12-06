"""Real workflow boundaries for the authenticated official-SP continuation."""
from types import SimpleNamespace as NS
import re
import subprocess
import textwrap
import unittest

from tests.test_keirin_official_workflow import jobs


class ContinuationWorkflowTests(unittest.TestCase):
    def allowed(self, name, **changes):
        _, blocks = jobs()
        block = blocks[name]
        if '    if: >-\n' in block:
            expr = block.split('    if: >-\n', 1)[1].split('    runs-on:', 1)[0]
        else:
            expr = re.search(r'^    if: (.+)$',block,re.M).group(1)
        expr = ' '.join(expr.split()).replace('&&',' and ').replace('||',' or ')
        expr = expr.replace('!cancelled()', 'not cancelled()')
        for old,new in (('source-free-tests','tests'),('official-sp-capture','capture'),
                        ('official-sp-independent-readback','readback'),('form-canary-window','window')):
            expr = expr.replace('needs.'+old, 'needs.'+new)
        v = dict(repo='haji84/RACE-AI', repo_id='1416489937', ref='refs/heads/main',
                 event='workflow_dispatch', mode='official-continue', tests='success',
                 capture='success', archived='true', line_cards_archived='false',
                 readback='success', window='success', canary_settle='true', prefix='', cancelled=False,
                 sha='a'*40, capture_head='a'*40, capture_day='2026-12-01')
        v.update(changes)
        context = dict(github=NS(repository=v['repo'],repository_id=v['repo_id'],
                                ref=v['ref'],event_name=v['event'],sha=v['sha']),
                       inputs=NS(mode=v['mode'], official_capture_head=v['capture_head'],
                                 official_capture_day=v['capture_day']),always=lambda:True,
                       cancelled=lambda:v['cancelled'],false=False,
                       vars=NS(RACE_AI_AB_SOURCE_S3_PREFIX=v['prefix']),
                       needs=NS(tests=NS(result=v['tests']),
                                capture=NS(result=v['capture'],outputs=NS(archived=v['archived'],
                                    line_cards_archived=v['line_cards_archived'])),
                                readback=NS(result=v['readback']),
                                window=NS(result=v['window'],outputs=NS(settle=v['canary_settle']))))
        return bool(eval(expr, {'__builtins__':{}}, context))

    def test_source_capture_never_starts_from_a_push_fork_or_failed_manual_gate(self):
        self.assertTrue(self.allowed('official-sp-capture'))
        self.assertTrue(self.allowed('official-sp-capture',event='schedule',tests='skipped'))
        for changes in ({'event':'push'},{'event':'pull_request'},{'tests':'failure'},
                        {'mode':'test'},{'mode':'form-canary-reconcile'},
                        {'repo':'fork/RACE-AI'},{'repo_id':'0'},
                        {'ref':'refs/heads/feature'},{'prefix':'external'},{'cancelled':True}):
            with self.subTest(changes=changes):
                self.assertFalse(self.allowed('official-sp-capture',**changes))

    def test_capture_only_runs_existing_preflight_capture_readback_and_publish(self):
        text, _ = jobs()
        options = re.search(r'^        options: \[([^\n]+)\]',text,re.M).group(1).split(', ')
        self.assertIn('official-capture-only',options)
        mode = 'official-capture-only'
        for job in ('source-free-tests','official-sp-capture',
                    'official-sp-independent-readback','official-sp-publish'):
            with self.subTest(job=job):
                self.assertTrue(self.allowed(job,mode=mode))
        for changes in ({'tests':'failure'},{'tests':'skipped'},{'cancelled':True},
                        {'repo':'fork/RACE-AI'},{'repo_id':'0'},{'ref':'refs/heads/feature'},
                        {'prefix':'external'},{'capture_head':'b'*40},{'capture_day':''}):
            with self.subTest(changes=changes):
                self.assertFalse(self.allowed('official-sp-capture',mode=mode,**changes))
        _, blocks = jobs()
        self.assertIn('capture_day_args+=(--day "$OFFICIAL_CAPTURE_DAY")', blocks['official-sp-capture'])
        self.assertFalse(self.allowed('official-sp-independent-readback',mode=mode,capture='failure'))
        self.assertFalse(self.allowed('official-sp-publish',mode=mode,readback='failure'))
        self.assertTrue(self.allowed('official-sp-publish',mode=mode,archived='false',readback='skipped'))

    def test_capture_only_starts_no_result_acquisition_job_in_this_workflow(self):
        _, blocks = jobs()
        commands = ('python -m scripts.keirin_secondary_result_poll',
                    'python -m scripts.keirin_official_day_pipeline settle-days',
                    'python -m scripts.keirin_official_form_canary settle',
                    'python -m scripts.keirin_official_nationwide_continuation settle')
        result_jobs = {name for name,block in blocks.items() if any(command in block for command in commands)}
        self.assertEqual(result_jobs,{'real-secondary-result-20261118-smoke','github-only-research-results',
                                      'form-canary-settle','official-sp-settle'})
        mode = 'official-capture-only'
        self.assertFalse(self.allowed('form-canary-window',mode=mode))
        for name in sorted(result_jobs):
            with self.subTest(job=name):
                self.assertFalse(self.allowed(name,mode=mode,window='skipped'))

    def test_confidence_wake_is_emitted_after_verified_public_forecast_update(self):
        _, blocks = jobs()
        job = blocks['official-sp-publish']
        name = 'Notify confidence measurement of newly published forecasts'
        publish = job.split('id: public-forecasts', 1)[1].split(name, 1)[0]
        self.assertIn('keirin_official_nationwide_continuation publish', publish)
        self.assertIn('.public_forecasts.state == "PUBLIC_FORECASTS_UPDATED"', publish)
        notify = job.split(name, 1)[1].split('      - uses:', 1)[0]
        self.assertIn("steps.public-forecasts.outputs.updated == 'true'", notify)
        self.assertIn("github.ref_protected && github.run_attempt == '1'", notify)
        self.assertIn('-f event_type=keirin-public-forecast-ready', notify)
        self.assertNotIn('keirin-official-sp-source-ready', notify)

    def test_hosted_fallback_revalidates_its_claim_before_opening_any_provider_lease(self):
        workflow, blocks = jobs()
        self.assertIn('official_capture_recovery_claim:', workflow)
        capture = blocks['official-sp-capture']
        self.assertIn('OFFICIAL_CAPTURE_RECOVERY_CLAIM:', capture)
        self.assertIn("format('keirin-nationwide-ab-recovery-{0}', github.ref)", workflow)
        self.assertIn("format('keirin-nationwide-ab-{0}', github.ref)", workflow)
        self.assertIn('group: keirin-official-sp-capture-', capture)
        self.assertIn('queue: max', capture)
        self.assertLess(capture.index('--verify-claim'), capture.index('keirin_official_nationwide_continuation capture'))
        self.assertIn('if [[ -n "$OFFICIAL_CAPTURE_RECOVERY_CLAIM" ]]; then', capture)
        self.assertLess(capture.index('set -euo pipefail'), capture.index('--verify-claim'))

    def test_recovery_settlement_waits_for_writers_without_requiring_their_success(self):
        self.assertTrue(self.allowed('official-sp-settle',capture='failure',readback='failure'))
        self.assertTrue(self.allowed('official-sp-settle',capture='skipped',readback='skipped'))
        for changes in ({'event':'schedule'},{'event':'push'},{'tests':'failure'},
                        {'mode':'test'},{'ref':'refs/heads/feature'},{'cancelled':True}):
            with self.subTest(changes=changes):
                self.assertFalse(self.allowed('official-sp-settle',**changes))
        _, blocks = jobs()
        self.assertIn('needs: [source-free-tests, official-sp-capture, official-sp-publish]',
                      blocks['official-sp-settle'])

    def test_saved_baselines_need_a_distinct_successful_readback_before_publication(self):
        self.assertTrue(self.allowed('official-sp-independent-readback'))
        self.assertFalse(self.allowed('official-sp-independent-readback',capture='failure'))
        self.assertFalse(self.allowed('official-sp-independent-readback',archived='false'))
        self.assertTrue(self.allowed('official-sp-publish'))
        self.assertFalse(self.allowed('official-sp-publish',readback='failure'))
        self.assertFalse(self.allowed('official-sp-publish',capture='failure'))
        self.assertTrue(self.allowed('official-sp-publish',archived='false',readback='skipped'))
        self.assertFalse(self.allowed('official-sp-publish',archived='false',cancelled=True))
        for name in ('official-sp-independent-readback','official-sp-publish'):
            for changes in ({'repo':'fork/RACE-AI'},{'repo_id':'0'},{'ref':'refs/heads/feature'}):
                with self.subTest(job=name,changes=changes):
                    self.assertFalse(self.allowed(name,**changes))
        self.assertFalse(self.allowed('official-sp-publish',event='push'))

    def test_new_line_evidence_triggers_readback_without_changing_ab_publication_gate(self):
        self.assertTrue(self.allowed('official-sp-independent-readback',
                                     archived='false', line_cards_archived='true'))
        self.assertFalse(self.allowed('official-sp-independent-readback',
                                      capture='failure', archived='false', line_cards_archived='true'))
        self.assertTrue(self.allowed('official-sp-publish', archived='false',
                                     line_cards_archived='true', readback='failure'))
        self.assertFalse(self.allowed('official-sp-publish', archived='true',
                                      line_cards_archived='true', readback='failure'))

    def test_capture_and_readback_artifacts_keep_the_dynamic_origin_contract(self):
        _, blocks = jobs()
        capture, reader = blocks['official-sp-capture'], blocks['official-sp-independent-readback']
        self.assertIn('name: keirin-official-sp-receipt-${{ github.run_id }}',capture)
        self.assertIn('name: keirin-official-sp-receipt-${{ github.run_id }}',reader)
        self.assertIn('name: keirin-official-sp-readback-${{ github.run_id }}',reader)
        self.assertIn('scripts.keirin_github_only_ab_readback',reader)
        self.assertIn('/keirin-git-independent.json',reader)
        self.assertIn('contents: read',reader)
        self.assertNotIn('PRIVATE_RSA',reader)
        self.assertNotIn('contents: write',reader)
        self.assertIn('persist-credentials: false',reader)

    def test_private_jobs_upload_only_safe_receipts_and_keep_existing_keys(self):
        _, blocks = jobs()
        for name in ('official-sp-capture','official-sp-publish','official-sp-settle'):
            block=blocks[name]
            with self.subTest(job=name):
                self.assertIn('RACE_AI_KEIRIN_PRIVATE_RSA_PEM',block)
                self.assertNotIn('RACE_AI_STATE_KEY',block)
                self.assertNotIn('id-token:',block)
                self.assertNotIn('RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED:',block)
                self.assertIn('rm -rf -- "$root"',block)
                paths=re.findall(r'^\s+path: (.+)$',block,flags=re.M)
                self.assertEqual(len(paths),1)
                self.assertTrue(paths[0].endswith('/safe/summary.json'))
        self.assertNotIn('--max-races', blocks['official-sp-capture'])
        self.assertIn('--max-races 8', blocks['official-sp-settle'])

    def test_every_new_shell_step_parses_without_expanding_the_workflow_expressions(self):
        _, blocks = jobs()
        for name in ('official-sp-capture','official-sp-independent-readback',
                     'official-sp-publish','official-sp-settle'):
            block=blocks[name]
            matches=list(re.finditer(r'^        run: \|\n((?:          .*\n|\n)+)',block,re.M))
            self.assertGreater(len(matches),0)
            for i,match in enumerate(matches):
                script=textwrap.dedent(match.group(1))
                with self.subTest(job=name,step=i):
                    result=subprocess.run(['bash','-n'],input=script,text=True,capture_output=True,timeout=5)
                    self.assertEqual(result.returncode,0,result.stderr)


if __name__ == '__main__':
    unittest.main()
