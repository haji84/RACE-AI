"""Pin expiry-independent weather score restoration to its original scope."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_nationwide_cipher_history as git_archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.gorical import weather_trial_receipts as receipts
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY
from tests import test_gorical_weather_trial_receipts as source_fixture
from tests.test_gorical_weather_trial_receipts import DAY, PAIR, RACE, RUN, SCOPE, stamp
from tests.test_keirin_nationwide_cipher_history import git


class WeatherScoreArchiveTests(TestCase):
    def test_first_complete_score_restores_in_a_new_clone_after_artifact_expiry(self):
        from race_ai.gorical import weather_trial_score_archive as scores

        fixture = source_fixture.WeatherTrialReceiptTests()
        fixture.setUp()
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            remote, writer, reader = (folder / name for name in ('archive.git', 'writer', 'reader'))
            git(folder, 'init', '--bare', '-b', git_archive.BRANCH, str(remote))
            git(folder, 'clone', str(remote), str(writer))
            git(writer, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                'commit', '--allow-empty', '-m', 'Unmodified archive')
            git(writer, 'push', 'origin', f'HEAD:refs/heads/{git_archive.BRANCH}')
            pin = git(writer, 'rev-parse', 'HEAD').strip()
            private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
            pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption())
            public = private.public_key()
            public_path = writer / OWNER_PUBLIC_KEY
            public_path.parent.mkdir(parents=True)
            public_path.write_bytes(public.public_bytes(serialization.Encoding.PEM,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo))
            key_pin = sha256(public.public_bytes(serialization.Encoding.DER,
                                                 serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
            case = fixture.report['races'][0]
            fixture.report['archive_commit'] = case['evaluation']['archive_commit'] = pin
            fixture.run['head_sha'] = fixture.report['code_sha'] = fixture.artifact['workflow_run']['head_sha'] = pin
            for job in fixture.jobs:
                job['head_sha'] = pin
            private_score = dict(case['evaluation'], proprietary='hidden-fixture-result')
            del private_score['encrypted_score_sha256']
            payload = dict(day_jst=DAY, safe_report=dict(day_jst=DAY, scope=receipts.SCOPE),
                           origin=case['origin'], score=private_score, private_nonce='a' * 32)
            official_index = dict(originals={RACE: {'cutoff_at': '2026-12-03T00:23:00Z'}}, results={})
            with (patch.object(codec.storage, 'PINNED_OWNER_SPKI_SHA256', key_pin),
                  patch.object(records, 'RecordStore', return_value=SimpleNamespace(index=official_index)) as index):
                fixture.cipher = codec.seal_evidence(payload, public_path.read_bytes(), DAY, stamp(27))
                case['evaluation']['encrypted_score_sha256'] = sha256(fixture.cipher).hexdigest()
                fixture.zip()
                packet = receipts.completed_score_packet(writer, fixture.client, str(RUN), 1, pin, pin)
                with self.assertRaisesRegex(ValueError, 'OFFICIAL_REVISION'):
                    scores.append_score(writer, packet, pem, synthetic_local=True)
                official_index['results'][RACE] = [
                    dict(evidence_sha256=PAIR['result_revision_sha256'], observed_at='2026-12-03T01:30:00Z'),
                ]
                official_index['originals'][RACE]['cutoff_at'] = '2026-12-03T00:17:00Z'
                with self.assertRaisesRegex(ValueError, 'READBACK_CUTOFF'):
                    scores.append_score(writer, packet, pem, synthetic_local=True)
                official_index['originals'][RACE]['cutoff_at'] = '2026-12-03T00:23:00Z'
                saved = scores.append_score(writer, packet, pem, synthetic_local=True)
                self.assertTrue(saved['written'])
                repeated = scores.append_score(writer, packet, pem, synthetic_local=True)
                self.assertFalse(repeated['written'])
                self.assertEqual(repeated['archive_commit'], saved['archive_commit'])
                git(folder, 'clone', str(remote), str(reader))
                restored_pin = records.fetch_partial_head(reader, synthetic_local=True, with_ancestry=True)
                archived = scores.read_score(reader, restored_pin, pin, [PAIR], pem, synthetic_local=True)
                self.assertEqual(archived['scope_sha256'], SCOPE)
                self.assertEqual(archived['artifact_zip_sha256'], packet['receipt']['artifact_zip_sha256'])
                self.assertEqual(archived['source'], 'encrypted_git')
                altered = dict(PAIR, result_revision_sha256='1' * 64)
                self.assertIsNone(scores.read_score(reader, restored_pin, pin, [altered], pem, synthetic_local=True))
                index.assert_called_with(reader, DAY, index_commit=pin, synthetic_local=True)
                for name in git(reader, 'ls-tree', '-r', '--name-only', restored_pin).splitlines():
                    self.assertNotIn('hidden-fixture-result', git(reader, 'show', f'{restored_pin}:{name}'))
