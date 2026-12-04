from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from race_ai.gorical import checkpoint_annotations
from race_ai.gorical.first_home_evaluation import evaluate_trial, load_observations
from race_ai.gorical.first_home_trial import SCHEMA as TRIAL_SCHEMA
from race_ai.gorical.model import MODEL_VERSION, PROGRAMMED_MOTION_VERSION, SimulationConfig
from research.chatgpt_dt_r1.policy import digest


DAY = '2026-12-05'
RACE = '202612058401'
CUTOFF = DAY + 'T02:00:00+00:00'
AT = datetime.fromisoformat(DAY + 'T03:30:00+00:00')
VIDEO_SHA = 'b' * 64


def _case():
    config = SimulationConfig()
    baseline = dict(model_version=MODEL_VERSION, config=config.forecast_config(),
                    simulation={'trials': config.trials}, input_sha256='1' * 64,
                    marginals={str(car): {} for car in (1, 2, 3)})
    original = {'race_id': RACE, 'evidence_sha256': 'a' * 64}
    trial = dict(schema=TRIAL_SCHEMA, checkpoint='FIRST_HOME_CROSSING', model_version=PROGRAMMED_MOTION_VERSION,
                 baseline_forecast_sha256=digest(baseline), source_record_sha256=digest(original),
                 distance_source_sha256='2' * 64, official_origin_sha256='3' * 64, input_sha256='4' * 64,
                 programmed_distance={'distance_m': 1225, 'laps': 3}, geometry={'lap_m': 400, 'straight_m': 50},
                 distance_to_crossing_m=425.0, prediction_at=DAY + 'T01:42:00+00:00',
                 leader={'1': 0.1, '2': 0.8, '3': 0.1})
    trial['trial_sha256'] = digest(trial)
    payload = dict(day_jst=DAY, race_id=RACE, cutoff_at=CUTOFF, input_at=DAY + 'T01:40:00+00:00',
                   source_read_at=DAY + 'T01:41:00+00:00', seal_started_at=DAY + 'T01:43:00+00:00',
                   source_record_sha256=digest(original), forecast=baseline, forecast_sha256=digest(baseline),
                   first_home_trial=trial)
    proof = dict(first_home_trial_sha256=trial['trial_sha256'], latest_server_evidence_at=DAY + 'T01:44:59Z')
    truth = {'finish': [1, 3, 2]}
    result = dict(race_id=RACE, day=DAY, cutoff_at=CUTOFF, result_at=DAY + 'T02:20:00Z',
                  source_original_evidence_sha256=original['evidence_sha256'], result_revision_evidence_sha256='c' * 64,
                  riders=[dict(car=car, official_registration_id=f'10000{car}') for car in (1, 2, 3)])
    observation = dict(race_id=RACE, cutoff_at=CUTOFF, phase='FIRST_HOME_CROSSING', source='reviewed_video',
                       official_original_sha256=original['evidence_sha256'], result_revision_sha256='c' * 64,
                       car=2, registration_id='100002', observed_at=DAY + 'T02:05:00Z',
                       reviewed_at=DAY + 'T03:00:00Z', source_url='fixture:approved-video',
                       source_sha256=VIDEO_SHA, review_sha256='d' * 64)
    return payload, proof, (truth, result, original), observation


