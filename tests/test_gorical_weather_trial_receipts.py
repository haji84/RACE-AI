from base64 import b64encode
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from race_ai import keirin_official_run_history as codec
from race_ai.gorical import weather_trial_receipts as receipts
from race_ai.gorical.weather_trial import STUDY
from race_ai.keirin_github_evidence_client import API, GitHubEvidenceError
from research.chatgpt_dt_r1.policy import digest


REPO = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
RACE = '202612032806'
DAY = '2026-12-03'
RUN = 123
ID = 234
HEAD = 'a' * 40
NEWER = 'b' * 40
PIN = 'c' * 40
PAIR = dict(race_id=RACE, trial_sha256='d' * 64, result_revision_sha256='e' * 64)
SCOPE = digest([PAIR])
NAME = 'gorical-weather-auto-scores-' + SCOPE
RUN_PATH = f'/actions/runs/{RUN}'
ZIP_PATH = f'/actions/artifacts/{ID}/zip'
LIST_PATH = '/actions/artifacts?per_page=100&name=' + NAME


def stamp(second):
    return f'2026-12-03T02:04:{second:02d}Z'


def step(name, start, end):
    return dict(name=name, started_at=stamp(start), completed_at=stamp(end), status='completed', conclusion='success')


def job(name, job_id, start, end, steps=(), attempt=1):
    return dict(step(name, start, end), id=job_id, head_sha=HEAD, run_id=RUN, run_url=API + RUN_PATH,
                run_attempt=attempt, steps=list(steps))


def raw_json(value):
    return (json.dumps(value, sort_keys=True) + '\n').encode()


