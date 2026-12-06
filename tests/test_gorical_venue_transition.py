from unittest import TestCase

from race_ai.gorical.model import SimulationConfig, predict
from tests.test_gorical_model import card


T15 = '2026-12-02T11:45:00+09:00'
CONFIG = SimulationConfig(trials=160, max_trials=160)


def _entrant(number, rider):
    return {'number': number, 'rider_id': f'official:{rider:06d}'}


def _target():
    race = card()
    return dict(race, race_id='202612022811', cutoff_at='2026-12-02T12:00:00+09:00',
                inputs_as_of=T15, context={'venue': '28', 'lap_m': 400},
                entrants=[_entrant(n, n) for n in range(1, 8)])


def _prior(day, venue, rider, *, available_at=None):
    return dict(race_id=day.replace('-', '') + venue + '01', activity_day=day,
                race_at=day + 'T08:00:00+09:00',
                available_at=available_at or day + 'T17:00:00+09:00',
                context={'venue': venue}, finish=[1, 2, 3],
                entrants=[_entrant(1, rider), _entrant(2, 100), _entrant(3, 101)])


class VenueTransitionTests(TestCase):
    def _run(self, race, history, mode=None):
        return predict(race, history, seed=441, config=CONFIG, _venue_transition_mode=mode)

    def test_both_modes_adjust_form_before_simulation_with_matched_elapsed_time_and_scope(self):
        race = _target()
        rows = [
            _prior('2026-12-01', '86', 1),  # ≥400 km, prior day
            _prior('2026-11-29', '26', 2),  # <150 km, three calendar days before
            _prior('2026-12-01', '51', 3),  # 150–<400 km, prior day
            _prior('2026-12-01', '28', 4),  # same venue
            _prior('2026-12-01', '23', 5),
            _prior('2026-12-01', '38', 5),  # conflicting latest day
            _prior('2026-11-30', '85', 5),  # must not revive an older venue
            _prior('2026-11-30', '75', 6, available_at=T15),
            _prior('2026-12-01', '57', 7),  # missing venue reference point
        ]
        baseline, elapsed, distance = (self._run(race, rows, mode)
                                       for mode in (None, 'elapsed', 'distance_elapsed'))
        for candidate, shifts in ((elapsed, (-.08, -.04, -.08)), (distance, (-.12, -.02, -.08))):
            self.assertEqual(candidate['schema'], 'RACE_AI_GORICAL_VENUE_TRANSITION_DISTRIBUTION_V1')
            self.assertEqual(candidate['coverage']['venue_transition_eligible_starts'], 3)
            self.assertEqual(candidate['training_sha256'], baseline['training_sha256'])
            self.assertNotEqual(candidate['input_sha256'], baseline['input_sha256'])
            for car, expected in enumerate((*shifts, 0, 0, 0, 0), 1):
                left, right = (arm['rider_state'][str(car)]['form'] for arm in (baseline, candidate))
                self.assertAlmostEqual(right - left, expected)
            self.assertNotEqual(candidate['trifecta'], baseline['trifecta'])
            self.assertAlmostEqual(sum(candidate['trifecta'].values()), 1)
        self.assertNotEqual(elapsed['trifecta'], distance['trifecta'])

    def test_latest_same_day_missing_or_unavailable_evidence_is_neutral(self):
        race = _target()
        rows = [
            _prior('2026-12-02', '26', 1, available_at='2026-12-02T09:00:00+09:00'),
            _prior('2026-12-01', '48', 2, available_at=T15),
            _prior('2026-12-01', '57', 3),
            _prior('2026-11-24', '86', 4),  # outside the seven-day transition window
            _prior('2026-12-01', '23', 5),
            _prior('2026-12-01', '36', 5),  # latest venue conflict
        ]
        baseline = self._run(race, rows)
        candidate = self._run(race, rows, 'distance_elapsed')
        self.assertEqual(candidate['coverage']['venue_transition_eligible_starts'], 0)
        for field in ('rider_state', 'phases', 'trifecta'):
            self.assertEqual(candidate[field], baseline[field])

    def test_research_requires_exact_t15_and_known_official_target(self):
        for race in (dict(_target(), inputs_as_of='2026-12-02T11:46:00+09:00'),
                     dict(_target(), context={'venue': '26'})):
            with self.subTest(race=race):
                with self.assertRaisesRegex(ValueError, 'GORICAL_VENUE_TRANSITION_TARGET'):
                    self._run(race, [], 'elapsed')

    def test_research_does_not_combine_with_other_model_adjustments(self):
        with self.assertRaisesRegex(ValueError, 'GORICAL_VENUE_TRANSITION_REQUIRES_FIXED_UNPERTURBED_BATCH'):
            predict(_target(), [], seed=441, config=CONFIG, _venue_transition_mode='elapsed',
                    _venue_affinity_mode='hierarchical')
