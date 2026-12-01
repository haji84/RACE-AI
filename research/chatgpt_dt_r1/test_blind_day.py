"""Synthetic verification for the result-blind date replay."""
from contextlib import redirect_stderr
from datetime import datetime, timedelta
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
    def test_line_hold_supplement_freezes_only_bound_forecasts_without_results(self):
        from research.chatgpt_dt_r1 import official_line_hold_inputs as line_hold

        rid = RACES[-1]
        card = dict(official_cutoff_at=CUTOFF, line_status='CONTESTED', source_sha256='b'*64)
        archived = dict(forecast(rid), cohort='retrospective', prediction_at=None, cutoff_at=None)
        target = dict(cohort='prospective', available_at='2026-11-29T11:00:00+09:00')
        store = SimpleNamespace(head='c'*40)
        with (TemporaryDirectory() as directory,
              patch.object(line_hold, 'restore_cards', return_value=({rid: (card, {})}, 0)),
              patch.object(line_hold, '_target', return_value=target),
              patch.object(line_hold, 'forecast_target', return_value=archived) as score,
              patch.object(blind.settlement, '_load_registry', return_value={'registered_race_ids': list(RACES)}),
              patch.object(blind.settlement, '_prefetch_result_ciphers') as prefetch,
              patch.object(blind.settlement, '_result_row') as result_row,
              patch.object(blind.shadow, 'load_frozen', return_value=(object(), object())),
              patch.object(blind, 'OfficialHistory'),
              patch.object(blind.codec, 'seal_evidence', return_value=b'cipher') as seal):
            destination = Path(directory) / 'forecast.sealed.json'
            report = blind._line_hold_supplement(repo=Path('.'), store=store, day=DAY, source_run='123', public=b'pub',
                private=b'key', cipher_output=destination, now=lambda: NOW)
            self.assertEqual(destination.read_bytes(), b'cipher')
        prefetch.assert_not_called()
        result_row.assert_not_called()
        self.assertEqual(score.call_args.args[0]['cohort'], 'retrospective')
        self.assertEqual(datetime.fromisoformat(score.call_args.args[1]), datetime.fromisoformat(CUTOFF) - timedelta(minutes=15))
        self.assertEqual(set(seal.call_args.args[0]['forecasts']), {rid})
        self.assertEqual(report['registered_races'], 3)
        self.assertEqual(report['forecast_races'], 1)
        self.assertEqual(report['results_read'], 0)
        self.assertNotIn(rid, str(report))

    def test_tactics_audit_binds_each_row_to_frozen_source_and_clock_before_counting(self):
        for include_back in (False, True):
            with self.subTest(include_back=include_back):
                self._check_tactics_audit_source_binding(include_back)

    def _check_tactics_audit_source_binding(self, include_back):
        source_pin, head = 'a' * 40, 'b' * 40
        first, second = RACES[:2]
        originals = {rid: {'race_id': rid} for rid in (first, second)}
        source = SimpleNamespace(index={'originals': originals}, read=Mock(return_value={}))
        source_hash = 'c' * 64
        forecasts = {rid: dict(forecast(rid), source_attestation_sha256=source_hash) for rid in (first, second)}
        receipt = dict(source_archive_commit=source_pin, forecast_cipher_sha256='d' * 64,
                       projection_sha256='a' * 64)
        ready = dict(race_id=first, day=DAY, input_sha256=forecasts[first]['input_sha256'],
            source_attestation_sha256=source_hash, context_as_of=AS_OF, result_rows=[])
        changed = dict(ready, race_id=second, source_attestation_sha256='e' * 64)

        with (patch.object(blind, '_restore_private_projection', return_value=({}, forecasts, receipt)),
              patch.object(blind.archive, '_cmd', return_value=(0, '')) as lineage,
              patch.object(blind.records, 'RecordStore', return_value=source) as record_store,
              patch.object(blind.records, 'prefetch_original_sources'),
              patch.object(blind, '_verify_frozen_races'),
              patch.object(blind.settlement, '_load_registry', return_value={'registered_race_ids': list(RACES)}),
              patch.object(blind.records, 'admit_original', return_value=({'source': 'fixture'}, {})),
              patch.object(blind.shadow, '_source_verifier', return_value=object()),
              patch('research.chatgpt_dt_r1.official_tactics_input_audit.OfficialTacticsInputAudit') as audit,
              patch('research.chatgpt_dt_r1.official_inputs.prepare', side_effect=(ready, changed)) as prepare,
              patch.object(blind, 'OfficialHistory') as history,
              patch.object(blind.settlement, '_prefetch_result_ciphers') as prefetch_result,
              patch.object(blind.settlement, '_result_row') as target_result):
            records = ()
            history.return_value.arguments.return_value = {'history_records': records}
            audit.return_value.report.return_value = {'audited_races': 1}
            report = blind._audit_tactics_inputs(head, repo=Path('/repo'), day=DAY,
                private=b'private', producer_run='123', client=object(), now=lambda: NOW, include_back=include_back)
        prefetch_result.assert_not_called()
        target_result.assert_not_called()
        record_store.assert_called_once_with(Path('/repo'), DAY, index_commit=source_pin, reuse_owner_key=True)
        lineage.assert_called_once_with(Path('/repo'), '--no-replace-objects', 'merge-base', '--is-ancestor',
                                       source_pin, head, okay=True)
        history.assert_called_once_with(source, b'private', include_half_lap=True, include_back=include_back)
        self.assertEqual([call.kwargs['prediction_at'] for call in prepare.call_args_list], [AS_OF, AS_OF])
        audit.assert_called_once_with(include_back=include_back)
        audit.return_value.add.assert_called_once_with(ready, timing_verified=True,
                                                       back_history_records=records if include_back else None,
                                                       line_history_records=records)
        self.assertEqual(report['schema'], blind.TACTICS_BACK_SCHEMA if include_back else blind.TACTICS_SCHEMA)
        self.assertEqual(report['registered_races'], 3)
        self.assertEqual(report['producer_forecast_races'], 2)
        self.assertEqual(report['audit_holds'], {'FROZEN_SOURCE_OR_CLOCK_CHANGED': 1})
        self.assertEqual(report['target_result_reads'], 0)
        self.assertEqual(report['source_archive_commit'], source_pin)
        self.assertEqual(report['forecast_cipher_sha256'], receipt['forecast_cipher_sha256'])
        self.assertTrue(all(rid not in str(report) for rid in RACES))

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
        early = datetime.fromisoformat('2026-11-29T12:00:00+09:00')
        for now, input_at, result_status in (
            (early, early, 'MISSING_SAVED_RESULT'),
            (NOW, datetime.fromisoformat(AS_OF), 'VERIFIED_NORMAL'),
        ):
            with self.subTest(now=now):
                self._check_runtime_freeze(now, input_at, result_status)

    def test_prospective_runtime_seals_with_the_actual_clock_and_never_reads_target_results(self):
        early = datetime.fromisoformat('2026-11-29T12:00:00+09:00')
        self._check_runtime_freeze(early, early, 'VERIFIED_NORMAL', prospective=True)

    def test_prospective_freeze_rejects_a_closed_window_before_writing(self):
        freeze = Mock()
        with self.assertRaisesRegex(blind.settlement.SettlementError, 'BLIND_DAY_BASELINE_T15$'):
            blind.evaluate_day(DAY, RACES, lambda rid: (forecast(rid), AS_OF), freeze,
                               None, now=lambda: NOW)
        freeze.assert_not_called()

    def test_prospective_freeze_rejects_a_write_that_could_not_finish_before_t15(self):
        deadline = datetime.fromisoformat(AS_OF)
        moments = [deadline - timedelta(seconds=1)]
        as_of = (deadline - timedelta(minutes=2)).isoformat()

        def freeze(*_):
            moments[0] = deadline + timedelta(seconds=1)
            return 'b' * 64

        with self.assertRaisesRegex(blind.settlement.SettlementError, 'BLIND_DAY_BASELINE_T15$'):
            blind.evaluate_day(DAY, RACES, lambda rid: (dict(forecast(rid), prediction_at=as_of), as_of), freeze,
                               None, now=lambda: moments[0])

    def _check_runtime_freeze(self, now, input_at, result_status, *, prospective=False):
        rid = RACES[0]
        pin = 'c' * 40
        source_at = '2026-11-29T11:00:00+09:00'
        original = {'cutoff_at': CUTOFF}
        store = SimpleNamespace(index={'originals': {rid: original}}, read=Mock(return_value={}))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cipher = root / 'forecast.sealed.json'

            def prefetch_result(*_):
                self.assertEqual(cipher.read_bytes(), b'encrypted-fixture')

            def candidate(*, clock, **_):
                return {'result_rows': []}, clock().isoformat(), {}

            def make_forecast(*_, prediction_at):
                return dict(forecast(rid), prediction_at=prediction_at)

            result = {'race_id': rid, 'day': DAY, 'result_status': result_status}
            if result_status == 'VERIFIED_NORMAL':
                result['top3'] = [1, 2, 3]
            with (patch.object(blind.continuation, '_runtime', return_value=(root, root, DAY, b'public', pin)),
                  patch.object(blind.archive, '_cmd'), patch.object(blind, 'OfficialHistory'),
                  patch.object(blind.records, 'fetch_partial_head', return_value=pin),
                  patch.object(blind.records, 'RecordStore', return_value=store),
                  patch.object(blind.records, 'prefetch_original_sources'),
                  patch.object(blind.records, 'admit_original', return_value=({'snapshot': {'as_of': source_at}}, {})),
                  patch.object(blind.shadow, 'load_frozen', return_value=(object(), object())),
                  patch.object(blind.shadow, '_candidate', side_effect=candidate),
                  patch.object(blind, 'forecast_row', side_effect=make_forecast),
                  patch.object(blind.settlement, '_load_registry', return_value={'registered_race_ids': [rid]}),
                  patch.object(blind.settlement, '_prefetch_result_ciphers', side_effect=prefetch_result) as before_result,
                  patch.object(blind.settlement, '_result_row', return_value=result) as read_result,
                  patch.object(blind.codec, 'seal_evidence', return_value=b'encrypted-fixture') as seal,
                  patch.dict(blind.os.environ, {'GITHUB_RUN_ID': '123'}), redirect_stderr(StringIO())):
                option = {'prospective_baseline': True} if prospective else {}
                summary = blind.run(repo=root, private_root=root, owner_public_pem=root / 'key.pem',
                    owner_private_pem=b'private', day=DAY, cipher_output=cipher, now=lambda: now, **option)
            self.assertEqual(summary['forecast_races'], 1)
            self.assertEqual(summary['source_archive_commit'], pin)
            sealed_forecast = seal.call_args.args[0]['forecasts'][rid]
            self.assertEqual(sealed_forecast['race_id'], rid)
            self.assertEqual(datetime.fromisoformat(sealed_forecast['prediction_at']), input_at)
            if prospective:
                self.assertEqual(summary['state'], 'PROSPECTIVE_BASELINE_CIPHER_SAVED')
                self.assertEqual(summary['earliest_forecast_cutoff_at'], CUTOFF)
                self.assertEqual(summary['target_result_reads'], 0)
                self.assertEqual(summary['common_scorable'], 0)
                self.assertIsNone(summary['result_archive_commit'])
                before_result.assert_not_called()
                read_result.assert_not_called()
            else:
                self.assertEqual(summary['common_scorable'], int(result_status == 'VERIFIED_NORMAL'))
                before_result.assert_called_once_with(store, [rid])
                read_result.assert_called_once_with(store, rid, b'private', original, now)

    def test_verified_hold_can_be_revisited_without_zero_forecast_success(self):
        self.assertEqual(blind._exit_status({'state': 'HOLD_NO_VERIFIED_COMMON_RACE', 'forecast_races': 2}), 0)
        self.assertEqual(blind._exit_status({'state': 'HOLD_NO_VERIFIED_COMMON_RACE', 'forecast_races': 0}), 2)

    def test_runtime_reports_rescore_producer_without_creating_a_new_cipher(self):
        pin, prior = 'd' * 40, 'c' * 40
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with (patch.object(blind.continuation, '_runtime', return_value=(root, root, DAY, b'public', pin)),
                  patch.object(blind.archive, '_cmd'), patch.object(blind.records, 'fetch_partial_head', return_value=pin),
                  patch.object(blind.records, 'RecordStore'),
                  patch.object(blind, '_rescore', return_value=({'state': 'RESULT_BLIND_DAY_SCORED'}, prior)),
                  patch.object(blind.codec, 'seal_evidence') as seal,
                  patch.object(blind.shadow, 'load_frozen') as model,
                  patch.dict(blind.os.environ, {'GITHUB_RUN_ID': '456'})):
                result = blind.run(repo=root, private_root=root, owner_public_pem=root/'owner.pem',
                    owner_private_pem=b'test-only', day=DAY, rescore_producer='123', now=lambda: NOW)
        self.assertEqual((result['reader_run_id'], result['rescore_producer_run_id']), ('456', '123'))
        self.assertEqual((result['source_archive_commit'], result['result_archive_commit']), (prior, pin))
        self.assertEqual(result['state_writes'], 0)
        seal.assert_not_called()
        model.assert_not_called()

    def test_cipher_member_uses_codec_bound_instead_of_report_bound(self):
        from hashlib import sha256
        from tests.test_keirin_github_origin_evidence import archive_bytes

        value = b'x' * (blind.origin.MAX_REPORT_BYTES + 1)
        raw = archive_bytes('dt-r1-blind-day.sealed.json', value)
        packet = {'archive_bytes': raw, 'artifact': {'digest': 'sha256:' + sha256(raw).hexdigest()}}
        self.assertEqual(blind._cipher_member(packet), value)
        with patch.object(blind.codec, 'MAX_CIPHER_BYTES', len(value) - 1):
            with self.assertRaisesRegex(blind.settlement.SettlementError, 'BLIND_DAY_PRODUCER_CIPHER_ZIP$'):
                blind._cipher_member(packet)

    def test_rescore_reuses_seal_and_forecasts_before_result_read(self):
        self._check_rescore()

    def test_prospective_baseline_binds_real_deadline_and_authenticated_job_completion(self):
        self._check_rescore(prospective=True)

    def _check_rescore(self, *, prospective=False):
        from hashlib import sha256
        from zipfile import ZipFile
        from io import BytesIO
        from tests.test_keirin_github_origin_evidence import archive_bytes, evidence_fixture, report_bytes

        run_fixture = evidence_fixture()
        run_id = str(run_fixture[0]['run']['id'])
        code = run_fixture[0]['run']['head_sha']
        pin, latest = 'c' * 40, 'd' * 40
        freeze_at = datetime.fromisoformat(DAY + 'T12:00:00+09:00') if prospective else NOW
        input_at = (freeze_at - timedelta(seconds=10)).isoformat() if prospective else AS_OF
        cipher = dict(day_jst=DAY, observed_at=freeze_at.isoformat())
        raw = report_bytes(cipher)
        original_meta = {rid: dict(race_id=rid, cutoff_at=CUTOFF) for rid in RACES[:2]}
        before = {RACES[0]: [{'revision': 1}]}
        after = {RACES[0]: [{'revision': 1}, {'revision': 2}], RACES[1]: [{'revision': 1}],
                 RACES[2]: [{'revision': 1}]}
        source = SimpleNamespace(head=pin, index=dict(originals=original_meta, results=before))
        added_meta = dict(original_meta, **{RACES[2]: dict(race_id=RACES[2], cutoff_at=CUTOFF)})
        current = SimpleNamespace(head=latest, index=dict(originals=added_meta, results=after))
        saved = {}

        def freeze(packet, forecasts):
            saved.update(schema=blind.SCHEMA, scope=packet['scope'], day_jst=DAY,
                         source_archive_commit=pin, model_sha256=public_shortlists.MODEL_SHA,
                         safety_projection=packet, forecasts=forecasts,
                         safe_report=dict(day_jst=DAY, registered_races=3, forecast_races=2))
            return sha256(raw).hexdigest()

        def result(rid):
            return dict(race_id=rid, day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3])

        def predict(rid):
            return (dict(forecast(rid), prediction_at=input_at), input_at) if rid in original_meta else None

        def old_result(rid):
            return dict(race_id=rid, day=DAY, result_status='MISSING_SAVED_RESULT')

        producer_summary = blind.evaluate_day(DAY, RACES, predict, freeze,
                                              None if prospective else old_result, now=lambda: freeze_at)
        expected = blind._score_frozen(saved['safety_projection'], saved['forecasts'], sha256(raw).hexdigest(), result)
        receipt = dict(producer_summary, reader_run_id=run_id, reader_code_commit=code, source_archive_commit=pin,
                       result_archive_commit=None if prospective else pin, provider_source_requests=0, state_writes=0)
        started = (freeze_at - timedelta(minutes=1)).isoformat()
        completed = (freeze_at + timedelta(minutes=3)).isoformat()
        created = (freeze_at + timedelta(minutes=2)).isoformat()
        for roles, member, contents, name in zip(run_fixture, ('dt-r1-blind-day.sealed.json', 'summary.json'),
                (raw, report_bytes(receipt)), ('keirin-dt-r1-blind-day-cipher-', 'keirin-result-live-receipt-')):
            roles['run'].update(event='workflow_dispatch', path='.github/workflows/keirin-result-live.yml',
                                created_at=started)
            roles['job'].update(name='observe-results', started_at=started, completed_at=completed)
            roles['archive_bytes'] = archive_bytes(member, contents)
            roles['artifact'].update(name=name+run_id, created_at=created,
                                       digest='sha256:'+sha256(roles['archive_bytes']).hexdigest())
        run_fixture[1]['job'] = run_fixture[0]['job'].copy()
        client = Mock()
        client.read_run_bundle.return_value = dict(zip(('producer', 'readback'), run_fixture))

        with (patch.object(blind.codec, 'decrypt_evidence', return_value=saved),
              patch.object(blind.archive, '_cmd', return_value=(0, '')),
              patch.object(blind.records, 'RecordStore', return_value=source),
              patch.object(blind.settlement, '_load_registry', return_value={'registered_race_ids': RACES}),
              patch.object(blind.settlement, '_prefetch_result_ciphers'),
              patch.object(blind.settlement, '_result_row', side_effect=lambda _, rid, *_a: result(rid)) as reads,
              patch.object(blind.shadow, 'load_frozen') as model):
            report, source_pin = blind._rescore(current, repo=Path('.'), day=DAY, private=b'test-only',
                producer_run=run_id, client=client, now=lambda: NOW)
            self.assertEqual((report, source_pin), (expected, pin))
            self.assertEqual((producer_summary['common_scorable'], report['common_scorable']), (0, 2))
            for key in ('forecast_cipher_sha256', 'projection_sha256', 'forecasts_frozen_at'):
                self.assertEqual(producer_summary[key], report[key])
            self.assertEqual(reads.call_count, 3)
            model.assert_not_called()
            reads.reset_mock()
            if prospective:
                for role in run_fixture:
                    role['job']['completed_at'] = CUTOFF
                with self.assertRaisesRegex(blind.settlement.SettlementError, 'BLIND_DAY_BASELINE_SERVER_T15$'):
                    blind._restore_private_projection(client, run_id, DAY, b'test-only', lambda: NOW)
                for role in run_fixture:
                    role['job']['completed_at'] = completed
                altered = archive_bytes('summary.json', report_bytes(
                    dict(receipt, earliest_forecast_cutoff_at=DAY + 'T15:00:00+09:00')))
                run_fixture[1]['archive_bytes'] = altered
                run_fixture[1]['artifact']['digest'] = 'sha256:' + sha256(altered).hexdigest()
                with self.assertRaisesRegex(blind.settlement.SettlementError, 'BLIND_DAY_BASELINE_SERVER_T15$'):
                    blind._restore_private_projection(client, run_id, DAY, b'test-only', lambda: NOW)
                canonical = archive_bytes('summary.json', report_bytes(receipt))
                run_fixture[1]['archive_bytes'] = canonical
                run_fixture[1]['artifact']['digest'] = 'sha256:' + sha256(canonical).hexdigest()
                reads.assert_not_called()
            current.index['originals'] = {}
            with self.assertRaises(blind.settlement.SettlementError):
                blind._rescore(current, repo=Path('.'), day=DAY, private=b'test-only',
                    producer_run=run_id, client=client, now=lambda: NOW)
            reads.assert_not_called()
            current.index['originals'] = dict(added_meta, **{'202611293511': {'race_id': '202611293511'}})
            with self.assertRaisesRegex(blind.settlement.SettlementError, 'BLIND_DAY_RESULT_INDEX_LINEAGE$'):
                blind._rescore(current, repo=Path('.'), day=DAY, private=b'test-only',
                    producer_run=run_id, client=client, now=lambda: NOW)
            reads.assert_not_called()
            current.index['originals'] = added_meta
            current.index['results'] = {RACES[0]: [{'revision': 2}]}
            with self.assertRaisesRegex(blind.settlement.SettlementError, 'BLIND_DAY_RESULT_INDEX_LINEAGE$'):
                blind._rescore(current, repo=Path('.'), day=DAY, private=b'test-only',
                    producer_run=run_id, client=client, now=lambda: NOW)
            reads.assert_not_called()
            current.index['results'] = after

            original_zip = run_fixture[0]['archive_bytes']
            stream = BytesIO()
            with ZipFile(stream, 'w') as archive:
                archive.writestr('dt-r1-blind-day.sealed.json', raw)
                archive.writestr('unexpected.json', b'{}')
            run_fixture[0]['archive_bytes'] = stream.getvalue()
            run_fixture[0]['artifact']['digest'] = 'sha256:' + sha256(stream.getvalue()).hexdigest()
            with self.assertRaisesRegex(blind.settlement.SettlementError, 'BLIND_DAY_PRODUCER_CIPHER_ZIP$'):
                blind._rescore(current, repo=Path('.'), day=DAY, private=b'test-only',
                    producer_run=run_id, client=client, now=lambda: NOW)
            reads.assert_not_called()
            run_fixture[0]['archive_bytes'] = original_zip
            run_fixture[0]['artifact']['digest'] = 'sha256:' + sha256(original_zip).hexdigest()

            saved['safety_projection']['races'][0]['trifecta_top12'][0] = [2, 1, 3]
            with self.assertRaises(blind.settlement.SettlementError):
                blind._rescore(current, repo=Path('.'), day=DAY, private=b'test-only',
                    producer_run=run_id, client=client, now=lambda: NOW)
            reads.assert_not_called()
