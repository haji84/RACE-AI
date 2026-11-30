"""Immutable DT-R1 archive using invented cards, a test key and a local Git remote."""
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from subprocess import DEVNULL, check_output
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_dt_r1_note_archive as archive
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_public_forecasts import PublicForecastGit
from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay, card_from_kdreams
from tests.test_keirin_dt_r1_public_card_replay import (
    KDREAMS_REPLAYED, KDREAMS_URL, RACE_ID, REPO, receipt, source_page,
)


DAY = '2030-01-15'
SECOND = RACE_ID[:-2] + '04'
FROZEN_AT = datetime.fromisoformat('2030-01-15T21:01:00+09:00')


def origin(race_id):
    return f'dt-r1-note-origins/{DAY}/{race_id}.sealed.json'


class LocalStore(PublicForecastGit):
    def _remote(self):
        return 'origin'


class NoteForecastArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.replay = PublicCardReplay(REPO)
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption())
        cls.pin = sha256(key.public_key().public_bytes(serialization.Encoding.DER,
                                                        serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo, remote = Path(temp.name) / 'repo', Path(temp.name) / 'remote.git'
        check_output(['git', 'init', '--bare', str(remote)], stderr=DEVNULL)
        check_output(['git', 'init', str(repo)], stderr=DEVNULL)
        check_output(['git', 'remote', 'add', 'origin', str(remote)], cwd=repo)
        self.store = LocalStore(repo)
        self.baseline = self.store.commit({f'forecasts/{DAY}.json': b'unchanged\n'}, None)
        self.store.push(self.baseline, None)
        self.enterContext(patch.object(codec.storage, 'PINNED_OWNER_SPKI_SHA256', self.pin))

    def _record(self, race_id=RACE_ID, note_hash='c' * 64):
        url = KDREAMS_URL[:-3] + race_id[-2:] + '/'
        raw = source_page().replace(KDREAMS_URL.encode(), url.encode())
        card = card_from_kdreams(race_id, raw, dict(receipt(raw), url=url))
        record = self.replay.predict(card, calculated_at=KDREAMS_REPLAYED)
        return dict(record, source_note_commit='b' * 40, source_note_cipher_sha256=note_hash)

    def _retain(self, records):
        return archive.retain(self.store, day=DAY, records=records, owner_public_pem=self.public, frozen_at=FROZEN_AT)

    def _early_record(self):
        from research.chatgpt_dt_r1.public_card_replay import starter_input_from_kdreams
        raw = source_page()
        capsule = starter_input_from_kdreams(RACE_ID, raw, receipt(raw))
        at = DAY+'T17:00:00+09:00'
        record = self.replay.predict(capsule['card'], calculated_at=at)
        return dict(record, source_note_commit='b'*40, source_note_cipher_sha256='c'*64, starter_input=capsule)

    def _retain_early(self, records):
        return archive.retain(self.store, day=DAY, records=records, owner_public_pem=self.public,
                              frozen_at=DAY+'T20:00:00+09:00')

    def _contest_record(self):
        from research.chatgpt_dt_r1.contest_site_shadow import contest_comparison_from_card
        from research.chatgpt_dt_r1.public_card_replay import starter_input_from_kdreams
        raw = source_page(formation=(1,'bracket_open',(2,'競り'),(3,'競り'),'bracket_close','space',4,5))
        capsule = starter_input_from_kdreams(RACE_ID, raw, receipt(raw))
        record = self.replay.predict(capsule['card'], calculated_at=DAY+'T17:00:00+09:00')
        original = dict(record, source_note_commit='b'*40, source_note_cipher_sha256='c'*64, starter_input=capsule)
        return dict(original, contest_comparison=contest_comparison_from_card(self.replay, original, raw=raw))

    def test_contest_comparison_encrypted_readback_and_independent_replay(self):
        from research.chatgpt_dt_r1.contest_site_shadow import replay_contest_comparison
        original = self._contest_record()
        head = self._retain_early({RACE_ID: original})['archive_commit']
        raw = self.store.read_previous(head, origin(RACE_ID))
        self.assertNotIn(b'contest_comparison', raw)
        read = archive.read_one(self.store, head=head, day=DAY, race_id=RACE_ID, owner_private_pem=self.private)
        self.assertEqual(read, original)
        self.assertEqual(replay_contest_comparison(self.replay, read), dict(
            direct=original['forecast'], contest_uniform=original['contest_comparison']['mixture']['forecast']))

    def test_contest_comparison_rejects_projected_slot_hash_and_selection_tamper(self):
        valid = self._contest_record()
        for section, invalid_value in (
            ('projection_sha256', '0'*64),
            ('direct_forecast_sha256', '0'*64),
            ('mixture_forecast_sha256', '0'*64),
            ('hypotheses', []),
            ('mixture', dict(valid['contest_comparison']['mixture'],
                             selection=dict(valid['contest_comparison']['mixture']['selection'], tickets=[]))),
        ):
            invalid = deepcopy(valid)
            invalid['contest_comparison'][section] = invalid_value
            with self.subTest(section=section), self.assertRaises(ValueError):
                self._retain_early({RACE_ID: invalid})
        self.assertEqual(self.store.head(), self.baseline)

    def test_structurally_valid_altered_probabilities_cannot_pass_independent_replay(self):
        from research.chatgpt_dt_r1.contest_site_shadow import replay_contest_comparison
        from research.chatgpt_dt_r1.policy import digest

        original = self._contest_record()
        candidate = original['contest_comparison']
        mixture = candidate['mixture']
        mixture['forecast'].update(trifectas=original['forecast']['trifectas'],
                                    exactas=original['forecast']['exactas'])
        mixture['selection'] = original['selection']
        candidate['mixture_forecast_sha256'] = digest(mixture['forecast'])
        # Content and the marginal are well-formed, but the independent model
        # replay must still reject a coherently forged mixture.
        archive._checked_record(original, DAY, RACE_ID, DAY+'T20:00:00+09:00')
        with self.assertRaisesRegex(ValueError, 'DT_R1_SITE_CONTEST_MIXTURE_REPLAY'):
            replay_contest_comparison(self.replay, original)

    def test_encrypted_capsule_roundtrip_with_first_origin_unchanged(self):
        original = self._early_record()
        committed = self._retain_early({RACE_ID: original})
        head = committed['archive_commit']
        raw = self.store.read_previous(head, origin(RACE_ID))
        self.assertNotIn(b'starter_input', raw)
        self.assertNotIn(next(iter(original['starter_input']['name_sha256_by_car'].values())).encode(), raw)
        self.assertEqual(archive.read_one(self.store, head=head, day=DAY, race_id=RACE_ID,
                                         owner_private_pem=self.private), original)
        self.assertEqual(self._retain({RACE_ID: self._record()})['archive_commit'], head)
        self.assertEqual(self.store.read_previous(head, origin(RACE_ID)), raw)

    def test_legacy_first_origin_is_never_upgraded_with_a_capsule(self):
        capsule_record = self._early_record()
        first_record = {key: value for key, value in capsule_record.items() if key != 'starter_input'}
        head = self._retain_early({RACE_ID: first_record})['archive_commit']
        raw = self.store.read_previous(head, origin(RACE_ID))
        result = self._retain_early({RACE_ID: capsule_record})
        self.assertEqual(result, dict(state='DT_R1_NOTE_ARCHIVE_UNCHANGED', archive_commit=head,
                                      new_forecasts=0, already_retained=1))
        self.assertEqual(self.store.read_previous(head, origin(RACE_ID)), raw)
        self.assertEqual(archive.read_one(self.store, head=head, day=DAY, race_id=RACE_ID,
                                         owner_private_pem=self.private), first_record)

    def test_capsule_rejects_wrong_bindings_input_or_time(self):
        record = self._early_record()
        altered = []
        for key, value in (
            ('race_id', SECOND), ('source_sha256', 'c'*64), ('source_url', KDREAMS_URL+'?foo=1'),
            ('published_cutoff_at', DAY+'T20:16:00+09:00'), ('observed_at', DAY+'T16:01:00+09:00'),
            ('round_stage', '予選 例示選手1'),
        ):
            invalid = deepcopy(record)
            invalid['starter_input']['card'][key] = value
            altered.append(invalid)
        changed = deepcopy(record)
        changed['starter_input']['card']['riders'][0]['points'] += 1
        altered.append(changed)
        missing = deepcopy(record)
        missing['starter_input']['name_sha256_by_car'].pop('1')
        altered.append(missing)
        plaintext = deepcopy(record)
        plaintext['starter_input']['name_sha256_by_car']['1'] = '例示選手1'
        altered.append(plaintext)
        registered = deepcopy(record)
        registered['starter_input']['card']['riders'][0]['registration'] = '123456'
        altered.append(registered)
        for index, invalid in enumerate(altered):
            with self.subTest(case=index), self.assertRaises(ValueError):
                self._retain_early({RACE_ID: invalid})
        with self.assertRaisesRegex(ValueError, 'STARTER_INPUT_CLOCK'):
            self._retain({RACE_ID: record})
        self.assertEqual(self.store.head(), self.baseline)

    def test_normalizes_starter_names_without_guessing_identity(self):
        from research.chatgpt_dt_r1.public_card_replay import starter_name_sha256
        self.assertEqual(starter_name_sha256(' Ａ　例　示 '), sha256('A例示'.encode()).hexdigest())
        with self.assertRaises(ValueError):
            starter_name_sha256('　 ')

    def test_first_retention_is_encrypted_and_refresh_preserves_the_original(self):
        self.assertEqual(archive.saved_ids(self.store, day=DAY), set())
        first_record = self._record()
        first = self._retain({RACE_ID: first_record})
        self.assertEqual(first, dict(state='DT_R1_NOTE_ARCHIVE_SAVED', archive_commit=self.store.head(),
                                   new_forecasts=1, already_retained=0))
        head = self.store.head()
        raw = self.store.read_previous(head, origin(RACE_ID))
        self.assertNotIn(KDREAMS_URL.encode(), raw)
        self.assertNotIn(b'probability', raw)
        self.assertNotIn(b'tickets', raw)
        self.assertEqual(self.store.read_previous(head, f'forecasts/{DAY}.json'), b'unchanged\n')
        self.assertEqual(archive.read_one(self.store, head=head, day=DAY, race_id=RACE_ID,
                                         owner_private_pem=self.private), first_record)
        self.assertEqual(archive.decode_original(raw, day=DAY, race_id=RACE_ID,
                                                 decrypt=codec.verified_evidence_reader(self.private)), first_record)
        amended = self._retain({RACE_ID: self._record(note_hash='d' * 64)})
        self.assertEqual(amended, dict(state='DT_R1_NOTE_ARCHIVE_UNCHANGED', archive_commit=head,
                                     new_forecasts=0, already_retained=1))
        self.assertEqual(self.store.read_previous(self.store.head(), origin(RACE_ID)), raw)
        self.assertEqual(archive.saved_ids(self.store, day=DAY), {RACE_ID})

    def test_nonfastforward_conflict_keeps_the_other_writer_and_adds_missing_slots(self):
        first, second = self._record(), self._record(SECOND)

        def race_with_other_writer(commit, parent):
            if patched.call_count > 1:
                return original_push(commit, parent)
            with patch.object(self.store, 'push', wraps=original_push):
                self._retain({RACE_ID: self._record(note_hash='e' * 64)})
            # Emulate the git rejection that may arrive after the caller's CAS comparison.
            raise ValueError('KEIRIN_NOTE_FEED_GIT_OPERATION_FAILED')

        original_push = self.store.push
        with patch.object(self.store, 'push', side_effect=race_with_other_writer) as patched:
            result = self._retain({RACE_ID: first, SECOND: second})

        head = self.store.head()
        self.assertEqual(result, dict(state='DT_R1_NOTE_ARCHIVE_SAVED', archive_commit=head,
                                    new_forecasts=1, already_retained=1))
        self.assertEqual(archive.saved_ids(self.store, day=DAY), {RACE_ID, SECOND})
        self.assertEqual(archive.read_one(self.store, head=head, day=DAY, race_id=RACE_ID,
                                         owner_private_pem=self.private)['source_note_cipher_sha256'], 'e' * 64)
        self.assertEqual(archive.read_one(self.store, head=head, day=DAY, race_id=SECOND,
                                         owner_private_pem=self.private), second)

    def test_push_acknowledgement_race_readbacks_the_successful_write_once(self):
        original_push = self.store.push
        first_commits = []

        def advance_after_write(commit, parent):
            original_push(commit, parent)
            first_commits.append(commit)
            changed = self.store.commit({f'references/{DAY}.json': b'other update\n'}, commit)
            original_push(changed, commit)
            raise ValueError('KEIRIN_NOTE_FEED_REMOTE_READBACK')

        with patch.object(self.store, 'push', side_effect=advance_after_write) as attempted:
            result = self._retain({RACE_ID: self._record()})

        self.assertEqual(attempted.call_count, 1)
        self.assertNotEqual(first_commits[0], self.store.head())
        self.assertEqual(result, dict(state='DT_R1_NOTE_ARCHIVE_SAVED', archive_commit=first_commits[0],
                                     new_forecasts=1, already_retained=0))
        self.assertEqual(self.store.read_previous(self.store.head(), f'references/{DAY}.json'), b'other update\n')

    def test_a_descendant_cannot_attest_a_replaced_first_origin(self):
        original_push = self.store.push

        def replace_after_write(commit, parent):
            original_push(commit, parent)
            changed = self.store.commit({origin(RACE_ID): b'replaced'}, commit)
            original_push(changed, commit)
            raise ValueError('KEIRIN_NOTE_FEED_REMOTE_READBACK')

        with patch.object(self.store, 'push', side_effect=replace_after_write), \
             self.assertRaisesRegex(ValueError, 'DT_R1_NOTE_ARCHIVE_READBACK'):
            self._retain({RACE_ID: self._record()})

    def test_mixed_authority_outcome_and_future_clocks_are_rejected_before_writing(self):
        record = self._record()
        for group, key, value in (
            ('forecast', 'cohort', 'prospective'),
            ('forecast', 'source_attestation_sha256', 'a' * 64),
            ('forecast', 'result_rows', [{'finish_position': 1}]),
            ('forecast', 'trifectas', [{**record['forecast']['trifectas'][0], 'result': 1}]),
            ('selection', 'tickets', list(reversed(record['selection']['tickets']))),
            ('evidence', 'history_races', 1),
            ('evidence', 'calculated_at', '2030-01-16T21:00:00+09:00'),
            ('evidence', 'source_url', KDREAMS_URL.replace('racedetail', 'raceresult')),
        ):
            invalid = deepcopy(record)
            invalid[group][key] = value
            with self.subTest(group=group, key=key), self.assertRaises(ValueError):
                self._retain({RACE_ID: invalid})
        self.assertEqual(self.store.head(), self.baseline)

    def test_readback_rejects_a_valid_ciphertext_moved_to_another_race(self):
        self._retain({RACE_ID: self._record()})
        head = self.store.head()
        moved = self.store.commit({origin(SECOND): self.store.read_previous(head, origin(RACE_ID))}, head)
        self.store.push(moved, head)
        with self.assertRaises(ValueError):
            archive.saved_ids(self.store, day=DAY)
        with self.assertRaises(ValueError):
            self._retain({SECOND: self._record(SECOND)})
        with self.assertRaises(ValueError):
            archive.read_one(self.store, head=moved, day=DAY, race_id=SECOND, owner_private_pem=self.private)
