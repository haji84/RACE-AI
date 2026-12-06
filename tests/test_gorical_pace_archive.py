"""Source-free transport and archive regression coverage for GORICAL pace evidence."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from race_ai.gorical import pace_archive, pace_calibration as pace
from race_ai.keirin_github_evidence_client import API, PACE_WORKFLOW_RUNS
from scripts import keirin_gorical_retain_pace as cli
from tests.test_keirin_nationwide_cipher_history import git


RUN = '46759978747'
ATTEMPT = '2'
HEAD = 'a' * 40
PIN = 'b' * 40
NOW = datetime.fromisoformat('2026-12-02T02:04:00+09:00')
PLAN = pace.study_plan('2026-11-27', PIN, HEAD, now=NOW)
PATH = '.github/workflows/keirin-gorical-pace.yml'
REPO = dict(id=1416489937, full_name='haji84/RACE-AI')
RUN_URL = API + '/actions/runs/' + RUN
CREATED = '2026-12-01T17:02:00Z'
COMPLETE = '2026-12-01T17:04:00Z'
BOT = dict(id=41898282, login='github-actions[bot]', type='Bot')


def preflight():
    by_day = dict.fromkeys(PLAN['evaluation_days'], 30) | {PLAN['fit_day']: 23}
    geometry = by_day | {PLAN['fit_day']: 0}
    return pace._seal(dict(
        schema='GORICAL_OFFICIAL_PACE_ROLLING_PREFLIGHT_V1', plan=PLAN, state='HELD_TRAINING_GEOMETRY',
        training_races_upper_bound=23, evaluation_races_upper_bound=120, indexed_evaluation_days=4,
        indexed_races_upper_bound_by_day=by_day, training_geometry_races_upper_bound=0,
        evaluation_geometry_races_upper_bound=120, geometry_evaluation_days=4,
        geometry_races_upper_bound_by_day=geometry,
    ))


def verdict():
    fit = pace.fit_profile(PLAN, dict(paired_races=8, measured_starts=56, simulated_seconds=840,
                                      official_seconds=868))
    return pace.combine_reports(fit, [])


def qualified_verdict():
    report = verdict()
    market = dict(log_loss=4.0, brier=.9, ece_10_equal_width=.1, races=100, hit1=12)
    scores = dict(trifecta=dict(market, hit4=30), exacta=dict(market, hit2=20),
                  winner=dict(market, hit4=30), back_leader=dict(market, log_loss=1.0, hit4=30))
    arm = dict(timing=dict(starts=700, mae_seconds=.25, rmse_seconds=.3,
                           bias_seconds=-.01, interval_80_coverage=.8), scores=scores)
    return pace._seal(dict(report, state='FUTURE_VALIDATION_REQUIRED', missing_days=[],
                           paired_jst_days=4, paired_races=100, paired_rider_starts=700,
                           candidate_minus_current_mae_ci95_seconds=[-.5, -.1],
                           arms=dict(current=arm, candidate=arm),
                           by_day=[dict(day=day, paired_races=25, evidence_sha256='1' * 64)
                                   for day in PLAN['evaluation_days']]))


def event():
    upstream = dict(id=int(RUN), run_attempt=int(ATTEMPT), path=PATH, status='completed',
                    head_branch='main', head_sha=HEAD, repository=REPO, head_repository=REPO,
                    event='workflow_dispatch')
    return dict(repository=REPO, action='completed', workflow_run=upstream)


class PaceArchiveTests(TestCase):
    def setUp(self):
        self.run = dict(event()['workflow_run'], url=RUN_URL, created_at='2026-12-01T17:00:00Z',
                        conclusion='failure')
        self.artifacts, self.jobs, self.zips = [], [], {}
        self.client = Mock()
        self.client.json.side_effect = self.read_api
        self.client._read.side_effect = lambda path, archive: self.zips[path]

    def read_api(self, path):
        if path.endswith('/attempts/' + ATTEMPT):
            return self.run
        if path.endswith('/jobs?per_page=100&filter=all'):
            return dict(jobs=self.jobs, total_count=len(self.jobs))
        if path.endswith('/artifacts?per_page=100'):
            return dict(artifacts=self.artifacts, total_count=len(self.artifacts))
        self.fail(path)

    def add(self, kind, report, *, job_attempt=ATTEMPT, extra=False):
        identifier = 10 + len(self.artifacts)
        name = f'gorical-pace-{kind}-{ATTEMPT}'
        member = f'gorical-pace-{kind}.json'
        with BytesIO() as stream:
            with ZipFile(stream, 'w') as handle:
                handle.writestr(member, json.dumps(report))
                if extra:
                    handle.writestr('extra.json', '{}')
            raw = stream.getvalue()
        self.zips[f'/actions/artifacts/{identifier}/zip'] = raw
        url = API + '/actions/artifacts/' + str(identifier)
        self.artifacts.append(dict(id=identifier, name=name, url=url, archive_download_url=url+'/zip',
                                   digest='sha256:' + sha256(raw).hexdigest(), expired=False,
                                   size_in_bytes=len(raw), created_at=CREATED, workflow_run={
                                       'id': int(RUN), 'repository_id': REPO['id'], 'head_repository_id': REPO['id'],
                                       'head_sha': HEAD, 'head_branch': 'main',
                                   }))
        self.jobs.append(dict(name='fit' if kind == 'preflight' else 'aggregate', run_id=int(RUN), run_url=RUN_URL,
                              head_sha=HEAD, run_attempt=int(job_attempt), id=identifier + 100,
                              url=API + '/actions/jobs/' + str(identifier + 100),
                              status='completed', conclusion='success',
                              started_at='2026-12-01T17:01:00Z', completed_at=COMPLETE))

    def read(self):
        return pace_archive.read_pace_evidence(self.client, RUN, ATTEMPT, HEAD)

    def test_complete_verdict_carries_bounded_pair_count_without_changing_legacy_records(self):
        report = pace._seal(dict(qualified_verdict(), paired_races_upper_bound=103))
        self.add('verdict', report)
        retained = self.read()
        self.assertEqual(retained['report']['paired_races_upper_bound'], 103)
        self.assertEqual(pace_archive._archive_record(retained)[0], retained['report'])
        for invalid in (99, 145, True, None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                pace_archive._verdict(pace._seal(dict(report, paired_races_upper_bound=invalid)),
                                      HEAD, datetime.fromisoformat(COMPLETE))

    def test_replay_plan_uses_only_previous_closed_day_and_latest_closed_registration(self):
        plan = dict(day='2026-12-14', study_first_day='2026-12-06', archive_commit=PIN, count=4,
                    review_evidence_sha256='9' * 64)
        at = datetime.fromisoformat('2026-12-15T01:20:00+09:00')
        paths = {f'{pace_archive.FUTURE_PREFIX}/{day}.json' for day in
                 ('2026-11-28', '2026-12-06', '2026-12-15')}
        paths.add(f'{pace_archive.FUTURE_PREFIX}/reviews/fixture/digest.json')
        with (patch.object(pace_archive.official, '_check_archive_commit'),
              patch.object(pace_archive, '_future_paths', return_value=paths),
              patch.object(pace_archive.official, 'RecordStore') as store,
              patch.object(pace_archive, 'read_research_pace_selection') as select):
            store.return_value.head = PIN
            store.return_value.index = {'originals': {'fixture': {}},
                                        'results': {'fixture': [{'observed_at': '2026-12-14T14:55:00Z'}]}}
            for state in ('RESEARCH_PACE_ADOPTED', 'RESEARCH_PACE_RETAINED', 'RESEARCH_PACE_ROLLED_BACK'):
                select.reset_mock()
                select.return_value = dict(state=state, review_evidence_sha256='9' * 64)
                self.assertEqual(pace_archive.plan_retained_pace_replay('.', PIN, HEAD, at=at), plan)
                select.assert_called_once_with('.', PIN, '2026-12-06', '2026-12-14', HEAD, private_pem=None)
            self.assertTrue(all(call.args == ('.', '2026-12-14') and call.kwargs == {'index_commit': PIN}
                                for call in store.call_args_list))
            select.reset_mock()
            select.return_value = dict(state='RESEARCH_PACE_REJECTED')
            self.assertIsNone(pace_archive.plan_retained_pace_replay('.', PIN, HEAD, at=at))
            select.assert_called_once_with('.', PIN, '2026-12-06', '2026-12-14', HEAD, private_pem=None)

            select.reset_mock()
            select.side_effect = ValueError('FUTURE_RESEARCH_SELECTION_SCOPE')
            with self.assertRaisesRegex(ValueError, 'FUTURE_RESEARCH_SELECTION_SCOPE'):
                pace_archive.plan_retained_pace_replay('.', PIN, HEAD, at=at)
            select.assert_called_once_with('.', PIN, '2026-12-06', '2026-12-14', HEAD, private_pem=None)

            paths.add(f'{pace_archive.FUTURE_PREFIX}/2026-12-08.json')
            select.reset_mock()
            select.side_effect = ValueError('FUTURE_RESEARCH_SELECTION_CLOCK')
            with self.assertRaisesRegex(ValueError, 'FUTURE_RESEARCH_SELECTION_CLOCK'):
                pace_archive.plan_retained_pace_replay('.', PIN, HEAD, at=at)
            select.assert_called_once_with('.', PIN, '2026-12-08', '2026-12-14', HEAD, private_pem=None)

            select.reset_mock()
            prior = {'observed_at': '2026-12-14T14:55:00Z'}
            not_yet = {'observed_at': at.isoformat()}
            originals = dict.fromkeys(f'fixture-{i}' for i in range(1, 6))
            for results in ({'fixture-1': [not_yet]}, {'fixture-5': [prior]},
                            {'fixture-1': [prior], 'fixture-2': [not_yet]}):
                with self.subTest(results=results):
                    store.return_value.index = {'originals': originals, 'results': results}
                    self.assertIsNone(pace_archive.plan_retained_pace_replay('.', PIN, HEAD, at=at))
            select.assert_not_called()

    def test_prefers_successful_exact_verdict_and_retains_only_safe_projection(self):
        self.add('preflight', preflight())
        self.add('verdict', verdict())
        retained = self.read()
        self.assertEqual(retained['report']['kind'], 'verdict')
        self.assertEqual(retained['report']['state'], 'HELD_EVALUATION_DAYS')
        self.assertEqual(retained['source']['upstream_run_attempt'], int(ATTEMPT))
        self.assertEqual(retained['source']['job_id'], 111)
        self.assertEqual(retained['report']['arms']['current']['timing']['starts'], 0)
        self.assertNotIn('profile', retained['report'])

    def test_skips_old_attempt_job_and_missing_or_expired_artifact(self):
        self.assertIsNone(self.read())
        self.add('preflight', preflight())
        self.add('verdict', verdict(), job_attempt='1')
        self.assertEqual(self.read()['report']['state'], 'HELD_TRAINING_GEOMETRY')
        self.artifacts[0]['expired'] = True
        self.assertIsNone(self.read())

    def test_repository_dispatch_requires_exact_bot_and_retains_authentic_evidence(self):
        wake = dict(event()['workflow_run'], event='repository_dispatch', actor=BOT)
        pace_archive.checked_signal(wake, RUN, ATTEMPT, HEAD)
        self.run.update(event='repository_dispatch', actor=BOT)
        self.add('preflight', preflight())
        self.assertEqual(self.read()['report']['kind'], 'preflight')
        for actor in (None, {}, dict(BOT, id=7), dict(BOT, id=41898282.0), dict(BOT, login='different'),
                      dict(BOT, type='User')):
            with self.subTest(actor=actor), self.assertRaisesRegex(ValueError, 'RETENTION_RUN'):
                pace_archive.checked_signal(dict(wake, actor=actor), RUN, ATTEMPT, HEAD)
            self.run['actor'] = actor
            with self.assertRaisesRegex(ValueError, 'RETENTION_RUN'):
                self.read()

    def test_digest_clock_and_extra_zip_member_are_rejected(self):
        self.add('preflight', preflight(), extra=True)
        with self.assertRaises(ValueError):
            self.read()
        self.artifacts.clear()
        self.jobs.clear()
        self.add('preflight', dict(preflight(), evaluation_races_upper_bound=5))
        with self.assertRaises(ValueError):
            self.read()
        self.artifacts.clear()
        self.jobs.clear()
        self.add('preflight', preflight())
        self.jobs[0]['started_at'] = '2026-12-01T17:03:00Z'
        with self.assertRaises(ValueError):
            self.read()

    def test_preserves_qualified_status_and_distinguishes_regression(self):
        qualified = qualified_verdict()
        self.add('verdict', qualified)
        retained = self.read()['report']
        self.assertEqual(retained['state'], 'FUTURE_VALIDATION_REQUIRED')
        self.assertEqual(retained['arms']['candidate']['scores']['trifecta'],
                         qualified['arms']['candidate']['scores']['trifecta'])
        self.assertEqual(retained['arms']['current']['timing'], qualified['arms']['current']['timing'])
        self.artifacts.clear()
        self.jobs.clear()
        qualified.update(state='RETROSPECTIVE_REJECTED', candidate_minus_current_mae_ci95_seconds=[-.5, .1],
                         reasons=['HALF_LAP_MAE_GAIN_UNCERTAIN'])
        self.add('verdict', pace._seal(qualified))
        self.assertEqual(self.read()['report']['reasons'], ['HALF_LAP_MAE_GAIN_UNCERTAIN'])

    def test_wrong_source_pin_and_ambiguous_named_artifact_are_rejected(self):
        self.add('preflight', preflight())
        self.run['head_sha'] = 'd' * 40
        with self.assertRaises(ValueError):
            self.read()
        self.run['head_sha'] = HEAD
        self.artifacts.append(self.artifacts[0])
        with self.assertRaises(ValueError):
            self.read()

    def test_append_uses_existing_archive_and_keeps_first_proof(self):
        self.add('preflight', preflight())
        retained = self.read()
        storage = {}
        archive = pace_archive.archive

        def push(repo, head, files, message):
            self.assertTrue(all(path.startswith('state/keirin/gorical/v1/pace-evidence/2026-11-27/')
                                for path in files))
            storage.update(files)
            return 0, 'e' * 40

        with (patch.object(archive, '_remote', return_value=Path('.')),
              patch.object(pace_archive.official, 'fetch_partial_head', side_effect=['c' * 40, 'f' * 40, 'f' * 40]),
              patch.object(archive, '_cmd', return_value=(0, '')) as ancestry,
              patch.object(archive, 'read_blob_bytes', side_effect=lambda repo, head, path, **kw: storage.get(path)) as read,
              patch.object(archive, '_push_archive_files', side_effect=push) as write):
            saved = pace_archive.append_pace_evidence('.', retained)
            self.assertTrue(saved['written'])
            self.assertEqual(saved['archive_commit'], 'e' * 40)
            self.assertEqual(saved['readback_commit'], 'f' * 40)
            self.assertEqual(read.call_args.args[1], 'f' * 40)
            ancestry.assert_called_with(Path('.'), '--no-replace-objects', 'merge-base', '--is-ancestor',
                                        'e' * 40, 'f' * 40, okay=True)
            retry = pace._seal(dict(retained, source=dict(retained['source'], upstream_run_attempt=3)))
            again = pace_archive.append_pace_evidence('.', retry)
            self.assertFalse(again['written'])
            self.assertEqual(again['retained_evidence_sha256'], saved['retained_evidence_sha256'])
            inj = pace._seal(dict(retained, report=dict(retained['report'], private_data='synthetic')))
            with self.assertRaises(ValueError):
                pace_archive.append_pace_evidence('.', inj)
        self.assertEqual(write.call_count, 1)
        self.assertEqual(json.loads(next(iter(storage.values()))), retained)

    def test_qualifying_verdict_atomically_registers_one_fixed_future_window(self):
        self.add('verdict', qualified_verdict())
        retained = self.read()
        storage = {}
        archive = pace_archive.archive
        registration_path = 'state/keirin/gorical/v1/pace-future/2026-12-03.json'

        def push(repo, head, files, message):
            storage.update(files)
            return 0, 'e' * 40

        def git(repo, *args, **kwargs):
            if 'ls-tree' in args:
                return 0, '\n'.join(path for path in storage if '/pace-future/' in path)
            return 0, ''

        with (patch.object(archive, '_remote', return_value=Path('.')),
              patch.object(pace_archive.official, 'fetch_partial_head', return_value='f' * 40),
              patch.object(archive, '_cmd', side_effect=git),
              patch.object(archive, 'read_blob_bytes', side_effect=lambda repo, head, path, **kw: storage.get(path)),
              patch.object(archive, '_push_archive_files', side_effect=push) as write):
            saved = pace_archive.append_pace_evidence('.', retained, now=lambda: NOW)
            self.assertTrue(saved['written'])
            self.assertEqual(set(write.call_args.args[2]), {registration_path, pace_archive._archive_record(retained)[2]})
            registration = json.loads(storage[registration_path])
            self.assertEqual(saved['future_registration_sha256'], registration['evidence_sha256'])
            self.assertEqual(registration['retained_evidence_sha256'], retained['evidence_sha256'])
            self.assertEqual(registration['qualification_report_sha256'], retained['report']['report_evidence_sha256'])
            self.assertEqual(registration['qualification_code_sha'], HEAD)
            self.assertEqual(registration['official_index_commit'], PIN)
            self.assertEqual(registration['final_pace_scale'], retained['report']['final_pace_scale'])
            self.assertEqual(registration['first_day'], '2026-12-03')
            self.assertEqual(registration['last_day'], '2026-12-09')
            self.assertEqual(registration['minimum_paired_jst_days'], 4)
            self.assertEqual(registration['minimum_paired_races'], 100)
            self.assertEqual(registration['selection_policy'], pace_archive.FUTURE_HIT1_SELECTION_POLICY)
            self.assertIs(registration['operational_model_changed'], False)

            later = datetime.fromisoformat('2026-12-03T12:00:00+09:00')
            retry = pace_archive.append_pace_evidence('.', retained, now=lambda: later)
            self.assertFalse(retry['written'])
            self.assertEqual(write.call_count, 1)
            self.artifacts.clear()
            self.jobs.clear()
            self.add('verdict', pace._seal(dict(qualified_verdict(),
                                               candidate_minus_current_mae_ci95_seconds=[-.4, -.1])))
            overlapping = pace_archive.append_pace_evidence('.', self.read(), now=lambda: later)
            self.assertTrue(overlapping['written'])
            self.assertEqual(overlapping['future_registration_state'], 'HELD_OVERLAPPING_FUTURE_WINDOW')
            self.assertNotIn('2026-12-04.json', '\n'.join(storage))
            self.assertEqual(len(write.call_args.args[2]), 1)

    def test_future_registration_rechecks_qualification_before_any_write(self):
        self.add('verdict', qualified_verdict())
        retained = self.read()
        damaged = pace._seal(dict(retained, report=dict(retained['report'],
                                                      candidate_minus_current_mae_ci95_seconds=[-.3, .1])))
        invalid_clock = datetime.fromisoformat('2026-12-02T01:55:00+09:00')
        with patch.object(pace_archive.archive, '_remote') as remote:
            with self.assertRaises(ValueError):
                pace_archive.append_pace_evidence('.', damaged, now=lambda: NOW)
            with self.assertRaises(ValueError):
                pace_archive.append_pace_evidence('.', retained, now=lambda: invalid_clock)
            remote.assert_not_called()

    def test_future_window_moves_past_midnight_across_archive_conflict(self):
        self.add('verdict', qualified_verdict())
        retained = self.read()
        archive = pace_archive.archive
        storage, windows = {}, []
        times = iter(map(datetime.fromisoformat, ('2026-12-02T23:45:00+09:00',
                    '2026-12-02T23:48:00+09:00', '2026-12-02T23:58:00+09:00')))

        def push(repo, head, files, message):
            [candidate] = [path for path in files if '/pace-future/' in path]
            windows.append(candidate.rsplit('/', 1)[-1])
            if len(windows) == 1:
                return 1, 'e' * 40
            storage.update(files)
            return 0, 'a' * 40

        with (patch.object(archive, '_remote', return_value=Path('.')),
              patch.object(pace_archive.official, 'fetch_partial_head', return_value='f' * 40),
              patch.object(archive, '_cmd', return_value=(0, '')),
              patch.object(archive, 'read_blob_bytes', side_effect=lambda repo, head, path, **kw: storage.get(path)),
              patch.object(archive, '_push_archive_files', side_effect=push)):
            saved = pace_archive.append_pace_evidence('.', retained, now=lambda: next(times))
        self.assertEqual(windows, ['2026-12-03.json', '2026-12-04.json'])
        self.assertEqual(saved['future_first_day'], '2026-12-04')
        self.assertEqual(saved['future_last_day'], '2026-12-10')

    def test_independent_archive_reader_requires_original_atomic_registration(self):
        archive = pace_archive.archive
        with TemporaryDirectory() as folder:
            root = Path(folder)
            backing, writer, reader = (root / name for name in ('archive.git', 'writer', 'reader'))
            git(root, 'init', '--bare', '-b', archive.BRANCH, str(backing))
            git(root, 'clone', str(backing), str(writer))
            with patch.dict(os.environ, GIT_COMMITTER_DATE='2026-12-02T00:01:00+09:00'):
                git(writer, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                    'commit', '--allow-empty', '-m', 'Archive root')
            git(writer, 'push', 'origin', f'HEAD:refs/heads/{archive.BRANCH}')
            git(root, 'clone', str(backing), str(reader))
            official_pin = git(writer, 'rev-parse', 'HEAD')
            report = qualified_verdict()
            plan = pace.study_plan(PLAN['fit_day'], official_pin, HEAD, now=NOW)
            report['profile'] = pace._seal(dict(report['profile'], plan=plan))
            self.add('verdict', pace._seal(report))
            with patch.dict(os.environ, GIT_COMMITTER_DATE=NOW.isoformat()):
                saved = pace_archive.append_pace_evidence(writer, self.read(), synthetic_local=True, now=lambda: NOW)
            index = pace_archive.official.fetch_partial_head(reader, synthetic_local=True, with_ancestry=True)
            active = pace_archive.read_future_registration(reader, index, '2026-12-05')
            self.assertEqual(active['evidence_sha256'], saved['future_registration_sha256'])
            self.assertEqual(active['official_index_commit'], official_pin)
            self.assertIsNone(pace_archive.read_future_registration(reader, index, '2026-12-02'))
            self.assertIsNone(pace_archive.read_future_registration(reader, index, '2026-12-10'))
            from race_ai.gorical.pace_prospective import combine_future_pace, summarize_pace_day
            closed = datetime.fromisoformat('2026-12-10T01:20:00+09:00')
            registration, scope = pace_archive.next_closed_future_review(reader, index, closed)
            self.assertEqual(registration, active)
            measurements = [summarize_pace_day(active, f'2026-12-{day:02}', []) for day in range(3, 10)]
            review = combine_future_pace(active, measurements, observed_at=closed)
            with patch.dict(os.environ, GIT_COMMITTER_DATE=closed.isoformat()):
                saved_review = pace_archive.append_future_review(reader, index, HEAD, active, scope, review,
                                                                synthetic_local=True)
            latest = pace_archive.official.fetch_partial_head(writer, synthetic_local=True, with_ancestry=True)
            self.assertEqual(latest, saved_review['archive_commit'])
            self.assertIsNone(pace_archive.next_closed_future_review(writer, latest, closed))
            study_first, later_day = active['first_day'], '2026-12-12'
            private_pem = None

            def read_selection(pin, day=later_day):
                return pace_archive.read_research_pace_selection(reader, pin, study_first, day, HEAD,
                                                                  private_pem=private_pem)

            def replay_report(pin, *, selected=True):
                from scripts import keirin_gorical as replay
                from tests.test_gorical_model import card

                def replay_fixture(*, predict, config, **_kwargs):
                    result = predict(card(), [], config=config, seed=47)
                    return dict(scores={'fixture': 1}, predictor_config=result['config'],
                                distribution_sha256=pace.digest(result['trifecta']))

                command = ['official-replay', '--repo', str(reader), '--day', later_day, '--index-commit', pin]
                if selected:
                    command.extend(['--retained-pace-study-first', study_first])
                stdout, stderr = StringIO(), StringIO()
                test_key = private_pem.decode() if private_pem else 'fixture-only'
                with (patch.dict(os.environ, RACE_AI_KEIRIN_PRIVATE_RSA_PEM=test_key, GITHUB_SHA=HEAD),
                      patch.object(replay, 'check_output', return_value=HEAD),
                      patch('race_ai.gorical.official.run_official_replay', side_effect=replay_fixture),
                      redirect_stdout(stdout), redirect_stderr(stderr)):
                    status = replay.main(command)
                self.assertEqual(status, 0, stderr.getvalue())
                result = json.loads(stdout.getvalue())
                selection = read_selection(pin) if selected else None
                self.assertEqual(result.get('research_pace_selection'), selection)
                return result

            baseline = replay_report(latest, selected=False)
            held = replay_report(latest)
            self.assertNotIn('final_pace_scale', held['predictor_config'])
            self.assertEqual(held['distribution_sha256'], baseline['distribution_sha256'])
            with self.assertRaisesRegex(ValueError, 'FUTURE_RESEARCH_SELECTION_CLOCK'):
                read_selection(latest, '2026-12-10')
            retry = pace_archive.append_future_review(writer, index, HEAD, active, scope, review, synthetic_local=True)
            self.assertFalse(retry['written'])
            self.assertEqual(retry['retained_evidence_sha256'], saved_review['retained_evidence_sha256'])
            amended = f'{pace_archive.official.ROOT}/2026-12-09/index.json'
            status, changed_index = archive._push_archive_files(writer, latest, {amended: b'{}\n'},
                                                                 'Invented indexed amendment')
            self.assertEqual(status, 0)
            self.assertEqual(changed_index, pace_archive.official.fetch_partial_head(
                reader, synthetic_local=True, with_ancestry=True))
            changed_registration, amended_scope = pace_archive.next_closed_future_review(reader, changed_index, closed)
            self.assertEqual(changed_registration, active)
            self.assertNotEqual(amended_scope, scope)
            from tests.test_gorical_pace_prospective import sample
            accepted_sample = sample()
            accepted_sample['outcomes']['candidate']['trifecta']['log_loss'] = 1.0
            dates = [f'2026-12-{day:02}' for day in range(3, 10)]
            accepted = combine_future_pace(active, [
                summarize_pace_day(active, day, [accepted_sample] * 25 if i < 4 else [])
                for i, day in enumerate(dates)
            ], observed_at=closed)
            with self.assertRaisesRegex(ValueError, 'FUTURE_RESEARCH_SELECTION_SCOPE'):
                read_selection(changed_index)
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
            from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY

            key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
            private_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption())
            public = key.public_key()
            owner_key = reader / OWNER_PUBLIC_KEY
            owner_key.parent.mkdir(parents=True, exist_ok=True)
            owner_key.write_bytes(public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
            key_pin = sha256(public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))
            pinning = patch.object(pace_archive.score_privacy.codec.storage, 'PINNED_OWNER_SPKI_SHA256', key_pin.hexdigest())
            pinning.start()
            self.addCleanup(pinning.stop)
            with (patch.object(archive, '_push_archive_files') as push,
                  self.assertRaisesRegex(ValueError, 'EVIDENCE_OWNER_PRIVATE_PEM')):
                pace_archive.append_future_review(reader, changed_index, HEAD, active, amended_scope, accepted,
                                                  private_pem=b'invalid', synthetic_local=True)
            push.assert_not_called()
            with patch.dict(os.environ, GIT_COMMITTER_DATE=closed.isoformat()):
                chosen = pace_archive.append_future_review(reader, changed_index, HEAD, active, amended_scope, accepted,
                                                           private_pem=private_pem, synthetic_local=True)
            self.assertEqual(chosen['research_decision']['state'], 'RESEARCH_PACE_ADOPTED')
            self.assertEqual(chosen['research_decision']['selected_final_pace_scale'], active['final_pace_scale'])
            chosen_path = pace_archive._future_review_path(active, amended_scope)
            public_result = json.loads(archive.read_blob_bytes(reader, chosen['archive_commit'], chosen_path))
            self.assertEqual(public_result['report'], pace_archive.public_future_review_report(accepted))
            self.assertNotIn('arms', public_result['report'])
            self.assertNotIn(accepted['evidence_sha256'], str(public_result))
            with self.assertRaisesRegex(ValueError, 'FUTURE_REVIEW_METRICS_PAIR'):
                pace_archive.read_research_pace_selection(reader, chosen['archive_commit'], study_first, later_day, HEAD)
            adopted = replay_report(chosen['archive_commit'])
            self.assertEqual(adopted['predictor_config']['final_pace_scale'], active['final_pace_scale'])
            self.assertNotEqual(adopted['distribution_sha256'], baseline['distribution_sha256'])
            self.assertEqual(replay_report(chosen['archive_commit'], selected=False), baseline)

            parent = pace_archive.official.fetch_partial_head(writer, synthetic_local=True, with_ancestry=True)
            status, corrected_index = archive._push_archive_files(
                writer, parent, {amended: b'{"corrected":true}\n'}, 'Invented source correction', replace_path=amended)
            self.assertEqual(status, 0)
            pace_archive.official.fetch_partial_head(reader, synthetic_local=True, with_ancestry=True)
            with patch.object(archive, '_push_archive_files') as push:
                missed = pace_archive.append_future_review(reader, changed_index, HEAD, active, amended_scope, accepted,
                                                           private_pem=private_pem, synthetic_local=True)
            self.assertEqual(missed['state'], 'HELD_FUTURE_REVIEW_SCOPE_CHANGED')
            push.assert_not_called()
            _, corrected_scope = pace_archive.next_closed_future_review(reader, corrected_index, closed)
            regressed = combine_future_pace(active, [
                summarize_pace_day(active, day, [sample(.9)] * 25 if i < 4 else [])
                for i, day in enumerate(dates)
            ], observed_at=closed)
            with self.assertRaisesRegex(ValueError, 'FUTURE_RESEARCH_SELECTION_SCOPE'):
                read_selection(corrected_index)
            with patch.dict(os.environ, GIT_COMMITTER_DATE='2026-12-10T23:59:50+09:00'):
                restored = pace_archive.append_future_review(reader, corrected_index, HEAD, active, corrected_scope,
                                                             regressed, private_pem=private_pem, synthetic_local=True)
            with self.assertRaisesRegex(ValueError, 'FUTURE_RESEARCH_SELECTION_CLOCK'):
                read_selection(restored['archive_commit'], '2026-12-11')
            decision = restored['research_decision']
            self.assertEqual(decision['state'], 'RESEARCH_PACE_ROLLED_BACK')
            self.assertEqual(decision['selected_final_pace_scale'], 1.0)
            self.assertEqual(decision['prior_review_evidence_sha256'], chosen['retained_evidence_sha256'])
            self.assertIs(decision['operational_model_changed'], False)
            rolled_back = replay_report(restored['archive_commit'])
            self.assertNotIn('final_pace_scale', rolled_back['predictor_config'])
            self.assertEqual(rolled_back['distribution_sha256'], baseline['distribution_sha256'])

            review_path = pace_archive._future_review_path(active, corrected_scope)
            saved_review = json.loads(archive.read_blob_bytes(
                writer, restored['archive_commit'], review_path, max_bytes=pace_archive.MAX_RETAINED))
            forged = pace._seal(dict(saved_review, research_decision=chosen['research_decision']))
            status, replaced = archive._push_archive_files(
                writer, restored['archive_commit'], {review_path: json.dumps(forged).encode()},
                'Invented invalid research selection replacement', replace_path=review_path)
            self.assertEqual(status, 0)
            pace_archive.official.fetch_partial_head(reader, synthetic_local=True, with_ancestry=True)
            with self.assertRaisesRegex(ValueError, 'GORICAL_SCORE_METRICS_BINDING'):
                read_selection(replaced)

            path = f"{pace_archive.FUTURE_PREFIX}/{active['first_day']}.json"
            changed = dict(active, operational_model_changed=True)
            parent = pace_archive.official.fetch_partial_head(writer, synthetic_local=True, with_ancestry=True)
            status, _ = archive._push_archive_files(writer, parent, {path: json.dumps(pace._seal(changed)).encode()},
                                                    'Invalid replacement', replace_path=path)
            self.assertEqual(status, 0)
            successor = pace_archive.official.fetch_partial_head(reader, synthetic_local=True, with_ancestry=True)
            with self.assertRaises(ValueError):
                pace_archive.read_future_registration(reader, successor, '2026-12-05')
            self.assertEqual(pace_archive.read_future_registration(reader, index, '2026-12-05'), active)

    def test_qualification_holds_if_geometry_or_input_runtime_changed(self):
        qualification = dict(qualification_code_sha=HEAD)
        with (patch.object(pace_archive, 'read_future_registration', return_value=qualification),
              patch.object(pace_archive.archive, '_cmd', side_effect=[(0, ''), (0, ''), (1, '')]) as git_status):
            self.assertIsNone(pace_archive.read_compatible_future_registration('.', PIN, '2026-12-05', 'd' * 40))
        self.assertIn('research/chatgpt_dt_r1/fixtures/venue_geometry.json', git_status.call_args.args)
        self.assertIn('research/chatgpt_dt_r1/official_inputs.py', git_status.call_args.args)
        self.assertIn('research/chatgpt_dt_r1/requirements.txt', git_status.call_args.args)

    def test_research_adoption_requires_strictly_negative_paired_day_interval(self):
        from race_ai.gorical.pace_prospective import combine_future_pace, summarize_pace_day
        from tests.test_gorical_pace_prospective import CLOSED, DAYS, registration, sample

        registered = registration()
        reports = [summarize_pace_day(registered, day, [sample()] * 25 if i < 4 else [])
                   for i, day in enumerate(DAYS)]
        report = combine_future_pace(registered, reports, observed_at=CLOSED)
        for interval in (None, [-.1, 0], [-.2, .1]):
            with self.subTest(interval=interval):
                decision = pace_archive._research_pace_decision(
                    dict(report, candidate_minus_current_trifecta_log_loss_ci95=interval), None)
                self.assertEqual(decision['state'], 'RESEARCH_PACE_HELD')
                self.assertEqual(decision['selected_final_pace_scale'], 1.0)
                self.assertIs(decision['operational_model_changed'], False)
        for counts in (dict(paired_jst_days=3), dict(paired_races=99)):
            with self.subTest(counts=counts), self.assertRaisesRegex(ValueError, 'FUTURE_RESEARCH_VERDICT'):
                pace_archive._research_pace_decision(
                    dict(report, candidate_minus_current_trifecta_log_loss_ci95=[-.2, -.1], **counts), None)

    def test_runtime_matches_full_upstream_event_before_api_access(self):
        with TemporaryDirectory() as folder:
            payload = Path(folder) / 'event.json'
            payload.write_text(json.dumps(event()))
            env = dict(cli.RUNTIME, GITHUB_EVENT_NAME='workflow_run', GITHUB_EVENT_PATH=str(payload),
                       GITHUB_WORKSPACE=folder, GITHUB_SHA=HEAD)
            args = ['--repo', folder, '--upstream-run', RUN, '--upstream-attempt', ATTEMPT, '--upstream-sha', HEAD]
            with (patch.dict(cli.os.environ, env, clear=True),
                  patch.object(cli.archive, '_cmd', return_value=(0, HEAD)),
                  patch.object(cli, 'read_pace_evidence', return_value=None) as read,
                  patch.object(cli, 'append_pace_evidence') as write,
                  redirect_stdout(StringIO()) as out, redirect_stderr(StringIO())):
                self.assertEqual(cli.main(args), 0)
                self.assertEqual(json.loads(out.getvalue())['state'], 'HELD_PACE_EVIDENCE_UNAVAILABLE')
                read.assert_called_once()
                write.assert_not_called()
                args[5] = '1'
                self.assertEqual(cli.main(args), 1)
                self.assertEqual(read.call_count, 1)

    def test_reconciles_unstored_bot_verdict_after_missing_completion(self):
        self.add('verdict', verdict())
        listed = dict(self.run, event='repository_dispatch', actor=BOT, conclusion='success', updated_at=COMPLETE)
        self.run = listed
        older = dict(listed, id=int(RUN) - 1, updated_at='2026-12-01T17:03:00Z')
        later_no_fit = dict(listed, id=int(RUN) + 1, created_at='2026-12-01T23:00:00Z',
                            updated_at='2026-12-01T23:01:00Z')
        user_dispatch = dict(listed, id=int(RUN) + 2, actor=dict(id=1, login='owner', type='User'))
        rows = [older, listed, later_no_fit, user_dispatch]
        self.client.json.side_effect = lambda path: (
            dict(total_count=len(rows), workflow_runs=rows) if path == PACE_WORKFLOW_RUNS else self.read_api(path))
        clock = datetime.fromisoformat('2026-12-02T11:30:00+09:00')
        with (patch.object(cli, '_retained_attempts', return_value={(older['id'], int(ATTEMPT), HEAD)}),
              patch.object(cli, 'append_pace_evidence', return_value={'written': True}) as retain):
            result = cli.reconcile_recent('.', self.client, now=clock)
        self.assertEqual(result['retained'][0]['upstream_run_id'], RUN)
        self.assertEqual(result['retained'][0]['kind'], 'verdict')
        self.assertEqual(retain.call_args.args[1]['source']['upstream_run_id'], int(RUN))
        attempts = [row.args[0] for row in self.client.json.call_args_list if '/attempts/' in row.args[0]]
        self.assertEqual(attempts, [RUN_URL.removeprefix(API) + '/attempts/' + ATTEMPT])

    def test_recovery_authenticates_the_wake_before_reading_run_inventory(self):
        with TemporaryDirectory() as folder:
            payload = Path(folder) / 'event.json'
            env = dict(cli.RUNTIME, GITHUB_EVENT_NAME='repository_dispatch', GITHUB_EVENT_PATH=str(payload),
                       GITHUB_WORKSPACE=folder, GITHUB_SHA=HEAD,
                       GITHUB_ACTOR=BOT['login'], GITHUB_ACTOR_ID=str(BOT['id']))
            args = ['--repo', folder, '--reconcile-recent']
            notice = dict(action='keirin-official-sp-result-ready', repository=REPO, sender=BOT,
                          client_payload={'run_id': 101})
            with (patch.dict(cli.os.environ, env, clear=True),
                  patch.object(cli.archive, '_cmd', return_value=(0, HEAD)),
                  patch.object(cli, 'reconcile_recent', return_value={'retained': []}) as recover,
                  redirect_stdout(StringIO()), redirect_stderr(StringIO())):
                payload.write_text(json.dumps(notice))
                self.assertEqual(cli.main(args), 0)
                recover.assert_called_once()
                payload.write_text(json.dumps(dict(notice, sender=dict(BOT, id=2))))
                self.assertEqual(cli.main(args), 1)
                payload.write_text(json.dumps(dict(notice, action='keirin-official-sp-source-ready')))
                self.assertEqual(cli.main(args), 1)
                self.assertEqual(recover.call_count, 1)

    def test_recovery_can_upgrade_a_ready_preflight_to_its_verdict(self):
        self.add('preflight', preflight())
        saved = self.read()
        saved['report']['state'] = 'READY_FOR_AUTHENTICATED_FIT'
        saved['evidence_sha256'] = pace.digest({key: value for key, value in saved.items() if key != 'evidence_sha256'})
        _, _, path = pace_archive._archive_record(saved)
        with (patch.object(cli.official, 'fetch_partial_head', return_value=PIN),
              patch.object(cli.archive, '_cmd', return_value=(0, path)),
              patch.object(cli.archive, 'read_blob_bytes', return_value=json.dumps(saved).encode())):
            self.assertEqual(cli._retained_attempts('.', {PLAN['fit_day']}), set())

    def test_recovery_is_bounded_and_continues_after_a_bad_attempt(self):
        now = datetime.fromisoformat('2026-12-02T11:30:00+09:00')
        picked = [(number, 1, HEAD) for number in (103, 102, 101)]
        with (patch.object(cli, '_recent_attempts', return_value=[(identity, NOW) for identity in picked]),
              patch.object(cli, '_retained_attempts', return_value=set()),
              patch.object(cli, '_completed_calibration', return_value=True),
              patch.object(cli, '_retain', side_effect=[ValueError(), {'kind': 'verdict'}, {'kind': 'verdict'}]) as read):
            self.client.stopped_reason = None
            recovered = cli.reconcile_recent('.', self.client, now=now)
        self.assertEqual([call.args[2] for call in read.call_args_list], ['103', '102'])
        self.assertEqual(recovered['failed'], 1)
        self.assertEqual(recovered['retained'], [{'kind': 'verdict'}])

    def test_recovery_uses_its_artifact_allowance_on_runs_that_fit(self):
        now = datetime.fromisoformat('2026-12-02T11:30:00+09:00')
        picked = [(number, 1, HEAD) for number in (103, 102, 101)]
        with (patch.object(cli, '_recent_attempts', return_value=[(identity, NOW) for identity in picked]),
              patch.object(cli, '_retained_attempts', return_value=set()),
              patch.object(cli, '_completed_calibration', side_effect=[False, False, True]),
              patch.object(cli, '_retain', return_value={'kind': 'verdict'}) as read):
            recovered = cli.reconcile_recent('.', self.client, now=now)
        self.assertEqual(read.call_args.args[2], '101')
        self.assertEqual(recovered['retained'], [{'kind': 'verdict'}])
