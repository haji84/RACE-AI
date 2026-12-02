from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from collections import Counter
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_run_history as codec
from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical import shadow_archive
from race_ai.gorical.shadow_archive import append_first, append_score_revision, append_verified_origins, frozen_slots, read_first, resume_same_run, verify_day_records
from research.chatgpt_dt_r1.policy import digest
from tests.test_keirin_nationwide_cipher_history import git
from tests.test_gorical_origin import packets, HEAD, RUN_ID
from race_ai.gorical.origin import retain_server_evidence, verify_shadow_origin


class GoricalShadowArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072).public_key()
        cls.pem = key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.pin = sha256(key.public_bytes(serialization.Encoding.DER,
                                          serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()

    def seal(self):
        payload = dict(safe_report=dict(day_jst='2026-12-02'))
        return codec.seal_evidence(payload, self.pem, '2026-12-02', '2026-12-02T00:00:00Z')

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        backing = folder / 'archive.git'
        git(folder, 'init', '--bare', '-b', archive.BRANCH, str(backing))
        self.writer, self.reader = folder / 'writer', folder / 'reader'
        git(folder, 'clone', str(backing), str(self.writer))
        git(self.writer, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '--allow-empty', '-m', 'Existing branch')
        git(self.writer, 'push', 'origin', f'HEAD:refs/heads/{archive.BRANCH}')
        git(folder, 'clone', str(backing), str(self.reader))
        pin = patch.object(codec.storage, 'PINNED_OWNER_SPKI_SHA256', self.pin)
        pin.start()
        self.addCleanup(pin.stop)
        self.raw = self.seal()
        self.row = dict(slot_sha256='b'*64, archive_commit='a'*40,
                        cipher_sha256=sha256(self.raw).hexdigest(), cutoff_at='2026-12-02T01:15:00Z')
        self.identity = dict(run_id='123', code_commit='c'*40, synthetic_local=True)

    def append(self, rows, hour):
        return append_first(self.writer, rows, **self.identity,
                            now=lambda: datetime(2026, 12, 2, hour, tzinfo=timezone.utc))

    def test_independent_clone_reads_first_cipher_and_retry_never_replaces(self):
        proof = self.append([(self.row, self.raw)], 0)
        row, raw = next(read_first(self.reader, proof['write_commit'], proof['archived'], **self.identity))
        self.assertEqual(raw, self.raw)
        patched = self.seal()
        changed_row = dict(self.row, cipher_sha256=sha256(patched).hexdigest())
        retry = self.append([(changed_row, patched)], 0)
        self.assertIsNone(retry['write_commit'])
        self.assertEqual(row['cipher_sha256'], self.row['cipher_sha256'])
        with self.assertRaisesRegex(ValueError, 'GORICAL_ARCHIVE_READBACK_BINDING'):
            list(read_first(self.reader, proof['write_commit'], [changed_row], **self.identity))

    def test_late_cipher_does_not_enter_the_archive(self):
        self.assertEqual(self.append([(self.row, self.raw)], 2)['archived'], [])

    def test_synthetic_origin_proof_remains_available_after_runner_finishes(self):
        proof = self.append([(self.row, self.raw)], 0)
        row = proof['archived'][0]
        evidence = dict(row, schema='GORICAL_PRE_CUTOFF_ORIGIN_V1', run_id=self.identity['run_id'],
                        code_sha=self.identity['code_commit'], archive_revision=proof['write_commit'], latest_server_evidence_at='2026-12-02T00:10:00Z',
                        job_ids=[1, 2], artifact_ids=[3, 4], artifact_zip_digests=['f'*64, 'e'*64])
        evidence['evidence_sha256'] = digest(evidence)
        restored = append_verified_origins(self.reader, proof['write_commit'], [evidence], **self.identity)
        self.assertNotEqual(proof['write_commit'], restored)
        self.assertEqual(frozen_slots(self.reader, restored, '2026-12-02'), {row['slot_sha256']})
        self.assertEqual(append_verified_origins(self.reader, proof['write_commit'], [evidence], **self.identity), restored)

    def test_interrupted_manifest_can_restore_the_same_run_without_new_cipher(self):
        proof = self.append([(self.row, self.raw)], 0)
        self.assertEqual(official.fetch_partial_head(self.reader, synthetic_local=True, with_ancestry=True), proof['write_commit'])
        restored = resume_same_run(self.reader, proof['write_commit'], '2026-12-02',
                                   run_id='123', code_commit=self.identity['code_commit'],
                                   now=lambda: datetime(2026, 12, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(restored, proof['archived'])
        other_run = resume_same_run(self.reader, proof['write_commit'], '2026-12-02',
                                    run_id='124', code_commit=self.identity['code_commit'],
                                    now=lambda: datetime(2026, 12, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(other_run, [])

    def test_durable_server_receipts_are_replayed_before_a_cipher_is_admitted(self):
        identity = dict(run_id=str(RUN_ID), code_commit=HEAD, synthetic_local=True)
        row = dict(self.row, cutoff_at='2026-12-02T01:30:00+00:00')
        written = append_first(self.writer, [(row, self.raw)], **identity,
                               now=lambda: datetime(2026, 12, 2, 0, tzinfo=timezone.utc))
        original, readback = packets(row=row, archive_revision=written['write_commit'])
        for packet in (original, readback):
            for section in ('run', 'job', 'artifact'):
                for name, value in packet[section].items():
                    if isinstance(value, str) and value.startswith('2026-11-18T'):
                        packet[section][name] = value.replace('2026-11-18T', '2026-12-02T')
        retained = retain_server_evidence(dict(producer=original, readback=readback))
        proof = verify_shadow_origin(row, raw_cipher=self.raw, expected_run_id=str(RUN_ID), expected_code_sha=HEAD,
                                     archive_revision=written['write_commit'], producer=original, readback=readback)
        proof.pop('evidence_sha256')
        proof['server_evidence_sha256'] = digest(retained)
        proof['evidence_sha256'] = digest(proof)
        final = append_verified_origins(self.writer, written['write_commit'], [proof],
                                        server_evidence=retained, **identity)
        reader_pin = official.fetch_partial_head(self.reader, synthetic_local=True, with_ancestry=True)
        self.assertEqual(final, reader_pin)
        holds = Counter()
        eligible = list(verify_day_records(self.reader, reader_pin, '2026-12-02', holds=holds, synthetic_local=True))
        self.assertEqual(eligible, [(row, self.raw, proof)])
        self.assertFalse(holds)

    def test_score_revision_is_idempotent(self):
        report = dict(day_jst='2026-12-02', schema='GORICAL_OFFICIAL_SHADOW_SCORE_V1', evaluation_sha256='f'*64)
        result = append_score_revision(self.writer, '2026-12-02', report,
                                       official_index_commit='a'*40, code_commit='b'*40, synthetic_local=True)
        self.assertTrue(result['written'])
        same = append_score_revision(self.reader, '2026-12-02', report,
                                     official_index_commit='c'*40, code_commit='d'*40, synthetic_local=True)
        self.assertEqual(same, dict(written=False, revision=result['revision']))

    def test_ordered_mc_review_is_idempotent_and_correction_rolls_back_research_selection(self):
        from race_ai.gorical.evolution import ordered_mc_calibration_study
        from race_ai.gorical.ordered_mc_prospective import combine_ordered_mc_period
        from tests.test_gorical_ordered_mc_prospective import DAYS, report as daily_fixture

        study = ordered_mc_calibration_study()
        scope_for = getattr(shadow_archive, 'ordered_mc_review_scope', None)
        self.assertTrue(callable(scope_for))
        retain = shadow_archive.append_ordered_mc_review
        pin = official.fetch_partial_head(self.writer, synthetic_local=True, with_ancestry=True)
        scope = scope_for(self.writer, pin, study)
        days = {day: daily_fixture(count=26) if number < 5 else None for number, day in enumerate(DAYS)}
        evaluated = combine_ordered_mc_period(days, observed_at='2026-12-10T00:02:00Z')
        unsigned = {key: value for key, value in evaluated.items() if key != 'evidence_sha256'}
        for forged in (
            dict(unsigned, candidate_minus_current_log_loss_ci95={'trifecta': [10., -1.]}),
            dict(unsigned, day_report_sha256s={}, pending_days=[DAYS[0]], coverage={'pending': 100}),
            dict(unsigned, scores={'current': evaluated['scores']['current'],
                                   'candidate': {'trifecta': dict(evaluated['scores']['candidate']['trifecta'],
                                                                log_loss=-99, brier=-1, hit4=131)}}),
        ):
            with self.assertRaisesRegex(ValueError, 'GORICAL_ORDERED_MC_REVIEW_VERDICT'):
                retain(self.writer, pin, 'b' * 40, study, scope, dict(forged, evidence_sha256=digest(forged)),
                       synthetic_local=True)
        saved = retain(self.writer, pin, 'b' * 40, study, scope, evaluated, synthetic_local=True)
        self.assertTrue(saved['written'])
        self.assertEqual(saved['research_decision']['state'], 'RESEARCH_ORDERED_MC_ADOPTED')
        repeat = retain(self.reader, pin, 'b' * 40, study, scope, evaluated, synthetic_local=True)
        self.assertFalse(repeat['written'])
        self.assertEqual(repeat['retained_evidence_sha256'], saved['retained_evidence_sha256'])
        official_path = f'{official.ROOT}/{study["first_day"]}/index.json'
        status, amended = archive._push_archive_files(
            self.writer, saved['archive_commit'], {official_path: b'{"synthetic_official_correction":true}\n'},
            'fixture: amend official archived result')
        self.assertEqual(status, 0)
        new_scope = scope_for(self.writer, amended, study)
        self.assertNotEqual(new_scope, scope)
        rejected_days = {day: daily_fixture(count=26, candidate_loss=1.8) if daily is not None else None
                         for day, daily in days.items()}
        rejected = combine_ordered_mc_period(rejected_days, observed_at='2026-12-10T01:02:00Z')
        rolled = retain(self.reader, amended, 'b' * 40, study, new_scope, rejected,
                        synthetic_local=True)
        self.assertTrue(rolled['written'])
        self.assertEqual(rolled['research_decision']['state'], 'RESEARCH_ORDERED_MC_ROLLED_BACK')
        self.assertIsNone(rolled['research_decision']['selected_candidate_parameter_sha256'])
        self.assertEqual(rolled['research_decision']['prior_review_evidence_sha256'], saved['retained_evidence_sha256'])
        self.assertFalse(rolled['research_decision']['operational_model_changed'])
        observed = shadow_archive.read_ordered_mc_review(self.reader, rolled['archive_commit'], study, new_scope)
        altered = {key: value for key, value in observed.items() if key != 'evidence_sha256'}
        altered['research_decision'] = dict(altered['research_decision'],
                                            selected_candidate_parameter_sha256=study['candidate_parameter_sha256'])
        raw = json.dumps(dict(altered, evidence_sha256=digest(altered))).encode()
        with patch.object(archive, 'read_blob_bytes', return_value=raw):
            with self.assertRaisesRegex(ValueError, 'GORICAL_ORDERED_MC_REVIEW_DECISION'):
                shadow_archive.read_ordered_mc_review(self.reader, rolled['archive_commit'], study, new_scope)

    def test_score_preview_provenance_is_immutable_and_only_retried_by_same_run(self):
        day = '2026-12-02'
        code, revision = 'b' * 40, 'f' * 64
        index = official.fetch_partial_head(self.writer, synthetic_local=True, with_ancestry=True)
        report = dict(day_jst=day, schema='GORICAL_OFFICIAL_SHADOW_SCORE_V1',
                      evaluation_sha256=revision, counts=dict(scored=1))
        source = dict(run_id='12345', observed_at='2026-12-02T04:00:00+00:00')
        saved = append_score_revision(self.writer, day, report, official_index_commit=index,
                                      code_commit=code, refresh=source, synthetic_local=True)
        retry = append_score_revision(self.reader, day, report, official_index_commit=index,
                                       code_commit=code, refresh=source, synthetic_local=True)
        new_run = append_score_revision(self.reader, day, report, official_index_commit=index, code_commit=code,
                                         refresh=dict(source, run_id='23456'), synthetic_local=True)
        self.assertTrue(saved['preview'])
        self.assertTrue(retry['preview'])
        self.assertFalse(retry['written'])
        self.assertFalse(new_run['preview'])
        proof = shadow_archive.score_preview_source(self.reader, saved['revision'], day, revision,
                                                    code_commit=code, run_id=source['run_id'])
        self.assertEqual(proof, dict(official_index_commit=index, observed_at=source['observed_at'], scored=1))
        with self.assertRaises(ValueError):
            shadow_archive.score_preview_source(self.reader, saved['revision'], day, revision,
                                                code_commit=code, run_id='23456')
        correction = dict(report, evaluation_sha256='e' * 64,
                          counts=dict(scored=0, verified_originals=1, result_revisions_in_index=2),
                          coverage={'normal_official_result_unavailable': 1})
        changed = append_score_revision(self.writer, day, correction, official_index_commit=index,
                                        code_commit=code, refresh=source, synthetic_local=True)
        official.fetch_partial_head(self.reader, synthetic_local=True, with_ancestry=True)
        self.assertTrue(changed['preview'])
        empty = shadow_archive.score_preview_source(self.reader, changed['revision'], day, 'e' * 64,
                                                    code_commit=code, run_id=source['run_id'])
        self.assertEqual(empty['scored'], 0)
