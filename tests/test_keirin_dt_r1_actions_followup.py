from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import unittest
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

from scripts import keirin_dt_r1_actions_followup as followup


REPO = 'haji84/RACE-AI'
ROOT = f'repos/{REPO}'
URL = f'https://api.github.com/{ROOT}'
ID = 1416489937
CODE = 'a' * 40
WORKFLOW = f'{ROOT}/actions/workflows/keirin-result-live.yml'
PATH = '.github/workflows/keirin-result-live.yml'
CREATED = '2026-12-01T01:01:00Z'
DONE = '2026-12-01T01:02:30Z'
OPEN_CUTOFF = '2026-12-01T02:30:00Z'
CLOSED_CUTOFF = '2026-12-01T01:10:00Z'
NOW = datetime(2026, 12, 1, 1, 50, tzinfo=timezone.utc)
ENV = dict(GITHUB_ACTIONS='true', GITHUB_REPOSITORY=REPO, GITHUB_REPOSITORY_ID=str(ID),
           GITHUB_REF='refs/heads/main', GITHUB_SHA=CODE, GITHUB_EVENT_NAME='schedule',
           GITHUB_WORKFLOW_REF=f'{REPO}/.github/workflows/keirin-pr71-watchdog.yml@refs/heads/main')


def run(run_id, title, **overrides):
    repository = dict(id=ID, full_name=REPO)
    return dict(dict(id=run_id, display_title=f'KEIRIN sealed {title}', head_sha=CODE,
                    workflow_id=71, path=PATH, head_branch='main', event='workflow_dispatch',
                    url=f'{URL}/actions/runs/{run_id}', repository=repository,
                    head_repository=repository, status='completed', conclusion='success',
                    created_at=CREATED, updated_at=DONE, run_attempt=1), **overrides)


def manifest_bytes(cutoff=OPEN_CUTOFF):
    saved = [dict(state='SEALED_PENDING_INDEPENDENT_READBACK', cipher={},
                  slot_sha256=number * 64, clocks={'cutoff_at': cutoff}) for number in ('1', '2')]
    return json.dumps({'entries': saved + [{'state': 'HOLD', 'cipher': None}] * 10}).encode()


def producer(run_id, *, codex=False, order=False, peer=None, cutoff=OPEN_CUTOFF):
    stem = 'CODEX' if codex else ('DT_R1_ORDER_ONLY' if order else 'DT')
    schema = 'KEIRIN_CODEX' if codex else ('DT_R1_ORDER_ONLY' if order else 'DT_R1')
    report = dict(schema=schema + '_FUTURE_SHADOW_SUMMARY_V1', scope=stem + '_ONLY_FUTURE_SHADOW' if not order
                  else stem + '_FUTURE_SHADOW',
                  state=stem + '_SHADOW_SAVED_PENDING_INDEPENDENT_READBACK',
                  day_jst='2026-12-01', reader_run_id=str(run_id), reader_code_commit=CODE,
                  source_archive_commit='c' * 40, manifest_sha256=sha256(manifest_bytes(cutoff)).hexdigest(),
                  registered_races=12, source_admitted_races=3, new_encrypted_forecasts=2,
                  cipher_files=2, locally_saved_before_t15=2, frozen_model_verified=True,
                  provider_source_requests=0, result_reads=0, state_writes=0,
                  new_forecasts=0, training_runs=0, production_promoted=False)
    return dict(report, dt_producer_run_id=str(peer)) if peer else report


def reader(run_id, source):
    return dict(schema='DT_R1_FUTURE_SHADOW_READBACK_V1', state='CIPHERTEXT_VERIFIED_PENDING_SERVER_PROOF',
                day_jst=source['day_jst'], reader_run_id=str(run_id), reader_code_commit=CODE,
                producer_run_id=source['reader_run_id'], producer_code_commit=CODE,
                source_archive_commit=source['source_archive_commit'], manifest_sha256=source['manifest_sha256'],
                registered_races=12, verified_cipher_files=2, locally_read_back_before_t15=1,
                records=[dict(slot_sha256=number * 64, cutoff_at=OPEN_CUTOFF) for number in ('1', '2')],
                model=dict(model_id='chatgpt-dt-r1', feature_count=462,
                                            model_sha256='e' * 64),
                independent_server_timing_verified=False, owner_decryption_verified=False,
                source_authenticated=False, official_result_verified=False, production_promoted=False,
                provider_source_requests=0, state_writes=0, new_forecasts=0, training_runs=0)