class WeatherTrialReceiptTests(TestCase):
    def setUp(self):
        self.client = Mock()
        self.run = dict(id=RUN, url=API + RUN_PATH, path='.github/workflows/keirin-gorical-score.yml',
                        head_branch='main', head_sha=HEAD, repository=REPO, head_repository=REPO,
                        event='repository_dispatch', status='completed', run_attempt=1)
        self.jobs = [
            job('official-score', 1, 1, 10,
                [step('Score exact GORICAL originals against the retained official result revision', 5, 8)]),
            job('weather-result-score', 2, 12, 40, [
                step('Score the earliest independent weather pair per official result', 21, 31),
                step('Run actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9', 32, 35),
            ]),
        ]
        cipher = b'c' * 32
        envelope = dict(
            schema=codec.SCHEMA, day_jst=DAY, observed_at=stamp(27),
            owner_RSA_SPKI_sha256=codec.storage.PINNED_OWNER_SPKI_SHA256,
            evidence_plaintext_sha256='a' * 64,
            report_sha256=sha256(codec._report_bytes(dict(day_jst=DAY, scope='OFF_TRACK_HUMIDITY_RESEARCH_NOT_ADMITTED'),
                                                    DAY)).hexdigest(),
            aesgcm_nonce_b64=b64encode(b'n' * 12).decode(), rsa_oaep_sha256_wrapped_key_b64=b64encode(b'w' * 384).decode(),
            ciphertext_b64=b64encode(cipher).decode(), ciphertext_sha256=sha256(cipher).hexdigest(),
        )
        self.cipher = codec._canonical(envelope)
        self.report = dict(
            schema='GORICAL_WEATHER_AUTOMATIC_SCORE_V1', scope_sha256=SCOPE, code_sha=HEAD, archive_commit=PIN,
            run_id=str(RUN), state='SCORED', coverage=dict(result_candidates=2, scored_races=1),
            races=[dict(
                origin=dict(
                    race_id=RACE, trial_sha256=PAIR['trial_sha256'], code_sha=HEAD, run_id='355',
                    study_sha256=digest(STUDY), weather_attestation_sha256='1' * 64,
                    producer_archive_sha256='2' * 64, readback_archive_sha256='3' * 64,
                    producer_artifact_created_at='2026-12-03T00:00:00+00:00',
                    readback_completed_at='2026-12-03T00:03:00+00:00', readback_seconds_before_t15=300,
                ),
                evaluation=dict(
                    state='SCORED', archive_commit=PIN, result_revision_sha256=PAIR['result_revision_sha256'],
                    scope='OFF_TRACK_HUMIDITY_RESEARCH_NOT_ADMITTED', schema='GORICAL_WEATHER_TRIAL_SCORE_V1',
                    coverage=dict(paired_races=1, paired_final_back_races=1, paired_timed_races=1, paired_timed_rider_starts=7),
                    holds={}, encrypted_score_sha256=sha256(self.cipher).hexdigest(),
                ),
            )],
        )
        self.artifact = dict(
            id=ID, name=NAME, expired=False, url=API + f'/actions/artifacts/{ID}',
            archive_download_url=API + ZIP_PATH, created_at=stamp(34), expires_at='2026-12-24T02:04:34Z',
            workflow_run=dict(id=RUN, repository_id=REPO['id'], head_repository_id=REPO['id'],
                              head_branch='main', head_sha=HEAD),
        )
        self.client.json.side_effect = self.read_json

    def read_json(self, path):
        if path == LIST_PATH:
            return dict(artifacts=[self.artifact], total_count=1)
        if path == RUN_PATH + '/artifacts?per_page=100':
            return dict(artifacts=[self.artifact], total_count=1)
        if path in (RUN_PATH, RUN_PATH + '/attempts/1'):
            return self.run if path == RUN_PATH else dict(self.run, run_attempt=1)
        if path.endswith('/jobs?per_page=100&filter=all'):
            return dict(jobs=self.jobs, total_count=len(self.jobs))
        if path.endswith('/attempts/1/jobs?per_page=100'):
            jobs = [row for row in self.jobs if row['run_attempt'] == 1]
            return dict(jobs=jobs, total_count=len(jobs))
        raise AssertionError(path)

    def zip(self, extra=None):
        result = BytesIO()
        with ZipFile(result, 'w') as zipped:
            zipped.writestr('evidence.json', raw_json(self.report))
            zipped.writestr(f'{RACE}/weather-trial-score.sealed.json', self.cipher)
            if extra:
                zipped.writestr(extra, b'ineligible')
        raw = result.getvalue()
        self.client._read.return_value = raw
        self.artifact.update(digest='sha256:' + sha256(raw).hexdigest(), size_in_bytes=len(raw))

    def find(self):
        with patch.object(receipts, '_cmd', return_value=(0, '')):
            return receipts.find_retained_score('.', self.client, [PAIR], NEWER)

    def test_valid_exact_scope_native_receipt_and_legacy_direct_read(self):
        self.zip()
        result = self.find()
        self.assertEqual(result, dict(run_id=str(RUN), artifact_id=ID, artifact_zip_sha256=self.artifact['digest'][7:],
                                      scope_sha256=SCOPE))
        self.client._read.assert_called_once_with(ZIP_PATH, archive=True)
        self.artifact['name'] += f'-{RUN}'
        with patch.object(receipts, '_cmd', return_value=(0, '')):
            self.assertEqual(receipts._receipt('.', self.client, self.artifact, [PAIR], NEWER, digest([PAIR])), result)
        self.assertIsNone(self.find())

    def test_correction_tamper_extra_files_and_wrong_owner_cannot_suppress(self):
        previous = deepcopy(self.report)
        self.report['races'][0]['evaluation']['result_revision_sha256'] = '0' * 64
        self.zip()
        self.assertIsNone(self.find())

        self.report = previous
        self.zip(extra='secret.txt')
        self.assertIsNone(self.find())
        self.zip()
        self.client._read.return_value += b'changed'
        self.assertIsNone(self.find())
        envelope = json.loads(self.cipher)
        envelope['owner_RSA_SPKI_sha256'] = '0' * 64
        self.cipher = codec._canonical(envelope)
        self.report['races'][0]['evaluation']['encrypted_score_sha256'] = sha256(self.cipher).hexdigest()
        self.zip()
        self.assertIsNone(self.find())

    def test_archive_source_discovers_pairs_and_pins_the_exact_uploaded_attempt(self):
        self.zip()
        with patch.object(receipts, '_cmd', return_value=(0, '')):
            source = receipts.completed_score_packet('.', self.client, str(RUN), 1, HEAD, NEWER)
            self.assertEqual(source['pairs'], [PAIR])
            self.assertEqual(source['zip'], self.client._read.return_value)
            self.assertEqual(source['result_archive_commit'], PIN)
            self.assertEqual(source['receipt']['artifact_id'], ID)
            with self.assertRaisesRegex(ValueError, 'RECEIPT_INVALID'):
                receipts.completed_score_packet('.', self.client, str(RUN), 2, HEAD, NEWER)

    def test_expired_wrong_producer_and_unavailable_listing(self):
        self.zip()
        self.artifact['expired'] = True
        self.assertIsNone(self.find())
        self.client._read.assert_not_called()
        self.artifact['expired'] = False
        self.run['head_repository'] = dict(REPO, id=10)
        self.assertIsNone(self.find())
        self.client._read.assert_not_called()
        self.client.json.side_effect = GitHubEvidenceError('GITHUB_EVIDENCE_HTTP_403')
        with self.assertRaisesRegex(GitHubEvidenceError, 'HTTP_403'):
            self.find()
        self.client.json.side_effect = None
        self.client.json.return_value = dict(artifacts=[], total_count=101)
        with self.assertRaisesRegex(GitHubEvidenceError, 'PAGINATION_INCOMPLETE'):
            self.find()

    def test_original_successful_job_owns_the_receipt_after_later_retry(self):
        self.zip()
        self.run['run_attempt'] = 2
        self.jobs.append(dict(self.jobs[1], id=3, run_attempt=2))
        self.assertIsNotNone(self.find())
        with patch.object(receipts, '_cmd', return_value=(0, '')):
            self.assertEqual(receipts.completed_score_packet('.', self.client, str(RUN), None, HEAD, NEWER)
                             ['run_attempt'], 1)
        self.jobs[1]['steps'][1]['conclusion'] = 'skipped'
        self.assertIsNone(self.find())

    def test_completed_owning_jobs_are_usable_while_unrelated_job_keeps_run_active(self):
        self.zip()
        self.run['status'] = 'in_progress'
        self.assertIsNotNone(self.find())
        self.jobs[1].update(status='in_progress', conclusion=None)
        with self.assertRaisesRegex(GitHubEvidenceError, 'JOB_METADATA_PENDING'):
            self.find()
        self.jobs[1].update(status='completed', conclusion='success')
        self.jobs[1]['steps'][1]['conclusion'] = 'failure'
        self.assertIsNone(self.find())
