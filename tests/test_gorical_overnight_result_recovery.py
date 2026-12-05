from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from scripts import keirin_gorical_overnight_result_recovery as recovery


NOW = datetime.fromisoformat('2026-12-04T00:25:00+09:00')
DAY = '2026-12-03'
TODAY = '2026-12-04'
RACE = '202612038603'
CUTOFF = '2026-12-03T20:25:00+09:00'
SLOT = recovery.site._slot(DAY, RACE)
PIN = 'a' * 40
CODE = 'b' * 40
SCHEDULE = {'schedule': '1-56/5 * * * *'}
GITHUB_REPO = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
BOT = {'id': 41898282, 'login': 'github-actions[bot]', 'type': 'Bot'}
PDCA_OWNER = {'id': 173585154, 'login': 'haji84', 'type': 'User'}
PDCA_PATH = '.github/workflows/keirin-pr71-owner-autonomous.yml'


def pdca_run(**overrides):
    run = dict(id=47369430004, workflow_id=412273895, path=PDCA_PATH, run_attempt=1,
               head_sha=CODE, head_branch='main', event='schedule', actor=PDCA_OWNER,
               status='completed', conclusion='success', repository=GITHUB_REPO, head_repository=GITHUB_REPO,
               created_at='2026-12-03T15:02:00Z', updated_at='2026-12-03T15:18:00Z')
    return dict(run, **overrides)


def pdca_jobs(run, **overrides):
    step = dict(name='Restore Git AES state, run existing four models, encrypt only verified changes',
                status='completed', conclusion='success', started_at='2026-12-03T15:04:00Z',
                completed_at='2026-12-03T15:17:00Z')
    job = dict(step, name='github-hosted-pr71-cycle', id=145168138908, run_id=run['id'], run_attempt=1,
               head_sha=run['head_sha'], steps=[step])
    return dict(total_count=1, jobs=[dict(job, **overrides)])


def official_observer(**overrides):
    return dict(dict(id=100, path='.github/workflows/keirin-result-live.yml', head_branch='main', head_sha=CODE,
                     repository=GITHUB_REPO, head_repository=GITHUB_REPO, run_attempt=1,
                     event='workflow_dispatch', display_title='KEIRIN official result observation',
                     actor=BOT, status='completed', conclusion='failure', created_at='2026-12-03T15:09:00Z',
                     updated_at='2026-12-03T15:23:00Z'), **overrides)


def source_free_receipt(**overrides):
    return dict(dict(schema='RACE_AI_KEIRIN_RESULT_WATCH_V1', mode='observe', day_jst=TODAY,
                     state='HOLD_OFFICIAL_SP_RESULT_GATE_OR_SOURCE_FAILED',
                     source_route='OFFICIAL_SP_VERIFIED_CONTINUATION',
                     source_unavailable=True, no_provider_tick=True, provider_denied=False,
                     source_lease_finish_failed=False, stop_check_failed=False, provider_requests=0,
                     published_races=0, published_snapshots=0, publication_acks=0,
                     result_ready_notices_sent=0, result_ready_notices_held=0, safe_diagnostics=[],
                     safe_holds=[{'stage': 'RESULT_GATE_OR_SOURCE',
                                  'code': 'CONTINUATION_OR_SAVED_ARCHIVE_UNAVAILABLE'}],
                     published_originals=5), **overrides)


MIDNIGHT_BLOCKED = datetime.fromisoformat('2026-12-03T15:05:40.415626Z')
MIDNIGHT_STEP = (datetime.fromisoformat('2026-12-03T14:55:00Z'), datetime.fromisoformat('2026-12-03T15:05:43Z'))


def midnight_observer(**overrides):
    return official_observer(**(dict(actor=PDCA_OWNER, workflow_id=425209992, head_sha=PIN,
                                    created_at='2026-12-03T14:54:12Z', updated_at='2026-12-03T15:05:49Z') | overrides))


