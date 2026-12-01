from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai.gorical import freeze
from race_ai.gorical.model import SimulationConfig, predict
from race_ai.keirin_official_run_history import storage
from tests.test_gorical_model import card


DAY = '2026-10-08'
RACE = '202610080101'
COMMIT = 'a' * 40
CODE = 'b' * 40
START = datetime(2026, 10, 8, 1, tzinfo=timezone.utc)
CUTOFF = START + timedelta(minutes=20)


class GoricalFreezeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption())
        cls.public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                                   serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.pin = sha256(key.public_key().public_bytes(serialization.Encoding.DER,
                                                      serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()

    def setUp(self):
        key_pin = patch.object(storage, 'PINNED_OWNER_SPKI_SHA256', self.pin)
        key_pin.start()
        self.addCleanup(key_pin.stop)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve() / 'shadow'
        self.store = SimpleNamespace(day=DAY, head=COMMIT, index={
            'originals': {RACE: {'race_id': RACE, 'cutoff_at': CUTOFF.isoformat(), 'evidence_sha256': '1' * 64}}
        })

    def source(self, race_id, at):
        return dict(card(), race_id=race_id, cutoff_at=CUTOFF.isoformat(), inputs_as_of=at), []

    def freeze_day(self, *, now=lambda: START, source=None):
        return freeze._freeze_day(store=self.store, code_commit=CODE, output_dir=self.folder,
                                  load_source=source or self.source, private_pem=self.private,
                                  owner_public_pem=self.public, count=1, predict=predict,
                                  config=SimulationConfig(trials=16, max_trials=16), now=now)

    def test_create_only_restore_keeps_first_ciphertext_and_validates_bundle(self):
        report = self.freeze_day()
        self.assertEqual(report['new_ciphertexts'], 1)
        self.assertEqual(report['genuine_gorical_pre_cutoff_originals'], 0)
        path, = self.folder.iterdir()
        saved = path.read_bytes()
        self.assertNotIn(RACE.encode(), saved)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        digest = sha256(saved).hexdigest()
        readback = freeze.validate_shadow_cipher(saved, private_pem=self.private,
            expected_cipher_sha256=digest, expected_slot=path.name.removesuffix('.sealed.json'),
            expected_archive_commit=COMMIT, independent_at=START + timedelta(minutes=4))
        self.assertEqual(readback['archive_commit'], COMMIT)
        self.assertEqual(readback['cipher_sha256'], digest)
        self.assertEqual(readback['cutoff_at'], CUTOFF.isoformat())
        self.assertEqual(readback['stage'], 'P1')
        self.assertEqual(readback['scope'], freeze.SHADOW)
        with self.assertRaisesRegex(ValueError, 'CIPHER_HASH'):
            freeze.validate_shadow_cipher(saved, private_pem=self.private, expected_cipher_sha256='f' * 64)
        with self.assertRaisesRegex(ValueError, 'INDEPENDENT_CLOCK'):
            freeze.validate_shadow_cipher(saved, private_pem=self.private,
                expected_cipher_sha256=digest, independent_at=START + timedelta(minutes=6))
        source = Mock(side_effect=AssertionError('Existing original must never be regenerated'))
        second = self.freeze_day(source=source)
        self.assertEqual(second['new_ciphertexts'], 0)
        self.assertEqual(second['coverage'].get('existing_slot_preserved'), 1)
        self.assertEqual(path.read_bytes(), saved)
        source.assert_not_called()

    def test_elapsed_clock_discards_sealing_after_t15(self):
        readings = iter([START, START, START, START, START + timedelta(minutes=6)])
        report = self.freeze_day(now=lambda: next(readings))
        self.assertEqual(report['new_ciphertexts'], 0)
        self.assertEqual(report['coverage'].get('outside_margin_after_seal'), 1)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_previous_day_replay_and_same_day_label_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'NOT_CURRENT_JST_DAY'):
            self.freeze_day(now=lambda: START + timedelta(days=1))
        def labelled_card(race_id, at):
            current, _ = self.source(race_id, at)
            return current, [{'race_id': 'other', 'activity_day': DAY,
                              'available_at': (START - timedelta(minutes=1)).isoformat()}]
        report = self.freeze_day(source=labelled_card)
        self.assertEqual(report['new_ciphertexts'], 0)
        self.assertEqual(report['coverage'].get('official_source_held'), 1)

    def test_producer_holds_a_clock_regression_after_cipher_creation(self):
        readings = iter([START, START, START, START, START, START + timedelta(seconds=1), START])
        report = self.freeze_day(now=lambda: next(readings))
        self.assertEqual(report['genuine_gorical_pre_cutoff_originals'], 0)
        self.assertEqual(report['coverage'].get('local_create_clock_held'), 1)
        self.assertEqual(report['coverage'].get('local_create_within_margin'), None)

    def test_readback_rejects_disagreement_between_authenticated_clocks(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        resealed = freeze.codec.seal_evidence(payload, self.public, DAY,
                                             (START - timedelta(minutes=1)).isoformat())
        with self.assertRaisesRegex(ValueError, 'PRODUCER_CLOCK'):
            freeze.validate_shadow_cipher(resealed, private_pem=self.private,
                expected_cipher_sha256=sha256(resealed).hexdigest())

    def test_reader_rejects_a_payload_with_retained_old_forecast_digest(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        modified = deepcopy(payload)
        modified['forecast']['trifecta']['1-2-3'] = 1.0
        sealed = freeze.codec.seal_evidence(modified, self.public, DAY, payload['seal_started_at'])
        with self.assertRaisesRegex(ValueError, 'FORECAST_BINDING'):
            freeze.validate_shadow_cipher(sealed, private_pem=self.private,
                expected_cipher_sha256=sha256(sealed).hexdigest())


if __name__ == '__main__':
    unittest.main()
