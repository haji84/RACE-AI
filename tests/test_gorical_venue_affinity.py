from contextlib import redirect_stderr
from io import StringIO
import json
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical.venue_affinity import _geographic_support, _planned_modes, _score
from race_ai.gorical.model import SimulationConfig, predict
from scripts import keirin_gorical


class OfficialVenueAffinityTests(TestCase):
    def test_pairing_admits_only_same_rider_with_known_era_and_circumference(self):
        entrants = [{'number': car, 'rider_id': f'rider-{car}'} for car in range(1, 8)]
        card = {'context': {'venue': '34', 'lap_m': 400}, 'entrants': entrants}
        history = [
            {'context': {'venue': '34', 'lap_m': 400}, 'entrants': entrants[:2]},
            {'context': {'venue': '26', 'lap_m': 400}, 'entrants': entrants[1:4]},
            {'context': {'venue': '34', 'lap_m': 333.3}, 'entrants': entrants[4:]},
            {'context': {'venue': '34'}, 'entrants': entrants[4:]},
            {'context': {'venue': '26', 'lap_m': 400},
             'entrants': [{'number': 5, 'rider_id': 'unrelated'}]},
        ]
        support = _geographic_support(card, history)
        self.assertEqual(support, {'venue': 2, 'peer': 3})
        self.assertEqual(_planned_modes(support), {mode: mode for mode in
                         ('current', 'nationwide', 'circumference', 'venue', 'hierarchical')})
        self.assertEqual(_planned_modes({'venue': 0, 'peer': 0})['hierarchical'], 'nationwide')
        self.assertEqual(_planned_modes({'venue': 1, 'peer': 0})['circumference'], 'venue')
        self.assertEqual(_planned_modes({'venue': 1, 'peer': 0})['hierarchical'], 'venue')
        self.assertEqual(_planned_modes({'venue': 0, 'peer': 1})['venue'], 'nationwide')
        self.assertEqual(_planned_modes({'venue': 0, 'peer': 1})['hierarchical'], 'circumference')

    def test_scores_keep_requested_ticket_cutoffs_and_rank_calibration(self):
        card = {'race_id': 'test', 'cutoff_at': '2026-12-04T06:00:00Z',
                'entrants': [{'number': car, 'rider_id': f'rider-{car}'} for car in range(1, 8)]}
        prediction = predict(card, [], seed=611, config=SimulationConfig(trials=80, max_trials=80))
        expected = sorted(prediction['trifecta'], key=lambda key: (-prediction['trifecta'][key], key))
        finish = [int(car) for car in expected[8].split('-')]
        score, ranks, calibration = _score(prediction, finish)
        self.assertEqual([score[f'hit{k}'] for k in (1, 2, 4, 9, 12)], [0, 0, 0, 1, 1])
        self.assertEqual(set(ranks), {'first', 'second', 'third', 'top3_captured'})
        self.assertEqual(sum(observed for _, observed in calibration), 3)
        self.assertAlmostEqual(sum(p for p, _ in calibration), 3)

    def test_read_only_cli_cannot_open_the_archive_outside_protected_first_attempt(self):
        command = ['official-venue-affinity', '--repo', '.', '--day', '2026-12-04',
                   '--index-commit', 'a' * 40, '--sealed-metrics', 'unused-venue-affinity.json']
        with patch('race_ai.gorical.venue_affinity.run_venue_affinity') as run:
            with patch.dict('os.environ', {}, clear=True), redirect_stderr(StringIO()) as error:
                self.assertEqual(keirin_gorical.main(command), 2)
                self.assertEqual(json.loads(error.getvalue())['state'], 'GORICAL_RUN_HELD')
            with (patch.object(keirin_gorical, '_require_protected_replay'),
                  patch.dict('os.environ', {'GITHUB_RUN_ATTEMPT': '2'}, clear=True),
                  redirect_stderr(StringIO()) as error):
                self.assertEqual(keirin_gorical.main(command), 2)
                self.assertEqual(json.loads(error.getvalue())['state'], 'GORICAL_RUN_HELD')
            run.assert_not_called()
