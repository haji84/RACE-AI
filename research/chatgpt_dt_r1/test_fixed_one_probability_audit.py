"""Synthetic guards for the owner-only probability measurement."""

from datetime import datetime
from hashlib import sha256
from itertools import permutations
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1 import fixed_one_probability_audit as audit
from scripts import keirin_dt_r1_future_settle as settle
from scripts import keirin_dt_r1_future_shadow as shadow


DAY = '2026-11-29'
WIN = '202611292401'
AWAITING = '202611292402'
NO_ORIGINAL = '202611292403'
DAY_CLOSED = '2026-11-30T00:30:00+09:00'
CONTEXT = dict(day_jst=DAY, model_sha256=shadow.MODEL_SHA, result_archive_commit='a' * 40,
               reader_code_commit='b' * 40, reader_run_id='123')


def forecast(race_id):
    triples = [dict(cars=list(order), probability=.3 if i == 0 else .14)
               for i, order in enumerate(permutations((1, 2, 3)))]
    exactas = [dict(cars=item['cars'][:2], probability=item['probability']) for item in triples]
    return dict(race_id=race_id, day=DAY, model_id='chatgpt-dt-r1', model_sha256=shadow.MODEL_SHA,
                input_sha256='b' * 64, status='READY', cohort='prospective', field_size=3, venue='24',
                prediction_at='2026-11-29T10:40:00+09:00', cutoff_at='2026-11-29T11:02:00+09:00',
                riders=[{'car': car} for car in (1, 2, 3)],
                trifectas=triples, exactas=exactas, **{'class': 'S'})


def outcome(race_id=WIN, *, result_at='2026-11-29T11:07:00+09:00'):
    return dict(race_id=race_id, day=DAY, input_sha256='b' * 64, result_status='VERIFIED_NORMAL',
                top3=[1, 2, 3], probability_evidence=dict(result_at=result_at, cipher_sha256='d' * 64,
                    official_result_observed_at='2026-11-29T11:06:00+09:00'))


class FixedOneProbabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption())
        cls.public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                                 serialization.PublicFormat.SubjectPublicKeyInfo)
        public_der = key.public_key().public_bytes(serialization.Encoding.DER,
                                                 serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.public_sha = sha256(public_der).hexdigest()

    def setUp(self):
        patcher = patch.object(codec.storage, 'PINNED_OWNER_SPKI_SHA256', self.public_sha)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_exact_probabilities_and_lineage_only_leave_as_owner_ciphertext(self):
        forecasts = {race: forecast(race) for race in (WIN, AWAITING)}
        rows = [outcome(), dict(race_id=AWAITING, day=DAY, result_status='MISSING_SAVED_RESULT'),
                outcome(NO_ORIGINAL)]
        with TemporaryDirectory() as folder:
            output = Path(folder) / 'audit.sealed.json'
            report = audit.seal(forecasts, rows, {race: 'c' * 64 for race in forecasts}, context=CONTEXT,
                cipher_output=output, owner_public=self.public, owner_private=self.private,
                now=lambda: datetime.fromisoformat(DAY_CLOSED))
            raw = output.read_bytes()
            packet = codec.decrypt_evidence(raw, self.private)
        self.assertEqual(report['cipher_sha256'], sha256(raw).hexdigest())
        self.assertEqual((report['registered_races'], report['replayed_forecasts'], report['scored_races']), (3, 2, 1))
        public = json.dumps(report)
        for private in (WIN, AWAITING, NO_ORIGINAL, 'markets', 'raw_coverage', 'mean_probability', 'bins', 'hits'):
            self.assertNotIn(private, public)
            self.assertNotIn(private.encode(), raw.split(b'"ciphertext_b64":')[0])
        for market in ('trifecta', 'exacta'):
            score = packet['markets'][market]
            self.assertAlmostEqual(score['mean_probability'], .3)
            self.assertAlmostEqual(score['binary_brier'], .49)
            self.assertEqual(score['hits'], 1)
            self.assertEqual({b['threshold']: b['n'] for b in score['raw_thresholds']}, {.9: 0, .8: 0, .6: 0})
            row, = score['observations']
            self.assertEqual(row['race_id'], WIN)
            self.assertEqual(row['result_cipher_sha256'], 'd' * 64)
            self.assertEqual(row['forecast_cipher_sha256'], 'c' * 64)
            self.assertEqual(row['result_at'], '2026-11-29T11:07:00+09:00')
            self.assertEqual(row['official_result_observed_at'], '2026-11-29T11:06:00+09:00')
        self.assertIn('plaintext_blinding', packet)

    def test_bad_official_result_clock_never_writes_an_audit(self):
        with TemporaryDirectory() as folder:
            output = Path(folder) / 'audit.sealed.json'
            with self.assertRaisesRegex(ValueError, 'AUDIT_RESULT_CLOCK'):
                audit.seal({WIN: forecast(WIN)}, [outcome(result_at='2026-11-29T11:00:00+09:00')],
                           {WIN: 'c' * 64}, context=CONTEXT, cipher_output=output,
                           owner_public=self.public, owner_private=self.private,
                           now=lambda: datetime.fromisoformat(DAY_CLOSED))
            self.assertFalse(output.exists())

    def test_opt_in_requires_both_paths_without_changing_default_output(self):
        with self.assertRaisesRegex(settle.SettlementError, 'PROBABILITY_AUDIT_REQUIRES_EXACT_DAY_AND_ARCHIVE'):
            settle.run_settlement(repo=None, private_root=None, owner_public_pem=None, owner_private_pem=None,
                                  day=DAY, archived_day=True, recover_exact_numerics=True,
                                  probability_audit_output=Path('unused'))

    def test_primary_only_requires_a_pinned_probability_audit(self):
        with self.assertRaisesRegex(settle.SettlementError, 'PROBABILITY_PRIMARY_ONLY_REQUIRES_PINNED_AUDIT'):
            settle.run_settlement(repo=None, private_root=None, owner_public_pem=None, owner_private_pem=None,
                day=DAY, archived_day=True, recover_exact_numerics=True, probability_audit_primary_only=True)

    def test_wrong_archive_ancestry_never_opens_records(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            output = root / 'audit.sealed.json'
            with (patch.object(settle.continuation, '_runtime', return_value=(root, root, DAY, self.public, 'b' * 40)),
                  patch.object(settle.archive, '_cmd'),
                  patch.object(settle.records, 'fetch_partial_head', return_value='a' * 40),
                  patch.object(settle.records, '_check_archive_commit', side_effect=ValueError('outside archive')),
                  patch.object(settle.records, 'RecordStore') as read,
                  patch.object(shadow, 'load_frozen', return_value=(None, None))):
                with self.assertRaisesRegex(settle.SettlementError, 'ARCHIVE_FETCH_UNVERIFIED'):
                    settle.run_settlement(repo=root, private_root=root, owner_public_pem=None,
                        owner_private_pem=self.private, day=DAY, archived_day=True, recover_exact_numerics=True,
                        probability_audit_archive='c' * 40, probability_audit_output=output)
            read.assert_not_called()
            self.assertFalse(output.exists())

    def test_pinned_audit_does_not_publish_ordinary_scoring_from_the_requested_revision(self):
        audit_receipt = dict(CONTEXT, scored_races=1, state='SEALED', cipher_sha256='c' * 64,
                             owner_roundtrip_verified=True)
        score = dict(registered_races=3, independently_timed_candidates=2, fixed_one_probability_audit=audit_receipt,
                     pdca={'placing_checked': 1}, metrics={'predicted_evaluable': 1, 'trifecta': {'hits': 1}},
                     result_states={'VERIFIED_NORMAL': 2}, forecast_holds={'FROZEN_FORECAST_REPLAY_CHANGED': 1},
                     forecast_replay_diagnostics={'SMALL_NUMERIC_DIFFERENCE': 1},
                     exact_numerical_replay={'attempted': 3, 'matched': 0})
        def archived_day(*args, probability_audit, probability_cold_controls, **kwargs):
            if probability_cold_controls is None:
                self.assertNotIn('replay_policy', probability_audit.keywords['context'])
                return score
            probability_cold_controls.update(encountered=2, primary_replayed=1)
            context = probability_audit.keywords['context']
            self.assertEqual(context['replay_policy'], 'EXACT_PRIMARY_COLD_MARKET_HELD_V1')
            return dict(score, fixed_one_probability_audit=dict(audit_receipt, replay_policy=context['replay_policy']))

        with TemporaryDirectory() as folder:
            root = Path(folder)
            with (patch.object(settle.continuation, '_runtime', return_value=(root, root, DAY, self.public, 'b' * 40)),
                  patch.object(settle.archive, '_cmd'),
                  patch.object(settle.records, 'fetch_partial_head', return_value='e' * 40),
                  patch.object(settle.records, '_check_archive_commit') as validate,
                  patch.object(settle.records, 'RecordStore') as read,
                  patch.object(shadow, 'load_frozen', return_value=(None, None)),
                  patch.object(settle, 'OfficialFeatureAudit'),
                  patch.object(settle, '_lazy_back_trial', return_value=None),
                  patch.object(settle, '_score_archived_day', side_effect=archived_day),
                  patch.dict(os.environ, {'GITHUB_RUN_ID': '123'})):
                report = settle.run_settlement(repo=root, private_root=root, owner_public_pem=None,
                    owner_private_pem=self.private, day=DAY, archived_day=True, recover_exact_numerics=True,
                    probability_audit_archive='a' * 40, probability_audit_output=root / 'audit.sealed.json')
                primary = settle.run_settlement(repo=root, private_root=root, owner_public_pem=None,
                    owner_private_pem=self.private, day=DAY, archived_day=True, recover_exact_numerics=True,
                    probability_audit_archive='a' * 40, probability_audit_output=root / 'primary.sealed.json',
                    probability_audit_primary_only=True)
        self.assertEqual(primary['primary_only_cold_controls'],
                         dict(encountered=2, primary_replayed=1, primary_held=1))
        self.assertEqual(primary['fixed_one_probability_audit']['replay_policy'], 'EXACT_PRIMARY_COLD_MARKET_HELD_V1')
        self.assertNotIn('metrics', primary)
        self.assertNotIn('pdca', primary)
        self.assertNotIn('primary_only_cold_controls', report)
        self.assertEqual(report['state'], 'DT_FIXED_ONE_PROBABILITY_AUDIT_SEALED')
        self.assertEqual(report['registered_races'], 3)
        self.assertEqual(report['independently_timed_candidates'], 2)
        self.assertEqual(report['official_normal_results'], 2)
        self.assertEqual(report['result_archive_commit'], 'a' * 40)
        self.assertEqual(report['fixed_one_probability_audit'], audit_receipt)
        self.assertEqual(report['forecast_holds'], score['forecast_holds'])
        self.assertEqual(report['forecast_replay_diagnostics'], score['forecast_replay_diagnostics'])
        self.assertEqual(report['exact_numerical_replay'], score['exact_numerical_replay'])
        self.assertEqual(set(report['numerical_runtime']), {'exp_kernel', 'blas_kernel', 'blas_threads'})
        self.assertNotIn('metrics', report)
        self.assertNotIn('pdca', report)
        self.assertEqual(validate.call_count, 2)
        self.assertEqual(validate.call_args.args[1], 'a' * 40)
        self.assertEqual(read.call_args.kwargs['index_commit'], 'a' * 40)

    def test_measurement_only_receives_admitted_originals_after_replay(self):
        races = (WIN, AWAITING, NO_ORIGINAL)
        clocks = dict(seal_started_at='2026-11-29T10:41:00+09:00', cutoff_at='2026-11-29T11:02:00+09:00')
        entries = [dict(state=shadow.READY, slot_sha256=shadow.slot(DAY, race), cipher={'sha256': 'c' * 64},
                        clocks=clocks)
                   for race in races]
        operations = []

        def load_forecast(_, race):
            operations.append('forecast')
            if race == NO_ORIGINAL:
                raise settle.SettlementError('FROZEN_FORECAST_REPLAY_CHANGED')
            return forecast(race)

        def load_result(race):
            operations.append('result')
            if race == AWAITING:
                return dict(race_id=race, day=DAY, result_status='MISSING_SAVED_RESULT')
            return outcome(race)

        def seal(forecasts, rows, ciphers):
            operations.append('seal')
            self.assertEqual(set(forecasts), {WIN, AWAITING})
            self.assertEqual(set(ciphers), set(forecasts))
            self.assertEqual(len(rows), 3)
            return {'scored_races': 1}

        report = settle._score_registered(races, DAY, entries, [entry['slot_sha256'] for entry in entries],
            {}, load_forecast, load_result, probability_audit=seal)
        self.assertEqual(operations, ['forecast'] * 3 + ['result'] * 3 + ['seal'])
        self.assertEqual(report['fixed_one_probability_audit'], {'scored_races': 1})
        self.assertNotIn('proper_scores', report['metrics'])
