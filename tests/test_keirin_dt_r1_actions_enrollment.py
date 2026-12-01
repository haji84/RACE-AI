from datetime import datetime, timedelta, timezone
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

from scripts import keirin_dt_r1_actions_enrollment as enroll
from scripts.keirin_dt_r1_actions_followup import PROSPECTIVE_BASE, PROSPECTIVE_READERS


NOW = datetime(2026, 12, 2, 0, tzinfo=timezone.utc)
DAY = '2026-12-02'
PIN = 'a' * 40
CHECKOUT = 'b' * 40


def index(**overrides):
    data = dict(schema=enroll.INDEX_SCHEMA, day_jst=DAY, registry={'kind': 'registry'},
                originals={'202612020101': {'cutoff_at': '2026-12-02T10:17:00+09:00',
                                            'baseline_cipher_sha256': 'a' * 64}}, results={})
    return dict(data, **overrides)


class EligibilityTests(unittest.TestCase):
    def test_first_cutoff_preserves_day_and_t15(self):
        cutoff = enroll.eligible_deadline(index(), DAY, NOW)
        self.assertEqual(cutoff.isoformat(), '2026-12-02T01:02:00+00:00')

    def test_saved_outcome_no_input_or_earlier_cutoff_holds(self):
        for invalid in (
            index(results={'202612020101': [{}]}), index(registry=None), index(originals={}),
            index(originals={'early': {'cutoff_at': '2026-12-02T09:14:59+09:00'},
                             'later': {'cutoff_at': '2026-12-02T10:17:00+09:00'}}),
            index(originals={'later': {'cutoff_at': '2026-12-03T01:17:00+09:00'}}),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(enroll.Hold):
                enroll.eligible_deadline(invalid, DAY, NOW)


class StudyHistoryTests(unittest.TestCase):
    def test_bounded_jst_history_uses_both_ends_in_the_github_query(self):
        api = Mock(return_value={'workflow_runs': [], 'total_count': 0})
        with patch.object(enroll, 'metadata', api):
            result = enroll._runs_for_study(Mock(), 8, NOW, enroll.STUDY_START,
                                           before=NOW.astimezone(enroll.JST).date())
        self.assertEqual(result, {})
        endpoint = api.call_args.args[1]
        self.assertEqual(parse_qs(urlsplit(endpoint).query)['created'],
                         ['2026-11-30T15:00:00Z..2026-12-01T14:59:59Z'])


    def test_schedule_recovers_only_a_canonically_verified_official_readback(self):
        fake_push = dict(id=18, event='push', run_attempt=1)
        eligible = dict(id=19, event='workflow_dispatch', run_attempt=1)
        with patch.object(enroll, 'metadata', return_value=dict(workflow_runs=[fake_push, eligible], total_count=2)), \
             patch.object(enroll, 'verify_official_wake', return_value=19) as verify:
            self.assertEqual(enroll.verify_scheduled_primary_wake(None, NOW), 19)
            self.assertEqual(verify.call_args.args[1]['workflow_run'], eligible)
            with patch.object(enroll, 'metadata', return_value=fake_push):
                with self.assertRaises(enroll.Hold):
                    enroll.verify_scheduled_primary_wake(None, NOW, 19)


class StartTests(unittest.TestCase):
    def setUp(self):
        self.clock = Mock(return_value=NOW)
        self.gh = Mock(return_value=b'{"workflow_run_id":12345}')
        self.client = Mock()
        for name, value in (
            ('main_head', CHECKOUT), ('_workflow_id', 8), ('_runs_for_study', {}),
            ('_archive_tip', PIN), ('_index_at_tip', index()), ('_verified_days', set()),
            ('_queue_clear', None), ('_claims', []), ('_require_claim', None),
        ):
            patcher = patch.object(enroll, name, return_value=value)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def attempt(self, *, write=True):
        claim = (123, 456, PIN) if write else None
        return enroll.start_once(self.gh, self.client, checkout_sha=CHECKOUT, now=self.clock, claim=claim)

    def test_dispatch_confirms_exact_successor_id(self):
        self.assertEqual(self.attempt()['baseline_run_id'], 12345)
        request, = self.gh.call_args.args
        self.assertIn('return_run_details=true', request)
        self.assertIn('inputs[mode]=' + PROSPECTIVE_BASE, request)
        self.assertIn('inputs[dossier_day]=' + DAY, request)
        self.assertIn('inputs[dt_r1_prospective_followup]=true', request)
        self._queue_clear.assert_called_once()
        self._require_claim.assert_called_once_with(self.gh, DAY, checkout_sha=CHECKOUT, run_id=123, artifact_id=456)
        self.assertEqual(self._runs_for_study.call_count, 3)

    def test_dry_run_reaches_eligibility_with_no_write(self):
        self.assertEqual(self.attempt(write=False)['state'], 'READY_PROSPECTIVE_BASELINE')
        self.gh.assert_not_called()
        self._queue_clear.assert_called_once()

    def test_regular_daily_forecast_uses_a_separate_claim_and_pinned_source(self):
        plan = enroll.start_once(self.gh, self.client, checkout_sha=CHECKOUT, now=self.clock, primary=True,
                                 primary_evidence=dict(day_jst=DAY, run_id=19, originals={'202612020101': 'a'*64}))
        self.assertEqual(plan['state'], 'READY_PRIMARY_DT_SHADOW')
        self.assertEqual(plan['source_index_commit'], PIN)
        self.assertEqual(self._runs_for_study.call_args.kwargs, {'include_primary_shadow': True})
        self._verified_days.assert_not_called()
        self.gh.assert_not_called()
        result = enroll.start_once(self.gh, self.client, checkout_sha=CHECKOUT, now=self.clock,
                                   primary=True, claim=(123, 456, PIN),
                                   primary_evidence=dict(day_jst=DAY, run_id=19, originals={'202612020101': 'a'*64}))
        self.assertEqual(result['state'], 'DISPATCHED_PRIMARY_DT_SHADOW')
        request, = self.gh.call_args.args
        self.assertIn('inputs[mode]=dt-r1-shadow', request)
        self.assertIn('inputs[dt_r1_probability_archive]=' + PIN, request)
        self.assertNotIn('inputs[dt_r1_prospective_followup]=true', request)

    def test_primary_readback_must_exist_at_the_official_source_pin(self):
        evidence = dict(day_jst=DAY, run_id=19, originals={'202612020101': 'c'*64})
        result = enroll.start_once(self.gh, self.client, checkout_sha=CHECKOUT, now=self.clock,
                                   primary=True, primary_evidence=evidence)
        self.assertEqual(result['state'], 'HOLD_PRIMARY_DT_READBACK_INDEX_MISMATCH')
        self.gh.assert_not_called()

    def test_existing_daily_shadow_attempt_is_not_repeated(self):
        self._runs_for_study.return_value = {'45': (
            dict(created_at='2026-12-01T23:58:00Z', conclusion='failure'), ('dt-r1-shadow', '-', '-'))}
        result = enroll.start_once(self.gh, self.client, checkout_sha=CHECKOUT, now=self.clock, primary=True)
        self.assertEqual(result['state'], 'HOLD_PRIMARY_DT_SHADOW_ALREADY_ATTEMPTED')
        self.gh.assert_not_called()

    def test_failed_baseline_still_counts_as_todays_attempt(self):
        self._runs_for_study.return_value = {
            '19': ({'created_at': NOW.isoformat(), 'status': 'completed', 'conclusion': 'failure'},
                   (PROSPECTIVE_BASE, '-', '-')),
        }
        self.assertEqual(self.attempt()['state'], 'HOLD_PROSPECTIVE_BASELINE_ALREADY_ATTEMPTED')
        self.gh.assert_not_called()

    def test_first_three_prospective_verifications_close_enrollment(self):
        self._verified_days.return_value = {'2026-12-01', '2026-11-30', '2026-11-29'}
        self.assertEqual(self.attempt()['state'], 'STOP_PROSPECTIVE_THREE_VERIFIED_DAYS')
        self.gh.assert_not_called()

    def test_archive_tip_changed_and_midnight_race_do_not_dispatch(self):
        self._archive_tip.side_effect = [PIN, 'c' * 40]
        self.assertEqual(self.attempt()['state'], 'HOLD_PROSPECTIVE_ARCHIVE_CHANGED')
        self._archive_tip.side_effect = None
        self.clock.side_effect = [NOW, datetime(2026, 12, 2, 15, tzinfo=timezone.utc)]
        self.assertEqual(self.attempt()['state'], 'HOLD_PROSPECTIVE_ENROLLMENT_TIME_CHANGED')
        self.gh.assert_not_called()

    def test_busy_queue_stops_before_a_claim_can_be_uploaded(self):
        self._queue_clear.side_effect = enroll.Hold('HOLD_SHARED_RESULT_QUEUE')
        self.assertEqual(self.attempt(write=False)['state'], 'HOLD_SHARED_RESULT_QUEUE')
        self.gh.assert_not_called()

    def test_a_durable_previous_claim_stops_a_new_attempt(self):
        self._claims.return_value = [{'id': 21}]
        self.assertEqual(self.attempt(write=False)['state'], 'HOLD_PROSPECTIVE_ENROLLMENT_ALREADY_CLAIMED')
        self.gh.assert_not_called()

    def test_unverified_claim_stops_without_posting(self):
        self._require_claim.side_effect = enroll.Hold('HOLD_PROSPECTIVE_ENROLLMENT_CLAIM_UNVERIFIED')
        self.assertEqual(self.attempt()['state'], 'HOLD_PROSPECTIVE_ENROLLMENT_CLAIM_UNVERIFIED')
        self.gh.assert_not_called()

    def test_unconfirmed_post_never_retries_in_this_run(self):
        self.gh.return_value = b'{}'
        self.assertEqual(self.attempt()['state'], 'HOLD_PROSPECTIVE_ENROLLMENT_DISPATCH_UNCONFIRMED')
        self.gh.assert_called_once()


class HistoryTests(unittest.TestCase):
    def test_ineligible_late_day_does_not_poison_next_verified_days(self):
        runs = {}
        deadlines = {}
        for day_number in range(1, 5):
            base_id = str(day_number * 100)
            deadline = datetime(2026, 12, day_number, 1, tzinfo=timezone.utc)
            deadlines[base_id] = deadline
            baseline = dict(id=int(base_id), created_at=(deadline - timedelta(hours=1)).isoformat(),
                            status='completed', conclusion='success', run_attempt=1)
            runs[base_id] = (baseline, (PROSPECTIVE_BASE, '-', '-'))
            for serial, mode in enumerate(PROSPECTIVE_READERS, 1):
                identifier = str(int(base_id) + serial)
                reader = dict(baseline, id=int(identifier))
                reader['job_completed_at'] = deadline + timedelta(minutes=1 if day_number == 1 else -1)
                runs[identifier] = (reader, (mode, str(int(identifier) + 10), base_id))
        with (
            patch.object(enroll, '_prospective_evidence', side_effect=lambda client, run, frozen, past:
                         (None, None, deadlines[str(run['id'])])),
            patch.object(enroll, '_prospective_receipt', side_effect=lambda client, run, past:
                         {'completed_at': run['job_completed_at']}),
            patch.object(enroll, '_prospective_verified_reader', return_value={'verified_readback_run_id': '7'}) as verify,
        ):
            result = enroll._verified_days(Mock(), runs, datetime(2026, 12, 5, 1, tzinfo=timezone.utc))
        self.assertEqual(result, {'2026-12-02', '2026-12-03', '2026-12-04'})
        self.assertEqual(verify.call_count, 6)


class OfficialWakeTests(unittest.TestCase):
    def wake(self, *, conclusion='success', readback='success'):
        root = dict(id=enroll.REPO_ID, full_name=enroll.REPO)
        run = dict(id=11, head_sha=CHECKOUT, head_branch='main', path=enroll.OFFICIAL_WORKFLOW_PATH,
                   repository=root, head_repository=root, workflow_id=80, run_attempt=1,
                   status='completed', conclusion=conclusion, event='schedule', updated_at=NOW.isoformat())
        jobs = [dict(name=name, run_id=11, run_attempt=1, head_sha=CHECKOUT, status='completed',
                     conclusion=status) for name, status in (
                        (enroll.CAPTURE_JOB, 'success'), (enroll.READBACK_JOB, readback))]
        return dict(action='completed', workflow_run=run), run, jobs

    def test_trusted_official_capture_and_independent_readback_can_wake_enrollment(self):
        payload, run, jobs = self.wake()
        with patch.object(enroll, 'active_official_workflow', return_value=80):
            with patch.object(enroll, 'metadata', side_effect=[run, dict(jobs=jobs, total_count=2)]):
                self.assertEqual(enroll.verify_official_wake(Mock(), payload, NOW), 11)

    def test_primary_wake_authenticates_nonempty_readback_for_exact_day(self):
        payload, run, jobs = self.wake()
        jobs[1].update(started_at='2026-12-01T23:52:00Z', completed_at='2026-12-01T23:58:00Z')
        proof = dict(schema=enroll.READBACK_SCHEMA, day_jst=DAY, independently_verified=1, new_archived=1,
                     records=[dict(race_id='202612020101', cipher_sha256='a'*64,
                                   state='SECOND_RUNNER_GITHUB_SHA_CONFIRMED')])
        for changed, eligible in (({}, True), ({'day_jst': '2026-12-01'}, False),
                                  ({'independently_verified': 0}, False)):
            with patch.object(enroll, 'active_official_workflow', return_value=80), \
                 patch.object(enroll, 'metadata', side_effect=[run, dict(jobs=jobs, total_count=2)]), \
                 patch.object(enroll, 'safe_job_report', return_value=dict(proof, **changed)):
                if eligible:
                    evidence = enroll.verify_official_wake(Mock(), payload, NOW, primary=True)
                    self.assertEqual(evidence['originals'], {'202612020101': 'a'*64})
                else:
                    with self.assertRaises(enroll.Hold):
                        enroll.verify_official_wake(Mock(), payload, NOW, primary=True)

    def test_skipped_readback_and_cancelled_workflow_do_not_wake_enrollment(self):
        for conclusion, readback in (('success', 'skipped'), ('cancelled', 'success')):
            with self.subTest(conclusion=conclusion, readback=readback):
                payload, run, jobs = self.wake(conclusion=conclusion, readback=readback)
                with patch.object(enroll, 'active_official_workflow', return_value=80):
                    with patch.object(enroll, 'metadata', side_effect=[run, dict(jobs=jobs, total_count=2)]):
                        with self.assertRaises(enroll.Hold):
                            enroll.verify_official_wake(Mock(), payload, NOW)
