"""Synthetic protected-run checks for the archived half-lap timing trial."""
from datetime import datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import keirin_dt_r1_back_auxiliary_prospective as auxiliary
from scripts import keirin_dt_r1_past_half_lap_prospective as runner


NOW = datetime.fromisoformat('2026-11-30T07:00:00+09:00')
FIRST_CUTOFF = datetime.fromisoformat('2026-11-30T11:02:00+09:00')
BASE_REPORT = dict(source_archive_commit='c'*40, forecast_cipher_sha256='d'*64, projection_sha256='e'*64)
PINS = {'timed_106': '1'*64, 'past_half_lap': '2'*64}
ARMS = {arm: {} for arm in ('frozen_dt_r1', *runner.ARMS)}
CHANGES = {arm: dict(trifecta=0, exacta=0) for arm in ('frozen_dt_r1', 'past_half_lap')}
LINEAGE = dict(server_witness_at=NOW.isoformat(), forecast_cipher_sha256='a'*64, packet_sha256='b'*64,
               timing_support=dict(races=0, timed_rider_rows=0, rider_rows=0), top1_changes_vs_timed_106=CHANGES)


class HalfLapRunnerTests(unittest.TestCase):
    def test_restored_calculation_time_must_fall_inside_the_producer_job_and_seal(self):
        generated = NOW + timedelta(minutes=1)
        sealed = NOW + timedelta(minutes=2)
        lineage = dict(producer_started_at=NOW.isoformat(), server_witness_at=(sealed + timedelta(minutes=1)).isoformat())
        baseline = {'race': {'cutoff_at': FIRST_CUTOFF.isoformat()}}
        arms = {arm: {'race': {'prediction_at': generated.isoformat()}} for arm in runner.ARMS}
        doc = dict(auxiliary._base_pins(BASE_REPORT), arms=arms, forecasts_frozen_at=sealed.isoformat())
        model = Mock()
        _, earliest = runner._validated_trial(doc, baseline, BASE_REPORT, lineage, model)
        self.assertEqual(earliest, FIRST_CUTOFF)
        model.validate_arms.assert_called_once()
        for invalid in (NOW - timedelta(minutes=1), sealed + timedelta(seconds=1)):
            arms['past_half_lap']['race']['prediction_at'] = invalid.isoformat()
            with self.assertRaisesRegex(ValueError, 'FORECAST_GENERATION_CLOCK'):
                runner._validated_trial(doc, baseline, BASE_REPORT, lineage, model)

    def test_early_readback_never_opens_results(self):
        doc = dict(forecasts_frozen_at=NOW.isoformat())
        current = SimpleNamespace(head='c'*40)
        model = Mock(MODEL_SHA256=PINS)
        with (patch.object(auxiliary, '_restore_trial', return_value=(doc, LINEAGE)) as restore,
              patch.object(auxiliary, '_restore_base', return_value=(object(), [], {}, BASE_REPORT)),
              patch.object(runner, '_validated_trial', return_value=(ARMS, FIRST_CUTOFF)),
              patch.object(runner.settlement, '_prefetch_result_ciphers') as prefetch):
            receipt = runner.evaluate(current, repo=object(), private=b'synthetic', producer_run='123',
                client=object(), models_api=model, now=lambda: NOW)
        self.assertEqual(receipt['state'], runner.READY_STATE)
        self.assertEqual(receipt['target_result_reads'], 0)
        self.assertEqual(restore.call_args.kwargs['saved_state'], runner.SAVED_STATE)
        prefetch.assert_not_called()

    def test_validated_readback_cannot_open_results_until_first_cutoff(self):
        doc = dict(forecasts_frozen_at=NOW.isoformat())
        model = Mock(MODEL_SHA256=PINS)
        with (patch.object(auxiliary, '_restore_trial', return_value=(doc, LINEAGE)),
              patch.object(auxiliary, '_restore_base', return_value=(object(), [], {}, BASE_REPORT)),
              patch.object(runner, '_validated_trial', return_value=(ARMS, FIRST_CUTOFF)),
              patch.object(auxiliary, '_authenticate_independent_readback', return_value={}) as receipt,
              patch.object(runner.settlement, '_prefetch_result_ciphers') as prefetch):
            with self.assertRaisesRegex(ValueError, 'INDEPENDENT_READBACK_DEADLINE'):
                runner.evaluate(object(), repo=object(), private=b'synthetic', producer_run='123',
                    client=object(), models_api=model, now=lambda: FIRST_CUTOFF - timedelta(minutes=14))
            receipt.assert_not_called()
            with self.assertRaisesRegex(ValueError, 'SCORE_BEFORE_FIRST_CUTOFF'):
                runner.evaluate(object(), repo=object(), private=b'synthetic', producer_run='123',
                    client=object(), models_api=model, now=lambda: NOW, readback_run='456')
        self.assertEqual(receipt.call_args.kwargs['latest'], FIRST_CUTOFF - timedelta(minutes=15))
        self.assertEqual(receipt.call_args.kwargs['ready_state'], runner.READY_STATE)
        prefetch.assert_not_called()

    def test_incorrect_run_arguments_fail_before_entering_protected_runtime(self):
        shared = dict(repo=None, day=auxiliary.DAY, private_root=None,
                      owner_public_pem=None, owner_private_pem=b'synthetic')
        with patch.object(runner.continuation, '_runtime') as runtime:
            for invalid in (dict(rescore_producer='123', readback_run='123'),
                            dict(base_producer='123', cipher_output=object()),
                            dict(base_producer=auxiliary.BASE_RUN, cipher_output=object(), readback_run='123')):
                with self.subTest(args=tuple(invalid)), self.assertRaisesRegex(ValueError, 'FIXED_TRIAL_ARGUMENTS'):
                    runner.run(**shared, **invalid)
        runtime.assert_not_called()


if __name__ == '__main__':
    unittest.main()
