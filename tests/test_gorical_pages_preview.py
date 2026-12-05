from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from race_ai.gorical import publication
from race_ai.keirin_note_view import canonical
from research.chatgpt_dt_r1.policy import clock, digest
from scripts import keirin_gorical_pages_preview as pages, keirin_publish_live_odds as odds_publisher
from scripts import keirin_publish_racecard_forecasts as racecard_publisher

ROOT = Path(__file__).resolve().parents[1]
DAY = '2026-12-02'
RACE = '202612022801'
CUTOFF = DAY + 'T10:30:00+09:00'
OBSERVED = DAY + 'T10:20:00+09:00'


def packet():
    return dict(schema='RACE_AI_KEIRIN_PUBLIC_GORICAL_V1', day=DAY,
                observed_at=clock(OBSERVED).isoformat(), archive_commit='a' * 40, official_originals=3, holds={},
                races=[dict(race_id=RACE, cutoff_at=clock(CUTOFF).isoformat(),
                            verified_at=clock(DAY + 'T10:00:00+09:00').isoformat(),
                            model_version='gorical-motion-v3', starter_cars=[1, 2, 3],
                            trifecta=['1-2-3', '1-3-2', '2-1-3', '2-3-1'], exacta=['1-2', '1-3'],
                            result_status='PENDING', result_top3=None)])


def odds():
    return dict(schema='KEIRIN_PUBLIC_LIVE_ODDS_V1', day=DAY, published_at=OBSERVED,
                races=[dict(race_id=RACE, cutoff_at=CUTOFF, starter_cars=[1, 2, 3],
                            markets={'3t': dict(source_url='https://keirin.kdreams.jp/tachikawa/racedetail/'
                                                '2820261202010001/', source_at=DAY + 'T10:17:00+09:00',
                                                observed_at=DAY + 'T10:18:00+09:00', state='open',
                                                quotes={'1-2-3': 21.5, '3-2-1': 76.1},
                                                checked_tickets=['1-2-3', '3-2-1'])})])


def odds_projections():
    registered_at = DAY + 'T09:50:00+09:00'
    market_cutoff = DAY + 'T10:28:00+09:00'
    models = {arm: dict(trifecta=[[1, 2, 3]], exacta=[[1, 2]]) for arm in racecard_publisher.ARMS}
    riders = [dict(number=i, registration=f'{i:06d}', name=f'Starter {i}') for i in range(1, 4)]
    projections = {
        'forecasts': dict(schema='RACE_AI_KEIRIN_PUBLIC_FORECASTS_V1', day=DAY, published_at=OBSERVED,
                          races=[dict(race_id=RACE, cutoff_at=CUTOFF, status='saved',
                                      saved_at=DAY + 'T10:00:00+09:00', a=[[1, 2, 3]], b=[[1, 3, 2]])]),
        'starters': dict(schema='RACE_AI_KEIRIN_PUBLIC_STARTERS_V1', day=DAY, published_at=OBSERVED,
                         races=[dict(race_id=RACE, source_at=registered_at, riders=riders)]),
        'racecard-forecasts': dict(schema=racecard_publisher.SCHEMA, day=DAY, published_at=OBSERVED,
                                   model_sha256=racecard_publisher.MODELS,
                                   races=[dict(race_id=RACE, cutoff_at=market_cutoff, observed_at=registered_at,
                                               generated_at=registered_at, starter_cars=[1, 2, 3], models=models)]),
    }
    witness = (clock(registered_at), digest([(r['number'], r['registration']) for r in riders]))
    return projections, witness, market_cutoff