class FakeAPI:
    def __init__(self, runs, reports=(), cutoff=OPEN_CUTOFF):
        self.runs, self.reports = list(runs), dict(reports)
        self.cutoff = cutoff
        self.queue = {}
        self.claims = []
        self.calls, self.downloads, self.posts = [], [], []
        self.head = CODE
        self.canonical = {}
        self.limit = None

    def gh(self, args):
        self.calls.append(args)
        if '--method' in args:
            self.posts.append(args)
            return b'{"workflow_run_id":44}' if 'return_run_details=true' in args else b''
        path = urlsplit(args[-1])
        if path.path == f'{ROOT}/branches/main':
            data = dict(name='main', protected=True, commit={'sha': self.head})
        elif path.path == WORKFLOW:
            data = dict(id=71, path=PATH, state='active', name='KEIRIN result updates')
        elif path.path.startswith(f'{ROOT}/actions/runs/'):
            run_id = int(path.path.rsplit('/', 1)[-1])
            history, = [row for row in self.runs if row['id'] == run_id]
            answers = self.canonical.get(run_id, [])
            data = answers.pop(0) if answers else history
        elif path.path == f'{ROOT}/actions/artifacts':
            data = dict(artifacts=self.claims, total_count=len(self.claims))
        elif path.path == WORKFLOW + '/runs':
            filters = parse_qs(path.query)
            if 'status' in filters:
                rows = self.queue.get(filters['status'][0], [])
                total = len(rows)
            else:
                rows, total = self.runs, self.limit or len(self.runs)
            data = dict(workflow_runs=rows, total_count=total)
        else:
            raise AssertionError(f'Unexpected API endpoint: {args[-1]}')
        return json.dumps(data).encode()

    def archive(self, run_id, *, cipher=False):
        stream = BytesIO()
        with ZipFile(stream, 'w') as out:
            if cipher:
                cutoff = self.cutoff.get(run_id, OPEN_CUTOFF) if isinstance(self.cutoff, dict) else self.cutoff
                out.writestr('manifest.json', manifest_bytes(cutoff))
            else:
                out.writestr('summary.json', json.dumps(self.reports[run_id]))
        return stream.getvalue()

    def stamp(self, row, seconds):
        return (datetime.fromisoformat(row['created_at']) + timedelta(seconds=seconds)).isoformat().replace('+00:00', 'Z')

    def artifact(self, row):
        run_id = row['id']
        url = f'{URL}/actions/artifacts/{run_id + 1000}'
        return dict(id=run_id + 1000, url=url, archive_download_url=url + '/zip',
                    name=f'keirin-result-live-receipt-{run_id}', expired=False, created_at=self.stamp(row, 60),
                    digest='sha256:' + sha256(self.archive(run_id)).hexdigest(),
                    workflow_run=dict(id=run_id, repository_id=ID, head_repository_id=ID,
                                      head_branch='main', head_sha=row['head_sha']))

    def cipher_artifact(self, row):
        run_id = row['id']
        stem = 'codex' if 'codex-shadow' in row['display_title'] else (
            'dt-r1-order-only' if 'dt-r1-order' in row['display_title'] else 'dt-r1')
        url = f'{URL}/actions/artifacts/{run_id + 2000}'
        archive = self.archive(run_id, cipher=True)
        return dict(self.artifact(row), id=run_id + 2000, url=url, archive_download_url=url + '/zip',
                    name=f'keirin-{stem}-future-cipher-{run_id}', size_in_bytes=len(archive),
                    digest='sha256:' + sha256(archive).hexdigest())

    def json(self, path):
        parts = urlsplit(path).path.split('/')
        run_id = int(parts[3])
        row, = [item for item in self.runs if item['id'] == run_id]
        if parts[-1] == 'jobs':
            job_id = run_id + 100
            jobs = [dict(id=job_id, run_id=run_id, head_sha=row['head_sha'], name='observe-results',
                         status='completed', conclusion='success', started_at=self.stamp(row, 30), completed_at=self.stamp(row, 90),
                         url=f'{URL}/actions/jobs/{job_id}', run_url=row['url'], run_attempt=1)]
            return dict(jobs=jobs, total_count=1)
        if parts[-1] == 'artifacts':
            artifacts = [self.artifact(row), self.cipher_artifact(row)] if run_id in self.reports else []
            return dict(artifacts=artifacts, total_count=len(artifacts))
        return deepcopy(row)

    def _read(self, path, *, archive=False):
        self.downloads.append(path)
        assert archive and path.endswith('/zip')
        artifact_id = int(path.split('/')[-2])
        if artifact_id >= 2000:
            return self.archive(artifact_id - 2000, cipher=True)
        return self.archive(artifact_id - 1000)


