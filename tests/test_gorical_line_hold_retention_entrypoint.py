import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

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
