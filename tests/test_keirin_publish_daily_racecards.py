from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import keirin_publish_daily_racecards as daily
from scripts import keirin_public_racecard_wake as wake


DAY = '2026-12-01'
NOW = datetime.fromisoformat('2026-12-01T03:00:00+00:00')
RACE1, RACE2, RACE3 = tuple(f'2026120128{i:02}' for i in (1, 2, 3))


def url(i):
    return f'https://keirin.kdreams.jp/test/racedetail/28202612010100{i:02}/'


def registry(*race_ids):
    return dict(day=DAY, published_at='2026-12-01T09:00:00+09:00', races=[
        {'race_id': rid, 'cutoff_at': '2026-12-01T13:00:00+09:00', 'status': 'pending'} for rid in race_ids])


def row(rid, *, line=True):
    return {'race_id': rid, 'cutoff_at': '2026-12-01T10:00:00+09:00', 'generated_at': NOW.isoformat(),
            'models': {arm: {'trifecta': ['1-2-3'], 'exacta': ['1-2']} if line or arm != 'b' else
                       {'trifecta': [], 'exacta': []} for arm in daily.ARMS}}


class PublicRacecardWakeTest(unittest.TestCase):
    def test_only_current_authenticated_official_display_wakes_forecast(self):
        official = wake.official
        repo = {'id': official.REPO_ID}
        run = {'id': 123, 'workflow_id': 456, 'head_branch': 'main', 'path': official.WORKFLOW_PATH,
               'head_sha': 'a' * 40, 'run_attempt': 1, 'event': 'schedule', 'conclusion': 'success',
               'status': 'completed', 'repository': repo, 'head_repository': repo,
               'created_at': '2026-12-01T01:00:00Z', 'updated_at': '2026-12-01T02:00:00Z'}
        common = {'run_id': 123, 'run_attempt': 1, 'head_sha': 'a' * 40,
                  'status': 'completed', 'conclusion': 'success'}
        captured = dict(common, name=official.CAPTURE_JOB, started_at='2026-12-01T01:05:00Z',
                        completed_at='2026-12-01T01:20:00Z')
        published = dict(common, name=official.PUBLISH_JOB, started_at='2026-12-01T01:21:00Z',
                         completed_at='2026-12-01T01:44:00Z')
        signal = {'action': 'completed', 'workflow_run': run}
        proof = {'day_jst': DAY, 'state': 'EXISTING_NATIONWIDE_DISPLAY_REUSED',
                 'provider_requests': 0, 'source_requests': 0}
        with patch.object(official, 'active_workflow', return_value=456), \
                patch.object(official, 'metadata', side_effect=[run, {'total_count': 2, 'jobs': [captured, published]}]), \
                patch.object(official, 'safe_job_report', return_value=proof) as verify:
            self.assertEqual(wake.verify_publication(Mock(), signal, NOW), DAY)
            self.assertEqual(verify.call_args.args[3:5], ('display', 'summary.json'))
        for invalid_jobs, invalid_proof in (([captured], proof), ([captured, dict(published, run_attempt=2)], proof),
                                            ([captured, published], dict(proof, day_jst='2026-11-30'))):
            with patch.object(official, 'active_workflow', return_value=456), \
                    patch.object(official, 'metadata', side_effect=[run, {'total_count': len(invalid_jobs),
                                                                         'jobs': invalid_jobs}]), \
                    patch.object(official, 'safe_job_report', return_value=invalid_proof):
                with self.assertRaises(official.Hold):
                    wake.verify_publication(Mock(), signal, NOW)

    def test_one_request_per_registry_and_no_overlap_with_a_public_writer(self):
        request = wake.request_key(DAY, (RACE2, RACE1))
        self.assertEqual(request, wake.request_key(DAY, (RACE1, RACE2)))
        self.assertNotEqual(request, wake.request_key(DAY, (RACE1, RACE3)))
        bot_run = {'status': 'completed', 'display_title': wake.RUN_TITLE + request, 'updated_at': '2026-12-01T02:00:00Z'}
        unrelated = dict(bot_run, display_title='Other public run')
        self.assertTrue(wake.dispatch_needed([unrelated], request, NOW))
        for outcome in ('failure', 'success', 'cancelled'):
            self.assertTrue(wake.dispatch_needed([dict(bot_run, conclusion=outcome)], request, NOW))
        self.assertFalse(wake.dispatch_needed([bot_run, bot_run], request, NOW))
        self.assertFalse(wake.dispatch_needed([dict(bot_run, updated_at=NOW.isoformat())], request, NOW))
        self.assertFalse(wake.dispatch_needed([dict(unrelated, status='queued')], request, NOW))
        self.assertFalse(wake.dispatch_needed([dict(unrelated, status='action_required')], request, NOW))


class DailyRacecardTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = lambda: NOW
        self.repo = self.root / 'repo'
        self.store = Mock()
        self.public_results = Mock()
        self.public_results.read_public.return_value = None
        self.producer = SimpleNamespace(prepare=Mock(), prepare_contests=Mock(), checked=lambda value: value)

    def capture(self, registry_packet, *, previous=None, fetch=None):
        raw = json.dumps(registry_packet).encode()
        return daily.capture_and_publish(
            self.repo, DAY, raw, registry_packet, json.dumps(previous).encode() if previous else None, self.root,
            self.store, self.public_results, self.producer, self.root / 'weights', fetch=fetch or Mock(), now=self.now)

    def test_canonical_runtime_separates_public_probe_and_protected_capture(self):
        public_job = 'publish-public-site-results'
        private_job = 'publish-protected-daily-racecards'
        odds_job = 'publish-public-site-measurements'
        for operation, job, event, actor, overrides, expected in (
            ('probe', public_job, 'schedule', '1', {}, True),
            ('probe', public_job, 'workflow_dispatch', '1', {}, True),
            ('probe', public_job, 'repository_dispatch', '41898282', {}, True),
            ('probe', public_job, 'repository_dispatch', '1', {}, False),
            ('probe', public_job, 'pull_request', '1', {}, False),
            ('probe', private_job, 'schedule', '1', {}, False),
            ('capture', private_job, 'schedule', '1', {}, True),
            ('capture', private_job, 'workflow_dispatch', '1', {}, True),
            ('capture', private_job, 'repository_dispatch', '41898282', {}, False),
            ('capture', private_job, 'pull_request', '1', {}, False),
            ('capture', public_job, 'schedule', '1', {}, False),
            ('capture', private_job, 'schedule', '1', {'GITHUB_REPOSITORY_ID': '1'}, False),
            ('capture', private_job, 'schedule', '1', {'GITHUB_REPOSITORY': 'fork/RACE-AI'}, False),
            ('capture', private_job, 'schedule', '1', {'GITHUB_REF': 'refs/heads/feature'}, False),
            ('capture', private_job, 'schedule', '1', {'GITHUB_WORKFLOW_REF': 'other'}, False),
            ('capture', private_job, 'schedule', '1', {'GITHUB_WORKSPACE': '/other'}, False),
            ('odds', odds_job, 'schedule', '1', {}, True),
            ('odds', odds_job, 'workflow_dispatch', '1', {}, True),
            ('odds', odds_job, 'repository_dispatch', '41898282', {}, True),
            ('odds', odds_job, 'repository_dispatch', '1', {}, False),
            ('odds', odds_job, 'pull_request', '1', {}, False),
            ('odds', public_job, 'schedule', '1', {}, False),
            ('odds', private_job, 'schedule', '1', {}, False),
            ('capture', odds_job, 'schedule', '1', {}, False),
            ('unexpected', odds_job, 'schedule', '1', {}, False),
        ):
            env = {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': daily.REPO, 'GITHUB_REPOSITORY_ID': '1416489937',
                   'GITHUB_REF': 'refs/heads/main', 'GITHUB_WORKFLOW_REF': f'{daily.REPO}/{daily.WORKFLOW}@refs/heads/main',
                   'GITHUB_JOB': job, 'GITHUB_WORKSPACE': str(self.repo), 'GITHUB_SHA': 'commit',
                   'GITHUB_EVENT_NAME': event, 'GITHUB_ACTOR_ID': actor}
            env.update(overrides)
            self.store.run.return_value = b'commit\n'
            with self.subTest(operation=operation, job=job, event=event, actor=actor, overrides=overrides):
                if expected:
                    daily.gh_runtime(env, self.repo, self.store, operation=operation)
                    with self.assertRaisesRegex(ValueError, 'DAILY_RACECARD_CHECKOUT'):
                        daily.gh_runtime({**env, 'GITHUB_SHA': 'other-commit'}, self.repo, self.store, operation=operation)
                else:
                    with self.assertRaisesRegex(ValueError, 'DAILY_RACECARD_CANONICAL_RUNTIME'):
                        daily.gh_runtime(env, self.repo, self.store, operation=operation)

    def test_current_keeps_prior_coverage_and_does_not_read_provider(self):
        fetch = Mock()
        result = self.capture(registry(RACE1, RACE2), previous={'day': DAY, 'races': [row(RACE1), row(RACE2, line=False)]},
                              fetch=fetch)
        self.assertEqual(result['state'], 'CURRENT')
        self.assertEqual(result['arm_counts'], {'a': 2, 'b': 1, 'dt-r1': 2, 'gorione': 2})
        self.assertEqual(result['exacta_arm_counts']['b'], 1)
        self.assertEqual(result['postcutoff_races'], 2)
        fetch.assert_not_called()
        self.public_results.head.assert_not_called()

    def test_future_contested_b_is_collected_even_when_all_racecards_are_already_saved(self):
        packet = registry(RACE1, RACE2)
        cutoff = packet['races'][1]['cutoff_at']
        incomplete = dict(row(RACE2, line=False), cutoff_at=cutoff, starter_cars=[1,2,3,4,5])
        previous = {'day': DAY, 'races': [row(RACE1), incomplete]}
        state = {'forecasts': packet, 'research': None, 'references': None, 'updates': None}
        cases = [dict(race_id=RACE2)]
        self.producer.prepare_contests.return_value = (cases, {}, [])
        self.store.read_previous.return_value = None
        fetch = Mock(return_value=b'future card')
        with (patch('race_ai.keirin_public_forecast_updates.day_state', return_value=('public-head', state)),
              patch('race_ai.keirin_public_forecast_updates.publish', return_value={
                  'state':'PUBLIC_FORECAST_UPDATES_WRITTEN','changed_races':1,'commit':'case-sha',
                  'read_back_before_cutoff':True}) as publish,
              patch.object(daily.results, 'discover_missing_links', return_value={RACE2: url(2)}) as discover,
              patch.object(daily.public, '_commit_projection', return_value=('receipt-sha', b'receipt')) as receipt,
              patch.object(daily.public, '_push_projection'),
              patch.object(daily.public, '_append_candidates') as append):
            result = self.capture(packet, previous=previous, fetch=fetch)
        self.assertEqual(result['published_races'], 2)
        self.assertEqual(result['contested_b_saved'], 1)
        self.assertEqual(publish.call_args.args[1]['races'], cases)
        self.assertEqual(discover.call_args.args[1], {RACE2})
        fetch.assert_called_once_with(url(2))
        self.assertEqual(receipt.call_args.args[2], f'measurements/contest-capture-{DAY}.json')
        self.assertEqual(receipt.call_args.args[3]['races'][0]['attempts'], 1)
        self.producer.prepare.assert_not_called()
        append.assert_not_called()

    def test_scheduled_rechecks_obey_persisted_interval_and_attempt_limit(self):
        target = {RACE2: row(RACE2, line=False)}
        def received(attempts, minutes):
            return json.dumps(dict(schema=daily.CONTEST_CAPTURE_SCHEMA, day=DAY, races=[
                dict(race_id=RACE2, attempts=attempts, attempted_at=(NOW-timedelta(minutes=minutes)).isoformat())
            ])).encode()
        for attempts, minutes, expected in [(1, 14, {}), (1, 15, target), (2, 30, {})]:
            self.store.read_previous.return_value = received(attempts, minutes)
            self.assertEqual(daily._contest_rechecks(self.store, 'head', DAY, target, NOW, reserve=False), expected)

    def test_paused_source_does_not_discover_or_request_entries(self):
        self.public_results.read_public.return_value = b'{"status":403,"retry_at":null}'
        fetch = Mock()
        result = self.capture(registry(RACE1), fetch=fetch)
        self.assertEqual(result['state'], 'PROVIDER_PAUSED')
        fetch.assert_not_called()
        self.producer.prepare.assert_not_called()

    def test_denial_is_saved_and_stops_after_the_first_request(self):
        denied = daily.capture.SourceCaptureError('denied', http_status=429, retry_after='1800')
        fetch = Mock(side_effect=denied)
        self.public_results.head.return_value = 'results-before'
        self.public_results.commit.return_value = 'pause-sha'
        expected = b'{"retry_at": "2026-12-01T03:30:00+00:00", "status": 429}\n'
        self.public_results.read_public.side_effect = [None, None, expected]
        with patch.object(daily.results, 'discover_missing_links', return_value={RACE1: url(1), RACE2: url(2)}):
            result = self.capture(registry(RACE1, RACE2), fetch=fetch)
        fetch.assert_called_once_with(url(1))
        self.public_results.commit.assert_called_once_with({daily.PAUSE_PATH: expected}, 'results-before')
        self.public_results.push.assert_called_once_with('pause-sha', 'results-before')
        self.assertEqual(result['state'], 'PROVIDER_PAUSED')
        self.producer.prepare.assert_not_called()

    def test_receipt_uses_verified_roster_and_true_capture_time_then_counts_pinned_append(self):
        packet = registry(RACE1, RACE2)
        roster = {'schema': 'KEIRIN_PUBLIC_RESULT_ROSTER_V1', 'date': DAY, 'generated_at': NOW.isoformat(),
                  'forecast_asset_sha256': sha256(json.dumps(packet).encode()).hexdigest(),
                  'races': [{'race_id': RACE2, 'date': DAY, 'venue': 'test', 'race_no': 2, 'source_url': url(2),
                             'published_cutoff_at': packet['races'][1]['cutoff_at'],
                             'observed_riders': [{'number': car} for car in (1, 2, 3)]}]}
        roster_raw = json.dumps(roster).encode()
        self.public_results.read_public.side_effect = [None, roster_raw]

        def prepare(_repo, _registry, verified, root, _weights, *, race_ids, now):
            self.assertEqual(verified, roster_raw)
            self.assertEqual(race_ids, {RACE2})
            observed = json.loads((root / 'cards-observed.json').read_bytes())
            self.assertEqual([entry['race_id'] for entry in observed], [RACE2])
            receipt = observed[0]['kdreams_receipt']
            self.assertEqual(receipt['captured_at'], now().isoformat())
            self.assertEqual((root / 'raw' / (receipt['bytes_sha256'] + '.html')).read_bytes(), b'verified entry')
            return {'day': DAY, 'races': [row(RACE2, line=False)]}, {'projected': 1}

        self.producer.prepare.side_effect = prepare
        self.store.read_previous.return_value = json.dumps({'day': DAY, 'races': [row(RACE1), row(RACE2, line=False)]}).encode()
        fetch = Mock(return_value=b'verified entry')
        with (patch.object(daily.results, 'discover_missing_links') as discover,
              patch.object(daily.public, '_append_candidates', return_value={'commit': 'new-sha', 'state': 'UPDATED'})):
            result = self.capture(packet, previous={'day': DAY, 'races': [row(RACE1)]}, fetch=fetch)
        fetch.assert_called_once_with(url(2))
        discover.assert_not_called()
        self.store.read_previous.assert_called_once_with('new-sha', f'{daily.LANE}/{DAY}.json')
        self.assertEqual(result['arm_counts'], {'a': 2, 'b': 1, 'dt-r1': 2, 'gorione': 2})

    def test_missing_link_uses_current_registry_and_404_does_not_hide_later_races(self):
        fetch = Mock(side_effect=[daily.capture.SourceCaptureError('not ready', http_status=404), b'entry 2'])
        with patch.object(daily.results, 'discover_missing_links', return_value={RACE1: url(1), RACE2: url(2)}) as discover:
            count, status = daily.capture_cards(DAY, {RACE1: None, RACE2: None}, {}, self.root, fetch, now=self.now,
                                                can_fetch=lambda: True)
        self.assertEqual((count, status), (1, None))
        self.assertEqual(discover.call_args.args[:2], (DAY, {RACE1, RACE2}))
        self.assertEqual([entry['race_id'] for entry in json.loads((self.root / 'cards-observed.json').read_bytes())], [RACE2])

    def test_never_fetch_result_query_or_unregistered_id(self):
        fetch = Mock()
        with self.assertRaisesRegex(ValueError, 'DAILY_RACECARD_PLAIN_ENTRY_URL'):
            daily.capture_cards(DAY, {RACE1: None}, {RACE1: url(1) + '?pageType=result'},
                                self.root, fetch, now=self.now, can_fetch=lambda: True)
        fetch.assert_not_called()

    def test_japan_midnight_sweep_is_for_previous_race_day(self):
        point = datetime(2026, 12, 1, 15, 25, tzinfo=timezone.utc)
        self.assertEqual(daily.race_day(point), DAY)
        self.assertEqual(daily.race_day(point.replace(hour=16)), '2026-12-02')


if __name__ == '__main__':
    unittest.main()
