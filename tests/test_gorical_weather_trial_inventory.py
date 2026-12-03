from unittest import TestCase
from unittest.mock import Mock

from race_ai.gorical import weather_trial_inventory as inventory
from race_ai.keirin_github_evidence_client import API, GitHubEvidenceError


RUNS = '/actions/workflows/keirin-gorical-research.yml/runs?per_page=100&branch=main&status=success&created='
RUNS += '2026-12-02T15%3A00%3A00Z..2026-12-03T14%3A59%3A59Z'
REPO = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
WORKFLOW = '.github/workflows/keirin-gorical-research.yml'
HEAD = 'a' * 40


def run(run_id, **changes):
    return dict(dict(
        id=run_id, url=f'{API}/actions/runs/{run_id}', repository=REPO, head_repository=REPO,
        head_branch='main', path=WORKFLOW, head_sha=HEAD, event='workflow_run', status='completed',
        conclusion='success', run_attempt=1, created_at='2026-12-03T01:00:00Z',
    ), **changes)


def artifacts(run_id):
    return [dict(
        id=artifact_id, url=f'{API}/actions/artifacts/{artifact_id}',
        archive_download_url=f'{API}/actions/artifacts/{artifact_id}/zip',
        name=f'gorical-weather-trial-{role}{run_id}', expired=False, digest='sha256:' + 'b' * 64,
        workflow_run=dict(id=run_id, repository_id=REPO['id'], head_repository_id=REPO['id'],
                          head_branch='main', head_sha=HEAD),
    ) for role, artifact_id in (('', run_id * 10), ('readback-', run_id * 10 + 1))]


def page(label, rows):
    return {'total_count': len(rows), label: rows}


def client_for(rows, collections):
    client = Mock()
    endpoints = {RUNS: page('workflow_runs', rows)}
    endpoints.update({f'/actions/runs/{run_id}/artifacts?per_page=100': data
                      for run_id, data in collections.items()})
    client.json.side_effect = endpoints.__getitem__
    return client


class WeatherTrialInventoryTests(TestCase):
    def test_filters_protected_first_attempt_jst_runs_and_orders_ids(self):
        rows = [
            run(21), run(11, event='workflow_dispatch'), run(22, run_attempt=2),
            run(23, repository={'id': 1, 'full_name': REPO['full_name']}),
            run(24, head_repository={'id': 1, 'full_name': REPO['full_name']}),
            run(25, head_branch='topic'), run(26, event='schedule'),
            run(27, created_at='2026-12-02T14:59:59Z'), run(28, created_at='2026-12-03T15:00:00Z'),
            run(29, path='.github/workflows/unrelated.yml'), run(30, conclusion='failure'),
        ]
        client = client_for(rows, {n: page('artifacts', artifacts(n)) for n in (11, 21)})
        self.assertEqual(inventory.find_candidate_runs(client, day='2026-12-03'), ('11', '21'))
        self.assertEqual([call.args[0] for call in client.json.call_args_list], [
            RUNS, '/actions/runs/11/artifacts?per_page=100', '/actions/runs/21/artifacts?per_page=100',
        ])
        client.read_run_bundle.assert_not_called()

    def test_missing_malformed_expired_duplicate_or_cross_run_pair_is_not_a_candidate(self):
        for change in (None, {'digest': 'invalid'}, {'expired': True}, {'id': False},
                       {'workflow_run': {'id': 77}}, {'name': 'different'}):
            rows = artifacts(11)
            if change is None:
                rows += [dict(rows[0], id=500)]
            else:
                rows[0].update(change)
            with self.subTest(change=change):
                client = client_for([run(11)], {11: page('artifacts', rows)})
                self.assertEqual(inventory.find_candidate_runs(client, day='2026-12-03'), ())

    def test_incomplete_run_and_artifact_lists_fail_closed(self):
        client = client_for([run(11)], {11: dict(page('artifacts', artifacts(11)), total_count=3)})
        with self.assertRaisesRegex(GitHubEvidenceError, 'PAGINATION_INCOMPLETE'):
            inventory.find_candidate_runs(client, day='2026-12-03')
        for listing in (dict(page('workflow_runs', []), total_count=1), page('workflow_runs', [run(11)] * 101)):
            client = Mock()
            client.json.return_value = listing
            with self.assertRaisesRegex(GitHubEvidenceError, 'PAGINATION_INCOMPLETE'):
                inventory.find_candidate_runs(client, day='2026-12-03')
            client.json.assert_called_once_with(RUNS)
