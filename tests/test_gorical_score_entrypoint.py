from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import keirin_gorical_score as score
from race_ai.gorical.pace_archive import FUTURE_MIN_DAYS
from race_ai.gorical.pace_calibration import EVALUATION_MIN_RACES
from research.chatgpt_dt_r1.policy import digest
from tests.test_gorical_pace_trial import REGISTERED
from tests.test_gorical_score_workflow import BOT, BOT_ID, HEAD, MATCHED_REVIEW_CRON, NIGHTLY_ACTION, RUN, early_notice, notice


NOW = datetime(2026, 12, 2, 4, tzinfo=timezone.utc)
WRITER_STARTED = NOW - timedelta(minutes=12)
RESULT_OBSERVED = NOW - timedelta(minutes=7)


class GoricalScoreEntrypointTests(unittest.TestCase):
    def test_editorial_reconciliation_uses_the_authenticated_result_day_and_index(self):
        day = '2026-11-30'
        notice = early_notice(day=day)
        result = dict(evidence_sha256='c' * 64, producer_run_id=str(RUN), producer_commit=HEAD,
                      observed_at=RESULT_OBSERVED.isoformat())
        with (patch.object(score.official, 'discover_days_at', return_value=[day]),
              patch.object(score, '_publish_editorial_results_plan', create=True) as reconcile):
            rejected = self.run_entrypoint(notice, archive_day=day, archive_results={'race': [result]},
                                           cipher_error=ValueError('fixture digest mismatch'))
            self.assertEqual(rejected.result, 2)
            reconcile.assert_not_called()

            run = self.run_entrypoint(notice, archive_day=day, archive_results={'race': [result]})
            self.assertEqual(run.result, 0, run.error)
            self.assertEqual(reconcile.call_args.args[1:], ('a' * 40, (day,)))
            self.assertEqual(reconcile.call_args.kwargs['result_race'], 'race')

    def test_editorial_reconciliation_runs_on_the_nightly_route_and_an_explicit_recovery_day(self):
        with patch.object(score, '_publish_editorial_results_plan', create=True) as reconcile:
            nightly = self.run_entrypoint({'schedule': MATCHED_REVIEW_CRON}, GITHUB_EVENT_NAME='schedule')
            self.assertEqual(nightly.result, 0, nightly.error)
            self.assertEqual(reconcile.call_args.args[1:], ('a' * 40, score._recent_days(NOW)))
            nightly.settle.assert_not_called()
            reconcile.reset_mock()

            generic = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_dispatch')
            self.assertEqual(generic.result, 0, generic.error)
            reconcile.assert_not_called()
            day = '2026-12-01'
            recovered = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY=day)
            self.assertEqual(recovered.result, 0, recovered.error)
            self.assertEqual(reconcile.call_args.args[1:], ('a' * 40, (day,)))

    def test_editorial_plan_only_admits_a_notice_for_a_registered_race(self):
        from race_ai.gorical import editorial_winner as winner

        with TemporaryDirectory() as temp:
            output = Path(temp) / 'plan'
            with patch.dict(os.environ, GITHUB_JOB='official-score', GITHUB_OUTPUT=str(output)):
                params = (Path(temp), 'a' * 40, (winner.DAY,))
                score._publish_editorial_results_plan(*params, result_race='202612068611')
                self.assertFalse(output.exists())
                score._publish_editorial_results_plan(*params, result_race=winner.RACE_ID)
                marker, packet = output.read_text().strip().split('=', 1)
        self.assertEqual(marker, 'editorial_result_plan')
        self.assertEqual(json.loads(packet), {'official_index_commit': 'a' * 40, 'days': [winner.DAY]})

    def test_editorial_job_accepts_only_a_pinned_plan_and_protected_runtime(self):
        from scripts import keirin_gorical_reconcile_editorial as editorial

        plan = {'official_index_commit': 'a' * 40, 'days': ['2026-12-01', '2026-12-02']}
        self.assertEqual(editorial.checked_plan(json.dumps(plan), now=NOW), plan)
        for untrusted in (dict(plan, private='bad'), dict(plan, days=['2099-01-01']),
                          dict(plan, days=['2026-12-01'] * 2), dict(plan, official_index_commit='main')):
            with self.subTest(untrusted=untrusted), self.assertRaises(ValueError):
                editorial.checked_plan(json.dumps(untrusted), now=NOW)
        with (TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True), redirect_stdout(StringIO()),
              patch.object(editorial, 'reconcile_editorial_results') as reconcile):
            self.assertEqual(editorial.main(['--repo', temp]), 1)
            reconcile.assert_not_called()

    def test_completed_result_observer_can_review_exactly_when_preregistered_window_closes(self):
        at = datetime(2026, 12, 9, 15, 19, tzinfo=timezone.utc)
        repository = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
        observer = dict(id=RUN, path='.github/workflows/keirin-result-live.yml', head_sha=HEAD, head_branch='main',
                        event='schedule', run_attempt=1, status='completed', conclusion='failure',
                        repository=repository, head_repository=repository)
        payload = dict(action='completed', workflow_run=observer)
        settings = dict(GITHUB_EVENT_NAME='workflow_run', GITHUB_JOB='matched-result-review',
                        GORICAL_RESULT_COMPLETION_RUN_ID=str(RUN), GORICAL_RESULT_COMPLETION_HEAD_SHA=HEAD,
                        GORICAL_RESULT_WRITER_WINDOW=json.dumps(dict(
                            started_at=(at - timedelta(minutes=8)).isoformat(),
                            completed_at=at.isoformat())))
        with patch.object(score, '_review_matched_period', return_value={'state': 'retained-fixture'}) as review:
            open_run = self.run_entrypoint(payload, at=at - timedelta(seconds=1), **settings)
            self.assertEqual(open_run.result, 0)
            self.assertTrue(open_run.intact)
            open_run.fetch.assert_not_called()
            review.assert_not_called()

            after_fetch = at + timedelta(seconds=10)
            closed = self.run_entrypoint(payload, at=at, after_fetch_at=after_fetch, **settings)
            self.assertEqual(closed.result, 0, closed.error)
            self.assertEqual(json.loads(closed.output)['matched_comparison_review']['state'], 'retained-fixture')
            self.assertEqual(review.call_args.args[1:], ('a' * 40, HEAD, b'fixture-private', after_fetch))
            closed.settle.assert_not_called()
            self.assertEqual(closed.outputs, '')

            for run, flags in (
                (dict(observer, event='workflow_dispatch', actor={'login': 'owner', 'id': 2, 'type': 'User'}), {}),
                (dict(observer, event='workflow_dispatch', actor={'login': BOT, 'id': BOT_ID, 'type': 'Bot'}), {}),
                (dict(observer, run_attempt=2), {}), (dict(observer, path='.github/workflows/fake.yml'), {}),
                (dict(observer, head_repository={'id': 99, 'full_name': 'other/fork'}), {}),
                (observer, {'GORICAL_RESULT_WRITER_WINDOW': ''}),
                (observer, {'GORICAL_RESULT_WRITER_WINDOW': json.dumps(dict(started_at=at.isoformat(),
                    completed_at=(at + timedelta(seconds=1)).isoformat()))}),
                (observer, {'GORICAL_RESULT_WRITER_WINDOW': json.dumps(dict(
                    started_at=(at - timedelta(minutes=8)).isoformat(),
                    completed_at=(at - timedelta(seconds=1)).isoformat()))}),
                (observer, {'GORICAL_RESULT_COMPLETION_RUN_ID': '1'}),
            ):
                with self.subTest(run=run, flags=flags):
                    rejected = self.run_entrypoint(dict(payload, workflow_run=run), at=at, **(settings | flags))
                    self.assertEqual(rejected.result, 2)
                    self.assertTrue(rejected.intact)
                    rejected.fetch.assert_not_called()
            self.assertEqual(review.call_count, 1)

    def test_observer_planner_only_suppresses_verified_covered_scope_or_absent_results(self):
        at = datetime(2026, 12, 9, 15, 19, tzinfo=timezone.utc)
        with (TemporaryDirectory() as temp, patch.object(score, '_verify_matched_observer') as verify,
              patch.object(score, 'period_review_scope', side_effect=('retained', 'absent', 'pending', 'new')) as scope,
              patch.object(score, 'read_matched_period_review',
                           side_effect=({'saved': True}, None, OSError('fixture archive read held'), None)) as saved,
              patch.object(score.official, 'RecordStore') as store):
            path = Path(temp) / 'output'
            with patch.dict(os.environ, GITHUB_OUTPUT=str(path), GITHUB_EVENT_NAME='workflow_run',
                            GORICAL_MATCHED_OBSERVER_SIGNAL='true'):
                score._plan_matched_observer_review('.', 'index', at - timedelta(seconds=1))
                scope.assert_not_called()
                verify.assert_not_called()
                score._plan_matched_observer_review('.', 'index', at)
                store.assert_not_called()
                self.assertEqual(path.read_text(), 'matched_observer_review=false\n')
                path.unlink()
                store.return_value.index = {'results': {}}
                score._plan_matched_observer_review('.', 'index', at)
                self.assertEqual(path.read_text(), 'matched_observer_review=false\n')
                path.unlink()
                with redirect_stdout(StringIO()) as output:
                    score._plan_matched_observer_review('.', 'index', at)
                self.assertIn('HELD_MATCHED_OBSERVER_REVIEW_PLAN', output.getvalue())
                self.assertFalse(path.exists())
                store.return_value.index = {'results': {'official': [{'source': 'fixture'}]}}
                score._plan_matched_observer_review('.', 'index', at)
            self.assertEqual(path.read_text(), 'matched_observer_review=true\n')
            self.assertEqual([call.args[-1] for call in saved.call_args_list], ['retained', 'absent', 'pending', 'new'])
            self.assertTrue(all(call.args[1] == '2026-12-09' for call in store.call_args_list))

    def test_observer_plan_written_before_daily_score_cas_can_fail(self):
        at = datetime(2026, 12, 9, 15, 19, tzinfo=timezone.utc)
        with (patch.object(score, '_verify_matched_observer'), patch.object(score, 'period_review_scope'),
              patch.object(score, 'read_matched_period_review', return_value=None)):
            run = self.run_entrypoint({}, at=at, GITHUB_EVENT_NAME='workflow_run',
                GORICAL_MATCHED_OBSERVER_SIGNAL='true', archive_results={'official': [{'source': 'fixture'}]},
                score_counts={'verified_originals': 1, 'result_revisions_in_index': 1},
                append_error=ValueError('daily CAS moved'))
        run.append.assert_called_once()
        self.assertEqual(run.result, 2)
        self.assertEqual(run.outputs, 'matched_observer_review=true\n')

    def test_closed_matched_comparison_wakes_from_an_authenticated_registered_result_after_0019(self):
        closes = datetime(2026, 12, 9, 15, 19, tzinfo=timezone.utc)
        day = '2026-12-09'
        result = early_notice(day=day)
        payload = result['client_payload']
        revision = dict(evidence_sha256=payload['result_sha256'], producer_run_id=str(RUN), producer_commit=HEAD,
                        observed_at=(closes - timedelta(minutes=1)).isoformat())
        window = json.dumps(dict(started_at=(closes - timedelta(minutes=6)).isoformat(), completed_at=None))
        archive = dict(archive_day=day, archive_results={'slot': [revision]}, GORICAL_RESULT_WRITER_WINDOW=window)
        matched_mode = dict(GITHUB_JOB='matched-result-review')
        with (patch.object(score, 'period_review_scope', return_value='fixed-scope'),
              patch.object(score, 'read_matched_period_review', return_value=None) as stored,
              patch.object(score, '_publish_ordered_result_review'),
              patch.object(score, '_log_ordered_mc_review') as ordered,
              patch.object(score, '_review_matched_period', return_value={'state': 'fixture-matched-reviewed'}) as evaluate):
            open_parent = self.run_entrypoint(result, at=closes - timedelta(seconds=1), **archive)
            self.assertEqual(open_parent.result, 0, open_parent.error)
            self.assertNotIn('matched_observer_review=', open_parent.outputs)
            open_child = self.run_entrypoint(result, at=closes - timedelta(seconds=1), **archive, **matched_mode)
            self.assertEqual(open_child.result, 2)
            open_child.fetch.assert_not_called()
            stored.assert_not_called()

            malformed_parent = self.run_entrypoint(result, at=closes, **(archive | {'archive_results': {}}))
            self.assertEqual(malformed_parent.result, 2)
            self.assertNotIn('matched_observer_review=', malformed_parent.outputs)
            stored.assert_not_called()
            evaluate.assert_not_called()

            parent = self.run_entrypoint(result, at=closes, **archive)
            self.assertEqual(parent.result, 0, parent.error)
            self.assertIn('matched_observer_review=true\n', parent.outputs)
            parent.read_cipher.assert_called_once_with(revision)
            stored.return_value = {'evidence_sha256': 'b' * 64}
            duplicate = self.run_entrypoint(result, at=closes, **archive)
            self.assertNotIn('matched_observer_review=true\n', duplicate.outputs)

            wrong_day = self.run_entrypoint(early_notice(day='2026-12-02'), at=closes, **archive, **matched_mode)
            self.assertEqual(wrong_day.result, 2)
            wrong_day.fetch.assert_not_called()
            bad_archive = self.run_entrypoint(result, at=closes, **(archive | {'archive_results': {}}), **matched_mode)
            self.assertEqual(bad_archive.result, 2)
            evaluate.assert_not_called()

            child = self.run_entrypoint(result, at=closes, **archive, **matched_mode)
            self.assertEqual(child.result, 0, child.error)
            child.read_cipher.assert_called_once_with(revision)
            child.settle.assert_not_called()
            evaluate.assert_called_once()
            self.assertEqual(evaluate.call_args.args[1:4], ('a' * 40, HEAD, b'fixture-private'))
            ordered.assert_not_called()
            rows = list(map(json.loads, child.output.splitlines()))
            self.assertEqual(rows[-1]['matched_comparison_review']['state'], 'fixture-matched-reviewed')

    def test_new_matched_notice_waits_for_the_registered_final_days_official_result(self):
        at = datetime(2026, 12, 9, 15, 22, tzinfo=timezone.utc)
        notice = early_notice(day='2026-12-03')['client_payload']
        with (TemporaryDirectory() as directory,
              patch.object(score, 'period_review_scope', return_value='fixed-scope'),
              patch.object(score, 'read_matched_period_review', return_value=None),
              patch.object(score.official, 'RecordStore') as store,
              patch.dict(os.environ, GITHUB_EVENT_NAME='repository_dispatch',
                         GITHUB_OUTPUT=str(Path(directory) / 'output'))):
            path = Path(os.environ['GITHUB_OUTPUT'])
            store.return_value.index = {'results': {}}
            score._plan_matched_observer_review(Path('.'), 'index', at, result_notice=notice)
            store.assert_called_once_with(Path('.'), '2026-12-09', index_commit='index')
            self.assertEqual(path.read_text(), 'matched_observer_review=false\n')
            store.return_value.index = {'results': {'slot': ['retained-result']}}
            score._plan_matched_observer_review(Path('.'), 'index', at, result_notice=notice)
            self.assertTrue(path.read_text().endswith('matched_observer_review=true\n'))

    def test_ordered_result_review_requires_an_enrolled_date_after_jst_close(self):
        closes = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)
        enrolled = early_notice(day='2026-12-09')['client_payload']
        for at, payload in ((closes - timedelta(seconds=1), enrolled), (closes, None),
                            (closes, dict(enrolled, day='2026-12-10')),
                            (closes, dict(enrolled, day='2026-12-02'))):
            with self.subTest(at=at, payload=payload), patch.object(score, 'ordered_mc_review_scope') as scope:
                score._publish_ordered_result_review('repo', 'index', b'private', payload, at)
                scope.assert_not_called()

        with (TemporaryDirectory() as temp, patch.object(score, 'ordered_mc_review_scope', return_value='scope'),
              patch.object(score, 'read_ordered_mc_review', side_effect=(None, {'retained': True})) as readback):
            path = Path(temp) / 'output'
            with patch.dict(os.environ, {'GITHUB_OUTPUT': str(path)}):
                score._publish_ordered_result_review('repo', 'index', b'private', enrolled, closes)
                score._publish_ordered_result_review('repo', 'index', b'private', enrolled, closes)
            self.assertEqual(path.read_text(), 'ordered_result_review=true\n')
            self.assertEqual(readback.call_count, 2)
            self.assertEqual(readback.call_args.args[-1], 'scope')
            self.assertEqual(readback.call_args.kwargs, {'private_pem': b'private'})

    def test_closed_result_score_requests_review_and_child_verifies_exact_notice_again(self):
        at = datetime(2026, 12, 9, 15, 12, tzinfo=timezone.utc)
        day = '2026-12-09'
        payload = early_notice(day=day)
        receipt = dict(evidence_sha256='c' * 64, producer_run_id=str(RUN), producer_commit=HEAD,
                       observed_at=(at - timedelta(minutes=2)).isoformat())
        window = json.dumps(dict(started_at=(at - timedelta(minutes=5)).isoformat(), completed_at=None))
        changes = dict(at=at, archive_day=day, archive_results={'slot': [receipt]},
                       GORICAL_RESULT_WRITER_WINDOW=window)
        review_job = dict(GITHUB_JOB='ordered-result-review')
        with (patch.object(score, 'ordered_mc_review_scope', return_value='scope'),
              patch.object(score, 'read_ordered_mc_review', return_value=None),
              patch('race_ai.gorical.weather_trial_auto.result_plan', return_value=None),
              patch.object(score, '_review_ordered_mc_period', return_value={'state': 'fixture-reviewed'}) as review):
            daily = self.run_entrypoint(payload, **changes)
            self.assertEqual(daily.result, 0, daily.error)
            self.assertIn('ordered_result_review=true\n', daily.outputs)
            daily.settle.assert_called_once()
            review.assert_not_called()

            denied = self.run_entrypoint(payload, **(changes | review_job | {'archive_results': {}}))
            self.assertEqual(denied.result, 2)
            denied.settle.assert_not_called()
            review.assert_not_called()

            child = self.run_entrypoint(payload, **changes, **review_job)
            self.assertEqual(child.result, 0, child.error)
            child.read_cipher.assert_called_once_with(receipt)
            child.settle.assert_not_called()
            child.append.assert_not_called()
            self.assertEqual(child.outputs, '')
            self.assertEqual(child.archive.call_args.kwargs['index_commit'], payload['client_payload']['archive_commit'])
            self.assertEqual(review.call_args.args[1:], ('a' * 40, HEAD, b'fixture-private', at))
            self.assertEqual(json.loads(child.output)['ordered_mc_calibration_review']['state'], 'fixture-reviewed')

    def test_ordered_result_job_holds_unscoped_notices_before_accessing_private_state(self):
        at = datetime(2026, 12, 9, 15, 12, tzinfo=timezone.utc)
        for payload, flags in ((notice(), {}), (early_notice(day='2026-12-10'), {}),
                               (early_notice(day='2026-12-09'), {'GORICAL_PACE_CLOSED_CHECK': 'true'})):
            with self.subTest(payload=payload, flags=flags):
                run = self.run_entrypoint(payload, at=at, GITHUB_JOB='ordered-result-review', **flags)
                self.assertEqual(run.result, 2)
                self.assertTrue(run.intact)
                run.fetch.assert_not_called()
                run.archive.assert_not_called()

    def test_exact_schedule_plans_and_rechecks_the_closed_study_without_a_result_notice(self):
        previous = datetime(2026, 12, 9, 14, 59, tzinfo=timezone.utc)
        scheduled = datetime(2026, 12, 9, 15, 19, tzinfo=timezone.utc)
        payload = {'schedule': MATCHED_REVIEW_CRON}
        env = dict(GITHUB_EVENT_NAME='schedule')
        child = env | dict(GITHUB_JOB='ordered-result-review')
        with (patch.object(score, '_review_matched_period', return_value={'state': 'held-fixture'}) as matched,
              patch.object(score, 'ordered_mc_review_scope', side_effect=['a' * 64, 'a' * 64, 'b' * 64]) as scope,
              patch.object(score, 'read_ordered_mc_review', side_effect=[None, {'retained': True}, None]) as saved,
              patch.object(score, '_review_ordered_mc_period', return_value={'state': 'fixture-reviewed'}) as review):
            open_parent = self.run_entrypoint(payload, at=previous, **env)
            self.assertEqual(open_parent.outputs, 'ordered_result_review=false\n')
            scope.assert_not_called()
            saved.assert_not_called()
            unopened = self.run_entrypoint(payload, at=previous, **child)
            self.assertEqual(unopened.result, 0, unopened.error)
            self.assertTrue(unopened.intact)
            unopened.fetch.assert_not_called()
            self.assertEqual(json.loads(unopened.output)['ordered_mc_calibration_review']['state'],
                             'HELD_FUTURE_WINDOW_OPEN')

            for expected in ('ordered_result_review=true\n', 'ordered_result_review=false\n', 'ordered_result_review=true\n'):
                parent = self.run_entrypoint(payload, at=scheduled, **env)
                self.assertEqual(parent.result, 0, parent.error)
                self.assertEqual(parent.outputs, expected)
                parent.settle.assert_not_called()
                parent.append.assert_not_called()
            self.assertEqual([call.args[-1] for call in saved.call_args_list], ['a' * 64, 'a' * 64, 'b' * 64])
            self.assertEqual(matched.call_count, 4)

            for invalid in ({'schedule': '0 15 * * *'}, payload):
                settings = child | ({'GORICAL_SCORE_DAY': '2026-12-09'} if invalid == payload else {})
                rejected = self.run_entrypoint(invalid, at=scheduled, **settings)
                self.assertEqual(rejected.result, 2)
                rejected.fetch.assert_not_called()
            review.assert_not_called()
            reread = self.run_entrypoint(payload, at=scheduled, **child)
            self.assertEqual(reread.result, 0, reread.error)
            reread.fetch.assert_called_once()
            self.assertEqual(reread.fetch.call_args.kwargs, {'with_ancestry': True})
            (repo,) = reread.fetch.call_args.args
            reread.settle.assert_not_called()
            reread.append.assert_not_called()
            self.assertEqual(reread.outputs, '')
            review.assert_called_once_with(repo, 'a' * 40, HEAD, b'fixture-private', scheduled)
            self.assertEqual(json.loads(reread.output)['ordered_mc_calibration_review']['state'], 'fixture-reviewed')

    def test_closed_pace_parent_publishes_a_plan_without_replaying_forecasts(self):
        at = datetime(2026, 12, 9, 15, 24, tzinfo=timezone.utc)
        observed = at + timedelta(seconds=12)
        native = notice(action=NIGHTLY_ACTION, client_payload={
            'run_id': RUN, 'run_attempt': 1, 'head_sha': HEAD, 'day': '2026-12-10',
        })
        events = (
            ({'schedule': MATCHED_REVIEW_CRON}, {'GITHUB_EVENT_NAME': 'schedule'}),
            (native, {'GITHUB_RUN_ATTEMPT': '1', 'GORICAL_NIGHTLY_SOURCE_ADMITTED_AT': at.isoformat()}),
        )
        plan = dict(official_index_commit='a' * 40, registration_sha256='b' * 64, input_tree_sha256='c' * 64)
        for payload, settings in events:
            with (self.subTest(event=settings),
                  patch('race_ai.gorical.comparators._bounded_worker', return_value=plan) as planner,
                  patch.object(score, '_review_future_pace') as future,
                  patch.object(score, '_publish_ordered_result_review') as ordered,
                  patch.object(score, '_review_matched_period', return_value={'state': 'fixture'}) as matched,
                  patch.object(score, '_publish_lap_segment_audit') as laps):
                run = self.run_entrypoint(payload, at=at, after_fetch_at=observed, **settings)
                self.assertEqual(run.result, 0, run.error)
                argument, = [line.split('=', 1)[1] for line in run.outputs.splitlines()
                             if line.startswith('nightly_future_pace_plan=')]
                self.assertEqual(json.loads(argument), plan)
                future.assert_not_called()
                planner.assert_called_once()
                (repo,) = run.fetch.call_args.args
                self.assertEqual(planner.call_args.args[1], (repo, 'a' * 40, observed))
                self.assertLessEqual(planner.call_args.args[2], 8)
                ordered.assert_called_once()
                matched.assert_called_once()
                laps.assert_called_once()
                self.assertEqual(json.loads(run.output), {'matched_comparison_review': {'state': 'fixture'}})
                run.settle.assert_not_called()
                run.append.assert_not_called()

    def test_nightly_pace_plan_empty_or_error_leaves_existing_outputs_intact(self):
        at = datetime(2026, 12, 9, 15, 24, tzinfo=timezone.utc)
        for error in (None, OSError('fixture-private-path'), TimeoutError('fixture-private-path')):
            with (self.subTest(error=type(error).__name__),
                  patch('race_ai.gorical.comparators._bounded_worker', return_value=None, side_effect=error) as planner,
                  patch.object(score, '_review_future_pace') as future,
                  patch.object(score, '_publish_ordered_result_review') as ordered,
                  patch.object(score, '_review_matched_period', return_value={'state': 'fixture'}) as matched,
                  patch.object(score, '_publish_lap_segment_audit') as laps):
                run = self.run_entrypoint({'schedule': MATCHED_REVIEW_CRON}, at=at, GITHUB_EVENT_NAME='schedule')
                self.assertEqual(run.result, 0, run.error)
                planner.assert_called_once()
                future.assert_not_called()
                ordered.assert_called_once()
                matched.assert_called_once()
                laps.assert_called_once()
                self.assertNotIn('nightly_future_pace_plan=', run.outputs)
                self.assertNotIn('fixture-private-path', run.output + run.error)
                if error is not None:
                    self.assertIn('HELD_NIGHTLY_FUTURE_PACE_PLAN', run.error)

    def test_nightly_pace_child_replays_only_the_exact_still_current_plan(self):
        at = datetime(2026, 12, 9, 15, 24, tzinfo=timezone.utc)
        target = dict(REGISTERED, evidence_sha256='b' * 64), 'c' * 64
        plan = dict(official_index_commit='e' * 40, registration_sha256='b' * 64, input_tree_sha256='c' * 64)
        scheduled = {'schedule': MATCHED_REVIEW_CRON}
        settings = dict(GITHUB_JOB='nightly-future-pace-review', GITHUB_EVENT_NAME='schedule',
                        GORICAL_NIGHTLY_FUTURE_PACE_PLAN=json.dumps(plan))
        with (patch.object(score, 'next_closed_future_review', return_value=target) as look,
              patch.object(score, '_review_future_pace', return_value={'saved': {'written': True}}) as review,
              patch.object(score, '_review_matched_period') as matched,
              patch.object(score, '_publish_lap_segment_audit') as laps):
            good = self.run_entrypoint(scheduled, at=at, **settings)
            self.assertEqual(good.result, 0, good.error)
            (repo,) = good.fetch.call_args.args
            self.assertEqual([call.args for call in look.call_args_list],
                             [(repo, 'e' * 40, at), (repo, 'a' * 40, at)])
            review.assert_called_once_with(repo, 'e' * 40, HEAD, b'fixture-private', at, target=target)
            self.assertEqual(json.loads(good.output)['future_pace_review'], {'saved': {'written': True}})
            matched.assert_not_called()
            laps.assert_not_called()
            good.settle.assert_not_called()
            review.reset_mock()
            for changed in (None, (target[0], 'f' * 64)):
                look.side_effect = [target, changed]
                stale = self.run_entrypoint(scheduled, at=at, **settings)
                self.assertEqual(stale.result, 0, stale.error)
                self.assertIn('NIGHTLY_FUTURE_PACE_PLAN_STALE', stale.output)
                review.assert_not_called()
            look.side_effect = None
            look.reset_mock()
            fork = self.run_entrypoint(scheduled, at=at, archive_ancestor=False, **settings)
            self.assertEqual(fork.result, 2)
            look.assert_not_called()
            review.assert_not_called()

            look.return_value = (target[0], 'f' * 64)
            mismatch = self.run_entrypoint(scheduled, at=at, **settings)
            self.assertEqual(mismatch.result, 2)
            look.assert_called_once()
            review.assert_not_called()
            look.return_value = target
            look.reset_mock()
            for payload, change in (
                (scheduled, {'GORICAL_NIGHTLY_FUTURE_PACE_PLAN': '{}'}),
                (scheduled, {'GORICAL_SCORE_DAY': '2026-12-09'}),
                (scheduled, {'GORICAL_PACE_CLOSED_CHECK': 'true'}),
                (scheduled, {'GITHUB_REF_PROTECTED': 'false'}),
                ({'schedule': '0 0 * * *'}, {}),
                (notice(), {'GITHUB_EVENT_NAME': 'repository_dispatch'}),
            ):
                denied = self.run_entrypoint(payload, at=at, **(settings | change))
                self.assertEqual(denied.result, 2)
                denied.fetch.assert_not_called()
            look.assert_not_called()
            review.assert_not_called()

            native = notice(action=NIGHTLY_ACTION, client_payload={
                'run_id': RUN, 'run_attempt': 1, 'head_sha': HEAD, 'day': '2026-12-10',
            })
            admitted = dict(GITHUB_EVENT_NAME='repository_dispatch', GITHUB_RUN_ATTEMPT='1',
                            GORICAL_NIGHTLY_SOURCE_ADMITTED_AT=at.isoformat())
            bot = self.run_entrypoint(native, at=at, **(settings | admitted))
            self.assertEqual(bot.result, 0, bot.error)
            review.assert_called_once()
            review.reset_mock()
            denied = self.run_entrypoint(native, at=at, **(settings | admitted | {
                'GORICAL_NIGHTLY_SOURCE_ADMITTED_AT': '',
            }))
            self.assertEqual(denied.result, 2)
            denied.fetch.assert_not_called()
            review.assert_not_called()

    def test_ordinary_result_notice_does_not_trigger_future_pace_review(self):
        at = datetime(2026, 12, 9, 15, 24, tzinfo=timezone.utc)
        with (patch.object(score, 'next_closed_future_review') as future,
              patch.object(score, '_verify_result_notice', return_value=(at, '202612092401')),
              patch.object(score, '_publish_ordered_result_review')):
            for payload in (notice(), early_notice(day='2026-12-09')):
                with self.subTest(event=payload['action']):
                    run = self.run_entrypoint(payload, at=at)
                    self.assertEqual(run.result, 0, run.error)
                    run.settle.assert_called()
            future.assert_not_called()

    def test_schedule_plans_ordered_review_before_unrelated_matched_review_fails(self):
        scheduled = datetime(2026, 12, 9, 15, 19, tzinfo=timezone.utc)
        payload = {'schedule': MATCHED_REVIEW_CRON}
        with (patch.object(score, '_review_matched_period', side_effect=OSError('private-matched-readback')),
              patch.object(score, 'ordered_mc_review_scope', return_value='a' * 64),
              patch.object(score, 'read_ordered_mc_review', return_value=None),
              patch.object(score, '_review_ordered_mc_period', return_value={'state': 'fixture-reviewed'}) as review):
            parent = self.run_entrypoint(payload, at=scheduled, GITHUB_EVENT_NAME='schedule')
            self.assertEqual(parent.result, 2)
            self.assertEqual(parent.outputs, 'ordered_result_review=true\n')
            self.assertNotIn('private-matched-readback', parent.error)
            child = self.run_entrypoint(payload, at=scheduled, GITHUB_EVENT_NAME='schedule',
                                        GITHUB_JOB='ordered-result-review')
        self.assertEqual(child.result, 0, child.error)
        review.assert_called_once()

    def test_ordered_mc_period_does_not_rescore_existing_immutable_scope(self):
        from race_ai.gorical.evolution import ordered_mc_calibration_study

        study = ordered_mc_calibration_study()
        at = datetime(2026, 12, 10, 2, tzinfo=timezone.utc)
        review = getattr(score, '_review_ordered_mc_period', None)
        self.assertTrue(callable(review))
        with (
            patch.object(score, 'ordered_mc_review_scope', return_value='c' * 64) as scope,
            patch.object(score, 'read_ordered_mc_review', return_value={'evidence_sha256': 'd' * 64}) as saved,
            patch.object(score, 'public_ordered_review_evidence', return_value='e' * 64) as public,
            patch.object(score, 'run_settlement') as settle,
        ):
            open_window = review(Path('.'), 'a' * 40, 'b' * 40, b'fixture-private', NOW)
            self.assertEqual(open_window['state'], 'HELD_FUTURE_WINDOW_OPEN')
            scope.assert_not_called()
            result = review(Path('.'), 'a' * 40, 'b' * 40, b'fixture-private', at)
        scope.assert_called_once_with(Path('.'), 'a' * 40, study)
        saved.assert_called_once_with(Path('.'), 'a' * 40, study, 'c' * 64, private_pem=b'fixture-private')
        public.assert_called_once_with({'evidence_sha256': 'd' * 64})
        settle.assert_not_called()
        self.assertEqual(result['public_review_sha256'], 'e' * 64)

    def test_ordered_mc_period_uses_all_frozen_dates_and_holds_pending_result_revision(self):
        from race_ai.gorical.evolution import ordered_mc_calibration_study

        pending_day = '2026-12-05'
        at = datetime(2026, 12, 10, 2, tzinfo=timezone.utc)
        study = ordered_mc_calibration_study()

        def settle_day(_repo, day, _index, _private, _retained, **options):
            self.assertTrue(options['ordered_mc_only'])
            self.assertEqual(options['now'](), at)
            aggregate = dict(evaluation_sha256='d' * 64)
            if day == pending_day:
                aggregate['ordered_mc_calibration_prospective'] = dict(study=study, coverage=dict(pending=1))
            return aggregate

        with (
            patch.object(score, 'ordered_mc_review_scope', return_value='c' * 64),
            patch.object(score, 'read_ordered_mc_review', return_value=None),
            patch.object(score, 'verify_day_records', return_value=()),
            patch.object(score, 'run_settlement', side_effect=settle_day) as settle,
            patch.object(score, 'append_ordered_mc_review') as write,
        ):
            checked = score._review_ordered_mc_period(Path('.'), 'a' * 40, 'b' * 40, b'fixture-private', at)
        self.assertEqual([call.args[1] for call in settle.call_args_list],
                         [f'2026-12-{day:02d}' for day in range(3, 10)])
        self.assertEqual(checked['report']['state'], 'HELD_FUTURE_EVALUATION_DAYS')
        self.assertEqual(checked['report']['missing_days'], [pending_day])
        self.assertNotIn('day_reports', checked['report'])
        self.assertNotIn('evaluation_sha256', checked['daily_readbacks'][0])
        write.assert_not_called()

    def test_future_pace_review_reads_only_the_fixed_official_window(self):
        registration = dict(REGISTERED, minimum_paired_jst_days=FUTURE_MIN_DAYS,
                            minimum_paired_races=EVALUATION_MIN_RACES)
        registration['evidence_sha256'] = digest(registration)
        proof = dict(official_index_commit='a' * 40, scoring_code_commit='b' * 40,
                     input_tree_sha256='c' * 64)
        with (
            patch.object(score, 'next_closed_future_review', return_value=(registration, proof['input_tree_sha256'])),
            patch.object(score, 'verify_day_records', return_value=()),
            patch.object(score, 'run_settlement', return_value=dict(evaluation_sha256='d' * 64)) as settle,
            patch.object(score, 'append_future_review', return_value=dict(written=True)) as write,
        ):
            result = score._review_future_pace(Path('.'), 'a' * 40, 'b' * 40, b'fixture-private', NOW)
        self.assertEqual([call.args[1] for call in settle.call_args_list],
                         [f'2026-10-{day:02}' for day in range(8, 15)])
        self.assertTrue(all(call.kwargs['pace_only'] and call.kwargs['now']() == NOW for call in settle.call_args_list))
        self.assertEqual(result['report']['state'], 'HELD_FUTURE_PAIRED_COVERAGE')
        self.assertEqual(result['report']['missing_days'], [])
        self.assertEqual(result['report']['paired_races'], 0)
        self.assertEqual(write.call_args.args[1:5], ('a' * 40, 'b' * 40, registration, proof['input_tree_sha256']))
        self.assertEqual(write.call_args.kwargs, {'private_pem': b'fixture-private'})
        self.assertNotIn('arms', result['report'])
        self.assertNotIn('evidence_sha256', result['report']['by_day'][0])

    def test_closed_window_can_retry_a_transient_independent_readback_hold(self):
        registration = dict(REGISTERED, minimum_paired_jst_days=FUTURE_MIN_DAYS,
                            minimum_paired_races=EVALUATION_MIN_RACES)
        registration['evidence_sha256'] = digest(registration)

        def read(_repo, _pin, day, *, holds):
            if day == '2026-10-09':
                holds['ValueError'] += 1
            return ()

        with (
            patch.object(score, 'next_closed_future_review', return_value=(registration, 'c' * 64)),
            patch.object(score, 'verify_day_records', side_effect=read),
            patch.object(score, 'run_settlement', return_value=dict(evaluation_sha256='d' * 64)),
            patch.object(score, 'append_future_review') as write,
        ):
            result = score._review_future_pace(Path('.'), 'a' * 40, 'b' * 40, b'fixture-private', NOW)
        self.assertEqual(result['report']['state'], 'HELD_FUTURE_EVALUATION_DAYS')
        self.assertEqual(result['report']['missing_days'], ['2026-10-09'])
        write.assert_not_called()

    def test_lap_audit_output_uses_the_official_scorer_snapshot_and_clock(self):
        from race_ai.gorical import lap_segment_registration

        day, index = '2026-12-03', 'a' * 40
        request = dict(day=day, index_commit=index, as_of=NOW.isoformat(), study_ref='47072646079:1',
                       result_set_sha256='c' * 64)
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'outputs'
            with (patch.dict(os.environ, {'GITHUB_OUTPUT': str(path)}, clear=True),
                  patch.object(lap_segment_registration, 'plan_lap_segment_audit', return_value=request) as plan):
                for manual_or_not_results in ('workflow_dispatch', 'workflow_run'):
                    os.environ['GITHUB_EVENT_NAME'] = manual_or_not_results
                    score._publish_lap_segment_audit(Path('.'), index, (day,), b'fixture', NOW)
                plan.assert_not_called()
                self.assertFalse(path.exists())

                for event in ('repository_dispatch', 'workflow_run', 'schedule', 'push'):
                    os.environ.update(GITHUB_EVENT_NAME=event, GORICAL_RESULT_COMPLETION_RUN_ID='123',
                                      GORICAL_RESULT_COMPLETION_HEAD_SHA='d' * 40)
                    score._publish_lap_segment_audit(Path('.'), index, (day, day), b'fixture', NOW)
                    plan.assert_called_once_with(Path('.'), day, index, at=NOW, private_pem=b'fixture',
                                                 approved_video_only=event == 'push')
                    self.assertEqual(json.loads(path.read_text().split('=', 1)[1]), [request])
                    path.unlink()
                    plan.reset_mock()

                plan.return_value = None
                score._publish_lap_segment_audit(Path('.'), index, (day,), b'fixture', NOW)
                self.assertFalse(path.exists())

    def test_lap_audit_keeps_multiple_dates_and_isolates_a_failed_date(self):
        from race_ai.gorical import lap_segment_registration

        earlier, later, failed = '2026-12-03', '2026-12-05', '2026-12-04'
        index = 'a' * 40
        expected = [dict(day=day, index_commit=index, as_of=NOW.isoformat(), study_ref=ref,
                         result_set_sha256=character * 64)
                    for day, ref, character in ((earlier, '47072646079:1', 'c'), (later, '472:1', 'd'))]
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'outputs'
            with (patch.dict(os.environ, {'GITHUB_OUTPUT': str(path), 'GITHUB_EVENT_NAME': 'push'}, clear=True),
                  patch.object(lap_segment_registration, 'plan_lap_segment_audit',
                               side_effect=[ImportError('fixture one day held'), *expected]) as plan,
                  redirect_stdout(StringIO()) as log):
                score._publish_lap_segment_audit(Path('.'), index, (failed, earlier, later, earlier), b'fixture', NOW)
                self.assertTrue(path.is_file())
                name, encoded = path.read_text().strip().split('=', 1)
                self.assertEqual(name, 'lap_segment_audits')
                self.assertEqual(json.loads(encoded), expected)
                self.assertEqual(json.loads(log.getvalue()), dict(state='HELD_LAP_SEGMENT_AUDIT_PLAN',
                                                                  day_jst=failed, error_type='ImportError'))
                self.assertEqual([call.args[1] for call in plan.call_args_list], [failed, earlier, later])
                self.assertTrue(all(call.kwargs['approved_video_only'] for call in plan.call_args_list))

    def test_checkpoint_output_only_follows_a_verified_writer(self):
        from race_ai.gorical import prospective_checkpoints

        at = datetime(2026, 12, 3, 5, tzinfo=timezone.utc)
        day, index = '2026-12-03', 'a' * 40
        notice = {'day': day, 'result_sha256': 'c' * 64, 'run_id': 123, 'head_sha': 'd' * 40}
        plan = dict(day=day, archive_commit=index, as_of=at.isoformat(), result_set_sha256='e' * 64)
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'outputs'
            env = {'GITHUB_OUTPUT': str(path), 'GITHUB_EVENT_NAME': 'workflow_dispatch'}
            with (patch.dict(os.environ, env, clear=True),
                  patch.object(prospective_checkpoints, 'plan_checkpoint_audit', return_value=plan) as ready):
                score._publish_checkpoint_audit(Path('.'), index, (day,), at, notice)
                ready.assert_not_called()
                self.assertFalse(path.exists())
                os.environ['GITHUB_EVENT_NAME'] = 'repository_dispatch'
                score._publish_checkpoint_audit(Path('.'), index, (day,), at, None)
                ready.assert_called_once_with(Path('.'), day, index, at=at, result_notice=None,
                                              completion=None, settlement_wakeup=True)
                self.assertEqual(json.loads(path.read_text().split('=', 1)[1]), plan)
                ready.reset_mock()
                score._publish_checkpoint_audit(Path('.'), index, (day,), at, notice)
                ready.assert_called_once_with(Path('.'), day, index, at=at, result_notice=notice,
                                              completion=None, settlement_wakeup=False)
                ready.reset_mock()
                os.environ.update(GITHUB_EVENT_NAME='workflow_run', GORICAL_RESULT_COMPLETION_RUN_ID='123',
                                  GORICAL_RESULT_COMPLETION_HEAD_SHA='d' * 40)
                score._publish_checkpoint_audit(Path('.'), index, (day,), at, None)
                ready.assert_called_once_with(Path('.'), day, index, at=at, result_notice=None,
                                              completion={'run_id': '123', 'head_sha': 'd' * 40}, settlement_wakeup=False)

    def test_checkpoint_planning_failure_preserves_existing_outputs(self):
        from race_ai.gorical import prospective_checkpoints

        with TemporaryDirectory() as temp:
            path = Path(temp) / 'outputs'
            path.write_text('pages_refresh=preserved\n')
            env = {'GITHUB_OUTPUT': str(path), 'GITHUB_EVENT_NAME': 'workflow_run',
                   'GORICAL_RESULT_COMPLETION_RUN_ID': '123', 'GORICAL_RESULT_COMPLETION_HEAD_SHA': 'd' * 40}
            with (patch.dict(os.environ, env, clear=True),
                  patch.object(prospective_checkpoints, 'plan_checkpoint_audit', side_effect=ValueError('private')),
                  redirect_stdout(StringIO()) as out):
                score._publish_checkpoint_audit(Path('.'), 'a' * 40, ('2026-12-03',), NOW, None)
            self.assertEqual(path.read_text(), 'pages_refresh=preserved\n')
            self.assertEqual(json.loads(out.getvalue()), dict(state='HELD_CHECKPOINT_AUDIT_PLAN', error_type='ValueError'))

    def test_optional_closed_pace_mode_rejects_non_workflow_events_before_key(self):
        run = self.run_entrypoint(notice(), GORICAL_PACE_CLOSED_CHECK='true')
        self.assertEqual(run.result, 2)
        self.assertTrue(run.intact)
        run.fetch.assert_not_called()

    def test_hold_for_latest_official_revision_is_retained_even_when_score_is_empty(self):
        check = score._has_official_revision
        self.assertTrue(check(dict(verified_originals=1, result_revisions_in_index=2, scored=0)))
        self.assertTrue(check(dict(verified_originals=1, result_revisions_in_index=1, scored=1)))
        self.assertFalse(check(dict(verified_originals=1, result_revisions_in_index=0, scored=0)))
        self.assertFalse(check(dict(verified_originals=0, result_revisions_in_index=0, scored=0)))

    def run_entrypoint(self, payload, *, saved=None, score_counts=None, score_coverage=None,
                       archive_results=None, archive_error=None, cipher_error=None, archive_delta=None, archive_ancestor=True,
                       score_diagnostics=None, trajectory_counts=None, archive_day='2026-12-02', at=NOW,
                       after_fetch_at=None, append_error=None, review_diff='', first_home_score=None,
                       v2_settlement_proofs=None, owner_result_proof=None, owner_held_result_proof=None, **changes):
        with TemporaryDirectory() as temp:
            event_path = Path(temp) / 'event.json'
            event_path.write_text(json.dumps(payload))
            job_output = Path(temp) / 'output'
            env = dict(score.GENUINE_RUNTIME, GITHUB_EVENT_NAME='repository_dispatch',
                       GITHUB_ACTOR=BOT, GITHUB_ACTOR_ID=str(BOT_ID), GITHUB_EVENT_PATH=str(event_path),
                       GITHUB_SHA='b' * 40, GITHUB_WORKSPACE=temp, RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture-private',
                       GITHUB_RUN_ID='123456', GITHUB_OUTPUT=str(job_output),
                       GORICAL_RESULT_WRITER_WINDOW=json.dumps(dict(started_at=WRITER_STARTED.isoformat(),
                                                                  completed_at=None)))
            env.update(changes)
            counts = dict(verified_originals=0, result_revisions_in_index=0,
                          records_read=0, verified_unmatched_skipped=0)
            counts.update(score_counts or {})
            path = f'{score.official.ROOT}/{archive_day}'
            store = SimpleNamespace(index={'results': archive_results or {}}, path=f'{path}/index.json', head='a' * 40,
                                    read_cipher=Mock(return_value=b'fixture', side_effect=cipher_error))
            if archive_delta is None:
                archive_delta = f'M\t{store.path}\nA\t{path}/{"c" * 64}.sealed.json'

            def git(_repo, *args, **kwargs):
                if 'merge-base' in args and not archive_ancestor:
                    return 1, ''
                if 'diff' in args:
                    return 0, review_diff
                return (0, archive_delta if 'diff-tree' in args else env['GITHUB_SHA'])

            def score_day(*args, **kwargs):
                if 'common_matched_days' in kwargs:
                    kwargs['common_matched_days'][args[1]] = dict(prepared_races=0, pairs=[])
                if 'publication_binding' in kwargs:
                    bindings = kwargs['publication_binding']
                    bindings['input_binding_sha256'] = 'b' * 64
                    if v2_settlement_proofs is not None and 'v2_settlement_proofs' in bindings:
                        bindings['v2_settlement_proofs'].update(v2_settlement_proofs)
                    if owner_result_proof is not None and 'owner_display_result_revision' in bindings:
                        bindings['owner_display_result_proof_sha256'] = owner_result_proof
                    if owner_held_result_proof is not None and 'owner_display_result_revision' in bindings:
                        bindings['owner_display_held_result_proof_sha256'] = owner_held_result_proof
                if score_diagnostics is not None and 'error_hypotheses' in kwargs:
                    kwargs['error_hypotheses'].update(score_diagnostics)
                if trajectory_counts is not None:
                    kwargs.get('trajectory_coverage', {}).update(trajectory_counts)
                comparison = dict(eligible_matches=0, status='HELD_MATCHED_INPUT_AND_CUTOFF_ORIGINALS_REQUIRED')
                report = dict(counts=counts, comparison=comparison, coverage=score_coverage or {},
                              evaluation_sha256='c' * 64, scores={'winner': {'log_loss': 0.7654321}})
                if first_home_score is not None:
                    report['first_home_crossing'] = first_home_score
                return report

            archive_reads = Mock()
            archive_reads.prefetch.return_value = frozenset({'b' * 64})
            archive_reads.verify.return_value = iter(())
            now = Mock(return_value=at)

            def fetch_archive(*args, **kwargs):
                now.return_value = after_fetch_at or at
                return 'a' * 40

            def append_daily(*args, **kwargs):
                if append_error is not None:
                    raise append_error
                return dict(saved or {})

            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(score, 'datetime', SimpleNamespace(now=now)),
                patch.object(score, '_cmd', side_effect=git) as checkout,
                patch.object(score.official, 'fetch_partial_head', side_effect=fetch_archive) as fetch,
                patch.object(score.official, 'RecordStore', return_value=store, side_effect=archive_error) as archive,
                patch.object(score, 'prefetch_day_record_blobs', archive_reads.prefetch, create=True),
                patch.object(score, 'verify_day_records', archive_reads.verify),
                patch.object(score, 'run_settlement', side_effect=score_day) as settle,
                patch.object(score, 'append_score_revision', side_effect=append_daily) as append,
                patch('race_ai.gorical.score_privacy.seal_score_metrics', return_value=b'fixture') as seal,
                redirect_stdout(StringIO()) as out,
                redirect_stderr(StringIO()) as err,
            ):
                result = score.main()
                intact = os.environ.get('RACE_AI_KEIRIN_PRIVATE_RSA_PEM') == 'fixture-private'
            return SimpleNamespace(result=result, checkout=checkout, fetch=fetch, settle=settle, intact=intact,
                                   append=append, seal=seal, archive=archive, read_cipher=store.read_cipher,
                                   archive_reads=archive_reads,
                                   output=out.getvalue(), error=err.getvalue(),
                                   outputs=job_output.read_text() if job_output.exists() else '')

    def test_notification_payload_cannot_override_scan_day_key_code_or_index(self):
        forged = dict(day='2000-01-01', sha='f' * 40, index='f' * 40, private_pem='fake-private')
        run = self.run_entrypoint(notice(client_payload=forged))
        self.assertEqual(run.result, 0)
        today = NOW.astimezone(score.JST).date()
        self.assertEqual([call.args[1:4] for call in run.settle.call_args_list],
                         [((today - timedelta(days=1)).isoformat(), 'a' * 40, b'fixture-private'),
                          (today.isoformat(), 'a' * 40, b'fixture-private')])
        for value in forged.values():
            self.assertNotIn(value, run.output)

    def test_protected_observation_push_scores_only_the_changed_approved_race_day(self):
        before, day = 'a' * 40, '2026-11-27'
        payload = dict(repository={'id': 1416489937, 'full_name': 'haji84/RACE-AI'}, before=before,
                       after='b' * 40, ref='refs/heads/main', created=False, deleted=False, forced=False)
        changed = '\n'.join((f'docs/evidence/gorical-611/first-home/{day}.observations.json',
                             'docs/evidence/gorical-611/first-home/2026-11-26.observations.json',
                             'docs/evidence/gorical-611/first-home/archive/2026-11-25.observations.json'))
        def review(_, target, **options):
            if target != day:
                raise ValueError('fixture unreviewed packet')
            return 'c' * 64, ({'race_id': '202611270101'},)

        evidence = dict(coverage={'trial_records': 1, 'scored': 1}, observation_packet_sha256='c' * 64,
                        observation_packet_held=False, scores={'model': {'log_loss': 0.25}})
        with patch('race_ai.gorical.first_home_evaluation.load_observations', side_effect=review) as load:
            run = self.run_entrypoint(
                payload, GITHUB_EVENT_NAME='push', review_diff=changed, first_home_score=evidence,
                score_counts=dict(scored=1, verified_originals=1, result_revisions_in_index=1),
            )
            self.assertEqual(run.result, 0)
            self.assertEqual([call.args[1] for call in run.settle.call_args_list], [day])
            self.assertEqual(load.call_count, 2)
            self.assertFalse(run.outputs)
            run.append.assert_called_once()
            self.assertEqual(run.append.call_args.args[2]['scope'], 'APPROVED_FIRST_HOME_OBSERVATION_RESEARCH')
            self.assertNotIn('refresh', run.append.call_args.kwargs)
            self.assertNotIn('log_loss', run.output)
            for override in ({'forced': True}, {'after': 'f' * 40}, {'ref': 'refs/heads/feature'},
                             {'repository': {'id': 1}}, {'before': '0' * 40}):
                with self.subTest(override=override):
                    held = self.run_entrypoint(payload | override, GITHUB_EVENT_NAME='push', review_diff=changed)
                    self.assertEqual(held.result, 2)
                    held.fetch.assert_not_called()
            held = self.run_entrypoint(payload, GITHUB_EVENT_NAME='push', review_diff='')
            self.assertEqual(held.result, 0)
            held.settle.assert_not_called()

    def test_protected_lap_video_push_plans_only_the_registered_research_day(self):
        day = '2026-12-03'
        reviewed_at = datetime(2026, 12, 5, tzinfo=timezone.utc)
        payload = dict(repository={'id': 1416489937, 'full_name': 'haji84/RACE-AI'}, before='a' * 40,
                       after=HEAD, ref='refs/heads/main', created=False, deleted=False, forced=False)
        changed = '\n'.join((f'docs/evidence/gorical-611/lap-video/{day}.approvals.json',
                             'docs/evidence/gorical-611/lap-video/2026-12-04.approvals.json',
                             'docs/evidence/gorical-611/lap-video/archive/2026-12-02.approvals.json'))
        with patch.object(score, '_publish_lap_segment_audit') as plan:
            run = self.run_entrypoint(payload, GITHUB_EVENT_NAME='push', at=reviewed_at, review_diff=changed)
            self.assertEqual(run.result, 0, run.error)
            plan.assert_called_once()
            self.assertEqual(plan.call_args.args[1:], ('a' * 40, (day,), b'fixture-private', reviewed_at))
            run.settle.assert_not_called()
            run.append.assert_not_called()
            self.assertNotIn('pages_refresh', run.outputs)

            plan.reset_mock()
            held = self.run_entrypoint(payload | {'forced': True}, GITHUB_EVENT_NAME='push',
                                       at=reviewed_at, review_diff=changed)
            self.assertEqual(held.result, 2)
            held.fetch.assert_not_called()
            plan.assert_not_called()

    def test_untrusted_notifications_and_non_manual_day_hold_before_checkout_key_and_fetch(self):
        for payload, changes in ((notice(action='other'), {}),
                                  (notice(), {'GITHUB_ACTOR_ID': '0'}),
                                  (notice(), {'GITHUB_REF': 'refs/heads/topic'}),
                                  (notice(repository={'id': 5}), {}),
                                  (notice(), {'GORICAL_SCORE_DAY': '2000-01-01'})):
            with self.subTest(payload=payload, changes=changes):
                run = self.run_entrypoint(payload, **changes)
                self.assertEqual(run.result, 2)
                self.assertTrue(run.intact)
                run.checkout.assert_not_called()
                run.fetch.assert_not_called()
                run.settle.assert_not_called()

    def test_existing_manual_day_and_workflow_run_are_kept(self):
        manual = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY='2026-01-01')
        self.assertEqual(manual.result, 0)
        self.assertEqual(manual.settle.call_args.args[1], '2026-01-01')
        self.assertEqual(manual.settle.call_count, 1)
        upstream = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_run')
        self.assertEqual(upstream.result, 0)
        self.assertEqual(upstream.settle.call_count, 2)

    def test_completion_prefetches_each_day_at_the_same_pin_as_origin_verification(self):
        run = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_run')
        self.assertEqual(run.result, 0, run.error)
        steps = run.archive_reads.mock_calls
        self.assertEqual([entry[0] for entry in steps], ['prefetch', 'verify'] * 2)
        for prefetched, verified in zip(steps[::2], steps[1::2]):
            self.assertEqual(prefetched.args, verified.args)
            self.assertEqual(prefetched.args[1], 'a' * 40)
        self.assertEqual([call.kwargs['prefetch_slots'] for call in run.settle.call_args_list],
                         [run.archive_reads.prefetch.return_value] * 2)

    def test_full_daily_metrics_and_error_hypotheses_are_only_given_to_owner_seal(self):
        diagnostics = dict(schema='GORICAL_OFFICIAL_ERROR_HYPOTHESES_V1', scoring_evaluation_sha256='c' * 64)
        run = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY='2026-12-02',
                                  score_counts=dict(verified_originals=1, result_revisions_in_index=1),
                                  score_diagnostics=diagnostics)
        self.assertEqual(run.result, 0, run.error)
        evidence = json.loads(run.output)
        self.assertNotIn('error_hypotheses', evidence)
        self.assertEqual(run.append.call_args.args[2], evidence['report'])
        self.assertEqual(run.append.call_args.kwargs['encrypted_metrics'], b'fixture')
        self.assertEqual(evidence['report']['schema'], 'GORICAL_OFFICIAL_SHADOW_SCORE_PUBLIC_V2')
        self.assertNotIn('0.7654321', run.output)
        self.assertNotIn('c' * 64, run.output)
        sealed = run.seal.call_args.kwargs
        self.assertEqual(sealed['scope'], 'GORICAL_DAILY_SCORE_METRICS')
        self.assertEqual(sealed['report_ref'], evidence['report']['evaluation_sha256'])
        self.assertEqual(sealed['metrics']['error_hypotheses'], diagnostics)
        self.assertEqual(sealed['metrics']['report']['scores']['winner']['log_loss'], 0.7654321)

    def test_exceptional_podium_persists_new_owner_metrics_and_only_public_coverage(self):
        diagnostics = dict(exceptional_podium=dict(trifecta=dict(races=1, log_loss=1.23456, hit1=1)))
        inputs = dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY='2026-12-02',
                      score_counts=dict(verified_originals=1, scored=0, result_revisions_in_index=1),
                      score_coverage={'normal_official_result_unavailable': 1})
        run = self.run_entrypoint({}, score_diagnostics=diagnostics, **inputs)
        legacy = self.run_entrypoint({}, **inputs)
        self.assertEqual(run.result, 0, run.error)
        self.assertEqual(legacy.result, 0, legacy.error)
        evidence, previous = json.loads(run.output)['report'], json.loads(legacy.output)['report']
        self.assertEqual(evidence['counts'], previous['counts'])
        self.assertEqual(evidence['comparison'], previous['comparison'])
        self.assertEqual(evidence['input_binding_sha256'], previous['input_binding_sha256'])
        self.assertEqual(evidence['exceptional_podium_races'], 1)
        self.assertNotEqual(evidence['evaluation_sha256'], previous['evaluation_sha256'])
        self.assertNotIn('1.23456', run.output)
        self.assertNotIn('hit1', run.output)
        self.assertEqual(run.seal.call_args.kwargs['metrics']['error_hypotheses'], diagnostics)
        self.assertEqual(run.append.call_args.args[2], evidence)

    def test_daily_trajectory_log_binds_public_revision_and_never_enters_score_archive(self):
        counts = dict(verified_originals=4, late_half_lap_forecast_races=3, independent_final_lap_forecast_races=2,
                      independent_early_half_lap_forecast_races=1, official_late_half_lap_scored_races=2,
                      official_late_half_lap_scored_rider_starts=14)
        inputs = dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY='2026-12-02',
                      score_counts=dict(verified_originals=4, scored=2, result_revisions_in_index=2))
        run = self.run_entrypoint({}, trajectory_counts=counts, **inputs)
        legacy = self.run_entrypoint({}, **inputs)
        self.assertEqual(run.result, 0, run.error)
        self.assertEqual(legacy.result, 0, legacy.error)
        log = json.loads(run.output)
        old = json.loads(legacy.output)
        coverage = log.pop('trajectory_coverage')
        self.assertEqual(log, old)
        report = log['report']
        expected = dict(schema='GORICAL_DAILY_TRAJECTORY_COVERAGE_V1', day_jst='2026-12-02',
                        official_index_commit='a' * 40, scoring_code_commit='b' * 40,
                        scoring_evaluation_sha256=report['evaluation_sha256'],
                        input_binding_sha256=report['input_binding_sha256'], counts=counts)
        self.assertEqual(coverage, dict(expected, evidence_sha256=digest(expected)))
        for actual, previous in ((run.append, legacy.append), (run.seal, legacy.seal)):
            self.assertEqual(actual.call_args.args[1:], previous.call_args.args[1:])
            self.assertEqual(actual.call_args.kwargs, previous.call_args.kwargs)
        self.assertNotIn('0.7654321', run.output)
        self.assertNotIn('fixture-private', run.output)

    def test_malformed_or_inconsistent_trajectory_never_breaks_daily_scores(self):
        counts = dict(verified_originals=3, late_half_lap_forecast_races=2, independent_final_lap_forecast_races=1,
                      independent_early_half_lap_forecast_races=1, official_late_half_lap_scored_races=1,
                      official_late_half_lap_scored_rider_starts=7)
        wrong = (
            dict(verified_originals=True), dict(verified_originals=2), dict(late_half_lap_forecast_races=4),
            dict(independent_final_lap_forecast_races=3), dict(independent_early_half_lap_forecast_races=2),
            dict(official_late_half_lap_scored_races=2), dict(official_late_half_lap_scored_rider_starts=10),
            dict(official_late_half_lap_scored_rider_starts=0), dict(independent_final_lap_forecast_races=-1),
            dict(raw_forecast='must-not-escape'),
        )
        inputs = dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY='2026-12-02',
                      score_counts=dict(verified_originals=3, scored=1, result_revisions_in_index=1))
        for correction in wrong:
            with self.subTest(correction=correction):
                run = self.run_entrypoint({}, trajectory_counts=dict(counts, **correction), **inputs)
                self.assertEqual(run.result, 0, run.error)
                self.assertNotIn('trajectory_coverage', json.loads(run.output))
                self.assertNotIn('must-not-escape', run.output)
                run.append.assert_called_once()

    def test_daily_trajectory_allows_zero_verified_or_scored_races(self):
        counts = dict.fromkeys(('verified_originals', 'late_half_lap_forecast_races',
                                'independent_final_lap_forecast_races', 'independent_early_half_lap_forecast_races',
                                'official_late_half_lap_scored_races', 'official_late_half_lap_scored_rider_starts'), 0)
        run = self.run_entrypoint({}, trajectory_counts=counts, score_counts=dict(scored=0),
                                  GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY='2026-12-02')
        self.assertEqual(run.result, 0, run.error)
        self.assertEqual(json.loads(run.output)['trajectory_coverage']['counts'], counts)
        run.append.assert_not_called()

    def test_early_result_verifies_exact_pinned_archive_then_scores_latest_trusted_day(self):
        payload = early_notice(day='2026-12-02')
        receipt = dict(evidence_sha256='c' * 64, producer_run_id=str(RUN), producer_commit=HEAD,
                       observed_at=RESULT_OBSERVED.isoformat())
        run = self.run_entrypoint(payload, archive_results={'slot': [receipt]})
        self.assertEqual(run.result, 0, run.error)
        run.fetch.assert_called_once()
        self.assertTrue(run.fetch.call_args.kwargs['with_ancestry'])
        self.assertEqual(run.archive.call_args.args[1:], ('2026-12-02',))
        self.assertEqual(run.archive.call_args.kwargs['index_commit'], 'f' * 40)
        self.assertEqual(run.checkout.call_args.args[-1], 'f' * 40)
        run.read_cipher.assert_called_once_with(receipt)
        run.settle.assert_called_once()
        self.assertEqual(run.settle.call_args.args[1:4], ('2026-12-02', 'a' * 40, b'fixture-private'))
        self.assertEqual(json.loads(run.output.splitlines()[0])['early_result_source'], payload['client_payload'])

    def test_early_notice_exposes_one_v2_proof_only_after_retained_exact_result_score(self):
        payload = early_notice(day='2026-12-02')
        rev = payload['client_payload']['result_sha256']
        receipt = dict(evidence_sha256=rev, producer_run_id=str(RUN), producer_commit=HEAD,
                       observed_at=RESULT_OBSERVED.isoformat())
        proof = 'e' * 64
        options = dict(archive_results={'slot': [receipt]}, v2_settlement_proofs={rev: proof, 'a' * 64: 'f' * 64},
                       owner_result_proof=proof,
                       score_counts=dict(scored=1, verified_originals=1, result_revisions_in_index=1))
        for saved in ({'written': True, 'revision': 'd' * 40}, {'written': False, 'revision': 'd' * 40}):
            run = self.run_entrypoint(payload, **options, saved=saved)
            self.assertEqual(run.result, 0)
            logged = json.loads(run.output.splitlines()[1])
            self.assertEqual(logged.pop('v2_settlement_proof_sha256'), proof)
            self.assertNotIn(proof, json.dumps(logged))
            self.assertNotIn('v2_settlement_proofs', str(run.seal.call_args))
            self.assertNotIn('score_owner_display_day=', run.outputs)
        for written in (True, False):
            preview = dict(written=written, revision='d' * 40, preview=True)
            run = self.run_entrypoint(payload, **options, saved=preview)
            self.assertIn('pages_refresh=', run.outputs)
            self.assertEqual('score_owner_display_day=2026-12-02' in run.outputs, written)
        for changed in ({'v2_settlement_proofs': {'a' * 64: 'f' * 64}, 'owner_result_proof': None, 'saved': saved},
                        {'saved': {'written': False, 'revision': None}},
                        {'append_error': ValueError('fixture persist failed')}):
            run = self.run_entrypoint(payload, **(options | changed))
            self.assertNotIn('v2_settlement_proof_sha256', run.output)
            self.assertNotIn('score_owner_display_day=', run.outputs)
        ordinary = self.run_entrypoint({}, **options, GITHUB_EVENT_NAME='workflow_dispatch',
                                       GORICAL_SCORE_DAY='2026-12-02', saved=saved)
        self.assertNotIn('v2_settlement_proof_sha256', ordinary.output)
        self.assertNotIn('v2_settlement_proofs', ordinary.settle.call_args.kwargs['publication_binding'])
        self.assertNotIn('score_owner_display_day=', ordinary.outputs)

    def test_legacy_live_result_gets_the_owner_bundle_on_a_fresh_preview_only(self):
        payload = early_notice(day='2026-12-02')
        revision = payload['client_payload']['result_sha256']
        receipt = dict(evidence_sha256=revision, producer_run_id=str(RUN), producer_commit=HEAD,
                       observed_at=RESULT_OBSERVED.isoformat())
        preview = dict(written=True, revision='d' * 40, preview=True)
        options = dict(archive_results={'slot': [receipt]}, owner_result_proof='e' * 64,
                       score_counts=dict(scored=1, verified_originals=1, result_revisions_in_index=1), saved=preview)
        result = self.run_entrypoint(payload, **options)
        self.assertEqual(result.result, 0, result.error)
        self.assertIn('score_owner_display_day=2026-12-02', result.outputs)
        self.assertEqual(result.settle.call_args.kwargs['publication_binding']['owner_display_result_revision'], revision)
        logged = json.loads(result.output.splitlines()[1])
        self.assertEqual(logged['owner_display_result_proof_sha256'], 'e' * 64)
        self.assertNotIn('v2_settlement_proof_sha256', logged)
        self.assertNotIn('owner_display_result_revision', logged)

        for overrides in (dict(owner_result_proof=None), dict(owner_result_proof='stale'),
                          dict(saved=dict(preview, written=False))):
            held = self.run_entrypoint(payload, **(options | overrides))
            self.assertEqual(held.result, 0, held.error)
            self.assertNotIn('score_owner_display_day=', held.outputs)

    def test_authenticated_held_result_updates_owner_bundle_even_on_zero_score_day(self):
        payload = early_notice(day='2026-12-02')
        revision = payload['client_payload']['result_sha256']
        receipt = dict(evidence_sha256=revision, producer_run_id=str(RUN), producer_commit=HEAD,
                       observed_at=RESULT_OBSERVED.isoformat())
        proof = 'e' * 64
        preview = dict(written=True, revision='d' * 40, preview=True)
        options = dict(archive_results={'slot': [receipt]}, owner_held_result_proof=proof, saved=preview,
                       score_coverage={'normal_official_result_unavailable': 1})
        for scored in (0, 4):
            counts = dict(scored=scored, verified_originals=scored + 1, result_revisions_in_index=scored + 1)
            result = self.run_entrypoint(payload, score_counts=counts, **options)
            self.assertEqual(result.result, 0, result.error)
            self.assertIn('score_owner_display_day=2026-12-02', result.outputs)
            logged = json.loads(result.output.splitlines()[1])
            self.assertEqual(logged['report']['counts']['scored'], scored)
            self.assertEqual(logged['owner_display_held_result_proof_sha256'], proof)
            self.assertNotIn('owner_display_result_proof_sha256', logged)
            self.assertNotIn('v2_settlement_proof_sha256', logged)

        counts = dict(scored=0, verified_originals=1, result_revisions_in_index=1)
        for overrides in (dict(owner_held_result_proof=None), dict(score_coverage={}),
                          dict(saved=dict(preview, written=False))):
            result = self.run_entrypoint(payload, score_counts=counts, **(options | overrides))
            self.assertNotIn('score_owner_display_day=', result.outputs)

    def test_early_result_with_wrong_binding_holds_before_decryption_or_scoring(self):
        payload = early_notice(day='2026-12-02')
        receipt = dict(evidence_sha256='c' * 64, producer_run_id=str(RUN), producer_commit=HEAD,
                       observed_at=RESULT_OBSERVED.isoformat())
        for changes in ({}, {'archive_results': {'slot': [dict(receipt, producer_run_id='1')]}},
                        {'archive_results': {'slot': [dict(receipt, producer_commit='a' * 40)]}},
                        {'archive_results': {'slot': [receipt], 'other': [receipt]}},
                        {'archive_results': {'slot': [receipt]}, 'archive_delta': ''},
                        {'archive_results': {'slot': [dict(receipt, observed_at=(WRITER_STARTED - timedelta(seconds=1)).isoformat())]}},
                        {'archive_results': {'slot': [receipt]}, 'GORICAL_RESULT_WRITER_WINDOW': json.dumps(dict(
                            started_at=WRITER_STARTED.isoformat(), completed_at=(RESULT_OBSERVED - timedelta(seconds=2)).isoformat()))},
                        {'archive_error': ValueError('INDEX_COMMIT_OUTSIDE_OFFICIAL_ARCHIVE')},
                        {'archive_results': {'slot': [receipt]}, 'cipher_error': ValueError('EVIDENCE_CIPHER_SHA')}):
            with self.subTest(changes=changes):
                run = self.run_entrypoint(payload, **changes)
                self.assertEqual(run.result, 2)
                self.assertFalse(run.intact)
                run.settle.assert_not_called()
                run.append.assert_not_called()

    def test_early_result_payload_requires_a_canonical_day_at_or_before_today(self):
        for payload in (early_notice(day='2026-11-31'), early_notice(day='2026-12-03'),
                        early_notice(day='2026-11-30\n'),
                        early_notice(day='2026-12-02', run_id=str(RUN)),
                        early_notice(day='2026-12-02', archive_commit='a' * 40 + '\n'),
                        early_notice(day='2026-12-02', extra='ignored field')):
            with self.subTest(payload=payload):
                run = self.run_entrypoint(payload)
                self.assertEqual(run.result, 2)
                self.assertTrue(run.intact)
                run.checkout.assert_not_called()
                run.fetch.assert_not_called()

    def test_fresh_late_result_uses_the_exact_old_day_and_preserves_the_latest_archive(self):
        day = '2026-11-30'
        payload = early_notice(day=day)
        record = dict(evidence_sha256='c' * 64, producer_run_id=str(RUN), producer_commit=HEAD,
                      observed_at=RESULT_OBSERVED.isoformat())
        archive_days = ['2026-12-03', '2026-12-02', '2026-12-01', day]
        with patch.object(score.official, 'discover_days_at', return_value=archive_days) as discover:
            run = self.run_entrypoint(payload, archive_day=day, archive_results={'slot': [record]},
                                      score_counts=dict(verified_originals=1, result_revisions_in_index=1, scored=1),
                                      saved=dict(written=True, preview=True, revision='d' * 40))
        self.assertEqual(run.result, 0, run.error)
        self.assertEqual(discover.call_args.args[1], 'f' * 40)
        run.read_cipher.assert_called_once_with(record)
        self.assertEqual([call.args[1:3] for call in run.settle.call_args_list], [(day, 'a' * 40)])
        self.assertNotIn('refresh', run.append.call_args.kwargs)
        self.assertEqual(run.outputs, '')

    def test_stale_late_result_and_day_outside_archive_backlog_never_read_cipher(self):
        day = '2026-11-20'
        payload = early_notice(day=day)
        record = dict(evidence_sha256='c' * 64, producer_run_id=str(RUN), producer_commit=HEAD,
                      observed_at=RESULT_OBSERVED.isoformat())
        current = NOW.astimezone(score.JST).date()
        recent = [(current - timedelta(days=offset)).isoformat() for offset in range(11)]
        with patch.object(score.official, 'discover_days_at', return_value=recent + [day]):
            outside = self.run_entrypoint(payload, archive_day=day, archive_results={'slot': [record]})
        stale = dict(record, observed_at=(RESULT_OBSERVED - timedelta(days=2)).isoformat())
        writer = json.dumps(dict(started_at=(WRITER_STARTED - timedelta(days=2)).isoformat(),
                                 completed_at=(RESULT_OBSERVED - timedelta(days=2) + timedelta(minutes=1)).isoformat()))
        with patch.object(score.official, 'discover_days_at', return_value=[day]):
            replay = self.run_entrypoint(payload, archive_day=day, archive_results={'slot': [stale]},
                                         GORICAL_RESULT_WRITER_WINDOW=writer)
        for invalid in (outside, replay):
            self.assertEqual(invalid.result, 2)
            invalid.read_cipher.assert_not_called()
            invalid.settle.assert_not_called()

    def test_completion_recovers_only_late_results_written_inside_that_observer_step(self):
        current = NOW.astimezone(score.JST).date()
        days = [(current - timedelta(days=offset)).isoformat() for offset in range(12)]
        anchored = dict(producer_run_id=str(RUN), producer_commit=HEAD, observed_at=RESULT_OBSERVED.isoformat())
        unrelated = dict(anchored, producer_run_id=str(RUN - 1))
        stale = dict(anchored, observed_at=(WRITER_STARTED - timedelta(seconds=1)).isoformat())
        entries = {days[3]: [anchored], days[4]: [unrelated], days[5]: [stale],
                   days[10]: [anchored], days[11]: [anchored]}

        def read_day(_repo, day, *, index_commit):
            self.assertEqual(index_commit, 'a' * 40)
            return SimpleNamespace(index={'results': {'slot': entries.get(day, [])}}, read_cipher=cipher)

        cipher = Mock()
        env = dict(GITHUB_EVENT_NAME='workflow_run', GORICAL_RESULT_COMPLETION_RUN_ID=str(RUN),
                   GORICAL_RESULT_COMPLETION_HEAD_SHA=HEAD, GORICAL_RESULT_WRITER_WINDOW=json.dumps(dict(
                       started_at=WRITER_STARTED.isoformat(), completed_at=NOW.isoformat())))
        with (patch.dict(os.environ, env, clear=True),
              patch.object(score.official, 'discover_days_at', return_value=days),
              patch.object(score.official, 'RecordStore', side_effect=read_day)):
            late = score._late_completed_observer_days(Path('.'), 'a' * 40, NOW)
        self.assertEqual(late, (days[10], days[3]))
        self.assertEqual(cipher.call_count, 2)

    def test_partial_settlement_checks_pinned_result_before_entering_daily_scoring(self):
        started = NOW - timedelta(minutes=18)
        completed = NOW - timedelta(minutes=3)
        clock = json.dumps(dict(started_at=started.isoformat(), completed_at=completed.isoformat()))
        env = dict(GITHUB_EVENT_NAME='workflow_run', GORICAL_RESULT_WRITER_WINDOW='',
                   GORICAL_PARTIAL_SETTLEMENT_WINDOW=clock,
                   GORICAL_RESULT_COMPLETION_RUN_ID=str(RUN), GORICAL_RESULT_COMPLETION_HEAD_SHA=HEAD)
        receipt = dict(kind='result', producer_run_id=str(RUN), producer_commit=HEAD,
                       observed_at=(completed + timedelta(microseconds=999999)).isoformat())
        accepted = self.run_entrypoint({}, archive_results={'slot': [receipt]}, **env)
        self.assertEqual(accepted.result, 0, accepted.error)
        self.assertEqual(accepted.archive.call_args.kwargs['index_commit'], 'a' * 40)
        accepted.read_cipher.assert_called_once_with(receipt)
        self.assertEqual([call.args[1] for call in accepted.settle.call_args_list], ['2026-12-01', '2026-12-02'])
        for wrong in ([], [dict(receipt, producer_run_id='12')], [dict(receipt, producer_commit='a' * 40)],
                      [dict(receipt, observed_at=(started - timedelta(microseconds=1)).isoformat())],
                      [dict(receipt, observed_at=(completed + timedelta(seconds=1)).isoformat())]):
            with self.subTest(wrong=wrong):
                with patch.object(score.official, 'discover_days_at', return_value=[]):
                    held = self.run_entrypoint({}, archive_results={'slot': wrong}, **env)
                self.assertEqual(held.result, 0, held.error)
                held.read_cipher.assert_not_called()
                held.settle.assert_not_called()
                held.append.assert_not_called()
        corrupt = self.run_entrypoint({}, archive_results={'slot': [receipt]},
                                     cipher_error=ValueError('EVIDENCE_CIPHER_SHA'), **env)
        self.assertEqual(corrupt.result, 2)
        corrupt.settle.assert_not_called()
        corrupt.append.assert_not_called()
        forged = self.run_entrypoint(notice(), archive_results={'slot': [receipt]},
                                     **dict(env, GITHUB_EVENT_NAME='repository_dispatch'))
        self.assertEqual(forged.result, 2)
        forged.read_cipher.assert_not_called()
        forged.settle.assert_not_called()

    def test_partial_settlement_can_recover_a_result_from_the_idle_backlog_day(self):
        late_day = '2026-11-29'
        started = NOW - timedelta(minutes=18)
        completed = NOW - timedelta(minutes=3)
        receipt = dict(kind='result', producer_run_id=str(RUN), producer_commit=HEAD,
                       observed_at=(completed - timedelta(seconds=1)).isoformat())
        window = json.dumps(dict(started_at=started.isoformat(), completed_at=completed.isoformat()))
        with (patch.object(score.official, 'discover_days_at', return_value=[late_day]),
              patch.object(score, '_has_partial_settlement_result', return_value=False)):
            recovered = self.run_entrypoint({}, archive_day=late_day, archive_results={'slot': [receipt]},
                GITHUB_EVENT_NAME='workflow_run', GORICAL_RESULT_WRITER_WINDOW='',
                GORICAL_PARTIAL_SETTLEMENT_WINDOW=window, GORICAL_RESULT_COMPLETION_RUN_ID=str(RUN),
                GORICAL_RESULT_COMPLETION_HEAD_SHA=HEAD)
        self.assertEqual(recovered.result, 0, recovered.error)
        recovered.read_cipher.assert_called_once_with(receipt)
        self.assertEqual([call.args[1] for call in recovered.settle.call_args_list],
                         ['2026-12-01', '2026-12-02', late_day])

    def test_recovered_late_day_is_scored_without_expanding_the_two_day_preview(self):
        late_day = '2026-11-29'
        counts = dict(verified_originals=1, result_revisions_in_index=1, scored=1)
        saved = dict(written=True, preview=True, revision='d' * 40)
        with patch.object(score, '_late_completed_observer_days', return_value=(late_day,)):
            run = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_run', score_counts=counts, saved=saved)
        self.assertEqual(run.result, 0, run.error)
        self.assertEqual([call.args[1] for call in run.settle.call_args_list],
                         ['2026-12-01', '2026-12-02', late_day])
        self.assertNotIn('refresh', run.append.call_args.kwargs)
        key, _, payload = run.outputs.strip().partition('=')
        self.assertEqual(key, 'pages_refresh')
        self.assertEqual([row['day'] for row in json.loads(payload)], ['2026-12-01', '2026-12-02'])

    def test_only_automatic_new_or_same_run_verified_scores_signal_pages(self):
        counts = dict(verified_originals=1, result_revisions_in_index=1, scored=1)
        review = dict(written=False, preview=True, revision='d' * 40)
        automatic = self.run_entrypoint(notice(), score_counts=counts, saved=review)
        label, _, wire = automatic.outputs.strip().partition('=')
        self.assertEqual(automatic.result, 0)
        self.assertEqual(label, 'pages_refresh')
        public_reports = [json.loads(line)['report'] for line in automatic.output.splitlines()]
        self.assertEqual(json.loads(wire), [dict(day=report['day_jst'], evaluation_sha256=report['evaluation_sha256'],
                                                score_commit='d' * 40) for report in public_reports])
        self.assertEqual(automatic.append.call_args.kwargs['refresh'],
                         dict(run_id='123456', observed_at=NOW.isoformat()))
        self.assertNotIn('preview', automatic.output)
        for result in (
            self.run_entrypoint(notice(), score_counts=counts, saved=dict(review, preview=False)),
            self.run_entrypoint(notice(), score_counts=dict(counts, scored=0), saved=dict(review, preview=False)),
            self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY='2026-12-02',
                                score_counts=counts, saved=dict(written=True, revision='d' * 40)),
        ):
            self.assertEqual(result.result, 0)
            self.assertFalse(result.outputs)

    def test_zero_strict_results_refresh_only_for_authenticated_selected_correction(self):
        counts = dict(verified_originals=1, result_revisions_in_index=2, scored=0)
        written = dict(written=True, preview=True, revision='d' * 40)
        corrected = self.run_entrypoint(notice(), score_counts=counts, saved=written,
                                        score_coverage={'normal_official_result_unavailable': 1})
        self.assertEqual(corrected.result, 0)
        self.assertTrue(corrected.outputs.startswith('pages_refresh='))
        self.assertIn('refresh', corrected.append.call_args.kwargs)
        for coverage in ({}, {'official_result_archive_or_admission_held': 1}, {'official_revision_mismatch': 1}):
            held = self.run_entrypoint(notice(), score_counts=counts, saved=dict(written, preview=False),
                                       score_coverage=coverage)
            self.assertEqual(held.result, 0)
            self.assertFalse(held.outputs)
            self.assertNotIn('refresh', held.append.call_args.kwargs)

    def test_manual_period_reads_one_archive_without_appending_daily_scores(self):
        with TemporaryDirectory() as directory:
            target = Path(directory) / 'comparison.metrics.sealed.json'
            run = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_JOB='comparison-period',
                GORICAL_COMPARISON_FROM='2026-12-01', GORICAL_COMPARISON_TO='2026-12-02',
                GORICAL_COMPARISON_METRICS=str(target))
            self.assertEqual(target.read_bytes(), b'fixture')
        self.assertEqual(run.result, 0, run.error)
        self.assertEqual([call.args[1:3] for call in run.settle.call_args_list],
                         [('2026-12-01', 'a' * 40), ('2026-12-02', 'a' * 40)])
        self.assertEqual([call.kwargs['now']() for call in run.settle.call_args_list], [NOW, NOW])
        run.append.assert_not_called()
        report = json.loads(run.output)['report']
        self.assertEqual(report['schema'], 'GORICAL_MATCHED_OFFICIAL_PERIOD_PUBLIC_V2')
        self.assertEqual(report['eligible_matches'], 0)
        self.assertEqual([row['day_jst'] for row in report['days']], ['2026-12-01', '2026-12-02'])
        self.assertNotIn('input_evaluation_sha256', report['days'][0])
        common = report['common_cohort']
        self.assertEqual([(row['day_jst'], row['paired_races']) for row in common['days']],
                         [('2026-12-01', 0), ('2026-12-02', 0)])
        self.assertNotIn('cohorts', common)
        self.assertEqual(run.seal.call_args.kwargs['metrics']['report']['common_cohort']['cohorts'], [])
        self.assertEqual(run.seal.call_args.kwargs['report_ref'], json.loads(run.output)['evaluation_sha256'])
        self.assertEqual(run.seal.call_args.kwargs['metrics']['report']['schema'], 'GORICAL_MATCHED_OFFICIAL_PERIOD_V1')

    def test_incomplete_future_or_nonmanual_period_holds_before_checkout_or_key(self):
        first, last = '2026-12-01', '2026-12-02'
        variants = [
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_COMPARISON_FROM=first),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_COMPARISON_FROM=last, GORICAL_COMPARISON_TO=first),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_COMPARISON_FROM=first, GORICAL_COMPARISON_TO='2026-12-03'),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_COMPARISON_FROM='2026-11-01', GORICAL_COMPARISON_TO=last),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY=last,
                 GORICAL_COMPARISON_FROM=first, GORICAL_COMPARISON_TO=last),
            dict(GORICAL_COMPARISON_FROM=first, GORICAL_COMPARISON_TO=last),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_JOB='official-score',
                 GORICAL_COMPARISON_FROM=first, GORICAL_COMPARISON_TO=last),
            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY=last),
        ]
        for environment in variants:
            with self.subTest(environment=environment):
                run = self.run_entrypoint(notice(), **dict({'GITHUB_JOB': 'comparison-period'}, **environment))
                self.assertEqual(run.result, 2)
                self.assertTrue(run.intact)
                run.checkout.assert_not_called()
                run.fetch.assert_not_called()
                run.settle.assert_not_called()

    def test_closed_ticket_replay_is_read_only_and_keeps_metrics_owner_encrypted(self):
        from race_ai.gorical import score_privacy, ticket_policy_review

        receipt = dict(schema=ticket_policy_review.PUBLIC_SCHEMA, state='HELD_INSUFFICIENT_CHRONOLOGICAL_SUPPORT',
                       counts={'scored_races': 7})
        private = {'fixture_owner_metrics': {'brier': .064}}
        day = '2026-12-01'
        with (TemporaryDirectory() as directory,
              patch.object(ticket_policy_review, 'run_ticket_policy_review', return_value=(receipt, private)) as review):
            target = Path(directory) / 'comparison.metrics.sealed.json'
            run = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_JOB='comparison-period',
                GORICAL_COMPARISON_FROM=day, GORICAL_COMPARISON_TO=day, GORICAL_TICKET_POLICY_REPLAY='true',
                GORICAL_COMPARISON_METRICS=str(target))
            self.assertEqual(run.result, 0, run.error)
            self.assertEqual(target.read_bytes(), b'fixture')
        run.append.assert_not_called()
        run.settle.assert_not_called()
        self.assertEqual(review.call_args.args[1:4], ((day,), 'a' * 40, b'fixture-private'))
        self.assertEqual(run.seal.call_args.kwargs['scope'], score_privacy.TICKET_POLICY_METRICS_SCOPE)
        self.assertEqual(run.seal.call_args.kwargs['metrics']['metrics'], private)
        self.assertEqual(json.loads(run.output)['report'], receipt)
        self.assertNotIn('fixture_owner_metrics', run.output)

    def test_ticket_replay_rejects_current_day_and_missing_encrypted_output_before_key(self):
        for day, target in (('2026-12-02', 'fixture.sealed.json'), ('2026-12-01', '')):
            with self.subTest(day=day):
                run = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_JOB='comparison-period',
                    GORICAL_COMPARISON_FROM=day, GORICAL_COMPARISON_TO=day, GORICAL_TICKET_POLICY_REPLAY='true',
                    GORICAL_COMPARISON_METRICS=target)
                self.assertEqual(run.result, 2)
                self.assertTrue(run.intact)
                run.fetch.assert_not_called()
                run.seal.assert_not_called()

    def test_rider_state_audit_reads_only_the_explicit_day_and_outputs_encrypted_details(self):
        from race_ai.gorical import rider_state_audit, score_privacy

        day = '2026-12-02'
        receipt = dict(schema=rider_state_audit.PUBLIC_SCHEMA, state='OFFICIAL_RESULT_STATE_EFFECT_VERIFIED',
                       counts={'states_changed_by_official_result': 2})
        details = {'records': [{'fixture_private_revision': 'a' * 64}]}
        with TemporaryDirectory() as directory:
            target = Path(directory) / 'retained-state.sealed.json'
            with patch.object(rider_state_audit, 'audit_rider_states', return_value=(receipt, details)) as audit:
                run = self.run_entrypoint({}, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_JOB='comparison-period',
                    GORICAL_COMPARISON_FROM=day, GORICAL_COMPARISON_TO=day, GORICAL_RIDER_STATE_AUDIT='true',
                    GORICAL_COMPARISON_METRICS=str(target))
            self.assertEqual(run.result, 0, run.error)
            self.assertEqual(target.read_bytes(), b'fixture')
        audit.assert_called_once()
        self.assertEqual(audit.call_args.args[1:4], (day, 'a' * 40, b'fixture-private'))
        self.assertEqual(run.seal.call_args.kwargs['scope'], score_privacy.RIDER_STATE_AUDIT_METRICS_SCOPE)
        self.assertEqual(run.seal.call_args.kwargs['metrics']['metrics'], details)
        self.assertEqual(json.loads(run.output)['report'], receipt)
        self.assertNotIn('fixture_private_revision', run.output)
        run.append.assert_not_called()
        run.settle.assert_not_called()

    def test_rider_state_audit_passes_a_selected_scope_only_for_the_manual_day(self):
        from race_ai.gorical import rider_state_audit

        day = '2026-12-01'
        slots = ('b' * 64, 'a' * 64)
        wire = ','.join(slots)
        event = dict(inputs=dict(rider_state_audit_slots=wire))
        receipt = dict(schema=rider_state_audit.PUBLIC_SCHEMA, counts={'target_slots': 2})
        with TemporaryDirectory() as directory:
            target = Path(directory) / 'selected-state.sealed.json'
            settings = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_JOB='comparison-period',
                            GORICAL_RIDER_STATE_AUDIT='true',
                            GORICAL_COMPARISON_FROM=day, GORICAL_COMPARISON_TO=day,
                            GORICAL_COMPARISON_METRICS=str(target))
            with patch.object(rider_state_audit, 'audit_rider_states', return_value=(receipt, {'records': []})) as audit:
                result = self.run_entrypoint(event, **settings)
            self.assertEqual(result.result, 0, result.error)
            self.assertEqual(audit.call_args.kwargs['slots'], slots)
            self.assertEqual(target.read_bytes(), b'fixture')
            self.assertNotIn(slots[0], result.output)
            too_many = dict(inputs=dict(rider_state_audit_slots=','.join(str(n) * 64 for n in range(7))))
            for request, change in ((event, dict(GORICAL_RIDER_STATE_AUDIT='false')), (too_many, {}),
                                    (dict(inputs=dict(rider_state_audit_slots=42)), {})):
                held = self.run_entrypoint(request, **(settings | change))
                self.assertEqual(held.result, 2)
                held.fetch.assert_not_called()
            with (patch.object(score, 'has_verified_rider_audit', return_value=False, create=True),
                  patch.object(rider_state_audit, 'audit_rider_states', return_value=(receipt, {'records': []})) as audit):
                nightly_settings = settings | dict(GITHUB_EVENT_NAME='schedule', GITHUB_JOB='nightly-rider-state',
                                                     GORICAL_COMPARISON_FROM='', GORICAL_COMPARISON_TO='',
                                                     GORICAL_COMPARISON_METRICS=str(target.with_name('nightly.sealed.json')))
                nightly = self.run_entrypoint(dict(event, schedule=score.MATCHED_REVIEW_CRON),
                                              at=datetime(2026, 12, 5, 15, 19, tzinfo=timezone.utc),
                                              **nightly_settings)
            self.assertEqual(nightly.result, 0, nightly.error)
            self.assertNotIn('slots', audit.call_args.kwargs)
            self.assertEqual(audit.call_args.kwargs['limit'], 2)

    def test_rider_state_audit_rejects_mixed_period_and_missing_output_before_key(self):
        with TemporaryDirectory() as directory:
            settings = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_JOB='comparison-period',
                            GORICAL_COMPARISON_FROM='2026-12-01', GORICAL_COMPARISON_TO='2026-12-01',
                            GORICAL_RIDER_STATE_AUDIT='true',
                            GORICAL_COMPARISON_METRICS=str(Path(directory) / 'retained-state.sealed.json'))
            for changes in (dict(GORICAL_TICKET_POLICY_REPLAY='true'), dict(GORICAL_COMPARISON_TO='2026-12-02'),
                            dict(GORICAL_COMPARISON_METRICS='')):
                with self.subTest(changes=changes):
                    run = self.run_entrypoint({}, **dict(settings, **changes))
                    self.assertEqual(run.result, 2)
                    self.assertTrue(run.intact)
                    run.fetch.assert_not_called()

    def test_rider_state_exact_result_revision_is_private_and_requires_manual_slots(self):
        from race_ai.gorical import rider_state_audit

        revision = 'c' * 64
        slot = 'b' * 64
        inputs = dict(rider_state_audit_slots=slot, rider_state_audit_result_revision=revision)
        day = '2026-12-01'
        public = dict(schema=rider_state_audit.PUBLIC_SCHEMA, counts={'target_slots': 1})
        private = dict(records=[dict(official_revision_sha256=revision)])
        with TemporaryDirectory() as directory:
            settings = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_JOB='comparison-period',
                            GORICAL_COMPARISON_FROM=day, GORICAL_COMPARISON_TO=day,
                            GORICAL_RIDER_STATE_AUDIT='true',
                            GORICAL_COMPARISON_METRICS=str(Path(directory) / 'exact-revision.sealed.json'))
            with patch.object(rider_state_audit, 'audit_rider_states', return_value=(public, private)) as audit:
                good = self.run_entrypoint(dict(inputs=inputs), **settings)
                self.assertEqual(good.result, 0, good.error)
                self.assertEqual(audit.call_args.kwargs['result_revision_sha256'], revision)
                self.assertEqual(audit.call_args.kwargs['slots'], (slot,))
            self.assertNotIn(revision, good.output + good.error)
            self.assertEqual(good.seal.call_args.kwargs['metrics']['metrics'], private)
            for change in (dict(rider_state_audit_slots=''), dict(rider_state_audit_result_revision='x' * 64),
                           dict(rider_state_audit_result_revision=123)):
                with self.subTest(change=change):
                    held = self.run_entrypoint(dict(inputs=inputs | change), **settings)
                    self.assertEqual(held.result, 2)
                    self.assertNotIn(revision, held.output + held.error)
                    held.fetch.assert_not_called()
                    held.seal.assert_not_called()

    def test_nightly_rider_state_audit_uses_the_just_closed_day_before_future_comparison_closes(self):
        from race_ai.gorical import rider_state_audit, score_privacy

        at = datetime(2026, 12, 5, 15, 19, tzinfo=timezone.utc)
        receipt = dict(schema=rider_state_audit.PUBLIC_SCHEMA, state='OFFICIAL_RESULT_STATE_EFFECT_VERIFIED')
        details = {'records': [{'fixture_private_revision': 'b' * 64}]}
        with (TemporaryDirectory() as directory,
              patch.object(score, 'has_verified_rider_audit', return_value=False, create=True) as retained,
              patch.object(rider_state_audit, 'audit_rider_states', return_value=(receipt, details)) as audit):
            target = Path(directory) / 'nightly-retained-state.sealed.json'
            settings = dict(GITHUB_EVENT_NAME='schedule', GITHUB_JOB='nightly-rider-state',
                            GORICAL_RIDER_STATE_AUDIT='true', GORICAL_COMPARISON_METRICS=str(target))
            forged = self.run_entrypoint(dict(schedule='*/5 * * * *'), at=at, **settings)
            self.assertEqual(forged.result, 2)
            forged.fetch.assert_not_called()
            mixed = self.run_entrypoint(dict(schedule=score.MATCHED_REVIEW_CRON), at=at,
                                        GORICAL_TICKET_POLICY_REPLAY='true', **settings)
            self.assertEqual(mixed.result, 2)
            mixed.fetch.assert_not_called()
            run = self.run_entrypoint(dict(schedule=score.MATCHED_REVIEW_CRON), at=at, **settings)
            self.assertEqual(run.result, 0, run.error)
            self.assertEqual(target.read_bytes(), b'fixture')
            self.assertEqual(run.outputs, 'verified_artifact=gorical-nightly-rider-state-2026-12-05\n')
        retained.assert_called_once_with('2026-12-05', HEAD)
        audit.assert_called_once()
        self.assertEqual(audit.call_args.args[1:4], ('2026-12-05', 'a' * 40, b'fixture-private'))
        self.assertEqual(audit.call_args.kwargs['limit'], 2)
        self.assertEqual(run.seal.call_args.kwargs['scope'], score_privacy.RIDER_STATE_AUDIT_METRICS_SCOPE)
        self.assertEqual(run.seal.call_args.kwargs['metrics']['metrics'], details)
        self.assertNotIn('fixture_private_revision', run.output)
        run.append.assert_not_called()
        run.settle.assert_not_called()

    def test_authenticated_source_runs_closed_rider_audit_once_and_keeps_holds_retryable(self):
        from race_ai.gorical import rider_state_audit

        at = datetime(2026, 12, 5, 15, 38, tzinfo=timezone.utc)
        payload = notice(action=NIGHTLY_ACTION, client_payload={
            'run_id': RUN, 'run_attempt': 1, 'head_sha': HEAD, 'day': '2026-12-06',
        })
        receipt = dict(schema=rider_state_audit.PUBLIC_SCHEMA, state='HELD')
        with (TemporaryDirectory() as directory,
              patch.object(score, 'has_verified_rider_audit', create=True) as retained,
              patch.object(rider_state_audit, 'audit_rider_states', return_value=(receipt, {})) as audit):
            target = Path(directory) / 'rider-audit.sealed.json'
            settings = dict(GITHUB_EVENT_NAME='repository_dispatch', GITHUB_JOB='nightly-rider-state',
                            GITHUB_RUN_ATTEMPT='1', GORICAL_NIGHTLY_SOURCE_ADMITTED_AT=at.isoformat(),
                            GORICAL_RIDER_STATE_AUDIT='true', GORICAL_COMPARISON_METRICS=str(target))
            for changed in (dict(GORICAL_NIGHTLY_SOURCE_ADMITTED_AT=''), dict(GITHUB_RUN_ATTEMPT='2'),
                            dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_NIGHTLY_SOURCE_ADMITTED_AT='')):
                with self.subTest(changed=changed):
                    rejected = self.run_entrypoint(payload, at=at, **(settings | changed))
                    self.assertEqual(rejected.result, 2)
                    self.assertTrue(rejected.intact)
                    rejected.fetch.assert_not_called()
            retained.assert_not_called()

            retained.return_value = True
            duplicate = self.run_entrypoint(payload, at=at, **settings)
            self.assertEqual(duplicate.result, 0, duplicate.error)
            self.assertTrue(duplicate.intact)
            duplicate.fetch.assert_not_called()
            duplicate.seal.assert_not_called()
            self.assertFalse(target.exists())
            audit.assert_not_called()

            retained.side_effect = OSError('fixture unavailable')
            unknown = self.run_entrypoint(payload, at=at, **settings)
            self.assertEqual(unknown.result, 0, unknown.error)
            self.assertIn('HELD_NIGHTLY_RIDER_RETENTION_LOOKUP', unknown.output)
            self.assertTrue(unknown.intact)
            unknown.fetch.assert_not_called()
            unknown.seal.assert_not_called()
            audit.assert_not_called()

            retained.side_effect = None
            retained.return_value = False
            fresh = self.run_entrypoint(payload, at=at, **settings)
            self.assertEqual(fresh.result, 0, fresh.error)
            self.assertEqual(target.read_bytes(), b'fixture')
            self.assertEqual(fresh.outputs, '')
            self.assertEqual(audit.call_args.args[1], '2026-12-05')
            self.assertEqual(audit.call_args.kwargs['limit'], 2)
            fresh.settle.assert_not_called()

    def test_late_result_wakes_one_read_only_audit_after_verifying_the_result_archive(self):
        from race_ai.gorical import rider_state_audit, score_privacy

        at = datetime(2026, 12, 5, 15, 40, tzinfo=timezone.utc)
        day = '2026-12-05'
        payload = early_notice(day=day)
        result_ref = payload['client_payload']['result_sha256']
        result = dict(evidence_sha256=result_ref, producer_run_id=str(RUN), producer_commit=HEAD,
                      observed_at=(at - timedelta(minutes=3)).isoformat())
        receipt = dict(schema=rider_state_audit.PUBLIC_SCHEMA, state='OFFICIAL_RESULT_STATE_EFFECT_VERIFIED')
        window = json.dumps(dict(started_at=(at - timedelta(minutes=50)).isoformat(), completed_at=None))
        with (TemporaryDirectory() as directory,
              patch.object(score, 'has_verified_rider_audit', return_value=False) as retained,
              patch.object(rider_state_audit, 'audit_rider_states', return_value=(receipt, {})) as audit):
            target = Path(directory) / 'rider-audit.sealed.json'
            settings = dict(at=at, archive_day=day, archive_results={'slot': [result]},
                            GITHUB_JOB='nightly-rider-state', GITHUB_RUN_ATTEMPT='1',
                            GORICAL_NIGHTLY_RIDER_RESULT_ADMITTED_AT=at.isoformat(),
                            GORICAL_RESULT_WRITER_WINDOW=window, GORICAL_RIDER_STATE_AUDIT='true',
                            GORICAL_COMPARISON_METRICS=str(target))
            stale_result = dict(result, observed_at=(at - timedelta(minutes=41)).isoformat())
            for rejected in (
                    self.run_entrypoint(payload, **(settings | dict(archive_results={'slot': [stale_result]}))),
                    self.run_entrypoint(payload, **(settings | dict(archive_results={}))),
                    self.run_entrypoint(early_notice(day='2026-12-04'), **settings)):
                self.assertEqual(rejected.result, 2)
                rejected.seal.assert_not_called()
                rejected.append.assert_not_called()
            audit.assert_not_called()
            self.assertFalse(target.exists())

            fresh = self.run_entrypoint(payload, **settings)
            self.assertEqual(fresh.result, 0, fresh.error)
            self.assertEqual(target.read_bytes(), b'fixture')
            self.assertEqual(fresh.outputs, 'verified_artifact=gorical-nightly-rider-state-2026-12-05\n')
            self.assertEqual(json.loads(fresh.output.splitlines()[0])['early_result_source'], payload['client_payload'])
            fresh.read_cipher.assert_called_once_with(result)
            fresh.append.assert_not_called()
            fresh.settle.assert_not_called()
            self.assertEqual(audit.call_args.args[1:4], (day, 'a' * 40, b'fixture-private'))
            self.assertEqual(audit.call_args.kwargs['limit'], 2)
            self.assertEqual(fresh.seal.call_args.kwargs['scope'], score_privacy.RIDER_STATE_AUDIT_METRICS_SCOPE)

            retained.return_value = True
            duplicate = self.run_entrypoint(payload, **settings)
            self.assertEqual(duplicate.result, 0, duplicate.error)
            self.assertIn('NIGHTLY_RIDER_AUDIT_ALREADY_VERIFIED', duplicate.output)
            duplicate.fetch.assert_not_called()
            duplicate.seal.assert_not_called()
            audit.assert_called_once()

    def test_champion_monitor_audit_reads_one_exact_daily_cipher_without_rescoring(self):
        revision = 'f' * 64
        reported = {'schema': 'GORICAL_CHAMPION_DAILY_MONITOR_V1', 'counts': {'champion_scored': 2}}
        reader = Mock(return_value=(reported, b'previously retained ciphertext'))
        monitor = SimpleNamespace(read_champion_monitor=reader)
        with (TemporaryDirectory() as directory,
              patch.dict(sys.modules, {'race_ai.gorical.champion_monitor': monitor})):
            output = Path(directory) / 'metrics.sealed.json'
            native = dict(GITHUB_JOB='comparison-period', GITHUB_EVENT_NAME='workflow_dispatch',
                          GORICAL_COMPARISON_FROM='2026-12-02', GORICAL_COMPARISON_TO='2026-12-02',
                          GORICAL_CHAMPION_SCORE_REVISION=revision, GORICAL_COMPARISON_METRICS=str(output))
            run = self.run_entrypoint({}, **native)
            self.assertEqual(run.result, 0, run.error)
            reader.assert_called_once()
            self.assertEqual(reader.call_args.args[1:], ('a' * 40, '2026-12-02', revision, b'fixture-private'))
            self.assertEqual(json.loads(run.output)['champion_monitor'], reported)
            self.assertEqual(output.read_bytes(), b'previously retained ciphertext')
            self.assertNotIn('previously retained ciphertext', run.output)
            run.settle.assert_not_called()
            run.append.assert_not_called()
            run.seal.assert_not_called()
            for changed in ({'GITHUB_JOB': 'official-score'}, {'GORICAL_COMPARISON_FROM': '2026-12-01'},
                            {'GORICAL_TICKET_POLICY_REPLAY': 'true'}, {'GORICAL_RIDER_STATE_AUDIT': 'true'},
                            {'GORICAL_CHAMPION_SCORE_REVISION': 'malformed'}, {'GORICAL_COMPARISON_METRICS': ''}):
                with self.subTest(changed=changed):
                    refused = self.run_entrypoint({}, **(native | changed))
                    self.assertEqual(refused.result, 2)
                    refused.fetch.assert_not_called()
            self.assertEqual(reader.call_count, 1)

    def test_champion_monitor_observes_only_a_new_daily_score(self):
        reported = {'schema': 'GORICAL_CHAMPION_DAILY_MONITOR_V1', 'counts': {'champion_scored': 1}}
        observe = Mock(return_value=reported)
        monitor = SimpleNamespace(champion_daily_monitor=observe)
        settings = dict(GITHUB_EVENT_NAME='workflow_dispatch', GORICAL_SCORE_DAY='2026-12-02',
                        score_counts=dict(scored=3, verified_originals=4, result_revisions_in_index=3))
        with patch.dict(sys.modules, {'race_ai.gorical.champion_monitor': monitor}):
            saved = self.run_entrypoint({}, saved={'written': True, 'revision': 'd' * 40}, **settings)
            self.assertEqual(saved.result, 0, saved.error)
            row = json.loads(saved.output.splitlines()[0])
            self.assertEqual(row['champion_monitor'], reported)
            self.assertEqual(observe.call_args.args[1], row['report'])
            self.assertEqual(observe.call_args.kwargs,
                             dict(official_index_commit='a' * 40, scoring_code_commit='b' * 40))

            duplicate = self.run_entrypoint({}, saved={'written': False, 'revision': 'd' * 40}, **settings)
            self.assertNotIn('champion_monitor', duplicate.output)
            self.assertEqual(observe.call_count, 1)

            observe.side_effect = ValueError('private diagnostic')
            held = self.run_entrypoint({}, saved={'written': True, 'revision': 'd' * 40}, **settings)
            self.assertEqual(held.result, 0, held.error)
            self.assertEqual(json.loads(held.output.splitlines()[0])['champion_monitor']['state'],
                             'HELD_CHAMPION_MONITOR_INPUT')
            self.assertNotIn('private diagnostic', held.output)

    def test_revision_screen_reuses_the_protected_reader_and_owner_metrics(self):
        from race_ai.gorical import rider_state_revision_screen, score_privacy

        day = '2026-12-02'
        receipt = dict(schema=rider_state_revision_screen.PUBLIC_SCHEMA, counts={'verified_pairs': 1})
        details = {'records': [{'private_fixture_revision': 'f' * 64}]}
        with TemporaryDirectory() as directory:
            out = Path(directory) / 'revision-screen.sealed.json'
            native = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_JOB='comparison-period',
                          GORICAL_COMPARISON_FROM=day, GORICAL_COMPARISON_TO=day,
                          GORICAL_RIDER_STATE_REVISION_SCREEN='true', GORICAL_COMPARISON_METRICS=str(out))
            with patch.object(rider_state_revision_screen, 'screen_rider_state_revisions',
                              return_value=(receipt, details)) as screen:
                accepted = self.run_entrypoint({}, **native)
                for changed in (dict(GORICAL_RIDER_STATE_AUDIT='true'), dict(GORICAL_TICKET_POLICY_REPLAY='true'),
                                dict(GORICAL_COMPARISON_TO='2026-12-03'), dict(GORICAL_COMPARISON_METRICS='')):
                    held = self.run_entrypoint({}, **(native | changed))
                    self.assertEqual(held.result, 2)
                    held.fetch.assert_not_called()
            self.assertEqual(out.read_bytes(), b'fixture')
        self.assertEqual(accepted.result, 0, accepted.error)
        screen.assert_called_once()
        self.assertEqual(screen.call_args.args[1:4], (day, 'a' * 40, b'fixture-private'))
        self.assertEqual(accepted.seal.call_args.kwargs['scope'], score_privacy.RIDER_STATE_AUDIT_METRICS_SCOPE)
        self.assertEqual(accepted.seal.call_args.kwargs['metrics']['metrics'], details)
        self.assertEqual(json.loads(accepted.output)['report'], receipt)
        self.assertNotIn('private_fixture_revision', accepted.output)
        accepted.append.assert_not_called()
        accepted.settle.assert_not_called()

    def test_nightly_ticket_replay_waits_for_registered_close_and_new_official_results(self):
        from race_ai.gorical import score_privacy, ticket_policy_review

        at = datetime(2026, 12, 9, 15, 19, tzinfo=timezone.utc)
        event = dict(schedule=score.MATCHED_REVIEW_CRON)
        receipt = dict(schema=ticket_policy_review.PUBLIC_SCHEMA,
                       state='HELD_INSUFFICIENT_CHRONOLOGICAL_SUPPORT', counts={'scored_races': 0})
        with (TemporaryDirectory() as directory,
              patch.object(score, 'has_verified_ticket_review', return_value=False, create=True),
              patch.object(ticket_policy_review, 'run_ticket_policy_review', return_value=(receipt, {})) as review):
            target = Path(directory) / 'nightly.metrics.sealed.json'
            configured = dict(GITHUB_JOB='comparison-period', GITHUB_EVENT_NAME='schedule',
                              GORICAL_TICKET_POLICY_REPLAY='true', GORICAL_COMPARISON_METRICS=str(target))
            early = self.run_entrypoint(event, **configured)
            self.assertEqual((early.result, early.intact), (0, True))
            self.assertEqual(json.loads(early.output)['state'], 'HELD_REGISTERED_COMPARISON_OPEN')
            early.fetch.assert_not_called()
            no_new_results = self.run_entrypoint(event, at=at, **configured)
            self.assertEqual(no_new_results.result, 0)
            self.assertEqual(json.loads(no_new_results.output)['state'], 'HELD_NO_NEW_COMPLETED_DAY_RESULTS')
            review.assert_not_called()
            self.assertFalse(target.exists())
            results = {'202612092801': [dict(observed_at='2026-12-09T10:00:00+00:00')]}
            ready = self.run_entrypoint(event, at=at, archive_results=results, **configured)
            self.assertEqual(ready.result, 0, ready.error)
            self.assertEqual(target.read_bytes(), b'fixture')
            self.assertEqual(ready.outputs, '')
        review.assert_called_once()
        days = review.call_args.args[1]
        self.assertEqual((days[0], days[-1], len(days)), ('2026-12-04', '2026-12-09', 6))
        ready.append.assert_not_called()
        ready.settle.assert_not_called()
        self.assertEqual(ready.seal.call_args.kwargs['scope'], score_privacy.TICKET_POLICY_METRICS_SCOPE)

    def test_nightly_ticket_replay_accepts_authenticated_source_without_repeating_the_same_day(self):
        from race_ai.gorical import ticket_policy_review

        at = datetime(2026, 12, 9, 15, 19, tzinfo=timezone.utc)
        open_at = at - timedelta(days=1)
        payload = notice(action=NIGHTLY_ACTION, client_payload={
            'run_id': RUN, 'run_attempt': 1, 'head_sha': HEAD, 'day': '2026-12-10',
        })
        receipt = dict(schema=ticket_policy_review.PUBLIC_SCHEMA, state='REPLAYED_RESEARCH_ONLY')
        with (TemporaryDirectory() as directory, patch.object(score, 'has_verified_ticket_review', create=True) as retained,
              patch.object(ticket_policy_review, 'run_ticket_policy_review', return_value=(receipt, {})) as review):
            target = Path(directory) / 'ticket-review.sealed.json'
            settings = dict(GITHUB_EVENT_NAME='repository_dispatch', GITHUB_JOB='comparison-period',
                            GITHUB_RUN_ATTEMPT='1', GORICAL_NIGHTLY_SOURCE_ADMITTED_AT=at.isoformat(),
                            GORICAL_TICKET_POLICY_REPLAY='true', GORICAL_COMPARISON_METRICS=str(target))
            opened = self.run_entrypoint(notice(action=NIGHTLY_ACTION, client_payload=payload['client_payload'] |
                                        {'day': '2026-12-09'}), at=open_at,
                                        **(settings | {'GORICAL_NIGHTLY_SOURCE_ADMITTED_AT': open_at.isoformat()}))
            self.assertEqual(opened.result, 0, opened.error)
            self.assertEqual(json.loads(opened.output)['state'], 'HELD_REGISTERED_COMPARISON_OPEN')
            opened.fetch.assert_not_called()
            for invalid in ({'GORICAL_NIGHTLY_SOURCE_ADMITTED_AT': ''}, {'GITHUB_RUN_ATTEMPT': '2'}):
                rejected = self.run_entrypoint(payload, at=at, **(settings | invalid))
                self.assertEqual(rejected.result, 2)
                rejected.fetch.assert_not_called()
            retained.assert_not_called()

            retained.return_value = True
            duplicate = self.run_entrypoint(payload, at=at, **settings)
            self.assertEqual(duplicate.result, 0, duplicate.error)
            self.assertEqual(json.loads(duplicate.output)['state'], 'NIGHTLY_TICKET_REVIEW_ALREADY_VERIFIED')
            duplicate.fetch.assert_not_called()
            review.assert_not_called()
            self.assertFalse(target.exists())

            retained.side_effect = OSError('fixture unavailable')
            unknown = self.run_entrypoint(payload, at=at, **settings)
            self.assertEqual(unknown.result, 0, unknown.error)
            self.assertEqual(json.loads(unknown.output)['state'], 'HELD_NIGHTLY_TICKET_RETENTION_LOOKUP')
            unknown.fetch.assert_not_called()

            retained.side_effect = None
            retained.return_value = False
            results = {'slot': [dict(observed_at=(at - timedelta(minutes=30)).isoformat())]}
            review.return_value = (dict(receipt, state='HELD_INSUFFICIENT_CHRONOLOGICAL_SUPPORT'), {})
            held = self.run_entrypoint(payload, at=at, archive_results=results, **settings)
            self.assertEqual(held.result, 0, held.error)
            self.assertEqual(held.outputs, '')
            self.assertEqual(target.read_bytes(), b'fixture')
            target.unlink()
            review.return_value = (receipt, {})
            fresh = self.run_entrypoint(payload, at=at, archive_results=results, **settings)
            self.assertEqual(fresh.result, 0, fresh.error)
            self.assertEqual(fresh.outputs, 'verified_artifact=gorical-nightly-ticket-review-2026-12-09\n')
            self.assertEqual(target.read_bytes(), b'fixture')
            fresh.append.assert_not_called()
            fresh.settle.assert_not_called()
            self.assertEqual(review.call_count, 2)
            self.assertEqual(review.call_args.args[1], tuple(f'2026-12-{day:02d}' for day in range(4, 10)))
            self.assertTrue(all(call.args == ('2026-12-09', HEAD) for call in retained.call_args_list))
