from datetime import datetime, timezone
from hashlib import sha1
import json
import unittest
from unittest.mock import patch

from scripts import keirin_gorione_watch as watch


class GorioneWatchTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime.fromisoformat('2026-12-01T09:00:00+09:00').astimezone(timezone.utc)
        self.deadline = datetime.fromisoformat('2026-12-01T11:00:00+09:00')
        self.run = {'id': 11, 'status': 'completed', 'conclusion': 'success'}

    def test_next_stage_is_distinct_and_idempotent(self):
        first = watch.next_stage({}, self.now, self.deadline)
        self.assertEqual(first, watch.BASE)
        self.assertEqual(watch.next_stage({watch.BASE: self.run}, self.now, self.deadline), watch.FREEZE)

    def test_queues_or_failed_modes_do_not_repeat(self):
        for status, reason in [('queued', 'WAIT_MARKED_RUN_ACTIVE'), ('completed', 'HOLD_MARKED_RUN_FAILED')]:
            runs = {watch.BASE: dict(self.run, status=status, conclusion='failure')}
            with self.subTest(status=status), self.assertRaisesRegex(watch.sp.Hold, reason):
                watch.next_stage(runs, self.now, self.deadline)

    def test_expired_stages_cannot_trigger_new_proposals(self):
        with self.assertRaisesRegex(watch.sp.Hold, 'HOLD_INSUFFICIENT_CUTOFF_MARGIN'):
            watch.next_stage({}, self.deadline, self.deadline)

    def test_publication_and_scoring_are_separate_stages(self):
        runs = {mode: dict(self.run, id=n) for n, mode in enumerate((watch.BASE, watch.FREEZE, watch.READ), 1)}
        self.assertEqual(watch.next_stage(runs, self.now, self.deadline), watch.PUBLISH)
        runs[watch.PUBLISH] = dict(self.run, id=4)
        self.assertEqual(watch.next_stage(runs, self.deadline, self.deadline), watch.SCORE)

    def test_missing_same_day_official_index_never_reads_actions(self):
        def github(args):
            path = args[-1]
            if '/branches/' in path:
                return json.dumps({'name': watch.sp.ARCHIVE_BRANCH, 'commit': {'sha': 'a' * 40}}).encode()
            if path.endswith('/2026-12-01/index.json?ref=' + 'a' * 40):
                raise watch.sp.Hold('HOLD_GITHUB_REQUEST_FAILED')
            self.fail('The workflow must not be queried while the official index is unavailable')

        result = watch.decide(github, day='2026-12-01', now=self.now)
        self.assertEqual((result['action'], result['reason']), ('WAIT', 'WAIT_OFFICIAL_SAME_DAY_INDEX'))
        self.assertNotIn('inputs', result)

    def test_exact_forecast_run_and_sealed_coverage_gate_and_key(self):
        def metadata(*_):
            return {'id': 61, 'state': 'active', 'path': watch.WORKFLOW_PATH}

        first = {'cutoff_at': self.deadline.isoformat()}
        registry = {'cipher_sha256': '5' * 64}
        report = {'day_jst': '2026-12-01', 'forecast_races': 1, 'registered_races': 3,
                  'model_sha256': watch.BASE_SHA, 'target_result_reads_before_freeze': 0,
                  'forecast_cipher_sha256': 'b' * 64, 'source_archive_commit': 'c' * 40}
        base = dict(self.run, head_sha='d' * 40)
        with patch.object(watch, '_index', return_value=('c' * 40, '/root', registry, {'race': first}, {})), \
             patch.object(watch, '_check_cipher') as cipher, \
             patch.object(watch, '_receipt', return_value=(report, self.now)), \
             patch.object(watch, '_run_list', return_value={watch.BASE: base}), \
             patch.object(watch.sp, 'main_head', return_value='d' * 40) as head, \
             patch.object(watch.sp, 'metadata', side_effect=metadata):
            first_decision = watch.decide(None, day='2026-12-01', now=self.now)
            repeat = watch.decide(None, day='2026-12-01', now=self.now)
            head.return_value = 'e' * 40
            changed_main = watch.decide(None, day='2026-12-01', now=self.now)
        self.assertEqual(first_decision, repeat)
        self.assertEqual(first_decision['action'], watch.FREEZE)
        self.assertEqual(first_decision['inputs'], {'mode': watch.FREEZE, 'dossier_day': '2026-12-01',
                                                   'dt_r1_blind_base_run': '11'})
        self.assertEqual(cipher.call_count, 4)
        self.assertEqual(changed_main['reason'], 'HOLD_MAIN_MOVED_NO_DISPATCH')

    def test_large_contents_object_is_pinned_to_exact_raw_git_bytes(self):
        raw = b'owner sealed bytes'
        path = 'registry.sealed.json'
        head = 'a' * 40
        endpoint = f'{watch.sp.REPO_API}/contents/{path}?ref={head}'
        pin = sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()
        requests = []

        def github(args):
            requests.append(args)
            self.assertEqual(args[-1], endpoint)
            if '-H' in args:
                self.assertIn('Accept: application/vnd.github.raw+json', args)
                return raw
            return json.dumps(dict(path=path, type='file', size=len(raw), sha=pin,
                                   encoding='none', content='')).encode()

        self.assertEqual(watch._blob(github, path, head, len(raw)), raw)
        self.assertEqual(len(requests), 2)
        with self.assertRaises(watch.sp.Hold):
            watch._blob(github, path, head, len(raw) - 1)
        self.assertEqual(len(requests), 3)

    def test_ready_readback_requires_enough_time_before_actual_cutoff(self):
        runs = {watch.BASE: self.run, watch.FREEZE: dict(self.run, id=12)}
        now = self.deadline - watch.timedelta(minutes=24)
        with self.assertRaisesRegex(watch.sp.Hold, 'HOLD_INSUFFICIENT_CUTOFF_MARGIN'):
            watch.next_stage(runs, now, self.deadline)

    def test_additional_workflow_pages_include_the_marked_run(self):
        target = self.now.astimezone(watch.sp.JST).date()
        owner = {'id': watch.sp.REPO_ID, 'full_name': watch.sp.REPO}
        marked = dict(self.run, id=101, display_title=f'KEIRIN GORIONE {watch.BASE} {target}',
                      head_branch='main', path=watch.WORKFLOW_PATH, event='workflow_dispatch', workflow_id=61,
                      run_attempt=1, head_sha='a' * 40, repository=owner, head_repository=owner,
                      created_at='2026-12-01T07:00:00+09:00')
        first = {'total_count': 101, 'workflow_runs': [{'id': n} for n in range(1, 101)]}
        second = {'total_count': 101, 'workflow_runs': [marked]}
        with patch.object(watch.sp, 'metadata', side_effect=(first, second)) as metadata:
            self.assertEqual(watch._run_list(None, target.isoformat(), target, 61, self.now), {watch.BASE: marked})
        self.assertTrue(metadata.call_args.args[-1].endswith('&page=2'))


if __name__ == '__main__':
    unittest.main()