class GoricalPagesPreviewTests(unittest.TestCase):
    def test_result_preview_uses_the_latest_odds_available_at_its_retained_score_clock(self):
        head, previous = 'f' * 40, 'e' * 40
        at = clock(OBSERVED)
        later = dict(odds(), published_at=(at + timedelta(minutes=2)).isoformat())
        store = Mock()
        store.head.return_value = head
        store.read_previous.side_effect = [json.dumps(later).encode(), json.dumps(odds()).encode()]
        store.run.return_value = f'{previous} {"c" * 40}\n'.encode()

        with (TemporaryDirectory() as temp, patch.dict(os.environ, {'RUNNER_TEMP': temp}),
              patch('race_ai.keirin_public_forecasts.PublicForecastGit', return_value=store),
              patch.object(publication, 'build_preview_packet', return_value=packet())):
            result = pages._render_report(ROOT, DAY, 'a' * 40, b'fixture', at, 'b' * 40)

        self.assertEqual(result['rendered_quotes'], 1)
        self.assertEqual(result['odds_commit'], previous)
        store.fetch.assert_called_once_with(head)
        self.assertEqual([call.args for call in store.read_previous.call_args_list],
                         [(rev, f'live-odds/{DAY}.json') for rev in (head, previous)])
        history = store.run.call_args.args[0]
        self.assertIn('--first-parent', history)
        self.assertIn(head, history)
        self.assertEqual(history[-1], f'live-odds/{DAY}.json')

    def test_current_preview_reads_latest_odds_before_capturing_its_clock(self):
        head = 'f' * 40
        at = clock(OBSERVED) + timedelta(minutes=2)
        book = dict(odds(), published_at=at.isoformat())
        current_packet = dict(packet(), observed_at=at.isoformat())
        store = Mock()
        store.head.return_value = head

        def read_odds(pin, path):
            runner_clock.now.assert_not_called()
            return json.dumps(book).encode()

        store.read_previous.side_effect = read_odds
        with (TemporaryDirectory() as temp, patch.dict(os.environ, {'RUNNER_TEMP': temp}),
              patch('race_ai.keirin_public_forecasts.PublicForecastGit', return_value=store),
              patch.object(pages, 'datetime') as runner_clock,
              patch.object(publication, 'build_preview_packet', return_value=current_packet) as build):
            runner_clock.now.return_value = at
            result = pages._render_report(ROOT, DAY, 'a' * 40, b'fixture', None, 'b' * 40)

        self.assertEqual(result['rendered_quotes'], 1)
        self.assertEqual(result['odds_commit'], head)
        store.run.assert_not_called()
        build.assert_called_once_with(ROOT, DAY, 'a' * 40, b'fixture', at=at, starter_witnesses={},
                                      forecast_coverage={})

    def test_odds_history_with_only_future_snapshots_holds_quotes(self):
        head, previous = 'f' * 40, 'e' * 40
        at = clock(OBSERVED)
        later = dict(odds(), published_at=(at + timedelta(minutes=2)).isoformat())
        store = Mock()
        store.head.return_value = head
        store.run.return_value = (previous + '\n').encode()
        store.read_previous.return_value = json.dumps(later).encode()
        with patch('race_ai.keirin_public_forecasts.PublicForecastGit', return_value=store):
            self.assertEqual(pages._odds_snapshot(ROOT, DAY, at=at), (None, None))
        self.assertEqual(store.read_previous.call_count, 2)

    def test_display_dry_run_is_opt_in_for_exact_protected_manual_pin_and_day(self):
        pin, code = 'a' * 40, 'c' * 40
        env = dict(pages.RUNTIME, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_WORKSPACE=str(ROOT),
                   GITHUB_SHA=code, RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture-only')
        args = ['--display-dry-run', '--day', DAY, '--index-commit', pin]
        with (patch.dict(os.environ, env, clear=True), redirect_stdout(StringIO()) as out,
              patch('race_ai.keirin_nationwide_cipher_history._cmd', return_value=(0, code)),
              patch('race_ai.keirin_official_nationwide_records.fetch_partial_head', return_value=pin),
              patch.object(pages, '_read_pin', return_value=pin) as check_pin,
              patch.object(pages, '_render_report', return_value={'published': False}) as render):
            self.assertEqual(pages.main(args), 0)
            self.assertEqual(json.loads(out.getvalue()), {'published': False})
            check_pin.assert_called_once_with(ROOT, pin, pin)
            render.assert_called_once_with(ROOT, DAY, pin, b'fixture-only', None, code, display_dry_run=True)
        for overrides, invalid in (({'GITHUB_EVENT_NAME': 'workflow_run'}, args),
                                   ({}, ['--display-dry-run', '--day', DAY]),
                                   ({}, args + ['--upstream-run', '12345'])):
            with (patch.dict(os.environ, dict(env, **overrides), clear=True), redirect_stdout(StringIO()),
                  patch('race_ai.keirin_official_nationwide_records.fetch_partial_head') as fetch):
                self.assertEqual(pages.main(invalid), 2)
                fetch.assert_not_called()
                self.assertEqual(os.environ['RACE_AI_KEIRIN_PRIVATE_RSA_PEM'], 'fixture-only')

    def test_owner_bundle_requires_an_attested_p1_or_an_explicit_manual_pin(self):
        pin, code = 'a' * 40, 'c' * 40
        args = ['--owner-display-bundle', '--day', DAY, '--index-commit', pin]
        env = dict(pages.RUNTIME, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_WORKSPACE=str(ROOT),
                   GITHUB_SHA=code, RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture-only')
        with (patch.dict(os.environ, env, clear=True), redirect_stdout(StringIO()),
              patch('race_ai.keirin_nationwide_cipher_history._cmd', return_value=(0, code)),
              patch('race_ai.keirin_official_nationwide_records.fetch_partial_head', return_value=pin),
              patch.object(pages, '_read_pin', return_value=pin),
              patch.object(pages, '_render_report', return_value={'published': False}) as render):
            self.assertEqual(pages.main(args), 0)
            render.assert_called_once_with(ROOT, DAY, pin, b'fixture-only', None, code, owner_display_bundle=True)

        for flags, runtime in ((['--owner-display-bundle'], env),
                               (args, dict(env, GITHUB_EVENT_NAME='workflow_run')),
                               (args + ['--score-refresh'], dict(pages.SCORE_RUNTIME, GITHUB_EVENT_NAME='workflow_run'))):
            with (patch.dict(os.environ, runtime, clear=True), redirect_stdout(StringIO()),
                  patch('race_ai.keirin_official_nationwide_records.fetch_partial_head') as fetch):
                self.assertEqual(pages.main(flags), 2)
                fetch.assert_not_called()

    def test_owner_transport_seals_exact_normal_stage_only_and_is_optional(self):
        from race_ai.gorical import owner_display

        observed, pinned = clock(OBSERVED), packet()['archive_commit']

        def seal(stage, report, public, private):
            self.assertEqual(report['packet_sha256'], digest(packet()))
            self.assertEqual(report['archive_commit'], pinned)
            self.assertEqual(sha256((stage / 'gorical/index.html').read_bytes()).hexdigest(),
                             report['html_sha256'])
            self.assertEqual(private, b'fixture')
            self.assertIn(b'BEGIN PUBLIC KEY', public)
            return b'fixture-cipher', dict(schema=owner_display.SCHEMA, private_readback=True)

        with (TemporaryDirectory() as tmp, patch.dict(os.environ, {'RUNNER_TEMP': tmp}),
              patch.object(publication, 'build_preview_packet', side_effect=lambda *a, **kw: packet()),
              patch.object(pages, '_odds_snapshot', return_value=(None, None)),
              patch.object(owner_display, 'seal_preview', side_effect=seal) as sealer):
            baseline = pages._render_report(ROOT, DAY, pinned, b'fixture', observed, 'c' * 40)
            sealer.assert_not_called()
            actual = pages._render_report(ROOT, DAY, pinned, b'fixture', observed, 'c' * 40,
                                          owner_display_bundle=True)
            self.assertEqual(actual.pop('owner_display')['schema'], owner_display.SCHEMA)
            self.assertEqual(actual, baseline)
            self.assertEqual([path.name for path in Path(tmp).iterdir()], [owner_display.FILENAME])
            self.assertEqual((Path(tmp) / owner_display.FILENAME).read_bytes(), b'fixture-cipher')
            held = pages._render_report(ROOT, DAY, pinned, b'fixture', observed, 'c' * 40,
                                        owner_display_bundle=True)
            self.assertEqual(held.pop('owner_display_hold')['state'], 'GORICAL_OWNER_DISPLAY_TRANSPORT_HELD')
            self.assertEqual(held, baseline)
            sealer.side_effect = ValueError('sensitive details do not belong in output')
            held = pages._render_report(ROOT, DAY, pinned, b'fixture', observed, 'c' * 40,
                                        owner_display_bundle=True)
            self.assertEqual(held.pop('owner_display_hold')['state'], 'GORICAL_OWNER_DISPLAY_SEAL_HELD')
            self.assertEqual(held, baseline)

    def test_referenced_preview_failure_reports_fixed_codes_and_masks_source_details(self):
        pin, code = 'a' * 40, 'c' * 40
        env = dict(pages.RUNTIME, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_WORKSPACE=str(ROOT),
                   GITHUB_SHA=code, RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture')
        args = ['--display-dry-run', '--day', DAY, '--index-commit', pin, '--display-reference-run', '12345']
        for message, expected in (('GORICAL_PAGES_DISPLAY_REFERENCE_PACKET', 'GORICAL_PAGES_DISPLAY_REFERENCE_PACKET'),
                                  ('GORICAL_PAGES_DISPLAY_REFERENCE_PACKET private details', None)):
            with (self.subTest(expected=expected), patch.dict(os.environ, env, clear=True),
                  redirect_stdout(StringIO()) as out,
                  patch('race_ai.keirin_nationwide_cipher_history._cmd', return_value=(0, code)),
                  patch('race_ai.keirin_official_nationwide_records.fetch_partial_head', return_value=pin),
                  patch.object(pages, '_read_pin', return_value=pin),
                  patch.object(pages, '_load_display_reference', side_effect=ValueError(message))):
                self.assertEqual(pages.main(args), 2)
                report = json.loads(out.getvalue())
                self.assertEqual(report['state'], 'GORICAL_PAGES_PREVIEW_HELD')
                self.assertEqual(report.get('reason'), expected)
                self.assertNotIn('private details', out.getvalue())

    def test_dry_run_stage_binds_the_same_packet_stages_only_private_and_holds_late_first_rows(self):
        fresh = packet()
        historical = deepcopy(fresh)
        historical['observed_at'] = (clock(CUTOFF) + timedelta(minutes=1)).isoformat()
        historical['races'][0].update(result_status='VERIFIED', result_top3=[1, 2, 3])
        for source, eligible, historical_results in ((fresh, 1, 0), (historical, 0, 1)):
            with (self.subTest(eligible=eligible), TemporaryDirectory() as runner,
                  patch.dict(os.environ, {'RUNNER_TEMP': runner}),
                  patch.object(pages, '_odds_snapshot', return_value=(None, None)),
                  patch.object(pages, 'datetime') as runtime_clock,
                  patch('race_ai.gorical.publication.build_preview_packet', return_value=source) as project):
                at = clock(source['observed_at'])
                publication_at = at + timedelta(seconds=5)
                runtime_clock.now.return_value = publication_at
                result = pages._render_report(ROOT, DAY, 'a' * 40, b'fixture-only', at, 'c' * 40, display_dry_run=True)
                project.assert_called_once_with(ROOT, DAY, 'a' * 40, b'fixture-only', at=at, forecast_coverage={})
                receipt = result['display_dry_run']
                self.assertEqual(receipt['snapshot_path'], f'gorical-display/{DAY}.json')
                self.assertEqual(receipt['preview_packet_sha256'], result['packet_sha256'])
                self.assertEqual(receipt['preview_packet_sha256'], digest(source))
                self.assertEqual(receipt['eligible_races'], eligible)
                self.assertEqual(receipt['verified_historical_results_held'], historical_results)
                self.assertEqual(result['rendered_results'], historical_results)
                self.assertEqual(receipt['proposed_publication_at'], publication_at.isoformat())
                self.assertTrue(receipt['exact_readback'])
                self.assertTrue(receipt['exact_retry'])
                self.assertFalse(receipt['published'])
                self.assertEqual(receipt['evidence_sha256'], digest({k: v for k, v in receipt.items() if k != 'evidence_sha256'}))
                view = result['display_view']
                self.assertEqual(set(view), {'snapshot_sha256', 'html_sha256', 'rendered_races', 'rendered_results'})
                self.assertEqual(view['snapshot_sha256'], receipt['snapshot_sha256'])
                self.assertEqual((view['rendered_races'], view['rendered_results']), (eligible, 0))
                self.assertNotIn(RACE, str(receipt))
                self.assertNotIn('1-2-3', str(receipt))
                self.assertEqual(list(Path(runner).iterdir()), [])

    def test_first_release_rehearsal_uses_exact_display_rows_and_registered_odds(self):
        source = packet()
        source['races'][0].update(
            trifecta=['1-2-3'], ticket_selection=dict(policy='gorical-variable-v1',
                confidence=dict(status='UNCALIBRATED', main_probability=.4, selected_probability=.4,
                                selected_mc_standard_error=.015, trials=1000)))
        base = 'b' * 40
        rendered_pages = []

        def inspect(repo, candidate, supplied_base):
            self.assertEqual((repo, supplied_base), (ROOT, base))
            html = (candidate / 'gorical/index.html').read_text()
            self.assertIn('先行版', html)
            rendered_pages.append(html)
            return dict(schema='GORICAL_PAGES_RELEASE_REHEARSAL_V1', pages_base=supplied_base, published=False)

        for book, quotes in ((odds(), 1), (None, 0)):
            with (self.subTest(quotes=quotes), TemporaryDirectory() as runner,
                  patch('race_ai.gorical.pages_release.rehearse_first_release', side_effect=inspect)):
                receipt, view = pages._stage_display_dry_run(
                    ROOT, Path(runner), source, digest(source), publication_at=clock(OBSERVED),
                    publication_base=base, book=book)
                release = view['release_rehearsal']
                self.assertEqual(release['snapshot_sha256'], receipt['snapshot_sha256'])
                self.assertEqual((release['rendered_races'], release['rendered_quotes']), (1, quotes))
                self.assertEqual('21.5倍' in rendered_pages[-1], bool(quotes))
                self.assertFalse(release['published'])
                self.assertEqual(list(Path(runner).iterdir()), [])

    def test_first_release_rehearsal_cannot_reuse_a_private_display_reference(self):
        env = dict(pages.RUNTIME, GITHUB_EVENT_NAME='workflow_dispatch')
        with patch.dict(os.environ, env, clear=True), redirect_stdout(StringIO()) as output:
            exit_code = pages.main(['--day', DAY, '--index-commit', 'a' * 40, '--display-dry-run',
                                    '--display-reference-run', '123', '--publication-base', 'b' * 40])
        self.assertEqual(exit_code, 2)
        self.assertEqual(json.loads(output.getvalue())['reason'], 'GORICAL_PAGES_RELEASE_PINNED_DRY_RUN_REQUIRED')

    def test_release_owner_bundle_contains_the_rehearsed_html_and_stylesheet(self):
        from race_ai.gorical import owner_display

        source = packet()
        source['races'][0].update(
            trifecta=['1-2-3'], ticket_selection=dict(policy='gorical-variable-v1',
                confidence=dict(status='UNCALIBRATED', main_probability=.4, selected_probability=.4,
                                selected_mc_standard_error=.015, trials=1000)))
        release_paths = ('gorical/index.html', 'gorical/gorical.css')

        def file_hashes(stage, paths):
            return {path: sha256((stage / path).read_bytes()).hexdigest() for path in paths}

        def rehearse(_repo, stage, base):
            return dict(pages_base=base, file_sha256=file_hashes(stage, release_paths))

        def seal(stage, report, _public, _private):
            html = (stage / 'gorical/index.html').read_text()
            self.assertIn('先行版', html)
            self.assertIn('表示版の生成時刻', html)
            self.assertNotIn('初回表示時刻', html)
            self.assertEqual(sha256(html.encode()).hexdigest(), report['html_sha256'])
            manifest = digest(file_hashes(stage, (*release_paths, 'style.css')))
            return b'fixture-cipher', dict(private_readback=True, file_manifest_sha256=manifest)

        cutoff = clock(OBSERVED)
        with (TemporaryDirectory() as runner, patch.dict(os.environ, {'RUNNER_TEMP': runner}),
              patch.object(pages, 'datetime') as runtime_clock,
              patch.object(publication, 'build_preview_packet', return_value=source),
              patch.object(pages, '_odds_snapshot', return_value=(None, None)),
              patch('race_ai.gorical.pages_release.rehearse_first_release', side_effect=rehearse),
              patch.object(owner_display, 'seal_preview', side_effect=seal) as sealer):
            runtime_clock.now.return_value = cutoff
            result = pages._render_report(ROOT, DAY, source['archive_commit'], b'fixture', cutoff, 'c' * 40,
                                          publication_base='b' * 40, display_dry_run=True, owner_display_bundle=True)
            sealer.assert_called_once()
            self.assertTrue(result['owner_display']['private_readback'])
            self.assertEqual(result['release_rehearsal']['owner_file_manifest_sha256'],
                             result['owner_display']['file_manifest_sha256'])
            self.assertEqual([path.name for path in Path(runner).iterdir()], [owner_display.FILENAME])
            (Path(runner) / owner_display.FILENAME).unlink()
            sealer.side_effect = None
            sealer.return_value = b'wrong-cipher', dict(file_manifest_sha256='f' * 64)
            with self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_RELEASE_OWNER_MANIFEST'):
                pages._render_report(ROOT, DAY, source['archive_commit'], b'fixture', cutoff, 'c' * 40,
                                     publication_base='b' * 40, display_dry_run=True, owner_display_bundle=True)
            self.assertEqual(list(Path(runner).iterdir()), [])

    def test_private_display_reads_original_receipt_then_retains_the_first_display_with_official_result(self):
        before = packet()
        first = clock(OBSERVED) + timedelta(seconds=5)
        original = publication.project_display_snapshot(before, publication_at=first)
        original_sha = sha256(canonical(original) + b'\n').hexdigest()
        reference = dict(archive_commit=before['archive_commit'], observed_at=before['observed_at'],
                         proposed_publication_at=first.isoformat(), snapshot_sha256=original_sha,
                         preview_packet_sha256=digest(before), eligible_races=1)
        after = deepcopy(before)
        later = clock(CUTOFF) + timedelta(minutes=2)
        after.update(observed_at=later.isoformat(), archive_commit='b' * 40)
        after['races'][0].update(result_status='VERIFIED', result_top3=[2, 1, 3])
        with (TemporaryDirectory() as scratch,
              patch('race_ai.gorical.publication.build_preview_packet', return_value=before) as project,
              patch.object(pages, '_read_pin', return_value=before['archive_commit']) as check_pin,
              patch.object(pages, '_is_ancestor', return_value=True)):
            snapshot = pages._restore_display_reference(ROOT, DAY, after['archive_commit'], b'fixture', reference)
            self.assertEqual(snapshot, original)
            project.assert_called_once_with(ROOT, DAY, before['archive_commit'], b'fixture', at=clock(OBSERVED))
            check_pin.assert_called_once_with(ROOT, before['archive_commit'], after['archive_commit'])
            receipt, view = pages._stage_display_dry_run(ROOT, Path(scratch), after, digest(after),
                                                         publication_at=later, previous=snapshot)
            self.assertEqual((receipt['eligible_races'], receipt['late_first_display_races']), (1, 0))
            self.assertEqual((view['rendered_races'], view['rendered_results']), (1, 1))
            self.assertTrue(receipt['exact_retry'])
            self.assertEqual(list(Path(scratch).iterdir()), [])
            reference['snapshot_sha256'] = 'e' * 64
            with self.assertRaisesRegex(ValueError, 'DISPLAY_REFERENCE_SNAPSHOT'):
                pages._restore_display_reference(ROOT, DAY, after['archive_commit'], b'fixture', reference)

    def test_display_dry_run_rejects_tampered_snapshot_or_receipt_readback(self):
        source = packet()
        observed = clock(source['observed_at'])
        raw_read = Path.read_bytes
        for file in (f'{DAY}.json', 'display-receipt.json'):
            def altered(path):
                raw = raw_read(path)
                return raw + b' ' if path.name == file else raw

            with self.subTest(file=file), TemporaryDirectory() as runner, patch.object(Path, 'read_bytes', altered):
                with self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_DISPLAY_.*READBACK'):
                    pages._stage_display_dry_run(ROOT, Path(runner), source, digest(source), publication_at=observed)
                self.assertEqual(list(Path(runner).iterdir()), [])

    def test_display_view_renders_corrected_result_and_upcoming_race_from_checked_snapshot(self):
        from bs4 import BeautifulSoup

        source = packet()
        at = clock(OBSERVED)
        original = publication.project_display_snapshot(source, publication_at=at)
        revised = deepcopy(source)
        closed = clock(CUTOFF) + timedelta(minutes=1)
        revised.update(observed_at=closed.isoformat(), archive_commit='b' * 40)
        row = revised['races'][0]
        row.update(result_status='VERIFIED', result_top3=[2, 1, 3])
        revised['races'].append(dict(row, race_id='202612022802', result_status='PENDING', result_top3=None,
                                    cutoff_at=(closed + timedelta(minutes=20)).isoformat()))
        snapshot = publication.project_display_snapshot(revised, publication_at=closed, previous=original,
                                                         is_archive_ancestor=lambda *_: True)
        snapshot_sha = sha256(canonical(snapshot) + b'\n').hexdigest()
        with TemporaryDirectory() as folder:
            out = Path(folder)
            view = pages._stage_display_view(ROOT, out, snapshot, snapshot_sha)
            raw = (out / 'gorical/index.html').read_bytes()
            html = BeautifulSoup(raw, 'html.parser')
            self.assertEqual(view, dict(snapshot_sha256=snapshot_sha, html_sha256=sha256(raw).hexdigest(),
                                        rendered_races=2, rendered_results=1))
            self.assertEqual(html.select_one('.gp-result[data-result-state="VERIFIED"] strong').text, '2–1–3')
            self.assertEqual([tag.text for tag in html.select('.gp-race-head span')], ['締切済み', '締切前'])
            self.assertEqual(html.select_one(f'time[datetime="{at.isoformat()}"]')['datetime'], at.isoformat())
            self.assertFalse(html.select('.gp-price, .gp-odds-missing'))
            self.assertEqual((out / 'style.css').read_bytes(), (ROOT / 'web/style.css').read_bytes())
            self.assertEqual((out / 'gorical/gorical.css').read_bytes(), (ROOT / 'web/gorical-preview.css').read_bytes())
        with TemporaryDirectory() as folder, self.assertRaisesRegex(ValueError, 'DISPLAY_VIEW_SNAPSHOT'):
            pages._stage_display_view(ROOT, Path(folder), snapshot, 'e' * 64)

    def test_automatic_display_hold_retains_normal_preview_while_manual_fails_closed(self):
        source = packet()
        with (TemporaryDirectory() as runner, patch.dict(os.environ, {'RUNNER_TEMP': runner}),
              patch.object(pages, '_odds_snapshot', return_value=(None, None)),
              patch('race_ai.gorical.publication.build_preview_packet', return_value=source),
              patch.object(pages, '_stage_display_dry_run', side_effect=ValueError('fixture detail'))):
            args = (ROOT, DAY, 'a' * 40, b'fixture-only', clock(OBSERVED), 'c' * 40)
            with self.assertRaisesRegex(ValueError, 'fixture detail'):
                pages._render_report(*args, display_dry_run=True)
            report = pages._render_report(*args, display_dry_run=True, allow_display_hold=True)
            self.assertEqual(report['display_hold'],
                             {'state': 'GORICAL_DISPLAY_VIEW_HELD', 'error_type': 'ValueError'})
            self.assertEqual(report['rendered_races'], 1)
            self.assertNotIn('display_dry_run', report)
            self.assertNotIn('display_view', report)
            self.assertNotIn('fixture detail', json.dumps(report))
            self.assertEqual(list(Path(runner).iterdir()), [])

    def test_empty_display_has_no_cards_and_tampered_stage_fails_readback(self):
        source = dict(packet(), races=[])
        snapshot = publication.project_display_snapshot(source, publication_at=clock(OBSERVED))
        snapshot_sha = sha256(canonical(snapshot) + b'\n').hexdigest()
        with TemporaryDirectory() as folder:
            path = Path(folder)
            outcome = pages._stage_display_view(ROOT, path, snapshot, snapshot_sha)
            html = (path / 'gorical/index.html').read_text()
            self.assertEqual((outcome['rendered_races'], outcome['rendered_results']), (0, 0))
            self.assertIn('確認済みの予想はありません。', html)
            self.assertNotIn('data-race-id=', html)
        read = Path.read_bytes

        def tampered(path):
            raw = read(path)
            return raw + b' ' if path.parent.name == 'gorical' and path.name == 'index.html' else raw

        with TemporaryDirectory() as folder, patch.object(Path, 'read_bytes', tampered):
            with self.assertRaisesRegex(ValueError, 'DISPLAY_VIEW_READBACK'):
                pages._stage_display_view(ROOT, Path(folder), snapshot, snapshot_sha)

    def test_browser_check_only_extends_an_explicit_protected_manual_preview(self):
        pin, code = 'a' * 40, 'c' * 40
        env = dict(pages.RUNTIME, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_WORKSPACE=str(ROOT),
                   GITHUB_SHA=code, RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture-only')
        args = ['--day', DAY, '--index-commit', pin, '--browser-check']
        with (patch.dict(os.environ, env, clear=True), redirect_stdout(StringIO()) as out,
              patch.object(pages, 'which', return_value='/fixture/bin/chrome'),
              patch('race_ai.keirin_nationwide_cipher_history._cmd', return_value=(0, code)),
              patch('race_ai.keirin_official_nationwide_records.fetch_partial_head', return_value=pin),
              patch.object(pages, '_read_pin', return_value=pin),
              patch.object(pages, '_render_report', return_value={'published': False}) as render):
            self.assertEqual(pages.main(args), 0)
            self.assertEqual(json.loads(out.getvalue()), {'published': False})
            render.assert_called_once_with(ROOT, DAY, pin, b'fixture-only', None, code,
                                           browser_executable='/fixture/bin/chrome')
        with (patch.dict(os.environ, dict(env, GITHUB_EVENT_NAME='workflow_run'), clear=True),
              redirect_stdout(StringIO()) as out):
            self.assertEqual(pages.main(['--browser-check']), 2)
            self.assertEqual(json.loads(out.getvalue())['state'], 'GORICAL_PAGES_PREVIEW_HELD')
            self.assertEqual(os.environ['RACE_AI_KEIRIN_PRIVATE_RSA_PEM'], 'fixture-only')

    def test_browser_check_consumes_the_private_staged_preview_before_cleanup(self):
        browser = dict(schema='GORICAL_PAGES_BROWSER_VERIFICATION_V1')
        at = clock(OBSERVED)
        with (TemporaryDirectory() as runner, patch.dict(os.environ, {'RUNNER_TEMP': runner}),
              patch.object(pages, '_odds_snapshot', return_value=('b' * 40, odds())),
              patch('race_ai.gorical.publication.build_preview_packet', return_value=packet()),
              patch('race_ai.gorical.pages_browser.verify_preview_in_browser') as inspect):
            def check_stage(folder, expected, executable):
                self.assertEqual(folder.parent, Path(runner).resolve())
                self.assertTrue((folder / 'gorical' / 'index.html').is_file())
                self.assertEqual(expected['rendered_races'], 1)
                self.assertEqual(executable, '/fixture/bin/chrome')
                return browser

            inspect.side_effect = check_stage
            result = pages._render_report(ROOT, DAY, 'a' * 40, b'fixture-only', at, 'c' * 40,
                                          browser_executable='/fixture/bin/chrome')
            self.assertEqual(result['browser_verification'], browser)
            self.assertFalse(result['published'])
            self.assertFalse(inspect.call_args.args[0].exists())

    def test_same_run_p1_preview_reads_the_exact_attested_pin_after_bot_validation(self):
        pin, current, code = 'a' * 40, 'b' * 40, 'c' * 40
        with TemporaryDirectory() as folder:
            event = Path(folder) / 'event.json'
            event.write_text(json.dumps(dict(action='keirin-official-sp-source-ready', sender={
                'id': 41898282, 'login': 'github-actions[bot]', 'type': 'Bot'})))
            env = dict(pages.P1_RUNTIME, GITHUB_EVENT_NAME='repository_dispatch', GITHUB_ACTOR='github-actions[bot]',
                       GITHUB_ACTOR_ID='41898282', GITHUB_EVENT_PATH=str(event), GITHUB_WORKSPACE=str(ROOT),
                       GITHUB_RUN_ID='12345', GITHUB_SHA=code, RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture-only')
            with (patch.dict(os.environ, env, clear=True), redirect_stdout(StringIO()) as out,
                  patch('race_ai.keirin_nationwide_cipher_history._cmd', return_value=(0, code)),
                  patch('race_ai.keirin_official_nationwide_records.fetch_partial_head', return_value=current),
                  patch.object(pages, '_read_pin', return_value=pin) as check_pin,
                  patch.object(pages, '_notification_day', return_value=DAY) as notice,
                  patch.object(pages, '_render_report', return_value={'published': False}) as render):
                self.assertEqual(pages.main(['--p1-refresh', '--display-dry-run', '--index-commit', pin]), 0)
                self.assertEqual(json.loads(out.getvalue()), {'published': False})
                check_pin.assert_called_once_with(ROOT, pin, current)
                notice.assert_called_once_with(ROOT, pin, '12345', code, required_event='repository_dispatch')
                render.assert_called_once_with(ROOT, DAY, pin, b'fixture-only', None, code,
                                               display_dry_run=True, allow_display_hold=True)
            for extra, changes in (([], {}), (['--index-commit', pin, '--day', DAY], {}),
                                   (['--index-commit', pin], {'GITHUB_ACTOR_ID': '1'}),
                                   (['--index-commit', pin], {'GITHUB_EVENT_NAME': 'workflow_dispatch'})):
                with (self.subTest(extra=extra, changes=changes),
                      patch.dict(os.environ, dict(env, **changes), clear=True), redirect_stdout(StringIO())):
                    self.assertEqual(pages.main(['--p1-refresh', '--display-dry-run', *extra]), 2)
                    self.assertEqual(os.environ['RACE_AI_KEIRIN_PRIVATE_RSA_PEM'], 'fixture-only')

    def test_p1_notification_requires_the_same_kind_of_native_run(self):
        from race_ai.gorical.origin import retain_server_evidence
        from tests.test_gorical_origin import HEAD, RUN_ID, WRITER, packets

        producer, readback = packets()
        manifest = dict(run_id=str(RUN_ID), code_commit=HEAD, day_jst=DAY)
        for packet in (producer, readback):
            packet['run']['event'] = 'workflow_dispatch'
        witness = retain_server_evidence({'producer': producer, 'readback': readback})
        blobs = [json.dumps(value).encode() for value in (manifest, witness)]
        for event in ('repository_dispatch', 'schedule'):
            with (self.subTest(event=event),
                  patch('race_ai.keirin_nationwide_cipher_history.read_blob_bytes', side_effect=blobs),
                  self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_UPSTREAM_RUN_MISMATCH')):
                pages._notification_day(ROOT, WRITER, str(RUN_ID), HEAD, required_event=event)
        for packet in (producer, readback):
            packet['run']['event'] = 'schedule'
        witness = retain_server_evidence({'producer': producer, 'readback': readback})
        blobs = [json.dumps(value).encode() for value in (manifest, witness)]
        with patch('race_ai.keirin_nationwide_cipher_history.read_blob_bytes', side_effect=blobs):
            self.assertEqual(pages._notification_day(ROOT, WRITER, str(RUN_ID), HEAD, required_event='schedule'), DAY)

    def test_retry_notification_uses_the_admitted_original_without_a_new_freeze_manifest(self):
        from race_ai.gorical.origin import retain_server_evidence
        from tests.test_gorical_origin import HEAD, ROW, RUN_ID, WRITER, retry_packets

        producer, readback = retry_packets()
        retry_run, retry_code = str(RUN_ID + 1), 'e' * 40
        manifest = dict(run_id=str(RUN_ID), code_commit=HEAD, day_jst=DAY)
        witness = retain_server_evidence({'producer': producer, 'readback': readback})
        blobs = [None, json.dumps(witness).encode(), json.dumps(manifest).encode()]
        admitted = dict(readback_retry=dict(run_id=retry_run, attempt=1, code_sha=retry_code))
        with (patch('race_ai.keirin_nationwide_cipher_history.read_blob_bytes', side_effect=blobs),
              patch('race_ai.gorical.shadow_archive.verify_day_records',
                    return_value=iter([(ROW, b'fixture', admitted)])) as verify):
            self.assertEqual(pages._notification_day(ROOT, WRITER, retry_run, retry_code), DAY)
            self.assertEqual(verify.call_args.args, (ROOT, WRITER, DAY))
            self.assertEqual(verify.call_args.kwargs['slots'], (ROW['slot_sha256'],))
        with (patch('race_ai.keirin_nationwide_cipher_history.read_blob_bytes', side_effect=blobs),
              patch('race_ai.gorical.shadow_archive.verify_day_records', return_value=iter(())),
              self.assertRaisesRegex(ValueError, 'GORICAL_PAGES_UPSTREAM_ORIGIN_REQUIRED')):
            pages._notification_day(ROOT, WRITER, retry_run, retry_code)

    def test_scheduled_p1_preview_requires_the_exact_attested_scheduled_run(self):
        pin, current, code = 'a' * 40, 'b' * 40, 'c' * 40
        env = dict(pages.P1_RUNTIME, GITHUB_EVENT_NAME='schedule', GITHUB_ACTOR='fixture-owner',
                   GITHUB_WORKSPACE=str(ROOT), GITHUB_RUN_ID='12345', GITHUB_SHA=code,
                   RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture-only')
        with (patch.dict(os.environ, env, clear=True), redirect_stdout(StringIO()) as out,
              patch('race_ai.keirin_nationwide_cipher_history._cmd', return_value=(0, code)),
              patch('race_ai.keirin_official_nationwide_records.fetch_partial_head', return_value=current),
              patch.object(pages, '_read_pin', return_value=pin) as check_pin,
              patch.object(pages, '_notification_day', return_value=DAY) as notice,
              patch.object(pages, 'require_source_ready_dispatch') as dispatch,
              patch.object(pages, '_render_report', return_value={'published': False}) as render):
            self.assertEqual(pages.main(['--p1-refresh', '--display-dry-run', '--index-commit', pin]), 0)
            self.assertEqual(json.loads(out.getvalue()), {'published': False})
            check_pin.assert_called_once_with(ROOT, pin, current)
            notice.assert_called_once_with(ROOT, pin, '12345', code, required_event='schedule')
            render.assert_called_once_with(ROOT, DAY, pin, b'fixture-only', None, code,
                                           display_dry_run=True, allow_display_hold=True)
            dispatch.assert_not_called()
        with (patch.dict(os.environ, dict(env, GITHUB_REF_PROTECTED='false'), clear=True),
              redirect_stdout(StringIO())):
            self.assertEqual(pages.main(['--p1-refresh', '--display-dry-run', '--index-commit', pin]), 2)
            self.assertEqual(os.environ['RACE_AI_KEIRIN_PRIVATE_RSA_PEM'], 'fixture-only')

    def test_score_refresh_rejects_manual_or_untrusted_invocation_before_key(self):
        for env, args in (
            (dict(pages.SCORE_RUNTIME, GITHUB_EVENT_NAME='workflow_dispatch'), ['--score-refresh']),
            (dict(pages.RUNTIME, GITHUB_EVENT_NAME='workflow_run'), ['--score-refresh']),
            (dict(pages.SCORE_RUNTIME, GITHUB_EVENT_NAME='workflow_run'), ['--score-refresh', '--day', DAY]),
        ):
            with self.subTest(env=env, args=args), patch.dict(os.environ, dict(
                env, RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture-only'), clear=True), redirect_stdout(StringIO()) as out:
                self.assertEqual(pages.main(args), 2)
                self.assertEqual(os.environ['RACE_AI_KEIRIN_PRIVATE_RSA_PEM'], 'fixture-only')
                self.assertEqual(json.loads(out.getvalue())['state'], 'GORICAL_PAGES_PREVIEW_HELD')

    def test_verified_score_refresh_reuses_the_exact_official_pin_and_observation(self):
        score_pin, official_pin, code, revision = 'a' * 40, 'b' * 40, 'c' * 40, 'd' * 64
        row = dict(day=DAY, score_commit=score_pin, evaluation_sha256=revision)
        at = clock(DAY + 'T10:47:00+09:00')
        score_source = dict(official_index_commit=official_pin, observed_at=at.isoformat(), scored=1)
        rendered = dict(rendered_results=1, published=False)
        with (patch.dict(os.environ, {'GORICAL_SCORE_PREVIEW': json.dumps([row]), 'GITHUB_RUN_ID': '1234'}),
              patch.object(pages, 'datetime', Mock(now=lambda _: datetime(2026, 12, 2, 4, tzinfo=timezone.utc))),
              patch.object(pages, '_read_pin', return_value=score_pin),
              patch('race_ai.gorical.shadow_archive.score_preview_source', return_value=score_source) as source,
              patch.object(pages, '_render_report', return_value=rendered) as render):
            result = pages._score_refresh(ROOT, 'e' * 40, b'fixture-only', code)
            self.assertEqual(result, dict(schema='GORICAL_SCORE_PAGES_REFRESH_V1', published=False, previews=[
                dict(rendered, score_archive_commit=score_pin, evaluation_sha256=revision)]))
            source.assert_called_once_with(ROOT, score_pin, DAY, revision, code_commit=code, run_id='1234')
            render.assert_called_once_with(ROOT, DAY, official_pin, b'fixture-only', at, code)
            render.return_value = dict(rendered, rendered_results=0)
            with self.assertRaisesRegex(ValueError, 'RESULT_COUNT_MISMATCH'):
                pages._score_refresh(ROOT, 'e' * 40, b'fixture-only', code)
            source.return_value = dict(score_source, scored=0)
            corrected = pages._score_refresh(ROOT, 'e' * 40, b'fixture-only', code)
            self.assertEqual(corrected['previews'][0]['rendered_results'], 0)

    def test_owner_score_refresh_requires_a_matching_authenticated_early_event(self):
        code, pin = 'c' * 40, 'b' * 40
        flags = ['--score-refresh', '--owner-display-bundle']
        genuine = dict(pages.SCORE_RUNTIME, GITHUB_EVENT_NAME='repository_dispatch',
                       GITHUB_WORKSPACE=str(ROOT), GITHUB_SHA=code, GORICAL_SCORE_OWNER_DISPLAY_DAY=DAY,
                       RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture')
        with (patch.dict(os.environ, genuine, clear=True),
              patch('scripts.keirin_gorical_score._verify_event', return_value={'day': DAY, 'result_sha256': 'f' * 64}),
              patch('race_ai.keirin_nationwide_cipher_history._cmd', return_value=(0, code)),
              patch('race_ai.keirin_official_nationwide_records.fetch_partial_head', return_value=pin),
              patch.object(pages, '_score_refresh', return_value={'published': False}) as refresh,
              redirect_stdout(StringIO())):
            self.assertEqual(pages.main(flags), 0)
            refresh.assert_called_once_with(ROOT, pin, b'fixture', code, owner_display_day=DAY,
                                            owner_result_sha256='f' * 64)
        for change, notice in (({'GITHUB_EVENT_NAME': 'workflow_run'}, {'day': DAY}),
                               ({'GORICAL_SCORE_OWNER_DISPLAY_DAY': ''}, {'day': DAY}),
                               ({'GORICAL_SCORE_OWNER_DISPLAY_DAY': '2026-12-2'}, {'day': DAY}), ({}, {'day': DAY}),
                               ({}, {'day': '2026-12-01'}), ({}, None)):
            with (self.subTest(change=change, notice=notice),
                  patch.dict(os.environ, dict(genuine, **change), clear=True),
                  patch('scripts.keirin_gorical_score._verify_event', return_value=notice),
                  patch('race_ai.keirin_official_nationwide_records.fetch_partial_head') as fetch,
                  redirect_stdout(StringIO())):
                self.assertEqual(pages.main(flags), 2)
                fetch.assert_not_called()
                self.assertIn('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', os.environ)

    def test_owner_score_refresh_limits_bundle_to_one_authenticated_day(self):
        notice_sha = 'f' * 64
        previous = '2026-12-01'
        at = clock(DAY + 'T10:47:00+09:00')
        rows = [dict(day=day, score_commit='a' * 40, evaluation_sha256='b' * 64) for day in (DAY, previous)]
        source = dict(official_index_commit='c' * 40, observed_at=at.isoformat(), scored=1)

        def render(_repo, day, *_args, **flags):
            self.assertEqual(callback.call_count, 2)
            report = dict(rendered_results=1, published=False)
            if flags:
                self.assertEqual(day, DAY)
                self.assertEqual(flags, dict(owner_display_bundle=True, expected_results=1, owner_result_sha256=notice_sha))
                report['owner_display_hold'] = {'state': 'GORICAL_OWNER_DISPLAY_TRANSPORT_HELD'}
            return report

        with (patch.dict(os.environ, {'GORICAL_SCORE_PREVIEW': json.dumps(rows), 'GITHUB_RUN_ID': '1234'}),
              patch.object(pages, '_read_pin', return_value='a' * 40),
              patch('race_ai.gorical.shadow_archive.score_preview_source', return_value=source) as callback,
              patch.object(pages, '_render_report', side_effect=render) as renderer):
            result = pages._score_refresh(ROOT, 'e' * 40, b'fixture', 'd' * 40, owner_display_day=DAY,
                                 owner_result_sha256=notice_sha)
            self.assertEqual([row['evaluation_sha256'] for row in result['previews']], ['b' * 64] * 2)
            self.assertIn('owner_display_hold', result['previews'][0])
            self.assertNotIn('owner_display_hold', result['previews'][1])
            self.assertEqual([call.args[1] for call in renderer.call_args_list], [previous, DAY])
            renderer.reset_mock()
            callback.reset_mock()
            with self.assertRaisesRegex(ValueError, 'OWNER_DISPLAY_DAY_MISSING'):
                pages._score_refresh(ROOT, 'e' * 40, b'fixture', 'd' * 40, owner_display_day='2026-12-03',
                                     owner_result_sha256=notice_sha)
            renderer.assert_not_called()
            callback.assert_not_called()

            ordinary = pages._score_refresh(ROOT, 'e' * 40, b'fixture', 'd' * 40)
            self.assertEqual([call.args[1] for call in renderer.call_args_list], [DAY, previous])
            self.assertTrue(all(not call.kwargs for call in renderer.call_args_list))
            self.assertTrue(all('owner_display_hold' not in row for row in ordinary['previews']))
            renderer.reset_mock()
            callback.reset_mock()

            callback.side_effect = [source, ValueError('fixture unauthenticated second row')]
            with self.assertRaisesRegex(ValueError, 'unauthenticated second row'):
                pages._score_refresh(ROOT, 'e' * 40, b'fixture', 'd' * 40, owner_display_day=DAY,
                                 owner_result_sha256=notice_sha)
            renderer.assert_not_called()
            callback.side_effect = None
            callback.return_value = dict(source, scored=-1)
            with self.assertRaisesRegex(ValueError, 'OWNER_DISPLAY_NO_RESULT'):
                pages._score_refresh(ROOT, 'e' * 40, b'fixture', 'd' * 40, owner_display_day=DAY,
                                 owner_result_sha256=notice_sha)
            renderer.assert_not_called()

    def test_zero_score_refresh_still_checks_the_exact_held_owner_render(self):
        row = dict(day=DAY, score_commit='a' * 40, evaluation_sha256='b' * 64)
        at = clock(DAY + 'T10:47:00+09:00')
        source = dict(official_index_commit='c' * 40, observed_at=at.isoformat(), scored=0)
        with (patch.dict(os.environ, {'GORICAL_SCORE_PREVIEW': json.dumps([row]), 'GITHUB_RUN_ID': '1234'}),
              patch.object(pages, '_read_pin', return_value='a' * 40),
              patch('race_ai.gorical.shadow_archive.score_preview_source', return_value=source),
              patch.object(pages, '_render_report', return_value=dict(rendered_results=0)) as renderer):
            pages._score_refresh(ROOT, 'e' * 40, b'fixture', 'd' * 40, owner_display_day=DAY,
                                 owner_result_sha256='f' * 64)
            renderer.assert_called_once_with(ROOT, DAY, 'c' * 40, b'fixture', at, 'd' * 40,
                owner_display_bundle=True, expected_results=0, owner_result_sha256='f' * 64)

    def test_owner_score_render_holds_result_count_before_sealing(self):
        from race_ai.gorical import owner_display

        pinned = packet()['archive_commit']
        with (TemporaryDirectory() as tmp, patch.dict(os.environ, {'RUNNER_TEMP': tmp}),
              patch.object(publication, 'build_preview_packet', return_value=packet()),
              patch.object(pages, '_odds_snapshot', return_value=(None, None)),
              patch.object(owner_display, 'seal_preview') as seal):
            with self.assertRaisesRegex(ValueError, 'SCORE_RESULT_COUNT_MISMATCH'):
                pages._render_report(ROOT, DAY, pinned, b'fixture', clock(OBSERVED), 'c' * 40,
                                     owner_display_bundle=True, expected_results=1)
            seal.assert_not_called()
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_exact_held_owner_row_can_seal_with_zero_verified_results(self):
        from race_ai.gorical import owner_display

        built = packet()
        built['observed_at'] = clock(DAY + 'T10:40:00+09:00').isoformat()
        built['races'][0]['result_status'] = 'HELD'
        notice_sha = 'f' * 64

        def project(*args, **kwargs):
            self.assertEqual(kwargs.pop('owner_result_sha256'), notice_sha)
            kwargs.pop('owner_result_witness').update(race_id=RACE, status='HELD')
            return built

        original_stage = pages.stage_preview

        def tamper(repo, out, *args, **kwargs):
            report = original_stage(repo, out, *args, **kwargs)
            path = out / 'gorical' / 'index.html'
            path.write_text(path.read_text().replace('data-result-state="HELD"', 'data-result-state="PENDING"'))
            return report

        with (TemporaryDirectory() as tmp, patch.dict(os.environ, {'RUNNER_TEMP': tmp}),
              patch.object(publication, 'build_preview_packet', side_effect=project),
              patch.object(pages, '_odds_snapshot', return_value=(None, None)),
              patch.object(owner_display, 'seal_preview', return_value=(b'cipher', {'private_readback': True})) as seal):
            kwargs = dict(owner_display_bundle=True, expected_results=0, owner_result_sha256=notice_sha)
            args = (ROOT, DAY, built['archive_commit'], b'fixture', clock(built['observed_at']), 'c' * 40)
            with patch.object(pages, 'stage_preview', side_effect=tamper):
                with self.assertRaisesRegex(ValueError, 'OWNER_RESULT_RENDER'):
                    pages._render_report(*args, **kwargs)
                seal.assert_not_called()
            report = pages._render_report(*args, **kwargs)
            self.assertEqual(report['rendered_results'], 0)
            self.assertEqual(report['owner_display'], {'private_readback': True})
            self.assertNotIn(notice_sha, str(report))
            self.assertNotIn(RACE, str(report))
            seal.assert_called_once()

    def test_render_uses_known_race_and_only_the_published_candidates(self):
        html, counters = pages.render_preview(packet(), odds())
        self.assertIn('立川', html)
        self.assertIn('公開前プレビュー', html)
        self.assertIn('結果待ち', html)
        self.assertIn('21.5倍', html)
        self.assertNotIn('76.1倍', html)
        self.assertEqual(counters, {'rendered_races': 1, 'rendered_quotes': 1, 'rendered_results': 0})

    def test_private_preview_requires_verified_roster_and_both_cutoffs_for_an_early_market(self):
        cases = ('match', 'missing', 'store-unavailable', 'wrong-official-clock', 'wrong-market-clock',
                 'changed-rider', 'changed-roster-clock', 'future-projection')
        for case in cases:
            projections, witness, market_cutoff = odds_projections()
            body = odds()
            body['races'][0]['cutoff_at'] = market_cutoff
            if case == 'missing':
                del projections['starters']
            elif case == 'wrong-official-clock':
                projections['forecasts']['races'][0]['cutoff_at'] = DAY + 'T10:29:00+09:00'
            elif case == 'wrong-market-clock':
                projections['racecard-forecasts']['races'][0]['cutoff_at'] = DAY + 'T10:27:00+09:00'
            elif case == 'changed-rider':
                projections['starters']['races'][0]['riders'][0]['registration'] = '000004'
            elif case == 'changed-roster-clock':
                projections['starters']['races'][0]['source_at'] = DAY + 'T09:53:00+09:00'
            elif case == 'future-projection':
                projections['forecasts']['published_at'] = DAY + 'T10:21:00+09:00'

            def read_previous(pin, path):
                self.assertEqual(pin, 'b' * 40)
                lane = path.split('/')[0]
                if lane in projections:
                    return json.dumps(projections[lane]).encode()
                return None

            def project(*args, at, starter_witnesses=None, forecast_coverage=None):
                if starter_witnesses is not None:
                    starter_witnesses[RACE] = witness
                return packet()

            store = Mock(read_previous=Mock(side_effect=read_previous))
            unavailable = OSError('fixture Git unavailable') if case == 'store-unavailable' else None
            with (self.subTest(case=case), TemporaryDirectory() as runner,
                  patch.dict(os.environ, {'RUNNER_TEMP': runner}),
                  patch.object(pages, '_odds_snapshot', return_value=('b' * 40, body)),
                  patch('race_ai.keirin_public_forecasts.PublicForecastGit', return_value=store, side_effect=unavailable),
                  patch('race_ai.gorical.publication.build_preview_packet', side_effect=project)):
                report = pages._render_report(ROOT, DAY, 'a' * 40, b'fixture', clock(OBSERVED), 'c' * 40)
                self.assertEqual(report['rendered_quotes'], int(case == 'match'))
                self.assertEqual(report['packet_sha256'], digest(packet()))
                self.assertFalse(report['published'])

    def test_earlier_market_stops_open_quotes_at_its_cutoff_and_checks_final_time(self):
        _, witness, market_cutoff = odds_projections()
        page, body = packet(), odds()
        row = body['races'][0]
        row['cutoff_at'] = market_cutoff
        bindings = {RACE: (clock(market_cutoff), witness[0])}
        mark = row['markets']['3t']
        mark.update(source_at=DAY + 'T10:26:00+09:00', observed_at=DAY + 'T10:27:00+09:00')
        for now, state, source_at, expected in (
            ('10:27:00', 'open', '10:26:00', 1),
            ('10:28:00', 'open', '10:26:00', 0),
            ('10:32:00', 'final', '10:29:00', 0),
            ('10:32:00', 'final', '10:31:00', 1),
        ):
            with self.subTest(now=now, state=state, source_at=source_at):
                body['published_at'] = DAY + f'T{now}+09:00'
                page['observed_at'] = clock(body['published_at']).isoformat()
                mark.update(state=state, source_at=DAY + f'T{source_at}+09:00',
                            observed_at=(DAY + f'T{now}+09:00') if state == 'final' else DAY + 'T10:27:00+09:00')
                html, counts = pages.render_preview(page, body, cutoff_witnesses=bindings)
                self.assertEqual(counts['rendered_quotes'], expected)
                self.assertEqual('オッズ表示の締切' in html, bool(expected))

    def test_open_quote_holds_on_stale_source_roster_or_cutoff_change(self):
        for change in (
            {'starter_cars': [1, 2, 4], 'markets': {}},
            {'cutoff_at': DAY + 'T10:32:00+09:00'},
            {'markets': {'3t': dict(odds()['races'][0]['markets']['3t'], source_at=DAY + 'T10:09:00+09:00')}},
        ):
            body = odds()
            body['races'][0].update(change)
            if not body['races'][0]['markets']:
                template = odds()['races'][0]['markets']['3t']
                body['races'][0]['markets']['3t'] = dict(template, quotes={'1-2-4': 11.2}, checked_tickets=['1-2-4'])
            with self.subTest(change=list(change)):
                self.assertEqual(pages.render_preview(packet(), body)[1]['rendered_quotes'], 0)

    def test_after_cutoff_render_shows_result_and_does_not_reuse_open_quote(self):
        page = deepcopy(packet())
        page['observed_at'] = clock(DAY + 'T10:47:00+09:00').isoformat()
        page['races'][0].update(result_status='VERIFIED', result_top3=[1, 2, 3])
        html, counters = pages.render_preview(page, odds())
        self.assertIn('締切済み', html)
        self.assertIn('公式結果', html)
        self.assertIn('1–2–3', html)
        self.assertNotIn('21.5倍', html)
        self.assertEqual(counters, {'rendered_races': 1, 'rendered_quotes': 0, 'rendered_results': 1})

    def test_existing_odds_refresh_only_accepts_matching_gorical_targets(self):
        target = odds_publisher.Target(CUTOFF, [1, 2, 3], {'3t': {'3-2-1'}, '2t': set()})
        store = Mock()
        store.read_previous.return_value = json.dumps(packet()).encode()
        odds_publisher._add_gorical_targets(store, 'b' * 40, DAY, {RACE: target})
        self.assertEqual(target.wanted['3t'], {'3-2-1', *packet()['races'][0]['trifecta']})
        self.assertEqual(target.wanted['2t'], set(packet()['races'][0]['exacta']))
        store.read_previous.assert_called_once_with('b' * 40, f'gorical/{DAY}.json')
        different = odds_publisher.Target(DAY + 'T10:32:00+09:00', [1, 2, 3], {'3t': {'3-2-1'}, '2t': set()})
        odds_publisher._add_gorical_targets(store, 'b' * 40, DAY, {RACE: different})
        self.assertEqual(different.wanted, {'3t': {'3-2-1'}, '2t': set()})
        store.read_previous.return_value = b'{"bad": true}'
        odds_publisher._add_gorical_targets(store, 'b' * 40, DAY, {RACE: target})
        self.assertEqual(target.wanted['2t'], set(packet()['races'][0]['exacta']))

    def test_staging_groups_interleaved_cutoffs_without_losing_rows(self):
        page = packet()
        first = page['races'][0]
        page['races'] += [dict(first, race_id='202612023401', cutoff_at=clock(DAY + 'T10:31:00+09:00').isoformat()),
                          dict(first, race_id='202612022802', cutoff_at=clock(DAY + 'T10:32:00+09:00').isoformat())]
        with TemporaryDirectory() as folder:
            result = pages.stage_preview(ROOT, Path(folder), page, None)
        self.assertEqual(result['rendered_races'], 3)

    def test_staging_produces_only_the_three_site_files(self):
        with TemporaryDirectory() as folder:
            out = Path(folder)
            report = pages.stage_preview(ROOT, out, packet(), None)
            self.assertEqual(report['rendered_races'], 1)
            self.assertEqual(report['rendered_quotes'], 0)
            self.assertEqual(sorted(str(file.relative_to(out)) for file in out.rglob('*') if file.is_file()),
                             ['gorical/gorical.css', 'gorical/index.html', 'style.css'])
            self.assertFalse((out / 'gorical' / 'forecast.json').exists())
            with self.assertRaises(ValueError):
                pages.stage_preview(ROOT, out, packet(), None)
