"""Check first-write weather retention and replay from an independent Git clone."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_run_history as codec
from race_ai.gorical import weather_archive as weather
from race_ai.gorical import weather_trial_archive as humidity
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

    def test_authenticated_humidity_pair_is_restored_from_git_and_is_immutable(self):
        day = '2026-12-03'
        race = '202612032806'
        code = self.initial
        self.packets['producer']['archive_bytes'] += b'c' * 800_000
        trial = dict(day_jst=day, race_id=race, source_archive_commit=self.initial, payload='owner-only trial')
        proof = dict(race_id=race, run_id=RUN_ID, code_sha=code,
                     readback_completed_at='2026-12-03T05:02:00+00:00', weather_attestation_sha256='a' * 64)
        with patch.object(humidity, '_verified_trial', return_value=(trial, proof)) as verify:
            result = humidity.append_trial(self.writer, RUN_ID, code, self.packets, self.private_pem,
                                           weather_attestation_sha256='a' * 64,
                                           synthetic_local=True)
            self.assertTrue(result['written'])
            replayed = humidity.read_trial(self.reader, result['archive_commit'], RUN_ID, code,
                                            self.private_pem, synthetic_local=True)
            self.assertEqual(replayed, (trial, proof))
            self.assertEqual(verify.call_args.args, (self.reader.resolve(), RUN_ID, code,
                                                      self.packets, self.private_pem))
            self.assertEqual(humidity.read_day_trials(self.reader, result['archive_commit'], day, code,
                                                     self.private_pem, synthetic_local=True),
                             {RUN_ID: (trial, proof)})
            again = humidity.append_trial(self.writer, RUN_ID, code, self.packets, self.private_pem,
                                          weather_attestation_sha256='a' * 64,
                                          synthetic_local=True)
            self.assertFalse(again['written'])
            self.assertEqual(again['archive_commit'], result['archive_commit'])
            with self.assertRaisesRegex(ValueError, 'TRIAL_WEATHER_BINDING'):
                humidity.append_trial(self.writer, RUN_ID, code, self.packets, self.private_pem,
                                      weather_attestation_sha256='b' * 64, synthetic_local=True)
        for blob_path in humidity._paths(day, RUN_ID):
            self.assertNotIn('owner-only trial', git(self.reader, 'show', f"{result['archive_commit']}:{blob_path}"))


class WeatherArchiveSourceTests(TestCase):
    def test_new_automatic_packets_require_the_run_clock_and_old_sealed_packets_restore(self):
        identity = dict(id=1416489937, full_name='haji84/RACE-AI')
        run = dict(id=654321, head_branch='main', head_sha=SOURCE_CODE, repository=identity,
                   head_repository=identity, path=weather.weather.P1_WORKFLOW, status='completed',
                   event='schedule', run_attempt=1, created_at='2026-12-03T22:52:49Z')
        trigger = weather.weather._p1_binding(run, SOURCE_CODE, 'in_progress')
        base = '/actions/runs/654321'
        attempt_path = base + '/attempts/1'
        legacy = {attempt_path: run}
        server = {base: run, attempt_path: dict(run, created_at='2026-12-03T22:52:50Z')}
        packet = dict(run=dict(id=int(RUN_ID), run_attempt=1, status='completed', conclusion='success'),
                      job=dict(run_id=int(RUN_ID), run_attempt=1))
        packets = dict(producer=packet, readback=packet)
        with (patch.object(weather, '_source', return_value=('202612047401', trigger)),
              patch.object(weather.weather, '_attest_packets') as attest):
            client = SimpleNamespace(json=server.__getitem__)
            self.assertEqual(weather.parent_evidence(client, packets), server)
            weather._verified_observation(Path('.'), RUN_ID, SOURCE_CODE, packets, server)
            with self.assertRaisesRegex(ValueError, 'WEATHER_ARCHIVE_PARENT_EVIDENCE'):
                weather._verified_observation(Path('.'), RUN_ID, SOURCE_CODE, packets, legacy)
            weather._verified_observation(Path('.'), RUN_ID, SOURCE_CODE, packets, legacy, allow_legacy=True)
            with self.assertRaisesRegex(ValueError, 'P1_SERVER_MISMATCH'):
                weather._verified_observation(Path('.'), RUN_ID, SOURCE_CODE, packets,
                                              {attempt_path: server[attempt_path]}, allow_legacy=True)
            self.assertEqual(attest.call_count, 2)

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
