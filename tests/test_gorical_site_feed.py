from copy import deepcopy
from datetime import timedelta
import json
from itertools import permutations
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import publication, site_feed
from race_ai.keirin_public_forecasts import PublicForecastGit
from research.chatgpt_dt_r1.policy import clock

DAY = '2026-12-06'
AT = clock(DAY + 'T08:15:00+09:00')
PIN = 'a' * 40
PATH = f'gorical/{DAY}.json'


def row(number=1, *, variable=True, cutoff='08:47:00', tickets=None):
    picks = ['1-2-3', '1-3-2', '2-1-3', '2-3-1'] if tickets is None else tickets
    value = dict(race_id=DAY.replace('-', '') + f'30{number:02d}',
                 cutoff_at=clock(f'{DAY}T{cutoff}+09:00').isoformat(),
                 verified_at=clock(f'{DAY}T07:50:00+09:00').isoformat(),
                 model_version='gorical-motion-v3', starter_cars=[1, 2, 3],
                 trifecta=picks, exacta=['1-2', '2-3'], result_status='PENDING', result_top3=None)
    if variable:
        value['ticket_selection'] = {
            'policy': 'gorical-variable-v1',
            'confidence': {'status': 'UNCALIBRATED', 'main_probability': .2,
                           'selected_probability': .2 if len(picks) == 1 else .5,
                           'selected_mc_standard_error': .02, 'trials': 1000},
        }
    return value


def packet(*rows):
    return dict(schema=publication.SCHEMA, day=DAY, observed_at=AT.isoformat(), archive_commit=PIN,
                official_originals=len(rows), holds={}, races=sorted(rows, key=lambda r: (r['cutoff_at'], r['race_id'])))


class LocalGit(PublicForecastGit):
    def _remote(self):
        return 'origin'


class SiteFeedTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.repo, remote = folder / 'repo', folder / 'remote.git'
        for cwd, args in ((folder, ['init', '--bare', str(remote)]), (folder, ['init', str(self.repo)]),
                          (self.repo, ['remote', 'add', 'origin', str(remote)])):
            subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True)
        self.store = LocalGit(self.repo)
        self.parent = self.store.commit({'forecasts/2026-12-06.json': b'untouched fixture\n'}, None)
        self.store.push(self.parent, None)

    def publish(self, *rows, now=lambda: AT):
        return site_feed.publish(self.repo, packet(*rows), store=self.store, now=now)

    def read(self, commit=None):
        return json.loads(self.store.read_previous(commit or self.store.head(), PATH))

    def test_minimal_projection_and_retry_from_bare_remote(self):
        first = row(tickets=['3-2-1'])
        legacy = row(2, variable=False)
        report = self.publish(first, legacy)
        self.assertEqual(report['added_races'], 1)
        self.assertTrue(report['read_back_before_cutoff'])
        self.assertEqual(self.read(), {'schema': 'RACE_AI_KEIRIN_GORICAL_SITE_V1', 'day': DAY, 'races': [
            {key: first[key] for key in ('race_id', 'cutoff_at', 'verified_at', 'trifecta')}]})
        self.assertEqual(self.store.run(['diff-tree', '--no-commit-id', '--name-only', '-r', self.parent,
                                         self.store.head()]).decode().splitlines(), [PATH])
        self.assertEqual(self.publish(first, legacy)['added_races'], 0)
        self.assertEqual(self.store.head(), report['commit'])

    def test_twelve_tickets_preserve_order_and_thirteen_are_held(self):
        picks = ['-'.join(numbers) for numbers in permutations('1234', 3)]
        maximum = dict(row(tickets=picks[:12]), starter_cars=[1, 2, 3, 4])
        self.publish(maximum)
        self.assertEqual(self.read()['races'][0]['trifecta'], picks[:12])
        with self.assertRaises(ValueError):
            self.publish(dict(maximum, trifecta=picks[:13]))

    def test_preserves_existing_rows_and_rejects_conflicting_selections(self):
        first = row(tickets=['3-2-1'])
        self.publish(first)
        self.publish(row(2, cutoff='10:30:00'), now=lambda: AT + timedelta(hours=1))
        old = self.read()
        self.assertEqual([item['race_id'][-2:] for item in old['races']], ['01', '02'])
        with self.assertRaisesRegex(ValueError, 'IMMUTABLE_ROW'):
            self.publish(row(tickets=['1-2-3']), row(3, cutoff='11:00:00'))
        self.assertEqual(self.read(), old)

    def test_no_write_for_expired_or_cross_day_packet_or_when_cutoff_changes_during_write(self):
        source = row(tickets=['3-2-1'])
        close = clock(source['cutoff_at'])
        self.assertEqual(self.publish(source, now=lambda: close)['added_races'], 0)
        self.assertEqual(self.publish(source, now=lambda: AT + timedelta(days=1))['added_races'], 0)
        clock_steps = iter([AT, close])
        with self.assertRaisesRegex(ValueError, 'CUTOFF'):
            self.publish(source, now=lambda: next(clock_steps))
        self.assertEqual(self.store.head(), self.parent)
        self.assertIsNone(self.store.read_previous(self.parent, PATH))

    def test_concurrent_unrelated_public_commit_is_kept_over_retry(self):
        source = row(tickets=['3-2-1'])
        actual_push = self.store.push
        unrelated = self.store.commit({'other.json': b'{}\n'}, self.parent)

        def race(commit, parent):
            if parent == self.parent:
                actual_push(unrelated, self.parent)
            actual_push(commit, parent)

        with patch.object(self.store, 'push', side_effect=race):
            report = self.publish(source)
        self.assertEqual(report['added_races'], 1)
        self.assertEqual(self.store.run(['show', f'{report["commit"]}:other.json']), b'{}\n')

    def test_bad_prior_data_and_late_authentication_are_fail_closed(self):
        source = row(tickets=['3-2-1'])
        late = dict(source, verified_at=(clock(source['cutoff_at']) - timedelta(minutes=14)).isoformat())
        with self.assertRaises(ValueError):
            self.publish(late)
        self.assertEqual(self.store.head(), self.parent)
        bad = dict(schema=site_feed.SCHEMA, day=DAY, races=[
                   {key: source[key] for key in ('race_id', 'cutoff_at', 'verified_at', 'trifecta')}])
        for updates in ({'odds': {}}, {'trifecta': ['1-1-2']}, {'trifecta': ['1-2-3', '1-2-3']}):
            mutated = deepcopy(bad)
            mutated['races'][0].update(updates)
            with self.assertRaises(ValueError):
                site_feed.checked(mutated)
        invalid_parent = self.store.commit({PATH: json.dumps(dict(bad, private_original='forbidden')).encode()},
                                           self.parent)
        self.store.push(invalid_parent, self.parent)
        with self.assertRaises(ValueError):
            self.publish(source)
        self.assertEqual(self.store.head(), invalid_parent)

    def test_recovery_checks_missing_open_retained_slots_only(self):
        from types import SimpleNamespace
        from race_ai.gorical.freeze import _slot
        from race_ai.gorical.shadow_archive import PREFIX

        published, missing, expired, absent = row(), row(2), row(3, cutoff='08:16:00'), row(4)
        self.publish(published)
        initial = self.store.head()
        sources = {
            entry['race_id']: {'cutoff_at': entry['cutoff_at'], 'observed_at': (AT - timedelta(minutes=40)).isoformat()}
            for entry in (published, missing, expired, absent)
        }
        paths = [f'{PREFIX}/{DAY}/{_slot(DAY, entry["race_id"])}.origin.json'
                 for entry in (missing, expired)]
        with (patch('race_ai.keirin_official_nationwide_records.RecordStore', return_value=SimpleNamespace(
                index={'originals': sources})) as archive,
              patch('race_ai.gorical.shadow_archive._origin_paths', return_value=paths) as origins):
            scoped, _ = site_feed.scheduled_recovery_scope(self.repo, DAY, PIN, at=AT, store=self.store)
            self.assertEqual(scoped, {_slot(DAY, missing['race_id'])})
            origins.return_value = paths[1:]
            scoped, current = site_feed.scheduled_recovery_scope(self.repo, DAY, PIN, at=AT, store=self.store)
            self.assertFalse(scoped)
            self.assertEqual(current, {
                'state': 'GORICAL_SITE_CURRENT', 'day_jst': DAY, 'added_races': 0,
                'published_races': 1, 'commit': initial, 'reason': 'NO_UNPUBLISHED_OPEN_ORIGINS',
            })
        archive.assert_called_with(self.repo, DAY, index_commit=PIN)
        self.assertEqual(self.store.head(), initial)


