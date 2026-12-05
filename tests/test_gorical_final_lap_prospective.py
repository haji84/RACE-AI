"""Regression coverage for prospective telemetry tied to an unchanged P1."""

from hashlib import sha256
from math import nextafter, inf
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

import numpy as np

from race_ai.gorical import final_lap_prospective as study
from race_ai.gorical.freeze import _slot
from race_ai.gorical.model import SimulationConfig, predict
from race_ai.gorical.official import OfficialInputs
from race_ai.gorical.replay import seed_for
from research.chatgpt_dt_r1.policy import digest
from tests.test_keirin_github_origin_evidence import HEAD, RID, RUN_ID, evidence_fixture, report_bytes


DAY = '2026-11-18'
INPUT = '2026-11-18T00:30:00+00:00'
CUTOFF = '2026-11-18T01:30:00+00:00'
SEALED_AT = '2026-11-18T00:59:00+00:00'
CONFIG = SimulationConfig(trials=16, max_trials=16)


class ProspectiveFinalLapTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.card = dict(race_id=RID, cutoff_at=CUTOFF, inputs_as_of=INPUT,
                        context={'lap_m': 400, 'venue': '26'},
                        entrants=[{'number': car, 'rider_id': f'fixture:{car}', 'pre_rating': 86 + car}
                                  for car in range(1, 8)])
        cls.input_meta = {'evidence_sha256': 'b' * 64}
        original = predict(cls.card, [], seed=seed_for(RID), config=CONFIG, include_half_lap_times=True)
        halves = original.pop('half_lap_times')
        cls.original = dict(race_id=RID, day_jst=DAY, cutoff_at=CUTOFF, input_at=INPUT,
                            source_record_sha256=digest(cls.input_meta), forecast=original,
                            baseline_half_lap_times=halves, forecast_sha256=digest(original))

    def test_full_lap_uses_original_inputs_and_keeps_original_frozen(self):
        source = OfficialInputs(self.card, [], {'original_meta': self.input_meta})
        before = digest(self.original)
        timings = study.reproduce_final_lap(self.original, source)
        self.assertEqual(set(timings), set(self.original['forecast']['marginals']))
        self.assertTrue(all(row['mean_seconds'] > self.original['baseline_half_lap_times'][car]['mean_seconds']
                            for car, row in timings.items()))
        self.assertEqual(digest(self.original), before)

        with self.assertRaisesRegex(ValueError, 'OFFICIAL_SOURCE_CHANGED'):
            study.reproduce_final_lap(self.original, OfficialInputs(self.card, [], {'original_meta': {}}))
        changed_card = dict(self.card, context=dict(self.card['context'], wind_mps=4))
        with self.assertRaisesRegex(ValueError, 'ORIGINAL_FORECAST_CHANGED'):
            study.reproduce_final_lap(self.original, OfficialInputs(changed_card, [], source.comparison_args))
        changed_half = {car: dict(row) for car, row in self.original['baseline_half_lap_times'].items()}
        changed_half['1']['mean_seconds'] += .1
        with self.assertRaisesRegex(ValueError, 'ORIGINAL_HALF_LAP_CHANGED'):
            study.reproduce_final_lap(dict(self.original, baseline_half_lap_times=changed_half), source)

    def test_new_replay_retains_early_clocks_from_the_same_original_trials(self):
        source = OfficialInputs(self.card, [], {'original_meta': self.input_meta})
        before = digest(self.original)
        times = study.reproduce_lap_times(self.original, source, include_early=True)
        self.assertEqual(times['final_lap_times'], study.reproduce_final_lap(self.original, source))
        early = times['early_half_lap_times']
        self.assertEqual(early.keys(), self.original['baseline_half_lap_times'].keys())
        for car, row in early.items():
            self.assertAlmostEqual(row['mean_seconds'] + self.original['baseline_half_lap_times'][car]['mean_seconds'],
                                   times['final_lap_times'][car]['mean_seconds'])
        self.assertEqual(digest(self.original), before)

    def test_joint_finish_commitment_binds_rank_and_clock_to_the_same_trial(self):
        source = OfficialInputs(self.card, [], {'original_meta': self.input_meta})
        original_before = digest(self.original)
        samples = study.reproduce_joint_finish_samples(self.original, source)
        cars, top_two, clocks = samples
        self.assertEqual((top_two.shape, clocks.shape), ((CONFIG.trials, 2), (CONFIG.trials, len(cars))))
        commitment = study.joint_finish_samples_sha256(samples)
        early = study.reproduce_lap_times(self.original, source, include_early=True, include_joint_finish=True)
        self.assertEqual(commitment, study.joint_finish_samples_sha256(early['joint_finish_samples']))
        self.assertEqual(commitment, study.joint_finish_samples_sha256((cars, top_two.astype('>i8'), clocks.astype('>f8'))))
        self.assertNotEqual(commitment, study.joint_finish_samples_sha256((cars, top_two[:, ::-1], clocks)))
        self.assertNotEqual(commitment, study.joint_finish_samples_sha256((cars, top_two, np.roll(clocks, 1, axis=0))))
        self.assertEqual(digest(self.original), original_before)
        with self.assertRaisesRegex(ValueError, 'JOINT_FINISH_SAMPLES'):
            study.joint_finish_samples_sha256((cars, top_two[:-1], clocks))
        bad_clocks = clocks.copy()
        bad_clocks[0, 0] = np.nan
        with self.assertRaisesRegex(ValueError, 'JOINT_FINISH_SAMPLES'):
            study.joint_finish_samples_sha256((cars, top_two, bad_clocks))

    def test_failed_replay_reports_only_safe_forecast_components(self):
        source = OfficialInputs(self.card, [], {'original_meta': self.input_meta})
        result = predict(self.card, [], seed=seed_for(RID), config=CONFIG,
                         include_half_lap_times=True, include_final_lap_times=True)
        goal = result['phases']['GOAL']
        motion = goal['simulated_means']['1']
        motion['speed_mps'] = nextafter(motion['speed_mps'], inf)
        with patch.object(study, 'predict', return_value=result):
            with self.assertRaisesRegex(ValueError, r'^GORICAL_FINAL_LAP_ORIGINAL_FORECAST_CHANGED_MOTION_ROUNDOFF$'):
                study.reproduce_final_lap(self.original, source)

        changed = dict(self.card, context=dict(self.card['context'], wind_mps=3))
        with self.assertRaisesRegex(ValueError, r'^GORICAL_FINAL_LAP_ORIGINAL_FORECAST_CHANGED_INPUT'):
            study.reproduce_final_lap(self.original, OfficialInputs(changed, [], source.comparison_args))

    def packets(self, *, early_half_lap_cases=None, readback_count=None,
                joint_finish_interval_cases=None, joint_readback_count=None):
        chosen = study.checked_selection(DAY, 'e' * 40, _slot(DAY, RID))
        run = dict(run_id=str(RUN_ID), attempt=1, code_sha=HEAD)
        raw = b'fixture: ciphertext only'
        case = dict(slot_sha256=chosen['slots'][0], cutoff_at=CUTOFF, origin_evidence_sha256='f' * 64)
        manifest = dict(schema=study.SCHEMA + '_PRODUCER', selection=chosen, run=run, cases=[case],
                        sealed_at=SEALED_AT, cipher_sha256=sha256(raw).hexdigest())
        if early_half_lap_cases is not None:
            manifest['early_half_lap_cases'] = early_half_lap_cases
        if joint_finish_interval_cases is not None:
            manifest['joint_finish_interval_cases'] = joint_finish_interval_cases
        packets = dict(zip(('producer', 'readback'), evidence_fixture(), strict=True))
        policy = study.attempt_policy(1)
        for role, packet in packets.items():
            packet['run'].update(path=study.WORKFLOW, event='workflow_dispatch')
            packet['job']['name'] = getattr(policy, role + '_job_name')
            packet['artifact']['name'] = getattr(policy, role + '_artifact_name').format(run_id=RUN_ID)
            content = manifest if role == 'producer' else study.readback_receipt(manifest)
            if role == 'readback' and readback_count is not None:
                content['early_half_lap_cases'] = readback_count
            if role == 'readback' and joint_readback_count is not None:
                content['joint_finish_interval_cases'] = joint_readback_count
            buffer = BytesIO()
            with ZipFile(buffer, 'w') as archive:
                archive.writestr(getattr(policy, role + '_report_member'), report_bytes(content))
                if role == 'producer':
                    archive.writestr(study.SEALED, raw)
            packet['archive_bytes'] = buffer.getvalue()
            packet['artifact']['digest'] = 'sha256:' + sha256(packet['archive_bytes']).hexdigest()
        return packets, chosen, run

    def test_distinct_runner_and_exact_artifact_need_server_proof_before_t15(self):
        packets, chosen, run = self.packets()
        with patch.object(study.codec, '_checked_cipher', return_value={'observed_at': SEALED_AT, 'day_jst': DAY}):
            proof = study.verify_completed_run(packets, chosen, run)
            self.assertNotIn('early_half_lap_cases', proof)
            self.assertEqual(proof['readback_completed_at'], '2026-11-18T01:04:00+00:00')
            self.assertEqual(proof['seconds_before_earliest_t15'], 660)
            retained = study.retain_server_packets(packets, proof)
            restored = study.restore_server_packets(retained)
            self.assertEqual(restored['producer']['archive_bytes'], packets['producer']['archive_bytes'])
            changed = dict(retained, attestation=dict(proof, seconds_before_earliest_t15=661))
            with self.assertRaisesRegex(ValueError, 'ARCHIVED_CERTIFICATE_CHANGED'):
                study.restore_server_packets(changed)
            packets['readback']['job']['completed_at'] = '2026-11-18T01:15:01Z'
            with self.assertRaisesRegex(ValueError, 'SERVER_READBACK_AFTER_T15'):
                study.verify_completed_run(packets, chosen, run)
            packets['readback']['job']['completed_at'] = '2026-11-18T01:04:00Z'
            packets['readback']['job']['runner_id'] = packets['producer']['job']['runner_id']
            with self.assertRaisesRegex(ValueError, 'INDEPENDENT_RUNNER_REQUIRED'):
                study.verify_completed_run(packets, chosen, run)
            packets['producer']['archive_bytes'] += b'changed'
            with self.assertRaisesRegex(ValueError, 'ZIP_DIGEST_MISMATCH'):
                study.verify_completed_run(packets, chosen, run)

    def test_early_clock_evidence_requires_full_coverage_and_independent_readback(self):
        with patch.object(study.codec, '_checked_cipher', return_value={'observed_at': SEALED_AT, 'day_jst': DAY}):
            packets, chosen, run = self.packets(early_half_lap_cases=1)
            proof = study.verify_completed_run(packets, chosen, run)
            self.assertEqual(proof['early_half_lap_cases'], 1)
            restored = study.restore_server_packets(study.retain_server_packets(packets, proof))
            self.assertEqual(study.verify_completed_run(restored, chosen, run), proof)
            for invalid in (0, 2, True):
                with self.subTest(count=invalid):
                    with self.assertRaisesRegex(ValueError, 'EARLY_HALF_LAP_COVERAGE'):
                        study.verify_completed_run(*self.packets(early_half_lap_cases=invalid))
            with self.assertRaisesRegex(ValueError, 'SERVER_READBACK_CHANGED'):
                study.verify_completed_run(*self.packets(early_half_lap_cases=1, readback_count=0))

            packets['readback']['job']['completed_at'] = '2026-11-18T01:15:00Z'
            with self.assertRaisesRegex(ValueError, 'SERVER_READBACK_AFTER_T15'):
                study.verify_completed_run(packets, chosen, run)
            legacy, legacy_selection, legacy_run = self.packets()
            legacy['readback']['job']['completed_at'] = '2026-11-18T01:15:00Z'
            self.assertEqual(study.verify_completed_run(legacy, legacy_selection, legacy_run)
                             ['seconds_before_earliest_t15'], 0)

    def test_joint_finish_witness_requires_matching_coverage_and_strict_pre_cutoff(self):
        with patch.object(study.codec, '_checked_cipher', return_value={'observed_at': SEALED_AT, 'day_jst': DAY}):
            packets, chosen, run = self.packets(early_half_lap_cases=1, joint_finish_interval_cases=1)
            proof = study.verify_completed_run(packets, chosen, run)
            self.assertEqual(proof['joint_finish_interval_cases'], 1)
            self.assertNotIn('joint_finish_samples_sha256', proof['cases'][0])
            with self.assertRaisesRegex(ValueError, 'SERVER_READBACK_CHANGED'):
                study.verify_completed_run(*self.packets(early_half_lap_cases=1, joint_finish_interval_cases=1,
                                                         joint_readback_count=0))
            with self.assertRaisesRegex(ValueError, 'JOINT_FINISH_INTERVAL_COVERAGE'):
                study.verify_completed_run(*self.packets(joint_finish_interval_cases=True))
            packets['readback']['job']['completed_at'] = '2026-11-18T01:15:00Z'
            with self.assertRaisesRegex(ValueError, 'SERVER_READBACK_AFTER_T15'):
                study.verify_completed_run(packets, chosen, run)

    def _read_study_fixture(self, include_early, *, include_joint_finish=False, mutate=lambda _: None,
                            lineage=0, runner_alias=False):
        from copy import deepcopy

        packets, selection, run = self.packets(early_half_lap_cases=1 if include_early else None,
                                               joint_finish_interval_cases=1 if include_joint_finish else None)
        with patch.object(study.codec, '_checked_cipher', return_value={'observed_at': SEALED_AT, 'day_jst': DAY}):
            proof = study.verify_completed_run(packets, selection, run)
            if runner_alias:
                packets['readback']['job']['runner_id'] = packets['producer']['job']['runner_id']
            retained = study.retain_server_packets(packets, proof)
            original = deepcopy(self.original)
            original.update(archive_commit='b' * 40, code_commit='c' * 40)
            source = OfficialInputs(self.card, [], {'original_meta': self.input_meta})
            times = study.reproduce_lap_times(original, source, include_early=include_early)
            if include_joint_finish:
                samples = study.reproduce_joint_finish_samples(original, source)
                times['joint_finish_samples_sha256'] = study.joint_finish_samples_sha256(samples)
            private_case = dict(proof['cases'][0], **times, **{name: original[name] for name in
                ('race_id', 'input_at', 'forecast_sha256', 'archive_commit', 'code_commit', 'source_record_sha256')})
            private = study._payload(selection, run, SEALED_AT, [private_case], 'b' * 32)
            mutate(private)
            origin = dict(evidence_sha256='f' * 64, latest_server_evidence_at='2026-11-18T00:58:59+00:00')
            row = dict(slot_sha256=selection['slots'][0], cutoff_at=CUTOFF)
            with (patch.object(study.records, '_check_archive_commit'),
                  patch.object(study.archive, '_cmd', return_value=(lineage, '')),
                  patch.object(study.archive, 'read_blob_bytes', return_value=study.json_bytes(retained)) as read,
                  patch.object(study, 'verify_day_records', return_value=[(row, b'original', origin)]),
                  patch.object(study, '_verified_payload', return_value=(row, original)) as original_reader,
                  patch.object(study.codec, 'decrypt_evidence', return_value=private)):
                received = study.read_verified_lap_study('.', DAY, 'd' * 40, str(RUN_ID), 1, b'fixture')
            read.assert_called_once_with('.', 'd' * 40,
                f'{study.PREFIX}/research/final-lap/{DAY}/{RUN_ID}-1.github-origin.json',
                max_bytes=study.MAX_REPORT_BYTES)
            original_reader.assert_called_once_with(row, b'original', origin, DAY, b'fixture')
        return received, proof, original, origin, times

    def test_read_durable_early_and_legacy_studies_binds_original(self):
        for include_early in (True, False):
            with self.subTest(include_early=include_early):
                (attestation, cases), proof, payload, origin, times = self._read_study_fixture(include_early)
                self.assertEqual(attestation, proof)
                self.assertEqual(cases, [dict(payload=payload, origin=origin,
                    late=payload['baseline_half_lap_times'], final=times['final_lap_times'],
                    early=times.get('early_half_lap_times'))])

    def test_durable_study_restores_commitment_only_from_the_encrypted_payload(self):
        (attestation, cases), _, _, _, timings = self._read_study_fixture(True, include_joint_finish=True)
        self.assertEqual(attestation['joint_finish_interval_cases'], 1)
        self.assertEqual(cases[0]['joint_finish_samples_sha256'], timings['joint_finish_samples_sha256'])
        self.assertNotIn('joint_finish_samples_sha256', attestation['cases'][0])

        def remove_commitment(private):
            del private['cases'][0]['joint_finish_samples_sha256']

        with self.assertRaisesRegex(ValueError, 'ARCHIVED_STUDY_UNVERIFIED'):
            self._read_study_fixture(True, include_joint_finish=True, mutate=remove_commitment)

    def test_read_study_holds_forged_private_case_or_server_evidence(self):
        def tamper_source(private):
            private['cases'][0]['source_record_sha256'] = '0' * 64

        def tamper_clock(private):
            private['cases'][0]['early_half_lap_times']['1']['mean_seconds'] += 1

        for options in (dict(mutate=tamper_source), dict(mutate=tamper_clock),
                        dict(lineage=1), dict(runner_alias=True)):
            with (self.subTest(options=sorted(options)),
                  self.assertRaisesRegex(ValueError, '^GORICAL_FINAL_LAP_ARCHIVED_STUDY_UNVERIFIED$')):
                self._read_study_fixture(True, **options)
