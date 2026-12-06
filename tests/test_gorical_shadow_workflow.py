"""Source-free checks for protected GORICAL source notices."""
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest


ROOT = Path(__file__).resolve().parents[1] / '.github/workflows'
SOURCE = '.github/workflows/keirin-nationwide-ab-auto.yml'
RESULTS = '.github/workflows/keirin-result-live.yml'
NOTICE = 'keirin-official-sp-source-ready'
SUPPLEMENT = 'keirin-gorical-p1-supplement-ready'
EARLY_NOTICE = 'keirin-gorical-early-source-ready'
REPO = 'haji84/RACE-AI'
REPO_ID = 1416489937
BOT = 'github-actions[bot]'
BOT_ID = 41898282
RUN = 46757068161
ATTEMPT = 2
HEAD = 'a' * 40
DAY = '2026-12-02'
BASE = f'repos/{REPO}/actions/runs/{RUN}'
PAYLOAD = dict(run_id=RUN, run_attempt=ATTEMPT, head_sha=HEAD, day=DAY)


def event(**changes):
    return dict(dict(action=NOTICE, repository={'id': REPO_ID, 'full_name': REPO},
                     sender=dict(id=BOT_ID, login=BOT, type='Bot'), client_payload=PAYLOAD), **changes)


def attempt(**changes):
    repo = dict(id=REPO_ID, full_name=REPO)
    return dict(dict(id=RUN, run_attempt=ATTEMPT, head_sha=HEAD, head_branch='main', event='workflow_dispatch',
                     repository=repo, head_repository=repo, path=SOURCE, status='in_progress'), **changes)


def job(name, **changes):
    base = dict(id=1 if name == 'official-sp-capture' else 2, run_id=RUN, run_attempt=ATTEMPT,
                head_sha=HEAD, name=name, status='completed', conclusion='success',
                completed_at='2026-12-01T22:20:23Z')
    return dict(base, **changes)


def jobs(**changes):
    return [job('official-sp-capture'), job('official-sp-independent-readback', **changes)]


def step(workflow, name):
    text = (ROOT / workflow).read_text().split('- name: ' + name + '\n', 1)[1]
    return dedent(re.search(r'^        run: \|\n((?:          .*\n)+)', text, re.M).group(1))


