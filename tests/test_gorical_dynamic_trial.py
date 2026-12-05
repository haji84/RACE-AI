from copy import deepcopy
from dataclasses import replace
from datetime import datetime
import unittest
from unittest.mock import patch

import numpy as np

from race_ai.gorical import dynamic_trial as dynamic, model
from race_ai.gorical.freeze import _check_forecast
from race_ai.gorical.replay import seed_for
from research.chatgpt_dt_r1.policy import digest
from tests.test_gorical_model import card, completed


CONFIG = model.SimulationConfig(trials=512, max_trials=512)


def fixture_race():
    race = card()
    race.update(race_id='202610088611', inputs_as_of='2026-10-08T00:45:00+00:00')
    return race


def fixture_review():
    return dict(schema='GORICAL_DYNAMIC_LATERAL_REVIEW_V1', phase_window='AFTER_FINAL_BACK',
                measurement='NATIVE_VIDEO_LANE_AND_LONGITUDINAL_GAP',
                source_sha256='a' * 64, review_sha256='b' * 64, rights_sha256='c' * 64,
                approved_at='2026-10-07T10:00:00+00:00', measured_transitions=4)


def forecast(race, review=None, *, cfg=CONFIG):
    out = dynamic.predict_dynamic_challenger(race, [completed()], seed=seed_for(race['race_id']),
                                             config=cfg, review=review)
    out['simulation'].pop('elapsed_seconds')
    return out


class DynamicTrialTests(unittest.TestCase):
    def test_relative_clearance_only_blocks_a_neighbor_on_a_closing_course(self):
        distance = np.array([[10., 13., 7., 10.]])
        speed = np.array([[15., 8., 22., 15.]])
        lane = np.array([[0, 1, 1, 0]])
        target_lane = np.array([[1, 0, 0, 0]])
        gap = distance[:, None, :] - distance[:, :, None]
        self.assertEqual(dynamic.closing_lane_conflict(gap, speed, lane, target_lane, clearance_m=2.05).tolist(),
                         [[True, True, True, False]])
        self.assertFalse(dynamic.closing_lane_conflict(gap, np.full_like(speed, 15.), lane, target_lane,
                                                       clearance_m=2.05)[0, 0])

    def test_no_approved_direct_measurements_preserves_the_champion_forecast(self):
        race, review = fixture_race(), fixture_review()
        baseline = model.predict(race, [completed()], seed=seed_for(race['race_id']), config=CONFIG)
        baseline['simulation'].pop('elapsed_seconds')
        self.assertEqual(forecast(race), baseline)
        self.assertEqual(forecast(race, review), baseline)
        with patch.object(dynamic, '_APPROVED_REVIEW_DIGESTS', {digest(review)}):
            future = dict(review, approved_at=race['inputs_as_of'])
            with patch.object(dynamic, '_APPROVED_REVIEW_DIGESTS', {digest(future)}):
                self.assertEqual(forecast(race, future), baseline)
            unknown = dict(review, measurement='OFFICIAL_HALF_LAP')
            with patch.object(dynamic, '_APPROVED_REVIEW_DIGESTS', {digest(unknown)}):
                self.assertEqual(forecast(race, unknown), baseline)
            self.assertEqual(forecast(race, dict(review, measured_transitions=True)), baseline)
            self.assertEqual(forecast(race, dict(review, rights_sha256='d' * 64)), baseline)

    def test_late_legal_action_and_finish_change_but_pre_back_draws_do_not(self):
        race, review = fixture_race(), fixture_review()
        baseline = forecast(race)
        with patch.object(dynamic, '_APPROVED_REVIEW_DIGESTS', {digest(review)}):
            candidate = forecast(race, review)
            self.assertEqual(forecast(race, deepcopy(review)), candidate)
            with self.assertRaisesRegex(ValueError, 'DYNAMIC_REQUIRES'):
                forecast(race, review, cfg=replace(CONFIG, max_trials=640, tolerance=.01))
        self.assertEqual(candidate['schema'], dynamic.DYNAMIC_SCHEMA)
        self.assertEqual(candidate['model_version'], dynamic.DYNAMIC_VERSION)
        self.assertEqual(candidate['training_sha256'], baseline['training_sha256'])
        self.assertNotEqual(candidate['input_sha256'], baseline['input_sha256'])
        self.assertGreater(candidate['coverage']['dynamic_lateral_actions_deferred'], 0)
        self.assertGreaterEqual(candidate['coverage']['dynamic_lateral_actions_considered'],
                                candidate['coverage']['dynamic_lateral_actions_deferred'])
        for phase in model.PHASES[:4]:
            self.assertEqual(candidate['phases'][phase], baseline['phases'][phase])
        self.assertNotEqual(candidate['phases']['GOAL']['action_share'], baseline['phases']['GOAL']['action_share'])
        self.assertNotEqual(candidate['trifecta'], baseline['trifecta'])
        self.assertAlmostEqual(sum(candidate['trifecta'].values()), 1)
        with self.assertRaisesRegex(ValueError, 'FORECAST_IDENTITY'):
            _check_forecast(candidate, race_id=race['race_id'], cutoff=datetime.fromisoformat(race['cutoff_at']),
                            at=datetime.fromisoformat(race['inputs_as_of']))


if __name__ == '__main__':
    unittest.main()
