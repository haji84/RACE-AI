from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai.gorical import editorial_winner as winner
from race_ai.gorical import editorial_winner_archive as module
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY
from tests.test_keirin_nationwide_cipher_history import git


PIN = '1' * 40
NEXT = '2' * 40
APPEND = '3' * 40
CODE = '4' * 40
NOW = datetime.fromisoformat('2026-12-06T08:00:00+00:00')


class EditorialWinnerArchiveTests(TestCase):
    def setUp(self):
        self.revision = dict(evidence_sha256='a' * 64, observed_at='2026-12-06T07:00:00+00:00')
        self.index = dict(originals={winner.RACE_ID: dict(
            evidence_sha256=winner.ORIGINAL, cutoff_at=winner.OFFICIAL_CUTOFF)},
            results={winner.RACE_ID: [self.revision]})
        self.indexes = {pin: self.index for pin in (PIN, NEXT, APPEND)}
        self.objects = {}
        self.key = Mock(return_value=b'fixture')
        self.current = PIN
        self.parents = {PIN: {PIN}, NEXT: {PIN, NEXT}, APPEND: {PIN, NEXT, APPEND}}
        patches = [
            patch.object(module.archive, '_remote', return_value='.'),
            patch.object(module.archive, '_cmd', side_effect=self.git),
            patch.object(module.archive, 'read_blob_bytes', side_effect=lambda repo, pin, path, **k: self.objects.get(path)),
            patch.object(module.records, 'fetch_partial_head', side_effect=lambda *a, **k: self.current),
            patch.object(module.records, 'RecordStore', side_effect=lambda *a, index_commit, **k:
                         SimpleNamespace(index=self.indexes[index_commit], read_cipher=Mock())),
            patch.object(module, '_registrations', return_value=(
                (None, winner._legacy_registration(), 'f' * 64),)),
            patch.object(module, 'audit_registered_winner', side_effect=self.audit),
            patch.object(module.score_privacy, 'seal_score_metrics', return_value=b'owner-ciphertext'),
            patch.object(module.score_privacy, 'open_score_metrics', return_value={'main_mark_hits': 1}),
            patch.object(module.archive, '_push_archive_files', side_effect=self.push),
            patch.object(module, '_result_authentication_key', return_value=b'fixture-key'),
        ]
        self.mocks = [p.start() for p in patches]
        self.addCleanup(patch.stopall)

    def git(self, repo, *args, **kwargs):
        if 'merge-base' in args:
            older, newer = args[-2:]
            return (0 if older in self.parents[newer] else 1, '')
        if 'ls-tree' in args:
            return 0, '\n'.join(self.objects)
        if 'log' in args:
            return 0, self.commits[args[-1]][0]
        if 'diff-tree' in args:
            return 0, '\n'.join(f'A\t{path}' for path in self.commits[args[-1]][1])
        return 0, CODE

    def audit(self, repo, pin, private, **kwargs):
        return (dict(state='SCORED', archive_commit=pin,
                    editorial_claim_sha256=winner.CLAIM_SHA,
                    official_original_sha256=winner.ORIGINAL,
                    result_revision_sha256=self.indexes[pin]['results'][winner.RACE_ID][-1]['evidence_sha256'],
                    result_source_sha256='d' * 64,
                    counts=dict(registered_marks=1, official_results=1, unobserved_qualitative_claims=1)),
                {'main_mark_hits': 1})

    def push(self, repo, parent, entries, message):
        self.assertEqual(set(entries).intersection(self.objects), set())
        if not hasattr(self, 'commits'):
            self.commits = {}
        self.objects.update(entries)
        head = format(len(self.objects) + 10, '040x')
        self.indexes[head] = self.indexes[parent]
        self.parents[head] = self.parents[parent] | {head}
        self.commits.update({path: (head, tuple(entries)) for path in entries})
        self.commits[head] = (head, tuple(entries))
        self.current = head
        return 0, head

    def run_reconcile(self, pin=PIN):
        return module.reconcile_editorial_results('.', pin, [winner.DAY], self.key, now=NOW, synthetic_local=True)

    def test_retains_once_then_reuses_verified_cipher_without_auditing_again(self):
        result = self.run_reconcile()
        self.assertEqual(result['counts']['retained'], 1)
        self.assertEqual(result['provider_requests'], 0)
        self.assertNotIn(winner.RACE_ID, str(result))
        self.assertNotIn('main_mark_hits', str(result))
        self.assertEqual(len(self.objects), 2)
        result = self.run_reconcile()
        self.assertEqual(result['counts']['reused'], 1)
        self.mocks[6].assert_called_once()
        self.mocks[9].assert_called_once()
        self.assertGreaterEqual(self.mocks[8].call_count, 2)

    def test_missing_result_is_held_before_opening_key(self):
        self.index['results'].clear()
        result = self.run_reconcile()
        self.assertEqual(result['counts']['held'], 1)
        self.key.assert_not_called()
        self.mocks[6].assert_not_called()

    def test_an_existing_receipt_with_missing_ciphertext_fails_closed(self):
        self.run_reconcile()
        ciphertext, = (p for p in self.objects if p.endswith('.sealed.json'))
        del self.objects[ciphertext]
        self.key.reset_mock()
        with self.assertRaisesRegex(ValueError, 'GORICAL_EDITORIAL_ARCHIVE_INCOMPLETE_RECEIPT'):
            self.run_reconcile()
        self.key.assert_not_called()

    def test_correctly_encrypted_but_unauthenticated_receipt_cannot_suppress_audit(self):
        self.run_reconcile()
        receipt, = (path for path in self.objects if path.endswith('.receipt.json'))
        apparent_receipt = json.loads(self.objects[receipt])
        apparent_receipt['receipt_authentication_tag'] = '0' * 64
        self.objects[receipt] = json.dumps(apparent_receipt).encode()
        previous_decryptions = self.mocks[8].call_count
        with self.assertRaisesRegex(ValueError, 'GORICAL_EDITORIAL_ARCHIVE_RECEIPT_AUTHENTICATION'):
            self.run_reconcile()
        self.assertEqual(self.mocks[8].call_count, previous_decryptions)
        self.mocks[6].assert_called_once()


    def test_unrelated_paths_in_retained_write_are_rejected(self):
        self.run_reconcile()
        head = self.current
        _, paths = self.commits[head]
        self.commits[head] = (head, (*paths, 'unrelated.json'))
        with self.assertRaisesRegex(ValueError, 'GORICAL_EDITORIAL_ARCHIVE_EXCLUSIVE_SCORE_WRITE'):
            self.run_reconcile()
        self.mocks[6].assert_called_once()


    def test_a_changed_result_version_gets_its_own_immutable_key(self):
        self.run_reconcile()
        old = dict(self.objects)
        self.indexes[NEXT] = self.indexes[APPEND] = dict(self.index, results={winner.RACE_ID: [
            self.revision, dict(evidence_sha256='b' * 64, observed_at='2026-12-06T07:30:00+00:00')]})
        self.current = NEXT
        self.assertEqual(self.run_reconcile(NEXT)['counts']['retained'], 1)
        self.assertEqual(len(self.objects), 4)
        self.assertTrue(all(self.objects[path] == value for path, value in old.items()))

    def test_advanced_result_version_is_not_scored_against_stale_pin(self):
        self.indexes[NEXT] = dict(self.index, results={winner.RACE_ID: [
            self.revision, dict(evidence_sha256='b' * 64, observed_at='2026-12-06T07:30:00+00:00')]})
        self.current = NEXT
        self.assertEqual(self.run_reconcile()['counts']['held'], 1)
        self.key.assert_not_called()


    def test_fresh_adjudication_budget_holds_fifth_without_discarding_existing_scores(self):
        registration = winner._legacy_registration()
        self.mocks[5].return_value = tuple((None, registration, str(n) * 64) for n in range(5))
        outcome = self.run_reconcile()
        self.assertEqual(outcome['counts']['retained'], 4)
        self.assertEqual(outcome['counts']['deferred'], 1)
        self.assertEqual(self.mocks[6].call_count, 4)
        followup = self.run_reconcile()
        self.assertEqual(followup['counts']['retained'], 1)
        self.assertEqual(followup['counts']['reused'], 3)
        self.assertEqual(followup['counts']['deferred'], 1)

    def test_no_registrations_avoids_archive_and_key(self):
        self.mocks[5].return_value = ()
        self.assertEqual(self.run_reconcile()['counts']['checked_registries'], 0)
        self.mocks[3].assert_not_called()
        self.mocks[4].assert_not_called()
        self.key.assert_not_called()


