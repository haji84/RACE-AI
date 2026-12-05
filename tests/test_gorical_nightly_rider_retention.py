from datetime import datetime, timedelta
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

        def seen(*, artifact=retained, owner=run, execution=job, total=1, ticket=False):
            api = Mock()
            path = artifact_path
            if ticket:
                name = artifact_name.replace('rider-state', 'ticket-review')
                path = path.replace(artifact_name, name)
                artifact = dict(artifact, name=name)
            data = {path: {'artifacts': [artifact], 'total_count': total}, run_path: owner,
                    jobs_path: {'jobs': [execution], 'total_count': 1}}
            api.json.side_effect = data.__getitem__
            if ticket:
                return nightly.has_verified_ticket_review(day, code, client=api)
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

        late = run | {'display_title': 'keirin-official-sp-result-ready', 'run_attempt': 1}
        audited = job | {'run_attempt': 1}
        self.assertTrue(seen(owner=late, execution=audited))
        self.assertTrue(seen(owner=late | {'run_attempt': 2}, execution=audited))
        self.assertTrue(seen(owner=late | {'run_attempt': 2, 'status': 'queued'}, execution=audited))
        self.assertFalse(seen(owner=late | {'status': 'queued'}, execution=audited))
        self.assertFalse(seen(owner=late | {'run_attempt': True}, execution=audited))
        self.assertFalse(seen(owner=late, execution=audited | {'run_attempt': 2}))
        self.assertFalse(seen(owner=late | {'actor': dict(run['actor'], type='User')}, execution=audited))
        self.assertFalse(seen(owner=late | {'display_title': 'keirin-official-sp-settled'}, execution=audited))

        comparison = job | {'name': 'comparison-period', 'run_attempt': 1}
        self.assertTrue(seen(ticket=True, execution=comparison))
        self.assertTrue(seen(ticket=True, owner=run | {'event': 'schedule'}, execution=comparison))
        self.assertFalse(seen(ticket=True, execution=job))
        self.assertFalse(seen(ticket=True, owner=late, execution=comparison))
        self.assertFalse(seen(ticket=True, owner=run | {'event': 'workflow_dispatch'}, execution=comparison))

    def test_late_result_only_admits_the_previous_jst_day_on_the_protected_clock(self):
        admitted = datetime.fromisoformat('2026-12-05T15:19:00Z')
        stamp = nightly.NIGHTLY_RIDER_RESULT
        env = {'GITHUB_EVENT_NAME': 'repository_dispatch', 'GITHUB_RUN_ATTEMPT': '1',
               'GITHUB_ACTOR': 'github-actions[bot]', 'GITHUB_ACTOR_ID': '41898282', stamp: admitted.isoformat()}
        notice = {'day': '2026-12-05', 'archive_commit': 'a' * 40, 'head_sha': 'b' * 40,
                  'result_sha256': 'c' * 64, 'run_attempt': 1, 'run_id': 47533511890}

        def accepted(*, runtime=env, payload=notice, now=admitted):
            return nightly.has_admitted_late_rider_result(runtime, payload, now=now)

        self.assertFalse(accepted(runtime={}, payload=None))
        self.assertFalse(accepted(runtime=env | {stamp: ''}))
        self.assertTrue(accepted())
        self.assertTrue(accepted(now=admitted + nightly.MAX_QUEUE_AGE))
        last = datetime.fromisoformat('2026-12-06T07:59:59+09:00')
        self.assertTrue(accepted(runtime=env | {stamp: last.isoformat()}, now=last + timedelta(minutes=2)))
        for runtime, payload, now in (
                (env | {'GITHUB_EVENT_NAME': 'workflow_dispatch'}, notice, admitted),
                (env | {'GITHUB_RUN_ATTEMPT': '2'}, notice, admitted),
                (env | {'GITHUB_ACTOR_ID': '1'}, notice, admitted),
                (env | {'GITHUB_ACTOR': 'other[bot]'}, notice, admitted),
                (env | {stamp: 'not-a-clock'}, notice, admitted),
                (env | {stamp: (admitted - timedelta(seconds=1)).isoformat()}, notice, admitted),
                (env | {stamp: '2026-12-06T08:00:00+09:00'}, notice, last + timedelta(minutes=2)),
                (env, notice, admitted - timedelta(seconds=1)),
                (env, notice, admitted + nightly.MAX_QUEUE_AGE + timedelta(seconds=1)),
                (env, None, admitted),
                (env, notice | {'day': '2026-12-06'}, admitted),
                (env, notice | {'day': '2026-12-04'}, admitted),
                (env, notice | {'run_id': True}, admitted),
                (env, notice | {'archive_commit': 'z' * 40}, admitted),
                (env, notice | {'unrecognized': True}, admitted)):
            with self.subTest(runtime=runtime, payload=payload, now=now), self.assertRaises(ValueError):
                accepted(runtime=runtime, payload=payload, now=now)
