from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
from datetime import datetime
import json
from io import StringIO
from types import SimpleNamespace
import os
from unittest import TestCase
from unittest.mock import Mock, mock_open, patch

from research.chatgpt_dt_r1.policy import digest
from scripts import keirin_gorical_site_result_recovery as recovery


DAY = '2026-12-03'
RACE = '202612038603'
CUTOFF = '2026-12-03T12:04:00+09:00'
PUBLISHED = datetime.fromisoformat('2026-12-03T03:22:00+00:00')
NOW = datetime.fromisoformat('2026-12-03T03:24:00+00:00')
ID = 47025064316
PARENT = 47348815203
CHILD = 1234
CODE = 'a' * 40
PIN = 'b' * 40
KD = 'https://keirin.kdreams.jp/beppu/racedetail/8620261203010003/?pageType=result'
NET = 'https://keirin.netkeiba.com/race/result/?race_id=' + RACE


def matched(race=RACE, cutoff=CUTOFF):
    return dict(race_id=race, state='matched', comparison=dict(
        race_id=race, observed_at='2026-12-03T03:17:00+00:00',
        authority='cross_source_reference', comparison_scope='POST_CUTOFF_REFERENCE',
        winning_3t=[1, 2, 3], winning_2t=[1, 2], payouts_100yen={'2t': 400, '3t': 1900},
        sources=[dict(source_id='kdreams', url=KD, checked_at='2026-12-03T03:16:50+00:00'),
                 dict(source_id='netkeirin', url=NET, checked_at='2026-12-03T03:17:00+00:00')],
    ))


def recheck_parent(repository):
    run = dict(path='.github/workflows/keirin-pr71-watchdog.yml', id=PARENT, run_attempt=1, event='workflow_run',
               repository=repository, head_repository=repository, head_branch='main', head_sha=CODE,
               status='completed', conclusion='success', created_at=DAY + 'T03:22:10Z', updated_at=DAY + 'T03:23:55Z')
    step = dict(name='Recover missing GORICAL official results after the scheduled public Site update',
                status='completed', conclusion='success', started_at=DAY + 'T03:23:00Z', completed_at=DAY + 'T03:23:54Z')
    job = dict(step, name='trusted-fallback', id=11, run_id=PARENT, run_attempt=1, head_sha=CODE, steps=[step])
    return run, {'jobs': [job], 'total_count': 1}


def recheck_log(at=None, **changed):
    receipt = dict(state='SITE_RESULT_RECOVERY_RECHECK_QUEUED', day_jst=DAY, site_run_id=ID, slots=1,
                   recheck_run_id=CHILD, recheck_target_sha=PIN)
    return ((at or DAY + 'T03:23:12.2345678Z') + ' ' + json.dumps(dict(receipt, **changed)) + '\n').encode()