def midnight_receipt(**overrides):
    from race_ai.keirin_result_diagnostics import make_diagnostic

    accepted = make_diagnostic(purpose='OFFICIAL_FINAL_RESULT', stage='CONTENT_CHECK', reason='SOURCE_ACCEPTED',
                               http_status=200, observed_at='2026-12-03T14:58:00Z')
    refused = make_diagnostic(purpose='OFFICIAL_FINAL_RESULT', stage='REQUEST', reason='SOURCE_VALIDATION_FAILED',
                              observed_at=MIDNIGHT_BLOCKED.isoformat())
    return source_free_receipt(**(dict(day_jst=DAY, state='HOLD_OFFICIAL_SP_SOURCE_UNAVAILABLE',
                                      no_provider_tick=False, provider_requests=16, requested_slot_count=10,
                                      published_races=1, published_snapshots=1, publication_acks=1,
                                      result_ready_notices_sent=1, safe_diagnostics=[accepted, refused],
                                      safe_holds=[{'stage': 'OFFICIAL_FINAL_RESULT',
                                                   'code': 'RESULT_STAGE_VALIDATION_OR_OPERATION_HELD'}]) | overrides))


class OvernightRecoveryTests(TestCase):
    def test_prior_jst_observer_uses_terminal_receipt_and_rejects_untrusted_triggers(self):
        run = midnight_observer()
        lineage = {'status': 'ahead', 'merge_base_commit': {'sha': PIN}}
        receipt = midnight_receipt()
        payload = dict(action='completed', workflow_run=run)
        with (patch.object(recovery.github, 'metadata', side_effect=[run, lineage]),
              patch.object(recovery, '_observer_receipt', return_value=(receipt, MIDNIGHT_STEP))):
            trigger = recovery._trigger(Mock(), payload, 'workflow_run', CODE, NOW)
        self.assertEqual((trigger.completed, trigger.blocked_at, trigger.provider_requests),
                         (datetime.fromisoformat(run['updated_at']), MIDNIGHT_BLOCKED, 16))
        pending = dict(stage='OFFICIAL_FINAL_RESULT', code='OFFICIAL_RESULT_NOT_YET_PUBLISHED', race_id=RACE)
        with (patch.object(recovery.github, 'metadata', side_effect=[run, lineage]),
              patch.object(recovery, '_observer_receipt', return_value=(midnight_receipt(safe_holds=[
                  pending, dict(receipt['safe_holds'][0], race_id=RACE)]), MIDNIGHT_STEP))):
            self.assertEqual(recovery._trigger(Mock(), payload, 'workflow_run', CODE, NOW), trigger)

        for event, wire, summary in (
                (dict(run, head_repository={'id': 19, 'full_name': 'outside/fork'}), run, receipt),
                (dict(run, run_attempt=2), run, receipt),
                (dict(run, display_title='KEIRIN registered result 2026-12-03'), run, receipt),
                (dict(run, created_at='2026-12-03T15:04:00Z'), run, receipt),
                (dict(run, conclusion='success'), run, receipt),
                (run, dict(run, workflow_id=3), receipt),
                (run, dict(run, actor=BOT), receipt),
                (run, run, midnight_receipt(provider_denied=True)),
                (run, run, midnight_receipt(source_lease_finish_failed=True)),
                (run, run, midnight_receipt(safe_holds=[dict(pending, code='HOLD_UNKNOWN'), *receipt['safe_holds']])),
                (run, run, midnight_receipt(safe_diagnostics=receipt['safe_diagnostics'][:-1]))):
            with (self.subTest(event=event, wire=wire, summary=summary),
                  patch.object(recovery.github, 'metadata', side_effect=[wire, lineage]),
                  patch.object(recovery, '_observer_receipt', return_value=(summary, MIDNIGHT_STEP)),
                  self.assertRaisesRegex(ValueError, 'HOLD_OVERNIGHT')):
                recovery._trigger(Mock(), dict(action='completed', workflow_run=event), 'workflow_run', CODE, NOW)

    def test_midnight_proof_revalidates_exact_closed_lease_on_new_archive(self):
        run = midnight_observer()
        with (patch.object(recovery.github, 'metadata', side_effect=[run, {'status': 'ahead',
                                                                          'merge_base_commit': {'sha': PIN}}]),
              patch.object(recovery, '_observer_receipt', return_value=(midnight_receipt(), MIDNIGHT_STEP))):
            trigger = recovery._trigger(Mock(), dict(action='completed', workflow_run=run), 'workflow_run', CODE, NOW)
        continuation = recovery.site.continuation
        claim, finish = continuation._paths(DAY, str(run['id']), 'observe-results')
        identity = dict(policy=continuation.POLICY, event_day=DAY, run_id=str(run['id']), job='observe-results',
                        source_commit=PIN, attempt_id='9' * 32, general_source_release=False)
        opened = dict(identity, schema=continuation.CLAIM_SCHEMA, started_at='2026-12-03T14:58:00Z',
                      expires_at='2026-12-03T15:00:00Z', max_source_requests=300,
                      gate_cipher_sha256=continuation.GATE_CIPHER_SHA256)
        closed = dict(identity, schema=continuation.FINISH_SCHEMA, claim_commit='e' * 40,
                      finished_at='2026-12-03T15:05:40.417563+00:00', state='PARTIAL',
                      requests_consumed=16, purpose_counts={'OFFICIAL_FINAL_RESULT': 16})

        def raw(name):
            return continuation._canonical(opened if name == claim else closed)

        with (patch.object(continuation, '_entry', return_value=('100644 blob', 'a' * 40)),
              patch.object(recovery.site.archive, 'read_blob_bytes', side_effect=lambda _, _pin, path, **kw: raw(path)),
              patch.object(continuation, '_readback') as readback):
            proof = recovery._midnight_lease('.', PIN, trigger, recovery._night_start(NOW))
            self.assertEqual(proof, recovery._midnight_lease('.', CODE, trigger, recovery._night_start(NOW)))
            readback.assert_has_calls([call('.', PIN, closed['claim_commit'], {claim: raw(claim), finish: raw(finish)}),
                                       call('.', CODE, closed['claim_commit'], {claim: raw(claim), finish: raw(finish)})])
            for changed in ({'state': 'PROVIDER_STOPPED'}, {'requests_consumed': 15},
                            {'finished_at': '2026-12-03T15:05:40.415625Z'}, {'source_commit': CODE}):
                previous = closed.copy()
                closed.update(changed)
                with self.subTest(changed=changed), self.assertRaises(ValueError):
                    recovery._midnight_lease('.', CODE, trigger, recovery._night_start(NOW))
                closed.clear()
                closed.update(previous)
            for expiry in ('2026-12-03T14:59:59Z', '2026-12-03T15:00:01Z'):
                opened['expires_at'] = expiry
                with self.subTest(expiry=expiry), self.assertRaises(ValueError):
                    recovery._midnight_lease('.', CODE, trigger, recovery._night_start(NOW))

    def test_exact_jst_window_and_previous_day_at_month_boundary(self):
        for text, expected in (
            ('2026-12-31T14:59:59Z', None),
            ('2026-12-31T15:00:00Z', '2027-01-01'),
            ('2026-12-31T22:59:59Z', '2027-01-01'),
            ('2026-12-31T23:00:00Z', None),
        ):
            with self.subTest(text=text):
                start = recovery._night_start(datetime.fromisoformat(text))
                self.assertEqual(start.date().isoformat() if start else None, expected)
        gh = Mock()
        result = recovery.run_recovery('.', gh, SCHEDULE, 'schedule', CODE, '42',
                                       clock=lambda: datetime.fromisoformat('2026-12-04T08:00:00+09:00'),
                                       dispatch=True)
        self.assertEqual(result, {'state': 'OVERNIGHT_RESULT_RECOVERY_OUTSIDE_WINDOW'})
        gh.assert_not_called()

    def test_scheduled_and_authenticated_capture_only(self):
        self.assertIs(recovery._trigger(Mock(), SCHEDULE, 'schedule', CODE, NOW), NOW)
        with self.assertRaisesRegex(ValueError, 'HOLD_OVERNIGHT_RESULT_RECOVERY_TRIGGER'):
            recovery._trigger(Mock(), {'schedule': '* * * * *'}, 'schedule', CODE, NOW)
        with self.assertRaisesRegex(ValueError, 'HOLD_OVERNIGHT_RESULT_RECOVERY_TRIGGER'):
            recovery._trigger(Mock(), {}, 'pull_request', CODE, NOW)
        run = dict(id=100, workflow_id=99, path=recovery.github.WORKFLOW_PATH,
                   run_attempt=1, head_sha=CODE, head_branch='main', event='workflow_dispatch',
                   status='completed', conclusion='success', repository=GITHUB_REPO, head_repository=GITHUB_REPO,
                   created_at='2026-12-03T15:04:00Z', updated_at='2026-12-03T15:20:00Z')
        payload = dict(action='completed', workflow_run=run)
        started = datetime.fromisoformat('2026-12-04T00:05:00+09:00')
        captured = datetime.fromisoformat('2026-12-04T00:17:00+09:00')
        with (patch.object(recovery.github, 'active_workflow', return_value=99),
              patch.object(recovery.github, 'metadata', return_value=run) as metadata,
              patch.object(recovery.github, 'capture_times', return_value=(started, captured, None)) as capture):
            self.assertEqual(recovery._trigger(Mock(), payload, 'workflow_run', CODE, NOW), captured)
            self.assertTrue(metadata.call_args.args[1].endswith('/actions/runs/100/attempts/1'))
            capture.return_value = None
            with self.assertRaisesRegex(ValueError, 'HOLD_OVERNIGHT_RESULT_RECOVERY_TRIGGER'):
                recovery._trigger(Mock(), payload, 'workflow_run', CODE, NOW)
            with self.assertRaisesRegex(ValueError, 'HOLD_OVERNIGHT_RESULT_RECOVERY_TRIGGER'):
                recovery._trigger(Mock(), dict(payload, workflow_run=dict(run, run_attempt=2)),
                                  'workflow_run', CODE, NOW)

    def test_scheduled_pdca_uses_exact_successful_step_clock_without_capture_or_outputs(self):
        run = pdca_run(head_sha=PIN)
        repository = f'{recovery.site.API}/actions/runs/{run["id"]}/attempts/1'
        jobs = pdca_jobs(run)
        replies = {repository: run, repository + '/jobs?per_page=100': jobs,
                   f'{recovery.site.API}/compare/{PIN}...{CODE}?per_page=1': {
                       'status': 'ahead', 'merge_base_commit': {'sha': PIN}}}
        with (patch.object(recovery.github, 'metadata', side_effect=lambda _, route: replies[route]) as get,
              patch.object(recovery.github, 'capture_times') as capture,
              patch.object(recovery.github, 'active_workflow') as active):
            self.assertEqual(recovery._trigger(Mock(), dict(action='completed', workflow_run=run),
                                               'workflow_run', CODE, NOW),
                             datetime.fromisoformat('2026-12-03T15:17:00Z'))
            capture.assert_not_called()
            active.assert_not_called()
            self.assertEqual({call.args[1] for call in get.call_args_list}, set(replies))

    def test_pdca_clock_rejects_untrusted_event_wire_actor_jobs_and_clocks(self):
        run = pdca_run()
        gh = Mock()
        valid_jobs = pdca_jobs(run)
        step = valid_jobs['jobs'][0]['steps'][0]
        for event, wire, jobs, now in (
            (dict(run, event='workflow_dispatch'), run, valid_jobs, NOW),
            (dict(run, run_attempt=2), run, valid_jobs, NOW),
            (dict(run, head_repository={'id': 1, 'full_name': 'other/fork'}), run, valid_jobs, NOW),
            (dict(run, path='.github/workflows/other.yml'), run, valid_jobs, NOW),
            (run, dict(run, actor=BOT), valid_jobs, NOW),
            (run, dict(run, workflow_id=66), valid_jobs, NOW),
            (run, run, pdca_jobs(run, run_attempt=2), NOW),
            (run, run, pdca_jobs(run, name='other-job'), NOW),
            (run, run, pdca_jobs(run, steps=[dict(step, conclusion='skipped')]), NOW),
            (run, run, pdca_jobs(run, steps=[dict(step, completed_at='2026-12-03T15:19:00Z')]), NOW),
            (run, run, valid_jobs, NOW + timedelta(minutes=25)),
        ):
            with (self.subTest(event=event, wire=wire, jobs=jobs, now=now),
                  patch.object(recovery.github, 'metadata', side_effect=[wire, jobs]),
                  self.assertRaisesRegex(ValueError, 'HOLD_')):
                recovery._trigger(gh, dict(action='completed', workflow_run=event), 'workflow_run', CODE, now)
        gh.assert_not_called()

    def test_witness_requires_authenticated_gorical_origin_and_missing_official_order(self):
        meta = {'race_id': RACE, 'cutoff_at': CUTOFF, 'observed_at': '2026-12-03T18:00:00+09:00'}
        p1 = {'slot_sha256': SLOT, 'cutoff_at': CUTOFF, 'archive_commit': PIN}
        index = dict(originals={RACE: meta}, results={})
        store = SimpleNamespace(day=DAY, index=index)
        with (patch.object(recovery.site.records, 'RecordStore', return_value=store),
              patch.object(recovery.site, 'frozen_slots', return_value={SLOT}),
              patch.object(recovery.site, 'verify_day_records', return_value=iter(())) as proofs,
              patch.object(recovery.site, '_official_check', return_value=True) as official):
            self.assertFalse(recovery._witness('.', PIN, DAY, NOW))
            official.assert_not_called()
            proofs.return_value = iter(((p1, b'cipher', {}),))
            self.assertTrue(recovery._witness('.', PIN, DAY, NOW))
            self.assertEqual(official.call_args.args[:5], ('.', PIN, store, RACE, meta))
            proofs.reset_mock()
            index['results'][RACE] = [{'monetary_complete': False}]
            self.assertFalse(recovery._witness('.', PIN, DAY, NOW))
            proofs.assert_not_called()

    def test_only_fresh_stable_night_dispatches_unscoped_observer(self):
        with (patch.object(recovery, '_observer_dispatches', return_value=()) as prior,
              patch.object(recovery.site.records, 'fetch_partial_head', return_value=PIN) as pin,
              patch.object(recovery.site.archive, '_cmd', return_value=(0, '')),
              patch.object(recovery, '_witness', return_value=True) as witness,
              patch.object(recovery, '_lease_preflight') as lease,
              patch.object(recovery.site, '_dispatch_guard') as guard,
              patch.object(recovery.github, 'main_head', return_value=CODE),
              patch.object(recovery, '_dispatch', return_value=100) as dispatch):
            gh = Mock()
            loaded = recovery.run_recovery('.', gh, SCHEDULE, 'schedule', CODE, '42', clock=lambda: NOW)
            self.assertEqual(loaded, {'state': 'OVERNIGHT_RESULT_RECOVERY_READY', 'day_jst': DAY})
            dispatch.assert_not_called()
            witness.assert_called_with('.', PIN, DAY, NOW)
            lease.assert_called_with('.', PIN, TODAY, NOW, '42')
            guard.assert_called_with(gh, CODE, TODAY, NOW, NOW)
            pin.side_effect = [PIN, CODE, 'c' * 40]
            result = recovery.run_recovery('.', gh, SCHEDULE, 'schedule', CODE, '42', clock=lambda: NOW, dispatch=True)
            self.assertEqual(result, {'state': 'HOLD_OVERNIGHT_RESULT_RECOVERY_ARCHIVE_CHANGED', 'day_jst': DAY})
            dispatch.assert_not_called()
            pin.side_effect = None
            prior.side_effect = [(), (official_observer(conclusion='success'),)]
            self.assertEqual(recovery.run_recovery('.', gh, SCHEDULE, 'schedule', CODE, '42',
                                                   clock=lambda: NOW, dispatch=True)['state'],
                             'OVERNIGHT_RESULT_RECOVERY_ALREADY_DISPATCHED')
            dispatch.assert_not_called()
            prior.side_effect = None
            finished = iter((NOW, datetime.fromisoformat('2026-12-04T08:00:00+09:00')))
            with self.assertRaisesRegex(ValueError, 'HOLD_OVERNIGHT_RESULT_RECOVERY_WINDOW_CHANGED'):
                recovery.run_recovery('.', gh, SCHEDULE, 'schedule', CODE, '42',
                                      clock=lambda: next(finished), dispatch=True)
            dispatch.assert_not_called()
            stale = iter((NOW, NOW, datetime.fromisoformat('2026-12-04T00:55:01+09:00')))
            with self.assertRaisesRegex(ValueError, 'HOLD_OVERNIGHT_RESULT_RECOVERY_WINDOW_CHANGED'):
                recovery.run_recovery('.', gh, SCHEDULE, 'schedule', CODE, '42',
                                      clock=lambda: next(stale), dispatch=True)
            dispatch.assert_not_called()
            result = recovery.run_recovery('.', gh, SCHEDULE, 'schedule', CODE, '42', clock=lambda: NOW,
                                           dispatch=True)
            self.assertEqual(result, {'state': 'OVERNIGHT_RESULT_RECOVERY_DISPATCHED', 'day_jst': DAY,
                                      'observer_run_id': 100})
            dispatch.assert_called_once_with(gh)

    def test_natural_archive_advance_rechecks_current_witness_and_lease(self):
        with (patch.object(recovery, '_observer_dispatches', return_value=()),
              patch.object(recovery.site.records, 'fetch_partial_head') as fetch,
              patch.object(recovery.site.archive, '_cmd', return_value=(0, '')) as lineage,
              patch.object(recovery, '_witness', return_value=True) as witness,
              patch.object(recovery, '_lease_preflight') as lease,
              patch.object(recovery.site, '_dispatch_guard'),
              patch.object(recovery.github, 'main_head', return_value=CODE),
              patch.object(recovery, '_dispatch', return_value=100) as dispatch):
            gh = Mock()

            def advance():
                fetch.side_effect = [PIN, CODE, CODE]
                return recovery.run_recovery('.', gh, SCHEDULE, 'schedule', CODE, '42', clock=lambda: NOW, dispatch=True)

            self.assertEqual(advance()['state'], 'OVERNIGHT_RESULT_RECOVERY_DISPATCHED')
            lineage.assert_called_once_with('.', '--no-replace-objects', 'merge-base', '--is-ancestor',
                                            PIN, CODE, okay=True)
            self.assertEqual([call.args[1] for call in witness.call_args_list], [PIN, CODE])
            self.assertEqual([call.args[1] for call in lease.call_args_list], [PIN, CODE])
            dispatch.assert_called_once_with(gh)
            dispatch.reset_mock()
            witness.side_effect = [True, False]
            self.assertEqual(advance()['state'], 'OVERNIGHT_RESULT_RECOVERY_NO_ELIGIBLE_SLOTS')
            dispatch.assert_not_called()
            witness.side_effect = None
            lineage.return_value = (1, '')
            self.assertEqual(advance()['state'], 'HOLD_OVERNIGHT_RESULT_RECOVERY_ARCHIVE_CHANGED')
            dispatch.assert_not_called()

    def test_existing_protected_observer_receives_mode_only(self):
        gh = Mock(return_value=b'{"workflow_run_id":100}')
        self.assertEqual(recovery._dispatch(gh), 100)
        args, = gh.call_args.args
        self.assertEqual(args.count('POST'), 1)
        self.assertIn('ref=main', args)
        self.assertEqual([arg for arg in args if arg.startswith('inputs[')], ['inputs[mode]=observe'])
        self.assertTrue(args[7].endswith('/actions/workflows/keirin-result-live.yml/dispatches'))
        gh.return_value = b'{}'
        with self.assertRaisesRegex(ValueError, 'HOLD_OVERNIGHT_RESULT_RECOVERY_DISPATCH_UNCONFIRMED'):
            recovery._dispatch(gh)
        self.assertEqual(gh.call_count, 2)

    def test_one_authenticated_source_free_failure_is_retried_at_most_once(self):
        before = official_observer()
        after = official_observer(id=101, status='queued', conclusion=None)
        with (patch.object(recovery, '_observer_dispatches', return_value=(before,)) as listed,
              patch.object(recovery, '_overnight_launch_proven', return_value=True),
              patch.object(recovery, '_observer_receipt', return_value=source_free_receipt()),
              patch.object(recovery.site.records, 'fetch_partial_head', return_value=PIN) as fetch,
              patch.object(recovery.site.archive, '_cmd', return_value=(0, '')),
              patch.object(recovery.site.continuation, '_entry', return_value=None) as entry,
              patch.object(recovery, '_witness', return_value=True),
              patch.object(recovery, '_lease_preflight'),
              patch.object(recovery.site, '_dispatch_guard'),
              patch.object(recovery.github, 'main_head', return_value=CODE),
              patch.object(recovery, '_dispatch', return_value=101) as dispatch):
            gh = Mock()

            def run():
                return recovery.run_recovery('.', gh, SCHEDULE, 'schedule', CODE, '42', clock=lambda: NOW,
                                             dispatch=True)

            self.assertEqual(run(), dict(state='OVERNIGHT_RESULT_RECOVERY_DISPATCHED', day_jst=DAY,
                                         observer_run_id=101, retry_of_observer_run_id=100))
            claim, finish = recovery.site.continuation._paths(TODAY, '100', 'observe-results')
            entry.assert_has_calls([call('.', PIN, claim), call('.', PIN, finish)])
            dispatch.assert_called_once_with(gh)
            dispatch.reset_mock()
            listed.return_value = (before, after)
            self.assertEqual(run()['state'], recovery.ALREADY_DISPATCHED)
            listed.return_value = (before,)
            entry.return_value = ('100644 blob', CODE)
            self.assertEqual(run()['state'], recovery.ALREADY_DISPATCHED)
            entry.return_value = None
            listed.side_effect = [(before,), (before, after)]
            self.assertEqual(run()['state'], recovery.ALREADY_DISPATCHED)
            listed.side_effect = None
            fetch.side_effect = [PIN, CODE]
            entry.side_effect = [None, None, ('100644 blob', CODE)]
            self.assertEqual(run()['state'], recovery.ALREADY_DISPATCHED)
            dispatch.assert_not_called()

    def test_retry_rejects_user_runs_and_results_or_access_activity(self):
        run = official_observer()
        with (patch.object(recovery, '_overnight_launch_proven', return_value=True) as launch,
              patch.object(recovery, '_observer_receipt', return_value=source_free_receipt()) as receipt):
            self.assertTrue(recovery._retryable_observer(Mock(), run, DAY, TODAY, NOW))
            launch.reset_mock()
            self.assertFalse(recovery._retryable_observer(Mock(), official_observer(actor={'id': 23}),
                                                          DAY, TODAY, NOW))
            self.assertFalse(recovery._retryable_observer(Mock(), official_observer(conclusion='success'),
                                                          DAY, TODAY, NOW))
            launch.assert_not_called()
            for forbidden in ({'provider_requests': 1}, {'provider_requests': False}, {'provider_denied': True},
                              {'published_races': 1}, {'result_ready_notices_sent': 1}, {'requested_slot_count': 1},
                              {'stop_check_failed': True}, {'source_lease_finish_failed': True},
                              {'safe_holds': [{'stage': 'RESULT_SOURCE_LEASE',
                                               'code': 'HOLD_OFFICIAL_CONTINUATION_PREVIOUS_RUN_PROVIDER_STOPPED'}]}):
                with self.subTest(forbidden=forbidden):
                    receipt.return_value = source_free_receipt(**forbidden)
                    self.assertFalse(recovery._retryable_observer(Mock(), run, DAY, TODAY, NOW))
            launch.return_value = False
            receipt.return_value = source_free_receipt()
            self.assertFalse(recovery._retryable_observer(Mock(), run, DAY, TODAY, NOW))

    def test_report_binds_the_authenticated_capture_run(self):
        payload = {'workflow_run': {'id': 100}}
        with (patch.object(recovery, '_trigger', return_value=NOW),
              patch.object(recovery, '_observer_dispatches',
                           return_value=(official_observer(conclusion='success'),))):
            result = recovery.run_recovery('.', Mock(), payload, 'workflow_run', CODE, '42', clock=lambda: NOW)
        self.assertEqual(result, {'state': 'OVERNIGHT_RESULT_RECOVERY_ALREADY_DISPATCHED', 'day_jst': DAY,
                                  'capture_run_id': 100})
        with (patch.object(recovery, '_trigger', return_value=NOW),
              patch.object(recovery, '_observer_dispatches', return_value=(official_observer(conclusion='success'),))):
            payload = {'workflow_run': pdca_run()}
            result = recovery.run_recovery('.', Mock(), payload, 'workflow_run', CODE, '42', clock=lambda: NOW)
        self.assertEqual(result, {'state': 'OVERNIGHT_RESULT_RECOVERY_ALREADY_DISPATCHED', 'day_jst': DAY,
                                  'pdca_clock_run_id': 47369430004})

    def test_previous_day_or_other_modes_do_not_consume_the_night_gate(self):
        midnight = recovery._night_start(NOW)
        run = dict(id=100, path='.github/workflows/keirin-result-live.yml', head_branch='main', head_sha=CODE,
                   repository=GITHUB_REPO, head_repository=GITHUB_REPO, run_attempt=1, event='workflow_dispatch',
                   created_at='2026-12-03T15:09:00Z', display_title='KEIRIN registered result 2026-12-03')
        with patch.object(recovery.github, 'metadata', return_value=dict(total_count=1, workflow_runs=[run])) as get:
            self.assertEqual(recovery._observer_dispatches(Mock(), midnight, NOW), ())
            self.assertIn('event=workflow_dispatch', get.call_args.args[1])
            self.assertIn('created=%3E%3D2026-12-03T15%3A00%3A00Z', get.call_args.args[1])
            run['display_title'] = 'KEIRIN official result observation'
            self.assertEqual(recovery._observer_dispatches(Mock(), midnight, NOW), (run,))
            run['created_at'] = '2026-12-03T14:59:59Z'
            with self.assertRaisesRegex(ValueError, 'HOLD_OVERNIGHT_RESULT_RECOVERY_EVIDENCE'):
                recovery._observer_dispatches(Mock(), midnight, NOW)

    def test_launch_receipt_requires_one_log_line_in_the_exact_observer_creation_second(self):
        created = datetime.fromisoformat('2026-12-03T15:09:00Z')
        start = created - timedelta(seconds=16)
        line = (b'2026-12-03T15:09:00.9104195Z {"capture_run_id":75,"day_jst":"2026-12-03","observer_run_id":100,'
                b'"state":"OVERNIGHT_RESULT_RECOVERY_DISPATCHED"}\n')

        def verified(raw):
            return recovery._dispatch_receipt_matches(raw, 100, DAY, created, start, created)

        self.assertTrue(verified(line))
        pdca = line.replace(b'"capture_run_id":75', b'"pdca_clock_run_id":47369430004')
        self.assertTrue(verified(pdca))
        self.assertFalse(verified(pdca.replace(b'"observer_run_id":100', b'"observer_run_id":101')))
        self.assertFalse(verified(line * 2))
        self.assertFalse(verified(line.replace(b'15:09:00.9104195Z', b'15:08:59.9104195Z')))
        self.assertFalse(verified(line.replace(b'2026-12-03"', b'2026-12-04"')))
        self.assertFalse(verified(line.replace(b'"observer_run_id":100,',
                                               b'"observer_run_id":100,"retry_of_observer_run_id":42,')))
