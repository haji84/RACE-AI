"""Check contest replay evidence gates using the saved Site/official interfaces."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1.policy import clock
from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay, starter_name_sha256
from scripts.keirin_dt_r1_note_settle import ProducerProof
from tests.test_keirin_dt_r1_public_card_replay import card


ROOT = Path(__file__).resolve().parents[1]
DAY = '2026-11-30'
CALCULATED = DAY+'T17:51:00+09:00'
FROZEN = DAY+'T17:53:00+09:00'
LOGGED = DAY+'T17:55:00+09:00'
OFFICIAL_CUTOFF = DAY+'T19:17:00+09:00'
AT = DAY+'T18:04:00+09:00'
VERIFIED = DAY+'T18:05:00+09:00'
RESULT = DAY+'T21:08:00+09:00'


class NoteContestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = PublicCardReplay(ROOT)

    def setUp(self):
        from scripts import keirin_dt_r1_note_contest as runtime

        self.runtime = runtime
        site = card()
        site.pop('line_groups')
        site.update(observed_at=DAY+'T17:49:00+09:00', line_status='CONTESTED')
        for rider in site['riders']:
            rider.pop('registration')
        self.rid = rid = site['race_id']
        official_riders = [dict(car=r['car'], name=f'競輪　選手{r["car"]}',
                                registration_id=f'0100{r["car"]:02d}') for r in site['riders']]
        original = self.model.predict(site, calculated_at=CALCULATED)
        original.update(source_note_commit='a'*40, source_note_cipher_sha256='b'*64,
            starter_input=dict(card=site, name_sha256_by_car={
                str(row['car']): starter_name_sha256(row['name']) for row in official_riders}),
            contest_comparison={'synthetic': True})
        conditional = {name: value for name, value in site.items() if name != 'line_status'}
        variant = self.model.predict(dict(conditional, line_groups=[[1, 2], [3, 4], [5]]),
                                     calculated_at=CALCULATED)['forecast']
        self.arms = dict(direct=original['forecast'], contest_uniform=variant)
        self.originals = {rid: original}
        self.bindings = dict(origin_cipher_set_sha256='c'*64)
        self.proof = ProducerProof(dict(day_jst=DAY, producer_run_id='111', producer_run_attempt=1,
            archive_commit='1'*40, forecasts_frozen_at=FROZEN, observed_races=1),
            15, clock(DAY+'T17:48:00+09:00'), clock(LOGGED))
        official_at = DAY+'T17:58:00+09:00'
        self.official = dict(race_id=rid, competition='CHALLENGE', official_cutoff_at=OFFICIAL_CUTOFF,
            source_observed_at=DAY+'T17:52:00+09:00', source_sha256='6'*64, riders=official_riders)
        self.official_proof = dict(race_id=rid, official_cutoff_at=OFFICIAL_CUTOFF,
            state='GITHUB_PRE_CUTOFF_ORIGIN_VERIFIED', latest_server_evidence_at=official_at,
            evidence_sha256='7'*64)
        self.meta = dict(observed_at=official_at, cutoff_at=OFFICIAL_CUTOFF, evidence_sha256='e'*64)
        self.source = SimpleNamespace(day=DAY, head='9'*40,
            index=dict(originals={rid: self.meta}, results={rid: ['latest-result-cipher']}))
        self.private = b'fixture key'
        self.client = Mock()

    def make_report(self, *, proof=None, source=None, originals=None, at=AT, verified=VERIFIED):
        return self.runtime.replay_and_report(source or self.source,
            replay=self.model, client=self.client, private=self.private, proof=proof or self.proof,
            originals=self.originals if originals is None else originals, bindings=self.bindings,
            as_of=clock(at), verified_at=lambda: clock(verified))

    def test_old_or_noncontested_originals_have_no_candidate_or_official_reads(self):
        original = deepcopy(self.originals)
        original[self.rid].pop('contest_comparison')
        with patch.object(self.runtime, '_official_card') as official, \
             patch.object(self.runtime, '_replay') as replay, \
             patch.object(self.runtime.settlement, '_result_row') as result:
            summary, cases = self.runtime.replay_and_report(None, replay=None, client=self.client,
                private=self.private, proof=self.proof, originals=original, bindings=self.bindings,
                as_of=clock(AT), verified_at=lambda: clock(VERIFIED))
            self.assertEqual(summary['state'], self.runtime.HOLD)
            self.assertEqual(summary['contest_pairs_saved'], 0)
            self.assertEqual(summary['marked_contest_races'], 1)
            self.assertEqual(cases, {})
            official.assert_not_called()
            result.assert_not_called()
            replay.assert_not_called()

    def test_positive_readback_replays_both_arms_without_reading_results(self):
        with patch.object(self.runtime.records, 'prefetch_original_sources'), \
             patch.object(self.runtime, '_official_card', return_value=(self.official, self.official_proof)), \
             patch.object(self.runtime, '_replay', return_value=self.arms) as replay, \
             patch.object(self.runtime.settlement, '_result_row') as result:
            summary, cases = self.make_report()
            self.assertEqual(summary['state'], self.runtime.READY)
            self.assertEqual(summary['independently_replayed_pairs'], 1)
            self.assertEqual(summary['target_result_reads'], 0)
            self.assertNotIn('earliest_deadline', summary)
            self.assertEqual(cases[self.rid]['arms'], self.arms)
            self.assertNotIn(self.rid, str(summary))
            replay.assert_called_once_with(self.model, self.originals[self.rid])
            result.assert_not_called()
            late, cases = self.make_report(verified=DAY+'T19:00:01+09:00')
            self.assertEqual(late['state'], self.runtime.HOLD)
            self.assertEqual(cases, {})

    def test_supported_saved_card_recomputes_the_actual_uniform_model_before_any_outcome(self):
        from research.chatgpt_dt_r1.contest_site_shadow import contest_comparison_from_card
        from research.chatgpt_dt_r1.public_card_replay import starter_input_from_kdreams
        from tests.test_keirin_dt_r1_public_card_replay import RACE_ID, receipt, source_page

        day = '2030-01-15'
        raw = source_page(formation=(1,'bracket_open',(2,'競り'),(3,'競り'),'bracket_close','space',4,5))
        capsule = starter_input_from_kdreams(RACE_ID, raw, receipt(raw))
        began = day+'T17:00:00+09:00'
        logged, official_at = day+'T17:03:00+09:00', day+'T17:09:00+09:00'
        at, finished = day+'T17:13:00+09:00', day+'T17:14:00+09:00'
        cutoff = day+'T20:17:00+09:00'
        original = self.model.predict(capsule['card'], calculated_at=began)
        original.update(starter_input=capsule, source_note_commit='a'*40, source_note_cipher_sha256='b'*64)
        original['contest_comparison'] = contest_comparison_from_card(self.model, original, raw=raw)
        native_riders = [dict(car=car, name=f'例示選手{car}', registration_id=f'0110{car:02d}')
                         for car in original['forecast']['starters']]
        official = dict(race_id=RACE_ID, official_cutoff_at=cutoff, competition='S',
                        source_observed_at=day+'T17:06:00+09:00', source_sha256='6'*64, riders=native_riders)
        witness = dict(race_id=RACE_ID, official_cutoff_at=cutoff,
            state='GITHUB_PRE_CUTOFF_ORIGIN_VERIFIED', latest_server_evidence_at=official_at, evidence_sha256='7'*64)
        src = SimpleNamespace(day=day, head='9'*40, index=dict(originals={RACE_ID: {
            'observed_at': official_at, 'cutoff_at': cutoff, 'evidence_sha256': 'e'*64}}))
        proof = ProducerProof(dict(self.proof.receipt, day_jst=day, forecasts_frozen_at=day+'T17:02:00+09:00'),
                              15, clock(day+'T15:48:00+09:00'), clock(logged))
        with patch.object(self.runtime.records, 'prefetch_original_sources'), \
             patch.object(self.runtime, '_official_card', return_value=(official, witness)), \
             patch.object(self.runtime.settlement, '_result_row') as result:
            report, pairs = self.make_report(source=src, proof=proof, originals={RACE_ID:original},
                                            at=at, verified=finished)
        self.assertEqual(report['state'], self.runtime.READY)
        self.assertEqual(report['independently_replayed_pairs'], 1)
        self.assertEqual(pairs[RACE_ID]['arms']['contest_uniform'],
                         original['contest_comparison']['mixture']['forecast'])
        self.assertNotEqual(pairs[RACE_ID]['arms']['direct']['trifectas'],
                            pairs[RACE_ID]['arms']['contest_uniform']['trifectas'])
        result.assert_not_called()

    def test_late_or_wrong_official_and_late_site_server_proofs_hold(self):
        with patch.object(self.runtime.records, 'prefetch_original_sources'), \
             patch.object(self.runtime, '_official_card') as official, \
             patch.object(self.runtime, '_replay', return_value=self.arms) as replay:
            official.return_value = (self.official, dict(self.official_proof,
                latest_server_evidence_at=DAY+'T18:10:00+09:00'))
            summary, _ = self.make_report()
            self.assertEqual(summary['state'], self.runtime.HOLD)
            replay.assert_not_called()
            official.reset_mock()
            late = ProducerProof(self.proof.receipt, self.proof.job_id, self.proof.started,
                                 clock(DAY+'T19:00:01+09:00'))
            summary, _ = self.make_report(proof=late, at=DAY+'T19:00:03+09:00', verified=RESULT)
            self.assertEqual(summary['state'], self.runtime.HOLD)
            official.assert_not_called()

    def test_score_requires_clean_independent_receipt_and_after_both_cutoffs(self):
        with patch.object(self.runtime.records, 'prefetch_original_sources'), \
             patch.object(self.runtime, '_official_card', return_value=(self.official, self.official_proof)), \
             patch.object(self.runtime, '_replay', return_value=self.arms), \
             patch.object(self.runtime.settlement, '_prefetch_result_ciphers') as prefetch, \
             patch.object(self.runtime.settlement, '_result_row', return_value=dict(
                 race_id=self.rid, result_status='VERIFIED_NORMAL', top3=[1, 2, 3])) as official_result:
            summary, cases = self.make_report()
            report = dict(summary, reader_code_commit='3'*40, reader_run_id='222')
            witness = dict(run_id=222, commit='3'*40, job_id=25, archive_sha256='2'*64,
                started_at=clock(DAY+'T18:00:00+09:00'), completed_at=clock(DAY+'T18:06:00+09:00'),
                report=report, packet=dict(run=dict(status='completed', conclusion='success'),
                    artifact=dict(created_at=DAY+'T09:05:30Z')))
            with patch.object(self.runtime.readback, 'fetch_report', return_value=witness):
                proof = self.runtime.authenticated_readback(self.client, '222', self.proof, clock(RESULT))
            with self.assertRaisesRegex(ValueError, 'BEFORE_FIRST_CUTOFF'):
                self.runtime.score_closed(self.source, self.source, cases, self.private,
                                          at=clock(DAY+'T19:16:00+09:00'))
            prefetch.assert_not_called()
            official_result.assert_not_called()
            self.runtime.verify_replay_receipt(proof, summary, self.proof, cases)
            with self.assertRaisesRegex(ValueError, 'INDEPENDENT_READBACK_BINDING'):
                self.runtime.verify_replay_receipt(proof, dict(summary, pair_snapshot_sha256='f'*64), self.proof, cases)
            late = dict(proof, completed_at=clock(DAY+'T19:01:00+09:00'))
            with self.assertRaisesRegex(ValueError, 'INDEPENDENT_SERVER_T15'):
                self.runtime.verify_replay_receipt(late, summary, self.proof, cases)
            measured, private_scores = self.runtime.score_closed(self.source, self.source, cases, self.private,
                                                                at=clock(RESULT))
            self.assertEqual(measured['common_scorable'], 1)
            self.assertEqual(measured['arms']['contest_uniform']['predicted_evaluable'], 1)
            self.assertEqual(measured['arms']['direct']['predicted_evaluable'], 1)
            self.assertIn('multiclass_brier', private_scores['direct'])
            self.assertIn('exacta_brier', private_scores['contest_uniform'])
            official_result.assert_called_once_with(self.source, self.rid, self.private, self.meta, clock(RESULT))


    def test_one_race_hit_counts_and_paired_differences_stay_inside_owner_cipher(self):
        measured = dict(common_scorable=1, result_states={'VERIFIED_NORMAL':1}, target_result_lookups=1,
            target_result_reads=1, arms={'direct':{'trifecta':{'1':{'hits':1}}}},
            paired_one_point={'trifecta':{'difference':-1.}})
        proper = {'direct':{'exacta_brier':.25}}
        with patch.object(self.runtime.codec, 'seal_evidence', return_value=b'real ciphertext substitute') as seal, \
             patch.object(self.runtime, '_write_cipher', return_value='9'*64):
            public = self.runtime.score_receipt(dict(day_jst=DAY), measured, proper, b'owner public',
                                                Mock(), at=clock(RESULT))
        self.assertEqual(public['common_scorable'], 1)
        self.assertEqual(public['result_states'], measured['result_states'])
        for field in ('arms','paired_one_point','proper_scores'):
            self.assertNotIn(field, public)
        private = seal.call_args.args[0]
        self.assertEqual(private['measurements'], dict(measured, proper_scores=proper))
        self.assertNotIn('measurements', private['safe_report'])


if __name__ == '__main__':
    unittest.main()
