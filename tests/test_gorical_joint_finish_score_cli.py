"""Exercise the protected prospective score's public output boundary."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import joint_finish_auto, joint_finish_score_receipts
from research.chatgpt_dt_r1.policy import clock, digest
from scripts import keirin_gorical_joint_finish_score as cli


class JointFinishScoreCliTests(TestCase):
    day = '2026-12-06'
    origin, pin, tip, code, slot = 'a' * 40, 'b' * 40, 'c' * 40, 'd' * 40, 'e' * 64

    def _invoke(self, *, change_report=None, change_run=False):
        report = dict(schema=cli.scoring.SCHEMA, scope=cli.scoring.SCOPE, day_jst=self.day,
                      official_index_commit=self.pin, observed_archive_commit=self.tip, attestation_sha256='f' * 64,
                      selected_races=1, paired_races=1, held_races=0, operational_model_changed=False,
                      state='SCORED_RESEARCH_ONLY')
        if change_report:
            report.update(change_report)
        report['evidence_sha256'] = digest(report)
        exact = dict(report=report, cases=[{'private_case': 'never-logged'}],
                     source_study=dict(selection=dict(day_jst=self.day, origin_sha=self.origin, slots=[self.slot]),
                                       run=dict(run_id='42', attempt=1, code_sha='9' * 40 if change_run else self.code)))
        with TemporaryDirectory() as directory:
            out = Path(directory).resolve() / 'out'
            args = ['--repo', directory, '--race-day', self.day, '--origin-sha', self.origin, '--slots', self.slot,
                    '--source-run-id', '42', '--expected-code', self.code, '--result-index-sha', self.pin,
                    '--output', str(out)]
            with (patch.dict(cli.os.environ, {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture'}),
                  patch.object(cli.host, 'trusted_run'),
                  patch.object(cli.records, 'fetch_partial_head', return_value=self.tip),
                  patch.object(cli.scoring, 'score_prospective_joint_finish', return_value=(report, exact)),
                  patch.object(cli.score_privacy, 'seal_score_metrics', return_value=b'cipher') as seal,
                  patch.object(cli.score_privacy, 'check_score_metrics'),
                  redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr):
                result = cli.main(args)
            files = {item.name: item.read_bytes() for item in out.iterdir()}
        return result, stdout.getvalue(), stderr.getvalue(), files, seal

    def test_public_receipt_and_private_score_are_bound_to_the_requested_cohort(self):
        result, stdout, stderr, files, seal = self._invoke()
        self.assertEqual((result, stderr), (0, ''))
        self.assertEqual(json.loads(stdout), json.loads(files['score.json']))
        self.assertNotIn('never-logged', stdout)
        self.assertEqual(files['joint-finish-interval-score.sealed.json'], b'cipher')
        self.assertEqual(seal.call_args.kwargs['metrics']['cases'], [{'private_case': 'never-logged'}])

    def test_wrong_source_and_unexpected_public_data_fail_closed(self):
        for options in (dict(change_report={'scores': 'never-logged'}), dict(change_run=True)):
            with self.subTest(options=options):
                result, stdout, stderr, files, seal = self._invoke(**options)
                self.assertEqual((result, stdout, files), (1, '', {}))
                self.assertEqual(stderr.strip(), 'GORICAL_JOINT_FINISH_PROSPECTIVE_SCORE_HELD')
                seal.assert_not_called()

    def test_automatic_request_is_checked_before_reusing_or_materializing_the_score(self):
        request = dict(index_commit=self.pin, as_of='2026-12-06T02:00:00+00:00', result_set_sha256='1' * 64)
        selection, source_run = joint_finish_auto.registered_source()
        report = dict(schema=cli.scoring.SCHEMA, scope=cli.scoring.SCOPE, day_jst=self.day,
                      official_index_commit=self.pin, observed_archive_commit=self.tip,
                      attestation_sha256=joint_finish_auto.ATTESTATION, selected_races=4, paired_races=4,
                      held_races=0, operational_model_changed=False, state='SCORED_RESEARCH_ONLY')
        report['evidence_sha256'] = digest(report)
        exact = dict(report=report, source_study=dict(selection=selection, run=source_run))
        executing = dict(code_sha=self.code, run_id='42', attempt=1)
        receipt = dict(artifact_id=13, run_id=41, archive_commit=self.pin)
        for prior, prior_scope in ((None, None), (receipt, '9' * 64), (receipt, request['result_set_sha256'])):
            with self.subTest(prior=prior, prior_scope=prior_scope), TemporaryDirectory() as directory:
                output = Path(directory).resolve() / 'out'
                args = ['--repo', directory, '--official-request', json.dumps(request), '--output', str(output)]
                with (patch.dict(cli.os.environ, {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture'}),
                      patch.object(joint_finish_auto, 'trusted_score_run', return_value=executing),
                      patch.object(joint_finish_auto, 'checked_request', return_value=clock(request['as_of'])) as verify,
                      patch.object(joint_finish_auto, 'archive_ancestor', return_value=True),
                      patch.object(joint_finish_auto, 'plan_joint_finish_score',
                                   return_value=dict(result_set_sha256=prior_scope)),
                      patch.object(joint_finish_score_receipts, 'find_retained_joint_finish_score', return_value=prior),
                      patch.object(cli.records, 'fetch_partial_head', return_value=self.tip),
                      patch.object(cli.scoring, 'score_prospective_joint_finish', return_value=(report, exact)) as score,
                      patch.object(cli.score_privacy, 'seal_score_metrics', return_value=b'cipher'),
                      patch.object(cli.score_privacy, 'check_score_metrics'),
                      patch.object(cli.score_privacy, 'open_score_metrics',
                                   return_value=dict(exact, automatic_result_set_sha256=request['result_set_sha256'])),
                      redirect_stdout(StringIO()) as stdout):
                    self.assertEqual(cli.main(args), 0)
                verify.assert_called_once()
                public = json.loads(stdout.getvalue())
                if prior_scope == request['result_set_sha256']:
                    score.assert_not_called()
                    self.assertEqual(list(output.iterdir()), [])
                    self.assertEqual(public['state'], 'REUSED_REGISTERED_JOINT_FINISH_SCORE')
                else:
                    score.assert_called_once()
                    self.assertEqual(score.call_args.kwargs['at'], clock(request['as_of']))
                    self.assertEqual(public['result_set_sha256'], request['result_set_sha256'])
                    self.assertEqual(public['code_sha'], self.code)
                    self.assertEqual(public['run_attempt'], '1')
                    self.assertEqual((output / 'joint-finish-interval-score.sealed.json').read_bytes(), b'cipher')
