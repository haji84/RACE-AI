from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from race_ai.keirin_github_evidence_client import GitHubEvidenceError
from research.chatgpt_dt_r1.policy import clock
from scripts import keirin_dt_r1_line_relationship_prospective as runner


class OfficialLineRelationshipRunTests(TestCase):
    def setUp(self):
        self.day = '2026-11-30'
        self.race = '202611305301'
        self.current = SimpleNamespace(day=self.day)
        self.baseline = {self.race: {'cutoff_at': self.day + 'T11:00:00+09:00'}}
        self.report = dict(day_jst=self.day, registered_races=35, forecast_races=1, source_archive_commit='a'*40,
                           forecast_cipher_sha256='b'*64, projection_sha256='c'*64)

    def test_after_cutoff_audit_replays_distributions_without_saving_forecasts_or_reading_results(self):
        as_of = self.day + 'T06:00:00+09:00'
        base = {'context_as_of': as_of, 'field_size': 7}
        enriched = {'history_evidence': {'line_relationship': {'per_car_samples': {
            '1': {'role': 1, 'teammate': 1, 'adjacent': 1}}}}}
        cases = [(self.race, base, enriched)]
        control = dict(starters=list(range(1, 8)), trifectas=[{'cars': [1, 2, 3]}], exactas=[{'cars': [1, 2]}])
        candidate = dict(control, trifectas=[{'cars': [1, 2, 4]}],
                         line_relationship_support={'role': 1, 'teammate': 1, 'adjacent': 1})
        predicted = dict(two_year_106=control, line_113_zero=control, line_113=candidate)
        late = lambda: clock(self.day + 'T21:00:00+09:00')
        with (patch.object(runner.auxiliary, '_restore_base', return_value=(object(), [], self.baseline, self.report)),
              patch.object(runner, '_cases', return_value=cases) as prepare,
              patch.object(runner.trial, 'load_models') as load,
              patch.object(runner.trial, 'predict', return_value=predicted) as predict,
              patch.object(runner.trial, 'validate_arms', side_effect=lambda arms: arms) as verify,
              patch.object(runner.codec, 'seal_evidence') as seal,
              patch.object(runner.settlement, '_prefetch_result_ciphers') as results,
              patch.object(runner.settlement, '_result_row') as result):
            receipt = runner.generate(self.current, repo=None, model_repo=None, private=b'fixture', public=None,
                destination=None, client=None, now=late, base_producer='46284792196')
        self.assertEqual(receipt['state'], runner.AUDITED)
        self.assertEqual(receipt['support']['adjacent_rows'], 1)
        self.assertEqual(receipt['support']['rider_rows'], 7)
        self.assertEqual(receipt['replayed_races'], 1)
        self.assertEqual(receipt['replayed_candidate_distributions'], 3)
        self.assertEqual(receipt['top1_changes_vs_zero'], {'trifectas': 1, 'exactas': 0})
        self.assertEqual(receipt['new_forecasts'], 0)
        self.assertEqual(receipt['target_result_reads'], 0)
        self.assertNotIn('arms', receipt)
        self.assertNotIn('forecast_cipher_sha256', receipt)
        load.assert_called_once()
        prepare.assert_called_once()
        predict.assert_called_once_with(load.return_value, base, enriched, prediction_at=as_of)
        verify.assert_called_once_with(dict(frozen_dt_r1=self.baseline,
                                             **{arm: {self.race: row} for arm, row in predicted.items()}))
        seal.assert_not_called()
        results.assert_not_called()
        result.assert_not_called()

    def test_candidate_error_emits_only_a_safe_diagnostic_and_fails_the_audit(self):
        base = {'context_as_of': self.day + 'T06:00:00+09:00'}
        cases = [(self.race, base, {})]
        late = lambda: clock(self.day + 'T21:00:00+09:00')
        argv = ['--repo', '.', '--private-root', '.', '--owner-public-pem', 'fixture',
                '--day', self.day, '--base-producer', '46284792196', '--audit']

        def generate(**kwargs):
            return runner.generate(self.current, repo=None, model_repo=None, private=b'fixture', public=None,
                destination=None, client=None, now=late, base_producer=kwargs['base_producer'])

        for message, safe_reason in (('MODEL_FROM_FUTURE', 'MODEL_FROM_FUTURE'),
                                     ('private source content', 'UNCLASSIFIED')):
            with (self.subTest(message=message),
                patch.object(runner, 'run', side_effect=generate),
                patch.object(runner.auxiliary, '_restore_base', return_value=(object(), [], self.baseline, self.report)),
                patch.object(runner, '_cases', return_value=cases),
                patch.object(runner.trial, 'load_models'),
                patch.object(runner.trial, 'predict', side_effect=ValueError(message)),
                patch.object(runner.codec, 'seal_evidence') as seal,
                patch.object(runner.settlement, '_result_row') as result,
                redirect_stdout(StringIO()) as observed,
            ):
                self.assertEqual(runner.main(argv), 2)
                seal.assert_not_called()
                result.assert_not_called()
            report = json.loads(observed.getvalue())
            self.assertEqual(report['reason'], 'LINE_RELATIONSHIP_CANDIDATE_FORECAST_UNVERIFIED')
            self.assertEqual(report['diagnostic'], {'cause': safe_reason, 'completed_replay_races': 0})
            self.assertFalse(report['production_promoted'])
            self.assertNotIn(self.race, observed.getvalue())
            self.assertNotIn('private source content', observed.getvalue())

    def test_card_replay_identifies_an_existing_source_receipt_failure(self):
        source = SimpleNamespace(index={'originals': {self.race: 'fixture'}})
        source.read = lambda *args: {}
        late = lambda: clock(self.day + 'T21:00:00+09:00')

        def refuse(*args, **kwargs):
            kwargs.get('record_stage', lambda stage: None)('OFFICIAL_BASELINE_RECEIPT_READ_FAILED')
            raise GitHubEvidenceError('GITHUB_EVIDENCE_HTTP_429')

        with (patch.object(runner.auxiliary, '_restore_base', return_value=(source, [], self.baseline, self.report)),
              patch.object(runner, 'OfficialHistory'),
              patch.object(runner.records, 'prefetch_original_sources'),
              patch.object(runner.records, 'admit_original', side_effect=refuse),
              patch.object(runner.trial, 'load_models'),
              patch.object(runner.trial, 'predict') as predict,
              patch.object(runner.settlement, '_result_row') as target_result):
            with self.assertRaises(runner.ReplayStageError) as error:
                runner.generate(self.current, repo=None, model_repo=None, private=b'fixture',
                    public=None, destination=None, client=None, now=late, base_producer='46284792196')
        self.assertEqual(error.exception.reason, 'LINE_RELATIONSHIP_CARD_REPLAY_UNVERIFIED')
        self.assertEqual(error.exception.diagnostic, {
            'cause': 'GITHUB_EVIDENCE_HTTP_429',
            'source_stage': 'OFFICIAL_BASELINE_RECEIPT_READ_FAILED',
            'completed_replay_races': 0,
        })
        predict.assert_not_called()
        target_result.assert_not_called()

    def test_future_freeze_refuses_late_run_before_loading_weights_or_cards(self):
        late = lambda: clock(self.day + 'T10:46:00+09:00')
        with (patch.object(runner.auxiliary, '_restore_base', return_value=(object(), [], self.baseline, self.report)),
              patch.object(runner.trial, 'load_models') as load,
              patch.object(runner, '_cases') as prepare):
            with self.assertRaisesRegex(runner.settlement.SettlementError, 'LINE_RELATIONSHIP_T15'):
                runner.generate(self.current, repo=None, model_repo=None, private=b'fixture', public=None,
                    destination=object(), client=None, now=late, base_producer='46284792196')
        load.assert_not_called()
        prepare.assert_not_called()

    def test_score_reads_results_only_after_independent_witness_and_keeps_probabilities_encrypted(self):
        self.current.head = 'a' * 40
        self.current.index = {'results': {self.race: [{}]}}
        source = SimpleNamespace(index={'originals': {self.race: {}}})
        forecast = dict(prediction_at=self.day + 'T06:01:00+09:00', starters=list(range(1, 8)),
            trifectas=[{'cars': [1, 2, 3]}], exactas=[{'cars': [1, 2]}],
            line_relationship_support={'role': 2, 'teammate': 1, 'adjacent': 1})
        arms = {arm: {self.race: forecast} for arm in runner.trial.MODEL_SHA256}
        document = dict(runner.auxiliary._base_pins(self.report), arms=arms,
                        forecasts_frozen_at=self.day + 'T06:02:00+09:00')
        proof = dict(producer_started_at=self.day + 'T06:00:00+09:00',
            server_witness_at=self.day + 'T06:10:00+09:00', forecast_cipher_sha256='d'*64,
            packet_sha256='e'*64, **runner._comparison_totals(arms, runner._LINE))
        early = lambda: clock(self.day + 'T07:00:00+09:00')
        late = lambda: clock(self.day + 'T21:00:00+09:00')
        metrics = dict(common_scorable=1, arms={'line_113': {
            'trifecta': {'1': {'hits': 1}}, 'proper_scores': {'joint_top3_log_loss': 1.5}}})
        args = dict(repo=None, private=b'fixture', producer_run='123456789', client=None, base_producer='46284792196')
        with (patch.object(runner.auxiliary, '_restore_base', return_value=(source, [self.race], self.baseline, self.report)),
              patch.object(runner.auxiliary, '_restore_trial', return_value=(document, proof)),
              patch.object(runner.trial, 'validate_arms', return_value=arms),
              patch.object(runner.auxiliary, '_authenticate_independent_readback') as verify,
              patch.object(runner.trial, 'score', return_value=metrics),
              patch.object(runner.codec, 'seal_evidence', return_value=b'opaque-fixture-cipher') as seal,
              patch.object(runner.settlement, '_prefetch_result_ciphers') as fetch,
              patch.object(runner.settlement, '_result_row',
                           return_value={'race_id': self.race, 'result_status': 'VERIFIED_NORMAL'}) as result,
              TemporaryDirectory() as folder):
            ready = runner.evaluate(self.current, now=early, **args)
            self.assertEqual(ready['state'], runner.READY)
            self.assertEqual(ready['target_result_reads'], 0)
            output = Path(folder) / 'scores.sealed.json'
            verify.side_effect = ValueError('unverified clock')
            with self.assertRaisesRegex(ValueError, 'unverified clock'):
                runner.evaluate(self.current, now=late, readback_run='123456790', score_output=output, **args)
            self.assertFalse(output.exists())
            fetch.assert_not_called()
            result.assert_not_called()
            verify.side_effect = None
            verify.return_value = {'independent_readback_run_id': '123456790'}
            summary = runner.evaluate(self.current, now=late, readback_run='123456790', score_output=output, **args)
            self.assertEqual(summary['state'], runner.SCORED)
            self.assertEqual(summary['arms']['line_113']['trifecta']['1']['hits'], 1)
            self.assertNotIn('proper_scores', summary['arms']['line_113'])
            self.assertEqual(summary['probability_score_cipher_sha256'], sha256(output.read_bytes()).hexdigest())
            self.assertEqual(seal.call_args.args[0]['proper_scores']['line_113']['joint_top3_log_loss'], 1.5)
            fetch.assert_called_once()
            result.assert_called_once()
