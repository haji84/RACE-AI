"""Regression checks for a whole-lap observation with frame uncertainty."""

from copy import deepcopy
from unittest import TestCase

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