class EditorialWinnerDurabilityTests(TestCase):
    def test_protected_checkout_binds_legacy_and_committed_registry_without_decryption(self):
        repo = Path(__file__).resolve().parents[1]
        code = git(repo, 'rev-parse', 'HEAD').strip()
        cases = list(module._registrations(repo, code, {winner.DAY}))
        self.assertIn(winner.RACE_ID, {row['race_id'] for _, row, _ in cases})
        self.assertTrue(any(selector is None for selector, _, _ in cases))
        self.assertTrue(any(selector is not None for selector, _, _ in cases))
        self.assertEqual(list(module._registrations(repo, code, {'2026-12-01'})), [])

    def test_restores_owner_encrypted_receipt_in_a_fresh_clone(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            remote, writer, reader = (root / name for name in ('archive.git', 'writer', 'reader'))
            git(root, 'init', '--bare', '-b', module.archive.BRANCH, str(remote))
            git(root, 'clone', str(remote), str(writer))
            git(writer, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                'commit', '--allow-empty', '-m', 'Synthetic archive')
            git(writer, 'push', 'origin', f'HEAD:refs/heads/{module.archive.BRANCH}')
            pin = git(writer, 'rev-parse', 'HEAD').strip()
            key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
            pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
            public = key.public_key()
            public_path = writer / OWNER_PUBLIC_KEY
            public_path.parent.mkdir(parents=True)
            public_path.write_bytes(public.public_bytes(serialization.Encoding.PEM,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo))
            key_pin = sha256(public.public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
            original = dict(evidence_sha256=winner.ORIGINAL, cutoff_at=winner.OFFICIAL_CUTOFF)
            revision = dict(evidence_sha256='b' * 64, observed_at='2026-12-06T07:00:00+00:00')
            index = dict(originals={winner.RACE_ID: original}, results={winner.RACE_ID: [revision]})
            report = dict(state='SCORED', archive_commit=pin, editorial_claim_sha256=winner.CLAIM_SHA,
                          official_original_sha256=winner.ORIGINAL, result_revision_sha256='b' * 64,
                          result_source_sha256='e' * 64)
            with patch.object(module.score_privacy.codec.storage, 'PINNED_OWNER_SPKI_SHA256', key_pin):
                official_ciphertext = module.codec.seal_evidence(
                    dict(day_jst=winner.DAY, safe_report={'day_jst': winner.DAY, 'fixture': True}),
                    public_path.read_bytes(), winner.DAY, revision['observed_at'])
            with (patch.object(module.score_privacy.codec.storage, 'PINNED_OWNER_SPKI_SHA256', key_pin),
                  patch.object(module, '_registrations', return_value=((None, winner._legacy_registration(), 'f' * 64),)),
                  patch.object(module.records, 'RecordStore', return_value=SimpleNamespace(
                      index=index, read_cipher=Mock(return_value=official_ciphertext))),
                  patch.object(module, 'audit_registered_winner', return_value=(report, {'main_mark_hits': 1})) as adjudicate):
                sealed = module.reconcile_editorial_results(writer, pin, [winner.DAY], lambda: pem,
                                                            now=NOW, synthetic_local=True)
                self.assertEqual(sealed['counts']['retained'], 1)
                archived = sealed['archive_commit']
                self.assertEqual(len(git(writer, 'diff-tree', '--no-commit-id', '--name-only', '-r', archived).splitlines()), 2)
                git(root, 'clone', str(remote), str(reader))
                restored = module.reconcile_editorial_results(reader, pin, [winner.DAY], lambda: pem,
                                                              now=NOW, synthetic_local=True)
                self.assertEqual(restored['counts']['reused'], 1)
                self.assertEqual(restored['archive_commit'], archived)
                receipt, = (name for name in git(reader, 'ls-tree', '-r', '--name-only', archived).splitlines()
                            if name.endswith('.receipt.json'))
                saved = git(reader, 'show', f'{archived}:{receipt}')
                self.assertNotIn('main_mark_hits', saved)
                self.assertNotIn(winner.RACE_ID, saved)
                adjudicate.assert_called_once()

                revised = dict(evidence_sha256='c' * 64, observed_at='2026-12-06T07:30:00+00:00')
                index['results'][winner.RACE_ID].append(revised)
                revised_cipher = module.codec.seal_evidence(
                    dict(day_jst=winner.DAY, safe_report={'day_jst': winner.DAY, 'fixture': 'revised'}),
                    public_path.read_bytes(), winner.DAY, revised['observed_at'])
                registration = winner._legacy_registration()
                forged = dict(schema=module.SCHEMA, day_jst=winner.DAY, registration_sha256=module.digest(
                    dict(registration=registration, claim_cipher_sha256='f' * 64)),
                    original_sha256=winner.ORIGINAL, result_revision_sha256=revised['evidence_sha256'])
                forged['scope_sha256'] = module.digest(forged)
                forged.update(state='SCORED', result_source_sha256='e' * 64, official_index_commit=pin,
                              code_sha=pin)
                forged['evidence_sha256'] = module.digest(forged)
                forged_cipher = module.score_privacy.seal_score_metrics(writer, winner.DAY,
                    report_ref=forged['evidence_sha256'], scope=module.SCOPE, observed_at=NOW.isoformat(),
                    metrics={'main_mark_hits': 0})
                forged['metrics_cipher_sha256'] = sha256(forged_cipher).hexdigest()
                old_key = module._result_authentication_key(official_ciphertext, pem)
                self.assertNotEqual(old_key, module._result_authentication_key(revised_cipher, pem))
                forged['receipt_authentication_tag'] = module._receipt_authentication_tag(old_key, forged)
                paths = module._paths(winner.DAY, forged['scope_sha256'])
                status, written = module.archive._push_archive_files(writer, archived, dict(zip(
                    paths, (json.dumps(forged).encode(), forged_cipher), strict=True)), 'Synthetic forged receipt')
                self.assertEqual(status, 0)
                with patch.object(module.records, 'RecordStore', return_value=SimpleNamespace(
                        index=index, read_cipher=Mock(return_value=revised_cipher))):
                    with self.assertRaisesRegex(ValueError, 'GORICAL_EDITORIAL_ARCHIVE_RECEIPT_AUTHENTICATION'):
                        module.reconcile_editorial_results(reader, written, [winner.DAY], lambda: pem,
                                                          now=NOW, synthetic_local=True)
                adjudicate.assert_called_once()
