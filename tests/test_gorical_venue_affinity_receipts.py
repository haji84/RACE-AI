from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from race_ai.gorical import venue_affinity_receipts as receipts
from race_ai.keirin_github_evidence_client import API, GitHubEvidenceClient
from research.chatgpt_dt_r1.policy import digest


RUN, JOB, ARTIFACT = 101, 201, 301
DAY = '2026-12-02'
TIMING_DAY = '2026-12-06'


def successful(name, start, end, **details):
    return dict(name=name, status='completed', conclusion='success',
                started_at=f'{TIMING_DAY}T19:{start}Z', completed_at=f'{TIMING_DAY}T19:{end}Z', **details)


class RetainedVenueReceiptTests(TestCase):
    def setUp(self):
        self.report = dict(day=DAY, retained_shard={'index': 0}, counts={'scored': 20})
        self.sealed = json.dumps({'observed_at': f'{TIMING_DAY}T19:51:45.321+00:00'}).encode()
        public = dict(self.report, evidence_sha256=digest(self.report), metrics_cipher_sha256=sha256(self.sealed).hexdigest())
        with BytesIO() as output:
            with ZipFile(output, 'w') as archive:
                archive.writestr('gorical-venue-affinity.json', json.dumps(public))
                archive.writestr('gorical-venue-affinity.sealed.json', self.sealed)
            self.wire = output.getvalue()
        self.run_path = f'/actions/runs/{RUN}'
        artifact_path = f'/actions/artifacts/{ARTIFACT}'
        head_sha = receipts.PRODUCER_HEAD
        repo = dict(id=1416489937, full_name='haji84/RACE-AI')
        self.run = dict(id=RUN, path='.github/workflows/keirin-gorical-round-form.yml', event='workflow_dispatch',
                        run_attempt=1, head_branch='main', head_sha=head_sha, status='completed', conclusion='success',
                        url=API + self.run_path, created_at=f'{TIMING_DAY}T19:46:41Z', repository=repo, head_repository=repo)
        self.job = successful('replay', '46:46', '51:48', id=JOB, run_id=RUN, run_attempt=1, head_sha=head_sha,
                              head_branch='main', url=f'{API}/actions/jobs/{JOB}', run_url=self.run['url'], steps=[
                                  successful('Validate retained venue shard scope', '46:48', '46:48'),
                                  successful('Compare cutoff-verified venue affinity', '47:10', '51:45'),
                                  dict(name='Run actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9',
                                       status='completed', conclusion='skipped', started_at=None, completed_at=None),
                                  successful('Run actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9',
                                             '51:45', '51:47')])
        self.artifact = dict(id=ARTIFACT, expired=False, name=f'gorical-venue-affinity-{RUN}-1',
                             url=API + artifact_path, archive_download_url=API + artifact_path + '/zip',
                             digest='sha256:' + sha256(self.wire).hexdigest(), size_in_bytes=len(self.wire),
                             created_at=f'{TIMING_DAY}T19:51:47Z', expires_at='2026-12-27T19:51:45Z',
                             workflow_run=dict(id=RUN, head_branch='main', head_sha=head_sha,
                                               repository_id=repo['id'], head_repository_id=repo['id']))
        self.routes = {self.run_path + '/attempts/1': self.run,
                       self.run_path + '/attempts/1/jobs?per_page=100': dict(total_count=1, jobs=[self.job]),
                       self.run_path + '/artifacts?per_page=100': dict(total_count=1, artifacts=[self.artifact])}
        self.client = GitHubEvidenceClient(token='')
        self.client.json = Mock(side_effect=self.routes.__getitem__)
        self.client._read = Mock(return_value=self.wire)

    def test_accepts_native_cipher_for_exact_first_attempt(self):
        receipt, sealed, binding = receipts.read_venue_affinity_shard(self.client, RUN)
        self.assertEqual((receipt, sealed), (self.report, self.sealed))
        self.assertEqual((binding['run_id'], binding['artifact_id'], binding['evidence_sha256']),
                         (RUN, ARTIFACT, digest(self.report)))
        self.client._read.assert_called_once_with(f'/actions/artifacts/{ARTIFACT}/zip', archive=True)

    def test_refuses_wrong_version_failed_step_early_upload_or_changed_blob(self):
        for row, key, value in (
            (self.run, 'head_sha', 'a' * 40),
            (self.run, 'conclusion', 'cancelled'),
            (self.job, 'run_attempt', 2),
            (self.job['steps'][0], 'conclusion', 'skipped'),
            (self.artifact, 'created_at', f'{TIMING_DAY}T19:51:44Z'),
        ):
            with self.subTest(key=key, value=value):
                saved = row[key]
                row[key] = value
                with self.assertRaises(ValueError):
                    receipts.read_venue_affinity_shard(self.client, RUN)
                row[key] = saved
        self.client._read.return_value = self.wire + b'changed'
        with self.assertRaises(ValueError):
            receipts.read_venue_affinity_shard(self.client, RUN)

    def test_checks_decrypted_report_and_binds_public_aggregation_to_native_runs(self):
        runs = tuple(range(101, 111))
        private = dict(report=self.report, retained_paired_scores={})
        bindings = {run: dict(run_id=run, evidence_sha256=digest(self.report)) for run in runs}
        reader = Mock(side_effect=lambda client, run: (self.report, self.sealed, bindings[run]))
        with (patch.object(receipts, 'read_venue_affinity_shard', reader),
              patch.object(receipts, 'open_score_metrics', return_value=private) as opener,
              patch.object(receipts, 'pool_retained_venue_affinity', return_value={'counts': {}, 'evidence_sha256': 'old'}) as pool):
            result = receipts.score_venue_affinity_runs(self.client, runs, b'private-key')
            self.assertEqual(result['native_sources_sha256'], digest(list(bindings.values())))
            self.assertEqual(result['evidence_sha256'], digest({k: v for k, v in result.items() if k != 'evidence_sha256'}))
            self.assertEqual(opener.call_count, 10)
            self.assertEqual(pool.call_args.args, ([private] * 10,))
            wrong = deepcopy(private)
            wrong['report']['counts']['scored'] = 21
            opener.return_value = wrong
            with self.assertRaises(ValueError):
                receipts.score_venue_affinity_runs(self.client, runs, b'private-key')
            reader.reset_mock()
            with self.assertRaises(ValueError):
                receipts.score_venue_affinity_runs(self.client, (*runs[:-1], runs[0]), b'private-key')
            reader.assert_not_called()
