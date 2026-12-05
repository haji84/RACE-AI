from unittest import TestCase
from unittest.mock import Mock

from scripts import keirin_gorical_nightly_admission as nightly


class NightlyRiderRetentionTests(TestCase):
    def test_only_a_verified_same_code_artifact_counts_as_a_completed_audit(self):
        day, code = '2026-12-05', 'a' * 40
        artifact_name = f'gorical-nightly-rider-state-{day}'
        artifact_path = f'/actions/artifacts?per_page=100&name={artifact_name}'
        run_path = '/actions/runs/123'
        jobs_path = f'{run_path}/jobs?per_page=100&filter=all'
        repo = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
        lineage = dict(id=123, repository_id=repo['id'], head_repository_id=repo['id'],
                       head_branch='main', head_sha=code)
        retained = dict(id=456, name=artifact_name, expired=False, size_in_bytes=200,
                        digest='sha256:' + 'b' * 64, created_at='2026-12-05T15:24:22Z',
                        workflow_run=lineage)
        run = dict(id=123, head_branch='main', head_sha=code, path=nightly.WORKFLOW,
                   event='repository_dispatch', display_title='keirin-official-sp-source-ready',
                   actor=dict(id=41898282, login='github-actions[bot]', type='Bot'),
                   repository=repo, head_repository=repo, status='in_progress')
        job = dict(name='nightly-rider-state', run_id=123, head_sha=code, status='completed', conclusion='success',
                   started_at='2026-12-05T15:21:22Z', completed_at='2026-12-05T15:24:27Z')

        def seen(*, artifact=retained, owner=run, execution=job, total=1):
            api = Mock()
            data = {artifact_path: {'artifacts': [artifact], 'total_count': total}, run_path: owner,
                    jobs_path: {'jobs': [execution], 'total_count': 1}}
            api.json.side_effect = data.__getitem__
            return nightly.has_verified_rider_audit(day, code, client=api)

        self.assertTrue(seen())
        self.assertTrue(seen(owner=run | {'event': 'schedule'}))
        self.assertFalse(seen(owner=run | {'path': '.github/workflows/other.yml'}))
        self.assertFalse(seen(owner=run | {'event': 'workflow_dispatch'}))
        self.assertFalse(seen(owner=run | {'actor': {'type': 'User'}}))
        self.assertFalse(seen(artifact=retained | {'expired': True}))
        self.assertFalse(seen(artifact=retained | {'workflow_run': lineage | {'head_repository_id': 9}}))
        self.assertFalse(seen(artifact=retained | {'workflow_run': lineage | {'head_sha': 'c' * 40}}))
        self.assertFalse(seen(execution=job | {'conclusion': 'failure'}))
        self.assertFalse(seen(execution=job | {'completed_at': '2026-12-05T15:24:10Z'}))
        with self.assertRaises(ValueError):
            seen(total=2)
