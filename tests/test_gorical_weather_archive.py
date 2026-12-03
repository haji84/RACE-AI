"""Check first-write weather retention and replay from an independent Git clone."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_run_history as codec
from race_ai.gorical import weather_archive as weather
from scripts.keirin_gorical_retain_weather import checked_source
from tests.test_keirin_nationwide_cipher_history import git


DAY, RUN_ID, SOURCE_CODE = '2026-12-04', '123456', 'b' * 40


class WeatherArchiveTests(TestCase):
    @classmethod
    def setUpClass(cls):
        private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.private_pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption())
        key = private.public_key()
        cls.owner_key = key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.pin = sha256(key.public_bytes(serialization.Encoding.DER,
                                          serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        remote = root / 'archive.git'
        git(root, 'init', '--bare', '-b', archive.BRANCH, str(remote))
        self.writer, self.reader = root / 'writer', root / 'reader'
        git(root, 'clone', str(remote), str(self.writer))
        git(self.writer, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '--allow-empty', '-m', 'Unmodified archive')
        git(self.writer, 'push', 'origin', f'HEAD:refs/heads/{archive.BRANCH}')
        git(root, 'clone', str(remote), str(self.reader))
        self.initial = git(self.writer, 'rev-parse', 'HEAD').strip()
        owner_key = self.writer / weather.OWNER_PUBLIC_KEY
        owner_key.parent.mkdir(parents=True)
        owner_key.write_bytes(self.owner_key)
        key_patch = patch.object(codec.storage, 'PINNED_OWNER_SPKI_SHA256', self.pin)
        key_patch.start()
        self.addCleanup(key_patch.stop)
        self.packets = {role: dict(run={'id': int(RUN_ID)}, job={}, artifact={},
                                   archive_bytes=f'private archive {role}'.encode())
                        for role in ('producer', 'readback')}
        self.attestation = dict(run_id=RUN_ID, code_sha=SOURCE_CODE,
                                race=dict(race_id='202612047401', archive_commit=self.initial),
                                readback_completed_at='2026-12-03T23:15:00+00:00')

    def append(self):
        return weather.append_observation(self.writer, RUN_ID, SOURCE_CODE, self.packets, {}, self.private_pem,
                                          synthetic_local=True)

    def test_replay_uses_the_exact_first_encrypted_packets_without_actions_artifacts(self):
        with patch.object(weather, '_verified_observation', return_value=self.attestation) as verify:
            saved = self.append()
            self.assertTrue(saved['written'])
            repeated = self.append()
            self.assertFalse(repeated['written'])
            self.assertEqual(repeated['archive_commit'], saved['archive_commit'])
            git(self.reader, 'fetch', 'origin', archive.BRANCH)
            replayed = weather.read_observation(self.reader, saved['archive_commit'], DAY, RUN_ID,
                                                self.private_pem, synthetic_local=True)
            self.assertEqual(replayed, self.attestation)
            self.assertEqual(verify.call_args.args, (self.reader.resolve(), RUN_ID, SOURCE_CODE, self.packets, {}))
        cipher_path, receipt_path = weather._paths(DAY, RUN_ID)
        for path in (cipher_path, receipt_path):
            self.assertNotIn('private archive', git(self.reader, 'show', f"{saved['archive_commit']}:{path}"))

    def test_mismatched_ciphertext_cannot_be_replayed_or_replaced(self):
        with patch.object(weather, '_verified_observation', return_value=self.attestation):
            saved = self.append()
            head = saved['archive_commit']
            cipher, receipt = weather._paths(DAY, RUN_ID)
            record = archive.read_blob_bytes(self.writer, head, receipt)
            with patch.object(archive, 'read_blob_bytes', side_effect=lambda *args, **kwargs:
                              b'wrong ciphertext' if args[2] == cipher else record):
                with self.assertRaisesRegex(ValueError, 'WEATHER_ARCHIVE_CIPHER_BINDING'):
                    weather.read_observation(self.writer, head, DAY, RUN_ID, self.private_pem, synthetic_local=True)

    def test_local_commit_outside_the_shared_archive_is_rejected(self):
        git(self.writer, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '--allow-empty', '-m', 'Unpushed commit')
        elsewhere = git(self.writer, 'rev-parse', 'HEAD').strip()
        with self.assertRaisesRegex(ValueError, 'WEATHER_ARCHIVE_PIN_LINEAGE'):
            weather.read_observation(self.writer, elsewhere, DAY, RUN_ID, self.private_pem, synthetic_local=True)


class WeatherArchiveSourceTests(TestCase):
    def test_accepts_only_exact_completed_first_weather_source(self):
        identity = dict(id=1416489937, full_name='haji84/RACE-AI')
        source = dict(id=int(RUN_ID), head_branch='main', head_sha=SOURCE_CODE, repository=identity,
                      head_repository=identity, path='.github/workflows/keirin-gorical-research.yml',
                      status='completed', conclusion='success', event='workflow_run', run_attempt=1)
        event = dict(action='completed', repository=identity, workflow_run=source)
        checked_source(event, RUN_ID, '1', SOURCE_CODE)
        checked_source(dict(event, workflow_run=dict(source, conclusion='failure')), RUN_ID, '1', SOURCE_CODE)
        for changes in (
            {'event': 'pull_request'}, {'conclusion': 'cancelled'}, {'conclusion': 'timed_out'}, {'run_attempt': True},
            {'id': int(RUN_ID) + 1}, {'head_sha': 'c' * 40}, {'head_branch': 'topic'},
            {'head_repository': dict(identity, id=0)}, {'path': '.github/workflows/other.yml'},
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, 'RETENTION_SOURCE'):
                checked_source(dict(event, workflow_run=dict(source, **changes)), RUN_ID, '1', SOURCE_CODE)

    def test_restored_packets_must_belong_to_the_original_first_attempt(self):
        packet = dict(run=dict(id=int(RUN_ID), run_attempt=1, status='completed', conclusion='success'),
                      job=dict(run_id=int(RUN_ID), run_attempt=1))
        packets = dict(producer=packet, readback=packet)
        with (patch.object(weather, '_source', return_value=('202612047401', None)),
              patch.object(weather.weather, '_attest_packets') as verify):
            weather._verified_observation(Path('.'), RUN_ID, SOURCE_CODE, packets, {})
            failed = dict(packet, run=dict(packet['run'], conclusion='failure'))
            weather._verified_observation(Path('.'), RUN_ID, SOURCE_CODE, dict(producer=failed, readback=failed), {})
            verify.reset_mock()
            for changed in (dict(packet, job=dict(packet['job'], run_attempt=2)),
                            dict(packet, run=dict(packet['run'], id=int(RUN_ID) + 1)),
                            dict(packet, run=dict(packet['run'], run_attempt=True))):
                with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'WEATHER_ARCHIVE_SERVER_RUN'):
                    weather._verified_observation(Path('.'), RUN_ID, SOURCE_CODE, dict(packets, readback=changed), {})
            verify.assert_not_called()
