from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1.archive_line_training import open_archive_line_model, seal_archive_line_model
from research.chatgpt_dt_r1.bundle import validate_public_model
from research.chatgpt_dt_r1.features import FEATURE_NAMES
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.rider_line_history import LINE_RELATIONSHIP_NAMES


class ArchiveLineModelRetentionTest(unittest.TestCase):
    def test_existing_envelope_round_trip_and_digest_binding(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        public = key.public_key()
        pub_pem = public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
        pin = sha256(public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
        model = RankModel.zero(FEATURE_NAMES + LINE_RELATIONSHIP_NAMES).to_dict()
        with self.assertRaisesRegex(ValueError, 'PUBLIC_FEATURE_NAMES_INVALID'):
            validate_public_model(model)
        with patch.object(codec.storage, 'PINNED_OWNER_SPKI_SHA256', pin):
            sealed = seal_archive_line_model(model, pub_pem, observed_at='2026-11-29T03:00:00+00:00')
            self.assertNotIn(b'feature_names', sealed)
            digest = sha256(sealed).hexdigest()
            recovered = open_archive_line_model(sealed, private, expected_sha256=digest)
            self.assertEqual(recovered.to_dict()['model_sha256'], model['model_sha256'])
            with self.assertRaisesRegex(ValueError, 'LINE_MODEL_ENVELOPE_DIGEST_MISMATCH'):
                open_archive_line_model(sealed, private, expected_sha256='0' * 64)
            tampered = json.loads(sealed)
            tampered['observed_at'] = '2026-11-29T03:01:00+00:00'
            raw = codec._canonical(tampered)
            with self.assertRaisesRegex(ValueError, 'EVIDENCE_DECRYPTION_FAILED'):
                open_archive_line_model(raw, private, expected_sha256=sha256(raw).hexdigest())
