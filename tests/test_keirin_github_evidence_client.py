"""Read-only GitHub evidence acquisition uses exact API paths and no credential redirects."""
from copy import deepcopy
import json
from io import BytesIO
import unittest
from urllib.error import HTTPError
from urllib.request import Request

from tests.test_keirin_github_origin_evidence import evidence_fixture


class Response(BytesIO):
    def __init__(self, payload, *, url, content_type='application/json'):
        super().__init__(payload)
        self.status = 200
        self.url = url
        self.headers = {'Content-Type': content_type}


class GithubEvidenceTransport(unittest.TestCase):
    def module(self):
        from race_ai import keirin_github_evidence_client
        return keirin_github_evidence_client

    def test_invalid_run_id_never_reaches_transport(self):
        module = self.module()
        calls = []
        client = module.GitHubEvidenceClient(open_request=lambda *a, **kw: calls.append(a))
        with self.assertRaisesRegex(ValueError, 'RUN_ID'):
            client.read_run_bundle('../secrets')
        self.assertEqual(calls, [])

    def test_provider_auth_failure_does_not_retry_or_echo_token(self):
        module = self.module()
        calls = []
        def denied(request, **kwargs):
            calls.append(request.full_url)
            raise HTTPError(request.full_url, 403, 'secret-test-token', {}, None)
        client = module.GitHubEvidenceClient(token='secret-test-token', open_request=denied)
        with self.assertRaisesRegex(ValueError, '^GITHUB_EVIDENCE_HTTP_403$'):
            client.read_run_bundle('100')
        self.assertEqual(len(calls), 1)

    def test_denial_is_latched_across_races_and_exposed_without_secrets(self):
        module = self.module()
        for status in (401, 403, 429):
            with self.subTest(status=status):
                calls = []
                def denied(request, **kwargs):
                    calls.append(request.full_url)
                    raise HTTPError(request.full_url, status,
                                    'private-token-value', {}, None)
                client = module.GitHubEvidenceClient(token='private-token-value',
                                                     open_request=denied)
                for run in ('100', '101'):
                    with self.assertRaisesRegex(ValueError,
                            '^GITHUB_EVIDENCE_HTTP_' + str(status) + '$'):
                        client.read_run_bundle(run)
                self.assertEqual(len(calls), 1)
                self.assertEqual(client.stopped_reason,
                                 'GITHUB_EVIDENCE_HTTP_' + str(status))

    def test_invalid_secret_header_is_rejected_without_transport_or_token_text(self):
        module = self.module()
        calls = []
        for token in ('private-token\nsecond-line', 'private-token\rheader', 123):
            with self.subTest(token_type=type(token).__name__):
                with self.assertRaisesRegex(ValueError, '^GITHUB_EVIDENCE_TOKEN_INVALID$'):
                    module.GitHubEvidenceClient(token=token,
                        open_request=lambda *args, **kwargs: calls.append(args))
        self.assertEqual(calls, [])

    def test_redirect_cannot_forward_authorization_or_go_to_arbitrary_host(self):
        module = self.module()
        handler = module.ArtifactRedirect()
        req = Request('https://api.github.com/repos/haji84/RACE-AI/actions/artifacts/1/zip')
        req.add_unredirected_header('Authorization', 'Bearer private-test-token')
        target = 'https://example.blob.core.windows.net/archive.zip?sig=fixture'
        redirected = handler.redirect_request(req, None, 302, 'Found', {}, target)
        self.assertIsNone(redirected.get_header('Authorization'))
        with self.assertRaisesRegex(ValueError, 'REDIRECT'):
            handler.redirect_request(req, None, 302, 'Found', {}, 'https://attacker.invalid/file')
        with self.assertRaisesRegex(ValueError, '^GITHUB_ARTIFACT_REDIRECT_NOT_TRUSTED$'):
            handler.redirect_request(req, None, 302, 'Found', {},
                                     'https://example.blob.core.windows.net:private-token/file')

    def test_job_log_accepts_only_a_numeric_job_and_approved_final_host(self):
        module = self.module()
        calls = []
        def response(request, **kwargs):
            calls.append(request.full_url)
            return Response(b'aggregate only', url='https://example.blob.core.windows.net/job.txt?sig=fixture')
        client = module.GitHubEvidenceClient(open_request=response)
        self.assertEqual(client.job_log('123'), b'aggregate only')
        self.assertEqual(calls, [module.API + '/actions/jobs/123/logs'])
        with self.assertRaisesRegex(ValueError,'JOB_ID'):
            client.job_log('123/other')
        self.assertEqual(len(calls),1)

    def test_score_lookups_allow_only_exact_scope_names(self):
        module = self.module()
        calls = []
        def response(request, **kwargs):
            calls.append((request.method, request.full_url))
            return Response(b'{"total_count":0,"artifacts":[]}', url=request.full_url)
        client = module.GitHubEvidenceClient(open_request=response)
        sent = []
        for prefix in ('gorical-weather-auto-scores-', 'gorical-registered-history-'):
            endpoint = '/actions/artifacts?per_page=100&name=' + prefix + 'a' * 64
            self.assertEqual(client.json(endpoint), {'total_count': 0, 'artifacts': []})
            sent.append(('GET', module.API + endpoint))
            for invalid in (endpoint[:-1], endpoint + '&page=2', endpoint + '-123', '/actions/artifacts?per_page=100'):
                with self.assertRaisesRegex(ValueError, 'PATH_NOT_ALLOWED'):
                    client.json(invalid)
        self.assertEqual(calls, sent)

    def test_nightly_ticket_review_lookup_uses_one_exact_read_only_endpoint(self):
        from scripts.keirin_gorical_nightly_admission import has_verified_ticket_review

        module = self.module()
        calls = []

        def response(request, **kwargs):
            calls.append((request.method, request.full_url))
            return Response(b'{"total_count":0,"artifacts":[]}', url=request.full_url)

        client = module.GitHubEvidenceClient(open_request=response)
        endpoint = '/actions/artifacts?per_page=100&name=gorical-nightly-ticket-review-2026-12-09'
        self.assertFalse(has_verified_ticket_review('2026-12-09', 'a' * 40, client=client))
        for invalid in (endpoint[:-1], endpoint + '&page=2', endpoint.replace('ticket-review', 'other')):
            with self.assertRaisesRegex(ValueError, 'PATH_NOT_ALLOWED'):
                client.json(invalid)
        self.assertEqual(calls, [('GET', module.API + endpoint)])

    def test_duplicate_named_job_or_artifact_never_selects_arbitrarily(self):
        module = self.module()
        with self.assertRaisesRegex(ValueError, 'AMBIGUOUS'):
            module.only_named([{'name':'producer'},{'name':'producer'}], 'producer')

    def test_duplicate_api_json_fields_do_not_silently_override_identity(self):
        module = self.module()
        def response(request, **kwargs):
            return Response(b'{"id":123,"id":456}', url=request.full_url)
        client = module.GitHubEvidenceClient(open_request=response)
        with self.assertRaisesRegex(ValueError, 'JSON'):
            client.json('/actions/runs/123')

    def test_metadata_final_url_cannot_be_silently_replaced(self):
        module = self.module()
        def response(request, **kwargs):
            return Response(b'{"id":123}', url='https://attacker.invalid/run')
        client = module.GitHubEvidenceClient(open_request=response)
        with self.assertRaisesRegex(ValueError, 'RESPONSE_URL'):
            client.json('/actions/runs/123')

    def run_client(self, *, wrong_lineage=False, corrupt_archive=False, rerun=False,
                   ambiguous_job=False, explicit_run=None, explicit_job=None):
        module = self.module()
        producer, readback = evidence_fixture()
        if wrong_lineage:
            readback['artifact']['workflow_run']['id'] = 999
        run_id = producer['run']['id']
        api = module.API
        jobs = [producer['job'], readback['job']]
        exact_jobs = deepcopy(jobs)
        exact_run = dict(producer['run'], conclusion='failure')
        if explicit_run is not None:
            exact_run.update(explicit_run)
        if explicit_job is not None:
            which, change = explicit_job
            exact_jobs[which].update(change)
        latest_jobs = jobs
        if rerun:
            producer['run']['run_attempt'] = 2
            producer['run']['status'] = 'in_progress'
            producer['run']['conclusion'] = None
            later = deepcopy(producer['job'])
            later.update(id=1003, url=f'{api}/actions/jobs/1003', run_attempt=2,
                         started_at='2026-11-18T02:00:00Z',
                         completed_at='2026-11-18T02:01:00Z')
            jobs = jobs + [later]
            latest_jobs = [later]
        if ambiguous_job:
            duplicate = deepcopy(readback['job'])
            duplicate.update(id=1004, url=f'{api}/actions/jobs/1004', run_attempt=2)
            jobs = jobs + [duplicate]
            latest_jobs = jobs
        payloads = {
            f'{api}/actions/runs/{run_id}': producer['run'],
            f'{api}/actions/runs/{run_id}/attempts/1': exact_run,
            f'{api}/actions/runs/{run_id}/attempts/1/jobs?per_page=100': {
                'total_count': len(exact_jobs), 'jobs': exact_jobs},
            f'{api}/actions/runs/{run_id}/jobs?per_page=100': {
                'total_count': len(latest_jobs), 'jobs': latest_jobs},
            f'{api}/actions/runs/{run_id}/jobs?per_page=100&filter=all': {
                'total_count': len(jobs), 'jobs': jobs},
            f'{api}/actions/runs/{run_id}/artifacts?per_page=100': {
                'total_count': 2,
                'artifacts': [producer['artifact'], readback['artifact']]},
        }
        archives = {packet['artifact']['archive_download_url']: packet['archive_bytes']
                    for packet in (producer, readback)}
        if corrupt_archive:
            archives[readback['artifact']['archive_download_url']] += b'corrupt'
        calls = []
        def response(request, **kwargs):
            calls.append(request.full_url)
            if request.full_url in archives:
                return Response(archives[request.full_url],
                                url='https://fixture.blob.core.windows.net/archive.zip',
                                content_type='application/zip')
            return Response(json.dumps(payloads[request.full_url]).encode(),
                            url=request.full_url)
        return module.GitHubEvidenceClient(token='fixture-token', open_request=response), calls

    def test_actual_response_shapes_download_original_bytes_then_cache_without_new_gets(self):
        client, calls = self.run_client()
        bundles = client.read_run_bundle('123456')
        self.assertEqual(set(bundles), {'producer', 'readback'})
        self.assertEqual(bundles['producer']['artifact']['id'], 2001)
        self.assertTrue(bundles['readback']['archive_bytes'].startswith(b'PK'))
        self.assertEqual(len(calls), 5)
        client.read_run_bundle('123456')
        self.assertEqual(len(calls), 5)

    def test_producer_only_evidence_downloads_one_checked_zip(self):
        client, calls = self.run_client(wrong_lineage=True)
        bundles = client.read_run_bundle('123456', producer_only=True)
        self.assertEqual(set(bundles), {'producer'})
        self.assertEqual(bundles['producer']['artifact']['id'], 2001)
        self.assertEqual(len(calls), 4)
        self.assertTrue(calls[-1].endswith('/artifacts/2001/zip'))

    def test_readback_only_evidence_downloads_one_checked_zip(self):
        client, calls = self.run_client()
        bundles = client.read_run_bundle('123456', readback_only=True)
        self.assertEqual(set(bundles), {'readback'})
        self.assertEqual(bundles['readback']['artifact']['id'], 2002)
        self.assertEqual(len(calls), 4)
        self.assertTrue(calls[-1].endswith('/artifacts/2002/zip'))

    def test_cross_run_artifact_is_rejected_before_any_binary_download(self):
        client, calls = self.run_client(wrong_lineage=True)
        with self.assertRaisesRegex(ValueError, 'LINEAGE'):
            client.read_run_bundle('123456')
        self.assertEqual(len(calls), 3)

    def test_bad_archive_bytes_never_become_a_durable_origin_bundle(self):
        client, calls = self.run_client(corrupt_archive=True)
        with self.assertRaisesRegex(ValueError, 'ARTIFACT_DIGEST'):
            client.read_run_bundle('123456')
        self.assertEqual(len(calls), 5)

    def test_later_rerun_fetches_original_jobs_and_matches_the_artifact_creation(self):
        from race_ai.keirin_github_origin_evidence import verify_origin_evidence
        from tests.test_keirin_github_origin_evidence import CIPHER, DIGEST, HEAD, RID
        client, calls = self.run_client(rerun=True)
        bundles = client.read_run_bundle('123456')
        self.assertEqual(bundles['producer']['job']['id'], 1001)
        self.assertEqual(bundles['readback']['job']['id'], 1002)
        self.assertIn('filter=all', calls[1])
        result = verify_origin_evidence(race_id=RID, raw_cipher=CIPHER,
            expected_cipher_sha256=DIGEST, official_cutoff_at='2026-11-18T01:10:00Z',
            expected_producer_run_id='123456', expected_producer_commit=HEAD, **bundles)
        self.assertEqual(result['state'], 'GITHUB_PRE_CUTOFF_ORIGIN_VERIFIED')

    def test_two_successful_jobs_covering_one_upload_are_rejected_before_download(self):
        client, calls = self.run_client(ambiguous_job=True)
        with self.assertRaisesRegex(ValueError, 'AMBIGUOUS'):
            client.read_run_bundle('123456')
        self.assertEqual(len(calls), 3)

    def test_explicit_attempt_uses_exact_jobs_and_recovers_original_from_later_alias(self):
        client, calls = self.run_client(rerun=True, ambiguous_job=True)
        with self.assertRaisesRegex(ValueError, 'AMBIGUOUS'):
            client.read_run_bundle('123456')
        calls.clear()
        bundles = client.read_run_bundle('123456', attempt=1)
        self.assertEqual(bundles['producer']['job']['id'], 1001)
        self.assertEqual(bundles['readback']['job']['id'], 1002)
        self.assertEqual(bundles['readback']['run']['conclusion'], 'failure')
        self.assertTrue(all(packet['run']['run_attempt'] == packet['job']['run_attempt'] == 1
                            for packet in bundles.values()))
        self.assertEqual(calls, [self.module().API + path for path in (
            '/actions/runs/123456/attempts/1', '/actions/runs/123456/attempts/1/jobs?per_page=100',
            '/actions/artifacts/2001/zip', '/actions/artifacts/2002/zip',
        )])  # The preceding default request already cached the shared artifact inventory.

    def test_explicit_attempt_rejects_wrong_or_missing_attempt_on_run_or_either_job(self):
        for wrong in (2, None, True, '1'):
            with self.subTest(wrong=wrong):
                client, calls = self.run_client(explicit_run={'run_attempt': wrong})
                with self.assertRaisesRegex(ValueError, 'RUN_ATTEMPT_MISMATCH'):
                    client.read_run_bundle('123456', attempt=1)
                self.assertEqual(len(calls), 1)
                for job in (0, 1):
                    client, calls = self.run_client(explicit_job=(job, {'run_attempt': wrong}))
                    with self.assertRaisesRegex(ValueError, 'JOB_ATTEMPT_MISMATCH'):
                        client.read_run_bundle('123456', attempt=1)
                    self.assertEqual(len(calls), 3)

    def test_invalid_attempt_never_reaches_transport(self):
        calls = []
        client = self.module().GitHubEvidenceClient(open_request=lambda *a, **kw: calls.append(a))
        for value in (True, False, '1', 0, -1, 10**9, 1.0):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'RUN_ATTEMPT_INVALID'):
                client.read_run_bundle('123456', attempt=value)
        self.assertEqual(calls, [])


if __name__ == '__main__':
    unittest.main()
