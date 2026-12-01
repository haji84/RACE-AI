from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from scripts import keirin_video_replay_analysis as analysis
from scripts import keirin_video_sources as source


RACE = '20240101-73-01'
URL = 'https://www.winticket.jp/keirin/komatsushima/raceresult/2023123173/2/1'


def inline_replay(approval_path, _approval, race, link, output, **options):
    return analysis.run(approval_path, race, link, output, **options)


class ReplayAnalysisTest(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.rights = self.root / 'origin.txt'
        self.rights.write_text('Offline fictional approval evidence.')
        self.approval = self.root / 'approval.json'
        self.output = self.root / 'output.json'
        self.document = {
            'source_host': source.WINTICKET_HOST, 'reviewer': 'test reviewer',
            'permission_basis': 'owner_attestation', 'rights_ref': self.rights.name,
            'rights_sha256': sha256(self.rights.read_bytes()).hexdigest(),
            'first_race_date': '2024-01-01', 'last_race_date': '2024-01-02',
            'will_write_source_media': False,
            'allowed_uses': ['ordinary_playback_analysis', 'history_analysis', 'private_model_training'],
        }

    def approve(self, **overrides):
        self.approval.write_text(json.dumps({**self.document, **overrides}))

    def test_denies_bad_scope_before_browser_or_output(self):
        for overrides, race, url in (
            ({'first_race_date': '2024-01-02'}, RACE, URL),
            ({'race_ids': ['20240101-73-02']}, RACE, URL),
            ({'rights_sha256': '0'*64}, RACE, URL),
            ({'rights_ref': self.approval.name}, RACE, URL),
            ({'valid_until': '2023-12-31T13:00:00+00:00'}, RACE, URL),
            ({'allowed_uses': ['automated_fetch', 'history_analysis', 'private_retention', 'video_recording']}, RACE, URL),
            ({'allowed_uses': ['ordinary_playback_analysis', 'history_analysis']}, RACE, URL),
            ({'will_write_source_media': True}, RACE, URL),
            ({}, '20231231-73-01', URL),
            ({}, '20240101-73-02', URL),
            ({}, RACE, URL + '?token=fixture'),
            ({}, RACE, URL.replace('www.winticket.jp', 'other.invalid')),
        ):
            self.approve(**overrides)
            with self.subTest(overrides=overrides, race=race, url=url), \
                    patch.object(analysis, 'observe') as observe, self.assertRaises(ValueError):
                analysis.run(self.approval, race, url, self.output)
            observe.assert_not_called()
            self.assertFalse(self.output.exists())

    def test_analysis_scope_cannot_be_used_to_save_media(self):
        self.approve()
        for continuous in (False, True):
            with self.assertRaises(ValueError):
                source.load_source_approval(self.approval, continuous)

    def test_no_storage_flag_blocks_legacy_capture_even_with_mixed_uses(self):
        self.approve(allowed_uses=self.document['allowed_uses'] +
                     ['automated_fetch', 'private_retention', 'video_recording'])
        with self.assertRaisesRegex(ValueError, 'recording-free'):
            source.load_source_approval(self.approval, True)

    def test_replay_button_waits_for_the_loaded_result_page(self):
        events = []
        page = Mock(url=URL)
        page.goto.return_value.status = 200
        page.title.return_value = '小松島競輪 (2024年1月1日)1レース 結果'
        page.wait_for_load_state.side_effect = lambda *_args, **_kwargs: events.append('load')
        button = page.get_by_role.return_value
        button.count.return_value = 1
        button.is_visible.return_value = True
        button.click.side_effect = lambda **_kwargs: events.append('click')
        player = page.locator.return_value
        player.count.side_effect = [0, 1, 1]
        player.evaluate.side_effect = ['started', False]

        observed, _, refused = source.open_player(page, RACE.replace('-', ''), URL, analysis_only=True)

        self.assertIs(observed, player)
        self.assertEqual(events, ['load', 'click'])
        self.assertEqual(refused, [])
        self.assertEqual(player.first.wait_for.call_args.kwargs['state'], 'visible')

    def test_two_rendered_images_become_only_numeric_values(self):
        from PIL import Image

        video = Mock()
        page = Mock(url=URL)
        clock = tick = 0
        with patch.object(analysis, 'MAX_SAMPLES', 3):
            def evaluate(expression, value=None):
                nonlocal clock
                if expression == source.OBSERVE_RENDERED_REPLAY:
                    clock = value
                    return value
                values = {'v => v.currentTime': clock, analysis.PROTECTED: False, analysis.LIVE: True}
                return values[expression]

            def screenshot(*, animations, timeout):
                nonlocal tick
                tick += 1
                out = BytesIO()
                Image.new('RGB', (20, 12), color=(tick * 60,)*3).save(out, 'PNG')
                return out.getvalue()

            video.evaluate.side_effect = evaluate
            video.screenshot.side_effect = screenshot
            result = analysis._sample(page, video, URL, 4., [], ())
        self.assertEqual(result['duration_ms'], 4000)
        self.assertEqual(len(result['samples']), 3)
        self.assertEqual(result['samples'][-1]['at_ms'], 3200)
        self.assertEqual(result['samples'][-1]['frame_change'], 60.)
        self.assertEqual(set(result['samples'][0]), {'at_ms', 'mean_luma', 'frame_change'})
        self.assertFalse(self.output.exists())

    def test_an_already_playing_replay_can_rewind_with_the_ordinary_player(self):
        video = Mock()
        video.evaluate.side_effect = [False, 0.0, 'playing']
        analysis._restart_ordinary_playback(video, None)
        self.assertEqual(video.evaluate.call_args_list[1].args, (source.SEEK, 0))

    def test_scheduled_replay_keeps_verified_points_when_one_image_is_late(self):
        from PIL import Image

        video = Mock()
        page = Mock(url=URL)
        clock = 3.0
        frames = 0
        paused = False
        resumes = 0

        def evaluate(expression, value=None):
            nonlocal clock, paused, resumes
            if expression == source.OBSERVE_RENDERED_REPLAY:
                self.assertEqual(value['hold'], True)
                clock = value['target']
                paused = True
                return clock
            if 'v.play()' in expression:
                paused = False
                resumes += 1
                return 'playing'
            return {'v => v.currentTime': clock, analysis.PROTECTED: False, analysis.LIVE: True,
                    analysis.PAUSED:paused}[expression]

        def screenshot(*, animations, timeout):
            nonlocal clock, frames
            self.assertTrue(paused)
            frames += 1
            if frames == 1:
                clock += 1.
            out = BytesIO()
            Image.new('RGB', (20, 12), color=(frames*75,)*3).save(out, 'PNG')
            return out.getvalue()

        video.evaluate.side_effect = evaluate
        video.screenshot.side_effect = screenshot
        with patch.object(analysis, 'MAX_SAMPLES', 3):
            result = analysis._sample(page, video, URL, 8., [], (), self.root/'stop.json')
        self.assertEqual(len(result['samples']), 2)
        self.assertEqual(result['planned_samples'], 3)
        self.assertEqual(result['unverified_samples'], 1)
        self.assertGreater(result['observed_start_ms'], 4000)
        self.assertEqual(resumes, 2)

    def test_long_replay_uses_ordinary_seeks_and_checks_the_decoded_frame_time(self):
        from PIL import Image

        video = Mock()
        page = Mock(url=URL)
        clock, paused = 4., False
        seeks, requested = [], []

        def evaluate(expression, value=None):
            nonlocal clock, paused
            if expression == source.SEEK:
                seeks.append(value)
                clock, paused = value, True
                return clock
            if expression == source.OBSERVE_RENDERED_REPLAY:
                self.assertFalse(paused)
                requested.append(value['target'])
                clock, paused = value['target'], True
                return clock
            if 'v.play()' in expression:
                paused = False
                return 'playing'
            return {'v => v.currentTime':clock, analysis.PROTECTED:False, analysis.LIVE:True,
                    analysis.PAUSED:paused}[expression]

        def screenshot(*, animations, timeout):
            self.assertTrue(paused)
            out = BytesIO()
            Image.new('L', (20, 12), color=len(seeks)*60).save(out, 'PNG')
            return out.getvalue()

        video.evaluate.side_effect = evaluate
        video.screenshot.side_effect = screenshot
        with patch.object(analysis,'MAX_SAMPLES',3):
            result = analysis._sample(page, video, URL, 267., [], (), self.root/'stop.json')
        self.assertEqual(result['sampling_method'], analysis.SEEK_SAMPLING_METHOD)
        self.assertEqual(len(result['samples']), 3)
        self.assertLess(result['observed_start_ms'], 3000)
        self.assertGreater(result['observed_end_ms'], 265000)
        self.assertAlmostEqual(requested[-1]-seeks[-1], .55)

    def test_scheduled_timeout_writes_unavailable_without_claiming_samples(self):
        self.approve()
        allowed = source.load_source_approval(self.approval, continuous=False, analysis_only=True)
        stub = Mock(pid=12345)
        stub.poll.side_effect = (None, None, -9)
        with patch.object(analysis.subprocess, 'Popen', return_value=stub), \
                patch.object(analysis, 'ARCHIVE_ATTEMPT_SECONDS', 0), patch.object(analysis.os, 'killpg') as kill:
            result = analysis._run_archive_clip(self.approval, allowed, RACE, URL, self.output,
                                                executable=None, headless=True, stop_marker=self.root/'stop.json')
        kill.assert_called_once_with(stub.pid, analysis.signal.SIGKILL)
        self.assertEqual(result['status'], 'REPLAY_UNAVAILABLE')
        self.assertNotIn('samples', result)
        self.assertEqual(json.loads(self.output.read_bytes()), result)

    def test_scheduled_observation_is_saved_before_browser_teardown(self):
        self.approve()

        def sampled(*args, on_outcome, **kwargs):
            on_outcome(observed={'samples': [{'at_ms': 1000}]})
            self.assertTrue(self.output.exists())
            raise source.PlayerUnavailable('browser cleanup failed')

        with patch.object(analysis, 'observe', side_effect=sampled):
            result = analysis.run(self.approval, RACE, URL, self.output, stop_marker=self.root/'stop.json')
        self.assertEqual(result['status'], 'NEEDS_INDEPENDENT_REVIEW')
        self.assertFalse(result['eligible_for_training'])
        self.assertEqual(json.loads(self.output.read_bytes()), result)

    def test_scheduler_releases_browser_that_hangs_after_saving_its_receipt(self):
        self.approve()
        allowed = source.load_source_approval(self.approval, continuous=False, analysis_only=True)
        outcome = {'status': 'NEEDS_INDEPENDENT_REVIEW', 'samples': [{'at_ms': 1000}]}
        fake = Mock(pid=12345)
        fake.poll.side_effect = (None, -9)
        fake.wait.side_effect = (subprocess.TimeoutExpired('fixture', 8), -9)
        self.output.write_text(json.dumps(outcome))
        with patch.object(analysis.subprocess, 'Popen', return_value=fake), patch.object(analysis.os, 'killpg') as kill:
            result = analysis._run_archive_clip(self.approval, allowed, RACE, URL, self.output,
                                                executable=None, headless=True, stop_marker=self.root/'stop.json')
        kill.assert_called_once_with(fake.pid, analysis.signal.SIGKILL)
        self.assertEqual(result, outcome)

    def test_real_source_refusal_is_terminal_and_no_samples_are_written(self):
        self.approve()
        with patch.object(analysis, 'observe', side_effect=source.AccessDenied('source HTTP 429')) as observe:
            result = analysis.run(self.approval, RACE, URL, self.output)
        observe.assert_called_once()
        self.assertEqual(result['status'], 'SOURCE_REFUSED')
        self.assertEqual(result['reason'], 'source HTTP 429')
        self.assertNotIn('samples', result)

    def test_numeric_samples_are_private_require_review_and_do_not_overwrite(self):
        self.approve()
        sample = {'at_ms': 2000, 'mean_luma': 103.5, 'frame_change': None}
        with patch.object(analysis, 'observe', return_value={'duration_ms': 84000, 'samples': [sample]}) as observe:
            result = analysis.run(self.approval, RACE, URL, self.output)
            with self.assertRaises(FileExistsError):
                analysis.run(self.approval, RACE, URL, self.output)
        self.assertEqual(json.loads(self.output.read_text()), result)
        self.assertEqual(result['samples'], [sample])
        self.assertEqual(result['status'], 'NEEDS_INDEPENDENT_REVIEW')
        self.assertFalse(result['eligible_for_training'])
        self.assertFalse(result['source_media_saved'])
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
        observe.assert_called_once()

    def test_queue_resumes_without_repeating_a_seen_race_and_stops_on_refusal(self):
        self.approve()
        other_race, other_url = '20240101-73-02', URL[:-1] + '2'
        third_race, third_url = '20240101-73-03', URL[:-1] + '3'
        queue = self.root / 'queue.jsonl'
        queue.write_text(''.join(json.dumps({'race_id': key, 'race_detail_url': url}) + '\n'
                                 for key, url in ((RACE, URL), (other_race, other_url), (third_race, third_url))))
        with patch.object(analysis, 'observe', return_value={'samples': []}) as first:
            initial = analysis.run_queue(self.approval, queue, self.root, limit=1)
        self.assertEqual(initial['analyzed'], 1)
        self.assertEqual(first.call_count, 1)
        with patch.object(analysis, 'observe', side_effect=source.AccessDenied('source HTTP 429')) as denied:
            refused = analysis.run_queue(self.approval, queue, self.root, limit=3)
        self.assertEqual(refused['source_refused'], 1)
        self.assertEqual(refused['already_processed'], 1)
        self.assertEqual(denied.call_count, 1)
        self.assertFalse((self.root / (third_race + '.json')).exists())
        with patch.object(analysis, 'observe') as blocked:
            resumed = analysis.run_queue(self.approval, queue, self.root, limit=3)
        self.assertEqual(resumed['status'], 'SOURCE_REFUSED')
        blocked.assert_not_called()

    def test_archive_worker_follows_new_published_links_and_keeps_receipts(self):
        self.approve()
        blank = analysis.run_archive_queue(self.approval, self.root, limit=2)
        self.assertEqual(blank, {'status': 'WAITING_FOR_REPLAY_LINKS', 'attempted': 0})
        queue = self.root / 'replay-queue.jsonl'
        first = dict(race_id=RACE, race_detail_url=URL, status='RESULT_URL_LINKED', calendar_race=True)
        second = dict(first, race_id='20240101-73-02', race_detail_url=URL[:-1] + '2')
        queue.write_text(json.dumps(first) + '\n')

        def add_result_link(*args, **kwargs):
            pending = queue.with_suffix('.new')
            pending.write_text('\n'.join(json.dumps(row) for row in (first, second)) + '\n')
            pending.replace(queue)
            return {'samples': [{'at_ms': 1000}]}

        with patch.object(analysis, '_run_archive_clip', side_effect=inline_replay), \
                patch.object(analysis, 'observe', side_effect=add_result_link) as observed:
            initial = analysis.run_archive_queue(self.approval, self.root, limit=2)
            resumed = analysis.run_archive_queue(self.approval, self.root, limit=2)
        self.assertEqual(initial['races'][0]['race_id'], RACE)
        self.assertEqual(resumed['already_processed'], 1)
        self.assertEqual(resumed['races'][0]['race_id'], second['race_id'])
        self.assertTrue(all(call.kwargs['headless'] for call in observed.call_args_list))
        saved = self.root / 'replay-analysis' / (RACE + '.json')
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertFalse(json.loads(saved.read_bytes())['eligible_for_training'])

    def test_archive_prefers_newest_date_across_batch_boundary_and_keeps_same_day_order(self):
        self.approve()
        newer_first = '20240102-73-01'
        newer_second = '20240102-73-02'
        rows = ((newer_second, URL.replace('/2/1', '/3/2')), (RACE, URL),
                (newer_first, URL.replace('/2/1', '/3/1')))
        (self.root / 'replay-queue.jsonl').write_text(''.join(json.dumps(dict(
            race_id=race, race_detail_url=url, status='RESULT_URL_LINKED', calendar_race=True)) + '\n'
            for race, url in rows))
        with patch.object(analysis, '_run_archive_clip', side_effect=inline_replay), \
                patch.object(analysis, 'observe', return_value={'samples': [{'at_ms': 1000}]}) as observed:
            reports = [analysis.run_archive_queue(self.approval, self.root, limit=1) for _ in rows]
        self.assertEqual([report['races'][0]['race_id'] for report in reports], [newer_first, newer_second, RACE])
        self.assertEqual([report['already_processed'] for report in reports], [0, 1, 2])
        self.assertTrue(all(call.kwargs['headless'] for call in observed.call_args_list))

    def test_due_newer_archive_retry_precedes_older_unstarted_race(self):
        self.approve()
        newer = '20240102-73-01'
        newer_url = URL.replace('/2/1', '/3/1')
        rows = ((RACE, URL), (newer, newer_url))
        (self.root / 'replay-queue.jsonl').write_text(''.join(json.dumps(dict(
            race_id=race, race_detail_url=url, status='RESULT_URL_LINKED', calendar_race=True)) + '\n'
            for race, url in rows))
        approval = source.load_source_approval(self.approval, continuous=False, analysis_only=True)
        output_dir = self.root / 'replay-analysis'
        output_dir.mkdir(mode=0o700)
        old = dict(schema=analysis.SCHEMA, race_id=newer, source_ref=newer_url,
                   decision_sha256=approval.decision_sha256, status='REPLAY_UNAVAILABLE',
                   source_media_saved=False, eligible_for_training=False,
                   sampling_method=analysis.ARCHIVE_SAMPLING_METHOD,
                   reason=sorted(analysis.RETRYABLE_PLAYBACK)[0],
                   observed_at_utc='2024-01-03T00:00:00+00:00')
        raw = json.dumps(old).encode()
        (output_dir / (newer + '.json')).write_bytes(raw)
        with patch.object(analysis, '_run_archive_clip', return_value={'status':'NEEDS_INDEPENDENT_REVIEW'}):
            report = analysis.run_archive_queue(self.approval, self.root, limit=1)
        self.assertEqual([row['race_id'] for row in report['races']], [newer])
        self.assertEqual(report['retried'], 1)
        archived = output_dir / 'attempts' / f'{newer}.{sha256(raw).hexdigest()}.json'
        self.assertEqual(archived.read_bytes(), raw)

    def test_archive_skips_current_day_and_waits_for_proven_historical_result(self):
        from scripts.keirin_winticket_result import SCHEMA as RESULT_SCHEMA
        self.approve()
        second = '20240102-73-01'
        rows = ((RACE, URL), (second, URL.replace('/2/1', '/3/1')))
        (self.root / 'replay-queue.jsonl').write_text(''.join(json.dumps(dict(
            race_id=race, race_detail_url=url, status='RESULT_URL_LINKED', calendar_race=True)) + '\n'
            for race, url in rows))
        today = datetime.fromisoformat('2024-01-02T23:30:00+09:00')
        with patch.object(analysis, '_run_archive_clip', return_value={'status':'NEEDS_INDEPENDENT_REVIEW'}) as clip:
            waiting = analysis.run_archive_queue(self.approval, self.root, require_settled_result=True, now=today)
            self.assertEqual((waiting['attempted'], waiting['waiting_for_confirmed_result'],
                              waiting['excluded_current_or_future']), (0, 1, 1))
            clip.assert_not_called()
            approval = source.load_source_approval(self.approval, continuous=False, analysis_only=True)
            result_dir = self.root / 'observed-results'
            result_dir.mkdir()
            for race, url in rows:
                (result_dir / (race + '.json')).write_text(json.dumps(dict(
                    schema=RESULT_SCHEMA, race_id=race, source_url=url, decision_sha256=approval.decision_sha256,
                    status='RESULT_OBSERVED')))
            processed = analysis.run_archive_queue(self.approval, self.root, require_settled_result=True, now=today)
        self.assertEqual([row['race_id'] for row in processed['races']], [RACE])

    def test_following_consumes_both_attempt_slots_before_older_archive(self):
        with patch.object(analysis, 'run_archive_queue',
                          return_value={'status':'IN_PROGRESS', 'attempted':2}) as scan:
            report = analysis.run_scheduled_queue(self.approval, self.root, following_approval=self.rights,
                                                  limit=2, executable=None)
        self.assertEqual(report['following']['attempted'], 2)
        self.assertEqual(report['attempted'], 0)
        scan.assert_called_once_with(self.rights, self.root / analysis.FOLLOWING, limit=2, executable=None)

    def test_archive_worker_refuses_links_other_than_confirmed_calendar_matches(self):
        self.approve()
        (self.root / 'replay-queue.jsonl').write_text(json.dumps({
            'race_id': RACE, 'race_detail_url': URL, 'status': 'WINTICKET_ONLY_UNVERIFIED', 'calendar_race': False,
        }) + '\n')
        with patch.object(analysis, 'observe') as observe, self.assertRaisesRegex(ValueError, 'verified archive link'):
            analysis.run_archive_queue(self.approval, self.root)
        observe.assert_not_called()

    def test_archive_worker_rechecks_old_timing_hold_once_and_keeps_its_receipt(self):
        self.approve()
        allowed = source.load_source_approval(self.approval, continuous=False, analysis_only=True)
        (self.root / 'replay-queue.jsonl').write_text(json.dumps({
            'race_id': RACE, 'race_detail_url': URL, 'status': 'RESULT_URL_LINKED', 'calendar_race': True,
        }) + '\n')
        archived_root = self.root / 'replay-analysis'
        archived_root.mkdir(mode=0o700)
        receipt = archived_root / (RACE+'.json')
        old = dict(analysis._receipt(allowed, RACE, URL), status='REPLAY_UNAVAILABLE',
                   reason='ordinary replay images did not visibly advance')
        receipt.write_text(json.dumps(old))
        digest = sha256(receipt.read_bytes()).hexdigest()
        with patch.object(analysis, '_run_archive_clip', side_effect=inline_replay), \
                patch.object(analysis, 'observe', side_effect=source.PlayerUnavailable(old['reason'])) as observed:
            retried = analysis.run_archive_queue(self.approval, self.root)
            repeated = analysis.run_archive_queue(self.approval, self.root)
        self.assertEqual(retried['retried'],1)
        self.assertEqual(repeated['attempted'],0)
        observed.assert_called_once()
        prior = archived_root / 'attempts' / f'{RACE}.{digest}.json'
        self.assertEqual(json.loads(prior.read_bytes()),old)
        self.assertEqual(json.loads(receipt.read_bytes())['sampling_method'],analysis.ARCHIVE_SAMPLING_METHOD)

    def test_only_an_independent_review_bound_to_both_receipts_adds_a_retro_fact(self):
        from scripts.keirin_dt_r1_race_history_study import add_winticket_review
        from scripts.keirin_winticket_result import SCHEMA as RESULT_SCHEMA

        def write(path, record):
            path.write_text(json.dumps(record))
            return sha256(path.read_bytes()).hexdigest()

        self.approve()
        allowed = source.load_source_approval(self.approval, continuous=False, analysis_only=True)
        for directory in ('replay-analysis', 'observed-results'):
            (self.root / directory).mkdir()
        numeric = write(self.root / 'replay-analysis' / f'{RACE}.json',
                        dict(analysis._receipt(allowed, RACE, URL), status='NEEDS_INDEPENDENT_REVIEW',
                             duration_ms=80000))
        result = write(self.root / 'observed-results' / f'{RACE}.json',
                       dict(schema=RESULT_SCHEMA, status='RESULT_OBSERVED', race_id=RACE, source_url=URL,
                            decision_sha256=allowed.decision_sha256, recorded_b=1,
                            riders=[dict(car=car, finish_rank=car, status='finished',
                                         registration=f'{car:06d}') for car in range(1, 4)]))
        review = dict(race_id=RACE, race_date='2024-01-01', field_size=3, source_media_retained=False,
                      winticket_result_page=URL, availability='retrospective_after_event',
                      authorization_receipt_sha256=allowed.decision_sha256, observed_at='2026-11-29T20:00:00+09:00',
                      independent_visual_readback='independently reviewed fixture',
                      other_result_page='https://keirin.kdreams.jp/komatsushima/racedetail/7320231231020001/?pageType=showResult',
                      numeric_replay_sha256=numeric, winticket_result_receipt_sha256=result, result_order=[1, 2, 3],
                      back_range_s=[50, 51], fourth_corner_range_s=[60, 62], registration_no='000001',
                      visual_back_car=1, published_back_car=1, visual_fourth_corner_car=2)
        for overrides, expected in (
            ({'independent_visual_readback': ''}, 'missing independent readback'),
            ({'numeric_replay_sha256': '0'*64}, 'digest mismatch'),
            ({'registration_no': '000002'}, 'does not match'),
            ({'result_order': [2, 1, 3]}, 'does not match'),
            ({'fourth_corner_range_s': [37, 40]}, 'ordered within'),
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, expected):
                pin = write(self.output, dict(review, **overrides))
                add_winticket_review({}, {}, {}, allowed, self.root, self.output, pin)
        pin = write(self.output, review)
        facts, corners, pins = {}, {}, {}
        key = add_winticket_review(facts, corners, pins, allowed, self.root, self.output, pin)
        self.assertEqual(facts, {key: ('000001', 1, 0)})
        self.assertEqual(corners, {key: (2,)})
        self.assertEqual(pins, {f'winticket-review-{RACE}': pin})
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            add_winticket_review(facts, corners, pins, allowed, self.root, self.output, pin)

    def test_training_refresh_reads_only_pinned_reviews_in_its_fit_period(self):
        from scripts.keirin_dt_r1_race_history_study import collect_review_requests

        inbox = self.root / 'reviews'
        inbox.mkdir(mode=0o700)
        pins = {}
        for race, day in ((RACE, '2024-01-01'), ('20260101-73-01', '2026-01-01')):
            raw = json.dumps({'race_id': race, 'race_date': day}).encode()
            pin = sha256(raw).hexdigest()
            path = inbox / f'{pin}.json'
            path.write_bytes(raw)
            pins[day] = (path, pin)
        (inbox / '.review-in-progress').write_text('unpublished partial write')

        requests = collect_review_requests([pins['2024-01-01']], inbox, ('2024-01-01', '2025-12-31'))
        self.assertEqual(requests, [pins['2024-01-01']])
        pins['2024-01-01'][0].write_text('attempted revision')
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            collect_review_requests([], inbox, ('2024-01-01', '2025-12-31'))

    def test_movement_packets_extend_known_positions_without_admitting_future_rows(self):
        from scripts.keirin_dt_r1_race_history_study import MOVEMENT_INPUT_SCHEMA, indexed_movement_reviews

        inbox = self.root / 'movements'
        inbox.mkdir(mode=0o700)
        scope = ('2024-01-01', '2025-12-31')

        def store(*races):
            raw = json.dumps(dict(schema=MOVEMENT_INPUT_SCHEMA, races=races)).encode()
            pin = sha256(raw).hexdigest()
            (inbox / f'{pin}.json').write_bytes(raw)
            return pin

        known = dict(race_id='202401017301', day='2024-01-01', sources=[dict(url=URL, sha256='a' * 64)],
                     registrations={'1': '014550'}, positions={'FINAL_BACK': {'1': 1}}, contacts=[], responses=[])
        first = store(known, dict(known, race_id='202601017301', day='2026-01-01'))
        second = store(dict(known, positions={'FOURTH_CORNER': {'1': 3}}))
        rows, pins = indexed_movement_reviews(inbox, scope)
        self.assertEqual(set(rows), {known['race_id']})
        self.assertEqual(set(pins), {first, second})
        self.assertEqual(rows[known['race_id']]['positions'], {'FINAL_BACK': {'1': 1}, 'FOURTH_CORNER': {'1': 3}})
        store(dict(known, positions={'FINAL_BACK': {'1': 2}}))
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            indexed_movement_reviews(inbox, scope)

    def test_scheduled_training_cannot_drop_a_previous_review_or_refit_unchanged_inputs(self):
        from scripts.keirin_dt_r1_race_history_study import new_training_reviews

        prior = {'official-source.json': 'a' * 64, f'winticket-review-{RACE}': 'b' * 64}
        more = {**prior, 'winticket-review-20240101-35-03': 'c' * 64}
        self.assertEqual(new_training_reviews(prior, prior), ())
        self.assertEqual(new_training_reviews(more, prior), ('winticket-review-20240101-35-03',))
        with self.assertRaisesRegex(ValueError, 'prior verified replay'):
            new_training_reviews({}, prior)
        with self.assertRaisesRegex(ValueError, 'prior verified replay'):
            new_training_reviews({**more, f'winticket-review-{RACE}': 'd' * 64}, prior)
        with self.assertRaisesRegex(ValueError, 'prior verified replay'):
            new_training_reviews({**more, 'official-source.json': 'd' * 64}, prior)

    def test_interrupted_refresh_can_resume_without_overwriting_its_attempt(self):
        from scripts.keirin_dt_r1_race_history_study import REFRESH_FILES, reserve_refresh

        root = self.root / 'studies'
        manifest = {'test': 'paired model inputs'}
        outcome_pin = 'a' * 64
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            with reserve_refresh(root, manifest, outcome_pin) as (attempt, pin):
                (attempt / 'scratch').write_text('keep for diagnosis')
                with reserve_refresh(root, manifest, outcome_pin) as (busy, same_pin):
                    self.assertIsNone(busy)
                    self.assertEqual(same_pin, pin)
                raise RuntimeError('interrupted')
        self.assertTrue((attempt / 'scratch').is_file())
        with reserve_refresh(root, manifest, outcome_pin) as (retry, same_pin):
            self.assertNotEqual(retry, attempt)
            self.assertEqual(same_pin, pin)
            for name in REFRESH_FILES:
                artifact = retry / name
                artifact.parent.mkdir(exist_ok=True)
                artifact.write_bytes(b'verified')
            (retry / 'race-history-study-receipt.json').write_text(json.dumps({
                'refresh_manifest_sha256': pin, 'outcomes_sha256': outcome_pin,
                'study_files_sha256': {name: sha256(b'verified').hexdigest() for name in REFRESH_FILES},
            }))
        model = root / pin / 'dt-r1-replay-model.private.json'
        self.assertTrue(model.is_file())
        with reserve_refresh(root, manifest, outcome_pin) as (done, same_pin):
            self.assertIsNone(done)
            self.assertEqual(same_pin, pin)
        model.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'output digest mismatch'):
            with reserve_refresh(root, manifest, outcome_pin):
                self.fail('changed weights cannot be reported as scored')

    def test_following_and_archive_share_the_worker_limit_and_source_stop(self):
        with patch.object(analysis, 'run_archive_queue', side_effect=[
            {'status':'IN_PROGRESS', 'attempted':1}, {'status':'IN_PROGRESS', 'attempted':1},
        ]) as inspect:
            report = analysis.run_scheduled_queue(self.approval, self.root, following_approval=self.rights,
                                                  limit=2, executable=None)
        self.assertEqual(report['following']['attempted'],1)
        self.assertEqual([(call.args[1].name,call.kwargs['limit']) for call in inspect.call_args_list],
                         [(analysis.FOLLOWING,2),(self.root.name,1)])
        self.assertEqual(analysis.source_stop_marker(self.root/analysis.FOLLOWING),
                         analysis.source_stop_marker(self.root))
        with patch.object(analysis, 'run_archive_queue', return_value={'status':'SOURCE_REFUSED','attempted':1}) as inspect:
            report = analysis.run_scheduled_queue(self.approval, self.root, following_approval=self.rights,
                                                  limit=2, executable=None)
        self.assertEqual(report['status'],'SOURCE_REFUSED')
        inspect.assert_called_once()
        with patch.object(analysis, 'run_archive_queue', side_effect=[
            RuntimeError('fixture missing private receipt'), {'status':'IN_PROGRESS', 'attempted':1},
        ]) as inspect:
            report = analysis.run_scheduled_queue(self.approval, self.root, following_approval=self.rights,
                                                  limit=2, executable=None)
        self.assertEqual(report['following']['status'], 'FOLLOWING_REPLAY_ERROR')
        self.assertEqual(inspect.call_args_list[1].kwargs['limit'],1)

    def test_transient_replay_failure_waits_and_retries_without_touching_protected_media(self):
        self.approve()
        allowed = source.load_source_approval(self.approval, continuous=False, analysis_only=True)
        queue = self.root/'replay-queue.jsonl'
        other = '20240101-73-02'
        other_url = URL.rsplit('/',1)[0] + '/2'
        queue.write_text(''.join(json.dumps(dict(race_id=race, race_detail_url=url, status='RESULT_URL_LINKED',
                                                  calendar_race=True))+'\n'
                                 for race,url in ((RACE,URL),(other,other_url))))
        target = self.root/'replay-analysis'
        target.mkdir(mode=0o700)
        failed = target/f'{RACE}.json'
        blocked = target/f'{other}.json'
        expired = (datetime.now(timezone.utc)-timedelta(hours=7)).isoformat()
        blocked.write_text(json.dumps(dict(analysis._receipt(allowed, other, other_url), status='REPLAY_UNAVAILABLE',
                                           reason='protected player', observed_at_utc=expired)))
        protected_bytes = blocked.read_bytes()
        transient = dict(analysis._receipt(allowed, RACE, URL), status='REPLAY_UNAVAILABLE',
                         reason='ordinary player timeout', sampling_method=analysis.ARCHIVE_SAMPLING_METHOD)
        failed.write_text(json.dumps(transient))
        with patch.object(analysis, '_run_archive_clip', side_effect=inline_replay), \
                patch.object(analysis, 'observe', side_effect=source.PlayerUnavailable(transient['reason'])) as observed:
            current = analysis.run_archive_queue(self.approval,self.root)
            self.assertEqual(current['status'],'WAITING_FOR_REPLAY_RETRY')
            self.assertEqual(current['attempted'],0)
            failed.write_text(json.dumps(dict(transient, observed_at_utc=expired)))
            old = failed.read_bytes()
            due = analysis.run_archive_queue(self.approval,self.root)
        self.assertEqual(due['retried'],1)
        self.assertEqual(due['held_unavailable'],1)
        self.assertEqual(blocked.read_bytes(),protected_bytes)
        self.assertEqual((target/'attempts'/f'{RACE}.{sha256(old).hexdigest()}.json').read_bytes(),old)
        observed.assert_called_once()

    def test_archive_worker_shares_http_refusal_and_keeps_protected_content_in_review_lane(self):
        self.approve()
        for directory, reason, shared in (('rate-limit', 'source HTTP 429', True),
                                          ('protected', 'protected player', False)):
            with self.subTest(reason=reason):
                private = self.root / directory
                private.mkdir(mode=0o700)
                stop = private / 'observed-results' / 'source-stop.json'
                (private / 'replay-queue.jsonl').write_text(json.dumps({
                    'race_id': RACE, 'race_detail_url': URL, 'status': 'RESULT_URL_LINKED', 'calendar_race': True,
                }) + '\n')
                with patch.object(analysis, '_run_archive_clip', side_effect=inline_replay), \
                        patch.object(analysis, 'observe', side_effect=source.AccessDenied(reason)) as observe:
                    refused = analysis.run_archive_queue(self.approval, private, limit=2)
                    repeated = analysis.run_archive_queue(self.approval, private, limit=2)
                expected = 'SOURCE_REFUSED' if shared else 'QUEUE_REVIEW_REQUIRED'
                self.assertEqual(refused['status'], expected)
                self.assertEqual(repeated['status'], expected)
                self.assertEqual(stop.exists(), shared)
                if shared:
                    self.assertEqual(json.loads(stop.read_bytes())['reason'], reason)
                else:
                    self.assertEqual(refused['unavailable'], 1)
                    self.assertEqual(repeated['held_unavailable'], 1)
                observe.assert_called_once()
