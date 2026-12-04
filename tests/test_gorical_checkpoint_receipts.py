from base64 import b64encode
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from unittest import TestCase
from unittest.mock import Mock
from zipfile import ZipFile

from race_ai import keirin_official_run_history as codec
from race_ai.gorical import checkpoint_receipts as receipts
from race_ai.gorical.score_privacy import CHECKPOINT_METRICS_SCOPE
from race_ai.keirin_github_evidence_client import API, GitHubEvidenceClient, GitHubEvidenceError
from research.chatgpt_dt_r1.policy import digest


DAY = '2026-12-03'
AS_OF = '2026-12-03T04:31:00+00:00'
SCOPE, RESULT_SET, HEAD = 'a' * 64, 'b' * 64, 'c' * 40
RUN, ARTIFACT = '47', 100
NAME = 'gorical-checkpoint-metrics-' + SCOPE
INVENTORY = '/actions/artifacts?per_page=100&name=' + NAME
ATTEMPT = f'/actions/runs/{RUN}/attempts/1'
ZIP = f'/actions/artifacts/{ARTIFACT}/zip'
REPO = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
PHASES = ('INITIAL', 'BELL', 'FINAL_HOME', 'FINAL_BACK', 'FOURTH_CORNER', 'GOAL')


class RetainedCheckpointTests(TestCase):
    def setUp(self):
        self.client = Mock()
        self.run = dict(id=int(RUN), run_attempt=1, status='in_progress', head_sha=HEAD, head_branch='main',
                        repository=REPO, head_repository=REPO, event='workflow_run', url=f'{API}/actions/runs/{RUN}',
                        path='.github/workflows/keirin-gorical-score.yml')
        self.step = dict(name='Run actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9', status='completed',
                         conclusion='success', started_at='2026-12-03T04:40:19Z', completed_at='2026-12-03T04:40:24Z')
        self.compute = dict(name='Audit the registered checkpoint forecasts at the authenticated result pin',
                            status='completed', conclusion='success', started_at='2026-12-03T04:40:05Z',
                            completed_at='2026-12-03T04:40:18Z')
        self.score = dict(name='Score exact GORICAL originals against the retained official result revision',
                          status='completed', conclusion='success', started_at='2026-12-03T04:29:58Z',
                          completed_at='2026-12-03T04:30:35Z')
        self.job = dict(name='checkpoint-audit', id=91, run_id=int(RUN), run_attempt=1, head_sha=HEAD,
                        run_url=self.run['url'], status='completed', conclusion='success',
                        started_at='2026-12-03T04:39:00Z', completed_at='2026-12-03T04:40:28Z',
                        steps=[self.compute, self.step])
        self.official = dict(self.job, name='official-score', id=92, steps=[self.score],
                             started_at='2026-12-03T04:29:54Z', completed_at='2026-12-03T04:30:36Z')
        self.report = dict(
            schema='GORICAL_PROSPECTIVE_CHECKPOINT_AUDIT_PUBLIC_V2', day=DAY,
            scope='INDEPENDENT_PRE_CUTOFF_CHECKPOINT_FORECASTS',
            archive_commit='1' * 40, registration_archive='2' * 40, as_of='2026-12-03T04:30:00+00:00',
            registration_sha256='3' * 64, forecast_and_result_binding_sha256='4' * 64, annotation_set_sha256='5' * 64,
            checkpoint_scope_sha256=SCOPE, result_set_sha256=RESULT_SET, archive_origin_holds={},
            holds={'normal_official_result_unavailable': 1}, coverage=dict(
                annotations_bound=0, annotations_held=0, missing_verified_forecasts=0, official_result_window_closed=True,
                official_results_authenticated=4, races_with_official_result_versions=5, registered=5, verified_forecasts=5),
            phases={
                phase: dict(missing_reference=0, sources={'official_result': dict(references=4, scored=4)},
                            unassessed_without_authenticated_pair=1) if phase in ('FINAL_BACK', 'GOAL')
                else dict(missing_reference=4, sources={}, unassessed_without_authenticated_pair=1)
                for phase in PHASES
            },
            half_lap=dict(state='OFFICIAL_HALF_LAP_TIMES_MATCHED', measurement_source='KEIRIN_JP_OFFICIAL_AGARI',
                          interval='INDIVIDUAL_FINAL_BACK_CROSSING_TO_FINISH_CROSSING',
                          coverage=dict(matched_rider_starts=35, races_with_timing=4)),
        )
        self.artifact = dict(
            id=ARTIFACT, name=NAME, expired=False, created_at='2026-12-03T04:40:23Z',
            expires_at='2026-12-24T04:40:23Z', workflow_run=dict(id=int(RUN), repository_id=REPO['id'],
                          head_repository_id=REPO['id'], head_sha=HEAD, head_branch='main'),
            url=f'{API}/actions/artifacts/{ARTIFACT}', archive_download_url=API + ZIP,
        )
        self.client.json.side_effect = self.metadata

    def metadata(self, path):
        return {INVENTORY: dict(total_count=1, artifacts=[self.artifact]), ATTEMPT: self.run,
                ATTEMPT + '/jobs?per_page=100': dict(total_count=2, jobs=[self.official, self.job])}[path]

    def zip(self, *, valid_binding=True, tamper=False, contents=None):
        ref = digest(self.report)
        safe = dict(day_jst=DAY, scope=CHECKPOINT_METRICS_SCOPE, public_evidence_sha256=ref if valid_binding else '0' * 64)
        cipher = b'c' * 32
        envelope = dict(
            schema=codec.SCHEMA, day_jst=DAY, observed_at=self.report['as_of'],
            owner_RSA_SPKI_sha256=codec.storage.PINNED_OWNER_SPKI_SHA256, evidence_plaintext_sha256='a' * 64,
            report_sha256=sha256(codec._report_bytes(safe, DAY)).hexdigest(), aesgcm_nonce_b64=b64encode(b'n' * 12).decode(),
            rsa_oaep_sha256_wrapped_key_b64=b64encode(b'w' * 384).decode(), ciphertext_b64=b64encode(cipher).decode(),
            ciphertext_sha256=sha256(cipher).hexdigest(),
        )
        sealed = codec._canonical(envelope)
        receipt = dict(self.report, metrics_cipher_sha256=sha256(sealed).hexdigest(), evidence_sha256=ref,
                       code_sha=HEAD, run_id=RUN, run_attempt='1')
        with BytesIO() as raw:
            with ZipFile(raw, 'w') as packet:
                packet.writestr('checkpoint-receipt.json', json.dumps(receipt))
                packet.writestr('gorical-checkpoint.metrics.sealed.json', sealed)
                if contents is not None:
                    packet.writestr(contents, b'not allowed')
            data = raw.getvalue()
        self.artifact.update(size_in_bytes=len(data), digest='sha256:' + sha256(data).hexdigest())
        self.client._read.return_value = data + (b'tamper' if tamper else b'')
        return receipt

    def find(self, **changes):
        return receipts.find_retained_checkpoint(self.client, SCOPE,
            **(dict(day=DAY, code_sha=HEAD, as_of=AS_OF, result_set_sha256=RESULT_SET) | changes))

    def test_realistic_complete_proof_is_reused_with_exact_parent_attempt(self):
        receipt = self.zip()
        self.assertEqual(self.find(), dict(artifact_id=ARTIFACT, artifact_zip_sha256=self.artifact['digest'][7:],
                                          receipt=receipt))
        self.client.json.assert_any_call(ATTEMPT)
        self.client.json.assert_any_call(ATTEMPT + '/jobs?per_page=100')

    def test_unscored_initial_lap_references_need_the_matching_hold_count(self):
        self.report['coverage']['annotations_bound'] = 2
        self.report['holds']['initial_lap_crossing_forecast_unavailable'] = 2
        self.report['phases']['INITIAL'].update(
            missing_reference=3, sources={'reviewed_video': dict(references=1, scored=0),
                                          'editorial_explicit': dict(references=1, scored=0)})
        valid = deepcopy(self.report)
        receipt = self.zip()
        found = self.find()
        self.assertIsNotNone(found)
        self.assertEqual(found['receipt'], receipt)

        for inconsistent in ('wrong_count', 'false_score', 'unsupported_bell_hold'):
            with self.subTest(inconsistent=inconsistent):
                self.report = deepcopy(valid)
                if inconsistent == 'wrong_count':
                    self.report['holds']['initial_lap_crossing_forecast_unavailable'] = 1
                elif inconsistent == 'false_score':
                    self.report['phases']['INITIAL']['sources']['reviewed_video']['scored'] = 1
                else:
                    self.report['phases']['BELL'] = self.report['phases']['INITIAL']
                    self.report['phases']['INITIAL'] = valid['phases']['BELL']
                self.zip()
                self.assertIsNone(self.find())

    def test_wrong_result_clock_and_close_or_transient_proofs_are_misses(self):
        old = deepcopy(self.report)
        for report in (
            dict(old, result_set_sha256='6' * 64),
            dict(old, checkpoint_scope_sha256='6' * 64),
            dict(old, scores={'goal': {'log_loss': .75}}),
            dict(old, as_of='2026-12-03T04:32:00+00:00'),
            dict(old, archive_origin_holds={'ValueError': 1}),
            dict(old, holds={'normal_official_result_unavailable': 1, 'official_timing_result_held': 1}),
            dict(old, coverage=dict(old['coverage'], official_results_authenticated=3)),
        ):
            self.report = report
            self.zip()
            self.assertIsNone(self.find())

    def test_bad_zip_binding_or_native_job_never_prevents_recomputation(self):
        for kwargs in (dict(valid_binding=False), dict(tamper=True), dict(contents='extra.txt')):
            self.zip(**kwargs)
            self.assertIsNone(self.find())
        self.zip()
        self.step['conclusion'] = 'skipped'
        self.assertIsNone(self.find())
        self.step['conclusion'] = 'success'
        self.run['run_attempt'] = 2
        self.assertIsNone(self.find())
        self.run['run_attempt'] = 1
        self.job['completed_at'] = '2026-12-03T04:40:22Z'
        self.assertIsNone(self.find())
        self.artifact['expired'] = True
        self.assertIsNone(self.find())

    def test_upload_without_prior_official_score_and_successful_own_compute_is_a_miss(self):
        self.zip()
        self.compute['conclusion'] = 'skipped'
        self.assertIsNone(self.find())
        self.compute['conclusion'] = 'success'
        self.score['conclusion'] = 'failure'
        self.assertIsNone(self.find())
        self.score['conclusion'] = 'success'
        self.official['completed_at'] = '2026-12-03T04:39:01Z'
        self.assertIsNone(self.find())

    def test_github_denial_or_truncated_inventory_is_a_miss(self):
        self.client.json.side_effect = GitHubEvidenceError('GITHUB_EVIDENCE_HTTP_403')
        self.assertIsNone(self.find())
        self.client.json.side_effect = None
        self.client.json.return_value = dict(total_count=101, artifacts=[])
        self.assertIsNone(self.find())
        self.assertIsNone(self.find(code_sha='fake'))

    def test_transport_allowlist_admits_only_the_exact_checkpoint_scope_lookup(self):
        client = GitHubEvidenceClient(token='', open_request=Mock(side_effect=GitHubEvidenceError('EXPECTED_GET')))
        with self.assertRaisesRegex(GitHubEvidenceError, 'EXPECTED_GET'):
            client.json(INVENTORY)
        for invalid in (INVENTORY + '&page=2', INVENTORY.replace(SCOPE, 'A' * 64), INVENTORY[:-1]):
            with self.assertRaisesRegex(GitHubEvidenceError, 'PATH_NOT_ALLOWED'):
                client.json(invalid)
