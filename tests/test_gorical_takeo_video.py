from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from race_ai.gorical import takeo_video
from research.chatgpt_dt_r1.policy import digest
from scripts import keirin_gorical


class TakeoVideoAuditTests(unittest.TestCase):
    def run_audit(self, *, input_available=True, video_bib='3', invalid_final_lap=False):
        index = {'originals': {takeo_video.RACE: {
                    'cutoff_at': '2026-11-25T08:47:00+09:00',
                    'evidence_sha256': takeo_video.ORIGINAL_SHA,
                }},
                 'results': {takeo_video.RACE: [{
                     'evidence_sha256': takeo_video.RESULT_SHA,
                     'observed_at': '2026-11-25T15:00:00+09:00',
                 }]}}
        store = SimpleNamespace(index=index, head=takeo_video.OFFICIAL_INDEX)
        source_card = {'race_id': takeo_video.RACE, 'context': {'venue': '84', 'meeting_day': 2},
                       'entrants': [{'number': car, 'rider_id': f'official:{car:06}'} for car in (1, 2, 3)]}
        inputs = SimpleNamespace(card=source_card, history=[{'prior': True}])
        half = {'mean_seconds': 12., 'p10_seconds': 11., 'p90_seconds': 13.}
        whole = {'mean_seconds': float('nan') if invalid_final_lap else 24.,
                 'p10_seconds': 22., 'p90_seconds': 26.}
        forecast = {'phases': {'GOAL': {'leader': {'1': .3, '2': .3, '3': .4}}},
                    'half_lap_times': {str(car): half for car in (1, 2, 3)},
                    'final_lap_times': {str(car): whole for car in (1, 2, 3)}}
        call_order = []

        def make_forecast(*args, **kwargs):
            call_order.append('forecast')
            return forecast

        def official_truth(*args, **kwargs):
            call_order.append('result')
            truth = {'finish': [3, 2, 1], 'back_leader': None, 'entrants': source_card['entrants']}
            timed = {'result_revision_evidence_sha256': takeo_video.RESULT_SHA,
                     'result_rows': [{'car': car, 'half_lap_seconds': 12.} for car in (1, 2, 3)]}
            return truth, timed, timed

        with (
            patch.object(takeo_video, '_video_observation',
                         return_value={'bib': video_bib, 'interval_ms': [69360, 69800]}),
            patch.object(takeo_video.records, 'RecordStore', return_value=store),
            patch.object(takeo_video.records, 'prefetch_original_sources'),
            patch.object(takeo_video, 'OfficialHistory'),
            patch.object(takeo_video, 'GitHubEvidenceClient'),
            patch.object(takeo_video, '_source_bundle', return_value=inputs,
                         side_effect=None if input_available else ValueError('historical input held')) as source,
            patch.object(takeo_video, '_result_truth', side_effect=official_truth),
            patch.object(takeo_video, 'predict', side_effect=make_forecast) as predict,
            patch.object(takeo_video, '_scores', return_value={}),
        ):
            report, metrics = takeo_video.audit_approved_takeo_video(Path('.'), takeo_video.OFFICIAL_INDEX, b'fixture')
        return report, metrics, source_card, source, predict, call_order

    def test_retro_geometry_is_isolated_and_video_pts_is_not_scored_as_race_time(self):
        report, metrics, card, source, predict, order = self.run_audit()
        simulated = predict.call_args.args[0]
        self.assertEqual(card['context'], {'venue': '84', 'meeting_day': 2})
        self.assertEqual(simulated['context']['lap_m'], 400)
        self.assertEqual(simulated['context']['meeting_day'], 2)
        self.assertEqual(source.call_args.kwargs['at'], '2026-11-24T23:32:00+00:00')
        self.assertEqual(order, ['forecast', 'result'])
        self.assertEqual(report['video_finish_matches_official'], 1)
        self.assertEqual(report['video_race_clock_pairs'], 0)
        self.assertEqual(report['genuine_pre_cutoff_gorical_forecasts'], 0)
        self.assertEqual(report['replayed_inputs'], 1)
        self.assertEqual(report['simulated_final_lap_starts'], 3)
        self.assertTrue(predict.call_args.kwargs['include_final_lap_times'])
        self.assertNotIn('goal_probability', report)
        self.assertNotIn('simulated_final_lap_times', report)
        self.assertEqual(metrics['goal_probability'], .4)
        self.assertEqual(metrics['simulated_final_lap_times']['3']['mean_seconds'], 24.)

    def test_missing_original_authentication_preserves_only_the_video_official_join(self):
        report, metrics, _, _, predict, order = self.run_audit(input_available=False)
        self.assertEqual(order, ['result'])
        predict.assert_not_called()
        self.assertEqual(report['state'], 'HELD_OFFICIAL_REPLAY_INPUT')
        self.assertEqual(report['video_finish_matches_official'], 1)
        self.assertEqual(report['replayed_inputs'], 0)
        self.assertNotIn('goal_probability', metrics)

    def test_an_invalid_simulated_lap_does_not_withdraw_official_split_verification(self):
        report, metrics, _, _, _, _ = self.run_audit(invalid_final_lap=True)
        self.assertEqual(report['state'], 'HELD_FINAL_LAP_TIMING_INCONSISTENT')
        self.assertEqual(report['official_half_lap_starts'], 3)
        self.assertEqual(report['simulated_final_lap_starts'], 0)
        self.assertEqual(metrics['official_half_lap']['coverage']['matched_rider_starts'], 3)
        self.assertNotIn('simulated_final_lap_times', metrics)

    def test_conflicting_video_bib_stays_held(self):
        report, metrics, _, _, _, _ = self.run_audit(video_bib='2')
        self.assertEqual(report['state'], 'HELD_VIDEO_OFFICIAL_FINISH_DISAGREEMENT')
        self.assertEqual(report['video_finish_matches_official'], 0)
        self.assertNotIn('goal_probability', metrics)


    def test_sealed_video_must_keep_the_same_official_race_and_real_frame_grid(self):
        observation = {
            'timeline': 'RETAINED_CLIP_PRESENTATION_TIMESTAMPS_FROM_ZERO',
            'goal': {'bib': '3', 'interval_ms': [69360, 69800],
                     'physical_observation': 'FIRST_VISIBLE_TRANSVERSE_LINE_CROSSING_IN_FINISH_SHOT'},
        }
        reference = dict(race_id=takeo_video.RACE, official_archive=takeo_video.OFFICIAL_INDEX,
                         official_original_sha256=takeo_video.ORIGINAL_SHA,
                         official_result_sha256=takeo_video.RESULT_SHA)
        safe = dict(schema='GORICAL_APPROVED_VIDEO_CLOCK_V1', day_jst=takeo_video.DAY,
                    scope='CLIP_RELATIVE_GOAL_OBSERVATION_AND_BROADCAST_GRAPHICS',
                    independent_reviews=2, physical_crossing_observations=1)
        packet = dict(safe_report=safe, reference=reference, observations=observation)
        fake_cipher = b'only used by the test'
        with (
            patch.object(takeo_video.records, '_check_archive_commit') as check_archive,
            patch.object(takeo_video.archive, 'read_blob_bytes', return_value=fake_cipher),
            patch.object(takeo_video.codec, 'decrypt_evidence', return_value=packet),
            patch.object(takeo_video, 'VIDEO_CIPHER_SHA', sha256(fake_cipher).hexdigest()),
        ):
            safe.update(reference_sha256=digest(reference), observations_sha256=digest(observation))
            self.assertEqual(takeo_video._video_observation(Path('.'), b'fixture')['bib'], '3')
            check_archive.assert_called_once_with(Path('.'), takeo_video.VIDEO_ARCHIVE)
            reference['race_id'] = '202611258402'
            safe['reference_sha256'] = digest(reference)
            with self.assertRaisesRegex(ValueError, 'OBSERVATION_BINDING'):
                takeo_video._video_observation(Path('.'), b'fixture')
            reference['race_id'] = takeo_video.RACE
            safe['reference_sha256'] = digest(reference)
            observation['goal']['interval_ms'] = [69361, 69800]
            safe['observations_sha256'] = digest(observation)
            with self.assertRaisesRegex(ValueError, 'FINISH_INTERVAL'):
                takeo_video._video_observation(Path('.'), b'fixture')


    def test_archive_cli_keeps_exact_score_and_video_window_in_owner_cipher_only(self):
        report = {'schema': takeo_video.SCHEMA, 'state': 'SCORED_RETROSPECTIVE', 'official_half_lap_starts': 6}
        metrics = {'goal_video_interval_ms': [69360, 69800], 'goal_probability': .48}
        cipher = b'owner envelope'
        with (
            TemporaryDirectory() as tmp,
            patch.dict(os.environ, {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture'}),
            patch.object(takeo_video, 'audit_approved_takeo_video', return_value=(report.copy(), metrics)),
            patch('race_ai.gorical.score_privacy.seal_score_metrics', return_value=cipher) as seal,
            redirect_stdout(StringIO()) as output,
        ):
            path = Path(tmp) / 'metrics.sealed.json'
            code = keirin_gorical.main(['takeo-video-audit', '--repo', '.', '--day', takeo_video.DAY,
                                        '--index-commit', takeo_video.OFFICIAL_INDEX,
                                        '--sealed-metrics', str(path)])
            self.assertEqual(code, 0)
            self.assertEqual(path.read_bytes(), cipher)
            public = json.loads(output.getvalue())
            self.assertEqual(public['evidence_sha256'], digest(report))
            self.assertEqual(public['metrics_cipher_sha256'], sha256(cipher).hexdigest())
            self.assertFalse(metrics.keys() & public.keys())
            self.assertEqual(seal.call_args.kwargs['metrics'], metrics)


if __name__ == '__main__':
    unittest.main()
