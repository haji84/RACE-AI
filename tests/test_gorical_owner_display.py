from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai.gorical import owner_display
from race_ai.keirin_official_run_history import decrypt_evidence, seal_evidence, storage


class OwnerDisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption())
        cls.public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                                   serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.fingerprint = sha256(key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()

    def setUp(self):
        pin = patch.object(storage, 'PINNED_OWNER_SPKI_SHA256', self.fingerprint)
        pin.start()
        self.addCleanup(pin.stop)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.stage = self.root / 'stage'
        (self.stage / 'gorical').mkdir(parents=True)
        self.files = {'style.css': b'.base {display: grid}', 'gorical/gorical.css': b'.gp {display: block}',
                      'gorical/index.html': b'<!doctype html><title>fixture private forecast</title>'}
        for name, data in self.files.items():
            (self.stage / name).write_bytes(data)
        self.report = dict(schema='GORICAL_PAGES_PREVIEW_PROOF_V1', day='2026-12-05', code_sha='a' * 40,
                           archive_commit='b' * 40, odds_commit=None, observed_at='2026-12-04T22:00:00+00:00',
                           official_originals=2, rendered_races=2, rendered_results=1, rendered_quotes=0,
                           rendered_files=3, pages_path='gorical/index.html', published=False,
                           packet_sha256='c' * 64, html_sha256=sha256(self.files['gorical/index.html']).hexdigest())

    def seal(self):
        return owner_display.seal_preview(self.stage, self.report, self.public, self.private)

    def restore(self, raw, receipt, name='offline', **changes):
        options = dict(cipher_sha256=receipt['cipher_sha256'], render_binding_sha256=receipt['render_binding_sha256'])
        return owner_display.restore_preview(raw, self.private, self.root / name, **(options | changes))

    def test_encrypted_bundle_restores_exact_allowlisted_page_and_css_privately(self):
        raw, receipt = self.seal()
        self.assertEqual(receipt['cipher_sha256'], sha256(raw).hexdigest())
        self.assertEqual(receipt['files_verified'], 3)
        self.assertEqual(receipt['file_manifest_sha256'],
                         owner_display.digest({name: sha256(data).hexdigest() for name, data in self.files.items()}))
        self.assertNotIn(b'fixture private forecast', raw)
        self.assertNotIn('fixture private forecast', str(receipt))
        out = self.root / 'offline'
        self.assertEqual(self.restore(raw, receipt), out / 'gorical/index.html')
        self.assertEqual(out.stat().st_mode & 0o777, 0o700)
        self.assertEqual((out / 'gorical').stat().st_mode & 0o777, 0o700)
        for name, data in self.files.items():
            path = out / name
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(str(path.relative_to(out)) for path in out.rglob('*') if path.is_file()),
                         sorted(self.files))
        with self.assertRaises(FileExistsError):
            self.restore(raw, receipt)

    def test_unsafe_destination_or_bad_cipher_and_binding_fail_before_writing(self):
        raw, receipt = self.seal()
        with self.assertRaises(ValueError):
            self.restore(raw + b' ', receipt)
        with self.assertRaises(ValueError):
            self.restore(raw, receipt, render_binding_sha256='e' * 64)
        symlink = self.root / 'shortcut'
        symlink.symlink_to(self.stage, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.restore(raw, receipt, 'shortcut/nested')
        self.assertFalse((self.root / 'offline').exists())
        self.assertFalse((self.stage / 'nested').exists())

    def test_restore_refuses_a_parent_writable_by_other_users(self):
        raw, receipt = self.seal()
        shared = self.root / 'shared'
        shared.mkdir()
        shared.chmod(0o777)
        with self.assertRaises(ValueError):
            self.restore(raw, receipt, 'shared/offline')
        self.assertFalse((shared / 'offline').exists())

    def test_even_a_valid_cipher_with_an_unapproved_member_cannot_restore(self):
        raw, receipt = self.seal()
        payload = decrypt_evidence(raw, self.private)
        payload['files']['../other.html'] = deepcopy(payload['files']['gorical/index.html'])
        invalid = seal_evidence(payload, self.public, self.report['day'], self.report['observed_at'])
        with self.assertRaises(ValueError):
            self.restore(invalid, receipt, cipher_sha256=sha256(invalid).hexdigest())
        self.assertFalse((self.root / 'offline').exists())

    def test_stage_mismatch_and_extra_files_prevent_sealing(self):
        page = self.stage / 'gorical/index.html'
        page.write_bytes(page.read_bytes() + b'changed')
        with self.assertRaises(ValueError):
            self.seal()
        page.write_bytes(self.files['gorical/index.html'])
        (self.stage / 'extra.txt').write_text('private source')
        with self.assertRaises(ValueError):
            self.seal()


if __name__ == '__main__':
    unittest.main()
