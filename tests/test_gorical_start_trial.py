import unittest

from race_ai.gorical.model import MODEL_VERSION, START_VERSION, SimulationConfig, predict
from tests.test_gorical_model import card, completed


def _prior(number, **changes):
    day = f'2026-10-{number:02d}'
    result = completed(day + 'T02:00:00Z', day)
    result['race_at'] = day + 'T01:00:00Z'
    result['phase_observations'] = {'INITIAL': dict(
        source='reviewed_video', available_at=day + 'T04:00:00Z', confidence=.9,
        order=[7, 6, 4, 5, 1, 2, 3], review_sha256=f'{number:x}' * 64, **changes)}
    return result


class GoricalStartTrialTests(unittest.TestCase):
    def forecast(self, history, **settings):
        race = dict(card(), inputs_as_of='2026-10-08T00:45:00Z')
        result = predict(race, history, seed=441, config=SimulationConfig(trials=160, max_trials=160), **settings)
        del result['simulation']['elapsed_seconds']
        return result

    def test_reviewed_full_orders_change_initial_layout_and_finish_probabilities(self):
        history = [_prior(day) for day in range(2, 8)]
        baseline = self.forecast(history)
        trial = self.forecast(history, reviewed_start=True)
        self.assertEqual(baseline['model_version'], MODEL_VERSION)
        self.assertEqual(trial['model_version'], START_VERSION)
        self.assertEqual(trial['coverage']['start_reviewed_order_races'], 6)
        self.assertEqual(trial['coverage']['start_adjusted_rider_starts'], 3)
        self.assertNotEqual(trial['training_sha256'], baseline['training_sha256'])
        self.assertNotEqual(trial['input_sha256'], baseline['input_sha256'])
        self.assertGreater(trial['phases']['INITIAL']['leader']['7'],
                           baseline['phases']['INITIAL']['leader']['7'])
        self.assertNotEqual(trial['trifecta'], baseline['trifecta'])
        self.assertAlmostEqual(sum(trial['trifecta'].values()), 1.0)
        self.assertEqual(trial, self.forecast(list(reversed(history)), reviewed_start=True))

    def test_start_mark_and_incomplete_future_or_unreviewed_orders_do_not_train_layout(self):
        history = [_prior(day) for day in range(2, 7)]
        observations = [row['phase_observations']['INITIAL'] for row in history]
        observations[0].update(source='official_s')
        observations[1].pop('order')
        observations[1]['leader'] = 7
        observations[2].update(available_at='2026-10-08T00:45:00Z')
        observations[3].pop('review_sha256')
        observations[4]['order'][-1] = 7
        self.assertEqual(self.forecast(history), self.forecast(history, reviewed_start=True))

    def test_latest_correction_and_same_clock_conflicts_do_not_reuse_old_order(self):
        first, second = _prior(4), _prior(5)
        kept = self.forecast([first, second], reviewed_start=True)
        self.assertEqual(kept['model_version'], START_VERSION)
        correction = _prior(4)
        correction['phase_observations']['INITIAL']['order'] = [7, 1, 2, 3, 4, 5, 6]
        for available in ('2026-10-04T02:00:00Z', '2026-10-04T02:10:00Z'):
            correction['available_at'] = available
            if available.endswith('02:10:00Z'):
                correction['phase_observations'].clear()
            history = [first, second, correction]
            self.assertEqual(self.forecast(history, reviewed_start=True), self.forecast(history))

    def test_non_boolean_trial_activation_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'GORICAL_REVIEWED_START_FLAG'):
            self.forecast([], reviewed_start=1)
