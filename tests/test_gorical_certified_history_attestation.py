from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai.gorical.certified_history_attestation import WORKFLOW, _require_current_run, _verified_jobs


def at(hour, minute):
    return datetime(2026, 12, 6, hour, minute, tzinfo=timezone.utc)


class CertifiedHistoryAttestationTest(TestCase):
    def setUp(self):
        self.head = 'a' * 40
        self.deadline = at(4, 47)
        self.packets = {role: dict(run={'run_attempt':1,'status':'completed','conclusion':'success'}, job={'run_attempt':1})
                        for role in ('producer','readback')}
        common = dict(run_id=611, commit=self.head, started_at=at(3, 28), completed_at=at(3, 40))
        self.producer = dict(common, job_id=1, runner_id=2, artifact_id=3)
        self.readback = dict(common, job_id=4, runner_id=5, artifact_id=6,
                             started_at=at(3, 42), completed_at=at(3, 43))

    def verify(self):
        with patch('race_ai.gorical.certified_history_attestation._bundle', side_effect=[self.producer, self.readback]):
            return _verified_jobs(self.packets, '611', self.head, self.deadline)

    def test_retains_distinct_successful_jobs_before_the_deadline(self):
        self.assertEqual(self.verify(), (self.producer, self.readback))

    def test_rejects_the_same_runner_and_readback_at_exact_t15(self):
        self.readback['runner_id'] = self.producer['runner_id']
        with self.assertRaisesRegex(ValueError, 'INDEPENDENCE'):
            self.verify()
        self.readback.update(runner_id=5, completed_at=self.deadline)
        with self.assertRaisesRegex(ValueError, 'SERVER_CLOCK'):
            self.verify()

    def test_rejects_stale_attempt_and_parent_without_terminal_success(self):
        repository = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
        run = dict(id=611, head_sha=self.head, head_branch='main', event='workflow_dispatch', path=WORKFLOW,
                   repository=repository, head_repository=repository, run_attempt=1,
                   status='completed', conclusion='success')
        client = Mock()
        client.json.return_value = run
        _require_current_run(client, '611', self.head)
        for edit in ({'run_attempt':2}, {'status':'in_progress'}, {'conclusion':'failure'}):
            client.json.return_value = dict(run, **edit)
            with self.assertRaisesRegex(ValueError, 'CURRENT_RUN'):
                _require_current_run(client, '611', self.head)
