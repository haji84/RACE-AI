"""Synthetic pairing with the real frozen DT-R1 inference path."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1 import official_inputs
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.policy import clock, digest
from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay
from scripts.keirin_dt_r1_future_shadow import load_frozen

from tests.test_keirin_dt_r1_public_card_replay import card


ROOT = Path(__file__).resolve().parents[1]
DAY = '2026-11-30'
AT = DAY + 'T18:04:00+09:00'
SITE_VERIFIED = DAY + 'T17:55:00+09:00'
OFFICIAL_VERIFIED = DAY + 'T17:56:00+09:00'


class ArchiveHistory:
    """Feed one synthetic independently timed result via the existing receipt contract."""
    def __init__(self, *, result_at='2026-11-29T20:00:00+09:00', race_day='2026-11-29'):
        self.result_at = result_at
        self.race_day = race_day
        self.calls = []

    def _arguments_for_target(self, target, at):
        self.calls.append((target, at))
        history = {key: deepcopy(target[key]) for key in ('riders', 'race_class', 'venue_code',
            'field_size', 'field_supported', 'line_groups', 'lines_known', 'line_status', 'lines_applicable',
            'published_line_groups', 'race_type', 'meeting_grade')}
        history.update(race_id=self.race_day.replace('-', '') + target['race_id'][8:], day=self.race_day,
            available_at=self.race_day+'T15:00:00+09:00', source_verified_at=self.race_day+'T15:01:00+09:00',
            cutoff_at=self.race_day+'T17:45:00+09:00', result_at=self.result_at,
            result_source_observed_at=self.race_day+'T18:01:00+09:00',
            source_admission_status='ADMITTED', result_admission_status='ADMITTED',
            source_available_at_verified=True, official_result_authenticated=True,
            source_attestation_sha256='a'*64, result_source_sha256='b'*64,
            result_rows=[dict(car=car, rank=rank, half_lap_seconds=11. + rank/10)
                         for rank, car in enumerate(reversed(sorted(r['car'] for r in target['riders'])), 1)])
        history['input_sha256'] = input_digest(history)
        packet = dict(schema=official_inputs.HISTORY_SCHEMA, prediction_at=at,
            target_race_id=target['race_id'], target_input_sha256=target['input_sha256'],
            identity_namespace=official_inputs.IDENTITY_NAMESPACE, history_records=[history])
        def verify(value):
            if value != packet:
                raise AssertionError('history receipt input differs')
            return dict(verified=True, independent=True, verifier='synthetic-test',
                        payload_sha256=digest(packet), receipt_sha256='c'*64)
        return dict(history_records=[history], history_verifier=verify)


class SiteOfficialHistoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model, cls.venues = load_frozen(ROOT)
        cls.public = PublicCardReplay(ROOT)

    def setUp(self):
        from research.chatgpt_dt_r1 import site_official_history as trial
        from research.chatgpt_dt_r1.public_card_replay import starter_name_sha256

        self.trial = trial
        site = card()
        site['observed_at'] = DAY + 'T17:49:00+09:00'
        for rider in site['riders']:
            rider.pop('registration')
        self.orig = self.public.predict(site, calculated_at=DAY+'T17:51:00+09:00')
        official_riders = [dict(car=r['car'], name=f'テスト　選手{r["car"]}',
                                registration_id=f'0120{r["car"]:02d}') for r in site['riders']]
        self.orig['starter_input'] = dict(card=site,
            name_sha256_by_car={str(r['car']): starter_name_sha256(r['name']) for r in official_riders})
        self.orig.update(source_note_commit='d'*40, source_note_cipher_sha256='e'*64)
        self.official = dict(race_id=site['race_id'], official_cutoff_at=site['published_cutoff_at'],
            source_observed_at=DAY+'T17:50:00+09:00', source_sha256='f'*64,
            riders=official_riders)
        self.proof = dict(state='GITHUB_PRE_CUTOFF_ORIGIN_VERIFIED', race_id=site['race_id'],
            official_cutoff_at=site['published_cutoff_at'], latest_server_evidence_at=OFFICIAL_VERIFIED,
            evidence_sha256='1'*64)
        self.prior = ArchiveHistory()

    def pair(self, **kwargs):
        return self.trial.predict_pair(self.model, self.venues, self.orig, **dict(
            dict(official_card=self.official, official_proof=self.proof, site_verified_at=SITE_VERIFIED,
                 prediction_at=AT, prior=self.prior), **kwargs))

    def test_identity_and_history_are_only_variables_in_the_paired_arms(self):
        saved = deepcopy((self.orig, self.official))
        result = self.pair()
        control, candidate = result['arms']['verified_identity'], result['arms']['verified_history']
        self.assertEqual((self.orig, self.official), saved)
        self.assertEqual(result['arms']['saved_site'], self.orig['forecast'])
        self.assertEqual(control['input_sha256'], candidate['input_sha256'])
        self.assertNotEqual(control['feature_input_sha256'], candidate['feature_input_sha256'])
        self.assertNotEqual(control['trifectas'], candidate['trifectas'])
        self.assertEqual(control['prediction_at'], candidate['prediction_at'])
        self.assertEqual(control['model_sha256'], result['arms']['saved_site']['model_sha256'])
        self.assertEqual(candidate['starters'], self.orig['forecast']['starters'])
        self.assertEqual(result['support']['history_races'], 1)
        self.assertEqual(result['support']['riders_with_numeric_history'], len(candidate['starters']))
        self.assertEqual(result['support']['riders_with_half_lap'], len(candidate['starters']))
        target, at = self.prior.calls[0]
        self.assertEqual(at, AT)
        self.assertEqual(target['riders'][0]['official_registration_id'], next(r['registration_id'] for r in self.official['riders'] if r['car'] == 1))
        self.assertIsNone(target.get('top3'))
        self.assertFalse(result['production_promoted'])

    def test_hold_before_history_on_identity_clock_or_provenance_mismatch(self):
        for key, value in [('race_id', '202611302802'), ('official_cutoff_at', DAY+'T20:01:00+09:00'),
                           ('source_observed_at', DAY+'T18:01:00+09:00')]:
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, 'SITE_OFFICIAL_HISTORY_'):
                    self.pair(official_card=dict(self.official, **{key: value}))
        for mutation in ('name', 'registration_id', 'car'):
            with self.subTest(mutation=mutation):
                altered = deepcopy(self.official)
                altered['riders'][1][mutation] = altered['riders'][0][mutation]
                with self.assertRaisesRegex(ValueError, 'SITE_OFFICIAL_HISTORY_'):
                    self.pair(official_card=altered)
        with self.assertRaisesRegex(ValueError, 'SITE_OFFICIAL_HISTORY_'):
            self.pair(prediction_at=DAY+'T20:00:00+09:00')
        with self.assertRaisesRegex(ValueError, 'SITE_OFFICIAL_HISTORY_'):
            self.pair(site_verified_at=DAY+'T18:05:00+09:00')
        self.assertEqual(self.prior.calls, [])

    def test_distinct_verified_cutoffs_require_the_earlier_of_them(self):
        official_at = DAY+'T18:18:00+09:00'
        official = dict(self.official, official_cutoff_at=official_at)
        proof = dict(self.proof, official_cutoff_at=official_at)
        early = self.pair(official_card=official, official_proof=proof, prediction_at=DAY+'T18:03:00+09:00')
        self.assertEqual(early['arms']['verified_history']['cutoff_at'], official_at)
        with self.assertRaisesRegex(ValueError, 'SITE_OFFICIAL_HISTORY_AS_OF_CLOCK'):
            self.pair(official_card=official, official_proof=proof, prediction_at=AT)
        later_at = DAY+'T19:19:00+09:00'
        later = dict(self.official, official_cutoff_at=later_at)
        later_proof = dict(self.proof, official_cutoff_at=later_at)
        with self.assertRaisesRegex(ValueError, 'SITE_OFFICIAL_HISTORY_AS_OF_CLOCK'):
            self.pair(official_card=later, official_proof=later_proof, prediction_at=DAY+'T19:01:00+09:00')

    def test_same_day_and_future_corrections_are_excluded(self):
        for prior in (ArchiveHistory(race_day=DAY), ArchiveHistory(result_at=DAY+'T18:30:00+09:00')):
            with self.subTest(day=prior.race_day), self.assertRaisesRegex(ValueError, 'HISTORY'):
                self.pair(prior=prior)

    def test_empty_prior_is_visible_and_does_not_claim_model_change(self):
        self.prior._arguments_for_target = lambda target, at: {}
        result = self.pair()
        self.assertEqual(result['arms']['verified_identity'], result['arms']['verified_history'])
        self.assertEqual(result['support']['history_races'], 0)
        self.assertEqual(result['support']['status'], 'MISSING_HISTORY')


    def test_score_uses_the_same_official_outcomes_for_each_distinct_input(self):
        from scripts import keirin_dt_r1_site_official_history as runtime

        pair = self.pair()
        rid = self.orig['forecast']['race_id']
        arms = {key: {rid: value} for key, value in pair['arms'].items()}
        outcome = dict(race_id=rid, day=DAY, result_status='VERIFIED_NORMAL',
                       top3=pair['arms']['saved_site']['trifectas'][0]['cars'])
        report = runtime._score(arms, [outcome])
        self.assertEqual(report['common_scorable'], 1)
        self.assertEqual(report['arms']['saved_site']['trifecta']['1']['hits'], 1)
        for arm in report['arms'].values():
            self.assertEqual(arm['predicted_evaluable'], 1)
            self.assertEqual(arm['proper_scores']['n'], 1)
        self.assertEqual(report['paired_one_point']['history_vs_identity']['trifecta']['paired_races'], 1)

    def test_legacy_origins_cannot_enter_history_replay(self):
        from scripts import keirin_dt_r1_site_official_history as runtime

        legacy = deepcopy(self.orig)
        legacy.pop('starter_input')
        rid = legacy['forecast']['race_id']
        source, client, key, destination = Mock(), Mock(), Mock(), Mock()
        source.day = DAY
        source.head = '0'*40
        origin = Mock(receipt=dict(observed_races=1, producer_run_id='177', producer_run_attempt=1),
                      logged=clock(SITE_VERIFIED))
        with patch.object(runtime, '_pair') as pair, patch.object(runtime.codec, 'seal_evidence') as seal:
            report = runtime.freeze(source, ROOT, client, key, key, origin, {rid: legacy},
                                    dict(origin_cipher_set_sha256='8'*64), destination, lambda: clock(AT))
        pair.assert_not_called()
        seal.assert_not_called()
        self.assertEqual(report['state'], 'HOLD_SITE_OFFICIAL_HISTORY_NO_COMPARISON')
        self.assertEqual(report['holds'], {'STARTER_INPUT_NOT_RETAINED': 1})
        self.assertEqual(report['target_result_reads'], 0)


    def test_only_independently_replayed_packets_can_read_scoring_results(self):
        from scripts import keirin_dt_r1_site_official_history as runtime

        rid = self.orig['forecast']['race_id']
        originals = {rid: self.orig}
        official_at = DAY+'T19:18:00+09:00'
        official = dict(self.official, official_cutoff_at=official_at)
        official_proof = dict(self.proof, official_cutoff_at=official_at)
        source = Mock(day=DAY, head='0'*40, index={
            'originals': {rid: dict(observed_at=OFFICIAL_VERIFIED, cutoff_at=official_at)},
            'results': {rid: ['fixture']}})
        origin = Mock(receipt=dict(observed_races=1, producer_run_id='177', producer_run_attempt=1),
                      logged=clock(SITE_VERIFIED))
        bindings = dict(origin_cipher_set_sha256='8'*64)
        private, public = b'fixture owner key', b'fixture owner public key'
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        destination, score_output, client = Path(folder.name)/'trial.sealed.json', Path(folder.name)/'score.sealed.json', Mock()
        with patch.object(runtime.records, 'prefetch_original_sources'), \
             patch.object(runtime, '_official_card', return_value=(official, official_proof)), \
             patch.object(runtime, 'OfficialHistory', return_value=self.prior), \
             patch.object(runtime.codec, 'seal_evidence', return_value=b'ciphertext') as seal, \
             patch.object(runtime.settlement, '_prefetch_result_ciphers') as prefetch_result, \
             patch.object(runtime.settlement, '_result_row', return_value=dict(
                 race_id=rid, day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3])) as read_result:
            generated = runtime.freeze(source, ROOT, client, private, public, origin, originals,
                                       bindings, destination, lambda: clock(AT))
            self.assertEqual(generated['state'], runtime.SAVED)
            self.assertEqual(generated['forecast_races'], 1)
            self.assertEqual(generated['target_result_reads'], 0)
            self.assertEqual(destination.read_bytes(), b'ciphertext')
            packet = seal.call_args.args[0]
            self.assertEqual(generated['packet_sha256'], digest(packet))
            self.assertEqual(set(packet['safe_report']), {'day_jst', 'registered_races', 'forecast_races'})
            proof = dict(generated, server_witness_at=DAY+'T18:05:00+09:00',
                         producer_started_at=DAY+'T18:00:00+09:00')
            with patch.object(runtime.readback, 'fetch_report', return_value={'report': generated}), \
                 patch.object(runtime.trial, '_restore_trial', return_value=(packet, proof)), \
                 patch.object(runtime.blind, '_frozen_source', return_value=source), \
                 patch.object(runtime.trial, '_authenticate_independent_readback') as authenticate:
                args = (source, ROOT, ROOT, client, private, public, origin, originals, bindings, '178')
                ready = runtime.evaluate(*args, None, None, lambda: clock(DAY+'T18:06:00+09:00'))
                self.assertEqual(ready['state'], runtime.READY)
                self.assertEqual(ready['target_result_reads'], 0)
                read_result.assert_not_called()
                prefetch_result.assert_not_called()
                authenticate.side_effect = ValueError('unverified independent readback')
                after = lambda: clock(DAY+'T21:00:00+09:00')
                with self.assertRaisesRegex(ValueError, 'unverified independent'):
                    runtime.evaluate(*args, '179', score_output, after)
                read_result.assert_not_called()
                prefetch_result.assert_not_called()
                authenticate.side_effect = None
                authenticate.return_value = dict(independent_readback_run_id='179')
                with self.assertRaisesRegex(ValueError, 'SCORE_BEFORE_FIRST_CUTOFF'):
                    runtime.evaluate(*args, '179', score_output, lambda: clock(DAY+'T19:16:00+09:00'))
                read_result.assert_not_called()
                prefetch_result.assert_not_called()
                scored = runtime.evaluate(*args, '179', score_output, after)
                self.assertEqual(scored['state'], 'SITE_OFFICIAL_HISTORY_SCORED')
                self.assertEqual(scored['common_scorable'], 1)
                self.assertEqual(scored['target_result_reads'], 1)
                self.assertEqual(score_output.read_bytes(), b'ciphertext')
                self.assertNotIn('proper_scores', scored['arms']['verified_history'])
                self.assertIn('proper_scores', seal.call_args.args[0])
                read_result.assert_called_once()


    def test_authenticated_official_card_is_reparsed_from_the_native_source_bytes(self):
        from scripts import keirin_dt_r1_site_official_history as runtime
        from tests.test_keirin_learned_official_inputs import _original

        payload, original = _original()
        rid = original['race_id']
        meta = dict(cutoff_at=original['snapshot']['published_cutoff_at'])
        source = Mock(index={'originals': {rid: meta}})
        source.read.return_value = payload
        key, client, cache = b'fixture', Mock(), {}
        with patch.object(runtime.records, 'admit_original', return_value=(original, {})) as admit:
            parsed, receipt = runtime._official_card(source, rid, key, client, cache)
        admit.assert_called_once_with(source, payload, key, origin_client=client, packet_cache=cache)
        self.assertEqual(receipt, original['origin_receipts']['baseline_origin'])
        self.assertEqual(parsed['source_sha256'], original['snapshot']['cutoff_source']['bytes_sha256'])
        self.assertEqual({r['car']: r['registration_id'] for r in parsed['riders']},
                         {r['car']: r['athlete_id'] for r in original['snapshot']['riders']})


    def test_archived_audit_reports_actual_sample_separately_without_target_outcomes(self):
        from scripts import keirin_dt_r1_site_official_history as runtime

        rid = self.orig['forecast']['race_id']
        source = Mock(day=DAY, head='0'*40, index={'originals': {
            rid: dict(observed_at=OFFICIAL_VERIFIED, cutoff_at=self.official['official_cutoff_at'])}})
        day_two = dict(self.orig['starter_input'], card=dict(self.orig['starter_input']['card'],
                                                           race_id=rid[:-2]+'09'))
        packet = dict(schema=runtime.AUDIT_SCHEMA, day_jst=DAY, source_archive_commit=source.head,
                      cards=[day_two, self.orig['starter_input']],
                      safe_report=dict(day_jst=DAY, site_cards=2))
        with patch.object(runtime.codec, 'decrypt_evidence', return_value=packet), \
             patch.object(runtime.records, 'prefetch_original_sources'), \
             patch.object(runtime, '_official_card', return_value=(self.official, self.proof)), \
             patch.object(runtime, 'OfficialHistory', return_value=self.prior), \
             patch.object(runtime.settlement, '_result_row') as result:
            report = runtime.audit(source, ROOT, Mock(), b'fixture', b'encrypted fixture')
        result.assert_not_called()
        self.assertEqual(report['state'], 'SITE_OFFICIAL_HISTORY_ARCHIVED_INPUTS_AUDITED')
        self.assertEqual(report['site_cards'], 2)
        self.assertEqual(report['compared_races'], 1)
        self.assertEqual(report['holds'], {'OFFICIAL_ORIGINAL_MISSING': 1})
        self.assertEqual(report['official_minus_site_cutoff_seconds'], {'0': 1})
        self.assertEqual(report['target_result_reads'], 0)
        self.assertEqual(report['new_forecasts'], 0)
        self.assertNotIn('arms', report)


if __name__ == '__main__':
    unittest.main()
