from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai.gorical import joint_finish_prospective_score as scoring
from race_ai.gorical import joint_finish_score_receipts as receipts
from race_ai.gorical.score_privacy import JOINT_FINISH_PROSPECTIVE_METRICS_SCOPE, seal_score_metrics
from race_ai.keirin_github_evidence_client import API, GitHubEvidenceClient, GitHubEvidenceError
from race_ai.keirin_official_run_history import storage
from research.chatgpt_dt_r1.policy import digest
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY


DAY = '2026-12-06'
HEAD, PIN, TIP = 'a' * 40, 'b' * 40, 'c' * 40
ATTESTATION, RESULT_SET = 'd' * 64, 'e' * 64
RUN, ARTIFACT = 350, 351
ATTEMPT = f'/actions/runs/{RUN}/attempts/2'
ARTIFACT_PATH = f'/actions/artifacts/{ARTIFACT}'
NAME = 'gorical-joint-finish-result-' + RESULT_SET
LIST = '/actions/artifacts?per_page=100&name=' + NAME
REPO = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
SOURCE_STEP = 'Score exact GORICAL originals against the retained official result revision'
SCORE_STEP = 'Score the registered joint finish intervals'
UPLOAD_STEP = 'Upload encrypted joint finish interval evidence'


def completed(name, start, end, **fields):
    return dict(name=name, status='completed', conclusion='success',
                started_at=f'{DAY}T11:{start}Z', completed_at=f'{DAY}T11:{end}Z', **fields)


class RetainedJointFinishScoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.repo = Path(directory.name)
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.owner = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption())
        public = cls.repo / OWNER_PUBLIC_KEY
        public.parent.mkdir(parents=True)
        public.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                         serialization.PublicFormat.SubjectPublicKeyInfo))
        spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        key_pin = patch.object(storage, 'PINNED_OWNER_SPKI_SHA256', sha256(spki).hexdigest())
        key_pin.start()
        cls.addClassCleanup(key_pin.stop)

    def setUp(self):
        self.public = dict(schema=scoring.SCHEMA, scope=scoring.SCOPE, state='SCORED_RESEARCH_ONLY',
                           day_jst=DAY, official_index_commit=PIN, observed_archive_commit=TIP,
                           attestation_sha256=ATTESTATION, selected_races=4, paired_races=4, held_races=0,
                           operational_model_changed=False)
        self.run = dict(id=RUN, run_attempt=2, head_sha=HEAD, head_branch='main', repository=REPO.copy(),
                        head_repository=REPO.copy(), path='.github/workflows/keirin-gorical-score.yml',
                        event='repository_dispatch', url=f'{API}/actions/runs/{RUN}',
                        status='completed', conclusion='failure')
        job = dict(run_id=RUN, run_attempt=2, head_sha=HEAD, head_branch='main', run_url=self.run['url'])
        self.source = completed('official-score', '39:50', '40:13', id=1, **job,
                                steps=[completed(SOURCE_STEP, '40:00', '40:12')])
        self.score = completed('joint-finish-interval-score', '40:20', '41:40', id=2, **job,
                               steps=[completed(SCORE_STEP, '41:18', '41:24'),
                                      completed(UPLOAD_STEP, '41:25', '41:35')])
        self.artifact = dict(id=ARTIFACT, name=NAME, expired=False, url=API + ARTIFACT_PATH,
                             archive_download_url=API + ARTIFACT_PATH + '/zip', created_at=f'{DAY}T11:41:30Z',
                             expires_at='2026-12-24T11:41:30Z',
                             workflow_run=dict(id=RUN, head_branch='main', head_sha=HEAD,
                                               repository_id=REPO['id'], head_repository_id=REPO['id']))
        self.inventories = {
            LIST: dict(total_count=1, artifacts=[self.artifact]),
            ATTEMPT: self.run,
            ATTEMPT + '/jobs?per_page=100': dict(total_count=2, jobs=[self.source, self.score]),
        }
        self.client = Mock()
        self.client.json.side_effect = self.inventories.__getitem__

    def retain(self, *, score_fields=None, outer_fields=None, sealed_scope=JOINT_FINISH_PROSPECTIVE_METRICS_SCOPE,
               observed_at=None, extra_member=False, sealed_result_set=RESULT_SET):
        public = self.public | (score_fields or {})
        evidence = digest(public)
        sealed = seal_score_metrics(
            self.repo, DAY, report_ref=evidence, scope=sealed_scope, observed_at=observed_at or f'{DAY}T11:41:22+00:00',
            metrics=dict(report=dict(public, evidence_sha256=evidence), automatic_result_set_sha256=sealed_result_set))
        receipt = dict(public, evidence_sha256=evidence, metrics_cipher_sha256=sha256(sealed).hexdigest(),
                       result_set_sha256=RESULT_SET, code_sha=HEAD, run_id=str(RUN), run_attempt='2') | (outer_fields or {})
        with BytesIO() as buffer:
            with ZipFile(buffer, 'w') as archive:
                archive.writestr('score.json', json.dumps(receipt))
                archive.writestr('joint-finish-interval-score.sealed.json', sealed)
                if extra_member:
                    archive.writestr('private.json', '{}')
            wire = buffer.getvalue()
        self.artifact.update(size_in_bytes=len(wire), digest='sha256:' + sha256(wire).hexdigest())
        self.client._read.return_value = wire
        return evidence

    def find(self, **overrides):
        args = dict(day=DAY, result_set_sha256=RESULT_SET, attestation_sha256=ATTESTATION, required_count=4,
                    owner_private_pem=self.owner)
        return receipts.find_retained_joint_finish_score(self.client, **(args | overrides))

    def test_reuses_the_exact_complete_receipt_despite_unrelated_workflow_failure(self):
        evidence = self.retain()
        self.assertEqual(self.find(), dict(artifact_id=ARTIFACT, run_id=RUN, archive_commit=PIN,
                                          proof_sha256=evidence, artifact_zip_sha256=self.artifact['digest'][7:]))
        self.client._read.assert_called_once_with(ARTIFACT_PATH + '/zip', archive=True)

    def test_rejects_changed_study_incomplete_and_noninteger_coverage(self):
        for changes in ({'attestation_sha256': 'f' * 64}, {'paired_races': 3, 'held_races': 1},
                        {'selected_races': 3, 'paired_races': 3}, {'held_races': False},
                        {'operational_model_changed': True}, {'state': 'HELD_NO_OFFICIAL_INTERVALS'},
                        {'private_result': 123}):
            with self.subTest(changes=changes):
                self.retain(score_fields=changes)
                self.assertIsNone(self.find())
        self.client.reset_mock()
        self.assertIsNone(self.find(required_count=3))
        self.client.json.assert_not_called()

    def test_rejects_unbound_outer_fields_wrong_owner_scope_and_extra_zip_member(self):
        checks = (
            dict(outer_fields={'metrics_cipher_sha256': 'f' * 64}),
            dict(outer_fields={'evidence_sha256': 'f' * 64}),
            dict(outer_fields={'result_set_sha256': 'f' * 64}),
            dict(outer_fields={'run_attempt': '1'}),
            dict(sealed_scope='GORICAL_JOINT_FINISH_TIME_RESEARCH_METRICS'),
            dict(sealed_result_set='f' * 64),
            dict(extra_member=True),
        )
        for args in checks:
            with self.subTest(args=args):
                self.retain(**args)
                self.assertIsNone(self.find())

    def test_requires_protected_job_and_upload_chronology(self):
        self.retain()
        for row, key, invalid in (
            (self.artifact['workflow_run'], 'head_branch', 'feature'),
            (self.run, 'event', 'workflow_dispatch'),
            (self.run, 'path', '.github/workflows/keirin-gorical-research.yml'),
            (self.source, 'completed_at', f'{DAY}T11:40:50Z'),
            (self.score, 'conclusion', 'cancelled'),
            (self.score, 'run_attempt', 1),
            (self.score['steps'][1], 'started_at', f'{DAY}T11:41:32Z'),
        ):
            with self.subTest(key=key, invalid=invalid):
                original = row[key]
                row[key] = invalid
                self.assertIsNone(self.find())
                row[key] = original
        self.retain(observed_at=f'{DAY}T11:41:24.999999+00:00')
        self.assertIsNotNone(self.find())
        self.retain(observed_at=f'{DAY}T11:41:25+00:00')
        self.assertIsNone(self.find())

    def test_new_transport_allowlist_accepts_only_canonical_exact_scope(self):
        transport = GitHubEvidenceClient()
        transport._cache[LIST] = b'{"artifacts":[],"total_count":0}'
        self.assertEqual(transport.json(LIST)['artifacts'], [])
        with self.assertRaisesRegex(GitHubEvidenceError, 'PATH_NOT_ALLOWED'):
            transport.json(LIST + 'a')
