"""Exercise the shared protected runner with the third-place comparison."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from research.chatgpt_dt_r1.policy import clock
from scripts import keirin_dt_r1_blind_day as blind_day
from scripts import keirin_dt_r1_line_relationship_prospective as runner


class OfficialBackThirdRunTests(TestCase):
    day = '2026-12-01'
    race = '202612015301'
    base_at = day + 'T07:00:00+09:00'
    new_at = day + 'T07:20:00+09:00'
    baseline = {race: {'cutoff_at': day + 'T11:00:00+09:00'}}
    report = dict(day_jst=day, registered_races=35, forecast_races=1, source_archive_commit='a'*40,
                  forecast_cipher_sha256='b'*64, projection_sha256='c'*64,
                  state=blind_day.PROSPECTIVE_BASELINE_SAVED)
    base = dict(context_as_of=base_at)
    fixed = dict(starters=[1, 2, 3, 4], trifectas=[{'cars': [1, 2, 3]}], exactas=[{'cars': [1, 2]}])
    predicted = dict(fixed, trifectas=[{'cars': [1, 2, 4]}])

    def setUp(self):
        self.current = SimpleNamespace(day=self.day)
        self.api = SimpleNamespace(
            MODEL_SHA256={'order_106': 'd'*64, 'third_back_uniform': 'e'*64, 'third_back_predicted': 'f'*64},
            ARCHIVE_COMMIT='9'*40, MODEL_HOLD_REASONS=frozenset(),
            load_models=lambda *_: object(),
            predict=lambda *_, prediction_at: {arm: dict(pick, prediction_at=prediction_at) for arm, pick in
                [('order_106', self.fixed), ('third_back_uniform', self.fixed), ('third_back_predicted', self.predicted)]},
            validate_arms=lambda arms: arms,
        )
        self.study = runner._Study(self.api, 'BACK_THIRD', 'FIXTURE_SCOPE', 'PRIOR_FIXTURE_HISTORY', False)

    def generate(self, destination, now):
        return runner.generate(self.current, repo=None, model_repo=None, private=b'private', public=b'public',
            destination=destination, client=None, now=now, base_producer='46284792196', study=self.study)

    def test_audit_uses_original_input_in_memory_and_never_reads_target_result(self):
        late = lambda: clock(self.day + 'T12:00:00+09:00')
        with (patch.object(runner.auxiliary, '_restore_base', return_value=(None, [], self.baseline, self.report)),
              patch.object(runner, '_cases', return_value=[(self.race, self.base, None)]),
              patch.object(self.api, 'predict', wraps=self.api.predict) as predict,
              patch.object(runner.codec, 'seal_evidence') as seal,
              patch.object(runner.settlement, '_result_row') as result):
            receipt = self.generate(None, late)
        predict.assert_called_once()
        self.assertEqual(predict.call_args.kwargs, {'prediction_at': self.base_at})
        self.assertEqual(receipt['state'], 'BACK_THIRD_OFFICIAL_INPUTS_AND_WEIGHTS_VERIFIED')
        self.assertEqual(receipt['top1_changes_vs_uniform'], {'trifectas': 1, 'exactas': 0})
        self.assertEqual(receipt['target_result_reads'], 0)
        self.assertEqual(receipt['replayed_candidate_distributions'], 3)
        self.assertNotIn('arms', receipt)
        seal.assert_not_called()
        result.assert_not_called()

    def test_seal_uses_real_clock_and_only_the_encrypted_packet_has_forecasts(self):
        with (TemporaryDirectory() as folder,
              patch.object(runner.auxiliary, '_restore_base', return_value=(None, [], self.baseline, self.report)),
              patch.object(runner, '_cases', return_value=[(self.race, self.base, None)]),
              patch.object(runner.codec, 'seal_evidence', return_value=b'cipher') as seal,
              patch.object(runner.settlement, '_result_row') as result):
            output = Path(folder) / 'cipher.json'
            receipt = self.generate(output, lambda: clock(self.new_at))
            self.assertEqual(output.read_bytes(), b'cipher')
        packet, _, day, frozen_at = seal.call_args.args
        self.assertEqual((day, clock(frozen_at)), (self.day, clock(self.new_at)))
        self.assertEqual(packet['schema'], 'DT_R1_OFFICIAL_BACK_THIRD_PROSPECTIVE_V1')
        self.assertEqual(set(packet['arms']), self.api.MODEL_SHA256.keys())
        self.assertEqual(clock(packet['arms']['order_106'][self.race]['prediction_at']), clock(self.new_at))
        self.assertNotIn('arms', receipt)
        self.assertEqual(receipt['state'], 'BACK_THIRD_PROSPECTIVE_CIPHER_SAVED')
        result.assert_not_called()

    def test_future_candidate_and_reader_reject_retrospective_baseline_before_downstream_work(self):
        replay = dict(self.report, state='HOLD_NO_VERIFIED_COMMON_RACE')
        now = lambda: clock(self.new_at)
        with (patch.object(runner.auxiliary, '_restore_base', return_value=(None, [], self.baseline, replay)),
              patch.object(self.api, 'load_models') as load,
              patch.object(runner.auxiliary, '_restore_trial') as restore):
            with self.assertRaisesRegex(runner.settlement.SettlementError, 'BACK_THIRD_PROSPECTIVE_BASELINE$'):
                self.generate(object(), now)
            with self.assertRaisesRegex(runner.settlement.SettlementError, 'BACK_THIRD_PROSPECTIVE_BASELINE$'):
                runner.evaluate(self.current, repo=None, private=b'private', producer_run='444',
                    client=None, now=now, base_producer='46284792196', study=self.study)
            load.assert_not_called()
            restore.assert_not_called()

    def test_readback_checks_third_place_receipt_and_does_not_access_results(self):
        arms = self.api.predict(None, prediction_at=self.new_at)
        arms = {arm: {self.race: forecast} for arm, forecast in arms.items()}
        document = dict(runner.auxiliary._base_pins(self.report), arms=arms, forecasts_frozen_at=self.new_at)
        proof = dict(producer_started_at=self.base_at, server_witness_at=self.new_at, packet_sha256='e'*64,
            forecast_cipher_sha256='d'*64, support={'compared_races': 1, 'rider_rows': 4},
            top1_changes_vs_uniform={'trifectas': 1, 'exactas': 0},
            top1_changes_vs_order_106={'trifectas': 1, 'exactas': 0})
        with (patch.object(runner.auxiliary, '_restore_base', return_value=(None, [], self.baseline, self.report)),
              patch.object(runner.auxiliary, '_restore_trial', return_value=(document, proof)) as restore,
              patch.object(runner.settlement, '_prefetch_result_ciphers') as fetch,
              patch.object(runner.settlement, '_result_row') as result):
            kwargs = dict(repo=None, private=b'private', producer_run='444', client=None,
                now=lambda: clock(self.new_at), base_producer='46284792196', study=self.study)
            receipt = runner.evaluate(self.current, **kwargs)
            self.assertEqual(receipt['state'], 'BACK_THIRD_PROSPECTIVE_READY_FOR_OFFICIAL_RESULTS')
            self.assertEqual(restore.call_args.kwargs['saved_state'], 'BACK_THIRD_PROSPECTIVE_CIPHER_SAVED')
            self.assertEqual(receipt['target_result_lookups'], 0)
            proof['top1_changes_vs_uniform'] = {'trifectas': 0, 'exactas': 0}
            with self.assertRaisesRegex(runner.settlement.SettlementError, 'BACK_THIRD_SUPPORT_OR_ORDER_RECEIPT'):
                runner.evaluate(self.current, **kwargs)
        fetch.assert_not_called()
        result.assert_not_called()
