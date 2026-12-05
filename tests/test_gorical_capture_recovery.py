"""Protect the source budget and the forecast deadline during a hosted retry."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from scripts import keirin_gorical_capture_recovery as recovery
from scripts import keirin_official_sp_watchdog as official


NOW = datetime(2026, 12, 4, 23, 54, tzinfo=timezone.utc)
DAY = '2026-12-05'
HEAD = 'a' * 40
ARCHIVE = 'b' * 40
LAST = (NOW - timedelta(hours=3), NOW - timedelta(hours=2))
BASE = {
    'repository': {'id': official.REPO_ID}, 'head_repository': {'id': official.REPO_ID},
    'head_branch': 'main', 'path': official.WORKFLOW_PATH, 'workflow_id': 77,
    'run_attempt': 1, 'head_sha': HEAD, 'created_at': NOW.isoformat(),
    'status': 'in_progress', 'event': 'workflow_dispatch',
}


def original(number, *, cutoff=None, observed=None):
    race = f'2026120574{number:02}'
    return race, dict(race_id=race, kind='original', cutoff_at=(cutoff or NOW + timedelta(hours=1)).isoformat(),
                      observed_at=(observed or NOW - timedelta(hours=3)).isoformat())


def index(*rows):
    return dict(schema=recovery.evidence.INDEX_SCHEMA, day_jst=DAY, registry={'observed_at': LAST[0].isoformat()},
                originals=dict(rows))


def summary(status=502, purpose='OFFICIAL_HISTORY_RESULT', denied=False):
    diagnostic = dict(schema='RACE_AI_KEIRIN_OFFICIAL_SP_DIAGNOSTIC_V1', reason='HTTP_ERROR', stage='HTTP_RESPONSE',
                      purpose=purpose, observed_at=(LAST[0] + timedelta(minutes=1)).isoformat(), http_status=status,
                      method='POST', source_host='keirin.jp', source_path='/sp/race')
    return dict(schema=official.CAPTURE_SCHEMA, day_jst=DAY, state='HOLD_OFFICIAL_SP_SOURCE_UNAVAILABLE',
                provider_denied=denied, source_or_forecast_plaintext_exposed=False, source_requests=124,
                statuses={'SOURCE_CAPTURE_BUDGET_PENDING': 1}, safe_diagnostics=[diagnostic])


class CaptureRecoveryTests(TestCase):
    def test_existing_scheduled_result_notice_must_match_the_server_and_be_recent(self):
        trigger = dict(BASE, id=31, path=recovery.RESULT_PATH,
                       workflow_id=recovery.RESULT_WORKFLOW_ID, event='schedule', status='completed',
                       conclusion='success', updated_at=(NOW - timedelta(minutes=1)).isoformat())
        payload = {'action': 'completed', 'workflow_run': trigger}
        with patch.object(official, 'metadata', return_value=trigger):
            recovery.check_trigger(Mock(), payload, 'workflow_run', NOW)
            with self.assertRaises(official.Hold):
                recovery.check_trigger(Mock(), {**payload, 'workflow_run': dict(trigger, head_repository={'id': 42})},
                                       'workflow_run', NOW)
            with self.assertRaises(official.Hold):
                recovery.check_trigger(Mock(), payload, 'workflow_run', NOW + timedelta(minutes=31))

    def test_open_window_uses_only_prior_same_day_cutoffs_with_time_for_t15(self):
        rows = [original(1), original(2, cutoff=NOW + timedelta(minutes=44)),
                original(3, observed=NOW + timedelta(seconds=1)),
                original(4, cutoff=NOW + timedelta(hours=5))]
        self.assertEqual(recovery.open_cutoffs(index(*rows), DAY, NOW), 1)
        self.assertFalse(recovery.open_cutoffs(index(*rows[1:]), DAY, NOW))
        with self.assertRaises(official.Hold):
            recovery.open_cutoffs(index(original(1, cutoff=NOW + timedelta(days=1))), DAY, NOW)

    def test_only_the_exact_temporary_official_history_failure_can_enrol(self):
        for value in (summary(403), summary(429), summary(502, 'OFFICIAL_CARD'), summary(denied=True),
                      dict(summary(), source_lease_finish_failed=True), dict(summary(), statuses={})):
            with self.subTest(value=value), self.assertRaises(official.Hold):
                recovery.history_outage(value, DAY, *LAST, NOW)
        self.assertEqual(recovery.history_outage(summary(), DAY, *LAST, NOW),
                         LAST[0] + timedelta(minutes=1))

    def test_the_target_does_not_treat_its_own_run_as_a_competitor(self):
        with patch.object(official, 'metadata', return_value={'total_count': 1, 'workflow_runs': [dict(BASE, id=22)]}):
            recovery.require_no_newer_run(Mock(), 77, LAST[1], NOW, current=22)
            with self.assertRaisesRegex(official.Hold, 'HOLD_CAPTURE_RECOVERY_NEWER_PRODUCER'):
                recovery.require_no_newer_run(Mock(), 77, LAST[1], NOW)
        rows = [dict(BASE, id=22), dict(BASE, id=23, event='schedule')]
        with patch.object(official, 'metadata', return_value={'total_count': 2, 'workflow_runs': rows}):
            with self.assertRaisesRegex(official.Hold, 'HOLD_CAPTURE_RECOVERY_NEWER_PRODUCER'):
                recovery.require_no_newer_run(Mock(), 77, LAST[1], NOW, current=22)

    def test_dispatch_uses_the_existing_mode_with_a_bound_claim(self):
        gh = Mock(return_value=b'{"workflow_run_id": 23}')
        self.assertEqual(recovery.dispatch(gh, HEAD, DAY, 185), 23)
        looked = gh.call_args.args[0]
        self.assertIn(official.WORKFLOW_API + '/dispatches', looked)
        for item in ('inputs[mode]=official-capture-only', f'inputs[official_capture_head]={HEAD}',
                     f'inputs[official_capture_day]={DAY}', 'inputs[official_capture_recovery_claim]=185'):
            self.assertIn(item, looked)
        gh.return_value = b'{"id": 23}'
        with self.assertRaisesRegex(official.Hold, 'HOLD_CAPTURE_RECOVERY_DISPATCH_UNCONFIRMED'):
            recovery.dispatch(gh, HEAD, DAY, 185)

    def test_claim_requires_the_trusted_watchdog_job_and_rejects_tampering(self):
        def time(minutes):
            return (NOW + timedelta(minutes=minutes)).isoformat()

        plan = dict(schema=recovery.SCHEMA, day=DAY, head=HEAD, watch_run_id=55,
                    previous_capture_run_id=21, archive_commit=ARCHIVE, prepared_at=time(-5),
                    capture_finished_at=LAST[1].isoformat(), upcoming_cutoffs=1)
        buf = BytesIO()
        with ZipFile(buf, 'w') as archive:
            archive.writestr(recovery.CLAIM_FILE, json.dumps(plan))
        raw = buf.getvalue()
        artifact = dict(id=185, name=recovery.CLAIM_PREFIX + DAY, expired=False,
                        created_at=time(-3), digest='sha256:' + sha256(raw).hexdigest(),
                        size_in_bytes=len(raw), workflow_run=dict(id=55, repository_id=official.REPO_ID,
                            head_repository_id=official.REPO_ID, head_branch='main', head_sha=HEAD))
        watch = dict(BASE, id=55, workflow_id=recovery.WATCH_WORKFLOW_ID, path=recovery.WATCH_PATH, event='schedule')
        steps = [dict(name=name, status='completed', conclusion='success',
                      started_at=time(start), completed_at=time(end)) for name, start, end in (
            ('Check for a verified gap in the official capture schedule', -6, -4),
            ('Preserve one capture recovery claim per JST day', -4, -2),
        )]
        job = dict(name='trusted-fallback', run_id=55, head_sha=HEAD, run_attempt=1, steps=steps)
        listing = {'total_count': 1, 'artifacts': [artifact]}
        with patch.object(official, 'api', return_value=raw) as pull, \
             patch.object(official, 'metadata', side_effect=[listing, watch, {'total_count': 1, 'jobs': [job]}]) as meta:
            self.assertEqual(recovery.read_claim(Mock(), 185, HEAD, DAY, NOW), plan)
            pull.reset_mock()
            meta.side_effect = [listing, dict(watch, workflow_id=111)]
            with self.assertRaises(official.Hold):
                recovery.read_claim(Mock(), 185, HEAD, DAY, NOW)
            pull.assert_not_called()
            meta.side_effect = [listing, watch, {'total_count': 1, 'jobs': [dict(job, name='untrusted-job')]}]
            with self.assertRaises(official.Hold):
                recovery.read_claim(Mock(), 185, HEAD, DAY, NOW)
            pull.return_value = raw[:-1] + b'!'
            meta.side_effect = [listing, watch]
            with self.assertRaises(official.Hold):
                recovery.read_claim(Mock(), 185, HEAD, DAY, NOW)
            meta.side_effect = [{'total_count': 2, 'artifacts': [artifact, dict(artifact, id=186)]}, watch, watch]
            with self.assertRaises(official.Hold):
                recovery.read_claim(Mock(), 185, HEAD, DAY, NOW)

    def test_foreign_records_do_not_consume_the_day_and_an_older_trusted_claim_does(self):
        origin = dict(id=55, repository_id=official.REPO_ID, head_repository_id=official.REPO_ID,
                      head_branch='main', head_sha=ARCHIVE)
        trusted = dict(id=185, name=recovery.CLAIM_PREFIX + DAY, expired=False, workflow_run=origin)
        fork = dict(trusted, id=186, workflow_run=dict(origin, head_repository_id=9))
        different = dict(trusted, id=187, workflow_run=dict(origin, id=56))
        watch = dict(BASE, id=55, head_sha=ARCHIVE, workflow_id=recovery.WATCH_WORKFLOW_ID,
                     path=recovery.WATCH_PATH, event='schedule')
        observed = {'total_count': 3, 'artifacts': [fork, different, trusted]}
        with patch.object(official, 'metadata', side_effect=[observed, dict(watch, workflow_id=111), watch]) as meta:
            self.assertEqual(recovery._claims(Mock(), DAY), [(trusted, watch)])
            self.assertEqual(meta.call_count, 3)

    def test_destination_requires_the_first_protected_automated_dispatch(self):
        planned = dict(head=HEAD, prepared_at=(NOW - timedelta(minutes=2)).isoformat())
        run = dict(BASE, id=23, actor=recovery.BOT)
        with patch.object(official, 'metadata', return_value=run) as meta, \
             patch.object(official, 'active_workflow', return_value=77), patch.object(recovery, '_recheck') as recheck:
            gh = Mock()
            recovery.verify_destination(gh, planned, 23, NOW)
            recheck.assert_called_once_with(gh, planned, NOW, current=23)
            recheck.reset_mock()
            for row in (dict(run, actor={'id': 100, 'login': 'other', 'type': 'User'}),
                        dict(run, run_attempt=2), dict(run, created_at=(NOW - timedelta(hours=1)).isoformat())):
                meta.return_value = row
                with self.assertRaises(official.Hold):
                    recovery.verify_destination(gh, planned, 23, NOW)
            recheck.assert_not_called()
