"""Synthetic protected-run checks for the archived half-lap timing trial."""
from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1 import test_blind_day as blind_fixtures
from scripts import keirin_dt_r1_back_auxiliary_prospective as auxiliary
from scripts import keirin_dt_r1_past_half_lap_prospective as runner


NOW = datetime.fromisoformat('2026-11-30T07:00:00+09:00')
FIRST_CUTOFF = datetime.fromisoformat('2026-11-30T11:02:00+09:00')
BASE_REPORT = dict(source_archive_commit='c'*40, forecast_cipher_sha256='d'*64, projection_sha256='e'*64,
                   registered_races=35, forecast_races=30)
FIRST_DAY_STORE = SimpleNamespace(day=auxiliary.DAY, head='c'*40)
LATER_DAY = '2026-12-01'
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
        model = Mock(MODEL_SHA256=PINS)
        with (patch.object(auxiliary, '_restore_trial', return_value=(doc, LINEAGE)) as restore,
              patch.object(auxiliary, '_restore_base', return_value=(object(), [], {}, BASE_REPORT)),
              patch.object(runner, '_validated_trial', return_value=(ARMS, FIRST_CUTOFF)),
              patch.object(runner.settlement, '_prefetch_result_ciphers') as prefetch):
            receipt = runner.evaluate(FIRST_DAY_STORE, repo=object(), private=b'synthetic', producer_run='123',
                client=object(), models_api=model, now=lambda: NOW)
        self.assertEqual(receipt['state'], runner.READY_STATE)
        self.assertEqual(receipt['target_result_reads'], 0)
        self.assertEqual(restore.call_args.kwargs['saved_state'], runner.SAVED_STATE)
        scope = restore.call_args.kwargs['scope']
        self.assertEqual((scope['day_jst'], scope['base_producer_run_id'], scope['registered_races'],
                          scope['forecast_races']), (auxiliary.DAY, auxiliary.BASE_RUN, 35, 30))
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
                runner.evaluate(FIRST_DAY_STORE, repo=object(), private=b'synthetic', producer_run='123',
                    client=object(), models_api=model, now=lambda: FIRST_CUTOFF - timedelta(minutes=14))
            receipt.assert_not_called()
            with self.assertRaisesRegex(ValueError, 'SCORE_BEFORE_FIRST_CUTOFF'):
                runner.evaluate(FIRST_DAY_STORE, repo=object(), private=b'synthetic', producer_run='123',
                    client=object(), models_api=model, now=lambda: NOW, readback_run='456')
        self.assertEqual(receipt.call_args.kwargs['latest'], FIRST_CUTOFF - timedelta(minutes=15))
        self.assertEqual(receipt.call_args.kwargs['ready_state'], runner.READY_STATE)
        prefetch.assert_not_called()

    def test_later_day_uses_authenticated_base_counts_and_does_not_open_results(self):
        observed = NOW + timedelta(days=1)
        doc = dict(forecasts_frozen_at=observed.isoformat())
        current = SimpleNamespace(day=LATER_DAY, head='c'*40)
        base_report = dict(BASE_REPORT, registered_races=4, forecast_races=2)
        with (patch.object(auxiliary, '_restore_trial', return_value=(doc, LINEAGE)) as restore,
              patch.object(auxiliary, '_restore_base', return_value=(object(), [], {}, base_report)) as base,
              patch.object(runner, '_validated_trial', return_value=(ARMS, FIRST_CUTOFF + timedelta(days=1))),
              patch.object(runner.settlement, '_prefetch_result_ciphers') as results):
            receipt = runner.evaluate(current, repo=object(), private=b'synthetic', producer_run='123',
                base_producer='890', client=object(), models_api=Mock(MODEL_SHA256=PINS), now=lambda: observed)
        self.assertEqual(base.call_args.kwargs['base_run'], '890')
        scope = restore.call_args.kwargs['scope']
        self.assertEqual((scope['day_jst'], scope['base_producer_run_id'], scope['registered_races'],
                          scope['forecast_races']), (LATER_DAY, '890', 4, 2))
        self.assertEqual(receipt['target_result_lookups'], 0)
        results.assert_not_called()

    def test_other_base_with_the_same_day_and_counts_is_held_before_decryption(self):
        observed = NOW + timedelta(days=1)
        scope = dict(schema=runner.SCHEMA, scope=runner.SCOPE, day_jst=LATER_DAY, base_producer_run_id='890',
                     registered_races=4, forecast_races=2, model_sha256=PINS)
        report = dict(scope, base_producer_run_id='891', reader_run_id='123', reader_code_commit='a'*40,
                      state=runner.SAVED_STATE, new_forecasts=2, production_promoted=False,
                      target_result_reads=0, provider_source_requests=0, state_writes=0)
        common = dict(run=dict(status='completed', conclusion='success'), job={})
        client = Mock()
        client.read_run_bundle.return_value = {'producer': common, 'readback': common}
        with (patch.object(auxiliary.origin, '_bundle', return_value=dict(run_id=123, commit='a'*40, report=report)),
              patch.object(auxiliary.codec, 'decrypt_evidence') as decrypt,
              self.assertRaisesRegex(ValueError, 'PRODUCER_RECEIPT')):
            auxiliary._restore_trial(client, '123', b'synthetic', None, lambda: observed,
                                     scope=scope, saved_state=runner.SAVED_STATE)
        decrypt.assert_not_called()

    def test_later_base_uses_all_frozen_members_after_more_official_cards_arrive(self):
        first, second, held, added = ('20261201530' + str(number) for number in range(1, 5))
        observed = NOW + timedelta(days=1)
        cutoff = (FIRST_CUTOFF + timedelta(days=1)).isoformat()
        originals = {rid: dict(race_id=rid, cutoff_at=cutoff) for rid in (first, second, held)}
        later = {**originals, added: dict(race_id=added, cutoff_at=cutoff)}
        source = SimpleNamespace(index={'originals': originals})
        current = SimpleNamespace(day=LATER_DAY, head='c'*40, index={'originals': later})
        registry = {'registered_race_ids': list(later)}
        archive = {}

        def prediction(rid):
            if rid == added:
                return None
            if rid == held:
                raise ValueError('PRERACE_SOURCE_OR_FORECAST_UNVERIFIED')
            earlier = (observed - timedelta(minutes=1)).isoformat()
            return dict(blind_fixtures.forecast(rid), day=LATER_DAY, cutoff_at=cutoff, prediction_at=earlier), earlier

        def freeze(packet, forecasts):
            archive.update(packet=packet, forecasts=forecasts)
            return BASE_REPORT['forecast_cipher_sha256']

        auxiliary.blind.evaluate_day(LATER_DAY, list(later), prediction, freeze,
            lambda rid: dict(race_id=rid, day=LATER_DAY, result_status='MISSING_SAVED_RESULT'), now=lambda: observed)
        packet, frozen = archive['packet'], archive['forecasts']
        report = dict(BASE_REPORT, registered_races=4, forecast_races=2)
        with (patch.object(auxiliary.blind, '_restore_private_projection', return_value=(packet, frozen, report)) as load,
              patch.object(auxiliary.blind, '_frozen_source', return_value=source),
              patch.object(auxiliary.settlement, '_load_registry', return_value=registry)):
            _, races, forecasts, _ = auxiliary._restore_base(current, repo=object(), client=object(),
                private=b'synthetic', now=observed, base_run='890')
            self.assertEqual(races, [first, second, held, added])
            self.assertEqual(forecasts.keys(), {first, second})
            for altered in ({first: frozen[first]}, {first: frozen[first], held: frozen[second]}):
                load.return_value = (packet, altered, report)
                with self.assertRaisesRegex(ValueError, 'BLIND_DAY_PRODUCER_REGISTRY'):
                    auxiliary._restore_base(current, repo=object(), client=object(), private=b'synthetic',
                                             now=observed, base_run='890')

    def test_later_producer_rejects_an_envelope_for_another_day(self):
        sealed = NOW + timedelta(days=1)
        scope = dict(schema=runner.SCHEMA, scope=runner.SCOPE, day_jst=LATER_DAY, base_producer_run_id='890',
                     registered_races=4, forecast_races=2, model_sha256=PINS)
        raw = b'synthetic ciphertext'
        report = dict(scope, reader_run_id='123', reader_code_commit='a'*40, state=runner.SAVED_STATE,
                      new_forecasts=2, production_promoted=False, target_result_reads=0,
                      provider_source_requests=0, state_writes=0, forecasts_frozen_at=sealed.isoformat(),
                      forecast_cipher_sha256=sha256(raw).hexdigest())
        common = dict(run=dict(status='completed', conclusion='success'), job={},
                      artifact=dict(created_at=sealed.isoformat()))
        client = Mock()
        client.read_run_bundle.return_value = {'producer': common, 'readback': common}
        reader = dict(run_id=123, commit='a'*40, report=report, started_at=sealed - timedelta(minutes=1),
                      completed_at=sealed + timedelta(minutes=1))
        with (patch.object(auxiliary.origin, '_bundle', return_value=reader),
              patch.object(auxiliary.blind, '_cipher_member', return_value=raw),
              patch.object(auxiliary.origin, '_json_report', return_value=dict(day_jst=auxiliary.DAY,
                                                                               observed_at=sealed.isoformat())),
              patch.object(auxiliary.codec, 'decrypt_evidence') as decrypt,
              self.assertRaisesRegex(ValueError, 'PRODUCER_CIPHER')):
            auxiliary._restore_trial(client, '123', b'synthetic', None, lambda: sealed + timedelta(minutes=2),
                                     scope=scope, saved_state=runner.SAVED_STATE)
        decrypt.assert_not_called()

    def test_later_day_accepts_a_distinct_explicit_base_for_each_operation(self):
        shared = dict(repo=None, day=LATER_DAY, private_root=None, owner_public_pem=None,
                      owner_private_pem=b'synthetic', now=lambda: NOW + timedelta(days=1))
        with patch.object(runner.continuation, '_runtime', side_effect=RuntimeError('fixture reached runtime')):
            for valid in (dict(base_producer='890', cipher_output=object()),
                          dict(base_producer='890', rescore_producer='123', readback_run='456')):
                with self.subTest(args=tuple(valid)), self.assertRaisesRegex(RuntimeError, 'fixture reached runtime'):
                    runner.run(**shared, **valid)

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

    def test_later_day_requires_distinct_base_and_holds_future_dates(self):
        shared = dict(repo=None, day=LATER_DAY, private_root=None, owner_public_pem=None,
                      owner_private_pem=b'synthetic', now=lambda: NOW + timedelta(days=1))
        with patch.object(runner.continuation, '_runtime') as runtime:
            for invalid in (dict(rescore_producer='123'),
                            dict(base_producer='123', rescore_producer='123'),
                            dict(base_producer='890', rescore_producer='123', readback_run='890')):
                with self.subTest(args=tuple(invalid)), self.assertRaisesRegex(ValueError, 'FIXED_TRIAL_ARGUMENTS'):
                    runner.run(**shared, **invalid)
            with self.assertRaisesRegex(ValueError, 'FUTURE_DAY'):
                runner.run(**dict(shared, now=lambda: NOW), base_producer='890', cipher_output=object())
        runtime.assert_not_called()


if __name__ == '__main__':
    unittest.main()
