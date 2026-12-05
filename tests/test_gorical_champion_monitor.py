from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_official_run_history as codec
from race_ai.gorical import champion_monitor as monitor, shadow_archive
from race_ai.gorical.model import MODEL_VERSION
from race_ai.gorical.score_privacy import DAY_METRICS_SCOPE, _binding
from race_ai.gorical.settlement import SCHEMA, SCOPE
from race_ai.gorical.ticket_selection import POLICY
from research.chatgpt_dt_r1.policy import digest

DAY = '2026-12-05'
INDEX, CODE, PIN = 'a' * 40, 'b' * 40, 'c' * 40


def reports(scored=2, verified=3):
    report = dict(schema=SCHEMA, scope=SCOPE, day_jst=DAY,
                  counts=dict(scored=scored, verified_originals=verified), scores_by_model={})
    if scored:
        report['scores_by_model'][MODEL_VERSION] = dict(trifecta=dict(races=scored))
        report['pre_cutoff_ticket_selection'] = {POLICY: {MODEL_VERSION: dict(
            races=1, hit1=1, hit_selected=1, mean_tickets=1.25, brier_main=0.123)}}
    public = shadow_archive.public_score_report(DAY, report, dict(input_binding_sha256='e' * 64))
    return report, public


class ChampionMonitorTests(unittest.TestCase):
    def monitor(self, private, public):
        return monitor.champion_daily_monitor(private, public, official_index_commit=INDEX,
                                              scoring_code_commit=CODE)

    def test_safe_deterministic_receipt_moves_only_with_different_revision(self):
        private, public = reports()
        result = self.monitor(private, public)
        self.assertEqual(result, self.monitor(deepcopy(private), deepcopy(public)))
        self.assertEqual(result['state'], 'OBSERVED_CHAMPION_RESULTS')
        self.assertEqual(result['counts'], dict(champion_scored=1, scored=2, verified_originals=3))
        self.assertEqual(result['model_version'], MODEL_VERSION)
        self.assertEqual(result['ticket_policy'], POLICY)
        self.assertEqual(result['daily_evaluation_sha256'], public['evaluation_sha256'])
        evidence = result.pop('evidence_sha256')
        self.assertEqual(evidence, digest(result))
        self.assertFalse({'hit1', 'hit_selected', 'brier_main', 'mean_tickets'} & set(json.dumps(result).split('"')))
        changed = shadow_archive.public_score_report(DAY, private, dict(input_binding_sha256='f' * 64))
        self.assertNotEqual(evidence, self.monitor(private, changed)['evidence_sha256'])

    def test_missing_result_and_variant_only_have_distinct_holds(self):
        self.assertEqual(self.monitor(*reports(scored=0))['state'], 'HELD_NO_OFFICIAL_SCORES')
        for variant in ({'old-policy': {MODEL_VERSION: {'races': 2}}},
                        {POLICY: {MODEL_VERSION + '-adaptive-p1-v1': {'races': 2}}}):
            private, public = reports()
            private['pre_cutoff_ticket_selection'] = variant
            result = self.monitor(private, public)
            self.assertEqual(result['state'], 'HELD_NO_CHAMPION_SELECTION_SCORES')
            self.assertEqual(result['counts']['champion_scored'], 0)

    def test_rejects_cross_scope_counter_and_wrong_model_binding(self):
        for change in ('scope', 'legacy', 'wrong_count', 'bad_champion_count', 'wrong_model', 'report_hash'):
            with self.subTest(change=change):
                private, public = reports()
                if change == 'scope':
                    private['scope'] = 'research'
                if change == 'legacy':
                    public['schema'] = SCHEMA
                if change == 'wrong_count':
                    private['counts']['scored'] = True
                if change == 'bad_champion_count':
                    private['pre_cutoff_ticket_selection'][POLICY][MODEL_VERSION]['races'] = 3
                if change == 'wrong_model':
                    private['scores_by_model'] = {MODEL_VERSION + '-test': {'trifecta': {'races': 1}}}
                if change == 'report_hash':
                    public['evaluation_sha256'] = 'f' * 64
                with self.assertRaises(ValueError):
                    self.monitor(private, public)


class ChampionArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.private_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption())
        public = key.public_key()
        cls.public_pem = public.public_bytes(serialization.Encoding.PEM,
                                             serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.key_pin = sha256(public.public_bytes(serialization.Encoding.DER,
                                                serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()

    def setUp(self):
        self.enterContext(patch.object(codec.storage, 'PINNED_OWNER_SPKI_SHA256', self.key_pin))

    def read(self, *, inner_index=INDEX, receipt_code=CODE, ancestry=0, tamper_cipher=False):
        report, public = reports()
        revision = public['evaluation_sha256']
        path, receipt_path = shadow_archive._score_paths(DAY, revision)
        body = shadow_archive._public_score_bytes(public, DAY)
        cipher = codec.seal_evidence(
            dict(day_jst=DAY, safe_report=_binding(DAY, revision, DAY_METRICS_SCOPE),
                 metrics=dict(report=report, official_index_commit=inner_index, scoring_code_commit=CODE)),
            self.public_pem, DAY, '2026-12-05T15:00:00+09:00')
        receipt = dict(schema='GORICAL_SCORE_PROVENANCE_V2', evaluation_sha256=revision,
                       report_sha256=sha256(body).hexdigest(), metrics_cipher_sha256=sha256(cipher).hexdigest(),
                       official_index_commit=INDEX, scoring_code_commit=receipt_code)
        blobs = {path: body, receipt_path: json.dumps(receipt).encode(),
                 shadow_archive._metrics_path(path): cipher + (b' ' if tamper_cipher else b'')}
        with (patch.object(monitor.official, '_check_archive_commit') as canonical,
              patch.object(monitor.archive, '_cmd', return_value=(ancestry, '')) as git,
              patch.object(monitor.archive, 'read_blob_bytes',
                           side_effect=lambda _repo, _pin, path, **_: blobs[path]) as read):
            result, restored = monitor.read_champion_monitor(Path('.'), PIN, DAY, revision, self.private_pem)
        self.assertEqual(restored, cipher)
        canonical.assert_called_once_with(Path('.'), PIN)
        git.assert_called_once_with(Path('.'), '--no-replace-objects', 'merge-base', '--is-ancestor',
                                    INDEX, PIN, okay=True)
        self.assertEqual(read.call_count, 3)
        return result

    def test_reads_exact_attached_cipher_and_validated_daily_counts(self):
        result = self.read()
        self.assertEqual(result['counts']['champion_scored'], 1)
        self.assertEqual(result['official_index_commit'], INDEX)
        self.assertEqual(result['scoring_code_commit'], CODE)

    def test_rejects_wrong_inner_pin_code_ancestry_and_tampered_cipher(self):
        for options, reason in (
                (dict(inner_index='d' * 40), 'GORICAL_CHAMPION_MONITOR_PRIVATE_BINDING'),
                (dict(receipt_code='d' * 40), 'GORICAL_CHAMPION_MONITOR_PRIVATE_BINDING'),
                (dict(ancestry=1), 'GORICAL_CHAMPION_MONITOR_INDEX_ANCESTRY'),
                (dict(tamper_cipher=True), 'GORICAL_SCORE_METRICS_CIPHER_MISMATCH')):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, reason):
                self.read(**options)
