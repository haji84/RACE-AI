from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceError
from race_ai.gorical import editorial_winner
from research.chatgpt_dt_r1.policy import digest


class EditorialWinnerTests(TestCase):
    def setUp(self):
        self.claim = {
            'scoreable': [{'type': 'top_mark_wins', 'finish_rank': 1, 'rider_number': 3,
                           'reference_kind': 'editorial_top_mark'}],
            'qualitative': [{'type': 'unobserved_tactics'}],
        }
        self.now = datetime.fromisoformat('2026-12-06T06:20:00+00:00')
        self.original = {'evidence_sha256': editorial_winner.ORIGINAL, 'cutoff_at': editorial_winner.OFFICIAL_CUTOFF}
        self.revision = {'evidence_sha256': 'b' * 64, 'observed_at': '2026-12-06T06:18:00Z'}
        self.store = SimpleNamespace(head='a' * 40, index={'originals': {editorial_winner.RACE_ID: self.original},
                                                          'results': {editorial_winner.RACE_ID: [self.revision]}})

    def test_retained_cipher_uses_canonical_owner_envelope(self):
        repo = Path(__file__).resolve().parents[1]
        raw = (repo / editorial_winner.CLAIM_PACKET).read_bytes()
        envelope = codec._checked_cipher(raw)
        self.assertEqual(envelope['day_jst'], editorial_winner.DAY)
        self.assertNotIn(b'rider_number', raw)

    def test_claim_change_and_invalid_rank_are_rejected(self):
        self.assertEqual(editorial_winner._claim_number(self.claim, digest(self.claim)), 3)
        with self.assertRaisesRegex(ValueError, 'GORICAL_EDITORIAL_WINNER_CLAIM_HASH'):
            editorial_winner._claim_number(self.claim, '0' * 64)
        self.claim['scoreable'][0]['finish_rank'] = 2
        with self.assertRaisesRegex(ValueError, 'GORICAL_EDITORIAL_WINNER_MARK'):
            editorial_winner._claim_number(self.claim, digest(self.claim))

    def test_registration_read_uses_the_existing_runner_token_transport(self):
        with patch.object(editorial_winner, 'GitHubEvidenceClient') as client:
            client.return_value.json.side_effect = GitHubEvidenceError('GITHUB_EVIDENCE_HTTP_403')
            with self.assertRaisesRegex(GitHubEvidenceError, 'GITHUB_EVIDENCE_HTTP_403'):
                editorial_winner._verified_claim(Path('.'), b'fixture')
        client.assert_called_once_with()
        client.return_value.json.assert_called_once_with(f'/issues/comments/{editorial_winner.COMMENT_ID}')

    def test_registration_must_be_immutable_and_earlier_than_deadline(self):
        body = f'{editorial_winner.RACE_ID}\n{editorial_winner.CLAIM_SHA}'
        body_sha = sha256(body.encode()).hexdigest()
        comment = {
            'id': editorial_winner.COMMENT_ID, 'issue_url': editorial_winner.ISSUE_URL,
            'user': {'login': 'haji84'}, 'body': body,
            'created_at': '2026-12-06T04:00:00Z', 'updated_at': editorial_winner.COMMENT_UPDATED_AT,
        }
        editorial_winner._verify_registration(comment, body_sha)
        for changes in ({'body': body + 'edited'}, {'updated_at': '2026-12-06T05:55:00Z'},
                        {'user': {'login': 'another-author'}}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(ValueError, 'GORICAL_EDITORIAL_WINNER_LOCK'):
                    editorial_winner._verify_registration(dict(comment, **changes), body_sha)

    def test_result_only_scores_the_verified_revision_and_does_not_publish_a_pick(self):
        row = {
            'race_id': editorial_winner.RACE_ID, 'source_original_evidence_sha256': editorial_winner.ORIGINAL,
            'result_revision_evidence_sha256': self.revision['evidence_sha256'], 'result_source_sha256': 'c' * 64,
            'result_source_observed_at': '2026-12-06T06:17:50Z',
        }
        reader = Mock()
        reader._latest.return_value = row
        with (patch.object(editorial_winner, '_verified_claim', return_value=(3, 1)),
              patch.object(editorial_winner.records, 'RecordStore', return_value=self.store),
              patch.object(editorial_winner, 'OfficialHistory', return_value=reader),
              patch.object(editorial_winner, 'official_history_record',
                           return_value={'finish': [3, 7, 2, 1, 5, 4, 6]})):
            report, private = editorial_winner.audit_registered_winner(Path('.'), 'a' * 40, b'fixture', now=self.now)
        self.assertEqual(report['state'], 'SCORED')
        self.assertEqual(report['counts'], {'registered_marks': 1, 'official_results': 1,
                                            'unobserved_qualitative_claims': 1})
        self.assertEqual(private, {'main_mark_hits': 1})
        self.assertNotIn('main_mark_hits', str(report))
        self.assertNotIn('rider_number', str(report))
        self.assertNotIn('finish', report)

    def test_source_observation_must_also_follow_the_scheduled_start(self):
        row = {
            'race_id': editorial_winner.RACE_ID, 'source_original_evidence_sha256': editorial_winner.ORIGINAL,
            'result_revision_evidence_sha256': self.revision['evidence_sha256'],
            'result_source_observed_at': '2026-12-06T06:13:00Z',
        }
        reader = Mock()
        reader._latest.return_value = row
        with (patch.object(editorial_winner, '_verified_claim', return_value=(3, 1)),
              patch.object(editorial_winner.records, 'RecordStore', return_value=self.store),
              patch.object(editorial_winner, 'OfficialHistory', return_value=reader)):
            with self.assertRaisesRegex(ValueError, 'GORICAL_EDITORIAL_WINNER_SOURCE_CLOCK'):
                editorial_winner.audit_registered_winner(Path('.'), 'a' * 40, b'fixture', now=self.now)

    def test_absent_or_nonmatching_results_do_not_get_scored(self):
        pending_store = SimpleNamespace(head='a' * 40, index={'originals': {editorial_winner.RACE_ID: self.original},
                                                              'results': {}})
        with (patch.object(editorial_winner, '_verified_claim', return_value=(3, 1)),
              patch.object(editorial_winner.records, 'RecordStore', return_value=pending_store),
              patch.object(editorial_winner, 'OfficialHistory') as history):
            report, private = editorial_winner.audit_registered_winner(Path('.'), 'a' * 40, b'fixture', now=self.now)
        history.assert_not_called()
        self.assertEqual(report['state'], 'WAIT_OFFICIAL_RESULT')
        self.assertEqual(report['counts']['official_results'], 0)
        self.assertEqual(private, {'main_mark_hits': None})

        reader = Mock()
        reader._latest.return_value = {'race_id': editorial_winner.RACE_ID,
                                       'source_original_evidence_sha256': '0' * 64}
        with (patch.object(editorial_winner, '_verified_claim', return_value=(3, 1)),
              patch.object(editorial_winner.records, 'RecordStore', return_value=self.store),
              patch.object(editorial_winner, 'OfficialHistory', return_value=reader)):
            with self.assertRaisesRegex(ValueError, 'GORICAL_EDITORIAL_WINNER_RESULT_LINKAGE'):
                editorial_winner.audit_registered_winner(Path('.'), 'a' * 40, b'fixture', now=self.now)

    def _alternate_registration(self, repo, **changes):
        race = '202612066103'
        registration = dict(schema='GORICAL_PROSPECTIVE_EDITORIAL_WINNER_REGISTRATION_V1',
                            day='2026-12-06', race_id=race, comment_id=1001,
                            comment_updated_at='2026-12-06T07:22:51Z', comment_body_sha256='a' * 64,
                            claim_sha256=digest(self.claim), source_sha256='b' * 64, original_sha256='c' * 64,
                            observed_at='2026-12-06T16:22:45+09:00',
                            registration_deadline='2026-12-06T16:35:00+09:00',
                            official_cutoff='2026-12-06T16:52:00+09:00',
                            publisher_cutoff='2026-12-06T16:50:00+09:00', race_start='2026-12-06T16:55:00+09:00')
        registration.update(changes)
        folder = repo / 'docs/evidence/gorical-611/editorial-winner'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f'{race}.json').write_text(json.dumps(registration))
        return race, registration

    def test_data_registered_race_uses_its_own_original_and_cutoff(self):
        with TemporaryDirectory() as work:
            repo = Path(work)
            race, registration = self._alternate_registration(repo)
            original = {'evidence_sha256': registration['original_sha256'], 'cutoff_at': registration['official_cutoff']}
            revision = {'evidence_sha256': 'd' * 64, 'observed_at': '2026-12-06T08:02:00Z'}
            store = SimpleNamespace(head='a' * 40, index={'originals': {race: original},
                                                          'results': {race: [revision]}})
            reader = Mock()
            reader._latest.return_value = dict(race_id=race, source_original_evidence_sha256=original['evidence_sha256'],
                                               result_revision_evidence_sha256=revision['evidence_sha256'],
                                               result_source_sha256='e' * 64,
                                               result_source_observed_at='2026-12-06T08:01:50Z')
            with (patch.object(editorial_winner, '_verified_claim', return_value=(3, 1)),
                  patch.object(editorial_winner.records, 'RecordStore', return_value=store),
                  patch.object(editorial_winner, 'OfficialHistory', return_value=reader),
                  patch.object(editorial_winner, 'official_history_record', return_value={'finish': [3, 1, 2]})):
                report, private = editorial_winner.audit_registered_winner(
                    repo, 'a' * 40, b'fixture', day=registration['day'], race_id=race,
                    now=datetime.fromisoformat('2026-12-06T08:03:00Z'))
        self.assertEqual((report['race_id'], report['state'], report['registration_comment_id']),
                         (race, 'SCORED', registration['comment_id']))
        self.assertEqual(private, {'main_mark_hits': 1})
        self.assertNotIn('finish', str(report))
        self.assertNotIn('main_mark_hits', str(report))

    def test_data_registration_enforces_the_earlier_cutoff_and_exact_race_path(self):
        with TemporaryDirectory() as work:
            repo = Path(work)
            race, registration = self._alternate_registration(
                repo, registration_deadline='2026-12-06T16:37:00+09:00')
            with self.assertRaisesRegex(ValueError, 'GORICAL_EDITORIAL_WINNER_REGISTRATION_CLOCK'):
                editorial_winner._load_registration(repo, registration['day'], race)
            with self.assertRaisesRegex(ValueError, 'GORICAL_EDITORIAL_WINNER_RACE_ID'):
                editorial_winner._load_registration(repo, registration['day'], '../' + race)

    def test_registered_cipher_binds_normalized_publisher_source_to_the_mark(self):
        with TemporaryDirectory() as work:
            repo = Path(work)
            race, registration = self._alternate_registration(repo)
            source = dict(schema='GORICAL_EDITORIAL_PUBLIC_MARK_REFERENCE_V1',
                          source_url='https://keirin.kdreams.jp/tamano/racedetail/6120261205020003/',
                          race_id=race, day=registration['day'], attribution='published expert',
                          publisher_reported_cutoff=registration['publisher_cutoff'],
                          observed_at=registration['observed_at'], displayed_start=registration['race_start'],
                          race_front_mark_car=4, publication_clock_verified=False)
            registration['source_sha256'] = digest(source)
            safe = dict(day_jst=registration['day'], race_id=race, claim_sha256=registration['claim_sha256'],
                        source_sha256=registration['source_sha256'], original_sha256=registration['original_sha256'],
                        registration_comment_id=registration['comment_id'])
            packet = repo / 'claim.sealed.json'
            packet.write_bytes(b'fixture')
            with (patch.object(editorial_winner, 'GitHubEvidenceClient'),
                  patch.object(editorial_winner, '_verify_registration'),
                  patch.object(codec, 'decrypt_evidence', return_value=dict(day_jst=registration['day'],
                               safe_report=safe, claim=self.claim, source_reference=source))):
                with self.assertRaisesRegex(ValueError, 'GORICAL_EDITORIAL_WINNER_PUBLISHER_BINDING'):
                    editorial_winner._verified_claim(repo, b'key', registration=registration, claim_packet=packet)

    def test_committed_registration_files_match_their_encrypted_reports(self):
        repo = Path(__file__).resolve().parents[1]
        directory = repo / 'docs/evidence/gorical-611/editorial-winner'
        manifests = sorted(path for path in directory.glob('*.json') if not path.name.endswith('.sealed.json'))
        self.assertTrue(manifests)
        for path in manifests:
            with self.subTest(registration=path.name):
                expected = json.loads(path.read_bytes())
                row, sealed_path = editorial_winner._load_registration(repo, expected['day'], path.stem)
                expected_report = dict(day_jst=row['day'], race_id=row['race_id'], claim_sha256=row['claim_sha256'],
                                       source_sha256=row['source_sha256'], original_sha256=row['original_sha256'],
                                       registration_comment_id=row['comment_id'])
                cipher = codec._checked_cipher(sealed_path.read_bytes())
                self.assertEqual(cipher['day_jst'], row['day'])
                self.assertEqual(cipher['report_sha256'],
                                 sha256(codec._report_bytes(expected_report, row['day'])).hexdigest())