class GoricalFirstHomeEvaluationTests(unittest.TestCase):
    def test_bounded_review_packet_requires_both_approvals_and_unique_same_day_rows(self):
        _, _, _, row = _case()
        with TemporaryDirectory() as tmp:
            self.assertEqual(load_observations(tmp, DAY, as_of=AT), (None, ()))
            path = Path(tmp) / 'docs/evidence/gorical-611/first-home' / f'{DAY}.observations.json'
            path.parent.mkdir(parents=True)

            def write(rows):
                packet = dict(schema='GORICAL_FIRST_HOME_OBSERVATIONS_V1', day_jst=DAY,
                              frozen_at=DAY + 'T03:01:00Z', annotations=rows)
                packet['evidence_sha256'] = digest(packet)
                path.write_text(json.dumps(packet), encoding='utf-8')
                return packet['evidence_sha256']

            witness = write([row])
            with self.assertRaises(ValueError):
                load_observations(tmp, DAY, as_of=AT)
            with patch.object(checkpoint_annotations, '_REVIEWED_PACKET_DIGESTS', {witness}):
                with self.assertRaises(ValueError):
                    load_observations(tmp, DAY, as_of=AT)
            with patch.object(checkpoint_annotations, '_APPROVED_VIDEO_DERIVATIVES', {VIDEO_SHA}):
                with patch.object(checkpoint_annotations, '_REVIEWED_PACKET_DIGESTS', {witness}):
                    self.assertEqual(load_observations(tmp, DAY, as_of=AT), (witness, (row,)))
                    with self.assertRaises(ValueError):
                        load_observations(tmp, DAY, as_of=datetime.fromisoformat(DAY + 'T03:00:59+00:00'))
                for rows in ([row, row], [dict(row, race_id='202612048401')], [dict(row, phase='INITIAL')],
                             [dict(row, source='editorial_explicit')]):
                    with patch.object(checkpoint_annotations, '_REVIEWED_PACKET_DIGESTS', {write(rows)}):
                        with self.assertRaises(ValueError):
                            load_observations(tmp, DAY, as_of=AT)

    @patch.object(checkpoint_annotations, '_APPROVED_VIDEO_DERIVATIVES', {VIDEO_SHA})
    def test_independent_before_t15_and_result_revision_bind_candidate_to_reviewed_crossing(self):
        payload, proof, admitted, observation = _case()
        state, pair = evaluate_trial(payload, proof, admitted, observation, at=AT)
        self.assertEqual(state, 'scored')
        current, uniform = pair
        self.assertEqual(current['hit1'], 1)
        self.assertEqual(uniform['hit1'], 0)
        self.assertLess(current['log_loss'], uniform['log_loss'])
        self.assertEqual(evaluate_trial(payload, proof, None, observation, at=AT), ('result_pending', None))
        self.assertEqual(evaluate_trial(payload, proof, admitted, None, at=AT), ('observation_missing', None))
        for invalid in ({}, dict(proof, first_home_trial_sha256='f' * 64),
                        dict(proof, latest_server_evidence_at=DAY + 'T01:45:00Z'),
                        dict(proof, latest_server_evidence_at=DAY + 'T01:45:00.000001Z'),
                        dict(proof, latest_server_evidence_at=DAY + 'T01:42:59Z')):
            self.assertEqual(evaluate_trial(payload, invalid, admitted, observation, at=AT), ('trial_unverified', None))
        for changed in (dict(registration_id='100001'), dict(official_original_sha256='f' * 64),
                        dict(result_revision_sha256='f' * 64), dict(cutoff_at=DAY + 'T02:01:00Z'),
                        dict(reviewed_at=DAY + 'T03:31:00Z'), dict(phase='INITIAL')):
            self.assertEqual(evaluate_trial(payload, proof, admitted, dict(observation, **changed), at=AT),
                             ('observation_held', None))
        truth, result, original = admitted
        self.assertEqual(evaluate_trial(payload, proof, (truth, dict(result, result_at=AT.isoformat()), original),
                                        observation, at=AT), ('result_pending', None))

    @patch.object(checkpoint_annotations, '_APPROVED_VIDEO_DERIVATIVES', {VIDEO_SHA})
    def test_missing_malformed_trial_and_changed_result_field_hold(self):
        payload, proof, admitted, observation = _case()
        missing = {k: v for k, v in payload.items() if k != 'first_home_trial'}
        bad = deepcopy(payload)
        bad['first_home_trial']['leader']['2'] = 0.6
        for invalid in (missing, bad):
            self.assertEqual(evaluate_trial(invalid, proof, admitted, observation, at=AT), ('trial_unverified', None))
        truth, result, original = admitted
        altered = (dict(truth, finish=[1, 2]), result, original)
        self.assertEqual(evaluate_trial(payload, proof, altered, observation, at=AT), ('observation_held', None))
