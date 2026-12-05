"""Source-free checks for the protected first-race comparison policy."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import keirin_gorical_shadow as shadow


class GoricalShadowEntrypointTests(unittest.TestCase):
    def test_result_wakeup_requires_exact_retained_result_before_the_normal_freeze(self):
        run, commit, pin, day = 42, 'b' * 40, 'a' * 40, '2026-12-02'
        repo_info = dict(id=shadow.POLICY.repository_id, full_name=shadow.POLICY.repository_full_name)
        upstream = dict(id=run, run_attempt=2, head_sha=commit, head_branch='main', event='workflow_dispatch',
                        status='completed', conclusion='success', path='.github/workflows/keirin-result-live.yml',
                        repository=repo_info, head_repository=repo_info, display_title='KEIRIN official result observation')
        event = dict(action='completed', repository=repo_info, workflow_run=upstream)
        receipt = dict(producer_run_id=str(run), producer_commit=commit, observed_at='2026-12-02T05:10:12.5+00:00')
        window = dict(started_at='2026-12-02T05:10:00Z', completed_at='2026-12-02T05:10:12Z', result_day=day)
        with TemporaryDirectory() as directory:
            payload = Path(directory) / 'event.json'
            payload.write_text(json.dumps(event))
            env = dict(GORICAL_RESULT_WAKEUP='true', GITHUB_EVENT_NAME='workflow_run', GITHUB_EVENT_PATH=str(payload),
                       GORICAL_RESULT_WAKEUP_WINDOW=json.dumps(window))
            reader = SimpleNamespace(index={'results': {'fixture': [receipt]}}, read_cipher=Mock(return_value=b'cipher'))
            with (patch.dict(os.environ, env, clear=True),
                  patch.object(shadow.official, 'RecordStore', return_value=reader) as load):
                self.assertEqual(shadow._result_wakeup_retained(Path('.'), pin, day), day)
                reader.read_cipher.assert_called_once_with(receipt)
                load.assert_called_once_with(Path('.'), day, index_commit=pin)
                reader.index['results']['fixture'] = [dict(receipt, producer_commit='c' * 40)]
                self.assertFalse(shadow._result_wakeup_retained(Path('.'), pin, day))
                reader.index['results']['fixture'] = [dict(receipt, observed_at='2026-12-02T05:08:55Z')]
                self.assertFalse(shadow._result_wakeup_retained(Path('.'), pin, day))
                reader.read_cipher.assert_called_once()
            reader.index['results']['fixture'] = [receipt]
            reader.read_cipher.reset_mock()
            prior = '2026-12-01'
            prior_env = dict(env, GORICAL_RESULT_WAKEUP_WINDOW=json.dumps(dict(window, result_day=prior)))
            with (patch.dict(os.environ, prior_env, clear=True),
                  patch.object(shadow.official, 'RecordStore', return_value=reader) as load):
                self.assertEqual(shadow._result_wakeup_retained(Path('.'), pin, day), prior)
                load.assert_called_once_with(Path('.'), prior, index_commit=pin)
                reader.read_cipher.assert_called_once_with(receipt)
            for untrusted_day in ('2026-11-30', '2026-12-03', True):
                invalid_window = json.dumps(dict(window, result_day=untrusted_day))
                with (self.subTest(day=untrusted_day),
                      patch.dict(os.environ, dict(env, GORICAL_RESULT_WAKEUP_WINDOW=invalid_window), clear=True),
                      patch.object(shadow.official, 'RecordStore') as load,
                      self.assertRaisesRegex(ValueError, 'GORICAL_RESULT_WAKEUP_WINDOW')):
                    shadow._result_wakeup_retained(Path('.'), pin, day)
                load.assert_not_called()
            for conclusion in ('failure', 'cancelled', 'timed_out'):
                with self.subTest(terminal_conclusion=conclusion):
                    payload.write_text(json.dumps(dict(event, workflow_run=dict(upstream, conclusion=conclusion))))
                    with (patch.dict(os.environ, env, clear=True),
                          patch.object(shadow.official, 'RecordStore', return_value=reader)):
                        self.assertTrue(shadow._result_wakeup_retained(Path('.'), pin, day))
            for change in (dict(status='in_progress'), dict(conclusion='neutral'), dict(run_attempt=True),
                           dict(display_title='Unrelated manual job')):
                with self.subTest(event_change=change):
                    payload.write_text(json.dumps(dict(event, workflow_run=dict(upstream, **change))))
                    with (patch.dict(os.environ, env, clear=True), patch.object(shadow.official, 'RecordStore') as load,
                          self.assertRaisesRegex(ValueError, 'GORICAL_RESULT_WAKEUP_EVENT')):
                        shadow._result_wakeup_retained(Path('.'), pin, day)
                    load.assert_not_called()
            payload.write_text(json.dumps(event))
            for invalid in (dict(GITHUB_EVENT_NAME='workflow_dispatch'), dict(GORICAL_RESULT_WAKEUP='')):
                with (patch.dict(os.environ, dict(env, **invalid), clear=True),
                      patch.object(shadow.official, 'RecordStore') as load,
                      self.assertRaisesRegex(ValueError, 'GORICAL_RESULT_WAKEUP_EVENT')):
                    shadow._result_wakeup_retained(Path('.'), pin, day)
                load.assert_not_called()

    def test_only_protected_source_notification_enables_later_automatic_comparison(self):
        for event, automatic, source_ready in (
            ('repository_dispatch', True, True), ('workflow_run', True, False),
            ('schedule', True, False), ('workflow_dispatch', False, False),
        ):
            with (self.subTest(event=event), patch.dict(os.environ, {
                    'GITHUB_EVENT_NAME': event, 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture',
                }, clear=True), patch.object(shadow, '_trusted', return_value=('42', 'a' * 40)),
                  patch.object(shadow, '_freeze', return_value={}) as freeze, redirect_stdout(StringIO())):
                self.assertEqual(shadow.main(['freeze', '--repo', '.', '--output', '.']), 0)
                self.assertEqual(freeze.call_args.kwargs['automatic_comparison'], automatic)
                self.assertEqual(freeze.call_args.kwargs['source_ready_comparison'], source_ready)
                self.assertFalse(freeze.call_args.kwargs['compare_existing'])

    def test_completed_source_comparison_uses_only_the_exact_native_event_and_current_day(self):
        at = datetime.fromisoformat('2026-12-02T05:00:00+00:00')
        repo = Path(__file__).resolve().parents[1]
        repo_info = dict(id=shadow.POLICY.repository_id, full_name=shadow.POLICY.repository_full_name)
        proof = dict(run_id=42, run_attempt=2, head_sha='a' * 40, day='2026-12-02')
        upstream = dict(id=42, run_attempt=2, head_sha='a' * 40, head_branch='main', event='schedule',
                        status='completed', path='.github/workflows/keirin-nationwide-ab-auto.yml',
                        repository=repo_info, head_repository=repo_info)
        event = dict(action='completed', repository=repo_info, workflow_run=upstream)
        invalid = (
            (dict(event, action='requested'), proof),
            (dict(event, workflow_run=dict(upstream, status='in_progress')), proof),
            (dict(event, workflow_run=dict(upstream, run_attempt=True)), proof),
            (dict(event, workflow_run=dict(upstream, path='.github/workflows/keirin-result-live.yml')), proof),
            (dict(event, workflow_run=dict(upstream, head_repository={'id': 123})), proof),
            (event, dict(proof, head_sha='b' * 40)),
            (event, dict(proof, run_attempt=True)),
            (event, dict(proof, day='2026-12-01')),
            (event, dict(proof, extra=1)),
        )
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            event_file = folder / 'event.json'
            for native, binding in ((event, proof), *invalid):
                event_file.write_text(json.dumps(native))
                env = dict(GITHUB_EVENT_NAME='workflow_run', GITHUB_EVENT_PATH=str(event_file),
                           GITHUB_OUTPUT=str(folder / 'output'), GORICAL_COMPLETED_SOURCE_COMPARISON=json.dumps(binding))
                with (self.subTest(native=native, binding=binding), patch.dict(os.environ, env, clear=True),
                      patch.object(shadow, '_now', return_value=at),
                      patch.object(shadow.official, 'fetch_partial_head', return_value='a' * 40),
                      patch.object(shadow, '_result_wakeup_retained', return_value=None),
                      patch.object(shadow, 'resume_same_run', return_value=[]),
                      patch.object(shadow, 'frozen_slots', return_value=('existing',)),
                      patch.object(shadow, 'freeze_official_day', return_value={}) as freeze):
                    result = shadow._freeze(repo, folder, '43', 'b' * 40, b'fixture', automatic_comparison=True)
                    self.assertEqual(result['archived_count'], 0)
                    self.assertEqual(freeze.call_args.kwargs['source_ready_comparison'], (native, binding) == (event, proof))
                    self.assertEqual(freeze.call_args.kwargs['existing_slots'], ('existing',))

    def test_schedule_requires_actual_protected_workflow_identity_and_code_pin(self):
        policy = shadow.POLICY
        runtime = {
            'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': policy.repository_full_name,
            'GITHUB_REPOSITORY_ID': str(policy.repository_id), 'GITHUB_REF': policy.allowed_ref,
            'GITHUB_REF_PROTECTED': 'true', 'GITHUB_WORKFLOW_REF': (
                f'{policy.repository_full_name}/{shadow.WORKFLOW}@{policy.allowed_ref}'
            ), 'GITHUB_EVENT_NAME': 'schedule', 'GITHUB_JOB': 'attest',
            'GITHUB_RUN_ID': '42', 'GITHUB_SHA': 'a' * 40, 'GITHUB_ACTOR_ID': '123',
        }
        with (patch.object(shadow, '_cmd', return_value=(0, 'a' * 40)),
              patch.object(shadow, 'require_source_ready_dispatch') as guarded_notice):
            with patch.dict(os.environ, runtime, clear=True):
                self.assertEqual(shadow._trusted(Path('.'), 'attest'), ('42', 'a' * 40))
            guarded_notice.assert_not_called()
            for changed in ({'GITHUB_ACTIONS': 'false'}, {'GITHUB_REF_PROTECTED': 'false'},
                            {'GITHUB_WORKFLOW_REF': 'wrong.yml'}, {'GITHUB_SHA': 'c' * 40}):
                with (self.subTest(changed=changed), patch.dict(os.environ, dict(runtime, **changed), clear=True),
                      self.assertRaisesRegex(ValueError, 'GORICAL_UNTRUSTED_RUNTIME')):
                    shadow._trusted(Path('.'), 'attest')

    def test_authenticated_schedule_and_repo_notice_can_emit_attested_preview_revision(self):
        for event in ('schedule', 'repository_dispatch', 'workflow_dispatch', 'workflow_run'):
            for revision, count in (('b' * 40, 1), (None, 0), ('malformed', 1), ('b' * 40, 0)):
                with (self.subTest(event=event, revision=revision, count=count), TemporaryDirectory() as directory,
                      patch.object(shadow, '_trusted', return_value=('42', 'a' * 40)),
                      patch.object(shadow, '_attest', return_value={
                          'verified_origin_revision': revision,
                          'genuine_gorical_pre_cutoff_originals': count,
                      }), redirect_stdout(StringIO()), redirect_stderr(StringIO())):
                    output = Path(directory) / 'output'
                    output.touch()
                    with patch.dict(os.environ, {'GITHUB_EVENT_NAME': event, 'GITHUB_OUTPUT': str(output)}):
                        result = shadow.main(['attest', '--repo', '.', '--archive-revision', 'c' * 40])
                    eligible = event in ('schedule', 'repository_dispatch')
                    invalid = eligible and revision and (revision == 'malformed' or not count)
                    self.assertEqual(result, 2 if invalid else 0)
                    expected = f'preview_revision={revision}\n' if eligible and revision and not invalid else ''
                    self.assertEqual(output.read_text(), expected)

    def test_only_bound_official_capture_completion_emits_its_attested_revision(self):
        policy = shadow.POLICY
        identity = dict(id=policy.repository_id, full_name=policy.repository_full_name)
        binding = dict(run_id=19, run_attempt=1, head_sha='a' * 40, day='2026-12-06')
        upstream = dict(id=19, run_attempt=1, head_sha='a' * 40, head_branch='main', status='completed',
                        event='schedule', path='.github/workflows/keirin-nationwide-ab-auto.yml',
                        repository=identity, head_repository=identity)
        at = datetime.fromisoformat('2026-12-05T23:00:00+00:00')
        revision = 'b' * 40
        for candidate, receipt, accepted in (
            (upstream, binding, True),
            (dict(upstream, path='.github/workflows/keirin-result-live.yml'), binding, False),
            (upstream, dict(binding, day='2026-12-05'), False),
        ):
            with (self.subTest(candidate=candidate, receipt=receipt), TemporaryDirectory() as directory,
                  patch.object(shadow, '_trusted', return_value=('42', 'a' * 40)),
                  patch.object(shadow, '_attest', return_value={
                      'verified_origin_revision': revision, 'genuine_gorical_pre_cutoff_originals': 1,
                  }), patch.object(shadow, '_now', return_value=at), redirect_stdout(StringIO())):
                root = Path(directory)
                event, output = root / 'event.json', root / 'output'
                event.write_text(json.dumps(dict(action='completed', repository=identity, workflow_run=candidate)))
                output.touch()
                with patch.dict(os.environ, dict(GITHUB_EVENT_NAME='workflow_run', GITHUB_EVENT_PATH=str(event),
                                                 GITHUB_OUTPUT=str(output),
                                                 GORICAL_COMPLETED_SOURCE_SUPPLEMENT=json.dumps(receipt)),
                                clear=True):
                    result = shadow.main(['attest', '--repo', '.', '--archive-revision', 'c' * 40])
                self.assertEqual(result, 0)
                self.assertEqual(output.read_text(), f'preview_revision={revision}\n' if accepted else '')

    def test_recovery_entry_uses_only_explicit_prior_attempt_without_accessing_owner_key(self):
        head = 'a' * 40
        args = ['recover', '--repo', '.', '--source-run-id', '19', '--source-attempt', '1']
        with (patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'workflow_dispatch'}, clear=True),
              patch.object(shadow, '_trusted', return_value=('42', head)),
              patch.object(shadow, '_recover_origins', return_value={}) as recover,
              patch.object(shadow, '_freeze') as freeze, patch.object(shadow, '_readback') as readback,
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            self.assertEqual(shadow.main(args), 0)
            recover.assert_called_once_with(Path('.').resolve(), '19', 1, head)
            recover.reset_mock()
            for invalid in (args[:-2], args[:-3] + ['42', '--source-attempt', '1'],
                            args[:-1] + ['0'], args + ['--archive-revision', 'b' * 40]):
                self.assertEqual(shadow.main(invalid), 2)
            with patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'schedule'}):
                self.assertEqual(shadow.main(args), 2)
            recover.assert_not_called()
            freeze.assert_not_called()
            readback.assert_not_called()

    def test_recovery_reads_exact_source_attempt_and_uses_its_main_lineage_and_pin(self):
        repo = Path('.')
        original, current, pin = 'a' * 40, 'b' * 40, 'c' * 40
        bundle = {'producer': {'run': {'head_sha': original}}, 'readback': {}}
        with (patch.object(shadow, 'GitHubEvidenceClient') as client,
              patch('race_ai.gorical.origin._shadow_bundle', return_value={'report': {'archive_revision': pin}}),
              patch.object(shadow.official, 'fetch_partial_head') as fetch,
              patch.object(shadow, '_cmd', return_value=(0, '')) as git,
              patch.object(shadow, '_preserve_origins', return_value={'held': 0}) as preserve):
            client.return_value.read_run_bundle.return_value = bundle
            result = shadow._recover_origins(repo, '19', 1, current)
            self.assertEqual((result['source_run_id'], result['source_attempt']), ('19', 1))
            client.return_value.read_run_bundle.assert_called_once_with('19', policy=shadow.POLICY, attempt=1)
            fetch.assert_called_once_with(repo, with_ancestry=True)
            git.assert_called_once_with(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                                       original, current, okay=True)
            self.assertEqual(preserve.call_args.args, (repo, pin, '19', original, bundle))
            self.assertIsNotNone(preserve.call_args.kwargs['recovery_at'])
            preserve.reset_mock()
            git.return_value = (1, '')
            with self.assertRaisesRegex(ValueError, 'GORICAL_RECOVERY_SOURCE_NOT_IN_MAIN'):
                shadow._recover_origins(repo, '19', 1, current)
            preserve.assert_not_called()

    def test_recovery_started_after_t15_holds_the_existing_receipt(self):
        row = {'cutoff_at': '2026-12-03T09:07:00+09:00'}
        bundle = {'producer': {}, 'readback': {}}
        began = datetime.fromisoformat('2026-12-03T08:52:01+09:00')
        with (patch('race_ai.gorical.origin._shadow_bundle'),
              patch('race_ai.gorical.origin._verified_rows', return_value={'fixture': row}),
              patch.object(shadow, 'retain_server_evidence', return_value={}),
              patch.object(shadow, 'read_first', return_value=iter([(row, b'original')])),
              patch.object(shadow, 'verify_shadow_origin') as verify,
              patch.object(shadow, 'append_verified_origins') as append):
            report = shadow._preserve_origins(Path('.'), 'b' * 40, '19', 'a' * 40, bundle, recovery_at=began)
        self.assertEqual(report['genuine_gorical_pre_cutoff_originals'], 0)
        self.assertEqual(report['held'], 1)
        verify.assert_not_called()
        append.assert_not_called()

    def test_retry_rejects_unregistered_attempt_before_reading_github(self):
        client = Mock()
        with self.assertRaisesRegex(ValueError, 'GORICAL_READBACK_RETRY_SOURCE_NOT_REGISTERED'):
            shadow._retry_source(Path('.'), '19', 1, 'b' * 40, client)
        client.read_run_bundle.assert_not_called()

    def test_retry_window_closes_before_decrypting_late_archives(self):
        manifest = dict(rows=[dict(cutoff_at='2026-12-05T08:47:00+09:00')])
        just_late = datetime.fromisoformat('2026-12-05T08:32:01+09:00')
        with (patch.object(shadow, '_retry_source', return_value=({}, manifest, {})),
              patch.object(shadow, '_now', return_value=just_late),
              patch.object(shadow, '_readback') as readback, patch.object(shadow, '_file') as write):
            report = shadow._readback_retry(Path('.'), Path('.'), '47398219061', 1, 'c' * 40, b'fixture')
        self.assertEqual(report['scope'], 'GORICAL_READBACK_RETRY_WINDOW_CLOSED')
        self.assertEqual(report['independently_read'], 0)
        readback.assert_not_called()
        write.assert_not_called()

    def test_retry_rechecks_each_row_before_decryption(self):
        row = dict(cutoff_at='2026-12-05T08:47:00+09:00')
        closed = datetime.fromisoformat('2026-12-05T08:32:01+09:00')
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            with (patch.dict(os.environ, {'GITHUB_OUTPUT': str(folder / 'output')}),
                  patch.object(shadow, '_read_manifest', return_value=[row]),
                  patch.object(shadow, 'read_first', return_value=iter([(row, b'fixture ciphertext')])),
                  patch.object(shadow, '_now', return_value=closed),
                  patch.object(shadow, 'validate_shadow_cipher') as decrypt):
                result = shadow._readback(Path('.'), folder, 'b' * 40, folder / 'manifest', '19', 'c' * 40,
                                          b'fixture', retry_source={})
        self.assertEqual((result['independently_read'], result['held']), (0, 1))
        decrypt.assert_not_called()

    def test_retained_source_supplement_is_planned_after_independent_origin_verification(self):
        at = datetime.fromisoformat('2026-12-03T08:50:00+09:00')
        day, run, repo, pin, code = '2026-12-03', '19', Path('.'), 'b' * 40, 'a' * 40
        identity = dict(id=shadow.POLICY.repository_id, full_name=shadow.POLICY.repository_full_name)
        upstream = dict(id=42, run_attempt=1, head_sha=code, head_branch='main', event='schedule',
                        status='completed', path='.github/workflows/keirin-nationwide-ab-auto.yml',
                        repository=identity, head_repository=identity)
        binding = dict(day=day, run_id=42, run_attempt=1, head_sha=code)
        bundle = {'producer': {}, 'readback': {}}
        proof = dict(evidence_sha256='c' * 64, run_id=run, code_sha=code, slot_sha256='d' * 64)
        with (TemporaryDirectory() as directory,
              patch.object(shadow, '_now', return_value=at),
              patch('race_ai.gorical.origin._shadow_bundle'),
              patch('race_ai.gorical.origin._verified_rows', return_value={}),
              patch.object(shadow, 'retain_server_evidence', return_value={}),
              patch.object(shadow, 'read_first', return_value=[({}, b'original')]),
              patch.object(shadow, 'verify_shadow_origin', side_effect=lambda *args, **kwargs: proof.copy()),
              patch.object(shadow.supplement, 'plan', return_value={'source': binding}) as plan,
              patch.object(shadow, 'append_verified_origins', return_value='e' * 40) as append):
            event = Path(directory) / 'event.json'
            event.write_text(json.dumps(dict(action='completed', repository=identity, workflow_run=upstream)))
            env = dict(GITHUB_EVENT_NAME='workflow_run', GITHUB_EVENT_PATH=str(event), GITHUB_RUN_ATTEMPT='1',
                       GORICAL_COMPLETED_SOURCE_SUPPLEMENT=json.dumps(binding))
            for changes, eligible, multiple in (
                    ({}, True, False), ({}, True, True), ({'GITHUB_RUN_ATTEMPT': '2'}, False, False),
                    ({'GORICAL_COMPLETED_SOURCE_SUPPLEMENT': json.dumps(dict(binding, day='2026-12-02'))}, False, False)):
                plan.return_value = {'source': binding}
                if multiple:
                    plan.return_value['batches'] = [['1' * 64, '2' * 64], ['3' * 64]]
                with self.subTest(changes=changes, multiple=multiple), patch.dict(os.environ, dict(env, **changes), clear=True):
                    report = shadow._preserve_origins(repo, pin, run, code, bundle, prepare_supplement=True)
                self.assertEqual(report['genuine_gorical_pre_cutoff_originals'], 1)
                self.assertEqual('supplement_notice' in report, eligible and not multiple)
                self.assertEqual('supplement_notices' in report, eligible and multiple)
                if multiple:
                    base = dict(parent_run=run, day=day, archive_commit='e' * 40)
                    self.assertEqual(report['supplement_notices'],
                                     [dict(base, batch=1), dict(base, batch=2)])
                self.assertEqual(plan.called, eligible)
                self.assertEqual('supplement_plan' in append.call_args.kwargs, eligible)
                if eligible:
                    self.assertEqual(plan.call_args.args[:3], (repo, pin, binding))
                    self.assertEqual(plan.call_args.args[3][0]['slot_sha256'], proof['slot_sha256'])
                plan.reset_mock()

    def test_attestation_retries_only_delayed_job_visibility_using_the_same_run(self):
        from race_ai.keirin_github_evidence_client import GitHubEvidenceError

        delayed = GitHubEvidenceError('GITHUB_EVIDENCE_NAMED_OBJECT_MISSING_OR_AMBIGUOUS')
        unsafe = GitHubEvidenceError('GITHUB_EVIDENCE_ARTIFACT_DIGEST_MISMATCH')
        with (patch.object(shadow, 'GitHubEvidenceClient') as client,
              patch.object(shadow, 'sleep') as sleep,
              patch.object(shadow, '_preserve_origins', return_value={'held': 0})):
            stale, ready, invalid = Mock(), Mock(), Mock()
            client.side_effect = [stale, ready, invalid]
            stale.read_run_bundle.side_effect = delayed
            ready.read_run_bundle.return_value = {}
            self.assertEqual(shadow._attest(Path('.'), 'b' * 40, '19', 'a' * 40), {'held': 0})
            for reader in (stale, ready):
                reader.read_run_bundle.assert_called_once_with('19', policy=shadow.POLICY, attempt=None)
            sleep.assert_called_once_with(5)
            sleep.reset_mock()
            invalid.read_run_bundle.side_effect = unsafe
            with self.assertRaisesRegex(GitHubEvidenceError, 'DIGEST_MISMATCH'):
                shadow._attest(Path('.'), 'b' * 40, '19', 'a' * 40)
            invalid.read_run_bundle.assert_called_once()
            sleep.assert_not_called()

    def test_runner_pins_archive_and_provides_optional_preparation_only_for_automatic_mode(self):
        repo = Path(__file__).resolve().parents[1]
        with (TemporaryDirectory() as directory, patch.dict(os.environ, {'GITHUB_OUTPUT': f'{directory}/outputs'}),
              patch.object(shadow.official, 'fetch_partial_head', return_value='a' * 40),
              patch.object(shadow, 'resume_same_run', return_value=[]),
              patch.object(shadow, 'frozen_slots', return_value=set()) as slots,
              patch.object(shadow, 'freeze_official_day', return_value={}) as freeze):
            for automatic, source_ready in ((False, False), (True, False), (True, True)):
                shadow._freeze(repo, Path(directory), '42', 'b' * 40, b'fixture', automatic_comparison=automatic,
                               source_ready_comparison=source_ready)
                args = freeze.call_args.kwargs
                self.assertEqual(args['index_commit'], 'a' * 40)
                self.assertEqual(args['automatic_comparison'], automatic)
                self.assertEqual(args['source_ready_comparison'], source_ready)
                self.assertEqual(args['existing_slots'], set())
                self.assertEqual(args['prepare_comparators'],
                                 shadow._prepare_automatic_comparators if automatic else None)
            slots.assert_called()

    def test_supplement_freezes_fixed_slots_without_optional_model_comparison(self):
        repo = Path(__file__).resolve().parents[1]
        candidate = 'c' * 64
        notice = dict(day='2026-12-04', parent_run='19', archive_commit='a' * 40)
        with (TemporaryDirectory() as directory, patch.dict(os.environ, {'GITHUB_OUTPUT': f'{directory}/outputs'}),
              patch.object(shadow.official, 'fetch_partial_head', return_value='a' * 40),
              patch.object(shadow, 'resume_same_run', return_value=[]),
              patch.object(shadow, 'frozen_slots', return_value=set()),
              patch('race_ai.gorical.supplement.authorized_slots', return_value=(candidate,)) as admitted,
              patch.object(shadow, 'freeze_official_day', return_value={}) as freeze):
            shadow._freeze(repo, Path(directory), '42', 'b' * 40, b'fixture', supplement_notice=notice)
            self.assertEqual(freeze.call_args.kwargs['eligible_slots'], (candidate,))
            self.assertEqual(freeze.call_args.kwargs['readback_reserve'].total_seconds(), 360)
            self.assertFalse(freeze.call_args.kwargs['automatic_comparison'])
            self.assertFalse(freeze.call_args.kwargs['compare_existing'])
            admitted.assert_called_once()
            self.assertEqual(admitted.call_args.kwargs['notice'], notice)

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

    def test_readback_attests_only_verified_optional_forecasts(self):
        pin, code = 'a' * 40, 'b' * 40
        rows = [dict(slot_sha256=letter * 64, cipher_sha256='f' * 64,
                     cutoff_at='2026-12-03T02:00:00+00:00', archive_commit=pin)
                for letter in ('a', 'b')]
        verified, held = (dict(row, code_commit=code, matched_models=[]) for row in rows)
        verified['baseline_final_lap_read'] = True
        verified['baseline_early_half_lap_read'] = True
        verified['first_home_trial_pending'] = True
        held['baseline_final_lap_held'] = True
        held['baseline_early_half_lap_held'] = True
        held['first_home_trial_held'] = True
        for time, allowed in (('01:00:00', True), ('01:44:15', False)):
            with self.subTest(time=time), TemporaryDirectory() as directory:
                folder = Path(directory)
                producer = folder / 'producer.json'
                shadow._file(producer, shadow.evidence_report('producer', rows, pin))
                authenticated = dict(first_home_trial_sha256='7' * 64)
                with (patch.dict(os.environ, {'GITHUB_OUTPUT': str(folder / 'outputs')}),
                      patch.object(shadow, '_now', return_value=datetime.fromisoformat(f'2026-12-03T{time}+00:00')),
                      patch.object(shadow, 'read_first', return_value=[(row, b'fixture') for row in rows]),
                      patch.object(shadow, 'validate_shadow_cipher', side_effect=[verified, held, authenticated]) as verify):
                    summary = shadow._readback(Path('.'), folder, pin, producer, '42', code, b'owner')
                received = folder / shadow.POLICY.readback_report_member
                self.assertEqual(shadow._read_manifest(received, pin, role='readback'), rows)
                manifest = json.loads(received.read_bytes())
                self.assertEqual(manifest['final_lap_slots'], [rows[0]['slot_sha256']])
                self.assertEqual(manifest['early_half_lap_slots'], [rows[0]['slot_sha256']])
                self.assertEqual(verify.call_count, 3 if allowed else 2)
                if allowed:
                    self.assertEqual(manifest['first_home_trials'], {rows[0]['slot_sha256']: '7' * 64})
                    self.assertIn('load_first_home_source', verify.call_args.kwargs)
                else:
                    self.assertNotIn('first_home_trials', manifest)
                self.assertEqual(summary['baseline_final_lap'], {'read': 1, 'held': 1})
                self.assertEqual(summary['baseline_early_half_lap'], {'read': 1, 'held': 1})
                self.assertEqual(summary['first_home_trials'], {'read': int(allowed), 'held': 2 - int(allowed)})