class RecoveryTests(TestCase):
    def setUp(self):
        self.row = matched()
        self.roster = {RACE: dict(race_id=RACE, published_cutoff_at=CUTOFF,
                                  observed_riders=[{'number': car} for car in range(1, 8)])}
        self.meta = dict(race_id=RACE, cutoff_at=CUTOFF, observed_at='2026-12-03T09:10:00+09:00')
        self.store = SimpleNamespace(index={'originals': {RACE: self.meta}, 'results': {}})
        self.verify = Mock(return_value=True)

    def slots(self, rows=None, prior=None):
        return recovery.plan_slots(DAY, rows or {RACE: self.row}, prior or {}, self.roster, self.store,
                                   published_at=PUBLISHED, verify=self.verify)

    def test_public_wake_selects_exact_observer_slot_not_outcome_values(self):
        self.assertEqual(self.slots(), (digest(dict(race_id=RACE, day_jst=DAY)),))
        self.verify.assert_called_once_with(RACE, self.meta)
        self.verify.reset_mock()
        self.assertEqual(self.slots(prior={RACE: self.row}), ())
        self.store.index['results'][RACE] = [{'evidence_sha256': 'd' * 64}]
        self.assertEqual(self.slots(), ())
        self.verify.assert_not_called()

    def test_exact_clocks_identity_and_missing_gorical_provenance_are_held(self):
        self.verify.return_value = False
        self.assertEqual(self.slots(), ())
        self.verify.reset_mock()
        self.verify.return_value = True
        self.roster[RACE]['published_cutoff_at'] = '2026-12-03T12:03:00+09:00'
        self.assertEqual(self.slots(), ())
        self.roster[RACE]['published_cutoff_at'] = CUTOFF
        self.row['comparison']['sources'][0]['checked_at'] = '2026-12-03T03:03:59+00:00'
        self.assertEqual(self.slots(), ())
        self.verify.assert_not_called()

    def test_read_only_watchdog_detects_an_unclosed_observer_claim(self):
        continuation = recovery.continuation
        path, _ = continuation._paths(DAY, '43', 'observe-results')
        claimed = '42.observe-results.claim.json'
        claim = {'job': 'observe-results', 'expires_at': '2026-12-03T03:25:00+00:00'}
        with (patch.dict(os.environ, GITHUB_JOB='trusted-fallback'),
              patch.object(continuation, '_entry', return_value=('040000 tree',)),
              patch.object(continuation.archive, '_cmd', side_effect=[(0, '84'), (0, f"100644 blob {CODE}\t{claimed}\0")]),
              patch.object(continuation.archive, 'read_blob_bytes', return_value=b'fixture'),
              patch.object(continuation, '_checked_claim', return_value=claim)):
            with self.assertRaisesRegex(ValueError, 'ANOTHER_SOURCE_LEASE_ACTIVE'):
                continuation._check_run_namespace('.', PIN, DAY, NOW, path, expected_job='observe-results')

    def test_native_log_confirms_one_exact_publication_within_its_step(self):
        before, after = datetime.fromisoformat('2026-12-03T03:07:09+00:00'), datetime.fromisoformat(
            '2026-12-03T03:07:24+00:00')
        push = b'2026-12-03T03:07:23.5643794Z    dd746dd..f02ff57  HEAD -> state/keirin-public-results\n'
        self.assertEqual(recovery._pushed_revision(push, before, after),
                         ('dd746dd', 'f02ff57', datetime.fromisoformat('2026-12-03T03:07:23.564379+00:00')))
        self.assertIsNone(recovery._pushed_revision(b'2026-12-03T03:07:22Z no result changes\n', before, after))
        with self.assertRaises(ValueError):
            recovery._pushed_revision(push * 2, before, after)
        with self.assertRaises(ValueError):
            recovery._pushed_revision(push.replace(b'03:07:23', b'03:07:25'), before, after)

    def test_native_bot_publication_is_opt_in_and_requires_matching_api_actor(self):
        repository = {'id': recovery.github.REPO_ID, 'full_name': recovery.github.REPO}
        actor = dict(id=41898282, login='github-actions[bot]', type='Bot')
        run = dict(path=recovery.SITE_WORKFLOW, id=ID, run_attempt=1, event='repository_dispatch',
                   repository=repository, head_repository=repository, head_branch='main', head_sha=CODE,
                   actor=actor, status='completed', conclusion='success',
                   created_at='2026-12-03T03:19:00Z', updated_at='2026-12-03T03:23:00Z')
        step = dict(name=recovery.SITE_STEP, status='completed', conclusion='success',
                    started_at='2026-12-03T03:21:00Z', completed_at='2026-12-03T03:22:10Z')
        job = dict(step, name=recovery.SITE_JOB, id=73, run_id=ID, run_attempt=1, head_sha=CODE, steps=[step])
        jobs = dict(jobs=[job], total_count=1)
        gh = Mock(return_value=b'2026-12-03T03:22:00Z aaaaaaa..bbbbbbb HEAD -> state/keirin-public-results\n')
        payload = dict(action='completed', workflow_run=run)
        with patch.object(recovery.github, 'metadata', side_effect=[run, jobs]) as metadata:
            with self.assertRaisesRegex(ValueError, 'RECOVERY_EVIDENCE'):
                recovery._verify_publication(gh, payload, CODE, NOW)
            metadata.assert_not_called()
            self.assertEqual(recovery._verify_publication(gh, payload, CODE, NOW, allow_bot_dispatch=True),
                             (DAY, ID, 'aaaaaaa', 'bbbbbbb', PUBLISHED))
        gh.reset_mock()
        for event_actor, api_actor in (
            (dict(actor, id=12), actor),
            (actor, dict(actor, type='User')),
            (actor, dict(actor, login='unknown[bot]')),
        ):
            with (self.subTest(event_actor=event_actor, api_actor=api_actor),
                  patch.object(recovery.github, 'metadata', return_value=dict(run, actor=api_actor))):
                with self.assertRaisesRegex(ValueError, 'RECOVERY_EVIDENCE'):
                    recovery._verify_publication(
                        gh, dict(payload, workflow_run=dict(run, actor=event_actor)),
                        CODE, NOW, allow_bot_dispatch=True,
                    )
        gh.assert_not_called()

    def cli_report(self, patches=(), *, dispatch=False):
        env = dict(recovery.RUNTIME, GITHUB_SHA=CODE, GH_TOKEN='fixture', GITHUB_RUN_ID=str(CHILD),
                   GITHUB_EVENT_PATH='event.json')
        event_open = mock_open(read_data=b'{"action":"completed"}')
        output = StringIO()
        with (ExitStack() as stack, redirect_stdout(output),
              patch.dict(os.environ, env, clear=True),
              patch('pathlib.Path.open', event_open),
              patch.object(recovery.archive, '_remote', return_value='.'),
              patch.object(recovery.archive, '_cmd', return_value=(0, CODE)),
              patch.object(recovery, '_dispatch') as send):
            for module, name, options in patches:
                stack.enter_context(patch.object(module, name, **options))
            flags = ['--repo', '.'] + (['--dispatch'] if dispatch else [])
            self.assertEqual(recovery.main(flags), 0)
            send.assert_not_called()
        return json.loads(output.getvalue())

    def test_generic_holds_report_only_the_fixed_failing_stage(self):
        pin = 'b' * 40
        private_error = ValueError('internal details that must not be printed')
        publication = (recovery, '_verify_publication',
                       dict(return_value=(DAY, ID, 'aaaaaaa', 'bbbbbbb', PUBLISHED)))
        site = (recovery, '_site_revisions', dict(return_value=('aaaaaaa', 'bbbbbbb')))
        rows = (recovery, '_rows', dict(side_effect=[{RACE: self.row}, {}, self.roster]))
        official = ((recovery.records, 'fetch_partial_head', dict(return_value=pin)),
                    (recovery.records, 'RecordStore', dict(return_value=self.store)))
        origin = ((recovery, 'frozen_slots', dict(return_value={recovery._slot(DAY, RACE)})),
                  (recovery.continuation.legacy, '_fixed_marker', {}),
                  (recovery.continuation, '_reconciliation_proof', {}),
                  (recovery.continuation, '_check_run_namespace', {}))
        cases = (
            ('PUBLICATION', ((recovery, '_verify_publication', dict(side_effect=private_error)),)),
            ('SITE_READBACK', (publication, (recovery, '_site_revisions', dict(side_effect=private_error)))),
            ('OFFICIAL_ARCHIVE_LEASE', (publication, site, rows,
                                       (recovery.records, 'fetch_partial_head', dict(side_effect=private_error)))),
            ('ORIGIN', (publication, site, rows, *official, *origin,
                        (recovery, 'verify_day_records', dict(side_effect=private_error)))),
            ('SITE_READBACK', (publication, site, rows, *official, *origin,
                               (recovery, 'verify_day_records', dict(return_value=[])),
                               (recovery, '_matches_market', dict(side_effect=private_error)))),
            ('ORIGIN', (publication, site, rows, *official, *origin,
                        (recovery, 'verify_day_records', dict(return_value=[])),
                        (recovery, '_official_check', dict(side_effect=private_error)))),
            ('DISPATCH_GUARD', (publication, (recovery, '_state_slots', dict(return_value=('c' * 64,))),
                                (recovery, '_dispatch_guard', dict(side_effect=recovery.github.Hold(recovery.INVALID))))),
        )
        for stage, patches in cases:
            with self.subTest(stage=stage):
                self.assertEqual(self.cli_report(patches, dispatch=True),
                                 {'state': recovery.INVALID, 'stage': stage})

    def test_named_hold_and_no_publication_keep_their_existing_reports(self):
        for result, state in (({'side_effect': recovery.github.Hold('HOLD_SITE_RESULT_RECOVERY_STALE_PUBLICATION')},
                               'HOLD_SITE_RESULT_RECOVERY_STALE_PUBLICATION'),
                              ({'return_value': None}, 'SITE_RESULT_RECOVERY_NO_PUBLICATION')):
            with self.subTest(state=state):
                self.assertEqual(self.cli_report(((recovery, '_verify_publication', result),)), {'state': state})
        active = 'HOLD_SITE_RESULT_RECOVERY_ACTIVE_OBSERVER'
        patches = ((recovery, '_verify_publication', dict(return_value=(DAY, ID, 'aaaaaaa', 'bbbbbbb', PUBLISHED))),
                   (recovery, '_state_slots', dict(return_value=('c' * 64,))),
                   (recovery, '_dispatch_guard', dict(side_effect=recovery.github.Hold(active))))
        self.assertEqual(self.cli_report(patches, dispatch=True), {'state': active})

    def test_ready_wake_is_recheckable_and_dry_run_never_posts(self):
        with (patch.object(recovery, '_verify_publication', return_value=(DAY, ID, 'aaaaaaa', 'bbbbbbb', PUBLISHED)),
              patch.object(recovery, '_state_slots', return_value=('c' * 64,)) as slots,
              patch.object(recovery, '_dispatch_guard') as guard,
              patch.object(recovery, '_dispatch', return_value=1234) as dispatch):
            result = recovery.run_recovery('.', Mock(), {}, CODE, clock=lambda: NOW)
            self.assertEqual(result['state'], 'SITE_RESULT_RECOVERY_READY')
            self.assertEqual(result['slots'], 1)
            self.assertNotIn('c' * 64, str(result))
            dispatch.assert_not_called()
            result = recovery.run_recovery('.', Mock(), {}, CODE, clock=lambda: NOW, dispatch=True)
            self.assertEqual(result['state'], 'SITE_RESULT_RECOVERY_DISPATCHED')
            self.assertEqual(result['observer_run_id'], 1234)
            self.assertEqual(slots.call_count, 3)
            self.assertEqual(guard.call_count, 2)
            self.assertEqual(dispatch.call_args.args[1:], (DAY, ('c' * 64,)))

    def test_official_recovery_uses_the_authenticated_native_site_notice(self):
        repository = dict(id=recovery.github.REPO_ID, full_name=recovery.github.REPO)
        actor = dict(id=41898282, login='github-actions[bot]', type='Bot')
        payload = dict(action='keirin-gorical-line-hold-results-ready', sender=actor, repository=repository,
                       client_payload=dict(run_id=ID, run_attempt=1, head_sha=CODE))
        publisher = dict(path=recovery.SITE_WORKFLOW, id=ID, run_attempt=1, event='repository_dispatch',
                         repository=repository, head_repository=repository, head_branch='main', head_sha=CODE,
                         actor=actor, status='completed', conclusion='success')
        gh = Mock()
        with (patch.dict(os.environ, GITHUB_ACTOR=actor['login'], GITHUB_ACTOR_ID=str(actor['id'])),
              patch.object(recovery.github, 'metadata', return_value=publisher) as lookup,
              patch.object(recovery, '_verify_publication', return_value=(DAY, ID, 'aaaaaaa', 'bbbbbbb', PUBLISHED))
              as publication, patch.object(recovery, '_state_slots', return_value=('c' * 64,)) as slots,
              patch.object(recovery, '_dispatch_guard') as guard,
              patch.object(recovery, '_dispatch', return_value=1234) as dispatch):
            report = recovery.run_recovery('.', gh, payload, CODE, clock=lambda: NOW, dispatch=True)
            lookup.assert_called_once_with(gh, f'{recovery.API}/actions/runs/{ID}/attempts/1')
            publication.assert_called_once_with(gh, dict(action='completed', workflow_run=publisher), CODE, NOW,
                                                allow_bot_dispatch=True)
            self.assertEqual(report['observer_run_id'], 1234)
            self.assertEqual(slots.call_count, 2)
            guard.assert_called_once()
            dispatch.assert_called_once_with(gh, DAY, ('c' * 64,))

            dispatch.reset_mock()
            untrusted = dict(payload, sender=dict(actor, type='User'))
            with self.assertRaisesRegex(ValueError, 'NOTICE'):
                recovery.run_recovery('.', gh, untrusted, CODE, clock=lambda: NOW, dispatch=True)
            dispatch.assert_not_called()

    def test_dispatch_is_only_existing_observe_mode_on_main_with_exact_slot_hashes(self):
        client = Mock(return_value=b'{"workflow_run_id":1234}')
        self.assertEqual(recovery._dispatch(client, DAY, ('1' * 64, '2' * 64)), 1234)
        args, = client.call_args.args
        self.assertEqual(args.count('POST'), 1)
        self.assertIn('/actions/workflows/keirin-result-live.yml/dispatches', args[7])
        self.assertIn('ref=main', args)
        self.assertIn('inputs[mode]=observe', args)
        self.assertIn(f'inputs[dossier_day]={DAY}', args)
        self.assertIn('inputs[dt_r1_observe_slots]=' + '1' * 64 + ',' + '2' * 64, args)

    def test_main_move_queues_only_one_fenced_self_recheck(self):
        gh = Mock(return_value=b'{"workflow_run_id":1234}')
        with (patch.dict(os.environ, GITHUB_RUN_ID=str(PARENT)),
              patch.object(recovery, '_verify_publication', return_value=(DAY, ID, 'aaaaaaa', 'bbbbbbb', PUBLISHED)),
              patch.object(recovery, '_state_slots', return_value=('c' * 64,)) as slots,
              patch.object(recovery, '_dispatch_guard', side_effect=[
                  recovery.github.Hold('HOLD_SITE_RESULT_RECOVERY_MAIN_DAY_OR_CLOCK_CHANGED'), None]) as guard,
              patch.object(recovery.github, 'main_head', return_value=PIN),
              patch.object(recovery.github, 'metadata', return_value={
                  'status': 'ahead', 'merge_base_commit': {'sha': CODE}}) as meta):
            result = recovery.run_recovery('.', gh, {}, CODE, clock=lambda: NOW, dispatch=True)
        self.assertEqual(result['state'], 'SITE_RESULT_RECOVERY_RECHECK_QUEUED')
        self.assertEqual(result['recheck_run_id'], 1234)
        self.assertEqual(result['recheck_target_sha'], PIN)
        self.assertEqual(slots.call_count, 2)
        self.assertEqual(guard.call_args.args[:2], (gh, PIN))
        meta.assert_called_once_with(gh, f'{recovery.API}/compare/{CODE}...{PIN}?per_page=1')
        posted, = gh.call_args.args
        gh.assert_called_once()
        self.assertIn(f'{recovery.API}/actions/workflows/keirin-pr71-watchdog.yml/dispatches', posted)
        self.assertEqual({item for item in posted if item.startswith('inputs[')}, {
            f'inputs[gorical_site_run_id]={ID}', f'inputs[gorical_site_retry_head]={PIN}',
            f'inputs[gorical_site_recheck_origin]={PARENT}'})
        self.assertNotIn('observer_run_id', result)

    def test_self_recheck_rejects_force_move_stale_event_reused_head_and_active_observer(self):
        gh = Mock()
        exact_hold = 'HOLD_SITE_RESULT_RECOVERY_MAIN_DAY_OR_CLOCK_CHANGED'
        with (patch.dict(os.environ, GITHUB_RUN_ID=str(PARENT)),
              patch.object(recovery, '_verify_publication', return_value=(DAY, ID, 'aaaaaaa', 'bbbbbbb', PUBLISHED)),
              patch.object(recovery, '_state_slots', return_value=('c' * 64,)),
              patch.object(recovery.github, 'main_head') as head,
              patch.object(recovery.github, 'metadata') as meta,
              patch.object(recovery, '_dispatch_guard') as guard):
            for main, now, relation, blocked in (
                (PIN, NOW, 'diverged', None), (CODE, NOW, 'ahead', None),
                (PIN, NOW.replace(hour=4), 'ahead', None),
                (PIN, NOW, 'ahead', recovery.github.Hold('HOLD_SITE_RESULT_RECOVERY_ACTIVE_OBSERVER')),
            ):
                head.return_value = main
                meta.return_value = {'status': relation, 'merge_base_commit': {'sha': CODE}}
                guard.side_effect = [recovery.github.Hold(exact_hold), blocked]
                with self.assertRaises(ValueError):
                    recovery.run_recovery('.', gh, {}, CODE, clock=lambda: now, dispatch=True)
        gh.assert_not_called()

    def test_authenticated_recheck_reconstructs_site_attempt_checks_fresh_scope_and_cannot_requeue(self):
        repository = dict(id=recovery.github.REPO_ID, full_name=recovery.github.REPO)
        actor = dict(id=41898282, login='github-actions[bot]', type='Bot')
        payload = dict(sender=actor, repository=repository,
                       inputs=dict(gorical_site_run_id=str(ID), gorical_site_retry_head=PIN,
                                   gorical_site_recheck_origin=str(PARENT)))
        publisher = dict(path=recovery.SITE_WORKFLOW, id=ID, run_attempt=1, event='schedule',
                         repository=repository, head_repository=repository, head_branch='main', head_sha=CODE,
                         status='completed', conclusion='success')
        gh = Mock(return_value=recheck_log())
        parent, jobs = recheck_parent(repository)
        endpoint = f'{recovery.API}/actions/runs/{PARENT}/attempts/1'
        wires = {endpoint: parent, endpoint + '/jobs?per_page=100': jobs,
                 f'{recovery.API}/compare/{CODE}...{PIN}?per_page=1': {'status': 'ahead', 'merge_base_commit': {'sha': CODE}},
                 f'{recovery.API}/actions/runs/{ID}/attempts/1': publisher}
        with (patch.dict(os.environ, GITHUB_ACTOR=actor['login'], GITHUB_ACTOR_ID=str(actor['id']), GITHUB_RUN_ID=str(CHILD)),
              patch.object(recovery.github, 'metadata', side_effect=lambda _, path: wires[path]) as native,
              patch.object(recovery, '_verify_publication', return_value=(DAY, ID, 'aaaaaaa', 'bbbbbbb', PUBLISHED))
              as publication, patch.object(recovery, '_state_slots', return_value=('c' * 64,)) as slots,
              patch.object(recovery, '_dispatch_guard') as guard,
              patch.object(recovery, '_dispatch', return_value=3546) as observer):
            report = recovery.run_recovery('.', gh, payload, PIN, clock=lambda: NOW, dispatch=True, recheck=True)
            self.assertEqual(native.call_args.args, (gh, f'{recovery.API}/actions/runs/{ID}/attempts/1'))
            publication.assert_called_once_with(gh, dict(action='completed', workflow_run=publisher), PIN, NOW,
                                                allow_bot_dispatch=True)
            self.assertEqual([call.kwargs['current_at'] for call in slots.call_args_list], [NOW, NOW])
            self.assertNotIn('state_pins', slots.call_args_list[0].kwargs)
            self.assertIn('state_pins', slots.call_args_list[1].kwargs)
            self.assertEqual(report['observer_run_id'], 3546)
            observer.assert_called_once_with(gh, DAY, ('c' * 64,))
            observer.reset_mock()
            slots.side_effect = [('c' * 64,), ()]
            report = recovery.run_recovery('.', gh, payload, PIN, clock=lambda: NOW, dispatch=True, recheck=True)
            self.assertEqual(report['state'], 'HOLD_SITE_RESULT_RECOVERY_SCOPE_CHANGED')
            slots.side_effect = None
            guard.side_effect = recovery.github.Hold('HOLD_SITE_RESULT_RECOVERY_MAIN_DAY_OR_CLOCK_CHANGED')
            with self.assertRaisesRegex(ValueError, 'MAIN_DAY_OR_CLOCK_CHANGED'):
                recovery.run_recovery('.', gh, payload, PIN, clock=lambda: NOW, dispatch=True, recheck=True)
            for invalid, head in ((payload, CODE), (dict(payload, sender=dict(actor, id=1)), PIN),
                                  (dict(payload, inputs=dict(payload['inputs'], extra='forged')), PIN)):
                with self.assertRaisesRegex(ValueError, 'RECHECK'):
                    recovery.run_recovery('.', gh, invalid, head, clock=lambda: NOW, dispatch=True, recheck=True)
            observer.assert_not_called()
        self.assertTrue(all(call.args[0][-1] == f'{recovery.API}/actions/jobs/11/logs' for call in gh.call_args_list))

    def test_unwitnessed_child_and_non_native_parent_hold_before_site_or_archive(self):
        repository = dict(id=recovery.github.REPO_ID, full_name=recovery.github.REPO)
        actor = dict(id=41898282, login='github-actions[bot]', type='Bot')
        payload = dict(sender=actor, repository=repository, inputs=dict(
            gorical_site_run_id=str(ID), gorical_site_retry_head=PIN, gorical_site_recheck_origin=str(PARENT)))
        parent, jobs = recheck_parent(repository)
        endpoint = f'{recovery.API}/actions/runs/{PARENT}/attempts/1'
        gh = Mock()
        with (patch.dict(os.environ, GITHUB_ACTOR=actor['login'], GITHUB_ACTOR_ID=str(actor['id']), GITHUB_RUN_ID=str(CHILD)),
              patch.object(recovery, '_verify_publication') as verify,
              patch.object(recovery, '_state_slots') as slots, patch.object(recovery.github, 'metadata') as native):
            for run, raw in ((dict(parent, event='workflow_dispatch'), recheck_log()),
                             (dict(parent, run_attempt=2), recheck_log()),
                             (dict(parent, event='repository_dispatch', actor=dict(actor, id=9)), recheck_log()),
                             (parent, recheck_log(recheck_run_id=CHILD + 1)),
                             (parent, recheck_log(recheck_target_sha='d' * 40)),
                             (parent, recheck_log(site_run_id=ID + 1)), (parent, recheck_log(slots=True)),
                             (parent, recheck_log(day_jst='2026-12-02')),
                             (parent, recheck_log(at=DAY + 'T03:22:59Z')),
                             (parent, recheck_log() * 2)):
                wires = {endpoint: run, endpoint + '/jobs?per_page=100': jobs,
                         f'{recovery.API}/compare/{CODE}...{PIN}?per_page=1': {
                             'status': 'ahead', 'merge_base_commit': {'sha': CODE}}}
                native.side_effect = lambda _, path: wires[path]
                gh.return_value = raw
                with self.assertRaisesRegex(ValueError, 'RECHECK'):
                    recovery.run_recovery('.', gh, payload, PIN, clock=lambda: NOW, dispatch=True, recheck=True)
            verify.assert_not_called()
            slots.assert_not_called()

    def test_recheck_same_market_ignores_only_revalidated_checks_and_rejects_correction(self):
        refreshed = deepcopy(self.row)
        refreshed['comparison']['observed_at'] = refreshed['comparison']['sources'][1]['checked_at'] = (
            '2026-12-03T03:23:00Z')
        check = recovery._same_current_market
        self.assertTrue(check(self.row, self.roster[RACE], refreshed, self.roster[RACE], self.meta, DAY, NOW))
        self.assertFalse(check(self.row, self.roster[RACE], dict(refreshed, state='held'), self.roster[RACE],
                               self.meta, DAY, NOW))
        corrected = deepcopy(refreshed)
        corrected['comparison']['payouts_100yen']['3t'] += 100
        self.assertFalse(check(self.row, self.roster[RACE], corrected, self.roster[RACE], self.meta, DAY, NOW))
        corrected = deepcopy(refreshed)
        corrected['comparison']['winning_3t'] = [1, 2, 4]
        self.assertFalse(check(self.row, self.roster[RACE], corrected, self.roster[RACE], self.meta, DAY, NOW))
        shortened = dict(self.roster[RACE], observed_riders=self.roster[RACE]['observed_riders'][:-1])
        self.assertFalse(check(self.row, self.roster[RACE], refreshed, shortened, self.meta, DAY, NOW))
        refreshed['comparison']['observed_at'] = refreshed['comparison']['sources'][1]['checked_at'] = (
            '2026-12-03T03:25:00Z')
        self.assertFalse(check(self.row, self.roster[RACE], refreshed, self.roster[RACE], self.meta, DAY, NOW))

    def test_dispatch_guard_rechecks_main_after_observer_inventory(self):
        with (patch.object(recovery.github, 'main_head', side_effect=[CODE, PIN]) as head,
              patch.object(recovery.github, 'require_idle'),
              patch.object(recovery.github, 'active_workflow'),
              patch.object(recovery.github, 'metadata', return_value={'workflow_runs': [], 'total_count': 0})):
            with self.assertRaisesRegex(ValueError, 'MAIN_DAY_OR_CLOCK_CHANGED'):
                recovery._dispatch_guard(Mock(), CODE, DAY, PUBLISHED, NOW, clock=lambda: NOW)
            self.assertEqual(head.call_count, 2)

    def test_recheck_final_fence_holds_if_site_or_archive_revision_changed(self):
        refs = {recovery.SITE_BRANCH: PIN, recovery.archive.BRANCH: CODE}
        gh = Mock()
        for changed in (None, *refs):
            def metadata(_, path):
                branch = path.split('/git/ref/heads/')[1]
                return {'ref': f'refs/heads/{branch}', 'object': {
                    'type': 'commit', 'sha': 'd' * 40 if branch == changed else refs[branch]}}

            with (patch.object(recovery.github, 'metadata', side_effect=metadata),
                  self.subTest(changed=changed)):
                if changed:
                    with self.assertRaisesRegex(ValueError, 'SCOPE_CHANGED'):
                        recovery._recheck_state_fence(gh, refs)
                else:
                    recovery._recheck_state_fence(gh, refs)

    def test_active_manual_and_recent_observers_hold_unrelated_notes_do_not(self):
        repository = {'id': recovery.github.REPO_ID, 'full_name': recovery.github.REPO}
        existing = dict(
            path='.github/workflows/' + recovery.OBSERVER, head_branch='main', id=4321, run_attempt=1,
            repository=repository, head_repository=repository, head_sha=CODE, event='workflow_dispatch',
            display_title='KEIRIN saved DT-R1 notes', created_at='2026-12-03T03:23:00Z',
        )

        def state(*args):
            rows = [existing] if 'status=in_progress' in args[-1] or 'created=' in args[-1] else []
            return {'workflow_runs': rows, 'total_count': len(rows)}

        with (patch.object(recovery.github, 'main_head', return_value=CODE),
              patch.object(recovery.github, 'require_idle') as idle,
              patch.object(recovery.github, 'active_workflow', return_value=10),
              patch.object(recovery.github, 'metadata', side_effect=state)):
            recovery._dispatch_guard(Mock(), CODE, DAY, PUBLISHED, NOW)
            idle.assert_called_once()
            existing['display_title'] = recovery.OBSERVER_TITLE
            with self.assertRaisesRegex(ValueError, 'ACTIVE_OBSERVER'):
                recovery._dispatch_guard(Mock(), CODE, DAY, PUBLISHED, NOW)
            existing['display_title'] = 'KEIRIN saved DT-R1 notes'
            existing['event'] = 'schedule'
            with patch.object(recovery.github, 'metadata', return_value={'workflow_runs': [], 'total_count': 101}):
                with self.assertRaisesRegex(ValueError, 'RECOVERY_EVIDENCE'):
                    recovery._dispatch_guard(Mock(), CODE, DAY, PUBLISHED, NOW)
            with patch.object(recovery.github, 'metadata', side_effect=lambda _, path: state(None, path)
                              if 'created=' in path else {'workflow_runs': [], 'total_count': 0}):
                with self.assertRaisesRegex(ValueError, 'RECENT_OBSERVER'):
                    recovery._dispatch_guard(Mock(), CODE, DAY, PUBLISHED, NOW)
