from contextlib import redirect_stderr
from io import BytesIO, StringIO
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from race_ai.gorical import final_lap_prospective as host, matchup_prospective as study
from scripts import keirin_gorical_final_lap_prospective as cli
from research.chatgpt_dt_r1.policy import clock, digest
from tests.test_keirin_github_origin_evidence import HEAD, RUN_ID, evidence_fixture, report_bytes


DAY = '2026-11-18'
CUTOFF = '2026-11-18T01:30:00+00:00'
START = '2026-11-18T00:58:00+00:00'
SEAL = '2026-11-18T00:59:00+00:00'


class MatchupProspectiveTests(TestCase):
    selection = host.checked_selection(DAY, 'e' * 40, 'f' * 64)
    study_run = host.checked_run(str(RUN_ID), 1, HEAD)

    def test_workflow_keeps_a_separate_waiting_slot_for_matchup(self):
        workflow = (Path(__file__).resolve().parents[1] / host.WORKFLOW).read_text()
        group = next(line for line in workflow.splitlines() if line.strip().startswith('group:'))
        self.assertIn("inputs.study == 'matchup-score' && '-matchup-score'", group)
        self.assertIn("inputs.study == 'matchup' && '-matchup'", group)
        self.assertTrue(group.endswith("|| '' }}"))

    def test_workflow_scores_only_in_the_protected_producer(self):
        workflow = (Path(__file__).resolve().parents[1] / host.WORKFLOW).read_text()
        producer, reader = workflow.split('  independent-readback:')
        self.assertIn("github.ref == 'refs/heads/main' && github.ref_protected", producer)
        self.assertIn("if: inputs.study == 'matchup-score'", producer)
        self.assertIn('python -m scripts.keirin_gorical_matchup_score', producer)
        self.assertIn('gorical-matchup-score/score.json', producer)
        self.assertIn('gorical-matchup-score/matchup-score.sealed.json', producer)
        self.assertIn("inputs.study != 'matchup-score'", reader)
        self.assertNotIn('keirin_gorical_matchup_score', reader)

    def test_cli_rejects_an_oversized_batch_and_disallows_legacy_append_for_matchup(self):
        args = ['--study', 'matchup', '--repo', '.', '--race-day', DAY, '--origin-sha', 'e' * 40,
                '--slots', ','.join(char * 64 for char in 'abcdf'), '--output', 'fixture']
        with patch.object(host, 'trusted_run') as native, redirect_stderr(StringIO()) as errors:
            self.assertEqual(cli.main(['produce', *args]), 1)
            self.assertIn('SLOT_BUDGET', errors.getvalue())
            native.assert_not_called()
            with self.assertRaises(SystemExit):
                cli.main(['attest', *args, '--source-run-id', str(RUN_ID), '--expected-code', HEAD, '--append'])

    def test_batch_skips_unsupported_slot_and_reproduces_only_the_selected_member(self):
        selection = host.checked_selection(DAY, 'e' * 40, ','.join(char * 64 for char in 'abc'))
        items = [(dict(slot_sha256=slot, cutoff_at=CUTOFF, origin_evidence_sha256='a' * 64,
                       origin_verified_at='2026-11-18T00:50:00+00:00'),
                  {'archive_commit': '1' * 40}, object()) for slot in selection['slots']]
        trial = {'trial_sha256': '7' * 64, 'candidate': {'fixture': True}}
        raw = b'fixture ciphertext'
        with (TemporaryDirectory() as directory,
              patch.object(study, '_load_cases', return_value=iter(items), create=True),
              patch.object(study, '_load', return_value=items[1]) as read,
              patch.object(study, '_now', return_value=clock(START)),
              patch.object(study, 'build_prospective_matchup_trial', side_effect=[None, trial, trial]) as simulate,
              patch.object(study.codec, 'seal_evidence', return_value=raw) as seal):
            tmp = Path(directory)
            out = tmp / 'reader'
            out.mkdir()
            report = study.produce('.', selection, self.study_run, tmp, b'private', b'public')
            manifest = study._json_report(host._read(tmp / host.MANIFEST))
            self.assertEqual(manifest['selection'], selection)
            self.assertEqual(manifest['case']['slot_sha256'], selection['slots'][1])
            self.assertEqual(report['cases'], 1)
            self.assertEqual(simulate.call_count, 2)
            read.assert_not_called()
            with (patch.object(study.codec, '_checked_cipher', return_value=dict(day_jst=DAY, observed_at=START)),
                  patch.object(study.codec, 'decrypt_evidence', return_value=seal.call_args.args[0])):
                study.readback('.', selection, self.study_run, tmp, out, b'private')
                read.assert_called_once_with('.', dict(selection, slots=[selection['slots'][1]]), b'private')
                outside = dict(manifest, case=dict(manifest['case'], slot_sha256='f' * 64))
                with self.assertRaisesRegex(ValueError, 'CASE_BINDING'):
                    study._check_manifest(outside, raw, selection, self.study_run)

    def test_reader_reuses_recorded_producer_clock_and_holds_tamper_or_no_support(self):
        raw = b'fixture ciphertext'
        case = dict(slot_sha256='f' * 64, cutoff_at=CUTOFF, origin_evidence_sha256='a' * 64,
                    origin_verified_at='2026-11-18T00:50:00+00:00')
        trial = {'trial_sha256': '7' * 64, 'candidate': {'fixture': True}}
        loaded = (case, {'archive_commit': '1' * 40}, object())
        cipher_header = dict(day_jst=DAY, observed_at=SEAL)
        with (TemporaryDirectory() as directory, patch.object(study, '_load', return_value=loaded),
              patch.object(study, '_now', side_effect=[clock(START), clock(SEAL), clock(SEAL)]),
              patch.object(study, 'build_prospective_matchup_trial', return_value=trial),
              patch.object(study.codec, 'seal_evidence', return_value=raw) as seal):
            root = Path(directory)
            producer, out = root / 'producer', root / 'reader'
            producer.mkdir()
            out.mkdir()
            study.produce('.', self.selection, self.study_run, producer, b'private', b'public')
            stored = seal.call_args.args[0]
            with (patch.object(study, '_now', return_value=clock('2026-11-18T01:03:00Z')),
                  patch.object(study.codec, '_checked_cipher', return_value=cipher_header),
                  patch.object(study.codec, 'decrypt_evidence', return_value=stored),
                  patch.object(study, 'build_prospective_matchup_trial', return_value=trial) as replay):
                report = study.readback('.', self.selection, self.study_run, producer, out, b'private')
                self.assertEqual(replay.call_args.kwargs['prediction_at'], START)
                self.assertEqual(report['trial_sha256'], trial['trial_sha256'])
                self.assertNotIn('candidate', report)
                replay.return_value = dict(trial, trial_sha256='8' * 64)
                with self.assertRaisesRegex(ValueError, 'REPRODUCTION_CHANGED'):
                    study.readback('.', self.selection, self.study_run, producer, out, b'private')
            with (patch.object(study, '_now', return_value=clock('2026-11-18T01:15:00Z')),
                  patch.object(study.codec, '_checked_cipher', return_value=cipher_header),
                  patch.object(study.codec, 'decrypt_evidence') as decrypt,
                  self.assertRaisesRegex(ValueError, 'READBACK_CLOCK')):
                study.readback('.', self.selection, self.study_run, producer, out, b'private')
            decrypt.assert_not_called()
            with (patch.object(study, '_now', return_value=clock(START)),
                  patch.object(study, 'build_prospective_matchup_trial', return_value=None),
                  self.assertRaisesRegex(ValueError, 'NO_SUPPORT')):
                study.produce('.', self.selection, self.study_run, root, b'private', b'public')
            self.assertFalse((root / study.SEALED).exists())

    def test_server_requires_distinct_runners_and_completion_before_t15(self):
        raw = b'fixture ciphertext'
        case = dict(slot_sha256='f' * 64, cutoff_at=CUTOFF, origin_evidence_sha256='a' * 64,
                    origin_verified_at='2026-11-18T00:50:00+00:00')
        manifest = dict(schema=study.SCHEMA + '_PRODUCER', selection=self.selection, run=self.study_run, case=case,
                        prediction_at=START, sealed_at=SEAL, cipher_sha256=sha256(raw).hexdigest(),
                        trial_sha256='7' * 64)
        packets = dict(zip(('producer', 'readback'), evidence_fixture(), strict=True))
        policy = study.attempt_policy(1)
        for role, packet in packets.items():
            packet['run'].update(path=host.WORKFLOW, event='workflow_dispatch')
            packet['job']['name'] = getattr(policy, role + '_job_name')
            packet['artifact']['name'] = getattr(policy, role + '_artifact_name').format(run_id=RUN_ID)
            buffer = BytesIO()
            with ZipFile(buffer, 'w') as archive:
                report = manifest if role == 'producer' else study._receipt(manifest)
                archive.writestr(getattr(policy, role + '_report_member'), report_bytes(report))
                if role == 'producer':
                    archive.writestr(study.SEALED, raw)
            packet['archive_bytes'] = buffer.getvalue()
            packet['artifact']['digest'] = 'sha256:' + sha256(packet['archive_bytes']).hexdigest()
        with patch.object(study.codec, '_checked_cipher', return_value=dict(day_jst=DAY, observed_at=SEAL)):
            report = study.verify_completed_run(packets, self.selection, self.study_run)
            self.assertEqual(report['trial_sha256'], manifest['trial_sha256'])
            self.assertEqual(report['evidence_sha256'], digest({k: v for k, v in report.items()
                                                               if k != 'evidence_sha256'}))
            reader = packets['readback']['job']
            reader['completed_at'] = '2026-11-18T01:15:00Z'
            with self.assertRaisesRegex(ValueError, 'READBACK_AFTER_T15'):
                study.verify_completed_run(packets, self.selection, self.study_run)
            reader['completed_at'] = '2026-11-18T01:04:00Z'
            reader['runner_id'] = packets['producer']['job']['runner_id']
            with self.assertRaisesRegex(ValueError, 'INDEPENDENT_RUNNER_REQUIRED'):
                study.verify_completed_run(packets, self.selection, self.study_run)
