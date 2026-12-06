from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from race_ai.gorical import certified_history_auto as auto
from research.chatgpt_dt_r1.policy import clock, digest
from scripts import keirin_gorical_certified_history_auto_score as runner
from scripts.keirin_gorical_score import _publish_registered_history_score


PIN, LATER = 'b' * 40, 'c' * 40
FIRST, LAST = '202612068610', '202612068611'
CLOCK = '2026-12-06T17:10:00+09:00'
DATED_CLOCK = '2026-12-07T20:00:00+09:00'
DATED_CAPTURE = auto.CaptureEnrollment(auto.DATED_DAY, auto.DATED_LAST_CUTOFF, auto.DATED_REGISTRATION_SHA,
                                       auto.DATED_TARGET_ARCHIVE, '42', '1' * 40, '2' * 64, auto.DATED_JOB, '3' * 64)


class CertifiedHistoryAutoTests(TestCase):
    def setUp(self):
        originals = {
            FIRST: dict(cutoff_at='2026-12-06T15:12:00+09:00', evidence_sha256='1' * 64),
            LAST: dict(cutoff_at='2026-12-06T16:52:00+09:00', evidence_sha256='2' * 64),
        }
        self.scope = (dict(day=auto.DAY), auto.REGISTRATION_SHA, SimpleNamespace(repo='.'),
                      deepcopy(originals), clock('2026-12-06T14:57:00+09:00'))
        self.current = dict(day_jst=auto.DAY, originals=originals, results={})
        for stub in (
            patch.object(auto, '_read_scope', return_value=self.scope),
            patch.object(auto, 'archive_ancestor', return_value=True),
            patch.object(auto.records, 'RecordStore', side_effect=self.store_for),
        ):
            stub.start()
            self.addCleanup(stub.stop)

    def store_for(self, _repo, _day, *, index_commit, reuse_owner_key):
        return SimpleNamespace(index=self.current, repo='.', head=index_commit)

    def offer(self, race, observed_at='2026-12-06T17:02:00+09:00', revision='3'):
        self.current['results'].setdefault(race, []).append(dict(
            observed_at=observed_at, evidence_sha256=revision * 64))

    def plan(self, index=PIN, at=CLOCK):
        return auto.plan_registered_history_score('.', index, at=clock(at))

    def test_no_work_at_last_cutoff_and_no_replay_with_zero_visible_results(self):
        self.offer(FIRST)
        self.assertIsNone(self.plan(at='2026-12-06T16:52:00+09:00'))
        auto._read_scope.assert_not_called()
        self.assertIsNone(self.plan(at='2026-12-06T17:02:00+09:00'))

    def test_partial_scope_is_admitted_and_only_changes_when_registered_inputs_change(self):
        self.offer(FIRST)
        first = self.plan()
        self.assertEqual(first['ready_races'], 1)
        self.offer('202612068612')
        self.assertEqual(self.plan(index=LATER)['result_set_sha256'], first['result_set_sha256'])
        self.offer(LAST, revision='4')
        final = self.plan(index=LATER)
        self.assertEqual(final['ready_races'], 2)
        self.assertNotEqual(final['result_set_sha256'], first['result_set_sha256'])
        self.offer(LAST, observed_at='2026-12-06T17:03:00+09:00', revision='5')
        self.assertNotEqual(self.plan(index=LATER)['result_set_sha256'], final['result_set_sha256'])

    def test_archived_originals_and_strict_post_cutoff_are_required(self):
        self.offer(FIRST, observed_at='2026-12-06T15:12:00+09:00')
        self.offer(LAST)
        self.current['originals'][LAST]['evidence_sha256'] = 'f' * 64
        self.assertIsNone(self.plan())
        auto.archive_ancestor.return_value = False
        with self.assertRaisesRegex(ValueError, 'ARCHIVE_LINEAGE'):
            self.plan()

    def test_request_revalidated_and_new_eligible_revisions_selected(self):
        self.offer(FIRST)
        original = self.plan()
        with self.assertRaisesRegex(ValueError, 'OFFICIAL_REQUEST'):
            auto.checked_history_request('.', original | {'ready_races': False},
                                         archive_tip=PIN, now=clock(CLOCK))
        pinned = deepcopy(self.current)
        self.offer(LAST, revision='4')
        new = self.current

        def load(_repo, _day, *, index_commit, reuse_owner_key):
            return SimpleNamespace(index=pinned if index_commit == PIN else new, repo='.', head=index_commit)

        with patch.object(auto.records, 'RecordStore', side_effect=load):
            selected = auto.checked_history_request('.', original, archive_tip=LATER, now=clock(CLOCK))
        self.assertEqual(selected['result_archive_commit'], LATER)
        self.assertEqual(selected['ready_races'], 2)

    def test_existing_official_wakes_make_one_request_and_reuse_verified_scope(self):
        self.offer(FIRST)
        expected = self.plan()
        with (
            TemporaryDirectory() as directory,
            patch.object(auto, 'find_retained_history_score', return_value=None) as reuse,
            redirect_stdout(StringIO()),
        ):
            output = Path(directory) / 'github-output'
            for event in auto.EVENTS:
                output.unlink(missing_ok=True)
                with patch.dict(os.environ, dict(GITHUB_OUTPUT=str(output), GITHUB_EVENT_NAME=event,
                                                 GITHUB_JOB='official-score')):
                    _publish_registered_history_score('.', PIN, (auto.DAY,), clock(CLOCK), b'fixture')
                    key, payload = output.read_text().split('=', 1)
                    self.assertEqual((key, json.loads(payload)), ('registered_history_request', expected))
                    output.unlink()
                    reuse.return_value = {'retained_result_archive_commit': PIN, 'retained_run_id': 1234}
                    _publish_registered_history_score('.', PIN, (auto.DAY,), clock(CLOCK), b'fixture')
                    self.assertFalse(output.exists())
                    reuse.return_value = None
            with patch.dict(os.environ, dict(GITHUB_OUTPUT=str(output), GITHUB_EVENT_NAME='workflow_dispatch',
                                             GITHUB_JOB='official-score')):
                _publish_registered_history_score('.', PIN, (auto.DAY,), clock(CLOCK), b'fixture')
            self.assertFalse(output.exists())

    def test_one_result_is_scored_from_pinned_time_and_metrics_are_sealed(self):
        self.offer(FIRST)
        request = self.plan()
        exact = dict(capture_evidence_sha256=auto.CAPTURE_EVIDENCE, result_archive_commit=PIN,
                     state='PARTIAL_OFFICIAL_MATCHES', counts=dict(scored=1, captured=2),
                     metrics={'fixture': {'hit1': 1}}, evidence_sha256='f' * 64)
        capture = dict(evidence_sha256=auto.CAPTURE_EVIDENCE, counts=dict(source_held=0))
        with (
            TemporaryDirectory() as output,
            patch.object(runner, '_now', return_value=clock(CLOCK)),
            patch.object(runner.records, 'fetch_partial_head', return_value=PIN),
            patch.object(auto, 'find_retained_history_score', return_value=None),
            patch.object(runner, 'verify_completed_capture', return_value=({}, capture, b'fixture')),
            patch.object(runner, 'score_captured_history', return_value=exact) as score,
            patch.object(runner, 'seal_score_metrics', return_value=b'sealed') as seal,
            patch.object(runner, 'open_score_metrics', return_value=exact),
        ):
            receipt = runner._run('.', request, Path(output), b'key', Mock(), code='d' * 40, run_id='1234')
            self.assertEqual(score.call_args.kwargs['as_of'], clock(request['as_of']))
            self.assertEqual(seal.call_args.kwargs['metrics'], exact)
            self.assertEqual(json.loads((Path(output) / auto.RECEIPT).read_bytes()), receipt)
            self.assertNotIn('metrics', receipt)
            self.assertEqual((Path(output) / auto.METRICS).read_bytes(), b'sealed')

    def test_only_a_successful_protected_job_with_matching_zip_and_outcome_can_be_reused(self):
        self.offer(FIRST)
        request = self.plan()
        started, ended = '2026-12-06T08:10:01Z', '2026-12-06T08:10:09Z'
        repo = dict(id=1416489937, full_name='haji84/RACE-AI')
        head = 'd' * 40
        run = dict(id=1234, head_sha=head, head_branch='main', path=auto.WORKFLOW, run_attempt=1,
                   status='completed', event='repository_dispatch', repository=repo, head_repository=repo,
                   url='https://api.github.com/repos/haji84/RACE-AI/actions/runs/1234')
        common = dict(status='completed', conclusion='success', started_at=started, completed_at=ended)
        job = dict(common, id=4321, name=auto.JOB, run_id=run['id'], run_url=run['url'], head_sha=head,
                   head_branch='main', run_attempt=1, steps=[dict(common, name=auto._SCORE_STEP,
                   completed_at='2026-12-06T08:10:02Z'), dict(common, name=auto._UPLOAD_STEP,
                   started_at='2026-12-06T08:10:03Z')])

        def artifact_for(counts, scope, enrollment=auto.LEGACY_CAPTURE):
            dated = enrollment.dated_bindings()
            supplemental = dict(paired_metrics_published=False, eligible_for_promotion=False) if dated else {}
            exact = dict(capture_evidence_sha256=enrollment.capture_evidence, counts=counts,
                         result_archive_commit=PIN, **dated, **supplemental)
            exact['evidence_sha256'] = digest(exact)
            public = dict(schema=auto.SCHEMA, day=enrollment.day, result_set_sha256=scope,
                          code_sha=head, run_id=str(run['id']), counts=exact['counts'],
                          capture_evidence_sha256=enrollment.capture_evidence, result_archive_commit=PIN,
                          outcomes_sha256=exact['evidence_sha256'], **dated, **supplemental)
            sealed = b'fixture-cipher'
            receipt = dict(public, evidence_sha256=digest(public), metrics_cipher_sha256=sha256(sealed).hexdigest())
            buffer = BytesIO()
            with ZipFile(buffer, 'w') as bundle:
                bundle.writestr(auto.RECEIPT, json.dumps(receipt))
                bundle.writestr(auto.METRICS, sealed)
            wire = buffer.getvalue()
            artifact = dict(id=5432, expired=False, name=auto.ARTIFACT_PREFIX + scope,
                            size_in_bytes=len(wire), created_at='2026-12-06T08:10:06Z',
                            digest='sha256:' + sha256(wire).hexdigest(), workflow_run={
                                'id': run['id'], 'head_sha': head, 'head_branch': 'main',
                                'repository_id': repo['id'], 'head_repository_id': repo['id'],
                            })
            return artifact, wire, exact

        artifact, wire, exact = artifact_for(dict(scored=1), request['result_set_sha256'])
        client = Mock()
        client._read.return_value = wire
        for parent, candidate, should_reuse in (
                (run, job, True), (dict(run, status='in_progress'), job, True),
                (run, dict(job, conclusion='failure'), False)):
            with (self.subTest(parent=parent['status'], job=candidate['conclusion']),
                  patch.object(auto, 'open_score_metrics', return_value=exact)):
                client.json.side_effect = [dict(artifacts=[artifact], total_count=1), parent,
                                           dict(jobs=[candidate], total_count=1)]
                reused = auto.find_retained_history_score(client, request, b'key')
                self.assertEqual(reused is not None, should_reuse)
        client.json.side_effect = [dict(artifacts=[artifact | {'digest': 'sha256:' + '0' * 64}], total_count=1),
                                   run, dict(jobs=[job], total_count=1)]
        self.assertIsNone(auto.find_retained_history_score(client, request, b'key'))


        self.offer(LAST, revision='4')
        request = self.plan()
        for counts, should_reuse in (
                (dict(scored=1, result_nonnormal_held=1), True),
                (dict(scored=1, result_unverified_held=1), False),
                (dict(scored=1, result_nonnormal_held=0, result_unverified_held=1), False),
                (dict(scored=1, result_nonnormal_held=1, result_unverified_held=1), False),
                (dict(scored=1, result_nonnormal_held=True), False),
                (dict(scored=2, result_nonnormal_held=-1), False)):
            with self.subTest(counts=counts):
                artifact, wire, exact = artifact_for(counts, request['result_set_sha256'])
                client._read.return_value = wire
                client.json.side_effect = [dict(artifacts=[artifact], total_count=1), run,
                                           dict(jobs=[job], total_count=1)]
                with patch.object(auto, 'open_score_metrics', return_value=exact):
                    reused = auto.find_retained_history_score(client, request, b'key')
                self.assertEqual(reused is not None, should_reuse)

        # Dated captures can have a permanently absent frozen arm and a nonnormal official
        # finish. The same scope is complete even though it is below the publication floor.
        request = dict(request, ready_races=3, result_set_sha256='a' * 64)
        counts = dict(registered=4, captured=3, source_held=1, scored=1, result_nonnormal_held=1)
        dated_job = dict(job, name=auto.DATED_JOB)
        for candidate, enrollment, held, stable in (
                (dated_job, DATED_CAPTURE, {}, True),
                (job, DATED_CAPTURE, {}, False),
                (dated_job, replace(DATED_CAPTURE, attestation_sha256='a' * 64), {}, False),
                (dated_job, DATED_CAPTURE, {'original_changed_held': 1}, False)):
            artifact, wire, exact = artifact_for(counts | held, request['result_set_sha256'], DATED_CAPTURE)
            client._read.return_value = wire
            client.json.side_effect = [dict(artifacts=[artifact], total_count=1), run,
                                       dict(jobs=[candidate], total_count=1)]
            with patch.object(auto, 'open_score_metrics', return_value=exact):
                self.assertEqual(auto.find_retained_history_score(
                    client, request, b'key', enrollment=enrollment) is not None, stable)

    def test_dated_manifest_is_inert_until_exact_pins_are_supplied(self):
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            self.assertIsNone(auto.read_dated_capture_pin(repo))
            report = dict(schema=auto.DATED_PIN_SCHEMA, day=auto.DATED_DAY,
                          registration_sha256=auto.DATED_REGISTRATION_SHA,
                          target_archive_commit=auto.DATED_TARGET_ARCHIVE,
                          run_id='42', code_sha='1' * 40, captured_evidence_sha256='2' * 64,
                          server_attestation_sha256='3' * 64)
            path = repo / auto.DATED_PIN_PATH
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(report))
            enrollment = auto.read_dated_capture_pin(repo)
            self.assertEqual((enrollment.day, enrollment.run_id, enrollment.attestation_sha256),
                             (auto.DATED_DAY, '42', '3' * 64))
            for broken in ({'registration_sha256': auto.REGISTRATION_SHA},
                           {'target_archive_commit': auto.TARGET_ARCHIVE},
                           {'run_id': '042'}, {'server_attestation_sha256': 'x' * 64},
                           {'unreviewed_field': True}):
                path.write_text(json.dumps(report | broken))
                with self.subTest(broken=broken), self.assertRaises(ValueError):
                    auto.read_dated_capture_pin(repo)

    def test_dated_and_legacy_requests_are_separate_and_missing_pin_keeps_legacy(self):
        self.offer(FIRST)
        legacy_scope = self.scope
        race = '202612078110'
        originals = {race: dict(cutoff_at=auto.DATED_LAST_CUTOFF, evidence_sha256='5' * 64)}
        dated_index = dict(originals=originals, results={race: [dict(observed_at='2026-12-07T19:40:00+09:00')]})
        dated_scope = (dict(day=auto.DATED_DAY), auto.DATED_REGISTRATION_SHA, SimpleNamespace(repo='.'),
                       deepcopy(originals), clock('2026-12-07T15:35:00+09:00'))

        def load(_repo, day, *, index_commit, reuse_owner_key):
            return SimpleNamespace(index=dated_index if day == auto.DATED_DAY else self.current, repo='.')

        def scope(_repo, pin, *, fetch_index):
            return dated_scope if pin == auto.DATED_TARGET_ARCHIVE else legacy_scope

        with (TemporaryDirectory() as directory,
              patch.object(auto, 'read_dated_capture_pin', return_value=DATED_CAPTURE) as pin,
              patch.object(auto, 'find_retained_history_score', return_value=None),
              patch.object(auto, '_read_scope', side_effect=scope),
              patch.object(auto.records, 'RecordStore', side_effect=load)):
            output = Path(directory) / 'github-output'
            with patch.dict(os.environ, dict(GITHUB_OUTPUT=str(output), GITHUB_EVENT_NAME='schedule',
                                             GITHUB_JOB='official-score')):
                days = (auto.DAY, auto.DATED_DAY)
                _publish_registered_history_score('.', PIN, days, clock(DATED_CLOCK), b'key')
                requests = {key: json.loads(value) for key, value in (
                    line.split('=', 1) for line in output.read_text().splitlines())}
                self.assertEqual(set(requests), {'registered_history_request', 'dated_venue_history_request'})
                old = requests['registered_history_request']
                new = requests['dated_venue_history_request']
                self.assertNotEqual(old['result_set_sha256'], new['result_set_sha256'])
                with self.assertRaisesRegex(ValueError, 'OFFICIAL_REQUEST'):
                    auto.checked_history_request('.', old, archive_tip=PIN, now=clock(DATED_CLOCK),
                                                 enrollment=DATED_CAPTURE)
                pinned = deepcopy(dated_index)
                dated_index['results'][race].append(dict(observed_at='2026-12-07T19:55:00+09:00'))
                with patch.object(auto.records, 'RecordStore', side_effect=lambda *args, index_commit, **kwargs:
                                  SimpleNamespace(index=pinned if index_commit == PIN else dated_index, repo='.')):
                    latest = auto.checked_history_request('.', new, archive_tip=LATER, now=clock(DATED_CLOCK),
                                                          enrollment=DATED_CAPTURE)
                self.assertNotEqual(new['result_set_sha256'], latest['result_set_sha256'])
                self.assertEqual(latest['result_archive_commit'], LATER)
                output.unlink()
                pin.return_value = None
                _publish_registered_history_score('.', PIN, days, clock(DATED_CLOCK), b'key')
                self.assertTrue(output.read_text().startswith('registered_history_request='))
                self.assertNotIn('dated_venue_history_request=', output.read_text())

    def test_dated_score_verifies_capture_and_releases_metrics_only_from_five_matched_races(self):
        dated = DATED_CAPTURE.dated_bindings()
        current = dict(result_set_sha256='5' * 64, as_of=DATED_CLOCK, ready_races=6)
        capture = dict(evidence_sha256=DATED_CAPTURE.capture_evidence, counts=dict(source_held=2))
        for scored in (4, 5):
            public = scored >= 5
            exact = dict(capture_evidence_sha256=DATED_CAPTURE.capture_evidence, result_archive_commit=PIN,
                         state='PARTIAL_OFFICIAL_MATCHES', counts=dict(scored=scored, captured=8, source_held=2),
                         paired_metrics_published=public, metrics={'paired': True} if public else {},
                         evidence_sha256='f' * 64, **dated)
            if public:
                exact['paired_hit1'] = dict(gains=1, losses=0)
            with (self.subTest(scored=scored), TemporaryDirectory() as output,
                  patch.object(runner, '_now', return_value=clock(DATED_CLOCK)),
                  patch.object(runner.records, 'fetch_partial_head', return_value=PIN),
                  patch.object(auto, 'checked_history_request', return_value=current),
                  patch.object(auto, 'find_retained_history_score', return_value=None),
                  patch.object(runner, 'verify_completed_capture', return_value=(
                      dict(evidence_sha256=DATED_CAPTURE.attestation_sha256), capture, b'fixture')) as verified,
                  patch.object(runner, 'score_captured_history', return_value=exact) as score,
                  patch.object(runner, 'seal_score_metrics', return_value=b'sealed'),
                  patch.object(runner, 'open_score_metrics', return_value=exact)):
                client = Mock()
                receipt = runner._run('.', {}, Path(output), b'key', client, code='d' * 40, run_id='1234',
                                      enrollment=DATED_CAPTURE)
                verified.assert_called_once_with('.', client, DATED_CAPTURE.run_id, DATED_CAPTURE.code_sha,
                                                 target_commit=DATED_CAPTURE.target_archive)
                self.assertEqual(receipt['paired_metrics_published'], public)
                self.assertEqual('metrics' in receipt, public)
                self.assertEqual('paired_hit1' in receipt, public)
                self.assertFalse(receipt['eligible_for_promotion'])
                verified.return_value = (dict(evidence_sha256='9' * 64), capture, b'fixture')
                score.reset_mock()
                with self.assertRaisesRegex(ValueError, 'CAPTURE_MISMATCH'):
                    runner._run('.', {}, Path(output), b'key', client, code='d' * 40, run_id='1234',
                                enrollment=DATED_CAPTURE)
                score.assert_not_called()
