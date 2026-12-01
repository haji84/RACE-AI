from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import unittest
from unittest.mock import Mock, patch

from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical import publication, shadow_archive
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import digest
from tests import test_gorical_freeze as fixture
from tests import test_gorical_settlement as settlement_fixture


class GoricalPublicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        settlement_fixture.GoricalSettlementTests.setUpClass()

    def setUp(self):
        witness = settlement_fixture.GoricalSettlementTests()
        witness.setUp()
        self.addCleanup(witness.doCleanups)
        self.witness = witness
        self.records = [(witness.row, witness.raw, witness.proof)]
        self.result = witness.result
        self.indexed_result = dict(observed_at=self.result['result_at'],
                                   evidence_sha256=self.result['result_revision_evidence_sha256'])
        self.original = witness.original
        self.original['observed_at'] = fixture.START.isoformat()
        # The fixture was sealed before the official metadata got this clock.
        self.records = [self.reseal(lambda payload: payload.update(source_record_sha256=digest(self.original)))]
        self.at = fixture.CUTOFF + timedelta(minutes=10)

    def reseal(self, mutate):
        from race_ai.keirin_official_run_history import decrypt_evidence, seal_evidence

        row, raw, proof = self.records[0]
        payload = decrypt_evidence(raw, self.witness.private)
        mutate(payload)
        payload['forecast_sha256'] = digest(payload['forecast'])
        sealed = seal_evidence(payload, self.witness.public, fixture.DAY, payload['seal_started_at'])
        row = dict(row, cipher_sha256=sha256(sealed).hexdigest())
        proof = dict(proof, cipher_sha256=row['cipher_sha256'])
        proof.pop('evidence_sha256')
        return row, sealed, dict(proof, evidence_sha256=digest(proof))

    def build(self):
        snapshot = dict(race_id=fixture.RACE, published_cutoff_at=fixture.CUTOFF.isoformat(),
                        riders=[{'car': car} for car in range(1, 8)])
        store = Mock(head=fixture.COMMIT, day=fixture.DAY, repo='.', index=dict(
            originals={fixture.RACE: self.original}, results={fixture.RACE: [self.indexed_result]}))
        store.read.return_value = {'snapshot': snapshot}
        with (patch.object(shadow_archive, 'verify_day_records', return_value=iter(self.records)) as verify,
              patch.object(official, 'RecordStore', return_value=store) as open_store,
              patch.object(OfficialHistory, '_latest', return_value=self.result)):
            packet = publication.build_preview_packet('.', fixture.DAY, fixture.COMMIT,
                                                      self.witness.private, at=self.at)
        self.assertEqual(verify.call_args.args, ('.', fixture.COMMIT, fixture.DAY))
        self.assertEqual(open_store.call_args.kwargs['index_commit'], fixture.COMMIT)
        return packet

    def test_exact_projection_and_result_at_as_of(self):
        packet = self.build()
        self.assertEqual(publication.checked_packet(packet), packet)
        row, = packet['races']
        self.assertEqual(row['verified_at'], self.witness.proof['latest_server_evidence_at'])
        self.assertEqual(row['starter_cars'], list(range(1, 8)))
        self.assertEqual((len(row['trifecta']), len(row['exacta'])), (4, 2))
        self.assertEqual((row['result_status'], row['result_top3']), ('VERIFIED', [1, 2, 3]))
        row['forecast_sha256'] = 'f' * 64
        with self.assertRaises(ValueError):
            publication.checked_packet(packet)

    def test_ignores_future_readback_and_waits_for_future_result_revision(self):
        self.at = fixture.START + timedelta(minutes=3)
        self.assertEqual(self.build()['races'], [])
        self.at = fixture.START + timedelta(minutes=4)
        row, = self.build()['races']
        self.assertEqual((row['result_status'], row['result_top3']), ('PENDING', None))

    def test_duplicate_ignored_but_distinct_verified_cipher_conflicts(self):
        self.records += self.records
        packet = self.build()
        self.assertEqual(len(packet['races']), 1)
        self.assertEqual(packet['holds']['duplicate_original'], 1)
        other = self.reseal(lambda payload: None)
        self.records += [other, other]
        packet = self.build()
        self.assertEqual(packet['races'], [])
        self.assertEqual(packet['holds']['conflicting_originals'], 1)
        self.assertEqual(packet['holds']['duplicate_original'], 2)
        self.records.reverse()
        self.assertEqual(packet, self.build())

    def test_independent_proof_after_margin_is_held_even_after_cutoff(self):
        row, raw, proof = self.records[0]
        proof = dict(proof, latest_server_evidence_at=(fixture.CUTOFF - timedelta(minutes=14)).isoformat())
        del proof['evidence_sha256']
        self.records = [(row, raw, dict(proof, evidence_sha256=digest(proof)))]
        packet = self.build()
        self.assertEqual(packet['races'], [])
        self.assertEqual(packet['holds']['origin_or_cipher_held'], 1)

    def test_rejects_changed_official_metadata_and_holds_bad_result(self):
        self.original['extra'] = 'substitute'
        self.assertEqual(self.build()['races'], [])
        self.original.pop('extra')
        self.result = dict(self.result, result_revision_evidence_sha256='a' * 64)
        row, = self.build()['races']
        self.assertEqual((row['result_status'], row['result_top3']), ('HELD', None))

    def test_official_result_from_a_substituted_field_is_held(self):
        self.result = deepcopy(self.result)
        self.result['riders'][-1]['car'] = 8
        self.result['result_rows'][-1]['car'] = 8
        row, = self.build()['races']
        self.assertEqual((row['result_status'], row['result_top3']), ('HELD', None))

    def test_markets_must_be_complete_and_rank_canonical_ties(self):
        def uniform(payload):
            for market in ('exacta', 'trifecta'):
                law = payload['forecast'][market]
                payload['forecast'][market] = {key: 1 / len(law) for key in reversed(law)}

        self.records = [self.reseal(uniform)]
        row, = self.build()['races']
        self.assertEqual(row['trifecta'], ['1-2-3', '1-2-4', '1-2-5', '1-2-6'])
        self.assertEqual(row['exacta'], ['1-2', '1-3'])
        self.records = [self.reseal(lambda payload: payload['forecast']['exacta'].pop('1-2'))]
        self.assertEqual(self.build()['races'], [])

    def test_packet_rejects_unknown_holds_and_semantic_mismatches(self):
        packet = self.build()
        for path, value in (
            (('holds',), {'private-path': 1}),
            (('races', 0, 'verified_at'), fixture.CUTOFF.isoformat()),
            (('races', 0, 'starter_cars'), [1, 1, 2]),
            (('races', 0, 'trifecta'), ['1-2-3'] * 4),
            (('races', 0, 'result_top3'), [1, 2, 9]),
        ):
            with self.subTest(path=path):
                invalid = deepcopy(packet)
                target = invalid
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.assertRaises(ValueError):
                    publication.checked_packet(invalid)
