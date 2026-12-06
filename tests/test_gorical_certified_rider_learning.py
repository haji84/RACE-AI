from datetime import datetime, timezone
from unittest import TestCase

from race_ai.gorical.certified_rider_learning import _paired_forecasts, _training_arms
from race_ai.gorical.model import SimulationConfig


CLOCK = datetime(2026, 12, 5, 8, tzinfo=timezone.utc)
TARGET = '202612053101'


def history(day, number, *, entrants=None, available=None):
    return dict(race_id=day.replace('-', '') + f'31{number:02}', activity_day=day,
                available_at=available or day + 'T11:00:00+09:00',
                entrants=entrants or [dict(number=i, rider_id=f'official:{50000+i:06}', pre_rating=80.0)
                                      for i in range(1, 8)],
                finish=list(range(1, 8)))


def card():
    return dict(race_id=TARGET, inputs_as_of=CLOCK.isoformat(), cutoff_at='2026-12-05T08:15:00+00:00',
                entrants=history('2026-11-28', 1)['entrants'], lines=[[1, 2], [3, 4, 5], [6, 7]],
                context={})


class CertifiedRiderLearningTest(TestCase):
    def test_arm_scope_excludes_holdout_and_rejects_conflicting_results(self):
        anchor = history('2026-12-03', 1)
        shared = history('2026-11-28', 1)
        added = history('2026-11-26', 1)
        unavailable = history('2026-11-27', 1, available=CLOCK.isoformat())
        arms, included = _training_arms(card(), [anchor, shared], [added, shared, unavailable], '2026-12-04')
        self.assertEqual(included, {added['race_id'], shared['race_id']})
        self.assertEqual(arms['current_7d'], [shared, anchor])
        self.assertEqual(arms['without_certified'], [anchor])
        self.assertEqual(arms['with_certified'], [added, shared, anchor])
        for value in (history('2026-12-04', 1), dict(shared, finish=list(range(7, 0, -1)))):
            with self.assertRaises(ValueError):
                _training_arms(card(), [anchor, value], [added, shared], '2026-12-04')
        with self.assertRaises(ValueError):
            _training_arms(card(), [anchor], [history('2026-12-04', 1)], '2026-12-04')

    def test_real_simulator_reuses_seed_and_consumes_exact_cohort(self):
        target = card()
        added = history('2026-11-26', 1)
        arms, _ = _training_arms(target, [], [added], '2026-12-04')
        output = _paired_forecasts(target, arms, SimulationConfig(trials=12, max_trials=12))
        current, candidate = output['current_7d'], output['with_certified']
        self.assertIs(output['without_certified'], current)
        self.assertEqual(current['seed'], candidate['seed'])
        self.assertEqual(current['simulation']['trials'], candidate['simulation']['trials'])
        self.assertNotEqual(current['training_sha256'], candidate['training_sha256'])
        self.assertEqual(candidate['coverage']['training_races'], 1)
        self.assertNotEqual(current['rider_state']['1']['baseline'], candidate['rider_state']['1']['baseline'])
