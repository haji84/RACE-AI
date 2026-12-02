"""Source-free checks of the encrypted pace shadow envelope."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock

from race_ai.gorical.model import SimulationConfig, predict
from race_ai.gorical.official import OfficialInputs
from race_ai.gorical.pace_archive import FUTURE_SCHEMA
from race_ai.gorical.pace_trial import checked_pace_trial, make_pace_trial
from race_ai.gorical.replay import _scores, seed_for
from research.chatgpt_dt_r1.policy import digest
from tests.test_gorical_model import card


DAY, RACE = '2026-10-08', '202610080101'
CUTOFF, AS_OF = '2026-10-08T01:00:00+00:00', '2026-10-08T00:20:00+00:00'
PREDICTION = '2026-10-08T00:25:00+00:00'
REGISTERED = {
    'schema': FUTURE_SCHEMA, 'state': 'REGISTERED_SHADOW', 'operational_model_changed': False,
    'first_day': DAY, 'last_day': '2026-10-14', 'final_pace_scale': 0.97,
    'registered_at': '2026-10-07T00:00:00+00:00',
}


class PaceTrialTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = OfficialInputs(dict(card(), race_id=RACE, cutoff_at=CUTOFF, inputs_as_of=AS_OF), [])
        cls.forecast = predict(cls.source.card, cls.source.history, seed=seed_for(RACE), config=SimulationConfig())
        cls.registration = dict(REGISTERED, evidence_sha256=digest(REGISTERED))
        cls.payload = dict(day_jst=DAY, race_id=RACE, cutoff_at=CUTOFF, input_at=AS_OF,
                           source_read_at='2026-10-08T00:22:00+00:00',
                           seal_started_at='2026-10-08T00:29:00+00:00',
                           forecast=cls.forecast, forecast_sha256=digest(cls.forecast))

    def make_trial(self, *, source=None, forecast=None, run=predict):
        return make_pace_trial(self.registration, source or self.source, forecast or self.forecast,
                               prediction_at=PREDICTION, predict=run)

    def test_source_free_baseline_and_candidate_use_same_seed_and_score(self):
        run = Mock(wraps=predict)
        original_sha = digest(self.forecast)
        trial = self.make_trial(run=run)
        self.assertIs(checked_pace_trial(dict(self.payload, pace_trial=trial), self.registration), trial)
        baseline_call, candidate_call = run.call_args_list
        self.assertEqual(baseline_call.args, candidate_call.args)
        self.assertTrue(baseline_call.kwargs['include_half_lap_times'])
        self.assertEqual(baseline_call.kwargs['seed'], seed_for(RACE))
        self.assertEqual(baseline_call.kwargs['config'], SimulationConfig())
        self.assertEqual(candidate_call.kwargs, dict(baseline_call.kwargs, final_pace_scale=.97))
        self.assertEqual(digest(self.forecast), original_sha)
        self.assertSetEqual(set(trial['candidate']['half_lap_times']), set(self.forecast['marginals']))
        self.assertEqual(trial['candidate']['phases']['FINAL_BACK']['leader'],
                         self.forecast['phases']['FINAL_BACK']['leader'])
        self.assertEqual(set(_scores(trial['candidate'], list(range(1, 8)), 1)),
                         {'trifecta', 'exacta', 'winner', 'back_leader'})

    def test_absent_remains_optional_and_recomputed_trials_still_require_clocks_and_laws(self):
        self.assertIsNone(checked_pace_trial(self.payload))
        with self.assertRaises(ValueError):
            checked_pace_trial(dict(self.payload, pace_trial=None))
        trial = self.make_trial()
        for case in ('time', 'register', 'finish', 'movement', 'roster', 'seconds'):
            with self.subTest(case=case):
                other = deepcopy(trial)
                if case == 'time':
                    other['prediction_at'] = '2026-10-08T00:21:00+00:00'
                elif case == 'register':
                    other['registration_sha256'] = 'f' * 64
                elif case == 'finish':
                    del other['candidate']['exacta']['1-2']
                elif case == 'movement':
                    lead = other['candidate']['phases']['FINAL_BACK']['leader']
                    lead['1'], lead['2'] = lead['2'], lead['1']
                    self.assertNotEqual(lead, trial['candidate']['phases']['FINAL_BACK']['leader'])
                elif case == 'roster':
                    del other['baseline_half_lap_times']['1']
                else:
                    other['candidate']['half_lap_times']['1']['p90_seconds'] = 0
                other['trial_sha256'] = digest({key: value for key, value in other.items() if key != 'trial_sha256'})
                with self.assertRaises(ValueError):
                    checked_pace_trial(dict(self.payload, pace_trial=other), self.registration)
        with self.assertRaises(ValueError):
            checked_pace_trial(dict(self.payload, pace_trial=trial, seal_started_at='2026-10-08T00:46:00+00:00'))
        with self.assertRaises(ValueError):
            checked_pace_trial(dict(self.payload, pace_trial=trial, forecast_sha256='b' * 64))

    def test_skew_can_put_positive_mean_outside_ordered_central_percentiles(self):
        trial = deepcopy(self.make_trial())
        timing = trial['candidate']['half_lap_times']['1']
        timing.update(p10_seconds=9.5, p90_seconds=10.5, mean_seconds=11.1)
        trial['trial_sha256'] = digest({key: value for key, value in trial.items() if key != 'trial_sha256'})
        self.assertIs(checked_pace_trial(dict(self.payload, pace_trial=trial), self.registration), trial)

        timing.update(p10_seconds=10.5, p90_seconds=9.5)
        trial['trial_sha256'] = digest({key: value for key, value in trial.items() if key != 'trial_sha256'})
        with self.assertRaises(ValueError):
            checked_pace_trial(dict(self.payload, pace_trial=trial), self.registration)

    def test_maker_holds_unavailable_geometry_or_baseline_change(self):
        no_geometry = OfficialInputs(dict(self.source.card, context={}), [])
        run = Mock(wraps=predict)
        with self.assertRaises(ValueError):
            self.make_trial(source=no_geometry, run=run)
        run.assert_not_called()
        for key, value in (('training_sha256', 'f' * 64), ('input_sha256', 'f' * 64),
                           ('config', SimulationConfig(trials=32, max_trials=32).forecast_config())):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.make_trial(forecast=dict(self.forecast, **{key: value}))
