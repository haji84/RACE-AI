"""Regression checks for a whole-lap observation with frame uncertainty."""

from copy import deepcopy
from unittest import TestCase

from race_ai.gorical import komatsushima_video as video
from race_ai.gorical.komatsushima_video import _lap_interval, _score_interval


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
