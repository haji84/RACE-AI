from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from scripts import keirin_gorical_pace_admission as admission


HEAD = 'a' * 40
SOURCE_HEAD = 'b' * 40
OLD_PIN = 'c' * 40
CURRENT_PIN = 'd' * 40
EDITORIAL_BEFORE = '9b5e0d282f559278a11925ab8f55e27bd27cea64'
EDITORIAL_AFTER = '79a5fb74715992a8ad969e7ac24aecf5d0712c03'
MEASURED_BEFORE = '46048760c7a3ef2f8ba3de6163bce3364e55744c'
MEASURED_AFTER = '042bca2a78b2025a62fc1dd8d2bf37b98094ac3d'
AT = datetime.fromisoformat('2026-12-03T01:07:00+09:00')
REPO = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
SOURCE_RUN = '/actions/runs/11/attempts/1'
SOURCE_JOBS = '/actions/runs/11/jobs?per_page=100&filter=all'


class PaceAdmissionTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        self.event_path = self.repo / 'event.json'
        self.event = {
            'action': 'keirin-official-sp-source-ready',
            'repository': REPO,
            'sender': {'login': 'github-actions[bot]', 'id': 41898282, 'type': 'Bot'},
            'client_payload': {'run_id': 11, 'run_attempt': 1, 'head_sha': SOURCE_HEAD, 'day': '2026-12-03'},
        }
        self.env = {
            'GITHUB_SHA': HEAD, 'GITHUB_RUN_ID': '99', 'GITHUB_EVENT_NAME': 'repository_dispatch',
            'GITHUB_ACTOR': 'github-actions[bot]', 'GITHUB_ACTOR_ID': '41898282',
            'GITHUB_EVENT_PATH': str(self.event_path),
        }
        self.source = {
            'id': 11, 'run_attempt': 1, 'head_sha': SOURCE_HEAD, 'head_branch': 'main',
            'path': '.github/workflows/keirin-nationwide-ab-auto.yml', 'event': 'schedule', 'status': 'in_progress',
            'repository': REPO, 'head_repository': REPO,
        }
        self.jobs = [
            {'id': identifier, 'name': name, 'run_id': 11, 'run_attempt': 1, 'head_sha': SOURCE_HEAD,
             'status': 'completed', 'conclusion': 'success', 'started_at': started, 'completed_at': completed}
            for identifier, name, started, completed in (
                (12, 'official-sp-capture', '2026-12-02T15:55:43Z', '2026-12-02T16:01:45Z'),
                (13, 'official-sp-independent-readback', '2026-12-02T16:01:47Z', '2026-12-02T16:02:25Z'),
            )
        ]
        self.priors = []
        self.client = Mock()
        self.client.json.side_effect = self.api

    def api(self, path):
        if path == SOURCE_RUN:
            return self.source
        if path == SOURCE_JOBS:
            return {'jobs': self.jobs, 'total_count': len(self.jobs)}
        if path == admission.RUNS:
            return {'workflow_runs': self.priors, 'total_count': len(self.priors)}
        self.fail(path)

    def decide(self, now=AT):
        self.event_path.write_text(json.dumps(self.event))
        return admission.automatic_pace_decision(self.repo, self.client, self.env, now=now)

    def test_verified_official_notice_opens_closed_rolling_window(self):
        self.assertEqual(self.decide(), 'READY_CLOSED_PACE_WINDOW')
        self.client.json.assert_any_call(SOURCE_JOBS)

    def test_nightly_window_ignores_afternoon_source_repeats(self):
        self.assertEqual(self.decide(AT.replace(hour=8)), 'SKIP_SOURCE_NOTICE_OUTSIDE_NIGHT')
        self.client.json.assert_not_called()

    def _closed_result_notice(self):
        self.env['GITHUB_RUN_ATTEMPT'] = '1'
        self.event['action'] = 'keirin-gorical-pace-late-results-ready'
        self.event['client_payload']['day'] = '2026-12-02'
        self.source.update(path='.github/workflows/keirin-result-live.yml', event='workflow_dispatch',
                           display_title='KEIRIN official result observation', created_at='2026-12-02T14:59:00Z')
        writer = dict(name='Observe admitted results and publish each encrypted update', status='completed',
                      conclusion='success', started_at='2026-12-02T15:01:00Z', completed_at='2026-12-02T15:13:00Z')
        self.jobs = [dict(id=12, name='observe-results', run_id=11, run_attempt=1, head_sha=SOURCE_HEAD,
                          status='in_progress', started_at='2026-12-02T15:00:00Z', completed_at=None, steps=[writer])]
        row = dict(producer_run_id='11', producer_commit=SOURCE_HEAD, observed_at='2026-12-02T15:09:00Z')
        return datetime.fromisoformat('2026-12-03T00:19:00+09:00'), row

    def test_authenticated_late_result_wakes_the_existing_closed_rolling_window(self):
        at, row = self._closed_result_notice()
        checked = Mock(index={'results': {'slot': [row]}})
        with (patch.object(admission.official, 'fetch_partial_head', return_value=CURRENT_PIN) as fetch,
              patch.object(admission.official, 'RecordStore', return_value=checked) as store):
            self.assertEqual(self.decide(at - timedelta(seconds=1)), 'SKIP_SOURCE_NOTICE_OUTSIDE_NIGHT')
            self.assertEqual(self.decide(at.replace(hour=8, minute=0)), 'SKIP_SOURCE_NOTICE_OUTSIDE_NIGHT')
            self.client.json.assert_not_called()
            fetch.assert_not_called()
            self.assertEqual(self.decide(at), 'READY_CLOSED_PACE_WINDOW')
        fetch.assert_called_once_with(self.repo, with_ancestry=True)
        store.assert_called_once_with(self.repo, '2026-12-02', index_commit=CURRENT_PIN)
        checked.read_cipher.assert_called_once_with(row)
        self.assertEqual([call.args[0] for call in self.client.json.call_args_list],
                         [SOURCE_RUN, SOURCE_JOBS, admission.RUNS])

    def test_late_result_wake_requires_the_original_dispatch_and_writer(self):
        at, row = self._closed_result_notice()
        for case in ('receiver retry', 'wrong day', 'sender', 'workflow', 'failed writer', 'writer clock'):
            with self.subTest(case=case), patch.object(admission.official, 'fetch_partial_head') as fetch:
                self.setUp()
                self._closed_result_notice()
                if case == 'receiver retry':
                    self.env['GITHUB_RUN_ATTEMPT'] = '2'
                elif case == 'wrong day':
                    self.event['client_payload']['day'] = '2026-12-03'
                elif case == 'sender':
                    self.event['sender']['id'] = 10
                elif case == 'workflow':
                    self.source['path'] = '.github/workflows/other.yml'
                elif case == 'failed writer':
                    self.jobs[0]['steps'][0]['conclusion'] = 'failure'
                else:
                    self.jobs[0]['steps'][0]['completed_at'] = '2026-12-02T15:20:00Z'
                with self.assertRaises(ValueError):
                    self.decide(at)
                fetch.assert_not_called()

        self.setUp()
        self._closed_result_notice()
        stale = dict(row, observed_at='2026-12-02T14:59:59.999999Z')
        after_writer = dict(row, observed_at='2026-12-02T15:13:01Z')
        wrong_producer = dict(row, producer_run_id='12')
        empty = Mock(index={'results': {'slot': [stale, after_writer, wrong_producer]}})
        with (patch.object(admission.official, 'fetch_partial_head', return_value=CURRENT_PIN),
              patch.object(admission.official, 'RecordStore', return_value=empty)):
            self.assertEqual(self.decide(at), 'SKIP_NO_LATE_OFFICIAL_RESULT')
        empty.read_cipher.assert_not_called()
        self.assertNotIn(admission.RUNS, [call.args[0] for call in self.client.json.call_args_list])

        corrupt = Mock(index={'results': {'slot': [row]}})
        corrupt.read_cipher.side_effect = ValueError('fixture invalid ciphertext')
        with (patch.object(admission.official, 'fetch_partial_head', return_value=CURRENT_PIN),
              patch.object(admission.official, 'RecordStore', return_value=corrupt)):
            with self.assertRaises(ValueError):
                self.decide(at)
        corrupt.read_cipher.assert_called_once_with(row)
        self.assertNotIn(admission.RUNS, [call.args[0] for call in self.client.json.call_args_list])

    def test_wrong_day_sender_or_readback_cannot_open_calibration(self):
        for bad_field in ('day', 'sender', 'readback', 'attempt', 'readback_day'):
            with self.subTest(bad_field=bad_field):
                self.setUp()
                if bad_field == 'day':
                    self.event['client_payload']['day'] = '2026-12-02'
                elif bad_field == 'sender':
                    self.event['sender']['id'] = 1
                elif bad_field == 'readback':
                    self.jobs[1]['conclusion'] = 'failure'
                elif bad_field == 'attempt':
                    self.jobs[1]['run_attempt'] = 2
                else:
                    self.jobs[0]['completed_at'] = '2026-12-02T14:50:00Z'
                    self.jobs[1].update(started_at='2026-12-02T14:51:00Z', completed_at='2026-12-02T14:52:00Z')
                with self.assertRaises(ValueError):
                    self.decide()

    def test_official_score_recovery_reuses_the_authenticated_producer_only_in_its_window(self):
        from scripts import keirin_gorical_nightly_admission as nightly

        self.env['GITHUB_RUN_ATTEMPT'] = '1'
        self.event_path.write_text(json.dumps(self.event))
        for blocked in (AT.replace(hour=0, minute=18, second=59), AT.replace(hour=8, minute=0)):
            self.assertIsNone(nightly.admit_source(self.client, self.env, now=blocked))
        self.client.json.assert_not_called()
        delayed = AT.replace(hour=2, minute=48, second=42)
        admitted, proof = nightly.admit_source(self.client, self.env, now=delayed)
        self.assertEqual((admitted, proof['run_id'], proof['readback_job_id']), (delayed, 11, 13))
        self.client.json.assert_any_call(SOURCE_JOBS)
        self.jobs[1]['conclusion'] = 'failure'
        with self.assertRaises(ValueError):
            nightly.admit_source(self.client, self.env, now=AT)
        self.env['GITHUB_RUN_ATTEMPT'] = '2'
        self.client.reset_mock()
        self.assertIsNone(nightly.admit_source(self.client, self.env, now=AT))
        self.client.json.assert_not_called()

    def test_completed_rolling_verdict_suppresses_only_identical_history(self):
        self.priors = [{
            'id': 21, 'run_attempt': 1, 'event': 'workflow_dispatch', 'head_sha': HEAD,
            'head_branch': 'main', 'status': 'completed', 'conclusion': 'success',
            'created_at': '2026-12-02T16:00:00Z',
        }]
        verdict = {'report': {
            'kind': 'verdict', 'state': 'RETROSPECTIVE_REJECTED', 'missing_days': [],
            'fit_day': '2026-11-28', 'evaluation_days': ['2026-11-29', '2026-11-30', '2026-12-01', '2026-12-02'],
            'official_index_commit': OLD_PIN,
        }}
        with (patch.object(admission, 'read_pace_evidence', return_value=verdict) as authentic,
              patch.object(admission.official, 'fetch_partial_head', return_value=CURRENT_PIN),
              patch.object(admission.archive, '_cmd', side_effect=[
                  (0, 'same official history'), (0, 'same official history'),
                  (0, 'new historical revision'), (0, 'old historical revision'),
                  (0, ''),
                  (0, f'M\t{admission.archive.ROOT}/2026-12-02/history.json'),
              ]) as git):
            self.assertEqual(self.decide(), 'SKIP_IDENTICAL_CLOSED_PACE_WINDOW')
            self.assertEqual(self.decide(), 'READY_CLOSED_PACE_WINDOW')
        authentic.assert_called_with(self.client, '21', '1', HEAD)
        paths = git.call_args_list[0].args
        for prefix in (admission.official.ROOT, admission.archive.ROOT):
            self.assertIn(f'{prefix}/2026-11-21', paths)
            self.assertIn(f'{prefix}/2026-12-02', paths)
            self.assertNotIn(f'{prefix}/2026-12-03', paths)

    def test_fully_evaluated_coverage_hold_is_reused_only_for_the_same_official_input(self):
        self.priors = [dict(id=21, run_attempt=1, event='schedule', head_sha=HEAD, head_branch='main',
                            status='completed', conclusion='success', created_at='2026-12-02T16:00:00Z')]
        verdict = {'report': dict(
            kind='verdict', state='HELD_PAIRED_EVALUATION_COVERAGE', missing_days=[], fit_day='2026-11-28',
            evaluation_days=['2026-11-29', '2026-11-30', '2026-12-01', '2026-12-02'],
            official_index_commit=OLD_PIN, paired_races_upper_bound=98)}
        with (patch.object(admission, 'read_pace_evidence', return_value=verdict) as authentic,
              patch.object(admission.official, 'fetch_partial_head', return_value=CURRENT_PIN) as fetch,
              patch.object(admission, '_official_scope') as scope,
              patch.object(admission, '_only_late_result_appends', return_value=True) as append_only):
            scope.side_effect = ['equal closed history', 'equal closed history']
            self.assertEqual(self.decide(), 'SKIP_IDENTICAL_CLOSED_PACE_WINDOW')
            authentic.assert_called_with(self.client, '21', '1', HEAD)

            scope.side_effect = ['updated official history', 'old official history']
            self.assertEqual(self.decide(), 'READY_CLOSED_PACE_WINDOW')
            append_only.assert_not_called()

            scope.side_effect = None
            scope.return_value = 'equal closed history'
            for changed in ({'missing_days': ['2026-12-02']}, {'state': 'HELD_EVALUATION_DAYS'},
                            {'paired_races_upper_bound': None}, {'paired_races_upper_bound': 100},
                            {'paired_races_upper_bound': True}):
                with self.subTest(changed=changed):
                    authentic.return_value = {'report': dict(verdict['report'], **changed)}
                    fetch.reset_mock()
                    self.assertEqual(self.decide(), 'READY_CLOSED_PACE_WINDOW')
                    fetch.assert_not_called()

            old_report = {key: value for key, value in verdict['report'].items()
                          if key != 'paired_races_upper_bound'}
            authentic.return_value = {'report': old_report}
            self.assertEqual(self.decide(), 'READY_CLOSED_PACE_WINDOW')
            fetch.assert_not_called()

    def test_cross_release_only_reuses_bound_with_exact_authenticated_scope_and_compatibility(self):
        self.env['GITHUB_EVENT_NAME'] = 'schedule'
        self.priors = [dict(id=21, run_attempt=1, event='schedule', head_sha=SOURCE_HEAD, head_branch='main',
                            status='completed', conclusion='success', created_at='2026-12-02T16:00:00Z')]
        report = dict(kind='verdict', state='HELD_PAIRED_EVALUATION_COVERAGE', missing_days=[], fit_day='2026-11-28',
                      evaluation_days=['2026-11-29', '2026-11-30', '2026-12-01', '2026-12-02'],
                      official_index_commit=OLD_PIN, paired_races_upper_bound=98)
        with (patch.object(admission, 'read_pace_evidence', return_value={'report': report}) as evidence,
              patch.object(admission.official, 'fetch_partial_head', return_value=CURRENT_PIN) as fetch,
              patch.object(admission, '_official_scope', return_value='same official tree') as scope,
              patch.object(admission, '_coverage_releases_compatible', return_value=True) as compatible,
              patch.object(admission, '_only_late_result_appends') as late):
            self.assertEqual(self.decide(), 'SKIP_IDENTICAL_CLOSED_PACE_WINDOW')
            evidence.assert_called_once_with(self.client, '21', '1', SOURCE_HEAD)
            compatible.assert_called_once_with(self.repo, SOURCE_HEAD, HEAD)

            compatible.reset_mock()
            scope.side_effect = ['updated official history', 'old official history']
            self.assertEqual(self.decide(), admission.READY)
            compatible.assert_not_called()
            late.assert_not_called()

            scope.side_effect = None
            compatible.return_value = False
            self.assertEqual(self.decide(), admission.READY)
            compatible.side_effect = ValueError
            self.assertEqual(self.decide(), admission.READY_UNVERIFIED)

            for change in ({'paired_races_upper_bound': 100}, {'state': 'RETROSPECTIVE_REJECTED'},
                           {'state': 'FUTURE_VALIDATION_REQUIRED'}, {'missing_days': ['2026-12-02']},
                           {'fit_day': '2026-11-27'}, {'evaluation_days': []}):
                with self.subTest(change=change):
                    evidence.return_value = {'report': dict(report, **change)}
                    fetch.reset_mock()
                    self.assertEqual(self.decide(), admission.READY)
                    fetch.assert_not_called()

    def test_release_compatibility_uses_actual_git_objects_and_rejects_unknown_paths(self):
        def git(repo, *args):
            return subprocess.run(['git', *args], cwd=repo, check=True, text=True,
                                  capture_output=True).stdout.strip()

        def commit(path, text):
            target = self.repo / path
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_text(text)
            git(self.repo, 'add', path)
            git(self.repo, 'commit', '-qm', path)
            return git(self.repo, 'rev-parse', 'HEAD')

        git(self.repo, 'init', '-q')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        old = commit('race_ai/gorical/model.py', 'first')
        commit('tests/test_unrelated.py', 'tests')
        commit('.github/workflows/keirin-gorical-research.yml', 'research workflow')
        isolated = commit('race_ai/gorical/retained_mens_rider_venue.py', 'isolated research')
        current = commit('race_ai/gorical/model.py', 'second')
        self.assertTrue(admission._coverage_releases_compatible(self.repo, old, isolated))
        self.assertFalse(admission._coverage_releases_compatible(self.repo, old, current))
        self.assertFalse(admission._coverage_releases_compatible(self.repo, current, old))
        self.assertFalse(admission._coverage_releases_compatible(self.repo, '0' * 40, current))
        other_evidence = commit('docs/evidence/gorical-611/model.json', '{}')
        self.assertFalse(admission._coverage_releases_compatible(self.repo, current, other_evidence))

        # CI's shallow checkout can restore just the required ancestor.
        shallow = self.repo / 'shallow'
        git(self.repo, 'clone', '-q', '--depth=1', self.repo.as_uri(), str(shallow))
        self.assertEqual(git(shallow, 'rev-parse', '--is-shallow-repository'), 'true')
        with patch.object(admission, 'RELEASE_REMOTE', self.repo.as_uri()):
            self.assertTrue(admission._coverage_releases_compatible(shallow, old, isolated))
        self.assertEqual(git(shallow, 'rev-parse', 'HEAD'), other_evidence)

    def test_protected_editorial_registration_release_is_isolated(self):
        repo = Path(__file__).resolve().parents[1]
        if any(admission.archive._cmd(repo, 'cat-file', '-e', sha + '^{commit}', okay=True)[0]
               for sha in (EDITORIAL_BEFORE, EDITORIAL_AFTER)):
            self.skipTest('protected historical revision objects absent')
        self.assertTrue(admission._coverage_releases_compatible(repo, EDITORIAL_BEFORE, EDITORIAL_AFTER))

    def test_measured_release_pair_with_shared_runtime_changes_remains_compute(self):
        repo = Path(__file__).resolve().parents[1]
        if any(admission.archive._cmd(repo, 'cat-file', '-e', sha + '^{commit}', okay=True)[0]
               for sha in (MEASURED_BEFORE, MEASURED_AFTER)):
            self.skipTest('protected historical revision objects absent')
        self.assertFalse(admission._coverage_releases_compatible(repo, MEASURED_BEFORE, MEASURED_AFTER))

    def test_closed_rolling_window_reuses_only_proven_post_cutoff_appends(self):
        self.env['GITHUB_EVENT_NAME'] = 'schedule'
        self.priors = [dict(id=21, run_attempt=1, event='schedule', head_sha=HEAD, head_branch='main',
                            status='completed', conclusion='success', created_at='2026-12-02T16:00:00Z')]
        day = '2026-12-02'
        verdict = {'report': dict(kind='verdict', state='RETROSPECTIVE_REJECTED', missing_days=[],
                                  fit_day='2026-11-28', evaluation_days=['2026-11-29', '2026-11-30', '2026-12-01', day],
                                  official_index_commit=OLD_PIN)}
        root = f'{admission.official.ROOT}/{day}'
        previous = dict(observed_at='2026-12-02T14:42:00Z', evidence_sha256='e' * 64)
        at_boundary = dict(observed_at='2026-12-02T15:00:00Z', evidence_sha256='f' * 64)
        late = dict(observed_at='2026-12-02T15:29:00Z', evidence_sha256='1' * 64)
        before = dict(at_boundary, observed_at=(datetime.fromisoformat(at_boundary['observed_at']) -
                                               timedelta(microseconds=1)).isoformat())
        existing = dict(originals={'race': {'source': 'current'}}, registry=None, results={'race': [previous]})
        diff = f'M\t{root}/index.json\nA\t{root}/{"f" * 64}.sealed.json\nA\t{root}/{"1" * 64}.sealed.json'
        for title, revised, changes, expected in (
                ('strict midnight boundary and later result', dict(existing, results={'race': [previous, at_boundary, late]}),
                 diff, 'SKIP_IDENTICAL_CLOSED_PACE_WINDOW'),
                ('correction admissible at the closed boundary', dict(existing, results={'race': [previous, before, late]}),
                 diff, 'READY_CLOSED_PACE_WINDOW'),
                ('existing result replaced', dict(existing, results={'race': [at_boundary, late]}),
                 diff, 'READY_CLOSED_PACE_WINDOW'),
                ('original changed', dict(existing, originals={'race': {'source': 'changed'}},
                                          results={'race': [previous, at_boundary, late]}),
                 diff, 'READY_CLOSED_PACE_WINDOW'),
                ('unaccounted change', dict(existing, results={'race': [previous, at_boundary, late]}),
                 diff + f'\nM\t{root}/old-cipher.sealed.json', 'READY_CLOSED_PACE_WINDOW'),
                ('legacy history changed', dict(existing, results={'race': [previous, at_boundary, late]}),
                 diff + f'\nM\t{admission.archive.ROOT}/{day}/index.json', 'READY_CLOSED_PACE_WINDOW'),
                ('one evidence path reused', dict(existing, results={'race': [previous, at_boundary, late, late]}),
                 diff, 'READY_CLOSED_PACE_WINDOW'),
        ):
            latest_store = Mock(index=revised)
            with (self.subTest(title=title), patch.object(admission, 'read_pace_evidence', return_value=verdict),
                  patch.object(admission.official, 'fetch_partial_head', return_value=CURRENT_PIN),
                  patch.object(admission.official, 'RecordStore', side_effect=[
                      Mock(index=existing), latest_store]) as store,
                  patch.object(admission.archive, '_cmd', side_effect=[
                      (0, 'latest tree'), (0, 'retained tree'), (0, ''), (0, changes)])):
                self.assertEqual(self.decide(), expected)
                if expected.startswith('SKIP'):
                    self.assertEqual([call.kwargs['index_commit'] for call in store.call_args_list],
                                     [OLD_PIN, CURRENT_PIN])
                    self.assertEqual([call.args[0] for call in latest_store.read_cipher.call_args_list],
                                     [at_boundary, late])
                else:
                    latest_store.read_cipher.assert_not_called()

        unreadable = Mock(index=dict(existing, results={'race': [previous, at_boundary, late]}))
        unreadable.read_cipher.side_effect = ValueError('fixture bad cipher')
        with (patch.object(admission, 'read_pace_evidence', return_value=verdict),
              patch.object(admission.official, 'fetch_partial_head', return_value=CURRENT_PIN),
              patch.object(admission.official, 'RecordStore', side_effect=[Mock(index=existing), unreadable]),
              patch.object(admission.archive, '_cmd', side_effect=[
                  (0, 'latest tree'), (0, 'retained tree'), (0, ''), (0, diff)])):
            self.assertEqual(self.decide(), 'READY_CLOSED_PACE_WINDOW_HISTORY_UNVERIFIED')

    def test_incomplete_prior_run_does_not_cause_automatic_skip(self):
        self.priors = [{
            'id': 21, 'run_attempt': 1, 'event': 'schedule', 'head_sha': HEAD,
            'head_branch': 'main', 'status': 'completed', 'conclusion': 'success',
            'created_at': '2026-12-02T16:00:00Z',
        }]
        self.env['GITHUB_EVENT_NAME'] = 'schedule'
        result = {'report': {'kind': 'preflight', 'state': 'READY_FOR_AUTHENTICATED_FIT'}}
        with patch.object(admission, 'read_pace_evidence', return_value=result):
            self.assertEqual(self.decide(), 'READY_CLOSED_PACE_WINDOW')
        self.client.json.assert_called_once_with(admission.RUNS)

    def test_unavailable_optional_history_does_not_cancel_authorized_calibration(self):
        self.env['GITHUB_EVENT_NAME'] = 'schedule'
        self.client.json.side_effect = OSError()
        self.assertEqual(self.decide(), 'READY_CLOSED_PACE_WINDOW_HISTORY_UNVERIFIED')

    def test_malformed_prior_evidence_does_not_cancel_a_verified_source_notice(self):
        self.priors = [{
            'id': 21, 'run_attempt': 1, 'event': 'schedule', 'head_sha': HEAD,
            'head_branch': 'main', 'status': 'completed', 'conclusion': 'success',
            'created_at': '2026-12-02T16:00:00Z',
        }]
        with patch.object(admission, 'read_pace_evidence', side_effect=ValueError):
            self.assertEqual(self.decide(), 'READY_CLOSED_PACE_WINDOW_HISTORY_UNVERIFIED')

    def test_automatic_history_limits_checks_to_most_recent_comparable_runs(self):
        self.priors = [{
            'id': 21 + minute, 'run_attempt': 1, 'event': 'schedule', 'head_sha': HEAD,
            'head_branch': 'main', 'status': 'completed', 'conclusion': 'success',
            'created_at': f'2026-12-02T16:{minute:02d}:00Z',
        } for minute in range(10)]
        self.env['GITHUB_EVENT_NAME'] = 'schedule'
        with patch.object(admission, 'read_pace_evidence', return_value=None) as proof:
            self.assertEqual(self.decide(AT.replace(minute=10)), 'READY_CLOSED_PACE_WINDOW')
        self.assertEqual([item.args[1] for item in proof.call_args_list],
                         ['30', '29', '28', '27', '26', '25', '24', '23'])

    def test_client_allows_only_the_exact_new_history_query(self):
        opener = Mock(side_effect=OSError)
        client = GitHubEvidenceClient(token='', open_request=opener)
        with self.assertRaisesRegex(ValueError, 'GITHUB_EVIDENCE_UNAVAILABLE'):
            client.json(admission.RUNS)
        self.assertEqual(opener.call_args.args[0].method, 'GET')
        with self.assertRaisesRegex(ValueError, 'GITHUB_EVIDENCE_PATH_NOT_ALLOWED'):
            client.json(admission.RUNS.replace('/runs?', '/runs?branch=topic&'))
        opener.assert_called_once()

    def test_protected_entry_point_publishes_gate_output_only_after_authorization(self):
        self.event_path.write_text(json.dumps(self.event))
        target = self.repo / 'github-output'
        env = dict(admission.RUNTIME, **self.env, GITHUB_TOKEN='fixture',
                   GITHUB_WORKSPACE=str(self.repo), GITHUB_OUTPUT=str(target))
        with (patch.dict(os.environ, env, clear=True),
              patch.object(admission, 'datetime') as run_clock,
              patch.object(admission, 'GitHubEvidenceClient', return_value=self.client),
              patch.object(admission.archive, '_cmd', return_value=(0, HEAD)),
              redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO())):
            run_clock.now.return_value = AT
            self.assertEqual(admission.main(), 0)
            os.environ['GITHUB_REF_PROTECTED'] = 'false'
            self.assertEqual(admission.main(), 2)
        self.assertEqual(target.read_text(), 'ready=true\n')
        self.assertEqual(stdout.getvalue(), 'READY_CLOSED_PACE_WINDOW\n')
