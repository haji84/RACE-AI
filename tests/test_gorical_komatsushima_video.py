"""Regression checks for a whole-lap observation with frame uncertainty."""

from copy import deepcopy
from hashlib import sha256
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import komatsushima_video as video
from race_ai.gorical.komatsushima_video import _lap_interval, _score_interval
from research.chatgpt_dt_r1 import official_phase_source_audit as phase_source
from research.chatgpt_dt_r1.policy import clock
from tests.test_keirin_official_sp_receipt import html


class KomatsushimaVideoClockTests(TestCase):
    def setUp(self):
        self.observed = dict(
            timeline='CONTINUOUS_NATIVE_VIDEO_PRESENTATION_TIMESTAMPS',
            time_base=[1, 30000], pts_step=1001, frame_count=2668,
            crossing_kind='FRONT_WHEEL_AT_SAME_PAINTED_FINISH_BAND',
            line_reference='WHITE_EDGED_PINK_TRANSVERSE_BAND_BETWEEN_MATCHING_RED_POSTS_AT_KOMATSUSHIMA',
            reviewers=[dict(reviewer='lead', bib='1', final_home_frames=[1522, 1525], goal_frames=[2279, 2283]),
                       dict(reviewer='independent', bib='1', final_home_frames=[1522, 1524], goal_frames=[2279, 2281])],
            brackets=dict(final_home_frames=[1522, 1525], goal_frames=[2279, 2283]),
            continuity=dict(frames=[1522, 2283], composition_cuts=0, duplicate_frames=0,
                            panning_pole_frames=[1917, 1923], frames_sha256='d'*64),
            endpoint_frame_sha256={str(frame): f'{frame:064x}' for frame in (1522, 1524, 1525, 2279, 2281, 2283)},
        )

    def test_interval_keeps_both_reviews_and_native_frame_uncertainty(self):
        lo, hi = _lap_interval(self.observed)
        self.assertAlmostEqual(lo, (2279 - 1525) * 1001 / 30000)
        self.assertAlmostEqual(hi, (2283 - 1522) * 1001 / 30000)
        for changed in ('reviewer', 'bib', 'cuts', 'bracket'):
            with self.subTest(changed=changed):
                broken = deepcopy(self.observed)
                if changed == 'reviewer':
                    broken['reviewers'][1]['reviewer'] = 'lead'
                elif changed == 'bib':
                    broken['reviewers'][1]['bib'] = '5'
                elif changed == 'cuts':
                    broken['continuity']['composition_cuts'] = 1
                else:
                    broken['brackets']['goal_frames'][1] = 2281
                with self.assertRaises(ValueError):
                    _lap_interval(broken)

    def test_score_distinguishes_mean_error_from_predictive_interval_overlap(self):
        result = _score_interval((25.25, 25.75), dict(mean_seconds=26, p10_seconds=25.5, p90_seconds=26.5))
        self.assertEqual(result['absolute_mean_error_bounds_seconds'], [0.25, 0.75])
        self.assertEqual(result['predictive_80pct_relation'], 'PARTIAL_OVERLAP')
        exact = _score_interval((25.25, 25.75), dict(mean_seconds=25.5, p10_seconds=24., p90_seconds=26.0))
        self.assertEqual(exact['absolute_mean_error_bounds_seconds'], [0., 0.25])
        self.assertEqual(exact['predictive_80pct_relation'], 'CONTAINS_OBSERVED_INTERVAL')

    def _field(self):
        return dict(self.observed, reviewers=['motion', 'independent'],
                    crossings={'2': dict(final_home_frames=[[100, 103], [102, 104]],
                                         goal_frames=[[800, 803], [801, 804]]),
                               '5': dict(final_home_frames=[[120, 123], [121, 124]])},
                    continuity=dict(frames=[100, 810], composition_cuts=0, duplicate_frames=0,
                                    frames_sha256='d'*64),
                    endpoint_frame_sha256={str(frame): f'{frame:064x}' for frame in
                                           (100, 102, 103, 104, 120, 121, 123, 124, 800, 801, 803, 804)})

    def test_field_keeps_independent_union_and_does_not_infer_an_unseen_goal(self):
        brackets = video._field_crossings(self._field(), [108, 110], [807, 810], {'1', '2', '5'})
        self.assertEqual(brackets['2'], dict(final_home_frames=[100, 104], goal_frames=[800, 804]))
        self.assertEqual(brackets['5'], dict(final_home_frames=[120, 124]))
        self.assertEqual(video._home_leader(brackets, {'1', '2', '5'}), '2')
        self.assertIsNone(video._home_leader(brackets, {'1', '2', '5', '7'}))
        brackets['1']['final_home_frames'] = [102, 106]
        self.assertIsNone(video._home_leader(brackets, {'1', '2', '5'}))

    def test_field_rejects_disjoint_reviews_and_unbound_frame_evidence(self):
        changed = self._field()
        changed['crossings']['2']['goal_frames'][1] = [805, 806]
        with self.assertRaisesRegex(ValueError, 'REVIEW_DISAGREEMENT'):
            video._field_crossings(changed, [108, 110], [807, 810], {'1', '2', '5'})
        changed = self._field()
        changed['endpoint_frame_sha256'].pop('104')
        with self.assertRaisesRegex(ValueError, 'FRAME_EVIDENCE_BINDING'):
            video._field_crossings(changed, [108, 110], [807, 810], {'1', '2', '5'})

    def test_approved_source_reads_only_the_recorded_race_revision_and_available_archive(self):
        original = {'evidence_sha256': video.ORIGINAL_SHA}
        result = dict(race_id=video.RACE, cutoff_at='2026-11-26T08:47:00+09:00',
                      result_revision_evidence_sha256=video.RESULT_SHA,
                      riders=[dict(car=1, official_registration_id='100001'),
                              dict(car=2, official_registration_id='100002')],
                      result_rows=[dict(car=1, status='FINISHED'), dict(car=2, status='FALL_DNF')])
        at = clock(video.FIELD_REVIEW_VERIFIED_AT)
        brackets = {car: {video.HOME: [100, 105], video.GOAL: [850, 855]} for car in ('1', '2')}
        with (patch.object(video.archive, '_cmd', return_value=(1, '')) as ancestor,
              patch.object(video, '_verified_observations', return_value=((24., 25.), brackets['1'])) as primary,
              patch.object(video, '_verified_field_observations', return_value=brackets)):
            self.assertIsNone(video.read_approved_lap_review('.', 'a'*40, b'key', original,
                                                             result | {'race_id': '202611267302'}, at))
            self.assertIsNone(video.read_approved_lap_review('.', 'a'*40, b'key', original, result,
                                                             clock('2026-12-03T07:45:49Z')))
            self.assertIsNone(video.read_approved_lap_review('.', 'a'*40, b'key', original, result, at))
            with self.assertRaisesRegex(ValueError, 'OFFICIAL_REVISION_CHANGED'):
                video.read_approved_lap_review('.', 'a'*40, b'key', original,
                                               result | {'result_revision_evidence_sha256': 'f'*64}, at)
            primary.assert_not_called()
            ancestor.return_value = (0, '')
            review, _, _ = video.read_approved_lap_review('.', 'a'*40, b'key', original, result, at)
        self.assertEqual(review['intervals'], {'final': {'1': ('100001', (745 * 1001 / 30000,
                                                                          755 * 1001 / 30000))}})
        self.assertEqual(review['result_revision_sha256'], video.RESULT_SHA)
        self.assertEqual(review['available_at'], video.FIELD_REVIEW_VERIFIED_AT)

    def test_official_clock_preserves_native_precision_and_checks_source_and_roster(self):
        starters = [dict(car=car, registration_id=f'99000{car}') for car in (1, 2, 3, 4)]
        displays = ['12.4', '１２．４０', '12', '12.4']
        rows = [dict(syaban=str(rider['car']), sensyuRegistNo=rider['registration_id'],
                     tyaku=str(rider['car']) if rider['car'] < 4 else '',
                     kojinStateItemSubData=[] if rider['car'] < 4 else [{'kojinState': '落車棄権'}], agari=display)
                for rider, display in zip(starters, displays, strict=True)]
        with_renderer = b'<script src="/sp/static/js/SJ0326_v.js"></script></body>'
        raw = html({'SJ0326': dict(resultCd=0, tyakujyunItemSubData=rows)}).replace(b'</body>', with_renderer)
        finishes = [dict(rider, status='FINISHED', place=rider['car']) for rider in starters[:3]]
        finishes.append(dict(starters[3], status='FALL_DNF', place=None))
        final = dict(source_sha256=sha256(raw).hexdigest(), finishes=finishes, starters=starters)

        self.assertEqual(phase_source.verified_half_lap_measurements(raw, final),
                         {1: (12.4, 0.1), 2: (12.4, 0.01), 3: (12.0, 1.0)})
        self.assertEqual(phase_source.verified_half_laps(raw, final), {1: 12.4, 2: 12.4, 3: 12.0})
        different_roster = [dict(starters[0], registration_id='900001'), *starters[1:]]
        self.assertEqual(phase_source.verified_half_lap_measurements(raw, dict(final, starters=different_roster)), {})
        self.assertEqual(phase_source.verified_half_lap_measurements(raw+b' ', final), {})

    def test_same_rider_segments_propagate_clock_width_and_hold_inadmissible_pairs(self):
        intervals = dict.fromkeys(('1', '2', '3', '4', '5'), (25.0, 25.25))
        official = {'1': (12.0, 0.1), '2': (12.0, 0.01), '3': (25.1, 0.1), '4': (12.0, 0.1)}
        early = {'1': dict(mean_seconds=14.0, p10_seconds=13.8, p90_seconds=14.2),
                 '2': dict(mean_seconds=13.0, p10_seconds=12.9, p90_seconds=13.4)}
        late = {'1': dict(mean_seconds=12.1, p10_seconds=11.7, p90_seconds=12.3),
                '2': dict(mean_seconds=12.0, p10_seconds=11.8, p90_seconds=12.2)}

        diagnostic = video._score_lap_segments(intervals, {'1', '2', '3', '5'}, official, early, late)
        self.assertEqual(diagnostic['held'],
                         {'3': 'INCONSISTENT_CLOCKS', '4': 'NON_FINISHED', '5': 'OFFICIAL_AGARI_UNAVAILABLE'})
        self.assertEqual(diagnostic['inference'], 'VIDEO_LAP_MINUS_OFFICIAL_AGARI')
        first = diagnostic['paired']['1']
        bounds = first['final_home_to_back']['observed_interval_seconds']
        self.assertAlmostEqual(bounds[0], 12.9)
        self.assertAlmostEqual(bounds[1], 13.35)
        self.assertEqual(first['final_back_to_goal']['observed_interval_seconds'], [11.9, 12.1])
        self.assertEqual(first['larger_absolute_mean_error'], 'FINAL_HOME_TO_BACK')
        second = diagnostic['paired']['2']
        self.assertEqual(second['larger_absolute_mean_error'], 'UNRESOLVED')
        self.assertAlmostEqual(diagnostic['mae_bounds_seconds']['final_home_to_back'][0], 0.325)

    def test_touching_error_intervals_do_not_attribute_the_larger_error(self):
        early = {'1': dict(mean_seconds=12.6, p10_seconds=12.5, p90_seconds=12.7)}
        late = {'1': dict(mean_seconds=12.3, p10_seconds=12.2, p90_seconds=12.4)}
        diagnostic = video._score_lap_segments({'1': (25.1, 25.3)}, {'1'}, {'1': (12.3, 0.1)}, early, late)
        self.assertEqual(diagnostic['paired']['1']['larger_absolute_mean_error'], 'UNRESOLVED')