class GoricalSourceNoticeTests(unittest.TestCase):
    def test_site_scheduled_recovery_needs_a_successful_no_new_origin_producer(self):
        workflow = (ROOT / 'keirin-gorical-shadow.yml').read_text()
        site = workflow.split('  site-trifecta:\n', 1)[1].split('  freeze:\n', 1)[0]
        self.assertIn('needs: [freeze, attest]', site)
        self.assertIn(
            "(needs.freeze.result == 'success' && needs.freeze.outputs.has_archived == 'false' &&\n"
            "          needs.attest.result == 'skipped' && (github.event_name == 'schedule' ||", site)
        self.assertIn("vars.GORICAL_SITE_PUBLIC_APPROVED == 'true'", site)
        self.assertIn('args+=(--recover-retained)', site)

    def test_site_completed_source_recovery_reuses_the_authenticated_freeze_binding(self):
        workflow = (ROOT / 'keirin-gorical-shadow.yml').read_text()
        site = workflow.split('  site-trifecta:\n', 1)[1].split('  freeze:\n', 1)[0]
        self.assertIn("(github.event_name == 'workflow_run' &&\n"
                      "            (needs.freeze.outputs.completed_source_comparison != '' ||\n"
                      "             needs.freeze.outputs.retained_source_supplement != ''))", site)
        self.assertIn('GORICAL_SITE_COMPLETED_SOURCE: ${{ needs.freeze.outputs.completed_source_comparison || '
                      'needs.freeze.outputs.retained_source_supplement }}', site)

    def test_site_can_use_attestation_from_a_bound_official_capture_completion(self):
        workflow = (ROOT / 'keirin-gorical-shadow.yml').read_text()
        site = workflow.split('  site-trifecta:\n', 1)[1].split('  freeze:\n', 1)[0]
        attested = site.split("needs.attest.outputs.preview_revision != ''", 1)[1].split(
            "needs.freeze.result == 'success'", 1)[0]
        self.assertIn("github.event_name == 'workflow_run'", attested)
        self.assertIn("needs.freeze.outputs.completed_source_comparison != ''", attested)
        self.assertIn("needs.freeze.outputs.retained_source_supplement != ''", attested)
        self.assertIn("needs.attest.outputs.supplement_delivered != 'true'", attested)
        self.assertIn('supplement_delivered: ${{ steps.notify.outputs.delivered }}', workflow)
        self.assertIn("if: github.event_name == 'workflow_dispatch' ||\n"
                      "          (needs.attest.result == 'success' && github.event_name != 'workflow_run')", site)

    def test_site_publisher_warms_only_the_encrypted_day_before_the_publish_budget(self):
        workflow = (ROOT / 'keirin-gorical-shadow.yml').read_text()
        site = workflow.split('  site-trifecta:\n', 1)[1].split('  freeze:\n', 1)[0]
        prepare, publish = site.split("- name: Reconcile or validate today's GORICAL trifectas", 1)
        self.assertIn('fetch-depth: 1\n', prepare)
        self.assertNotIn('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', prepare)
        self.assertIn('timeout-minutes: 1', prepare)
        self.assertIn('continue-on-error: true', prepare)
        self.assertIn('pin = fetch_partial_head(repo, with_ancestry=True)', prepare)
        self.assertIn('prefetch_day_record_blobs(repo, pin, day)', prepare)
        self.assertIn('timeout-minutes: 2', publish)
        self.assertIn('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', publish)

    def test_independent_readback_has_the_existing_read_only_token_for_official_evidence(self):
        workflow = (ROOT / 'keirin-gorical-shadow.yml').read_text()
        readback = workflow.split('  independent-readback:\n', 1)[1].split('  attest:\n', 1)[0]
        self.assertIn('permissions:\n      contents: read\n      actions: read\n', readback)
        source_step = readback.split('- name: Independently restore and decrypt exact first ciphertexts\n', 1)[1]
        environment = source_step.split('        run: |', 1)[0]
        self.assertIn('GITHUB_TOKEN: ${{ github.token }}', environment)

    def test_independent_readback_installs_the_producer_runtime_for_replayed_research_fields(self):
        workflow = (ROOT / 'keirin-gorical-shadow.yml').read_text()
        freeze = workflow.split('  freeze:\n', 1)[1].split('  independent-readback:\n', 1)[0]
        readback = workflow.split('  independent-readback:\n', 1)[1].split('  attest:\n', 1)[0]
        restore_runtime = "python -m pip install -r research/chatgpt_dt_r1/requirements.txt 'beautifulsoup4>=4.12,<5'"
        self.assertIn(restore_runtime, freeze)
        self.assertIn(restore_runtime, readback)

    def test_new_notices_share_a_queue_and_preserve_queued_manual_runs(self):
        for name in ('keirin-gorical-shadow.yml', 'keirin-gorical-pages-preview.yml'):
            with self.subTest(workflow=name):
                workflow = (ROOT / name).read_text()
                rule = re.search(r'^concurrency:\n((?:  [^\n]+\n)+)', workflow, re.M)[1]
                self.assertIn('queue: max', rule)
                self.assertNotIn('cancel-in-progress: true', rule)
        self.assertIn('gorical-p1-first-originals', (ROOT / 'keirin-gorical-shadow.yml').read_text())

    def test_pages_dry_run_requires_its_bound_receipt_and_preserves_default(self):
        script = step('keirin-gorical-pages-preview.yml',
                      'Render the independently verified forecasts in a private temporary Pages tree')
        stub = 'python() { printf "%s\\n" "$@" > "$CALLS"; printf "%s\\n" "$PREVIEW_PROOF"; }\n'
        preview = dict(schema='GORICAL_PAGES_PREVIEW_PROOF_V1', published=False, day=DAY,
                       archive_commit=HEAD, packet_sha256='b' * 64)
        at = '2026-12-01T22:20:23Z'
        receipt = dict(schema='GORICAL_DISPLAY_DRY_RUN_V1', published=False, archive_commit=HEAD,
                       observed_at=at, proposed_publication_at=at, snapshot_sha256='d' * 64,
                       preview_packet_sha256=preview['packet_sha256'], snapshot_path=f'gorical-display/{DAY}.json',
                       eligible_races=1, late_first_display_races=0, verified_historical_results_held=0,
                       exact_readback=True, exact_retry=True, evidence_sha256='e' * 64)
        display = dict(snapshot_sha256=receipt['snapshot_sha256'], html_sha256='c' * 64,
                       rendered_races=1, rendered_results=0)
        dry_run = dict(preview, display_dry_run=receipt, display_view=display)
        cases = (
            ('false', preview, True),
            ('false', dry_run, False),
            ('true', dry_run, True),
            ('true', preview, False),
            ('true', dict(preview, display_dry_run=receipt), False),
            ('true', dict(dry_run, display_dry_run=dict(receipt, preview_packet_sha256='c' * 64)), False),
            ('true', dict(dry_run, display_dry_run=dict(receipt, unexpected=[])), False),
            ('true', dict(dry_run, display_view=dict(display, snapshot_sha256='b' * 64)), False),
            ('true', dict(dry_run, display_view=dict(display, races=[])), False),
            ('true', dict(dry_run, display_view=dict(display, rendered_results=2)), False),
            ('true', dict(dry_run, display_view=dict(display, rendered_results=0.5)), False),
        )
        reference = dict(job_id=6789, retained_races=1, run_id=12345,
                         snapshot_sha256='f' * 64, verified_result_updates=1)
        transition = dict(dry_run, display_reference=reference, display_view=dict(display, rendered_results=1))
        reference_cases = tuple((mode, proof, succeeds, '') for mode, proof, succeeds in cases) + (
            ('true', transition, True, '12345'),
            ('true', transition, False, '12346'),
            ('true', dry_run, False, '12345'),
            ('true', dict(transition, display_reference=dict(reference, job_id='6789')), False, '12345'),
            ('true', dict(transition, display_reference=dict(reference, verified_result_updates=0)), False, '12345'),
        )
        for mode, proof, succeeds, ref in reference_cases:
            with self.subTest(mode=mode, succeeds=succeeds, ref=ref), TemporaryDirectory() as tmp:
                calls, summary = (Path(tmp) / name for name in ('calls', 'summary'))
                env = dict(os.environ, CALLS=str(calls), GITHUB_STEP_SUMMARY=str(summary),
                           PAGES_DAY=DAY, PAGES_INDEX=HEAD, UPSTREAM_RUN='', UPSTREAM_SHA='',
                           GORICAL_PREVIEW_BROWSER_CHECK='false', GORICAL_DISPLAY_DRY_RUN=mode,
                           PREVIEW_PROOF=json.dumps(proof))
                if ref:
                    env['PAGES_DISPLAY_REFERENCE_RUN'] = ref
                run = subprocess.run(['bash', '-c', stub + script], env=env, text=True,
                                     capture_output=True, timeout=10)
                self.assertEqual(run.returncode == 0, succeeds, run.stderr)
                argv = calls.read_text().splitlines()
                self.assertEqual('--display-dry-run' in argv, mode == 'true')
                self.assertEqual('--display-reference-run' in argv, bool(ref))
                if ref:
                    self.assertEqual(argv[argv.index('--display-reference-run') + 1], ref)
                self.assertEqual(summary.exists(), succeeds)

    def test_receipt_recovery_is_a_separate_protected_manual_job_without_the_owner_key(self):
        workflow = (ROOT / 'keirin-gorical-shadow.yml').read_text()
        normal, recovery = workflow.split('  recover-origins:\n', 1)
        freeze_guard = normal.split('  freeze:\n', 1)[1].split('    permissions:', 1)[0]
        self.assertIn("inputs.recover_origin_run == ''", freeze_guard)
        self.assertIn("inputs.recover_origin_attempt == ''", freeze_guard)
        self.assertIn("github.ref == 'refs/heads/main' && github.ref_protected", recovery)
        self.assertIn("github.event_name == 'workflow_dispatch'", recovery)
        self.assertIn('fetch-depth: 0', recovery)
        self.assertNotIn('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', recovery)
        self.assertIn('keirin_gorical_shadow recover', recovery)
        self.assertIn('--source-run-id "$SOURCE_ORIGIN_RUN" --source-attempt "$SOURCE_ORIGIN_ATTEMPT"', recovery)

    def test_readback_retry_needs_an_explicit_protected_first_attempt_and_no_new_freeze(self):
        workflow = (ROOT / 'keirin-gorical-shadow.yml').read_text()
        readback = workflow.split('  independent-readback:\n', 1)[1].split('  attest:\n', 1)[0]
        attest = workflow.split('  attest:\n', 1)[1].split('  pages-preview:\n', 1)[0]
        self.assertIn("inputs.recover_origin_attempt == '' && !inputs.retry_origin_readback", workflow)
        self.assertIn("github.ref == 'refs/heads/main' && github.ref_protected", readback)
        self.assertIn("github.event_name == 'workflow_dispatch' && github.run_attempt == '1' && inputs.retry_origin_readback",
                      readback)
        self.assertIn('!cancelled()', readback)
        self.assertIn('permissions:\n      contents: read\n      actions: read', readback)
        self.assertIn('args=(readback-retry --source-run-id "$SOURCE_ORIGIN_RUN"', readback)
        self.assertIn("!cancelled() && needs.independent-readback.result == 'success'", attest)
        self.assertIn('args=(attest-retry --source-run-id "$SOURCE_ORIGIN_RUN"', attest)
        self.assertNotIn('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', attest)

    def test_early_display_uses_the_existing_read_only_job_and_exact_attested_pin(self):
        workflow = (ROOT / 'keirin-gorical-shadow.yml').read_text()
        preview = workflow.split('  pages-preview:\n', 1)[1].split('  recover-origins:\n', 1)[0]
        self.assertIn("needs.attest.result == 'success' && needs.attest.outputs.preview_revision != ''", preview)
        self.assertIn('permissions:\n      contents: read\n      actions: read\n', preview)
        self.assertIn('PREVIEW_REVISION: ${{ needs.attest.outputs.preview_revision }}', preview)
        self.assertIn('--p1-refresh --display-dry-run --index-commit "$PREVIEW_REVISION"', preview)
        self.assertIn('--owner-display-bundle)', preview)
        self.assertEqual(preview.count('uses: actions/upload-artifact@'), 1)
        self.assertIn("if: steps.preview_render.outputs.owner_display_ready == 'true'", preview)
        self.assertIn('continue-on-error: true', preview)
        self.assertIn('path: ${{ runner.temp }}/gorical-owner-display.sealed.json', preview)
        self.assertIn('retention-days: 1', preview)

    def test_owner_artifact_requires_sealed_readback_without_disrupting_existing_preview(self):
        script = step('keirin-gorical-shadow.yml', 'Render a private Pages preview from the early P1 origin')
        success = dict(schema='GORICAL_PAGES_PREVIEW_PROOF_V1',
                       owner_display=dict(schema='GORICAL_OWNER_DISPLAY_V1', files_verified=3, private_readback=True))
        fail = dict(schema='GORICAL_PAGES_PREVIEW_PROOF_V1',
                    owner_display_hold=dict(state='GORICAL_OWNER_DISPLAY_SEAL_HELD'))
        fake_python = 'python() { printf "%s\n" "$PREVIEW_PROOF"; return "$STATUS"; }\n'
        for proof, artifact, code, ready in ((success, True, 0, True), (success, False, 0, False),
                                              (fail, True, 0, False), (success, True, 2, False)):
            with self.subTest(artifact=artifact, code=code, ready=ready), TemporaryDirectory() as tmp:
                folder = Path(tmp)
                output, summary = folder / 'output', folder / 'summary'
                output.touch()
                summary.touch()
                if artifact:
                    (folder / 'gorical-owner-display.sealed.json').write_text('cipher fixture')
                env = dict(os.environ, PREVIEW_REVISION=HEAD, PREVIEW_PROOF=json.dumps(proof), STATUS=str(code),
                           RUNNER_TEMP=tmp, GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(summary))
                result = subprocess.run(['bash', '-c', fake_python + script], env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode, code)
                self.assertEqual('owner_display_ready=true' in output.read_text(), ready)
                self.assertEqual(json.loads(summary.read_text()), proof)

    def execute(self, script, *, notice=None, meta=None, inventory=None, index=None, **changes):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            event_file, output, calls = (folder / name for name in ('event', 'output', 'calls'))
            event_file.write_text(json.dumps(event() if notice is None else notice))
            output.touch()
            calls.touch()
            fake_gh = folder / 'gh'
            fake_gh.write_text(dedent("""\
                #!/usr/bin/env python3
                import json, os, sys
                with open(os.environ['CALLS'], 'a') as out:
                    print(json.dumps([sys.argv[1:], json.load(sys.stdin) if '--input' in sys.argv else None]), file=out)
                if os.environ.get('API_FAIL'):
                    sys.exit(1)
                if '--method' in sys.argv:
                    sys.exit(0)
                if '--jq' in sys.argv:
                    print('1')
                elif '/jobs?' in sys.argv[-1]:
                    print(os.environ['INVENTORY'])
                elif '/contents/' in sys.argv[-1]:
                    key = 'RESULT_PRIOR_INDEX' if '/2026-12-01/index.json?' in sys.argv[-1] else 'RESULT_INDEX'
                    print(os.environ.get(key, '{}'))
                else:
                    print(os.environ['META'])
                """))
            fake_gh.chmod(0o700)
            fake_date = folder / 'date'
            fake_date.write_text(f"#!/bin/sh\necho '{DAY}'\n")
            fake_date.chmod(0o700)
            job_inventory = jobs() if inventory is None else inventory
            if isinstance(job_inventory, list):
                job_inventory = {'jobs': job_inventory, 'total_count': len(job_inventory)}
            env = dict(os.environ, PATH=str(folder) + os.pathsep + os.environ['PATH'],
                       GITHUB_REPOSITORY=REPO, GITHUB_REPOSITORY_ID=str(REPO_ID), GITHUB_REF='refs/heads/main', GITHUB_REF_PROTECTED='true',
                       GITHUB_ACTOR=BOT, GITHUB_ACTOR_ID=str(BOT_ID), GITHUB_EVENT_NAME='repository_dispatch',
                       GITHUB_EVENT_PATH=str(event_file), GITHUB_OUTPUT=str(output), CALLS=str(calls),
                       GITHUB_RUN_ID=str(RUN), GITHUB_RUN_ATTEMPT=str(ATTEMPT), GITHUB_SHA=HEAD,
                       CAPTURED_DAY=DAY, UPSTREAM_RUN_ID=str(RUN),
                       META=json.dumps(attempt() if meta is None else meta),
                       INVENTORY=json.dumps(job_inventory), RESULT_INDEX=json.dumps({} if index is None else index))
            env.update(changes)
            completed = subprocess.run(['bash', '-c', script], env=env, text=True, capture_output=True, timeout=10)
            return completed, output.read_text(), [json.loads(line) for line in calls.read_text().splitlines()]

    def receiver(self, **changes):
        return self.execute(step('keirin-gorical-shadow.yml',
                                 'Confirm the triggering official capture job completed successfully'), **changes)

    def test_exact_attempt_accepts_live_upstream_successful_readback(self):
        completed, out, calls = self.receiver()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(out, 'ready=true\n')
        self.assertEqual(completed.stdout, f'GORICAL source notice verified run={RUN} attempt={ATTEMPT} day={DAY}\n')
        self.assertEqual([call[0][-1] for call in calls],
                         [f'{BASE}/attempts/{ATTEMPT}', f'{BASE}/attempts/{ATTEMPT}/jobs?per_page=100'])

    def test_early_notice_requires_a_live_first_manual_attempt_with_ordered_readback(self):
        notice = event(action=EARLY_NOTICE, client_payload=dict(PAYLOAD, run_attempt=1))
        meta = attempt(run_attempt=1)
        capture, readback = (dict(row, run_attempt=1) for row in jobs())
        completed, out, calls = self.receiver(notice=notice, meta=meta, inventory=[capture, readback])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(out, 'ready=true\n')
        self.assertIn('GORICAL early source notice verified', completed.stdout)
        self.assertEqual([call[0][-1] for call in calls],
                         [f'{BASE}/attempts/1', f'{BASE}/attempts/1/jobs?per_page=100'])
        for changed, inventory, requests in (
            (dict(meta, status='completed'), [capture, readback], 1),
            (dict(meta, event='schedule'), [capture, readback], 1),
            (meta, [capture], 2),
            (meta, [capture, dict(readback, conclusion='failure')], 2),
            (meta, [capture, dict(readback, completed_at='2026-12-01T22:20:22Z')], 2),
        ):
            with self.subTest(meta=changed, inventory=inventory):
                completed, out, calls = self.receiver(notice=notice, meta=changed, inventory=inventory)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertFalse(out)
                self.assertEqual(len(calls), requests)
        for changed in (event(action=EARLY_NOTICE), dict(notice, repository={'id': 1})):
            completed, out, calls = self.receiver(notice=changed)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertFalse(out)
            self.assertFalse(calls)

    def test_forged_signal_never_queries_github(self):
        for notice in (event(action='other'), event(sender={'id': BOT_ID, 'login': BOT, 'type': 'User'}),
                       event(repository={'id': REPO_ID, 'full_name': 'other/repo'}),
                       event(client_payload=dict(PAYLOAD, run_id=str(RUN))),
                       event(client_payload=dict(PAYLOAD, day='2026-12-01')),
                       event(client_payload=dict(PAYLOAD, extra=True))):
            with self.subTest(notice=notice):
                completed, out, calls = self.receiver(notice=notice)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertFalse(out)
                self.assertFalse(calls)

    def test_supplement_notices_carry_only_the_same_day_parent_and_pin(self):
        payload = dict(day=DAY, parent_run=str(RUN), archive_commit=HEAD)
        completed, out, calls = self.receiver(notice=event(action=SUPPLEMENT, client_payload=payload))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(out.splitlines()[0], 'ready=true')
        self.assertEqual(json.loads(out.splitlines()[1].split('=', 1)[1]), payload)
        self.assertEqual(calls, [])
        protected_batch = dict(payload, batch=3)
        completed, out, calls = self.receiver(notice=event(action=SUPPLEMENT, client_payload=protected_batch))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(out.splitlines()[1].split('=', 1)[1]), protected_batch)
        self.assertEqual(calls, [])
        for changed in (dict(payload, day='2026-12-01'), dict(payload, parent_run=RUN),
                        dict(payload, archive_commit='wrong'), dict(payload, slots=[]),
                        dict(payload, batch=0), dict(payload, batch=4), dict(payload, batch='1')):
            with self.subTest(changed=changed):
                completed, out, calls = self.receiver(notice=event(action=SUPPLEMENT, client_payload=changed))
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertFalse(out)
                self.assertFalse(calls)

    def test_supplement_sender_relays_only_its_own_attested_parent(self):
        code = step('keirin-gorical-shadow.yml', 'Notify GORICAL after attestation')
        payload = dict(day=DAY, parent_run=str(RUN), archive_commit=HEAD)
        completed, out, calls = self.execute(code, NOTICE_PAYLOAD=json.dumps(payload))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(out, 'delivered=true\n')
        self.assertEqual(calls, [[['api', '--method', 'POST', '--silent', f'repos/{REPO}/dispatches',
                                  '--input', '-'], {'event_type': SUPPLEMENT, 'client_payload': payload}]])
        completed, out, calls = self.execute(code, NOTICE_PAYLOAD=json.dumps(payload), API_FAIL='1')
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(len(calls), 1)
        self.assertFalse(out)
        completed, out, calls = self.execute(code, NOTICE_PAYLOAD=json.dumps(dict(payload, parent_run='2')))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse(calls)
        self.assertFalse(out)
        batches = [dict(payload, batch=ordinal) for ordinal in (1, 2, 3)]
        completed, out, calls = self.execute(code, NOTICE_PAYLOAD=json.dumps(batches))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(out, 'delivered=true\n')
        self.assertEqual([call[1]['client_payload'] for call in calls], batches)
        for changed in ([batches[0], batches[0]], [batches[0], batches[2]], batches + [batches[0]],
                        [batches[0], dict(batches[1], archive_commit='c' * 40)]):
            with self.subTest(changed=changed):
                completed, _, calls = self.execute(code, NOTICE_PAYLOAD=json.dumps(changed))
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertFalse(calls)

    def test_wrong_repository_head_attempt_or_readback_is_held(self):
        for meta in (attempt(path='.github/workflows/other.yml'), attempt(run_attempt=1),
                     attempt(head_branch='topic'), attempt(repository={'id': 0}),
                     attempt(head_repository={'id': 0}), attempt(event='pull_request'), attempt(head_sha='b' * 40)):
            with self.subTest(meta=meta):
                completed, out, calls = self.receiver(meta=meta)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertFalse(out)
                self.assertEqual(len(calls), 1)
        for inventory in (jobs(run_attempt=1), jobs(head_sha='b' * 40), jobs(status='in_progress'),
                          jobs(conclusion='failure'), jobs(conclusion='skipped'),
                          jobs(completed_at='2026-11-30T22:20:23Z'), jobs(id=1),
                          dict(total_count=3, jobs=jobs()), [job('official-sp-capture')]):
            with self.subTest(inventory=inventory):
                completed, out, calls = self.receiver(inventory=inventory)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertFalse(out)
                self.assertEqual(len(calls), 2)

    def test_workflow_gates_dispatch_and_send_is_bounded_nonblocking(self):
        downstream = (ROOT / 'keirin-gorical-shadow.yml').read_text()
        self.assertIn(f'types: [{NOTICE}, {SUPPLEMENT}, {EARLY_NOTICE}]', downstream)
        for guard in ("github.ref_protected", "github.actor_id == '41898282'", "github.actor == 'github-actions[bot]'"):
            self.assertIn(guard, downstream.split('    permissions:', 1)[0])
        upstream = (ROOT / 'keirin-nationwide-ab-auto.yml').read_text()
        publisher = upstream.split('  official-sp-publish:\n', 1)[1].split('  official-sp-settle:', 1)[0]
        start = publisher.split('    steps:\n', 1)[1].split('      - uses:', 1)[0]
        for guard in ("github.ref_protected", "needs.official-sp-capture.outputs.archived == 'true'",
                      "needs.official-sp-independent-readback.result == 'success'", 'continue-on-error: true',
                      'timeout 15s', 'GH_TOKEN: ${{ github.token }}'):
            self.assertIn(guard, start)
        self.assertNotIn('secrets.', start)
        self.assertEqual(publisher.count('contents: write'), 1)

    def test_sender_sends_only_bound_run_attempt_sha_and_day(self):
        code = step('keirin-nationwide-ab-auto.yml', 'Notify GORICAL of independently verified sources')
        completed, out, calls = self.execute(code)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse(out)
        self.assertEqual(completed.stdout, f'GORICAL source notice sent run={RUN} attempt={ATTEMPT} day={DAY}\n')
        self.assertEqual(calls, [[['api', '--method', 'POST', '--silent', f'repos/{REPO}/dispatches',
                                  '--input', '-'], {'event_type': NOTICE, 'client_payload': PAYLOAD}]])

    def test_only_a_large_first_manual_continuation_sends_one_extra_notice(self):
        name = 'Notify GORICAL of independently verified sources'
        code = step('keirin-nationwide-ab-auto.yml', name)
        upstream = (ROOT / 'keirin-nationwide-ab-auto.yml').read_text()
        sender = upstream.split('- name: ' + name, 1)[1].split('        run:', 1)[0]
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.mode == 'official-continue'", sender)
        self.assertIn('needs.official-sp-capture.outputs.archived_count', sender)
        for eligible, count, attempt_number, follow_up in (
            ('true', '2', 1, False), ('true', '3', 1, True), ('true', '8', 1, True),
            ('true', '9', 1, True), ('true', '60', 1, True),
            ('true', '1000', 1, False), ('true', 'oversized', 1, False),
            ('false', '9', 1, False), ('true', '9', 2, False),
        ):
            with self.subTest(eligible=eligible, count=count, attempt=attempt_number):
                completed, out, calls = self.execute(code, EARLY_GORICAL_BATCH=eligible,
                                                     CAPTURED_ORIGINALS=count, GITHUB_RUN_ATTEMPT=str(attempt_number))
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertFalse(out)
                events = [NOTICE, EARLY_NOTICE] if follow_up else [NOTICE]
                self.assertEqual([call[1] for call in calls], [
                    {'event_type': action, 'client_payload': dict(PAYLOAD, run_attempt=attempt_number)}
                    for action in events])

    def test_line_hold_sender_has_its_own_first_attempt_and_readback_gate(self):
        name = 'Notify GORICAL of independently verified unresolved official lines'
        workflow = (ROOT / 'keirin-nationwide-ab-auto.yml').read_text()
        guard = workflow.split('- name: ' + name, 1)[1].split('continue-on-error:', 1)[0]
        self.assertIn("github.ref_protected && github.run_attempt == '1'", guard)
        self.assertIn("needs.official-sp-capture.outputs.line_cards_archived == 'true'", guard)
        self.assertIn("needs.official-sp-independent-readback.result == 'success'", guard)
        code = step('keirin-nationwide-ab-auto.yml', name)
        result, _, calls = self.execute(code, GITHUB_RUN_ATTEMPT='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [[['api', '--method', 'POST', '--silent', f'repos/{REPO}/dispatches',
                                  '--input', '-'], {'event_type': 'keirin-gorical-line-hold-source-ready',
                                                     'client_payload': dict(PAYLOAD, run_attempt=1)}]])
        result, _, calls = self.execute(code, GITHUB_RUN_ATTEMPT='2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(calls)

    def test_failed_signal_api_does_not_enable_freeze(self):
        completed, out, calls = self.receiver(API_FAIL='1')
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse(out)
        self.assertEqual(len(calls), 1)
        code = step('keirin-nationwide-ab-auto.yml', 'Notify GORICAL of independently verified sources')
        completed, out, calls = self.execute(code, API_FAIL='1')
        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(completed.stdout)
        self.assertFalse(out)
        self.assertEqual(len(calls), 1)

    def test_native_clock_uses_existing_protected_route_without_upstream_signal(self):
        workflow = (ROOT / 'keirin-gorical-shadow.yml').read_text()
        trigger, jobs = workflow.split('jobs:\n', 1)
        self.assertIn("  schedule:\n    - cron: '7 23,2,5,8,10,12 * * *'\n", trigger)
        freeze_gate = jobs.split('    permissions:', 1)[0]
        for guard in ("github.event_name == 'schedule'", "github.repository_id == '1416489937'",
                      "github.ref == 'refs/heads/main'", "github.ref_protected"):
            self.assertIn(guard, freeze_gate)
        preview_gate = jobs.split('  pages-preview:\n', 1)[1].split('    permissions:', 1)[0]
        for guard in ("github.event_name == 'schedule'", "github.event_name == 'repository_dispatch'",
                      "github.actor_id == '41898282'", "github.actor == 'github-actions[bot]'",
                      "needs.attest.result == 'success'", "needs.attest.outputs.preview_revision != ''"):
            self.assertIn(guard, preview_gate)
        completed, out, calls = self.receiver(notice={'schedule': '7 23,2,5,8,10,12 * * *'},
                                              GITHUB_EVENT_NAME='schedule', GITHUB_ACTOR='owner',
                                              GITHUB_ACTOR_ID='123')
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(out, 'ready=true\n')
        self.assertFalse(calls)

    def test_native_clock_rejects_an_unprotected_runtime(self):
        for changes in (
            {'GITHUB_REF': 'refs/heads/topic'}, {'GITHUB_REF_PROTECTED': 'false'},
            {'GITHUB_REPOSITORY': 'other/RACE-AI'}, {'GITHUB_REPOSITORY_ID': '1234'}
        ):
            with self.subTest(changes=changes):
                complete, out, calls = self.receiver(GITHUB_EVENT_NAME='schedule', **changes)
                self.assertEqual(complete.returncode, 0, complete.stderr)
                self.assertFalse(out)
                self.assertFalse(calls)

    def test_legacy_manual_and_workflow_run_still_open(self):
        for name, count in (('workflow_dispatch', 0), ('workflow_run', 1)):
            with self.subTest(name=name):
                completed, out, calls = self.receiver(GITHUB_EVENT_NAME=name)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(out, 'ready=true\n')
                self.assertEqual(len(calls), count)

    def test_completed_official_source_admits_one_later_comparison_scope(self):
        env = dict(GITHUB_EVENT_NAME='workflow_run', UPSTREAM_WORKFLOW_PATH=SOURCE,
                   UPSTREAM_RUN_ATTEMPT=str(ATTEMPT), UPSTREAM_HEAD_SHA=HEAD)
        completed, out, calls = self.receiver(**env)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertEqual(lines[0], 'ready=true')
        name, proof = lines[1].split('=', 1)
        self.assertEqual(name, 'completed_source_comparison')
        self.assertEqual(json.loads(proof), PAYLOAD)
        self.assertEqual([call[0][-1] for call in calls], [f'{BASE}/jobs?per_page=100'])

        for inventory in (
            jobs(run_attempt=1),
            [dict(row, run_attempt=ATTEMPT + 1) for row in jobs()],
            jobs(head_sha='b' * 40),
            jobs(run_id=RUN + 1),
            jobs(conclusion='skipped'),
            jobs(completed_at='2026-11-30T22:20:23Z'),
            [job('official-sp-capture', completed_at='2026-11-30T22:20:23Z'),
             job('official-sp-independent-readback')],
            [job('official-sp-capture')],
        ):
            with self.subTest(jobs=inventory):
                completed, out, calls = self.receiver(inventory=inventory, **env)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(out, 'ready=true\n')
                self.assertEqual(len(calls), 1)

        completed, out, calls = self.receiver(inventory=[job('official-sp-independent-readback')], **env)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(out, '')
        self.assertEqual(len(calls), 1)

    def test_fresh_inventory_with_skipped_readback_can_supplement_only_retained_inputs(self):
        env = dict(GITHUB_EVENT_NAME='workflow_run', UPSTREAM_WORKFLOW_PATH=SOURCE,
                   UPSTREAM_RUN_ATTEMPT=str(ATTEMPT), UPSTREAM_HEAD_SHA=HEAD, UPSTREAM_CONCLUSION='success')
        workflow = (ROOT / 'keirin-gorical-shadow.yml').read_text()
        completed, out, calls = self.receiver(inventory=jobs(conclusion='skipped'), **env)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        ready, proof = out.splitlines()
        self.assertEqual(ready, 'ready=true')
        name, binding = proof.split('=', 1)
        self.assertEqual(name, 'retained_source_supplement')
        self.assertEqual(json.loads(binding), PAYLOAD)
        self.assertEqual(len(calls), 1)
        self.assertIn('GORICAL_COMPLETED_SOURCE_SUPPLEMENT: ${{ needs.freeze.outputs.completed_source_comparison || '
                      'needs.freeze.outputs.retained_source_supplement }}', workflow)

        for inventory, changes in (
            (jobs(conclusion='failure'), {}),
            (jobs(conclusion='skipped', head_sha='c' * 40), {}),
            (jobs(conclusion='skipped', completed_at='2026-12-01T22:20:22Z'), {}),
            (jobs(conclusion='skipped', completed_at='2026-11-30T22:20:23Z'), {}),
            (jobs(conclusion='skipped'), {'UPSTREAM_CONCLUSION': 'failure'}),
            ([job('official-sp-capture', completed_at='2026-11-30T22:20:23Z'),
              job('official-sp-independent-readback', conclusion='skipped')], {}),
        ):
            with self.subTest(inventory=inventory, changes=changes):
                completed, out, calls = self.receiver(inventory=inventory, **dict(env, **changes))
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(out, 'ready=true\n')
                self.assertEqual(len(calls), 1)

    def test_result_completion_checks_the_exact_successful_observer(self):
        freeze_gate = (ROOT / 'keirin-gorical-shadow.yml').read_text().split('  freeze:\n', 1)[1].split('    permissions:', 1)[0]
        for required in ("github.event.action == 'completed'", "github.event.workflow_run.status == 'completed'",
                         '["success","failure","cancelled","timed_out"]'):
            self.assertIn(required, freeze_gate)
        run = attempt(path=RESULTS, event='workflow_dispatch', status='completed', conclusion='success',
                      display_title='KEIRIN official result observation')
        window = dict(started_at='2026-12-01T22:05:00Z', completed_at='2026-12-01T22:20:22Z')
        observer = job('observe-results', started_at='2026-12-01T22:04:59Z', steps=[dict(window,
            name='Observe admitted results and publish each encrypted update', status='completed', conclusion='success')])
        receipt = dict(producer_run_id=str(RUN), producer_commit=HEAD, observed_at='2026-12-01T22:20:22.500000+00:00')
        index = dict(results={'fixture': [receipt]})
        env = dict(GITHUB_EVENT_NAME='workflow_run', UPSTREAM_WORKFLOW_PATH=RESULTS, UPSTREAM_EVENT='workflow_dispatch',
                   UPSTREAM_RUN_ATTEMPT=str(ATTEMPT), UPSTREAM_HEAD_SHA=HEAD, UPSTREAM_CONCLUSION='success')
        completed, out, calls = self.receiver(meta=run, inventory=[observer], index=index, **env)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(out.splitlines()[:2], ['ready=true', 'result_wakeup=true'])
        self.assertEqual(json.loads(out.splitlines()[2].split('=', 1)[1]), dict(window, result_day=DAY))
        self.assertEqual([call[0][-1] for call in calls],
                         [f'{BASE}/attempts/{ATTEMPT}', f'{BASE}/attempts/{ATTEMPT}/jobs?per_page=100',
                          f'repos/{REPO}/contents/state/keirin/ab/official-sp/v1/{DAY}/index.json?ref=state%2Fkeirin-encrypted-history'])
        prior = '2026-12-01'
        for candidate, expected in ((receipt, True), (dict(receipt, producer_run_id='1'), False),
                                    (dict(receipt, observed_at='2026-12-01T22:20:23Z'), False)):
            with self.subTest(previous_day_receipt=candidate):
                completed, out, calls = self.receiver(meta=run, inventory=[observer], index=dict(results={}),
                    RESULT_PRIOR_INDEX=json.dumps(dict(results={'fixture': [candidate]})), **env)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(len(calls), 4)
                self.assertIn(f'/{prior}/index.json?', calls[-1][0][-1])
                if expected:
                    self.assertEqual(out.splitlines()[:2], ['ready=true', 'result_wakeup=true'])
                    self.assertEqual(json.loads(out.splitlines()[2].split('=', 1)[1]), dict(window, result_day=prior))
                else:
                    self.assertFalse(out)
        for conclusion in ('failure', 'cancelled', 'timed_out'):
            with self.subTest(terminal_conclusion=conclusion):
                completed, out, calls = self.receiver(meta=dict(run, conclusion=conclusion), inventory=[observer],
                                                      index=index, **dict(env, UPSTREAM_CONCLUSION=conclusion))
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(out.splitlines()[:2], ['ready=true', 'result_wakeup=true'])
                self.assertEqual(len(calls), 3)
        old_window = dict(observer['steps'][0], started_at='2026-11-30T22:05:00Z',
                          completed_at='2026-11-30T22:20:22Z')
        for run_change, observer_change, expected_calls in (
            (dict(status='in_progress'), {}, 1),
            (dict(conclusion='neutral'), {}, 1),
            ({}, dict(conclusion='cancelled'), 2),
            ({}, dict(steps=[dict(observer['steps'][0], conclusion='failure')]), 2),
            ({}, dict(started_at='2026-11-30T22:04:59Z', completed_at='2026-11-30T22:20:23Z',
                      steps=[old_window]), 2),
        ):
            with self.subTest(run_change=run_change, observer_change=observer_change):
                changes = dict(dict(conclusion='cancelled'), **run_change)
                completed, out, calls = self.receiver(meta=dict(run, **changes), inventory=[dict(observer, **observer_change)],
                    index=index, **dict(env, UPSTREAM_CONCLUSION=changes['conclusion']))
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertFalse(out)
                self.assertEqual(len(calls), expected_calls)
        completed, out, calls = self.receiver(meta=dict(run, conclusion='cancelled'), inventory=[observer],
                                              index=index, **env)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse(out)
        self.assertEqual(len(calls), 1)

        for meta, inventory in ((dict(run, display_title='unrelated official research'), [observer]),
                                (dict(run, head_sha='b' * 40), [observer]),
                                (run, [dict(observer, run_attempt=1)]),
                                (run, [dict(observer, steps=[])]),
                                (run, [dict(observer, completed_at='2026-11-30T22:20:23Z')])):
            with self.subTest(meta=meta, inventory=inventory):
                completed, out, _ = self.receiver(meta=meta, inventory=inventory, index=index, **env)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertFalse(out)
        for stale in (dict(receipt, observed_at='2026-12-01T22:04:58+00:00'),
                      dict(receipt, observed_at='2026-12-01T22:20:23.000000+00:00')):
            completed, out, _ = self.receiver(meta=run, inventory=[observer], index=dict(results={'fixture': [stale]}),
                                              **env)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertFalse(out)
