from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZIP_DEFLATED

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai.gorical import line_contest_study as contest_study, line_hold_archive as store
from research.chatgpt_dt_r1.policy import digest
from scripts import keirin_gorical_line_hold_shadow as shadow
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY
from tests.test_gorical_origin import HEAD, RUN_ID
from tests.test_keirin_github_origin_evidence import API, archive_bytes, evidence_fixture, report_bytes
from tests.test_keirin_nationwide_cipher_history import git
from tests import test_gorical_freeze as freeze_test


DAY = '2026-11-18'
SLOT = 'b' * 64


class LineHoldArchiveTests(TestCase):
    @classmethod
    def setUpClass(cls):
        freeze_test.GoricalFreezeTests.setUpClass()
        cls.owner = freeze_test.GoricalFreezeTests

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        work = Path(folder.name)
        backing = work / 'archive.git'
        git(work, 'init', '--bare', '-b', archive.BRANCH, str(backing))
        self.repo = work / 'reader'
        git(work, 'clone', str(backing), str(self.repo))
        git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '--allow-empty', '-m', 'Fixture archive')
        git(self.repo, 'push', 'origin', f'HEAD:refs/heads/{archive.BRANCH}')
        self.source_pin = git(self.repo, 'rev-parse', 'HEAD')
        key_path = self.repo / OWNER_PUBLIC_KEY
        key_path.parent.mkdir(parents=True)
        key_path.write_bytes(self.owner.public)
        key_pin = patch.object(shadow.codec.storage, 'PINNED_OWNER_SPKI_SHA256', self.owner.pin)
        key_pin.start()
        self.addCleanup(key_pin.stop)

    def packets(self, run=RUN_ID, *, slots=None, timely=True, source_pin=None, contest=False):
        producer, readback = evidence_fixture()
        attestation = deepcopy(readback)
        attestation['job'].update(id=1003, url=API + '/actions/jobs/1003', runner_id=10003, name='attest',
                                  started_at=f'{DAY}T01:04:10Z', completed_at=f'{DAY}T01:05:00Z')
        attestation['artifact'].update(id=2003, url=API + '/actions/artifacts/2003',
                                       archive_download_url=API + '/actions/artifacts/2003/zip',
                                       name=f'gorical-line-hold-origin-{run}', created_at=f'{DAY}T01:04:50Z')
        for packet in (producer, readback, attestation):
            packet['run'].update(id=run, url=f'{API}/actions/runs/{run}', path=shadow.WORKFLOW, event='workflow_dispatch')
            packet['job'].update(run_id=run, run_url=packet['run']['url'])
            packet['artifact']['workflow_run']['id'] = run
        rows = [dict(slot_sha256=slot, cutoff_at=f'{DAY}T01:{30 if timely else 18}:00+00:00')
                for slot in (slots or [SLOT])]
        prepared = dict(schema=shadow.replay.PREPARED_SCHEMA, scope=shadow.replay.PROSPECTIVE_SCOPE,
                        day_jst=DAY, index_commit=source_pin or self.source_pin,
                        source_run_id='456', model_version='gorical-motion-v3',
                        prepared_races=len(rows), source_cards_verified=len(rows), source_registry_held=0, source_cards_held=0,
                        forecast_holds=0, provider_source_requests=0, target_result_reads=0, code_commit=HEAD,
                        producer_run_id=str(run), slots=rows, strict_history_races=0, history_backed_forecasts=0)
        proof = digest(prepared)
        raw = shadow.seal_score_metrics(self.repo, DAY, report_ref=proof, scope=shadow.CIPHER_SCOPE,
                                        observed_at=f'{DAY}T00:59:00Z', metrics={'fixture': 'hidden forecast'})
        cipher_sha = sha256(raw).hexdigest()
        producer_archive = BytesIO()
        with ZipFile(producer_archive, 'w', compression=ZIP_DEFLATED) as z:
            z.writestr('summary.json', report_bytes(dict(prepared, evidence_sha256=proof, metrics_cipher_sha256=cipher_sha)))
            z.writestr(shadow.CIPHER, raw)
        reader_doc = dict(schema=shadow.READBACK_SCHEMA, day_jst=DAY, producer_evidence_sha256=proof,
                          metrics_cipher_sha256=cipher_sha, slots=rows)
        if contest:
            reader_doc['contest_study_sha256'] = contest_study.STUDY_SHA256
        for role, packet, body in (
            ('producer', producer, producer_archive.getvalue()),
            ('readback', readback, archive_bytes('readback.json', report_bytes(reader_doc))),
        ):
            packet['job']['name'] = getattr(shadow.POLICY, role + '_job_name')
            packet['artifact']['name'] = getattr(shadow.POLICY, role + '_artifact_name').format(run_id=run)
            self.set_zip(packet, body)
        first = shadow.origin._bundle(producer, role='producer', policy=shadow.POLICY)
        first['artifact_created_at'] = shadow.origin._time(producer['artifact']['created_at'])
        second = shadow.origin._bundle(readback, role='readback', policy=shadow.POLICY)
        native = shadow._attest(first, second, HEAD, str(run))
        self.set_zip(attestation, archive_bytes('origin.json', report_bytes(native)))
        return dict(producer=producer, readback=readback, attest=attestation), raw

    @staticmethod
    def set_zip(packet, raw):
        packet['archive_bytes'] = raw
        packet['artifact'].update(digest='sha256:' + sha256(raw).hexdigest(), size_in_bytes=len(raw))

    def retain(self, packets, run=RUN_ID):
        client = Mock()
        client.read_run_bundle.side_effect = [
            {key: packet for key, packet in packets.items() if key != 'attest'}, {'producer': packets['attest']},
        ]
        result = store.retain_prospective_origin(self.repo, str(run), expected_code_sha=HEAD, client=client,
                                                 synthetic_local=True)
        self.assertEqual([read.kwargs['attempt'] for read in client.read_run_bundle.call_args_list], [1, 1])
        return result

    def test_archive_readback_preserves_exact_original_and_retry_is_create_once(self):
        packets, raw = self.packets()
        saved = self.retain(packets)
        self.assertTrue(saved['written'])
        self.assertEqual(saved['accepted_slots'], 1)
        restored = store.read_prospective_origin(self.repo, saved['archive_commit'], str(RUN_ID), synthetic_local=True)
        self.assertEqual(restored['forecast_cipher'], raw)
        self.assertEqual(restored['proof']['verified_pre_cutoff_forecasts'], 1)
        self.assertNotIn('contest_study_sha256', restored['proof'])
        self.assertEqual(restored['verified_slots'][0]['slot_sha256'], SLOT)
        self.assertEqual(restored['evidence_sha256'], saved['evidence_sha256'])
        expired_client = Mock()
        expired_client.read_run_bundle.side_effect = OSError('fixture artifact retention expired')
        retry = store.retain_prospective_origin(self.repo, str(RUN_ID), expected_code_sha=HEAD, client=expired_client,
                                                synthetic_local=True)
        self.assertEqual(retry, dict(saved, written=False))
        expired_client.read_run_bundle.assert_not_called()

    def test_current_study_proof_round_trips_with_the_original_control_slot(self):
        packets, raw = self.packets(contest=True)
        saved = self.retain(packets)
        restored = store.read_prospective_origin(self.repo, saved['archive_commit'], str(RUN_ID), synthetic_local=True)
        self.assertEqual(restored['proof']['contest_study_sha256'], contest_study.STUDY_SHA256)
        self.assertEqual(restored['verified_slots'][0]['slot_sha256'], SLOT)
        self.assertEqual(restored['forecast_cipher'], raw)

    def test_foreign_study_and_mismatched_attest_proof_cannot_enter_the_archive(self):
        for role, member, mutation, reason in (
            ('readback', 'readback.json', {'contest_study_sha256': 'f' * 64}, 'CONTEST_STUDY_PROOF'),
            ('attest', 'origin.json', {'contest_study_sha256': 'f' * 64}, 'ATTEST_PROOF'),
        ):
            with self.subTest(role=role):
                packets, _ = self.packets(contest=True)
                packet = packets[role]
                with ZipFile(BytesIO(packet['archive_bytes'])) as original:
                    report = json.loads(original.read(member))
                report.update(mutation)
                self.set_zip(packet, archive_bytes(member, report_bytes(report)))
                with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_ARCHIVE_' + reason):
                    self.retain(packets)

    def test_detached_official_input_cannot_enter_the_canonical_archive(self):
        tree = git(self.repo, 'rev-parse', 'HEAD^{tree}')
        detached = git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                       'commit-tree', tree, '-m', 'Detached official source')
        packets, _ = self.packets(source_pin=detached)
        with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_ARCHIVE_OFFICIAL_INPUT_ANCESTRY'):
            self.retain(packets)
        self.assertIsNone(store.read_prospective_origin(
            self.repo, self.source_pin, str(RUN_ID), synthetic_local=True))

    def test_automatic_origin_keeps_bot_identity_for_cold_reload(self):
        packets, raw = self.packets()
        automatic = dict(event='repository_dispatch',
                         actor=dict(id=41898282, login='github-actions[bot]', type='Bot'))
        wrong = deepcopy(packets)
        for packet in wrong.values():
            packet['run'].update(automatic, actor=dict(id=7, login='someone', type='User'))
        with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_ARCHIVE_RUN'):
            self.retain(wrong)
        for packet in packets.values():
            packet['run'].update(automatic)
        saved = self.retain(packets)
        restored = store.read_prospective_origin(self.repo, saved['archive_commit'], str(RUN_ID), synthetic_local=True)
        self.assertEqual(restored['forecast_cipher'], raw)
        self.assertEqual(store.retained_slots(self.repo, saved['archive_commit'], DAY), {SLOT})

    def test_competing_slot_rejects_entire_append_and_preserves_all_existing_bytes(self):
        packets, _ = self.packets()
        saved = self.retain(packets)
        competing, _ = self.packets(RUN_ID + 1, slots=[SLOT, 'c' * 64])
        blocked = self.retain(competing, RUN_ID + 1)
        self.assertEqual(blocked['state'], 'HELD_CONFLICTING_FIRST_RETAINED_SLOT')
        self.assertEqual(blocked['archive_commit'], saved['archive_commit'])
        self.assertFalse(blocked['written'])
        self.assertIsNone(store.read_prospective_origin(
            self.repo, saved['archive_commit'], str(RUN_ID + 1), synthetic_local=True))

    def test_retained_slot_readback_fails_closed_on_inconsistent_reference(self):
        packets, expected_cipher = self.packets()
        original = self.retain(packets)['archive_commit']
        path = f'{store.PREFIX}/{DAY}/{SLOT}.origin.json'
        status, changed = archive._push_archive_files(
            self.repo, original, {path: b'{"changed":true}\n'}, 'Synthetic tamper', replace_path=path)
        self.assertEqual(status, 0)
        with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_ARCHIVE_SLOT_BINDING'):
            store.read_prospective_origin(self.repo, changed, str(RUN_ID), synthetic_local=True)
        retained = store.read_prospective_origin(self.repo, original, str(RUN_ID), synthetic_local=True)
        self.assertEqual(retained['forecast_cipher'], expected_cipher)

    def test_late_readback_or_forged_attestation_cannot_create_an_origin(self):
        late, _ = self.packets(timely=False)
        held = self.retain(late)
        self.assertEqual(held['state'], 'HELD_NO_VERIFIED_PRE_CUTOFF_FORECASTS')
        self.assertFalse(held['written'])
        valid, _ = self.packets()
        for reason, mutation in (
            ('RUN', lambda packet: packet['run'].update(status='in_progress', conclusion=None)),
            ('ATTEST', lambda packet: self.set_zip(packet, archive_bytes('origin.json', b'{"forged":true}'))),
            ('RUN', lambda packet: packet['job'].update(run_attempt=2)),
        ):
            with self.subTest(reason=reason):
                changed = deepcopy(valid)
                mutation(changed['attest'])
                with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_ARCHIVE_' + reason):
                    self.retain(changed)
