from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from collections import Counter
import os
from unittest.mock import call, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_run_history as codec
from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical import shadow_archive, supplement
from race_ai.gorical.shadow_archive import append_first, append_score_revision, append_verified_origins, frozen_slots, read_first, resume_same_run, verify_day_records
from research.chatgpt_dt_r1.policy import digest
from tests.test_keirin_nationwide_cipher_history import git
from tests.test_gorical_origin import packets, register_retry_fixture, retry_packets, HEAD, RUN_ID
from race_ai.gorical.origin import retain_server_evidence, verify_shadow_origin


class GoricalArchivePrefetchTests(unittest.TestCase):
    day = '2026-12-02'
    pin = 'a' * 40
    repo = Path('/workspace/reader')

    def origin(self, slot):
        return f'{shadow_archive.PREFIX}/{self.day}/{slot}.origin.json'

    def proof(self, slot, run, **overrides):
        proof = dict(schema='GORICAL_PRE_CUTOFF_ORIGIN_V1', run_id=run, slot_sha256=slot,
                     cutoff_at='2026-12-02T01:15:00Z') | overrides
        return json.dumps(dict(proof, evidence_sha256=digest(proof))).encode()

    def test_warms_only_pinned_day_slots_and_valid_numeric_server_manifests(self):
        slots = [char * 64 for char in 'bcdef1']
        origins = {self.origin(slot): self.proof(slot, run) for slot, run in zip(
            slots, ('123', '123', '../124', '004', '125', '126'), strict=True)}
        corrupt = json.loads(origins[self.origin(slots[4])])
        origins[self.origin(slots[4])] = json.dumps(dict(corrupt, evidence_sha256='0' * 64)).encode()
        origins[self.origin(slots[5])] = self.proof(slots[5], '126', cutoff_at='9999-12-31T23:59:59Z')
        paths = list(origins) + [self.origin('A' * 64), self.origin('nested/' + 'b' * 64),
                                 self.origin('2' * 64).replace(self.day, '2026-12-03')]
        with (patch.object(archive, '_remote', return_value=self.repo),
              patch.object(archive, '_cmd', side_effect=[(0, 'true'), (0, 'blob:none')]),
              patch.object(shadow_archive, '_origin_paths', return_value=paths) as listing,
              patch.object(archive, 'read_blob_bytes', side_effect=lambda _repo, _pin, path, **_: origins[path]) as read,
              patch.object(archive, 'prefetch_pinned_blobs', return_value='PINNED_BATCH_FETCHED') as prefetch):
            warmed = shadow_archive.prefetch_day_record_blobs(self.repo, self.pin, self.day)
        listing.assert_called_once_with(self.repo, self.pin, self.day)
        self.assertEqual(warmed, frozenset(slots[:2]))
        day_prefix = f'{shadow_archive.PREFIX}/{self.day}/'
        day_paths = {f'{day_prefix}{slot}.{kind}.json' for slot in slots for kind in ('origin', 'receipt', 'sealed')}
        manifest = f'{shadow_archive.PREFIX}/runs/123.github-origin.json'
        self.assertEqual(prefetch.call_args_list, [
            call(self.repo, self.pin, day_paths, (day_prefix,)),
            call(self.repo, self.pin, {manifest}, (manifest,)),
        ])
        self.assertEqual(read.call_args_list,
                         [call(self.repo, self.pin, path, max_bytes=16_384) for path in origins])

    def test_can_skip_full_or_non_blobless_repositories_without_fetching(self):
        for git_config in ([(1, '')], [(0, 'false')], [(0, 'true'), (1, '')],
                           [(0, 'true'), (0, 'tree:0')]):
            with (self.subTest(git_config=git_config),
                  patch.object(archive, '_cmd', side_effect=git_config),
                  patch.object(archive, '_remote') as remote,
                  patch.object(shadow_archive, '_origin_paths') as listing,
                  patch.object(archive, 'prefetch_pinned_blobs') as fetch):
                shadow_archive.prefetch_day_record_blobs(self.repo, self.pin, self.day)
                remote.assert_not_called()
                listing.assert_not_called()
                fetch.assert_not_called()

    def test_scheduled_recovery_warms_only_the_selected_origin(self):
        selected, existing = 'b' * 64, 'c' * 64
        origin = self.origin(selected)
        prefix = f'{shadow_archive.PREFIX}/{self.day}/'
        paths = {f'{prefix}{selected}.{kind}.json' for kind in ('origin', 'receipt', 'sealed')}
        with (patch.object(archive, '_remote', return_value=self.repo),
              patch.object(archive, '_cmd', side_effect=[(0, 'true'), (0, 'blob:none')]),
              patch.object(shadow_archive, '_origin_paths', return_value=[origin, self.origin(existing)]),
              patch.object(archive, 'read_blob_bytes', return_value=self.proof(selected, '123')) as read,
              patch.object(archive, 'prefetch_pinned_blobs', return_value='PINNED_BATCH_FETCHED') as prefetch):
            shadow_archive.prefetch_day_record_blobs(self.repo, self.pin, self.day, slots={selected})
        self.assertEqual(prefetch.call_args_list[0], call(self.repo, self.pin, paths, (prefix,)))
        read.assert_called_once_with(self.repo, self.pin, origin, max_bytes=16_384)

    def test_failed_bulk_fetch_leaves_normal_lazy_reads_available(self):
        for outcome in ('BOUNDED_LAZY_READ_FALLBACK', archive.GitCipherArchiveError('fixture')):
            with (self.subTest(outcome=outcome), patch.object(archive, '_remote', return_value=self.repo),
                  patch.object(archive, '_cmd', side_effect=[(0, 'true'), (0, 'blob:none')]),
                  patch.object(shadow_archive, '_origin_paths', return_value=[self.origin('b' * 64)]),
                  patch.object(archive, 'read_blob_bytes') as read,
                  patch.object(archive, 'prefetch_pinned_blobs', side_effect=[outcome]) as prefetch):
                self.assertIsNone(shadow_archive.prefetch_day_record_blobs(self.repo, self.pin, self.day))
                self.assertEqual(prefetch.call_count, 1)
                read.assert_not_called()


class GoricalShadowArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.private_pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption())
        key = private.public_key()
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
            packet['run']['event'] = 'workflow_run'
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
        plan = dict(schema='GORICAL_P1_SUPPLEMENT_V1', parent_run=str(RUN_ID), parent_code=HEAD,
                    parent_slots=[row['slot_sha256']], slots=['e' * 64, 'f' * 64],
                    source=dict(run_id=246, run_attempt=1, head_sha='a' * 40, day='2026-12-02'))
        final = append_verified_origins(self.writer, written['write_commit'], [proof],
                                        server_evidence=retained, supplement_plan=plan, **identity)
        reader_pin = official.fetch_partial_head(self.reader, synthetic_local=True, with_ancestry=True)
        self.assertEqual(final, reader_pin)
        holds = Counter()
        eligible = list(verify_day_records(self.reader, reader_pin, '2026-12-02', holds=holds, synthetic_local=True))
        self.assertEqual(eligible, [(row, self.raw, proof)])
        self.assertFalse(holds)
        notice = dict(day='2026-12-02', parent_run=str(RUN_ID), archive_commit=final)
        with patch.object(supplement, 'verify_day_records', side_effect=lambda *args, **opts:
                          verify_day_records(*args, synthetic_local=True, **opts)):
            self.assertEqual(supplement.authorized_slots(self.reader, reader_pin, day=notice['day'], notice=notice),
                             tuple(plan['slots']))
        changed = dict(plan, slots=['c' * 64, 'e' * 64])
        with self.assertRaisesRegex(ValueError, 'GORICAL_ARCHIVE_ORIGIN_ALREADY_FROZEN'):
            append_verified_origins(self.writer, written['write_commit'], [proof],
                                    server_evidence=retained, supplement_plan=changed, **identity)

    def test_cold_reader_replays_the_retry_without_rewriting_the_original(self):
        identity = dict(run_id=str(RUN_ID), code_commit=HEAD, synthetic_local=True)
        day = '2026-12-02'
        row = dict(self.row, cutoff_at=day + 'T01:30:00+00:00')
        written = append_first(self.writer, [(row, self.raw)], **identity,
                               now=lambda: datetime(2026, 12, 2, 0, tzinfo=timezone.utc))
        freeze_pin = written['write_commit']
        first, second = retry_packets(row=row, archive_revision=freeze_pin)
        for packet in (first, second):
            for section in packet.keys() - {'archive_bytes'}:
                for name, value in packet[section].items():
                    if isinstance(value, str) and value.startswith('2026-11-18T'):
                        packet[section][name] = day + value[10:]
        retained = retain_server_evidence(dict(producer=first, readback=second))
        with register_retry_fixture(first, freeze_pin):
            proof = verify_shadow_origin(row, raw_cipher=self.raw, expected_run_id=str(RUN_ID), expected_code_sha=HEAD,
                                         archive_revision=freeze_pin, producer=first, readback=second,
                                         allow_readback_retry=True)
            proof.pop('evidence_sha256')
            proof['server_evidence_sha256'] = digest(retained)
            proof['evidence_sha256'] = digest(proof)
            final = append_verified_origins(self.writer, freeze_pin, [proof], server_evidence=retained,
                                            allow_readback_retry=True, **identity)
            reader_pin = official.fetch_partial_head(self.reader, synthetic_local=True, with_ancestry=True)
            self.assertEqual(final, reader_pin)
            self.assertEqual(list(verify_day_records(self.reader, reader_pin, day, synthetic_local=True)),
                             [(row, self.raw, proof)])
        original_path = f"{shadow_archive.PREFIX}/{day}/{row['slot_sha256']}.sealed.json"
        self.assertEqual(archive.read_blob_bytes(self.reader, reader_pin, original_path),
                         archive.read_blob_bytes(self.reader, freeze_pin, original_path))
        self.assertIsNone(archive.read_blob_bytes(
            self.reader, reader_pin, f'{shadow_archive.PREFIX}/runs/{RUN_ID}.github-origin.json'))

    def test_public_score_retains_first_encrypted_metrics_and_corrected_inputs_get_new_id(self):
        from race_ai.gorical.score_privacy import DAY_METRICS_SCOPE, seal_score_metrics

        day = '2026-12-02'
        code = 'b' * 40
        pin = official.fetch_partial_head(self.writer, synthetic_local=True, with_ancestry=True)
        internal = dict(counts=dict(scored=1, verified_originals=2, result_revisions_in_index=2),
                        coverage={'normal_official_result_unavailable': 1},
                        comparison=dict(eligible_matches=1, status='MATCHED_PROSPECTIVE_MODELS_SCORED',
                                                     model_comparisons=[{'log_loss': .987123}]),
                        scores={'winner': {'log_loss': .123456}}, evaluation_sha256='c' * 64)
        projected = shadow_archive.public_score_report(day, internal, {'input_binding_sha256': 'd' * 64})
        correction = shadow_archive.public_score_report(day, internal, {'input_binding_sha256': 'e' * 64})
        self.assertNotEqual(projected['evaluation_sha256'], correction['evaluation_sha256'])
        changed_metrics = dict(internal, scores={'winner': {'log_loss': 8.0}}, evaluation_sha256='1' * 64)
        self.assertEqual(projected, shadow_archive.public_score_report(
            day, changed_metrics, {'input_binding_sha256': 'd' * 64}))
        self.assertEqual(projected['comparison']['eligible_matches'], 1)
        self.assertNotIn('log_loss', str(projected))
        self.assertNotIn(internal['evaluation_sha256'], str(projected))

        from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY

        key_path = self.writer / OWNER_PUBLIC_KEY
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_bytes(self.pem)
        kwargs = dict(report_ref=projected['evaluation_sha256'], scope=DAY_METRICS_SCOPE,
                      observed_at=f'{day}T04:00:00+00:00', metrics=internal)
        first, second = [seal_score_metrics(self.writer, day, **kwargs) for _ in range(2)]
        self.assertNotEqual(first, second)
        args = dict(official_index_commit=pin, code_commit=code, synthetic_local=True,
                    refresh=dict(run_id='12345', observed_at=f'{day}T04:00:00+00:00'))
        concurrent_args = dict(args, refresh=dict(args['refresh'], run_id='12346'))
        push_archive_files = archive._push_archive_files

        def finish_first_scoring_run_then_push_stale_parent(repo, parent, files, message):
            # The slower job has prepared its write when another clone wins the first push.
            with patch.object(archive, '_push_archive_files', push_archive_files):
                first_result = append_score_revision(self.writer, day, projected, encrypted_metrics=first, **args)
            self.assertTrue(first_result['written'])
            status, commit = push_archive_files(repo, parent, files, message)
            self.assertNotEqual(status, 0)
            return status, commit

        with patch.object(archive, '_push_archive_files', side_effect=finish_first_scoring_run_then_push_stale_parent) as push:
            overlapping = append_score_revision(self.reader, day, projected, encrypted_metrics=second, **concurrent_args)
        push.assert_called_once()
        self.assertFalse(overlapping['written'])
        self.assertFalse(overlapping['preview'])
        retry = append_score_revision(self.reader, day, projected, encrypted_metrics=second, **args)
        revision_commit = overlapping['revision']
        self.assertEqual(retry, dict(written=False, revision=revision_commit, preview=True))
        revision = projected['evaluation_sha256']
        cipher_path = f'{shadow_archive.PREFIX}/scores/{day}/{revision}.metrics.sealed.json'
        self.assertEqual(archive.read_blob_bytes(self.reader, revision_commit, cipher_path), first)
        self.assertEqual(shadow_archive.score_preview_source(
            self.reader, revision_commit, day, revision, code_commit=code, run_id='12345')['scored'], 1)

        with_diagnostic = dict(internal, exceptional_podium_races=1)
        public = shadow_archive.public_score_report(day, with_diagnostic, {'input_binding_sha256': 'd' * 64})
        self.assertEqual(public['exceptional_podium_races'], 1)
        self.assertNotEqual(public['evaluation_sha256'], revision)
        diagnostic_metrics = dict(internal, exceptional_podium=dict(trifecta=dict(races=1, log_loss=2.0532)))
        sealed = seal_score_metrics(self.writer, day, **dict(
            kwargs, report_ref=public['evaluation_sha256'], metrics=diagnostic_metrics))
        retained = append_score_revision(self.writer, day, public, encrypted_metrics=sealed, **args)
        self.assertTrue(retained['written'])
        self.assertEqual(shadow_archive.score_preview_source(
            self.reader, retained['revision'], day, public['evaluation_sha256'],
            code_commit=code, run_id='12345')['scored'], 1)
        for invalid in (True, 0, 2):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                ValueError, 'GORICAL_SCORE_PUBLIC_EXCEPTIONAL_PODIUM_COUNT',
            ):
                shadow_archive.public_score_report(day, dict(internal, exceptional_podium_races=invalid),
                                                   {'input_binding_sha256': 'd' * 64})

    def test_first_home_score_projection_binds_approved_packet_without_leaking_metrics(self):
        day = '2026-12-05'
        binding = {'input_binding_sha256': 'a' * 64}
        trial = dict(coverage={'trial_records': 2, 'observation_missing': 1, 'scored': 1},
                     observation_packet_sha256='b' * 64, observation_packet_held=False,
                     scores={'model': {'log_loss': .123}})
        report = dict(counts={'scored': 1, 'verified_originals': 3}, first_home_crossing=trial)
        public = shadow_archive.public_score_report(day, report, binding)
        self.assertEqual(public['first_home_crossing'], {k: v for k, v in trial.items() if k != 'scores'})
        self.assertEqual(json.loads(shadow_archive._public_score_bytes(public, day)), public)
        self.assertNotIn('log_loss', str(public))
        correction = dict(report, first_home_crossing=dict(trial, observation_packet_sha256='c' * 64))
        self.assertNotEqual(public['evaluation_sha256'],
                            shadow_archive.public_score_report(day, correction, binding)['evaluation_sha256'])
        for changes in (
            {'coverage': dict(trial['coverage'], race_id=1)},
            {'coverage': {'trial_records': 2, 'scored': 2}},
            {'observation_packet_sha256': None},
            {'observation_packet_held': True},
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, 'GORICAL_SCORE_PUBLIC_FIRST_HOME'):
                shadow_archive.public_score_report(day, dict(report, first_home_crossing=trial | changes), binding)

    def test_observation_review_leaves_the_same_daily_inputs_free_to_publish_a_preview(self):
        from race_ai.gorical.score_privacy import DAY_METRICS_SCOPE, seal_score_metrics
        from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY

        day = '2026-12-05'
        binding = {'input_binding_sha256': 'a' * 64}
        report = dict(counts={'scored': 1, 'verified_originals': 1},
                      first_home_crossing=dict(coverage={'trial_records': 1, 'scored': 1},
                                               observation_packet_sha256='b' * 64, observation_packet_held=False))
        review = shadow_archive.public_score_report(
            day, dict(report, scope='APPROVED_FIRST_HOME_OBSERVATION_RESEARCH'), binding,
        )
        daily = shadow_archive.public_score_report(day, report, binding)
        self.assertNotEqual(review['evaluation_sha256'], daily['evaluation_sha256'])
        key = self.writer / OWNER_PUBLIC_KEY
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_bytes(self.pem)
        official_pin = official.fetch_partial_head(self.writer, synthetic_local=True)
        observed = day + 'T05:00:00+00:00'
        common = dict(official_index_commit=official_pin, code_commit='c' * 40, synthetic_local=True)

        def write(public, **options):
            encrypted = seal_score_metrics(self.writer, day, report_ref=public['evaluation_sha256'],
                                           scope=DAY_METRICS_SCOPE, observed_at=observed, metrics=report)
            return append_score_revision(self.writer, day, public, encrypted_metrics=encrypted, **common, **options)

        refresh = dict(run_id='12345', observed_at=observed)
        self.assertTrue(write(review)['written'])
        with self.assertRaisesRegex(ValueError, 'GORICAL_SCORE_PREVIEW_RESULT_REQUIRED'):
            write(review, refresh=refresh)
        kept = write(daily, refresh=refresh)
        self.assertTrue(kept['preview'])
        self.assertEqual(shadow_archive.score_preview_source(
            self.writer, kept['revision'], day, daily['evaluation_sha256'],
            code_commit=common['code_commit'], run_id=refresh['run_id'],
        )['scored'], 1)

    def test_plaintext_v1_is_not_accepted_for_new_writes(self):
        report = dict(day_jst='2026-12-02', schema='GORICAL_OFFICIAL_SHADOW_SCORE_V1', evaluation_sha256='f' * 64,
                      input_binding_sha256='e' * 64, counts={'scored': 1}, scores={'winner': {'log_loss': 1.1}})
        with self.assertRaisesRegex(ValueError, 'GORICAL_SCORE_PUBLIC_PROJECTION'):
            append_score_revision(self.writer, '2026-12-02', report, encrypted_metrics=b'fixture',
                                  official_index_commit='a' * 40, code_commit='b' * 40, synthetic_local=True)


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

    def test_ordered_private_receipt_keeps_exact_cipher_and_rolls_back_on_correction(self):
        from race_ai.gorical.evolution import ordered_mc_calibration_study
        from race_ai.gorical.ordered_mc_prospective import combine_ordered_mc_period
        from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY
        from tests.test_gorical_ordered_mc_prospective import DAYS, report as daily_fixture

        paths = self.writer / OWNER_PUBLIC_KEY
        paths.parent.mkdir(parents=True)
        paths.write_bytes(self.pem)
        alias = self.reader / OWNER_PUBLIC_KEY
        alias.parent.mkdir(parents=True)
        alias.write_bytes(self.pem)
        study = ordered_mc_calibration_study()
        initial = official.fetch_partial_head(self.writer, synthetic_local=True, with_ancestry=True)
        scope = shadow_archive.ordered_mc_review_scope(self.writer, initial, study)
        days = {day: daily_fixture(count=26) if n < 5 else None for n, day in enumerate(DAYS)}
        winner = combine_ordered_mc_period(days, observed_at='2026-12-10T00:02:00Z')
        append = shadow_archive.append_ordered_mc_review
        with (patch.object(archive, '_push_archive_files') as push,
              self.assertRaisesRegex(ValueError, 'EVIDENCE_OWNER_PRIVATE_PEM')):
            append(self.writer, initial, HEAD, study, scope, winner, private_pem=b'invalid', synthetic_local=True)
        push.assert_not_called()
        project = shadow_archive.public_ordered_review_report(winner)
        self.assertEqual(project['paired_races'], 130)
        self.assertEqual(project['coverage']['scored'], 130)
        self.assertNotIn('scores', project)
        self.assertNotIn('evidence_sha256', project)
        read = shadow_archive.read_ordered_mc_review
        args = dict(private_pem=self.private_pem, synthetic_local=True)
        saved = append(self.writer, initial, 'b' * 40, study, scope, winner, **args)
        repeated = append(self.reader, initial, 'b' * 40, study, scope, winner, **args)
        self.assertEqual(repeated['retained_evidence_sha256'], saved['retained_evidence_sha256'])
        self.assertFalse(repeated['written'])
        path = shadow_archive._ordered_mc_review_path(study, scope)
        public = json.loads(archive.read_blob_bytes(self.reader, repeated['archive_commit'], path))
        self.assertEqual(public['report'], project)
        self.assertNotIn(winner['evidence_sha256'], str(public))
        self.assertNotIn('prior_review_evidence_sha256', public['research_decision'])
        sealed_name = path.removesuffix('.json') + '.metrics.sealed.json'
        first = archive.read_blob_bytes(self.reader, saved['archive_commit'], sealed_name)
        self.assertEqual(archive.read_blob_bytes(self.reader, repeated['archive_commit'], sealed_name), first)
        with self.assertRaisesRegex(ValueError, 'GORICAL_ORDERED_MC_REVIEW_OWNER_KEY_REQUIRED'):
            read(self.reader, saved['archive_commit'], study, scope)
        self.assertEqual(read(self.reader, saved['archive_commit'], study, scope,
                              private_pem=self.private_pem)['report'], winner)
        original_read = archive.read_blob_bytes

        def bad_cipher(repo, pin, target, **kwargs):
            return first + b'\n' if target == sealed_name else original_read(repo, pin, target, **kwargs)

        with patch.object(archive, 'read_blob_bytes', side_effect=bad_cipher):
            with self.assertRaisesRegex(ValueError, 'GORICAL_ORDERED_MC_REVIEW_METRICS_PAIR'):
                read(self.reader, saved['archive_commit'], study, scope, private_pem=self.private_pem)
        status, newer = archive._push_archive_files(
            self.writer, saved['archive_commit'], {f'{official.ROOT}/{study["first_day"]}/index.json': b'changed'},
            'fixture: correct official result')
        self.assertEqual(status, 0)
        new_scope = shadow_archive.ordered_mc_review_scope(self.writer, newer, study)
        held = combine_ordered_mc_period(dict.fromkeys(DAYS), observed_at='2026-12-10T01:02:00Z')
        rolled = append(self.reader, newer, 'b' * 40, study, new_scope, held, **args)
        self.assertEqual(rolled['research_decision']['state'], 'RESEARCH_ORDERED_MC_ROLLED_BACK')
        self.assertNotIn('prior_review_evidence_sha256', rolled['research_decision'])
        restored = read(self.reader, rolled['archive_commit'], study, new_scope, private_pem=self.private_pem)
        self.assertEqual(restored['report'], held)
        self.assertEqual(restored['research_decision']['prior_review_evidence_sha256'], saved['retained_evidence_sha256'])

    def test_scheduled_ordered_mc_replay_uses_current_review_and_retains_private_scores_once(self):
        from race_ai.gorical.evolution import ordered_mc_calibration_study
        from race_ai.gorical.ordered_mc_prospective import combine_ordered_mc_period
        from race_ai.gorical.score_privacy import ORDERED_REPLAY_SCOPE, open_score_metrics
        from scripts import keirin_gorical_replay_ordered_mc as reconcile
        from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY
        from tests.test_gorical_ordered_mc_prospective import DAYS, report as daily_fixture

        owner_path = self.writer / OWNER_PUBLIC_KEY
        owner_path.parent.mkdir(parents=True)
        owner_path.write_bytes(self.pem)
        initial = official.fetch_partial_head(self.writer, synthetic_local=True, with_ancestry=True)
        code = git(self.writer, 'rev-parse', 'HEAD')
        study = ordered_mc_calibration_study()
        scope = shadow_archive.ordered_mc_review_scope(self.writer, initial, study)
        selection_for = shadow_archive.read_ordered_mc_research_selection
        select_at = datetime(2026, 12, 10, 15, 19, tzinfo=timezone.utc)
        self.assertIsNone(selection_for(self.writer, initial, code, at=select_at, private_pem=self.private_pem))
        days = {day: daily_fixture(count=26) if i < 5 else None for i, day in enumerate(DAYS)}
        result = combine_ordered_mc_period(days, observed_at='2026-12-10T00:02:00Z')
        args = dict(private_pem=self.private_pem, synthetic_local=True)
        with patch.dict(os.environ, {'GIT_COMMITTER_DATE': '2026-12-10T00:02:10Z'}):
            review = shadow_archive.append_ordered_mc_review(self.writer, initial, code, study, scope, result, **args)
        pin = review['archive_commit']
        with self.assertRaisesRegex(ValueError, 'GORICAL_ORDERED_MC_SELECTION_LINEAGE_OR_CLOCK'):
            selection_for(self.writer, pin, code, at=datetime(2026, 12, 10, tzinfo=timezone.utc), private_pem=self.private_pem)
        selection = selection_for(self.writer, pin, code, at=select_at, private_pem=self.private_pem)
        self.assertEqual(selection['review_archive_commit'], pin)
        self.assertEqual(selection['review_evidence_sha256'], review['retained_evidence_sha256'])
        self.assertEqual(selection['selected_law'], 'half_count')
        self.assertEqual(selection['decision_at'], '2026-12-10T00:02:10+00:00')

        replay = dict(eligible_originals=1, scored=1, holds={}, selected_scores={'trifecta': {'log_loss': 3.2}},
                      current_scores={'trifecta': {'log_loss': 4.1}}, race_evidence=[{'fixture': 'sealed-only'}])
        inputs = (self.writer, '2026-12-10', pin, code, self.private_pem, study, selection, select_at)
        incomplete = dict(replay, eligible_originals=2, holds={'official_result_archive_or_admission_held': 1})
        with patch.object(reconcile, 'run_retained_ordered_mc_replay', return_value=incomplete):
            held = reconcile._replay_day(*inputs, synthetic_local=True)
            self.assertEqual(held['state'], 'HELD_ORDERED_MC_REPLAY_INPUT_VERIFICATION')
            self.assertEqual(official.fetch_partial_head(self.writer, synthetic_local=True, with_ancestry=True), pin)
        with patch.object(reconcile, 'run_retained_ordered_mc_replay', return_value=replay) as score:
            retained = reconcile._replay_day(*inputs, synthetic_local=True)
            self.assertEqual(retained['state'], 'ORDERED_MC_REPLAY_RETAINED')
            latest = retained['archive_commit']
            repeated = reconcile._replay_day(*inputs[:2], latest, *inputs[3:], synthetic_local=True)
            self.assertEqual(repeated['state'], 'ORDERED_MC_REPLAY_ALREADY_RETAINED')
            self.assertEqual(repeated['evidence_sha256'], retained['evidence_sha256'])
            score.assert_called_once()
        _, changes = archive._cmd(self.writer, 'diff-tree', '--no-commit-id', '--name-only', '-r', latest)
        paths = changes.splitlines()
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(path.startswith(reconcile.REPLAY_PREFIX + '/2026-12-10/') for path in paths))
        public_path, cipher_path = paths
        if public_path.endswith('.sealed.json'):
            public_path, cipher_path = cipher_path, public_path
        public = archive.read_blob_bytes(self.writer, latest, public_path)
        self.assertNotIn(b'log_loss', public)
        self.assertNotIn(b'sealed-only', public)
        cipher = archive.read_blob_bytes(self.writer, latest, cipher_path)
        private = open_score_metrics(cipher, self.private_pem, '2026-12-10',
                                     report_ref=retained['evidence_sha256'], scope=ORDERED_REPLAY_SCOPE)
        self.assertEqual(private['replay'], replay)

        correction = f'{official.ROOT}/{study["first_day"]}/index.json'
        status, corrected = archive._push_archive_files(self.writer, latest, {correction: b'correction'}, 'fixture correction')
        self.assertEqual(status, 0)
        official.fetch_partial_head(self.writer, synthetic_local=True, with_ancestry=True)
        self.assertIsNone(selection_for(self.writer, corrected, code, at=select_at, private_pem=self.private_pem))
        held = combine_ordered_mc_period(dict.fromkeys(DAYS), observed_at='2026-12-10T10:02:00Z')
        new_scope = shadow_archive.ordered_mc_review_scope(self.writer, corrected, study)
        with patch.dict(os.environ, {'GIT_COMMITTER_DATE': '2026-12-10T10:02:10Z'}):
            rollback = shadow_archive.append_ordered_mc_review(self.writer, corrected, code, study, new_scope, held, **args)
        rolled = selection_for(self.writer, rollback['archive_commit'], code, at=select_at, private_pem=self.private_pem)
        self.assertEqual((rolled['state'], rolled['selected_law']), ('RESEARCH_ORDERED_MC_ROLLED_BACK', 'current'))

    def test_historical_v1_score_preview_provenance_can_still_be_read(self):
        day, code, revision = '2026-12-02', 'b' * 40, 'f' * 64
        index = official.fetch_partial_head(self.writer, synthetic_local=True, with_ancestry=True)
        report = dict(day_jst=day, schema='GORICAL_OFFICIAL_SHADOW_SCORE_V1', evaluation_sha256=revision,
                      counts=dict(scored=1), scores={'winner': {'log_loss': 0.92}})
        source = dict(run_id='12345', observed_at='2026-12-02T04:00:00+00:00')
        paths = shadow_archive._score_paths(day, revision)
        body = json.dumps(report, sort_keys=True).encode()
        receipt = dict(schema='GORICAL_SCORE_PROVENANCE_V1', evaluation_sha256=revision,
                       report_sha256=sha256(body).hexdigest(), official_index_commit=index, scoring_code_commit=code,
                       preview_refresh=source)
        status, saved = archive._push_archive_files(self.writer, index, dict(zip(
            paths, (body, json.dumps(receipt).encode()), strict=True)), 'existing V1 fixture')
        self.assertEqual(status, 0)
        official.fetch_partial_head(self.reader, synthetic_local=True, with_ancestry=True)
        proof = shadow_archive.score_preview_source(self.reader, saved, day, revision,
                                                    code_commit=code, run_id=source['run_id'])
        self.assertEqual(proof, dict(official_index_commit=index, observed_at=source['observed_at'], scored=1))
        with self.assertRaises(ValueError):
            shadow_archive.score_preview_source(self.reader, saved, day, revision,
                                                code_commit=code, run_id='23456')