class CalibrationLineageTests(TestCase):
    @classmethod
    def setUpClass(cls):
        from tests.test_gorical_settlement import GoricalSettlementTests

        GoricalSettlementTests.setUpClass()

    def setUp(self):
        from tests import test_gorical_freeze as fixture
        from tests.test_gorical_settlement import GoricalSettlementTests

        self.fixture = fixture
        self.witness = GoricalSettlementTests()
        self.witness.setUp()
        self.addCleanup(self.witness.doCleanups)
        self.repo = Path(self.enterContext(TemporaryDirectory()))
        self.git('init')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'user.name', 'Fixture')
        sources = ('race_ai/gorical/model.py', 'race_ai/gorical/freeze.py', 'race_ai/gorical/official.py',
                   'race_ai/gorical/replay.py', 'race_ai/gorical/ticket_selection.py', 'race_ai/gorical/pairing.py',
                   'research/chatgpt_dt_r1/official_history.py', 'research/chatgpt_dt_r1/venues.py',
                   'research/chatgpt_dt_r1/fixtures/venue_geometry.json', 'scripts/keirin_gorical_shadow.py')
        for path in sources:
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f'{path}\n')
        self.code = self.commit()
        self.at = self.fixture.CUTOFF + timedelta(minutes=10)

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self):
        self.git('add', '.')
        self.git('commit', '-m', 'fixture')
        return self.git('rev-parse', 'HEAD')

    def receipt(self, *, code=None, training='a', version=None, adaptive=False):
        from hashlib import sha256

        from race_ai.gorical import freeze
        from race_ai.gorical.model import SimulationConfig
        from race_ai.gorical.ticket_selection import make_selection
        from research.chatgpt_dt_r1.policy import digest

        f, w = self.fixture, self.witness
        payload = freeze.codec.decrypt_evidence(w.raw, w.private)
        forecast = payload['forecast']
        forecast.update(training_sha256=training * 64, input_sha256=training * 64)
        config = freeze.ADAPTIVE_P1_CONFIG if adaptive else SimulationConfig()
        forecast['config'] = config.forecast_config()
        forecast['simulation']['trials'] = config.trials
        if adaptive:
            forecast['model_version'] += '-adaptive-p1-v1'
            forecast['simulation'].update(precision_target_met=True, observed_max_95pct_monte_carlo_half_width=.005,
                                          convergence=[{'trials': config.trials, 'observed_half_width': .005}])
        if version:
            forecast['model_version'] = version
        payload['forecast_sha256'] = digest(forecast)
        payload['ticket_selection'] = make_selection(forecast)
        payload['code_commit'] = code or self.code
        raw = freeze.codec.seal_evidence(payload, w.public, f.DAY, payload['seal_started_at'])
        initial = dict(w.row, cipher_sha256=sha256(raw).hexdigest())
        proof = {key: value for key, value in w.proof.items() if key != 'evidence_sha256'}
        proof.update(initial, code_sha=payload['code_commit'])
        proof['evidence_sha256'] = digest(proof)
        offered = dict(cutoff_at=payload['cutoff_at'], verified_at=proof['latest_server_evidence_at'],
                       trifecta=payload['ticket_selection']['tickets'])
        return (initial, raw, proof), offered

    def revisions(self, *records, offered, at=None, repo=None):
        from race_ai.gorical import shadow_archive

        f = self.fixture
        with (patch.object(shadow_archive, 'verify_day_records', return_value=iter(records)) as verify,
              patch.object(shadow_archive, 'prefetch_day_record_blobs') as prefetch):
            result = site_feed.calibration_revisions(repo or self.repo, f.COMMIT, f.DAY, self.witness.private,
                                                    at=at or self.at, offered={f.RACE: offered})
        expected_slots = {records[0][0]['slot_sha256']} if records else {self.witness.row['slot_sha256']}
        verify.assert_called_once()
        self.assertEqual(verify.call_args.kwargs['slots'], expected_slots)
        if prefetch.called:
            self.assertEqual(prefetch.call_args.kwargs['slots'], expected_slots)
        return result

    def test_input_updates_and_unrelated_code_keep_the_same_recipe(self):
        first, offer = self.receipt()
        race_id = self.fixture.RACE
        original = self.revisions(first, offered=offer)[race_id]
        self.assertRegex(original, r'^[0-9a-f]{64}$')

        (self.repo / 'unrelated.txt').write_text('unrelated')
        second, offer = self.receipt(code=self.commit(), training='b')
        self.assertEqual(self.revisions(second, offered=offer), {race_id: original})

        (self.repo / 'race_ai/gorical/model.py').write_text('changed forecasting code')
        new, offer = self.receipt(code=self.commit())
        self.assertNotEqual(self.revisions(new, offered=offer)[race_id], original)

    def test_current_fixed_and_adaptive_policies_have_separate_revisions(self):
        fixed, offer = self.receipt()
        expected = self.revisions(fixed, offered=offer)[self.fixture.RACE]
        adaptive, offer = self.receipt(adaptive=True)
        actual = self.revisions(adaptive, offered=offer)[self.fixture.RACE]
        self.assertNotEqual(expected, actual)
        unknown, offer = self.receipt(version='gorical-motion-v4')
        self.assertEqual(self.revisions(unknown, offered=offer), {})

    def test_shallow_reader_fetches_attested_code_without_advancing_refs(self):
        from race_ai import keirin_nationwide_cipher_history as archive

        original, offer = self.receipt()
        expected = self.revisions(original, offered=offer)
        (self.repo / 'README').write_text('unrelated')
        self.commit()
        self.git('config', 'uploadpack.allowFilter', 'true')
        self.git('config', 'uploadpack.allowReachableSHA1InWant', 'true')
        reader = Path(self.enterContext(TemporaryDirectory())) / 'reader'
        self.git('clone', '--filter=blob:none', '--depth=1', self.repo.as_uri(), str(reader))
        status, _ = archive._cmd(reader, '--no-lazy-fetch', 'ls-tree', self.code, okay=True)
        self.assertNotEqual(status, 0)
        before = archive._cmd(reader, 'show-ref')
        with patch.object(archive, '_remote', return_value=reader):
            self.assertEqual(self.revisions(original, offered=offer, repo=reader), expected)
        self.assertEqual(archive._cmd(reader, 'show-ref'), before)
        self.assertFalse((reader / '.git' / 'FETCH_HEAD').exists())

    def test_exact_public_tickets_clocks_and_unique_protected_original_required(self):
        first, offer = self.receipt()
        for mismatch in (
            dict(offer, trifecta=list(reversed(offer['trifecta']))),
            dict(offer, verified_at=(clock(offer['verified_at']) + timedelta(seconds=1)).isoformat()),
            dict(offer, cutoff_at=(clock(offer['cutoff_at']) + timedelta(seconds=1)).isoformat()),
        ):
            self.assertEqual(self.revisions(first, offered=mismatch), {})
        self.assertEqual(self.revisions(first, offered=offer, at=clock(offer['verified_at']) - timedelta(seconds=1)), {})
        self.assertEqual(self.revisions(offered=offer), {})
        self.assertEqual(self.revisions((first[0], b'invalid', first[2]), offered=offer), {})

        second, _ = self.receipt(training='b')
        self.assertEqual(self.revisions(first, second, offered=offer), {})
        self.assertEqual(len(self.revisions(first, first, offered=offer)), 1)


