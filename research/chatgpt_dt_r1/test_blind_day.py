"""Synthetic verification for the result-blind date replay."""
from contextlib import redirect_stderr
from datetime import datetime
from io import StringIO
from itertools import permutations
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1 import public_shortlists
from scripts import keirin_dt_r1_blind_day as blind


DAY = '2026-11-29'
RACES = ('202611293501', '202611293502', '202611293504')
NOW = datetime.fromisoformat('2026-11-29T21:00:00+09:00')
CUTOFF = '2026-11-29T14:00:00+09:00'
AS_OF = '2026-11-29T13:45:00+09:00'


def forecast(rid):
    return dict(race_id=rid, day=DAY, cohort='prospective', status='READY',
        model_id=public_shortlists.MODEL, model_sha256=public_shortlists.MODEL_SHA,
        input_sha256='a' * 64, cutoff_at=CUTOFF, prediction_at=AS_OF,
        trifectas=[dict(cars=list(cars), probability=1/6) for cars in permutations((1, 2, 3), 3)],
        exactas=[dict(cars=list(cars), probability=1/6) for cars in permutations((1, 2, 3), 2)])


class BlindDayTests(unittest.TestCase):
    def test_every_forecast_and_hold_is_frozen_before_any_result(self):
        events = []

        def predict(rid):
            events.append(('predict', rid))
            return (forecast(rid), AS_OF) if rid != RACES[2] else None

        def freeze(packet, private_forecasts):
            events.append(('freeze', len(packet['races'])))
            self.assertEqual(tuple(private_forecasts), RACES[:2])
            self.assertEqual(packet['races'][0]['adaptive_trifecta_points'], 2)
            self.assertEqual(packet['races'][2]['forecast_status'], 'SAVED_PRERACE_SOURCE_MISSING')
            self.assertNotIn('official_top3', str(packet))
            self.assertNotIn('probability', str(packet))
            return 'b' * 64

        def result(rid):
            events.append(('result', rid))
            if rid == RACES[1]:
                return dict(race_id=rid, day=DAY, result_status='MISSING_SAVED_RESULT')
            return dict(race_id=rid, day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3])

        summary = blind.evaluate_day(DAY, RACES, predict, freeze, result, now=lambda: NOW)
        self.assertEqual(events, [*(('predict', r) for r in RACES), ('freeze', 3),
                                  *(('result', r) for r in RACES)])
        self.assertEqual(summary['registered_races'], 3)
        self.assertEqual(summary['forecast_races'], 2)
        self.assertEqual(summary['official_scorable'], 2)
        self.assertEqual(summary['common_scorable'], 1)
        self.assertEqual(summary['trifecta']['1'], dict(hits=1, all_target_rate=.5, predicted_rate=1.))
        self.assertEqual(summary['adaptive_trifecta']['hits'], 1)
        self.assertEqual(summary['adaptive_point_counts'], {'2': 2})
        self.assertEqual(summary['forecast_holds'], {'SAVED_PRERACE_SOURCE_MISSING': 1})
        for value in (*RACES, 'probability', 'trifecta_top12', 'exacta_top2', 'official_top3'):
            self.assertNotIn(value, str(summary))

    def test_failed_freeze_cannot_open_results(self):
        result = Mock()
        freeze = Mock(side_effect=OSError('failed to persist test batch'))
        with self.assertRaises(OSError):
            blind.evaluate_day(DAY, RACES, lambda rid: (forecast(rid), AS_OF), freeze, result, now=lambda: NOW)
        result.assert_not_called()

    def test_runtime_writes_encrypted_artifact_before_target_prefetch(self):
        rid = RACES[0]
        pin = 'c' * 40
        original = {'cutoff_at': CUTOFF}
        store = SimpleNamespace(index={'originals': {rid: original}}, read=Mock(return_value={}))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cipher = root / 'forecast.sealed.json'

            def prefetch_result(*_):
                self.assertEqual(cipher.read_bytes(), b'encrypted-fixture')

            ready = ({'result_rows': []}, AS_OF, {})
            result = {'race_id': rid, 'day': DAY, 'result_status': 'VERIFIED_NORMAL', 'top3': [1, 2, 3]}
            with (patch.object(blind.continuation, '_runtime', return_value=(root, root, DAY, b'public', pin)),
                  patch.object(blind.archive, '_cmd'), patch.object(blind, 'OfficialHistory'),
                  patch.object(blind.records, 'fetch_partial_head', return_value=pin),
                  patch.object(blind.records, 'RecordStore', return_value=store),
                  patch.object(blind.records, 'prefetch_original_sources'),
                  patch.object(blind.records, 'admit_original', return_value=({'snapshot': {'as_of': AS_OF}}, {})),
                  patch.object(blind.shadow, 'load_frozen', return_value=(object(), object())),
                  patch.object(blind.shadow, '_candidate', return_value=ready),
                  patch.object(blind, 'forecast_row', return_value=forecast(rid)),
                  patch.object(blind.settlement, '_load_registry', return_value={'registered_race_ids': [rid]}),
                  patch.object(blind.settlement, '_prefetch_result_ciphers', side_effect=prefetch_result) as before_result,
                  patch.object(blind.settlement, '_result_row', return_value=result) as read_result,
                  patch.object(blind.codec, 'seal_evidence', return_value=b'encrypted-fixture') as seal,
                  patch.dict(blind.os.environ, {'GITHUB_RUN_ID': '123'}), redirect_stderr(StringIO())):
                summary = blind.run(repo=root, private_root=root, owner_public_pem=root / 'key.pem',
                    owner_private_pem=b'private', day=DAY, cipher_output=cipher, now=lambda: NOW)
            self.assertEqual(summary['common_scorable'], 1)
            self.assertEqual(summary['source_archive_commit'], pin)
            self.assertEqual(seal.call_args.args[0]['forecasts'][rid]['race_id'], rid)
            before_result.assert_called_once_with(store, [rid])
            read_result.assert_called_once_with(store, rid, b'private', original, NOW)
