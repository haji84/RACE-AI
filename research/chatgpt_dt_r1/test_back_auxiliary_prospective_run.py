"""Invented forecasts exercise the protected auxiliary runner gates."""
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1 import back_auxiliary_prospective as models_api
from research.chatgpt_dt_r1 import test_back_auxiliary_prospective as fixtures
from scripts import keirin_dt_r1_back_auxiliary_prospective as runner


class AuxiliaryRunnerTests(unittest.TestCase):
    def test_late_or_missing_independent_readback_fails_before_results_are_accessed(self):
        cutoff = datetime.fromisoformat(fixtures.CUTOFF)
        document = {'forecasts_frozen_at': (cutoff - timedelta(hours=2)).isoformat()}
        lineage = {'server_witness_at': document['forecasts_frozen_at'], 'forecast_cipher_sha256': 'a'*64,
                   'packet_sha256': 'b'*64, 'producer_job_id': 3, 'reader_code_commit': 'a'*40}
        receipt = dict(source_archive_commit='c'*40, forecast_cipher_sha256='d'*64, projection_sha256='e'*64)
        with (patch.object(runner, '_restore_trial', return_value=(document, lineage)),
              patch.object(runner, '_restore_base', return_value=(object(), (), {}, receipt)),
              patch.object(runner, '_validated_trial', return_value=({}, cutoff)),
              patch.object(runner.settlement, '_prefetch_result_ciphers') as prefetch):
            for time in (cutoff - timedelta(minutes=5), cutoff + timedelta(hours=1)):
                with self.subTest(time=time), self.assertRaisesRegex(ValueError, 'INDEPENDENT_READBACK_DEADLINE'):
                    runner.evaluate(SimpleNamespace(head='f'*40), repo=object(), private=b'fixture',
                        producer_run='123', client=object(), models_api=models_api, now=lambda: time)
        prefetch.assert_not_called()

    def test_early_readback_authenticates_and_does_not_read_target_results(self):
        at = datetime.fromisoformat('2026-11-30T06:30:00+09:00')
        runs = ('30', '35')
        forecasts = {name: {} for name in ('frozen_dt_r1', 'direct', 'back_auxiliary')}
        document = {'forecasts_frozen_at': at.isoformat(), 'base_producer_run_id': runner.BASE_RUN}
        lineage = {'server_witness_at': at.isoformat(), 'forecast_cipher_sha256': 'a'*64, 'packet_sha256': 'b'*64,
                   'producer_job_id': 3, 'reader_code_commit': 'a'*40}
        source = SimpleNamespace(index={'originals': {}})
        base_report = dict(source_archive_commit='c'*40, forecast_cipher_sha256='d'*64, projection_sha256='e'*64)
        with (patch.object(runner, '_restore_trial', return_value=(document, lineage)) as restore,
              patch.object(runner, '_restore_base', return_value=(source, runs, {}, base_report)) as base,
              patch.object(runner, '_validated_trial', return_value=(forecasts, at + timedelta(hours=1))) as check,
              patch.object(runner.settlement, '_prefetch_result_ciphers') as prefetch,
              patch.object(runner.settlement, '_result_row') as result):
            report = runner.evaluate(SimpleNamespace(head='f'*40), repo=object(), private=b'fixture',
                producer_run='123', client=object(),
                models_api=Mock(MODEL_SHA256={'direct': '1'*64, 'back_auxiliary': '2'*64}), now=lambda: at)
        self.assertEqual(report['state'], 'BACK_AUXILIARY_PROSPECTIVE_READY_FOR_OFFICIAL_RESULTS')
        self.assertEqual(report['target_result_reads'], 0)
        restore.assert_called_once()
        base.assert_called_once()
        check.assert_called_once()
        prefetch.assert_not_called()
        result.assert_not_called()

    def test_independent_readback_binds_artifact_contents_and_server_deadline(self):
        at = datetime.fromisoformat('2026-11-30T06:30:00+09:00')
        producer = dict(producer_job_id=3, reader_code_commit='c'*40, server_witness_at=at.isoformat())
        expected = dict(producer_run_id='123', forecast_cipher_sha256='a'*64)
        receipt = dict(expected, reader_run_id='456', reader_code_commit='c'*40,
                       readback_verified_at=(at + timedelta(minutes=3)).isoformat(),
                       state='BACK_AUXILIARY_PROSPECTIVE_READY_FOR_OFFICIAL_RESULTS',
                       target_result_reads=0, target_result_lookups=0, common_scorable=0)
        reader = dict(run_id=456, job_id=4, commit='c'*40, report=receipt, archive_sha256='f'*64,
                      started_at=at + timedelta(minutes=2), completed_at=at + timedelta(minutes=5))
        raw = dict(run=dict(status='completed', conclusion='success'),
                   artifact=dict(created_at=(at + timedelta(minutes=4)).isoformat()))
        client = Mock()
        client.read_run_bundle.return_value = {'readback': raw}
        deadline = at + timedelta(minutes=6)
        with patch.object(runner.origin, '_bundle', return_value=reader):
            witness = runner._authenticate_independent_readback(client, '456', producer=producer,
                                                                 expected=expected, latest=deadline)
            self.assertEqual(witness['independent_readback_job_id'], 4)
            with self.assertRaisesRegex(ValueError, 'INDEPENDENT_READBACK_DEADLINE'):
                runner._authenticate_independent_readback(client, '456', producer=producer,
                                                          expected=expected, latest=at + timedelta(minutes=4))
            receipt['forecast_cipher_sha256'] = 'b'*64
            with self.assertRaisesRegex(ValueError, 'INDEPENDENT_READBACK_BINDING'):
                runner._authenticate_independent_readback(client, '456', producer=producer,
                                                          expected=expected, latest=deadline)

    def test_only_on_time_server_witness_accepts_same_full_model_arms(self):
        rid = fixtures.REGISTRY[0]
        now = datetime.fromisoformat('2026-11-30T06:30:00+09:00')
        photo = dict(source_archive_commit='c'*40, forecast_cipher_sha256='d'*64, projection_sha256='e'*64)
        base = {rid: fixtures._forecast('frozen_dt_r1', rid, (1, 2, 3))}
        arms = {arm: {rid: fixtures._forecast(arm, rid, (1, 3, 2))} for arm in runner.ARMS}
        doc = dict(runner._base_pins(photo), arms=arms, forecasts_frozen_at=now.isoformat())
        ok = {'server_witness_at': (now + timedelta(minutes=5)).isoformat()}
        checked, cutoff = runner._validated_trial(doc, base, photo, ok, models_api)
        self.assertEqual(checked.keys(), models_api.ARM_PINS.keys())
        with self.assertRaisesRegex(ValueError, 'BACK_AUXILIARY_SERVER_T15'):
            runner._validated_trial(doc, base, photo, {'server_witness_at': cutoff.isoformat()}, models_api)
        arms['direct'][rid]['input_sha256'] = '9'*64
        with self.assertRaisesRegex(ValueError, 'COMMON_INPUT'):
            runner._validated_trial(doc, base, photo, ok, models_api)

    def test_producer_uses_saved_clocks_and_writes_only_after_matching_all_inputs(self):
        rid = fixtures.REGISTRY[0]
        at = datetime.fromisoformat('2026-11-30T06:30:00+09:00')
        base = {rid: fixtures._forecast('frozen_dt_r1', rid, (1, 2, 3))}
        source = Mock()
        source.index = {'originals': {rid: 'fixture-meta'}}
        report = dict(source_archive_commit='c'*40, forecast_cipher_sha256='d'*64, projection_sha256='e'*64)
        row = fixtures._card()
        candidate = {arm: fixtures._forecast(arm, rid, (1, 3, 2)) for arm in runner.ARMS}
        with (TemporaryDirectory() as folder,
              patch.object(runner, '_restore_base', return_value=(source, [rid], base, report)),
              patch.object(runner.records, 'prefetch_original_sources') as prefetch_source,
              patch.object(runner.records, 'admit_original', return_value=({}, {})),
              patch.object(runner.shadow, '_source_verifier', return_value=object()),
              patch.object(runner.official_inputs, 'prepare', return_value=row) as prepare,
              patch.object(models_api, 'load_models', return_value={}),
              patch.object(models_api, 'predict', return_value=candidate),
              patch.object(runner.codec, 'seal_evidence', return_value=b'cipher') as seal,
              patch.object(runner.settlement, '_prefetch_result_ciphers') as result_blobs):
            path = Path(folder) / 'output.sealed.json'
            output = runner.freeze(object(), repo=Path('/archive'), model_repo=Path('/model'), private=b'fixture',
                public=b'fixture', destination=path, client=object(), models_api=models_api, now=lambda: at)
            self.assertEqual(path.read_bytes(), b'cipher')
            prepare.assert_called_once()
            self.assertEqual(prepare.call_args.kwargs['prediction_at'], fixtures.INPUT)
            self.assertNotIn('history_records', prepare.call_args.kwargs)
            prefetch_source.assert_called_once_with(source, [rid])
            result_blobs.assert_not_called()
            self.assertEqual(output['target_result_reads'], 0)
            self.assertNotIn(rid, json.dumps(output))
            self.assertEqual(seal.call_args.args[0]['arms'].keys(), set(runner.ARMS))
            self.assertNotIn('frozen_dt_r1', seal.call_args.args[0]['arms'])
            with self.assertRaisesRegex(ValueError, 'BACK_AUXILIARY_T15'):
                runner.freeze(object(), repo=Path('/archive'), model_repo=Path('/model'), private=b'fixture',
                    public=b'fixture', destination=Path(folder) / 'late.sealed.json', client=object(),
                    models_api=models_api, now=lambda: datetime.fromisoformat(fixtures.CUTOFF))
            self.assertFalse((Path(folder) / 'late.sealed.json').exists())


if __name__ == '__main__':
    unittest.main()