class SiteFeedCommandTests(TestCase):
    def test_unapproved_cli_never_reads_archives_or_calls_git(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from scripts import keirin_gorical_site_feed as command

        output = StringIO()
        with (patch.dict('os.environ', {}, clear=True), patch.object(command, '_trusted', return_value=('123', 'b' * 40)) as trusted,
              patch.object(command.official, 'fetch_partial_head') as fetch, redirect_stdout(output)):
            result = command.main(['--repo', '.'])
        self.assertEqual(result, 2)
        self.assertEqual(json.loads(output.getvalue())['reason'], 'GORICAL_SITE_APPROVAL_REQUIRED')
        trusted.assert_not_called()
        fetch.assert_not_called()

    def test_manual_recovery_reuses_authentic_preview_and_reports_only_receipt(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from scripts import keirin_gorical_site_feed as command

        output = StringIO()
        report = dict(state='GORICAL_SITE_UPDATED', added_races=1)
        settings = dict(GORICAL_SITE_PUBLIC_APPROVED='true', GITHUB_JOB='site-trifecta',
                        GITHUB_EVENT_NAME='workflow_dispatch', RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture')
        with (patch.dict('os.environ', settings, clear=True), patch.object(command, '_trusted', return_value=('123', 'b' * 40)) as trusted,
              patch.object(command.official, 'fetch_partial_head', return_value=PIN),
              patch.object(command, '_now', return_value=AT),
              patch.object(command, 'build_preview_packet', return_value=packet(row())) as preview,
              patch.object(command, 'publish', return_value=report), redirect_stdout(output)):
            result = command.main(['--repo', '.'])
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue()), report)
        trusted.assert_called_once_with(Path.cwd(), 'recover', job='site-trifecta')
        preview.assert_called_once_with(Path.cwd(), DAY, PIN, b'fixture', at=AT)

    def test_automatic_cli_requires_same_day_attested_origin_and_reads_current_archive(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from scripts import keirin_gorical_site_feed as command

        current = 'c' * 40
        settings = dict(GORICAL_SITE_PUBLIC_APPROVED='true', GITHUB_JOB='site-trifecta',
                        GITHUB_EVENT_NAME='schedule', RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture')
        output = StringIO()
        with (patch.dict('os.environ', settings, clear=True),
              patch.object(command, '_trusted', return_value=('123', 'b' * 40)),
              patch.object(command.official, 'fetch_partial_head', return_value=current),
              patch.object(command, '_now', return_value=AT),
              patch.object(command, '_read_pin', return_value=PIN) as bind,
              patch.object(command, '_notification_day', return_value=DAY) as authenticate,
              patch.object(command, 'build_preview_packet', return_value=packet(row())) as preview,
              patch.object(command, 'publish', return_value={'state': 'GORICAL_SITE_UPDATED'}),
              redirect_stdout(output)):
            result = command.main(['--repo', '.', '--archive-revision', PIN])
        self.assertEqual(result, 0)
        bind.assert_called_once_with(Path.cwd(), PIN, current)
        authenticate.assert_called_once_with(Path.cwd(), PIN, '123', 'b' * 40, required_event='schedule')
        preview.assert_called_once_with(Path.cwd(), DAY, current, b'fixture', at=AT)

    def test_scheduled_recovery_avoids_decryption_when_no_open_retained_origin_is_missing(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from scripts import keirin_gorical_site_feed as command

        report = {'state': 'GORICAL_SITE_CURRENT', 'reason': 'NO_UNPUBLISHED_OPEN_ORIGINS'}
        env = {'GORICAL_SITE_PUBLIC_APPROVED': 'true', 'GITHUB_JOB': 'site-trifecta', 'GITHUB_EVENT_NAME': 'schedule'}
        output = StringIO()
        with (patch.dict('os.environ', env, clear=True),
              patch.object(command, '_trusted', return_value=('123', 'b' * 40)) as trusted,
              patch.object(command.official, 'fetch_partial_head', return_value=PIN),
              patch.object(command, '_now', return_value=AT),
              patch.object(command, 'scheduled_recovery_scope', return_value=(set(), report)) as probe,
              patch.object(command, 'build_preview_packet') as build,
              patch.object(command, 'publish') as writer, redirect_stdout(output)):
            self.assertEqual(command.main(['--repo', '.', '--scheduled-recovery']), 0)
        trusted.assert_called_once_with(Path.cwd(), 'recover', job='site-trifecta')
        probe.assert_called_once_with(Path.cwd(), DAY, PIN, at=AT)
        build.assert_not_called()
        writer.assert_not_called()
        self.assertEqual(json.loads(output.getvalue()), report)

    def test_scheduled_recovery_with_a_candidate_uses_the_original_authenticated_writer(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from scripts import keirin_gorical_site_feed as command

        env = {'GORICAL_SITE_PUBLIC_APPROVED': 'true', 'GITHUB_JOB': 'site-trifecta',
               'GITHUB_EVENT_NAME': 'schedule', 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture'}
        projection = packet(row())
        slots = {'a'*64}
        with (patch.dict('os.environ', env, clear=True),
              patch.object(command, '_trusted', return_value=('123', 'b' * 40)) as trusted,
              patch.object(command.official, 'fetch_partial_head', return_value=PIN),
              patch.object(command, '_now', return_value=AT),
              patch.object(command, 'scheduled_recovery_scope', return_value=(slots, {})),
              patch.object(command, 'prefetch_day_record_blobs') as warm,
              patch.object(command, 'build_preview_packet', return_value=projection) as build,
              patch.object(command, 'publish', return_value={'state': 'GORICAL_SITE_UPDATED'}) as writer,
              redirect_stdout(StringIO())):
            self.assertEqual(command.main(['--repo', '.', '--scheduled-recovery']), 0)
            trusted.assert_called_once_with(Path.cwd(), 'recover', job='site-trifecta')
        warm.assert_called_once_with(Path.cwd(), PIN, DAY, slots=slots)
        build.assert_called_once_with(Path.cwd(), DAY, PIN, b'fixture', at=AT, slots=slots)
        writer.assert_called_once_with(Path.cwd(), projection)

    def test_only_the_protected_schedule_can_request_recovery_without_an_attestation(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from scripts import keirin_gorical_site_feed as command

        for event, flag in (('repository_dispatch', True), ('workflow_dispatch', True), ('schedule', False)):
            with (self.subTest(event=event, flag=flag),
                  patch.dict('os.environ', {'GITHUB_EVENT_NAME': event, 'GITHUB_JOB': 'site-trifecta',
                                             'GORICAL_SITE_PUBLIC_APPROVED': 'true'}, clear=True),
                  patch.object(command, '_trusted') as trusted,
                  patch.object(command.official, 'fetch_partial_head') as fetch, redirect_stdout(StringIO()) as output):
                args = ['--repo', '.'] + (['--scheduled-recovery'] if flag else [])
                self.assertEqual(command.main(args), 2)
                self.assertEqual(json.loads(output.getvalue())['reason'], 'GORICAL_SITE_RUNTIME_REQUIRED')
                trusted.assert_not_called()
                fetch.assert_not_called()

    def test_completed_capture_must_bind_its_same_day_source_before_recovery(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from scripts import keirin_gorical_site_feed as command

        env = {'GORICAL_SITE_PUBLIC_APPROVED': 'true', 'GITHUB_JOB': 'site-trifecta',
               'GITHUB_EVENT_NAME': 'workflow_run'}
        current = {'state': 'GORICAL_SITE_CURRENT', 'reason': 'NO_UNPUBLISHED_OPEN_ORIGINS'}
        for source in (None, {'day': DAY}):
            with (self.subTest(source=source), patch.dict('os.environ', env, clear=True),
                  patch.object(command, '_trusted', return_value=('123', 'b' * 40)),
                  patch.object(command, '_completed_source_binding', return_value=source) as binding,
                  patch.object(command.official, 'fetch_partial_head', return_value=PIN) as fetch,
                  patch.object(command, '_now', return_value=AT),
                  patch.object(command, 'scheduled_recovery_scope', return_value=(set(), current)),
                  patch.object(command, 'build_preview_packet') as build,
                  redirect_stdout(StringIO()) as output):
                status = command.main(['--repo', '.', '--recover-retained'])
                binding.assert_called_once_with(DAY, 'GORICAL_SITE_COMPLETED_SOURCE')
                if source is None:
                    self.assertEqual(status, 2)
                    self.assertEqual(json.loads(output.getvalue())['reason'], 'GORICAL_SITE_RECOVERY_SOURCE_REQUIRED')
                    fetch.assert_not_called()
                else:
                    self.assertEqual(status, 0)
                    self.assertEqual(json.loads(output.getvalue()), current)
                    fetch.assert_called_once_with(Path.cwd(), with_ancestry=True)
                build.assert_not_called()

    def test_completed_capture_can_publish_the_same_runs_new_attestation(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from scripts import keirin_gorical_site_feed as command

        env = {'GORICAL_SITE_PUBLIC_APPROVED': 'true', 'GITHUB_JOB': 'site-trifecta',
               'GITHUB_EVENT_NAME': 'workflow_run', 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture'}
        archive = 'c' * 40
        slots = {'a' * 64}
        projection = packet(row())
        for source in (None, {'day': DAY}):
            with (self.subTest(source=source), patch.dict('os.environ', env, clear=True),
                  patch.object(command, '_trusted', return_value=('123', 'b' * 40)) as trusted,
                  patch.object(command, '_completed_source_binding', return_value=source) as binding,
                  patch.object(command.official, 'fetch_partial_head', return_value=archive) as fetch,
                  patch.object(command, '_now', return_value=AT),
                  patch.object(command, '_read_pin', return_value=PIN) as pin,
                  patch.object(command, '_notification_day', return_value=DAY) as authenticate,
                  patch.object(command, 'scheduled_recovery_scope', return_value=(slots, {})) as scope,
                  patch.object(command, 'prefetch_day_record_blobs'),
                  patch.object(command, 'build_preview_packet', return_value=projection) as build,
                  patch.object(command, 'publish', return_value={'state': 'GORICAL_SITE_UPDATED'}) as publish,
                  redirect_stdout(StringIO())):
                status = command.main(['--repo', '.', '--archive-revision', PIN])
                trusted.assert_called_once_with(Path.cwd(), 'attest', job='site-trifecta')
                binding.assert_called_once_with(DAY, 'GORICAL_SITE_COMPLETED_SOURCE')
                if source is None:
                    self.assertEqual(status, 2)
                    fetch.assert_not_called()
                    publish.assert_not_called()
                else:
                    self.assertEqual(status, 0)
                    pin.assert_called_once_with(Path.cwd(), PIN, archive)
                    authenticate.assert_called_once_with(Path.cwd(), PIN, '123', 'b' * 40,
                                                        required_event='workflow_run')
                    scope.assert_called_once_with(Path.cwd(), DAY, archive, at=AT)
                    build.assert_called_once_with(Path.cwd(), DAY, archive, b'fixture', at=AT, slots=slots)
                    publish.assert_called_once_with(Path.cwd(), projection)

    def test_manual_preview_without_release_approval_reports_counts_without_using_the_writer(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from scripts import keirin_gorical_site_feed as command

        output = StringIO()
        settings = dict(GITHUB_JOB='site-trifecta', GITHUB_EVENT_NAME='workflow_dispatch',
                        RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture')
        source = row(tickets=['3-2-1'])
        audit = dict(checked=1, consistent=1, held=0)

        def preview_packet(*args, forecast_coverage, **kwargs):
            forecast_coverage['finish_probability_consistency'] = audit
            return packet(source)

        with (patch.dict('os.environ', settings, clear=True),
              patch.object(command, '_trusted', return_value=('123', 'b' * 40)),
              patch.object(command.official, 'fetch_partial_head', return_value=PIN),
              patch.object(command, '_now', return_value=AT),
              patch.object(command, 'build_preview_packet', side_effect=preview_packet),
              patch.object(command, 'publish') as writer,
              patch.object(PublicForecastGit, '__init__', side_effect=AssertionError('public store opened')),
              redirect_stdout(output)):
            result = command.main(['--repo', '.', '--preview'])
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue()), {
            'state': 'GORICAL_SITE_VALIDATED_PRIVATE', 'day_jst': DAY, 'eligible_races': 1,
            'archive_commit': PIN, 'code_sha': 'b' * 40, 'published': False,
            'finish_probability_consistency': audit,
        })
        self.assertNotIn('3-2-1', output.getvalue())
        writer.assert_not_called()
