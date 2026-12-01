from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from race_ai.gorical import freeze, settlement
from research.chatgpt_dt_r1.policy import digest
from tests import test_gorical_freeze as fixture
from tests.test_gorical_model import card


class GoricalSettlementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.GoricalFreezeTests.setUpClass()

    def setUp(self):
        producer = fixture.GoricalFreezeTests()
        producer.setUp()
        self.addCleanup(producer.doCleanups)
        producer.freeze_day()
        self.original = producer.store.index['originals'][fixture.RACE]
        self.private = producer.private
        path, = producer.folder.iterdir()
        self.raw = path.read_bytes()
        self.row = {
            'slot_sha256': path.name.removesuffix('.sealed.json'),
            'cipher_sha256': sha256(self.raw).hexdigest(),
            'archive_commit': fixture.COMMIT,
            'cutoff_at': fixture.CUTOFF.isoformat(),
        }
        body = dict(self.row, schema='GORICAL_PRE_CUTOFF_ORIGIN_V1', run_id='12345',
                    code_sha=fixture.CODE, archive_revision='c' * 40,
                    latest_server_evidence_at=(fixture.START + timedelta(minutes=4)).isoformat(),
                    job_ids=[11, 12], artifact_ids=[21, 22], artifact_zip_digests=['3' * 64, '4' * 64])
        self.proof = dict(body, evidence_sha256=digest(body))
        at = (fixture.CUTOFF + timedelta(minutes=7)).isoformat()
        self.result = {
            'race_id': fixture.RACE, 'day': fixture.DAY, 'venue_code': '01',
            'source_admission_status': 'ADMITTED', 'result_admission_status': 'ADMITTED',
            'official_result_authenticated': True, 'cutoff_at': fixture.CUTOFF.isoformat(),
            'result_at': at, 'source_original_evidence_sha256': self.original['evidence_sha256'],
            'result_source_sha256': '9' * 64, 'result_revision_evidence_sha256': '2' * 64,
            'riders': [{'car': item['number'], 'official_registration_id': item['rider_id'],
                        'competition_points': None} for item in card()['entrants']],
            'result_rows': [{'car': number, 'rank': number, 'status': 'FINISHED'}
                            for number in range(1, 8)],
            'official_back_leader_car': None,
        }

    def score(self, records=None, result=None, revisions=None, original=None):
        if records is None:
            records = [(self.row, self.raw, self.proof)]
        if result is None:
            result = self.result
        if original is None:
            original = self.original
        if revisions is None:
            revisions = [self.result['result_revision_evidence_sha256']]
        return settlement.score_verified(fixture.DAY, records, lambda race_id: (original, result, revisions),
                                         private_pem=self.private,
                                         at=fixture.CUTOFF + timedelta(minutes=10))

    def test_scores_only_the_encrypted_verified_pre_cutoff_original(self):
        report = self.score()
        self.assertEqual(report['counts']['verified_originals'], 1)
        self.assertEqual(report['counts']['scored'], 1)
        self.assertEqual(report['scores']['trifecta']['races'], 1)
        self.assertNotIn('back_leader', report['scores'])
        self.assertEqual(report['comparison']['eligible_matches'], 0)
        for private in ('race_id', fixture.RACE, '1-2-3', 'riders', 'predictions'):
            self.assertNotIn(private, str(report))
        self.assertEqual(report['settlement_sha256'], self.score()['settlement_sha256'])

    def test_revised_authoritative_result_changes_fingerprint_without_double_scoring(self):
        changed = dict(self.result, result_revision_evidence_sha256='5' * 64,
                       result_source_sha256='8' * 64, official_back_leader_car=3)
        changed['result_rows'] = deepcopy(changed['result_rows'])
        changed['result_rows'][0]['rank'], changed['result_rows'][1]['rank'] = 2, 1
        report = self.score(result=changed, revisions=['2' * 64, '5' * 64],
                            records=[(self.row, self.raw, self.proof), (self.row, self.raw, self.proof)])
        self.assertEqual(report['counts']['scored'], 1)
        self.assertEqual(report['counts']['revised_result_slots'], 1)
        self.assertEqual(report['counts']['duplicate_records_ignored'], 1)
        self.assertEqual(report['scores']['back_leader']['races'], 1)
        self.assertNotEqual(report['settlement_sha256'], self.score()['settlement_sha256'])

    def test_official_original_and_result_revision_pins_fail_closed(self):
        substituted = dict(self.original, evidence_sha256='f' * 64)
        altered_original = self.score(original=substituted)
        self.assertEqual(altered_original['counts']['scored'], 0)
        self.assertEqual(altered_original['coverage']['official_original_mismatch'], 1)
        self.assertFalse(altered_original['scores'])
        previous = self.score(revisions=['2' * 64, '5' * 64])
        self.assertEqual(previous['counts']['scored'], 0)
        self.assertEqual(previous['coverage']['official_revision_mismatch'], 1)

    def test_pinned_index_preserves_held_revisions_and_checks_original_before_read(self):
        altered = dict(self.original, evidence_sha256='f' * 64)
        store = SimpleNamespace(head=fixture.COMMIT, index={
            'originals': {fixture.RACE: altered},
            'results': {fixture.RACE: [{'evidence_sha256': '2' * 64, 'observed_at': self.result['result_at']}]},
        })
        reader = Mock()
        reader._latest.side_effect = ValueError('held by authenticated official reader')
        pairs = [(self.row, self.raw, self.proof)]
        now = lambda: fixture.CUTOFF + timedelta(minutes=10)
        with (
            patch('race_ai.keirin_official_nationwide_records.RecordStore', return_value=store),
            patch('research.chatgpt_dt_r1.official_history.OfficialHistory', return_value=reader),
        ):
            first = settlement.run_settlement('.', fixture.DAY, fixture.COMMIT, self.private, pairs, now=now)
            self.assertEqual(first['coverage']['official_original_mismatch'], 1)
            reader._latest.assert_not_called()
            store.index['originals'][fixture.RACE] = self.original
            second = settlement.run_settlement('.', fixture.DAY, fixture.COMMIT, self.private, pairs, now=now)
        self.assertEqual(second['counts']['result_revisions_in_index'], 1)
        self.assertEqual(second['coverage']['official_result_archive_or_admission_held'], 1)
        reader._latest.assert_called_once()

    def test_late_or_tampered_origin_never_opens_official_results(self):
        late = dict(self.proof, latest_server_evidence_at=(fixture.START + timedelta(minutes=6)).isoformat())
        late['evidence_sha256'] = digest({key: value for key, value in late.items() if key != 'evidence_sha256'})
        for proof in (late, dict(self.proof, evidence_sha256='7' * 64)):
            with self.subTest(proof=proof['evidence_sha256']):
                def refused(_):
                    self.fail('Unverified input opened official results')
                report = settlement.score_verified(fixture.DAY, [(self.row, self.raw, proof)], refused,
                    private_pem=self.private, at=fixture.CUTOFF + timedelta(minutes=10))
                self.assertEqual(report['counts']['verified_originals'], 0)
                self.assertEqual(report['coverage']['origin_or_cipher_held'], 1)


if __name__ == '__main__':
    unittest.main()