class ActionContinuationTests(unittest.TestCase):
    def tick(self, api, *, environ=ENV, event=None, checkout=CODE, **options):
        return followup.continue_once(api.gh, api, environ=environ, checkout_sha=checkout,
                                      trigger_payload=event, now=NOW, **options)

    def assert_dispatch(self, api, mode, source, reader_id=None):
        fields = ['-f', 'ref=main', '-f', f'inputs[mode]={mode}',
                  '-f', f'inputs[dt_r1_producer_run]={source}']
        if reader_id:
            fields.extend(('-f', f'inputs[dt_r1_readback_run]={reader_id}'))
        self.assertEqual(api.posts, [('api', '--hostname', 'github.com', '--method', 'POST',
                                      WORKFLOW + '/dispatches', *fields)])

    def test_all_producer_families_select_only_the_corresponding_readback(self):
        cases = [('dt-r1-shadow', '-', producer(41), 'dt-r1-readback'),
                 ('codex-shadow', '40', producer(41, codex=True, peer=40), 'codex-readback'),
                 ('dt-r1-order-shadow', '40', producer(41, order=True, peer=40), 'dt-r1-order-readback'),
                 ('dt-r1-order-half-lap-shadow', '40', producer(41, order=True, peer=40), 'dt-r1-order-readback')]
        for mode, peer, receipt, expected in cases:
            with self.subTest(mode=mode):
                api = FakeAPI([run(41, f'{mode} {peer} -')], {41: receipt})
                result = self.tick(api)
                self.assertEqual(result['state'], 'DISPATCHED_SEALED_FOLLOWUP')
                self.assert_dispatch(api, expected, 41)

    def test_independent_reader_selects_only_retention_and_binds_producer_receipt(self):
        source = producer(41)
        read = run(42, 'dt-r1-readback 41 -', created_at=DONE)
        api = FakeAPI([read, run(41, 'dt-r1-shadow - -')], {41: source})
        api.reports[42] = dict(reader(42, source), producer_job_id=141, producer_receipt_artifact_id=1041,
                               producer_receipt_archive_sha256=sha256(api.archive(41)).hexdigest())
        self.assertEqual(self.tick(api)['state'], 'DISPATCHED_SEALED_FOLLOWUP')
        self.assert_dispatch(api, 'dt-r1-retain', 41, 42)

    def test_retain_wake_initializes_existing_independent_codex_model_once(self):
        api, event, environ = self.retained()
        plan = self.tick(api, event=event, environ=environ)
        self.assertEqual(plan['state'], 'READY_CODEX_INITIAL_FORECAST')
        self.assertEqual(api.posts, [])
        api.claims.append(dict(name=plan['claim_name'], id=900, expired=False,
            workflow_run=dict(id=89, repository_id=ID, head_repository_id=ID, head_branch='main', head_sha=CODE)))
        self.assertEqual(self.tick(api, event=event, environ=environ)['state'], 'HOLD_CODEX_ALREADY_ATTEMPTED')
        result = self.tick(api, event=event, environ=environ, codex_claim=(89, 900, plan))
        self.assertEqual(result['state'], 'DISPATCHED_CODEX_INITIAL_FORECAST')
        request, = api.posts
        self.assertIn('inputs[mode]=codex-shadow', request)
        self.assertIn('inputs[dossier_day]=2026-12-01', request)
        self.assertIn('inputs[dt_r1_producer_run]=41', request)
        api.posts.clear()
        api.runs.append(run(44, 'codex-shadow 41 -', conclusion='failure'))
        self.assertEqual(self.tick(api, event=event, environ=environ, codex_claim=(89, 900, plan))['state'],
                         'HOLD_CODEX_ALREADY_ATTEMPTED')
        self.assertEqual(api.posts, [])

    def test_retention_completion_event_recovers_an_early_notification_without_posting(self):
        api, _, environ = self.retained()
        event = {'workflow_run': api.runs[0]}
        plan = self.tick(api, event=event, environ=dict(environ, GITHUB_EVENT_NAME='workflow_run'))
        self.assertEqual(plan['state'], 'READY_CODEX_INITIAL_FORECAST')
        self.assertEqual(api.posts, [])

    def test_existing_schedule_can_recover_a_lost_retention_notice(self):
        api, _, environ = self.retained()
        result = self.tick(api, environ=dict(environ, GITHUB_EVENT_NAME='schedule'))
        self.assertEqual(result['state'], 'READY_CODEX_INITIAL_FORECAST')
        self.assertEqual(api.posts, [])

    def retained(self):
        source = producer(41)
        later = '2026-12-01T01:04:00Z'
        retain_at = '2026-12-01T01:06:00Z'
        api = FakeAPI([run(43, 'dt-r1-retain 41 42', created_at=retain_at, updated_at='2026-12-01T01:08:00Z'),
                       run(42, 'dt-r1-readback 41 -', created_at=later, updated_at='2026-12-01T01:06:00Z'),
                       run(41, 'dt-r1-shadow - -')], {41: source})
        api.runs[0]['actor'] = {'id': 41898282}
        api.reports[42] = dict(reader(42, source), producer_job_id=141, producer_receipt_artifact_id=1041,
                               producer_receipt_archive_sha256=sha256(api.archive(41)).hexdigest())
        api.reports[43] = dict(state='DT_R1_FUTURE_BATCH_APPENDED', retention_run_id='43',
                              retention_code_commit=CODE, producer_run_id='41', new_first_slots=1,
                              archive_commit='c'*40, write_commit='d'*40, provider_source_requests=0,
                              owner_plaintext_opened=False, production_promoted=False)
        env = dict(ENV, GITHUB_EVENT_NAME='repository_dispatch', GITHUB_ACTOR='github-actions[bot]',
                   GITHUB_REF_PROTECTED='true', GITHUB_RUN_ATTEMPT='1', GITHUB_JOB='trusted-fallback')
        return api, {'action': 'keirin-dt-r1-retained', 'client_payload': {'run_id': '43'}}, env

    def test_retain_seed_does_not_run_without_its_own_archive_receipt(self):
        api, event, env = self.retained()
        for changed in ({'state': 'DT_R1_FUTURE_BATCH_NO_NEW_FIRST_SLOTS'}, {'producer_run_id': '44'},
                        {'new_first_slots': 0}, {'production_promoted': True}):
            with self.subTest(changed=changed):
                original = api.reports[43]
                api.reports[43] = dict(original, **changed)
                self.assertNotEqual(self.tick(api, event=event, environ=env)['state'], 'READY_CODEX_INITIAL_FORECAST')
                self.assertEqual(api.posts, [])
                api.reports[43] = original
        self.assertNotEqual(self.tick(api, event=event, environ=dict(env, GITHUB_ACTOR='haji84'))['state'],
                            'DISPATCHED_CODEX_INITIAL_FORECAST')
        self.assertEqual(api.posts, [])

    def test_retain_seed_still_requires_time_before_t15(self):
        api, event, env = self.retained()
        result = self.tick(api, event=event, environ=env, clock=iter((0, 60 * 26)).__next__)
        self.assertEqual(result['state'], 'HOLD_CODEX_T15_CLOSED')
        self.assertEqual(api.posts, [])

    def test_never_starts_readback_after_every_saved_race_has_passed_t15(self):
        api = FakeAPI([run(41, 'dt-r1-shadow - -')],
                      {41: producer(41, cutoff=CLOSED_CUTOFF)}, cutoff=CLOSED_CUTOFF)
        self.assertEqual(self.tick(api)['state'], 'HOLD_PRODUCER_T15_CLOSED')
        self.assertFalse(api.posts)

    def test_never_starts_retention_when_the_server_readback_finished_after_all_t15(self):
        source = producer(41, cutoff=CLOSED_CUTOFF)
        api = FakeAPI([run(42, 'dt-r1-readback 41 -', created_at=DONE),
                       run(41, 'dt-r1-shadow - -')], {41: source}, cutoff=CLOSED_CUTOFF)
        api.reports[42] = dict(reader(42, source), producer_job_id=141, producer_receipt_artifact_id=1041,
                               producer_receipt_archive_sha256=sha256(api.archive(41)).hexdigest(),
                               records=[dict(slot_sha256=number * 64, cutoff_at=CLOSED_CUTOFF)
                                        for number in ('1', '2')])
        self.assertEqual(self.tick(api)['state'], 'HOLD_READER_T15_CLOSED')
        self.assertFalse(api.posts)

    def test_reader_followup_is_not_starved_by_three_closed_readbacks(self):
        source = producer(41)
        read = run(42, 'dt-r1-readback 41 -', created_at=DONE)
        closed = (43, 44, 45)
        for event, payload in (('schedule', None), ('workflow_run', {'workflow_run': read})):
            with self.subTest(event=event):
                runs = [run(number, 'dt-r1-shadow - -', created_at='2026-12-01T01:03:00Z')
                        for number in closed] + [read, run(41, 'dt-r1-shadow - -')]
                reports = {41: source} | {number: producer(number, cutoff=CLOSED_CUTOFF) for number in closed}
                api = FakeAPI(runs, reports, cutoff=dict.fromkeys(closed, CLOSED_CUTOFF))
                api.reports[42] = dict(reader(42, source), producer_job_id=141, producer_receipt_artifact_id=1041,
                                       producer_receipt_archive_sha256=sha256(api.archive(41)).hexdigest())
                result = self.tick(api, environ=dict(ENV, GITHUB_EVENT_NAME=event), event=payload)
                self.assertEqual(result['state'], 'DISPATCHED_SEALED_FOLLOWUP')
                self.assert_dispatch(api, 'dt-r1-retain', 41, 42)

    def test_active_or_failed_completed_same_stage_and_producer_disallow_duplicates(self):
        for status in ('in_progress', 'completed'):
            api = FakeAPI([run(42, 'dt-r1-readback 41 -', status=status, conclusion='failure'),
                           run(41, 'dt-r1-shadow - -')], {41: producer(41)})
            self.assertEqual(self.tick(api)['state'], 'NO_ELIGIBLE_SEALED_FOLLOWUP')
            self.assertEqual((api.posts, api.downloads), ([], []))

    def test_unlabelled_pending_work_blocks_any_dispatch(self):
        api = FakeAPI([run(41, 'dt-r1-shadow - -')], {41: producer(41)})
        api.queue['pending'] = [run(55, 'unrelated', status='pending')]
        self.assertEqual(self.tick(api)['state'], 'HOLD_SHARED_RESULT_QUEUE')
        self.assertFalse(api.posts)

    def test_disallows_pr_fork_old_head_and_untrusted_workflow_run_trigger(self):
        api = FakeAPI([run(41, 'dt-r1-shadow - -')], {41: producer(41)})
        for environ, event in ((dict(ENV, GITHUB_EVENT_NAME='pull_request'), None),
                               (dict(ENV, GITHUB_REPOSITORY='elsewhere/RACE-AI'), None),
                               (dict(ENV, GITHUB_EVENT_NAME='workflow_run'),
                                {'workflow_run': run(41, 'dt-r1-shadow - -', head_branch='PR')})):
            self.assertTrue(self.tick(api, environ=environ, event=event)['state'].startswith('HOLD_'))
        api.head = 'b' * 40
        self.assertEqual(self.tick(api)['state'], 'HOLD_MAIN_HEAD_CHANGED')
        self.assertEqual((api.posts, api.downloads), ([], []))

    def test_wrong_receipt_binding_missing_artifact_or_unrecognised_title_never_dispatch(self):
        for rows, reports in [
            ([run(41, 'dt-r1-shadow - -')], {41: dict(producer(41), reader_run_id='40')}),
            ([run(41, 'dt-r1-shadow - -')], {}),
            ([run(41, 'dt-r1-shadow - -')], {41: dict(producer(41), locally_saved_before_t15=0)}),
            ([run(41, 'codex-shadow 40 -')], {41: producer(41)}),
            ([run(41, 'dt-r1-settle 40 -')], {41: producer(41)}),
            ([run(41, 'dt-r1-shadow - -', head_repository=dict(id=2, full_name='foreign/RACE-AI'))],
             {41: producer(41)}),
        ]:
            with self.subTest(title=rows[0]['display_title']):
                api = FakeAPI(rows, reports)
                self.assertNotEqual(self.tick(api)['state'], 'DISPATCHED_SEALED_FOLLOWUP')
                self.assertFalse(api.posts)

    def test_incomplete_history_or_prelabelled_historical_run_does_not_dispatch(self):
        api = FakeAPI([run(41, 'dt-r1-shadow - -')], {41: producer(41)})
        api.limit = 101
        self.assertTrue(self.tick(api)['state'].startswith('HOLD_'))
        historical = FakeAPI([run(41, 'unlabelled old title', head_sha='b' * 40)], {41: producer(41)})
        self.assertEqual(self.tick(historical)['state'], 'NO_ELIGIBLE_SEALED_FOLLOWUP')
        self.assertFalse(historical.downloads)
        self.assertFalse(api.posts or historical.posts)

    def test_verified_previous_main_commit_remains_eligible_after_an_unrelated_merge(self):
        old = 'b' * 40
        history = [run(41, 'dt-r1-shadow - -', head_sha=old)]
        receipt = dict(producer(41), reader_code_commit=old)
        api = FakeAPI(history, {41: receipt})
        self.assertEqual(self.tick(api)['state'], 'DISPATCHED_SEALED_FOLLOWUP')
        self.assert_dispatch(api, 'dt-r1-readback', 41)
        mismatched = FakeAPI(history, {41: producer(41)})
        self.assertEqual(self.tick(mismatched)['state'], 'HOLD_SEALED_RECEIPT_UNVERIFIED')
        self.assertFalse(mismatched.posts)

    def test_result_webhook_accepts_only_the_expected_successful_main_workflow(self):
        api = FakeAPI([run(41, 'dt-r1-shadow - -')], {41: producer(41)})
        trigger = run(27, 'dt-r1-shadow - -', head_sha='b' * 40)
        environ = dict(ENV, GITHUB_EVENT_NAME='workflow_run')
        result = self.tick(api, environ=environ, event={'workflow_run': trigger})
        self.assertEqual(result['state'], 'DISPATCHED_SEALED_FOLLOWUP')
        self.assert_dispatch(api, 'dt-r1-readback', 41)

    def test_late_concurrent_work_or_main_update_is_rechecked_before_dispatch(self):
        for state in ('HOLD_SHARED_RESULT_QUEUE', 'HOLD_MAIN_HEAD_CHANGED', 'HOLD_FOLLOWUP_ALREADY_DISPATCHED'):
            class RaceAPI(FakeAPI):
                def _read(self, path, *, archive=False):
                    raw = super()._read(path, archive=archive)
                    if state == 'HOLD_SHARED_RESULT_QUEUE':
                        self.queue['queued'] = [run(60, 'unrelated', status='queued')]
                    elif state == 'HOLD_MAIN_HEAD_CHANGED':
                        self.head = 'b' * 40
                    elif len(self.downloads) == 1:
                        self.runs.append(run(42, 'dt-r1-readback 41 -'))
                    return raw

            with self.subTest(state=state):
                api = RaceAPI([run(41, 'dt-r1-shadow - -')], {41: producer(41)})
                self.assertEqual(self.tick(api)['state'], state)
                self.assertFalse(api.posts)

    def test_receipt_archive_with_unexpected_member_is_rejected_without_extraction(self):
        class ExtraMemberAPI(FakeAPI):
            def archive(self, run_id, *, cipher=False):
                stream = BytesIO(super().archive(run_id, cipher=cipher))
                with ZipFile(stream, 'a') as out:
                    out.writestr('opaque-extra.txt', 'fixture-only')
                return stream.getvalue()

        api = ExtraMemberAPI([run(41, 'dt-r1-shadow - -')], {41: producer(41)})
        self.assertEqual(self.tick(api)['state'], 'HOLD_SEALED_RECEIPT_UNVERIFIED')
        self.assertFalse(api.posts)

    def repo_event(self, *, run_id='42', action='keirin-sealed-readback-finished'):
        return dict(action=action, client_payload={'run_id': run_id})

    def repo_tick(self, api, *, event=None, waits=None):
        if event is None:
            event = self.repo_event()
        delays = [] if waits is None else waits
        return self.tick(api, environ=dict(ENV, GITHUB_EVENT_NAME='repository_dispatch'),
                         event=event, wait=delays.append)

    def _wake_reader(self, **overrides):
        source = producer(41)
        old = 'b' * 40
        read = run(42, 'dt-r1-readback 41 -', created_at=DONE, head_sha=old, **overrides)
        # Another producer is eligible and must not be selected for this event.
        other = run(77, 'dt-r1-shadow - -')
        api = FakeAPI([read, run(41, 'dt-r1-shadow - -'), other], {41: source, 77: producer(77)})
        api.reports[42] = dict(reader(42, source), reader_code_commit=old, producer_job_id=141,
                               producer_receipt_artifact_id=1041,
                               producer_receipt_archive_sha256=sha256(api.archive(41)).hexdigest())
        return api, read

    def test_repo_dispatch_waits_for_canonical_reader_then_retains_only_that_original(self):
        api, read = self._wake_reader()
        api.canonical[42] = [dict(read, status='in_progress', conclusion=None)]
        waits = []
        result = self.repo_tick(api, waits=waits)
        self.assertEqual(result['state'], 'DISPATCHED_SEALED_FOLLOWUP')
        self.assertEqual(len(waits), 1)
        self.assert_dispatch(api, 'dt-r1-retain', 41, 42)
        self.assertNotIn('/actions/artifacts/1077/zip', api.downloads)

    def test_repo_dispatch_rejects_invalid_action_id_mode_and_failure_without_other_dispatch(self):
        for event in (self.repo_event(action='other'), self.repo_event(run_id='42/../77'),
                      self.repo_event(run_id=42), self.repo_event(run_id='77')):
            with self.subTest(event=event):
                api, _ = self._wake_reader()
                self.assertTrue(self.repo_tick(api, event=event)['state'].startswith('HOLD_'))
                self.assertEqual((api.posts, api.downloads), ([], []))
        api, _ = self._wake_reader(conclusion='failure')
        self.assertTrue(self.repo_tick(api)['state'].startswith('HOLD_'))
        self.assertEqual((api.posts, api.downloads), ([], []))

    def test_repo_dispatch_pending_is_bounded_and_already_retain_is_never_repeated(self):
        api, read = self._wake_reader()
        api.canonical[42] = [dict(read, status='in_progress', conclusion=None)] * 10
        waits = []
        self.assertEqual(self.repo_tick(api, waits=waits)['state'], 'HOLD_SIGNALED_READER_PENDING')
        self.assertGreater(len(waits), 0)
        self.assertLessEqual(sum(waits), 15)
        self.assertEqual((api.posts, api.downloads), ([], []))
        api, _ = self._wake_reader()
        api.runs.append(run(43, 'dt-r1-retain 41 42', conclusion='failure'))
        self.assertEqual(self.repo_tick(api)['state'], 'NO_ELIGIBLE_SEALED_FOLLOWUP')
        self.assertEqual((api.posts, api.downloads), ([], []))


