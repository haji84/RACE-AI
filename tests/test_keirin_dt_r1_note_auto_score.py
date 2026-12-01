import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from scripts import keirin_dt_r1_note_auto_score as auto


DAY = '2026-12-01'
PRODUCER = '46515175482@1'
NOW = datetime(2026, 12, 1, 14, tzinfo=timezone.utc)
PIN = 'a' * 40
ROSTER_AND_RESULT = ('b' * 40, 'c' * 40)
REPO = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}


class AutomaticNoteScoreTests(unittest.TestCase):
    def test_only_real_main_public_result_runs_wake_the_protected_score(self):
        workflow = {'id': 123, 'event': 'schedule', 'path': '.github/workflows/keirin-public-site-results.yml',
                    'conclusion': 'success', 'status': 'completed', 'head_branch': 'main',
                    'head_repository': REPO, 'repository': REPO, 'head_sha': PIN}
        self.assertEqual(auto.source_run({'action': 'completed', 'workflow_run': workflow}), 123)
        for override in ({'event': 'pull_request'}, {'head_branch': 'fork'}, {'head_repository': {}},
                         {'status': 'in_progress'}, {'conclusion': 'failure'}, {'path': 'different.yml'},
                         {'event': 'repository_dispatch', 'actor': {'id': 5}}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                auto.source_run({'action': 'completed', 'workflow_run': {**workflow, **override}})

    def test_enrollment_uses_explicit_run_attempt_and_active_day(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'registry.json'
            path.write_text(json.dumps({'2026-11-30': '8@1', DAY: PRODUCER, '2026-12-02': '9@1'}))
            self.assertEqual(auto.enrolled(path, NOW), [(DAY, PRODUCER), ('2026-11-30', '8@1')])
            path.write_text(json.dumps({DAY: '46515175482'}))
            with self.assertRaises(ValueError):
                auto.enrolled(path, NOW)

    def test_observer_reads_one_frozen_snapshot_then_skips_same_inputs(self):
        store = Mock()
        store.head.return_value = '8' * 40
        store.read_previous.return_value = json.dumps({'schema': auto.SCHEMA, 'day_jst': DAY,
            'producer': PRODUCER, 'result_blobs': list(ROSTER_AND_RESULT)}).encode()
        replay = Mock(side_effect=AssertionError('already scored'))
        report = auto.score_snapshot(store, day=DAY, producer=PRODUCER, pin=PIN, blobs=ROSTER_AND_RESULT,
                                    parent_run_id=123, replay=replay)
        self.assertEqual(report['state'], 'DT_R1_NOTE_AUTO_SCORE_UNCHANGED')
        replay.assert_not_called()
        store.push.assert_not_called()

    def test_snapshot_pins_only_tree_metadata_before_original_readback(self):
        tree = (f'100644 blob {ROSTER_AND_RESULT[1]}\tresults/{DAY}.json\n'
                f'100644 blob {ROSTER_AND_RESULT[0]}\trosters/{DAY}.json')
        with patch.object(auto.git, '_cmd', side_effect=[(0, ''), (0, PIN), (0, tree)]) as git:
            self.assertEqual(auto._snapshot(Path('/tmp/unused'), [(DAY, PRODUCER)]), (PIN, {DAY: ROSTER_AND_RESULT}))
        self.assertIn('--filter=blob:none', git.call_args_list[0].args)
        self.assertIn('ls-tree', git.call_args_list[2].args)

    def test_new_snapshot_reuses_protected_replay_and_retains_only_aggregates(self):
        store = Mock()
        store.head.return_value = '8' * 40
        store.read_previous.return_value = None
        replay = Mock(return_value={'schema': 'DT_R1_NOTE_SETTLEMENT_V1', 'day_jst': DAY,
            'state': 'DT_R1_NOTE_ORIGINALS_SCORED', 'producer_run_id': '46515175482',
            'producer_run_attempt': 1, 'result_snapshot_commit': PIN, 'archive_commit': 'e' * 40,
            'result_snapshot_sha256': '1' * 64, 'roster_snapshot_sha256': '2' * 64,
            'origin_cipher_set_sha256': '3' * 64, 'reader_code_commit': 'f' * 40, 'reader_run_id': '456',
            'model_sha256': '4' * 64, 'provider_source_requests': 0, 'state_writes': 0,
            'result_snapshot_read': True, 'target_result_reads_before_readback': 0,
            'production_promoted': False, 'readback_forecasts': 83, 'metrics': {'common_scorable': 76,
                'trifecta': {'1': {'hits': 10}}, 'exacta': {'1': {'hits': 16}},
                'adaptive_trifecta': {'hits': 23, 'scored_points': 350},
                'result_states': {'matched': 76, 'missing': 6, 'pending': 1}, 'raw': ['discard']}})
        publish = Mock(return_value='d' * 40)
        result = auto.score_snapshot(store, day=DAY, producer=PRODUCER, pin=PIN, blobs=ROSTER_AND_RESULT,
                                    parent_run_id=123, replay=replay, publish=publish)
        replay.assert_called_once_with(DAY, PRODUCER, PIN)
        _, path, record = publish.call_args.args
        self.assertEqual(path, 'measurements/dt-r1-note-score-2026-12-01.json')
        self.assertEqual((record['matched'], record['trifecta_one_hits'], record['exacta_one_hits']), (76, 10, 16))
        self.assertNotIn('raw', json.dumps(record))
        self.assertEqual(result['published_commit'], 'd' * 40)
        self.assertEqual(record['result_states']['missing'], 6)

    def test_pin_drift_cannot_be_published(self):
        store = Mock()
        store.head.return_value = '8' * 40
        store.read_previous.return_value = None
        publish = Mock()
        with self.assertRaises(ValueError):
            auto.score_snapshot(store, day=DAY, producer=PRODUCER, pin=PIN, blobs=ROSTER_AND_RESULT,
                parent_run_id=123, replay=lambda *args: {'result_snapshot_commit': 'e' * 40}, publish=publish)
        publish.assert_not_called()


if __name__ == '__main__':
    unittest.main()
