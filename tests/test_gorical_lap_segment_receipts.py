from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import unittest
from unittest.mock import Mock
from zipfile import ZipFile

from race_ai.gorical import lap_segment_receipts as receipts
from race_ai.gorical.score_privacy import LAP_SEGMENT_METRICS_SCOPE, seal_score_metrics
from race_ai.keirin_github_evidence_client import API
from research.chatgpt_dt_r1.policy import digest


REPO = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
DAY, CODE, RUN = '2026-12-03', 'c' * 40, 343
ATTEMPT = f'/actions/runs/{RUN}/attempts/1'
ARTIFACT = '/actions/artifacts/124'
SOURCE_STEP = 'Score exact GORICAL originals against the retained official result revision'
AUDIT_STEP = 'Compare the verified lap study with the fixed official snapshot'
UPLOAD_STEP = 'Upload encrypted lap audit evidence'


def completed(name, start, end, **fields):
    prefix = DAY + 'T11:'
    return dict(name=name, status='completed', conclusion='success', started_at=prefix + start + 'Z',
                completed_at=prefix + end + 'Z', **fields)


class LapSegmentReceiptTests(unittest.TestCase):
    def setUp(self):
        self.report = dict(schema=receipts.PUBLIC_SCHEMA, day=DAY, as_of=DAY + 'T11:40:12+00:00',
                           state='SCORED_OFFICIAL_LATE_SEGMENT', archive_commit='1' * 40,
                           binding_sha256='2' * 64, study_evidence_sha256='3' * 64, result_set_sha256='4' * 64,
                           registered_races=2, races_with_official_late=2)
        self.report['lap_scope_sha256'] = receipts.lap_scope(self.report, CODE)
        self.name = receipts.PREFIX + self.report['lap_scope_sha256']
        self.run = dict(id=RUN, run_attempt=1, head_sha=CODE, head_branch='main', path=receipts.WORKFLOW,
                        event='repository_dispatch', repository=REPO, head_repository=REPO,
                        url=f'{API}/actions/runs/{RUN}', referenced_workflows=[
                            dict(path=f'haji84/RACE-AI/{receipts.CALLABLE}@{CODE}', sha=CODE, ref='refs/heads/main')])
        run_fields = dict(run_id=RUN, run_attempt=1, head_sha=CODE, run_url=self.run['url'])
        self.official = completed('official-score', '39:50', '40:13', id=1, **run_fields,
                                  steps=[completed(SOURCE_STEP, '40:00', '40:12')])
        self.audit = completed('lap-segment-audit / audit', '40:20', '41:40', id=2, **run_fields, steps=[
            completed(AUDIT_STEP, '41:18', '41:24'), completed(UPLOAD_STEP, '41:25', '41:35')])
        self.artifact = dict(id=124, name=self.name, expired=False, url=API + ARTIFACT,
                             archive_download_url=API + ARTIFACT + '/zip', created_at=DAY + 'T11:41:30Z',
                             expires_at='2026-12-24T11:41:30Z', workflow_run=dict(
                                 id=RUN, head_branch='main', head_sha=CODE, repository_id=REPO['id'],
                                 head_repository_id=REPO['id']))
        self.client = Mock()
        self.client.json.side_effect = {
            '/actions/artifacts?per_page=100&name=' + self.name: dict(total_count=1, artifacts=[self.artifact]),
            ATTEMPT: self.run, ATTEMPT + '/jobs?per_page=100': dict(total_count=2, jobs=[self.official, self.audit]),
        }.__getitem__

    def retain(self, **changes):
        ref = digest(self.report)
        sealed = seal_score_metrics(Path(__file__).resolve().parents[1], DAY, report_ref=ref,
                                    scope=LAP_SEGMENT_METRICS_SCOPE, observed_at=DAY + 'T11:41:22+00:00',
                                    metrics={'official_late': {'fixture': 0.25}})
        receipt = dict(self.report, run_id=str(RUN), run_attempt='1', code_sha=CODE,
                       evidence_sha256=ref, metrics_cipher_sha256=sha256(sealed).hexdigest()) | changes
        with BytesIO() as buffer:
            with ZipFile(buffer, 'w') as packet:
                packet.writestr(receipts.RECEIPT, json.dumps(receipt))
                packet.writestr(receipts.METRICS, sealed)
            wire = buffer.getvalue()
        self.artifact.update(size_in_bytes=len(wire), digest='sha256:' + sha256(wire).hexdigest())
        self.client._read.return_value = wire
        return ref

    def test_reuses_only_the_protected_artifact_with_the_same_study_and_result_revisions(self):
        ref = self.retain()
        later = dict(self.report, archive_commit='5' * 40, as_of=DAY + 'T11:42:00+00:00', binding_sha256='6' * 64)
        self.assertEqual(receipts.find_retained_lap_score(self.client, later, CODE),
                         dict(artifact_id=124, run_id=RUN, proof_sha256=ref, archive_commit='1' * 40,
                              artifact_zip_sha256=self.artifact['digest'][7:]))
        self.client.json.assert_any_call(ATTEMPT + '/jobs?per_page=100')
        self.assertNotEqual(receipts.lap_scope(dict(later, result_set_sha256='8' * 64), CODE),
                            self.report['lap_scope_sha256'])

    def test_video_review_changes_the_immutable_reuse_identity(self):
        baseline = digest(dict(code_sha=CODE, day=DAY, study='3' * 64, official_results='4' * 64))
        self.assertEqual(receipts.lap_scope(self.report, CODE), baseline)
        first = receipts.lap_scope(dict(self.report, video_review_set_sha256='6' * 64), CODE)
        self.assertNotEqual(first, baseline)
        self.assertNotEqual(first, receipts.lap_scope(dict(self.report, video_review_set_sha256='7' * 64), CODE))

    def test_matrix_receipt_only_reuses_the_job_for_the_bound_day(self):
        self.retain()
        self.audit['name'] = 'lap-segment-audit [2026-12-02] / audit'
        self.assertIsNone(receipts.find_retained_lap_score(self.client, self.report, CODE))
        fetch = self.client.json.side_effect.__self__
        other_day = dict(self.audit, id=3)
        self.audit['name'] = f'lap-segment-audit [{DAY}] / audit'
        fetch[ATTEMPT + '/jobs?per_page=100'] = dict(total_count=3, jobs=[self.official, self.audit, other_day])
        self.assertIsNotNone(receipts.find_retained_lap_score(self.client, self.report, CODE))
        other_day['name'] = self.audit['name']
        self.assertIsNone(receipts.find_retained_lap_score(self.client, self.report, CODE))

    def test_unverified_duplicate_does_not_block_a_new_audit(self):
        for changes in (dict(metrics_cipher_sha256='0' * 64), dict(as_of=DAY + 'T11:42:00+00:00'),
                        dict(official_rider_timings=[1.25]), dict(result_set_sha256='8' * 64)):
            with self.subTest(changes=changes):
                self.retain(**changes)
                self.assertIsNone(receipts.find_retained_lap_score(self.client, self.report, CODE))
        self.retain()
        self.run['referenced_workflows'][0]['sha'] = 'f' * 40
        self.assertIsNone(receipts.find_retained_lap_score(self.client, self.report, CODE))
        self.run['referenced_workflows'][0]['sha'] = CODE
        self.audit['conclusion'] = 'failure'
        self.assertIsNone(receipts.find_retained_lap_score(self.client, self.report, CODE))

    def test_video_score_can_be_reused_when_official_late_timing_is_held(self):
        self.report.update(state='HOLD_OFFICIAL_TIMING_COVERAGE', video_review_set_sha256='6' * 64,
                           segments={'early': {'state': 'HOLD_NO_INDEPENDENT_MEASUREMENT'},
                                     'final': {'state': 'SCORED_INDEPENDENT_VIDEO_SEGMENT'}})
        self.report['lap_scope_sha256'] = receipts.lap_scope(self.report, CODE)
        previous = self.name
        self.name = receipts.PREFIX + self.report['lap_scope_sha256']
        self.artifact['name'] = self.name
        fetch = self.client.json.side_effect.__self__
        fetch['/actions/artifacts?per_page=100&name=' + self.name] = fetch.pop(
            '/actions/artifacts?per_page=100&name=' + previous)
        expected = self.retain()
        retained = receipts.find_retained_lap_score(self.client, self.report, CODE)
        self.assertIsNotNone(retained)
        self.assertEqual(retained['proof_sha256'], expected)

    def test_incomplete_timing_can_retry_without_fetching_a_duplicate_proof(self):
        held = dict(self.report, state='HOLD_OFFICIAL_TIMING_COVERAGE')
        self.assertIsNone(receipts.find_retained_lap_score(self.client, held, CODE))
        self.client.json.assert_not_called()