class ProspectiveAPI(FakeAPI):
    def cipher_artifact(self, row):
        original = super().cipher_artifact(row)
        if self.reports[row['id']]['schema'].startswith(('DT_R1_BLIND_DAY_OFFICIAL_', 'DT_R1_OFFICIAL_')):
            return dict(original, name=f"keirin-dt-r1-blind-day-cipher-{row['id']}")
        return original


class ProspectiveContinuationTests(unittest.TestCase):
    mode_base = 'dt-r1-official-prospective-base'
    mode_line = 'dt-r1-official-line-relationship-freeze'
    mode_line_reader = 'dt-r1-official-line-relationship-rescore'
    mode_third = 'dt-r1-official-back-third-freeze'
    mode_third_reader = 'dt-r1-official-back-third-rescore'
    event_type = 'keirin-dt-r1-prospective-finished'

    def setup(self):
        self.base = run(51, f'{self.mode_base} - -')
        self.receipt = dict(schema='DT_R1_BLIND_DAY_OFFICIAL_REPLAY_V1',
            scope='PROSPECTIVE_RESULTS_UNREAD_DAILY_BASELINE', state='PROSPECTIVE_BASELINE_CIPHER_SAVED',
            day_jst='2026-12-01', reader_run_id='51', reader_code_commit=CODE,
            model_id='chatgpt-dt-r1', model_sha256='f'*64, source_archive_commit='c'*40,
            result_archive_commit=None, registered_races=12, forecast_races=8,
            target_result_reads=0, target_result_reads_before_freeze=0, common_scorable=0,
            official_scorable=0, provider_source_requests=0, state_writes=0, production_promoted=False,
            forecast_cipher_sha256='1'*64, projection_sha256='2'*64,
            forecasts_frozen_at='2026-12-01T01:01:50Z', earliest_forecast_cutoff_at=OPEN_CUTOFF)
        return ProspectiveAPI([self.base], {51: self.receipt})

    def add_freeze(self, api, number, *, line=True):
        mode, prefix, scope, created = (
            (self.mode_line, 'LINE_RELATIONSHIP', 'ARCHIVED_TWO_YEAR_FITS_OFFICIAL_SEVEN_JST_DAY_RESEARCH',
             '2026-12-01T01:10:00Z') if line else
            (self.mode_third, 'BACK_THIRD', 'ARCHIVED_BACK_THIRD_FIT_OFFICIAL_SEVEN_JST_DAY_RESEARCH',
             '2026-12-01T01:30:00Z'))
        row = run(number, f'{mode} 51 -', created_at=created)
        api.runs.append(row)
        keys = ('day_jst','source_archive_commit','registered_races','forecast_races')
        api.reports[number] = dict({key:self.receipt[key] for key in keys},
            schema=f'DT_R1_OFFICIAL_{prefix}_PROSPECTIVE_V1', scope=scope,
            state=f'{prefix}_PROSPECTIVE_CIPHER_SAVED', reader_run_id=str(number), reader_code_commit=CODE,
            base_producer_run_id='51', base_model_sha256=self.receipt['model_sha256'],
            model_archive_commit='d'*40, model_sha256={'trial_arm': 'a'*64}, official_history_policy='ARCHIVED_BEFORE_AS_OF',
            forecast_cipher_sha256='3'*64, packet_sha256='4'*64,
            base_forecast_cipher_sha256=self.receipt['forecast_cipher_sha256'],
            base_projection_sha256=self.receipt['projection_sha256'], provider_source_requests=0,
            target_result_reads=0, state_writes=0, production_promoted=False, new_forecasts=8,
            forecasts_frozen_at=api.stamp(row,50))
        return row

    def add_reader(self, api, frozen, number, *, line=True, created=None):
        mode, prefix = (self.mode_line_reader, 'LINE_RELATIONSHIP') if line else (self.mode_third_reader, 'BACK_THIRD')
        created = created or ('2026-12-01T01:20:00Z' if line else '2026-12-01T01:40:00Z')
        row = run(number, f'{mode} {frozen["id"]} 51', created_at=created)
        api.runs.append(row)
        api.reports[number] = dict(api.reports[frozen['id']], reader_run_id=str(number),
            state=f'{prefix}_PROSPECTIVE_READY_FOR_OFFICIAL_RESULTS', producer_run_id=str(frozen['id']),
            readback_verified_at=api.stamp(row,50), server_witness_at=api.stamp(frozen,90),
            target_result_lookups=0, common_scorable=0, new_forecasts=0)
        return row

    def tick(self, api, *, event='schedule', payload=None, wait=lambda _:None, **kwargs):
        return followup.continue_once(api.gh, api, environ=dict(ENV,GITHUB_EVENT_NAME=event),
            checkout_sha=CODE, trigger_payload=payload, now=NOW, wait=wait, **kwargs)

    def wake(self, api, row, **kwargs):
        return self.tick(api, event='repository_dispatch',
                         payload=dict(action=self.event_type, client_payload={'run_id':str(row['id'])}), **kwargs)

    def assert_stage(self, api, mode, origin, base=None):
        self.assertEqual(len(api.posts), 1)
        args = api.posts.pop()
        fields = [args[i+1] for i,v in enumerate(args) if v=='-f']
        expected = ['ref=main',f'inputs[mode]={mode}',f'inputs[dt_r1_producer_run]={origin}',
                    'inputs[dossier_day]=2026-12-01']
        if base is not None:
            expected.append(f'inputs[dt_r1_blind_base_run]={base}')
        self.assertCountEqual(fields, expected)

    def test_enrolled_day_runs_each_freeze_and_independent_readback_once(self):
        api = self.setup()
        self.tick(api,event='workflow_run',payload={'workflow_run':self.base})
        self.assert_stage(api,self.mode_line,51)
        line = self.add_freeze(api,52)
        self.wake(api,line)
        self.assert_stage(api,self.mode_line_reader,52,51)
        reader = self.add_reader(api,line,53)
        verified = self.wake(api,reader)
        self.assertEqual(verified['verified_readback_run_id'], '53')
        self.assert_stage(api,self.mode_third,51)
        third = self.add_freeze(api,54,line=False)
        self.wake(api,third)
        self.assert_stage(api,self.mode_third_reader,54,51)
        reader = self.add_reader(api,third,55,line=False)
        verified = self.wake(api,reader)
        self.assertEqual(verified['state'], 'VERIFIED_PROSPECTIVE_READBACK')
        self.assertEqual(verified['verified_readback_run_id'], '55')
        self.tick(api)
        self.assertFalse(api.posts)
        self.assertTrue(all(int(path.split('/')[-2])<2000 for path in api.downloads))

    def test_failed_stage_leaves_the_independent_candidate_eligible(self):
        for failed_mode in ('freeze', 'reader'):
            with self.subTest(stage=failed_mode):
                api = self.setup()
                stage = self.add_freeze(api,52)
                if failed_mode == 'reader':
                    stage = run(53,f'{self.mode_line_reader} 52 51',created_at='2026-12-01T01:20:00Z')
                    api.runs.append(stage)
                stage['conclusion'] = 'failure'
                self.wake(api,stage)
                self.assert_stage(api,self.mode_third,51)

    def test_cancelled_prospective_stage_does_not_restart_the_day(self):
        api = self.setup()
        stage = self.add_freeze(api,52)
        stage['conclusion'] = 'cancelled'
        self.assertEqual(self.wake(api,stage)['state'], 'HOLD_SIGNALED_READER_FAILED')
        self.tick(api)
        self.assertFalse(api.posts)

    def test_bot_notification_can_arrive_before_github_records_completion(self):
        api = self.setup()
        line = self.add_freeze(api,52)
        line['created_at'] = '2026-12-01T01:48:33Z'
        api.reports[52]['forecasts_frozen_at'] = api.stamp(line,50)
        api.canonical[52] = [dict(line,status='in_progress'), line]
        elapsed = []
        self.wake(api,line,wait=elapsed.append,clock=lambda:sum(elapsed))
        self.assertEqual(elapsed, [3])
        self.assert_stage(api,self.mode_line_reader,52,51)

    def test_readback_requires_candidate_binding_and_github_completion_before_deadline(self):
        for invalid in ('missing_receipt', 'cipher', 'server_deadline'):
            with self.subTest(invalid=invalid):
                api = self.setup()
                line = self.add_freeze(api,52)
                reader = self.add_reader(api,line,53)
                if invalid == 'missing_receipt':
                    del api.reports[53]
                elif invalid == 'cipher':
                    api.reports[53]['forecast_cipher_sha256'] = 'e'*64
                else:
                    self.receipt['earliest_forecast_cutoff_at'] = '2026-12-01T01:36:00Z'
                result = self.wake(api,reader)
                self.assertNotIn('verified_readback_run_id', result)
                self.assertFalse(api.posts)
        api = self.setup()
        line = self.add_freeze(api,52)
        reader = self.add_reader(api,line,53)
        self.receipt['earliest_forecast_cutoff_at'] = '2026-12-01T01:37:00Z'
        result = self.wake(api,reader)
        self.assertEqual(result['verified_readback_run_id'], '53')
        self.assertEqual(result['next_stage_hold'], 'HOLD_PROSPECTIVE_T15_CLOSED')
        self.assertFalse(api.posts)

    def test_scheduled_catchup_verifies_a_recent_reader_without_a_notification(self):
        api = self.setup()
        line = self.add_freeze(api,52)
        reader = self.add_reader(api,line,53,created='2026-12-01T01:45:00Z')
        reader['updated_at'] = api.stamp(reader,91)
        result = self.tick(api)
        self.assert_stage(api,self.mode_third,51)
        self.assertEqual(result['verified_readback_run_id'], '53')

    def test_missing_prospective_receipt_allows_existing_scheduled_sealed_work(self):
        api = self.setup()
        del api.reports[51]
        api.runs.append(run(41,'dt-r1-shadow - -'))
        api.reports[41] = producer(41)
        result = self.tick(api)
        self.assertEqual(result['state'], 'DISPATCHED_SEALED_FOLLOWUP')
        self.assertEqual(result['mode'], 'dt-r1-readback')

    def test_prospective_rejects_closed_deadline_mixed_revision_or_wrong_cohort(self):
        for mutation in ('deadline','revision','cohort','unenrolled','duplicate_baseline'):
            with self.subTest(mutation=mutation):
                api = self.setup()
                if mutation=='deadline':
                    self.receipt['earliest_forecast_cutoff_at']=CLOSED_CUTOFF
                elif mutation=='revision':
                    api.runs[0]['head_sha']='b'*40
                elif mutation=='cohort':
                    row=self.add_freeze(api,52)
                    api.reports[row['id']]['registered_races']+=1
                elif mutation=='unenrolled':
                    api.runs[0]['display_title']='KEIRIN DT-R1 prospective baseline 2026-12-01'
                else:
                    api.runs.append(run(60,f'{self.mode_base} - -'))
                self.tick(api)
                self.assertFalse(api.posts)
