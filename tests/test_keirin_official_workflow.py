"""Security and ordering contracts for the trusted official-result job."""
from pathlib import Path
from types import SimpleNamespace as NS
import fnmatch
import re
import unittest

WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/keirin-nationwide-ab-auto.yml'


def jobs(workflow=WORKFLOW):
    text = workflow.read_text(encoding='utf-8')
    parts = re.split(r'^  ([a-z][a-z0-9-]+):\n', text.split('jobs:\n', 1)[1], flags=re.M)
    return text, dict(zip(parts[1::2], parts[2::2]))


def matches_guard(block, **context):
    guard = re.search(r'^    if: >-\n((?:      [^\n]+\n)+)', block, flags=re.M).group(1)
    guard = ' '.join(guard.split()).replace('&&', ' and ').replace('||', ' or ')
    guard = guard.replace('needs.publish-public-site-results', 'collector')
    return bool(eval(guard, {'__builtins__': {}}, context))


class OfficialWorkflow(unittest.TestCase):
    def test_existing_private_key_is_only_referenced_by_trusted_result_readiness_and_saved_jobs(self):
        text, blocks = jobs()
        key = 'secrets.RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
        self.assertEqual({name for name, block in blocks.items() if key in block},
                         {'github-only-research-results', 'source-free-readiness', 'saved-only-replay',
                          'form-canary-settle', 'official-sp-capture', 'official-sp-publish',
                          'official-sp-settle'})
        for name in ('official-sp-capture','official-sp-publish','official-sp-settle'):
            for guard in ("github.repository == 'haji84/RACE-AI'",
                          "github.repository_id == '1416489937'",
                          "github.ref == 'refs/heads/main'"):
                self.assertIn(guard, blocks[name].split('    runs-on:',1)[0])
        result = blocks['github-only-research-results']
        self.assertIn(key, result)
        for guard in ("github.repository == 'haji84/RACE-AI'", "github.ref == 'refs/heads/main'",
                      "vars.RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED == 'true'",
                      "vars.RACE_AI_AB_SOURCE_S3_PREFIX == ''"):
            self.assertIn(guard, result)
        self.assertIn('actions: read', result)
        self.assertIn('GITHUB_TOKEN: ${{ github.token }}', result)

    def test_readiness_secret_is_admitted_only_after_tests_on_trusted_main_push_or_readiness_dispatch(self):
        _, blocks = jobs()
        self.assertIn('source-free-readiness', blocks)
        block = blocks['source-free-readiness']
        expression = block.split('    if: >-\n', 1)[1].split('    runs-on:', 1)[0]
        expression = ' '.join(expression.split()).replace('needs.source-free-tests', 'needs.tests')
        expression = expression.replace('&&', ' and ').replace('||', ' or ')
        for changes, expected in (
            ({}, True),
            ({'event': 'workflow_dispatch', 'mode': 'readiness'}, True),
            ({'event': 'workflow_dispatch', 'mode': 'test'}, False),
            ({'event': 'workflow_dispatch', 'mode': 'run'}, False),
            ({'event': 'schedule'}, False), ({'event': 'pull_request'}, False),
            ({'repo': 'fork/RACE-AI'}, False), ({'repo_id': '999'}, False),
            ({'ref': 'refs/heads/feature'}, False), ({'result': 'failure'}, False),
        ):
            values = dict(event='push', mode='', repo='haji84/RACE-AI',
                          repo_id='1416489937', ref='refs/heads/main', result='success')
            values.update(changes)
            context = {'github': NS(repository=values['repo'], repository_id=values['repo_id'],
                                   ref=values['ref'], event_name=values['event']),
                       'inputs': NS(mode=values['mode']),
                       'needs': NS(tests=NS(result=values['result']))}
            with self.subTest(changes=changes):
                self.assertEqual(bool(eval(expression, {'__builtins__': {}}, context)), expected)
        self.assertIn('contents: read', block)
        self.assertNotIn('contents: write', block)
        self.assertIn('persist-credentials: false', block)
        self.assertIn('scripts.keirin_official_readiness --repo', block)
        self.assertNotIn('scripts.keirin_official_day_pipeline capture', block)
        self.assertNotIn('scripts.keirin_official_day_pipeline settle', block)

    def test_saved_only_secret_requires_explicit_trusted_main_dispatch_after_tests(self):
        text, blocks = jobs()
        self.assertIn('saved-only', text.split('  schedule:', 1)[0])
        self.assertIn('saved-only-replay', blocks)
        block = blocks['saved-only-replay']
        expression = block.split('    if: >-\n', 1)[1].split('    runs-on:', 1)[0]
        expression = ' '.join(expression.split()).replace('needs.source-free-tests', 'needs.tests')
        expression = expression.replace('&&', ' and ').replace('||', ' or ')
        for changes, expected in (
            ({}, True), ({'event': 'push'}, False), ({'event': 'schedule'}, False),
            ({'event': 'pull_request'}, False), ({'mode': 'run'}, False),
            ({'mode': 'readiness'}, False), ({'mode': 'test'}, False),
            ({'repo': 'fork/RACE-AI'}, False), ({'repo_id': '999'}, False),
            ({'ref': 'refs/heads/feature'}, False), ({'result': 'failure'}, False),
        ):
            values = dict(event='workflow_dispatch', mode='saved-only', repo='haji84/RACE-AI',
                          repo_id='1416489937', ref='refs/heads/main', result='success')
            values.update(changes)
            context = {'github': NS(repository=values['repo'], repository_id=values['repo_id'],
                                   ref=values['ref'], event_name=values['event']),
                       'inputs': NS(mode=values['mode']),
                       'needs': NS(tests=NS(result=values['result']))}
            with self.subTest(changes=changes):
                self.assertEqual(bool(eval(expression, {'__builtins__': {}}, context)), expected)
        self.assertIn('contents: read', block)
        self.assertNotIn('contents: write', block)
        self.assertNotIn('vars.', block)
        self.assertNotIn('GITHUB_TOKEN:', block)
        self.assertIn('persist-credentials: false', block)
        self.assertIn('scripts.keirin_official_saved_check', block)
        self.assertNotIn('scripts.keirin_official_day_pipeline', block)
        self.assertIn('exit "$status"', block)
        self.assertIn("inputs.mode == 'saved-only'", blocks['source-free-tests'])
        self.assertIn('tests.test_keirin_official_saved_check', blocks['source-free-tests'])
        paths = re.findall(r'^\s+(?:path: )?(\$\{\{ runner.temp \}\}/[^\n]+)$', block, flags=re.M)
        self.assertEqual(len(paths), 3)
        self.assertTrue(all(path.endswith(('/safe.json', '/batch-safe.json', '/owner-view.sealed.json'))
                            for path in paths))
        self.assertNotIn('owner-report.html', block)
        self.assertIn('if: always()', block)
        self.assertIn('rm -rf -- "$root"', block)

    def test_saved_only_dispatch_cannot_admit_capture_or_live_settlement_even_if_opted_in(self):
        _, blocks = jobs()
        values = NS(RACE_AI_KEIRIN_AB_AUTOGEN_ENABLED='true',
                    RACE_AI_AB_PUBLIC_CAPTURE_ENABLED='true',
                    RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED='true', RACE_AI_AB_SOURCE_S3_PREFIX='',
                    RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED='true')
        for name in ('github-only-owner-capture', 'github-only-research-results'):
            block = blocks[name]
            expression = block.split('    if: >-\n', 1)[1].split('    runs-on:', 1)[0]
            expression = ' '.join(expression.split()).replace('&&', ' and ').replace('||', ' or ').replace('false', 'False')
            context = {'github': NS(repository='haji84/RACE-AI', repository_id='1416489937',
                                   ref='refs/heads/main', event_name='workflow_dispatch'),
                       'inputs': NS(mode='saved-only'), 'vars': values, 'always': lambda: True}
            self.assertFalse(bool(eval(expression, {'__builtins__': {}}, context)), name)

    def test_main_push_readiness_matches_only_its_reviewed_code_and_workflow_paths(self):
        text, _ = jobs()
        self.assertIn('  push:\n', text)
        section = re.search(r'(?ms)^  push:\n(.*?)(?=^  [a-z]|\Z)', text).group(1)
        self.assertIn('branches: [main]', section)
        patterns = re.findall(r"^      - '([^']+)'", section, flags=re.M)
        for path, expected in (
            ('.github/workflows/keirin-nationwide-ab-auto.yml', True),
            ('scripts/keirin_official_readiness.py', True),
            ('scripts/keirin_official_day_pipeline.py', True),
            ('race_ai/keirin_nationwide_auto_storage.py', True),
            ('tests/test_keirin_official_readiness.py', True),
            ('README.md', False), ('unrelated/other_sport.py', False),
        ):
            with self.subTest(path=path):
                self.assertEqual(any(fnmatch.fnmatchcase(path, item) for item in patterns), expected)

    def test_current_readback_precedes_settlement_but_prior_races_can_resume(self):
        _, blocks = jobs()
        result = blocks['github-only-research-results']
        self.assertIn('needs: [github-only-owner-capture, github-only-independent-archive-readback]', result)
        self.assertIn('always() &&', result)
        self.assertIn('scripts.keirin_official_day_pipeline settle', result)
        self.assertIn('scripts.keirin_official_day_pipeline settle-days', result)
        self.assertIn('--day auto', result)
        self.assertIn('exit "$status"', result)
        self.assertIn('status=$?', result)

    def test_legacy_result_job_keeps_its_source_gates_but_cannot_double_poll(self):
        # This is not permission to query a provider: source authorization is
        # represented by a separate explicit official-source owner opt-in.
        _, blocks = jobs()
        result = blocks["github-only-research-results"]
        self.assertIn("needs: [github-only-owner-capture, github-only-independent-archive-readback]", result)
        self.assertIn("always() &&", result)
        self.assertIn("vars.RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED == 'true'", result)
        self.assertIn("vars.RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED == 'true'", result)
        self.assertNotIn("vars.RACE_AI_KEIRIN_AB_AUTOGEN_ENABLED", result)
        self.assertNotIn("vars.RACE_AI_AB_PUBLIC_CAPTURE_ENABLED", result)
        expression = result.split("    if: >-\n", 1)[1].split("    runs-on:", 1)[0]
        expression = " ".join(expression.split()).replace("&&", " and ").replace("||", " or ").replace('false','False')
        for overrides, expected in (
            ({}, True),
            ({"official": "false"}, False),
            ({"store": "false"}, False),
            ({"s3": "incompatible-store"}, False),
            ({"ref": "refs/heads/untrusted"}, False),
            ({"event": "workflow_dispatch", "mode": "saved-only"}, False),
            ({"event": "workflow_dispatch", "mode": "run"}, True),
        ):
            v = dict(repo="haji84/RACE-AI", ref="refs/heads/main", event="schedule",
                     mode="", official="true", store="true", s3="")
            v.update(overrides)
            context = {"github": NS(repository=v["repo"], ref=v["ref"], event_name=v["event"]),
                       "inputs": NS(mode=v["mode"]),
                       "vars": NS(RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED=v["store"],
                                  RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED=v["official"],
                                  RACE_AI_AB_SOURCE_S3_PREFIX=v["s3"]),
                       "always": lambda: True}
            with self.subTest(overrides=overrides):
                self.assertFalse(bool(eval(expression, {"__builtins__": {}}, context)))

    def test_artifact_paths_never_include_plaintext_report_or_source_directory(self):
        _, blocks = jobs()
        result = blocks['github-only-research-results']
        paths = re.findall(r'^\s+(?:path: )?(\$\{\{ runner.temp \}\}/[^\n]+)$', result, flags=re.M)
        self.assertEqual(len(paths), 3)
        self.assertTrue(any(p.endswith('/*/safe.json') for p in paths))
        self.assertTrue(any(p.endswith('/*/owner-view.sealed.json') for p in paths))
        self.assertTrue(all('owner-report.html' not in p and '/raw' not in p for p in paths))
        self.assertIn('Destroy ephemeral plaintext', result)
        self.assertGreaterEqual(result.count('if: always()'), 3)

    def test_official_settlement_signals_the_public_publisher_without_private_data(self):
        _, blocks = jobs()
        event = 'keirin-official-sp-settled'
        settle = blocks['official-sp-settle']
        self.assertIn('      - name: Request public result refresh\n', settle)
        prior, signal = settle.split('      - name: Request public result refresh\n', 1)
        self.assertIn('Destroy temporary official result plaintext', prior)
        self.assertIn("jq -e '.provider_denied == false and .source_unavailable == false'", prior)
        self.assertIn("if: success() && steps.official-settlement.outputs.refresh_public_results == 'true'", signal)
        self.assertIn('continue-on-error: true', signal)
        self.assertIn('GH_TOKEN: ${{ github.token }}', signal)
        self.assertIn('timeout 15s gh api --method POST --silent repos/haji84/RACE-AI/dispatches', signal)
        self.assertIn(f'-f event_type={event}', signal)
        self.assertNotIn('client_payload', signal)
        self.assertNotIn('secrets.', signal)

        publisher, publisher_jobs = jobs(WORKFLOW.with_name('keirin-public-site-results.yml'))
        self.assertIn(f'  repository_dispatch:\n    types: [{event}]', publisher)
        self.assertIn('  schedule:', publisher)
        publish = publisher_jobs['publish-public-site-results']
        for overrides, expected in (
            ({}, True),
            ({'actor_id': '1'}, False),
            ({'repository_id': '1'}, False),
            ({'repository': 'fork/RACE-AI'}, False),
            ({'ref': 'refs/heads/feature'}, False),
            ({'event_name': 'pull_request'}, False),
            ({'event_name': 'schedule', 'actor_id': '1'}, True),
            ({'event_name': 'workflow_dispatch', 'actor_id': '1'}, True),
        ):
            github = dict(repository='haji84/RACE-AI', repository_id='1416489937',
                          ref='refs/heads/main', event_name='repository_dispatch', actor_id='41898282')
            github.update(overrides)
            with self.subTest(overrides=overrides):
                self.assertEqual(matches_guard(publish, github=NS(**github)), expected)
        self.assertNotIn('secrets.', publish)

    def test_public_workflow_isolates_forecast_key_and_serializes_publication(self):
        publisher, blocks = jobs(WORKFLOW.with_name('keirin-public-site-results.yml'))
        self.assertEqual({name for name, block in blocks.items() if 'secrets.' in block},
                         {'publish-protected-daily-racecards'})
        header = publisher.split('jobs:\n', 1)[0]
        self.assertNotIn('secrets.', header)
        self.assertIn('\nconcurrency:\n', header)
        self.assertIn("github.event_name == 'pull_request' && format('keirin-public-site-results-pr-{0}', "
                      "github.event.pull_request.number) || 'keirin-public-site-results-state'", header)
        self.assertIn('  cancel-in-progress: false', header)
        self.assertTrue(all('    concurrency:' not in block for block in blocks.values()))

        protected = blocks['publish-protected-daily-racecards']
        self.assertIn('    needs: publish-public-site-results', protected)
        configuration, steps = protected.split('    steps:', 1)
        self.assertNotIn('secrets.', configuration)
        before, publish = steps.split('      - name: Publish four-model racecards', 1)
        self.assertNotIn('secrets.', before)
        self.assertIn('secrets.RACE_AI_KEIRIN_PRIVATE_RSA_PEM', publish)

        for event, overrides, probe, expected in (
            ('schedule', {}, 'true', True),
            ('workflow_dispatch', {}, 'true', True),
            ('repository_dispatch', {}, 'true', False),
            ('pull_request', {}, 'true', False),
            ('schedule', {}, 'false', False),
            ('schedule', {}, '', False),
            ('schedule', {'repository': 'fork/RACE-AI'}, 'true', False),
            ('schedule', {'repository_id': '1'}, 'true', False),
            ('workflow_dispatch', {'ref': 'refs/heads/feature'}, 'true', False),
        ):
            github = dict(repository='haji84/RACE-AI', repository_id='1416489937',
                          ref='refs/heads/main', event_name=event, actor_id='41898282')
            github.update(overrides)
            collector = NS(outputs=NS(capture_required=probe))
            with self.subTest(event=event, overrides=overrides, probe=probe):
                self.assertEqual(matches_guard(protected, github=NS(**github), collector=collector), expected)

        finalize = blocks['publish-public-site-measurements']
        self.assertIn('    needs: [publish-public-site-results, publish-protected-daily-racecards]', finalize)
        self.assertIn('!cancelled() && needs.publish-public-site-results.result', finalize)
        self.assertIn("needs.publish-public-site-results.outputs.registry_ready == 'true'", finalize)
        self.assertIn('scripts.keirin_publish_shortlist_confidence', finalize)
        self.assertIn('--also-live-odds', protected)
        self.assertIn('source_started: ${{ steps.racecard-publish.outputs.source_started }}', protected)
        self.assertIn("needs.publish-public-site-results.outputs.capture_required == 'false'", finalize)
        self.assertIn("needs.publish-protected-daily-racecards.result != 'success' &&", finalize)
        self.assertIn("needs.publish-protected-daily-racecards.outputs.source_started != 'true'", finalize)
        result_command = 'bash scripts/keirin_publish_public_site_results.sh 0 --refresh-rosters'
        self.assertNotIn(result_command, blocks['publish-public-site-results'])
        self.assertIn(result_command, finalize)
        self.assertIn("steps.result-reconciliation.outcome != 'failure'", finalize)
        self.assertEqual(finalize.count("inputs.racecard_request == ''"), 4)
        self.assertEqual(finalize.count("needs.publish-protected-daily-racecards.outputs.source_stopped != 'true'"), 3)
        self.assertEqual(finalize.count("needs.publish-protected-daily-racecards.result != 'failure'"), 3)
        self.assertIn("steps.public-odds.outcome != 'failure'", finalize)

    def test_public_dispatch_can_trigger_private_readback_only_from_the_actions_bot(self):
        readback = WORKFLOW.with_name('keirin-joint-original-readback.yml').read_text(encoding='utf-8')
        guard = readback.split('  independent-owner-readback:\n', 1)[1].split('    if: >-\n', 1)[1]
        guard = guard.split('    runs-on:', 1)[0]
        guard = ' '.join(guard.split()).replace('&&', ' and ').replace('||', ' or ')
        github = NS(repository='haji84/RACE-AI', repository_id='1416489937', ref='refs/heads/main',
                    event_name='workflow_run')
        for event, actor, expected in (
            ('repository_dispatch', 41898282, True),
            ('repository_dispatch', 123, False),
            ('schedule', 123, True),
            ('workflow_dispatch', 123, True),
        ):
            github.event = NS(workflow_run=NS(event=event, actor=NS(id=actor), conclusion='success',
                                             head_branch='main', head_repository=NS(full_name=github.repository)))
            with self.subTest(event=event, actor=actor):
                self.assertEqual(bool(eval(guard, {'__builtins__': {}}, {'github': github})), expected)

    def test_production_keeps_its_existing_group_and_isolates_only_bot_capture_recovery(self):
        text, blocks = jobs()
        capture = blocks['github-only-owner-capture']
        self.assertIn('scripts.keirin_official_day_pipeline capture', capture)
        self.assertIn('vars.RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED', capture)
        self.assertIn('mkdir -m 700 -p "$root/safe"', capture)
        block = text.split('\nconcurrency:\n', 1)[1].split('\njobs:', 1)[0]
        group = block.split('${{', 1)[1].split('}}', 1)[0]
        expression = ' '.join(group.split()).replace('&&', ' and ').replace('||', ' or ')
        cases = (
            ('workflow_dispatch', 'official-capture-only', '15', '41898282', 'github-actions[bot]', True),
            ('workflow_dispatch', 'official-capture-only', '15', '173585154', 'haji84', False),
            ('workflow_dispatch', 'official-capture-only', '', '41898282', 'github-actions[bot]', False),
            ('workflow_dispatch', 'official-continue', '15', '41898282', 'github-actions[bot]', False),
            ('schedule', '', '', '41898282', 'github-actions[bot]', False),
        )
        for event, mode, claim, actor_id, actor, separate in cases:
            with self.subTest(event=event, mode=mode, claim=claim, actor=actor):
                context = dict(github=NS(event_name=event, ref='refs/heads/main', actor_id=actor_id, actor=actor),
                               inputs=NS(mode=mode, official_capture_recovery_claim=claim),
                               format=lambda template, ref: template.format(ref))
                middle = 'recovery-' if separate else ''
                self.assertEqual(eval(expression, {'__builtins__': {}}, context),
                                 f'keirin-nationwide-ab-{middle}refs/heads/main')
        self.assertIn('cancel-in-progress: false', block)

    def test_recovery_notifies_gorical_but_the_normal_group_owns_publication(self):
        _, blocks = jobs()
        publisher = blocks['official-sp-publish']
        publish_name = 'Publish authenticated saved originals and day coverage without provider requests\n'
        step = publisher.split(publish_name, 1)[1]
        guard = step.split('        if: ', 1)[1].splitlines()[0].replace('||', ' or ')
        for event, claim, publishes in (('schedule', '', True), ('workflow_dispatch', '', True),
                                         ('workflow_dispatch', '185', False)):
            context = dict(github=NS(event_name=event), inputs=NS(official_capture_recovery_claim=claim))
            self.assertEqual(bool(eval(guard, {'__builtins__': {}}, context)), publishes)
        self.assertIn('keirin-official-sp-source-ready', publisher.split(publish_name, 1)[0])

    def test_historical_live_probes_and_external_store_cannot_auto_run(self):
        _, blocks = jobs()
        for name, block in blocks.items():
            if name.startswith('real-') and '\n    if: ' in block and 'needs:' not in block:
                self.assertIn('\n    if: false && ', block, name)
        self.assertIn('if: >-\n      false &&', blocks['owner-auto-generate'])


if __name__ == '__main__':
    unittest.main()
