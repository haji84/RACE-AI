from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai.gorical import final_lap_prospective as host, matchup_prospective as trial, matchup_prospective_score as scoring
from research.chatgpt_dt_r1.policy import clock, digest
from scripts import keirin_gorical_matchup_score as cli
from tests import test_gorical_matchup_trial as fixture


class MatchupProspectiveScoreTests(TestCase):
    @classmethod
    def setUpClass(cls):
        source = fixture.MatchupTrialTests()
        source.setUp()
        cls.champion, official_inputs = source.prospective()
        cls.candidate = source.build(cls.champion, official_inputs)

    def setUp(self):
        self.champion = deepcopy(type(self).champion)
        self.candidate = deepcopy(type(self).candidate)
        self.origin = dict(evidence_sha256='e' * 64, latest_server_evidence_at='2026-12-03T11:37:01+09:00')
        self.case = dict(slot_sha256=self.champion['slot_sha256'], cutoff_at=self.champion['cutoff_at'],
                         origin_evidence_sha256=self.origin['evidence_sha256'],
                         origin_verified_at=self.origin['latest_server_evidence_at'])
        self.selection = host.checked_selection(fixture.TARGET_DAY, 'c' * 40, self.case['slot_sha256'])
        self.study_run = host.checked_run('1234', 1, 'd' * 40)
        self.raw = b'ciphertext only fixture'
        self.manifest = dict(schema=trial.SCHEMA + '_PRODUCER', selection=self.selection, run=self.study_run,
                             case=self.case, prediction_at=self.candidate['prediction_at'],
                             sealed_at='2026-12-03T11:39:00+09:00', trial_sha256=self.candidate['trial_sha256'],
                             cipher_sha256=sha256(self.raw).hexdigest())
        self.attestation = dict(evidence_sha256='a' * 64, trial_sha256=self.candidate['trial_sha256'],
                                producer_manifest_sha256=digest(self.manifest),
                                cipher_sha256=self.manifest['cipher_sha256'])
        self.payload = trial._private(self.selection, self.study_run, self.case, self.candidate, 'a' * 32)
        self.index = 'f' * 40
        self.archive_tip = '9' * 40
        self.current_revisions = None
        self.at = clock('2026-12-03T12:30:00+09:00')
        self.race = self.champion['race_id']
        self.meta = dict(race_id=self.race, cutoff_at=self.champion['cutoff_at'], evidence_sha256='d' * 64)
        self.result = fixture.official_row(fixture.TARGET_DAY, 11, [f'{i:06}' for i in range(1, 8)], range(1, 8))
        self.result['source_original_evidence_sha256'] = self.meta['evidence_sha256']
        self.revision = self.result['result_revision_evidence_sha256']
        self.revisions = [dict(observed_at=self.result['result_at'], evidence_sha256=self.revision)]
        self.lookup = Mock()
        self.origins = Mock(return_value=[(self.case, b'ch', self.origin)])
        self.git = Mock(return_value=(0, ''))

    def score(self):
        self.lookup.return_value = self.meta, self.result, [self.revision]
        def store(_repo, _day, *, index_commit, **_options):
            revisions = self.revisions
            if index_commit == self.archive_tip and self.current_revisions is not None:
                revisions = self.current_revisions
            return SimpleNamespace(head=index_commit, index={'originals': {self.race: self.meta},
                                      'results': {self.race: revisions}})
        with (patch.object(trial, 'verify_completed_run', return_value=self.attestation),
              patch.object(trial, '_bundle', return_value=dict(report=self.manifest, members={trial.SEALED: self.raw})),
              patch.object(scoring.codec, 'decrypt_evidence', return_value=self.payload),
              patch.object(scoring.records, '_check_archive_commit'),
              patch.object(scoring.archive, '_cmd', self.git),
              patch.object(scoring.records, 'RecordStore', side_effect=store),
              patch.object(scoring, '_official_lookups', return_value=(self.lookup, None, None)),
              patch.object(scoring, 'verify_day_records', self.origins),
              patch.object(scoring, '_verified_payload', return_value=(self.case, self.champion))):
            return scoring.score_prospective_matchup('.', self.selection, self.study_run, {'producer': {}},
                                                      self.index, b'fixture', at=self.at, archive_tip=self.archive_tip)

    def test_one_verified_result_applies_to_both_arms_and_releases_no_metrics(self):
        public, exact = self.score()
        self.assertEqual(public['state'], 'SCORED_RESEARCH_ONLY')
        self.assertEqual(public['paired_races'], 1)
        self.assertEqual(public['result_revision_sha256'], self.revision)
        self.assertEqual(public['observed_archive_commit'], self.archive_tip)
        self.assertEqual(public['evidence_sha256'], digest({k: v for k, v in public.items() if k != 'evidence_sha256'}))
        self.lookup.assert_called_once_with(self.race)
        self.assertEqual(set(exact['scores']), {'champion', 'matchup'})
        self.assertIn('hit1', exact['scores']['matchup']['trifecta'])
        self.assertNotIn('scores', public)
        self.assertNotIn(self.race, repr(public))
        self.assertNotIn('1-2-3', repr(public))

    def test_attested_nonfirst_slot_in_batch_is_the_only_p1_read(self):
        chosen = self.case['slot_sha256']
        self.selection['slots'] = ['0' * 64, chosen]
        self.attestation['producer_manifest_sha256'] = digest(self.manifest)
        public, _ = self.score()
        self.assertEqual(public['paired_races'], 1)
        self.origins.assert_called_once_with('.', self.selection['origin_sha'], fixture.TARGET_DAY, slots=[chosen])

        self.lookup.reset_mock()
        self.origins.reset_mock()
        self.selection['slots'] = ['0' * 64, '3' * 64]
        self.attestation['producer_manifest_sha256'] = digest(self.manifest)
        with self.assertRaisesRegex(ValueError, 'GORICAL_MATCHUP_SCORE_PROVENANCE'):
            self.score()
        self.origins.assert_not_called()
        self.lookup.assert_not_called()

    def test_lineage_tamper_and_late_correction_do_not_score(self):
        self.git.return_value = (1, '')
        public, exact = self.score()
        self.assertEqual(public['state'], 'HELD')
        self.assertEqual(public['hold'], 'source_archive_lineage')
        self.assertEqual(exact['scores'], {})
        self.lookup.assert_not_called()
        self.git.return_value = (0, '')

        self.candidate['champion_forecast_sha256'] = '5' * 64
        with self.assertRaisesRegex(ValueError, 'GORICAL_MATCHUP_SCORE_PROVENANCE'):
            self.score()
        self.lookup.assert_not_called()
        self.candidate['champion_forecast_sha256'] = self.champion['forecast_sha256']
        self.revisions.append(dict(observed_at=self.at.isoformat(), evidence_sha256='6' * 64))
        public, exact = self.score()
        self.assertEqual(public['hold'], 'official_result_clock_pending')
        self.assertEqual(exact['scores'], {})
        self.lookup.assert_not_called()

    def test_a_new_correction_holds_an_older_request_but_unrelated_writes_do_not(self):
        self.current_revisions = [*self.revisions, dict(observed_at='2026-12-03T12:24:00+09:00',
                                                       evidence_sha256='4' * 64)]
        public, exact = self.score()
        self.assertEqual(public['hold'], 'official_result_revision_superseded')
        self.assertEqual(public['paired_races'], 0)
        self.assertEqual(exact['scores'], {})
        self.lookup.assert_not_called()
        self.current_revisions = list(self.revisions)
        self.assertEqual(self.score()[0]['state'], 'SCORED_RESEARCH_ONLY')

    def test_different_cipher_and_original_witness_never_reach_results(self):
        original = self.raw
        self.raw += b'tampered'
        with self.assertRaisesRegex(ValueError, 'GORICAL_MATCHUP_SCORE_PROVENANCE'):
            self.score()
        self.lookup.assert_not_called()
        self.raw = original
        self.origin.pop('evidence_sha256')
        with self.assertRaisesRegex(ValueError, 'GORICAL_MATCHUP_SCORE_PROVENANCE'):
            self.score()
        self.lookup.assert_not_called()

    def test_unavailable_and_non_strict_official_result_are_holds(self):
        self.result = None
        self.assertEqual(self.score()[0]['hold'], 'official_result_unavailable')
        self.result = fixture.official_row(fixture.TARGET_DAY, 11, [f'{i:06}' for i in range(1, 8)], range(1, 8))
        self.result['source_original_evidence_sha256'] = self.meta['evidence_sha256']
        self.result['result_rows'][6]['rank'] = 6
        public, exact = self.score()
        self.assertEqual(public['hold'], 'normal_official_result_unavailable')
        self.assertEqual(exact['scores'], {})


    def test_cli_only_emits_safe_receipt_and_encrypts_scored_details(self):
        public, exact = self.score()
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for expected, ciphertext in (('SCORED_RESEARCH_ONLY', True), ('HELD', False)):
                if not ciphertext:
                    self.result = None
                    public, exact = self.score()
                out = root / expected
                args = ['--repo', '.', '--race-day', fixture.TARGET_DAY, '--origin-sha', self.selection['origin_sha'],
                        '--slots', self.case['slot_sha256'], '--source-run-id', self.study_run['run_id'],
                        '--attempt', '1', '--expected-code', self.study_run['code_sha'],
                        '--result-index-sha', self.index, '--output', str(out)]
                packets = {'producer': {}}
                with (patch.dict(os.environ, {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture'}),
                      patch.object(host, 'trusted_run') as native,
                      patch.object(cli.GitHubEvidenceClient, 'read_run_bundle', return_value=packets) as read,
                      patch.object(scoring.records, 'fetch_partial_head', return_value=self.archive_tip) as fetch,
                      patch.object(scoring, 'score_prospective_matchup', return_value=(public, exact)) as score,
                      patch.object(cli.score_privacy, 'seal_score_metrics', return_value=b'fake-cipher') as seal,
                      patch.object(cli.score_privacy, 'check_score_metrics'), redirect_stdout(StringIO()) as stdout):
                    self.assertEqual(cli.main(args), 0)
                native.assert_called_once_with(Path('.'), 'produce', os.environ)
                read.assert_called_once_with('1234', policy=trial.attempt_policy(1), attempt=1)
                self.assertEqual(score.call_args.args[:6], (Path('.'), self.selection, self.study_run, packets,
                                                             self.index, b'fixture'))
                fetch.assert_called_once_with(Path('.'), with_ancestry=True)
                self.assertEqual(score.call_args.kwargs['archive_tip'], self.archive_tip)
                self.assertIsNotNone(score.call_args.kwargs['at'].utcoffset())
                reported = json.loads(stdout.getvalue())
                self.assertEqual(json.loads((out / 'score.json').read_bytes()), reported)
                self.assertEqual(reported['state'], expected)
                self.assertNotIn('scores', reported)
                if ciphertext:
                    self.assertEqual((out / 'matchup-score.sealed.json').read_bytes(), b'fake-cipher')
                    self.assertEqual(reported['metrics_cipher_sha256'], sha256(b'fake-cipher').hexdigest())
                    self.assertEqual(seal.call_args.kwargs['metrics'], exact)
                    self.assertEqual(seal.call_args.kwargs['report_ref'], reported['evidence_sha256'])
                else:
                    seal.assert_not_called()
                    self.assertEqual(list(out.iterdir()), [out / 'score.json'])

    def test_cli_untrusted_runtime_or_unsanitized_failure_has_no_files_or_stdout(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp).resolve() / 'held'
            args = ['--repo', '.', '--race-day', fixture.TARGET_DAY, '--origin-sha', self.selection['origin_sha'],
                    '--slots', self.case['slot_sha256'], '--source-run-id', '1234',
                    '--expected-code', self.study_run['code_sha'], '--result-index-sha', self.index,
                    '--output', str(out)]
            with (patch.object(host, 'trusted_run', side_effect=ValueError('fixture private source')),
                  patch.object(cli.GitHubEvidenceClient, 'read_run_bundle') as read,
                  redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr):
                self.assertEqual(cli.main(args), 1)
            self.assertEqual(stdout.getvalue(), '')
            self.assertEqual(stderr.getvalue().strip(), 'GORICAL_MATCHUP_SCORE_HELD')
            self.assertFalse(out.exists())
            read.assert_not_called()
