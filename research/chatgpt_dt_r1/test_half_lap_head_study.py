"""The half-lap label binds the whole field and stays out of inference."""

from unittest import TestCase

import numpy as np

from research.chatgpt_dt_r1 import half_lap_head_study as study
from research.chatgpt_dt_r1.features import FEATURE_INDEX
from research.chatgpt_dt_r1.test_back_auxiliary_prospective import _card


class HalfLapHeadStudyTests(TestCase):
    def test_uses_only_a_complete_aligned_half_lap_field(self):
        sample = dict(riders=[{'car': car} for car in (5, 2, 1, 3)], result_rows=[
            dict(car=1, rank=1, half_lap_seconds=11., final_lap_seconds=21.),
            dict(car=2, rank=2, half_lap_seconds=12., final_lap_seconds=22.),
            dict(car=3, rank=3, half_lap_seconds=13., final_lap_seconds=23.),
            dict(car=5, rank=4, half_lap_seconds=12., final_lap_seconds=24.)])
        np.testing.assert_array_equal(study.half_lap_labels(sample), [0., 0., -1., 1.])
        sample['result_rows'][0]['incident'] = True
        self.assertIsNone(study.half_lap_labels(sample))
        sample['result_rows'][0]['incident'] = False
        sample['result_rows'][0]['half_lap_seconds'] = None
        self.assertIsNone(study.half_lap_labels(sample))
        sample['result_rows'][0]['half_lap_seconds'] = 11.
        sample['result_rows'][0]['car'] = 9
        self.assertIsNone(study.half_lap_labels(sample))

    def test_recent_mean_uses_current_field_center_and_explicit_missing_state(self):
        row = _card()
        row['features'][:, FEATURE_INDEX['history_half_lap_mean']] = np.array([10., 12., 14., 4.]) / 20
        row['features'][:, FEATURE_INDEX['history_half_lap_missing']] = [0, 0, 0, 1]
        np.testing.assert_allclose(study.past_timing(row), [-2., 0., 2., 0.])
        row['features'][:, FEATURE_INDEX['history_half_lap_missing']] = 1
        self.assertFalse(study.past_timing(row).any())
