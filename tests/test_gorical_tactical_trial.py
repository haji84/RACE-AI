from copy import deepcopy
import unittest
from unittest.mock import patch

from research.chatgpt_dt_r1.policy import digest
from race_ai.gorical import model, tactical_trial
from tests.test_gorical_model import card, completed


def _fixtures():
    history, observations = [], []
    for date in range(2, 8):
        day = f'2026-10-{date:02d}'
        result = completed(f'{day}T02:00:00Z', f'202610{date:02d}0101')
        result.update(activity_day=day, race_at=f'{day}T01:00:00Z')
        history.append(result)
        for car in range(1, 8):
            observations.append(dict(
                race_id=result['race_id'], car=car, rider_id=str(100 + car), observed_at=f'{day}T01:01:00Z',
                result_available_at=result['available_at'], source_sha256='a' * 64, observable=True,
                choice='SURGE_STARTED' if car in (2, 3, 5, 7) else 'SURGE_NOT_STARTED',
            ))
    fixture = dict(schema=tactical_trial.SCHEMA, reviewed_at='2026-10-07T05:00:00Z',
                   observations=observations)
    fixture['evidence_sha256'] = digest(fixture)
    return history, fixture


class GoricalTacticalTrialTests(unittest.TestCase):
    def forecast(self, history, evidence=None, *, approved=True):
        target = dict(card(), race_id='202610080101', inputs_as_of='2026-10-08T00:45:00Z')
        packets = frozenset({evidence['evidence_sha256']}) if evidence and approved else frozenset()
        with (patch.object(tactical_trial, '_REVIEWED_PACKET_DIGESTS', packets),
              patch.object(tactical_trial.checkpoint_annotations, '_APPROVED_VIDEO_DERIVATIVES', {'a' * 64})):
            result = model.predict(target, history, seed=441, config=model.SimulationConfig(trials=640, max_trials=640),
                                   tactical_evidence=evidence)
        del result['simulation']['elapsed_seconds']
        return result

    def test_only_future_phase_actions_are_affected_and_finish_is_rescored(self):
        history, evidence = _fixtures()
        baseline, candidate = self.forecast(history), self.forecast(history, evidence)
        self.assertEqual(candidate['model_version'], model.TACTICAL_VERSION)
        self.assertNotEqual(candidate['training_sha256'], baseline['training_sha256'])
        self.assertNotEqual(candidate['input_sha256'], baseline['input_sha256'])
        for phase in ('INITIAL', 'BELL'):
            self.assertEqual(candidate['phases'][phase], baseline['phases'][phase])
        self.assertNotEqual(candidate['phases']['FINAL_HOME']['action_share']['surge'],
                            baseline['phases']['FINAL_HOME']['action_share']['surge'])
        self.assertNotEqual(candidate['trifecta'], baseline['trifecta'])
        self.assertAlmostEqual(sum(candidate['trifecta'].values()), 1.0)

    def test_review_hold_including_unknown_actions_does_not_impute_negatives(self):
        history, evidence = _fixtures()
        baseline = self.forecast(history)
        self.assertEqual(self.forecast(history, evidence, approved=False), baseline)
        for update in (
            {'reviewed_at': '2026-10-08T00:45:00Z'},
            {'observations': [dict(row, choice='KIMARITE_SURGE') for row in evidence['observations']]},
            {'observations': [dict(row, observable=False) for row in evidence['observations']]},
            {'observations': [dict(row, source_sha256='b' * 64) for row in evidence['observations']]},
            {'observations': [row for row in evidence['observations'] if row['choice'] == 'SURGE_STARTED']},
            {'observations': evidence['observations'][:7]},
        ):
            with self.subTest(keys=update.keys()):
                packet = dict(deepcopy(evidence), **update)
                packet.pop('evidence_sha256')
                packet['evidence_sha256'] = digest(packet)
                self.assertEqual(self.forecast(history, packet), baseline)

    def test_duplicate_conflict_and_changed_result_revision_hold_training_opportunity(self):
        history, evidence = _fixtures()
        baseline_trial = self.forecast(history, evidence)
        duplicate = deepcopy(evidence['observations'][0])
        with_duplicate = dict(evidence, observations=[*evidence['observations'], duplicate])
        with_duplicate.pop('evidence_sha256')
        with_duplicate['evidence_sha256'] = digest(with_duplicate)
        trial = self.forecast(history, with_duplicate)
        self.assertEqual(trial['coverage'], baseline_trial['coverage'])
        self.assertEqual(trial['trifecta'], baseline_trial['trifecta'])

        evidence['observations'] = evidence['observations'][:14]
        duplicated = dict(evidence['observations'][0], choice='SURGE_STARTED')
        corrected = dict(history[1], available_at='2026-10-03T02:01:00Z')
        history.append(corrected)
        evidence['observations'].append(duplicated)
        evidence.pop('evidence_sha256')
        evidence['evidence_sha256'] = digest(evidence)
        self.assertEqual(self.forecast(history, evidence), self.forecast(history))
