"""Check the bounded recovery path for completed official score uploads."""

from datetime import UTC, datetime
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from scripts import keirin_gorical_retain_weather_score as retain
from tests.test_gorical_weather_trial_receipts import HEAD, REPO, SCOPE


NOW = datetime(2026, 12, 3, 21, tzinfo=UTC)


def run(number, *, title='GORICAL protected official results', event='workflow_run'):
    return dict(id=number, run_attempt=1, workflow_id=437415448, path=retain._WORKFLOW, head_sha=HEAD,
                head_branch='main', status='completed', conclusion='success', repository=REPO, head_repository=REPO,
                event=event, display_title=title, created_at='2026-12-03T15:00:00Z')


class ReconcileWeatherScoresTests(TestCase):
    def test_nightly_checks_previous_runs_beyond_the_ordinary_notice_limit(self):
        rows = [run(n) for n in range(1, 10)] + [run(10, title=retain._WORKFLOW), run(11)]
        dispatch = [run(20, title='keirin-official-sp-source-ready', event='repository_dispatch')]
        client = Mock()
        empty = dict(total_count=0, workflow_runs=[])
        client.json.side_effect = [dict(total_count=len(rows), workflow_runs=rows),
                                   dict(total_count=len(dispatch), workflow_runs=dispatch), empty, empty] * 2
        quick = retain._eligible_runs(client, NOW, nightly=False)
        nightly = retain._eligible_runs(client, NOW, nightly=True)
        self.assertEqual(len(quick), 8)
        self.assertEqual(len(nightly), 11)
        self.assertTrue(any(row[1] == '1' for row in nightly))
        self.assertEqual([call.args[0].rsplit('=', 1)[-1] for call in client.json.call_args_list], ['1'] * 8)

    def test_nightly_read_paginates_and_rejects_incomplete_inventory(self):
        client = Mock()
        first = dict(total_count=101, workflow_runs=[run(n) for n in range(1, 101)])
        second = dict(total_count=101, workflow_runs=[run(101)])
        client.json.side_effect = [first, second, dict(total_count=0, workflow_runs=[]),
                                   first, dict(second, workflow_runs=[])]
        self.assertEqual(len(retain._daily_runs(client, NOW.date(), all_pages=True)), 101)
        with self.assertRaisesRegex(ValueError, 'RUN_INVENTORY'):
            retain._daily_runs(client, NOW.date(), all_pages=True)

    def test_nightly_preserves_old_score_origins_when_the_combined_history_exceeds_two_pages(self):
        workflow_runs = [run(n) for n in range(1, 146)]
        notices = [run(n, title='keirin-official-sp-source-ready', event='repository_dispatch')
                   for n in range(146, 223)]
        notices[0].update(display_title='keirin-official-sp-result-ready',
                          actor={'id': 41898282, 'login': 'github-actions[bot]', 'type': 'Bot'})

        def github(path):
            if 'created=2026-12-02' in path:
                return dict(total_count=0, workflow_runs=[])
            if '&event=workflow_run' in path:
                rows = workflow_runs
            elif '&event=repository_dispatch' in path:
                rows = notices
            else:
                rows = workflow_runs + notices
            first = 100 if path.endswith('page=2') else 0
            return dict(total_count=len(rows), workflow_runs=rows[first:first + 100])

        client = Mock()
        client.json.side_effect = github
        recovered = retain._eligible_runs(client, NOW, nightly=True)
        self.assertEqual({int(row[1]) for row in recovered}, set(range(1, 147)))

    def test_recovery_reuses_an_existing_scope_and_appends_only_the_verified_artifact(self):
        repo = Path('.')
        client = Mock()
        client.json.return_value = run(1)
        packet = dict(run_attempt=1)
        with (patch.object(retain, '_eligible_runs', return_value=[(NOW, '1', HEAD)]),
              patch.object(retain, '_known_scopes', return_value={'f' * 64}),
              patch.object(retain, 'score_artifacts', return_value=[({}, 'f' * 64), ({'id': 10}, SCOPE)]),
              patch.object(retain, '_load_main_history') as history,
              patch.object(retain, '_verified_packet', return_value=packet) as verified,
              patch.object(retain, 'append_score', return_value={'written': True}) as append):
            outcome = retain.reconcile_recent(repo, HEAD, client, b'owner fixture', now=NOW, nightly=False)
        history.assert_called_once_with(repo)
        verified.assert_called_once_with(repo, client, {'id': 10}, HEAD, SCOPE)
        client.json.assert_called_once_with('/actions/runs/1/attempts/1')
        append.assert_called_once_with(repo, packet, b'owner fixture')
        self.assertEqual(outcome['retained'], [{'written': True}])
