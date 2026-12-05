import json
import os
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from scripts import keirin_gorical_line_hold_retain as retention


class LineHoldRetentionEntrypointTests(TestCase):
    def test_workflow_completion_is_bound_to_exact_successful_main_producer(self):
        repo = dict(id=1416489937, full_name='haji84/RACE-AI')
        run = dict(id=123, path=retention.SOURCE_WORKFLOW, head_branch='main', head_sha='b' * 40,
                   event='workflow_dispatch', status='completed', conclusion='success', run_attempt=1,
                   repository=repo, head_repository=repo)
        with TemporaryDirectory() as folder:
            payload = Path(folder) / 'event.json'
            with patch.dict(os.environ, dict(GITHUB_EVENT_NAME='workflow_run', GITHUB_EVENT_PATH=str(payload)), clear=True):
                payload.write_text(json.dumps(dict(action='completed', workflow_run=run)))
                retention._verify_event('123', 'b' * 40)
                bot = {'id': 41898282, 'login': 'github-actions[bot]', 'type': 'Bot'}
                automated = dict(run, event='repository_dispatch', actor=bot)
                payload.write_text(json.dumps(dict(action='completed', workflow_run=automated)))
                retention._verify_event('123', 'b' * 40)
                for forged in (dict(id=456), dict(run_attempt=2), dict(head_branch='topic'), dict(conclusion='failure'),
                               dict(head_sha='a' * 40), dict(head_repository=dict(repo, id=947)),
                               dict(actor=dict(bot, type='User'))):
                    payload.write_text(json.dumps(dict(action='completed', workflow_run=dict(automated, **forged))))
                    with self.subTest(forged=forged), self.assertRaisesRegex(
                        ValueError, 'GORICAL_LINE_HOLD_RETAIN_EVENT_BINDING',
                    ):
                        retention._verify_event('123', 'b' * 40)


class LineHoldOriginRecoveryTests(TestCase):
    repo = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
    bot = {'id': 41898282, 'login': 'github-actions[bot]', 'type': 'Bot'}
    code = 'b' * 40
    tip = 'c' * 40

    def _run(self, run_id, **updates):
        from datetime import datetime, timedelta, timezone

        created = datetime.now(timezone.utc) - timedelta(hours=1)
        row = dict(id=run_id, path=retention.SOURCE_WORKFLOW, head_branch='main', head_sha=self.code,
                   event='repository_dispatch', actor=self.bot, status='completed', conclusion='success',
                   run_attempt=1, repository=self.repo, head_repository=self.repo,
                   created_at=created.isoformat(), updated_at=(created + timedelta(minutes=3)).isoformat())
        row.update(updates)
        return row

    def _invoke(self, directory, event, client, retain, retained_id=None, ancestry=None):
        workspace = Path(directory)
        event_path = workspace / 'event.json'
        event_path.write_text(json.dumps(event))
        env = dict(retention.GENUINE_RUNTIME, GITHUB_WORKSPACE=str(workspace), GITHUB_SHA=self.code,
                   GITHUB_EVENT_NAME='repository_dispatch', GITHUB_EVENT_PATH=str(event_path),
                   GITHUB_ACTOR=self.bot['login'], GITHUB_ACTOR_ID=str(self.bot['id']),
                   GITHUB_RUN_ATTEMPT='1', RUNNER_ENVIRONMENT='github-hosted')

        def git(_repo, *args, **_kwargs):
            if args[0] == 'rev-parse':
                return 0, self.code
            if 'ls-tree' in args:
                return 0, (next(path for path in args if path.endswith(f'/{retained_id}/manifest.json'))
                           if retained_id else '')
            if 'merge-base' in args:
                if ancestry is not None:
                    ancestry.append(args[-2:])
                return int('a' * 40 in args), ''
            self.fail(args)

        with (patch.dict(os.environ, env, clear=True),
              patch('sys.argv', ['retention', '--repo', str(workspace), '--reconcile-recent']),
              patch.object(retention.archive, '_cmd', side_effect=git),
              patch('race_ai.keirin_official_nationwide_records.fetch_partial_head', return_value=self.tip),
              patch.object(retention, 'GitHubEvidenceClient', return_value=client),
              patch('race_ai.gorical.line_hold_archive.retain_prospective_origin', retain),
              redirect_stdout(StringIO())):
            return retention.main()

    def _notice(self, action='keirin-official-sp-settled'):
        return dict(action=action, repository=self.repo, sender=self.bot)

    def test_protected_settled_notice_recovers_only_the_missing_verified_origin(self):
        rows = [self._run(40), self._run(38), self._run(39, head_sha='a' * 40),
                self._run(41, head_repository={'id': 90, 'full_name': 'other/repo'}),
                self._run(42, actor=dict(self.bot, type='User')), self._run(43, run_attempt=2)]
        client = Mock(stopped_reason=None)
        client.json.side_effect = lambda path: (
            {'total_count': len(rows), 'workflow_runs': rows} if '/workflows/' in path else
            {'total_count': 1, 'jobs': [dict(name='attest', status='completed', conclusion='success',
                                            run_id=40, run_attempt=1, head_sha=self.code)]}
        )
        retain = Mock(return_value={'state': 'RETAINED_PROSPECTIVE_LINE_HOLD_ORIGIN',
                                    'written': True, 'accepted_slots': 1})
        with TemporaryDirectory() as folder:
            self.assertEqual(self._invoke(folder, self._notice(), client, retain, retained_id=38), 0)
            retain.assert_called_once_with(Path(folder), '40', expected_code_sha=self.code, client=client)

    def test_recovery_does_not_read_artifacts_from_non_settled_or_forged_notices(self):
        with TemporaryDirectory() as folder:
            for event in (self._notice('keirin-official-sp-result-ready'),
                          dict(self._notice(), sender=dict(self.bot, type='User'))):
                client, retain = Mock(), Mock()
                with self.subTest(event=event):
                    self.assertEqual(self._invoke(folder, event, client, retain), 1)
                    retain.assert_not_called()
                    client.json.assert_not_called()

    def test_only_older_origins_in_the_executing_main_lineage_can_be_recovered(self):
        older, unrelated = 'd' * 40, 'a' * 40
        rows = [self._run(44, head_sha=older), self._run(45, head_sha=unrelated)]
        client = Mock(stopped_reason=None)

        def inventory(path):
            if '/workflows/' in path:
                return {'total_count': len(rows), 'workflow_runs': rows}
            run = rows[int('/45/' in path)]
            return {'total_count': 1, 'jobs': [dict(name='attest', status='completed', conclusion='success',
                                                   run_id=run['id'], run_attempt=1, head_sha=run['head_sha'])]}

        client.json.side_effect = inventory
        retain = Mock(return_value={'state': 'RETAINED_PROSPECTIVE_LINE_HOLD_ORIGIN',
                                    'written': True, 'accepted_slots': 1})
        with TemporaryDirectory() as folder:
            compared = []
            self.assertEqual(self._invoke(folder, self._notice(), client, retain, ancestry=compared), 0)
            self.assertEqual(compared, [(older, self.code), (unrelated, self.code)])
            retain.assert_called_once_with(Path(folder), '44', expected_code_sha=older, client=client)
