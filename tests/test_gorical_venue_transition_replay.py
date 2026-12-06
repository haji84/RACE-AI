from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical.model import SimulationConfig, predict
from race_ai.gorical import venue_transition_replay as replay
from scripts import keirin_gorical


class VenueTransitionReplayTests(TestCase):
    def test_fixed_scope_rejects_another_day_before_archive_access(self):
        with patch.object(replay.records, 'RecordStore') as store:
            with self.assertRaisesRegex(ValueError, 'GORICAL_VENUE_TRANSITION_REGISTRATION'):
                replay.run_venue_transition(Path('.'), 'a' * 40, '2026-12-03', b'owner')
            store.assert_not_called()

    def test_three_arms_share_seed_cutoff_history_and_official_targets(self):
        entrants = [{'number': car, 'rider_id': f'official:{car:06d}'} for car in range(1, 8)]
        card = {'race_id': '202612022801', 'cutoff_at': '2026-12-02T05:00:00Z',
                'inputs_as_of': '2026-12-02T04:45:00Z', 'entrants': entrants, 'context': {'venue': '28'}}
        history = [{'race_id': '202612015501', 'available_at': '2026-12-01T06:00:00Z',
                    'activity_day': '2026-12-01', 'context': {'venue': '55'},
                    'entrants': [entrants[0]] + [
                        {'number': car, 'rider_id': f'official:{car + 20:06d}'} for car in range(2, 8)],
                    'finish': list(range(1, 8))}]
        arms, eligible = replay._forecast_arms(SimpleNamespace(card=card, history=history))
        self.assertEqual(eligible, 1)
        self.assertEqual(tuple(arms), ('current', 'elapsed', 'distance_elapsed'))
        self.assertEqual({forecast['seed'] for forecast in arms.values()}, {replay.seed_for(card['race_id'])})
        self.assertEqual(len({forecast['training_sha256'] for forecast in arms.values()}), 1)
        self.assertEqual(len({forecast['input_sha256'] for forecast in arms.values()}), 3)

    def test_predictions_for_all_registered_cards_precede_attaching_target_results(self):
        race_ids = ('202612022801', '202612023801')
        cutoff = '2026-12-02T05:00:00+00:00'
        originals = {race_id: {'cutoff_at': cutoff, 'observed_at': '2026-12-01T12:00:00+00:00'}
                     for race_id in race_ids}
        store = SimpleNamespace(index={'originals': originals, 'results': {rid: [] for rid in race_ids}})
        entrants = [{'number': car, 'rider_id': f'official:{car:06d}'} for car in range(1, 8)]
        fixture = predict({'race_id': 'test', 'cutoff_at': cutoff, 'entrants': entrants},
                          [], seed=611, config=SimulationConfig(trials=32, max_trials=32))
        distance = dict(fixture['trifecta'])
        best = max(distance, key=distance.get)
        worst = min(distance, key=distance.get)
        distance[best], distance[worst] = distance[worst], distance[best]
        events = []

        def source(_, race_id, **kwargs):
            self.assertEqual(kwargs['at'], '2026-12-02T04:45:00+00:00')
            self.assertEqual(kwargs['history_lookback_days'], 14)
            return SimpleNamespace(
                card={'race_id': race_id, 'cutoff_at': cutoff, 'inputs_as_of': kwargs['at']},
                comparison_args={'target': {'race_class': 'A12'}}, comparison_proof={'race_id': race_id})

        def forecast(bundle):
            events.append(('forecast', bundle.card['race_id']))
            return dict(current=fixture, elapsed=fixture, distance_elapsed=dict(fixture, trifecta=distance)), 1

        def truth(_, reader, race_id, card, ending):
            events.append(('truth', race_id))
            if race_id == race_ids[1]:
                raise ValueError('official result held')
            return list(range(1, 8)), 'a' * 64

        with (patch.object(replay, '_registered_sample', return_value=(store, race_ids, 'b' * 64)),
              patch.object(replay, '_source_bundle', side_effect=source),
              patch.object(replay, '_forecast_arms', side_effect=forecast),
              patch.object(replay, '_attach_truth', side_effect=truth),
              patch.object(replay.records, 'prefetch_original_sources'),
              patch.object(replay, 'OfficialHistory'),
              patch.object(replay, 'GitHubEvidenceClient'),
              patch.object(replay.VenueStore, 'load')):
            report, details = replay.run_venue_transition(Path('.'), 'c' * 40, '2026-12-02', b'owner')

        self.assertEqual(events, [('forecast', rid) for rid in race_ids] + [('truth', rid) for rid in race_ids])
        self.assertEqual(report['counts']['scored'], 1)
        self.assertEqual(report['counts']['result_held'], 1)
        self.assertEqual(report['counts']['eligible_races'], 2)
        self.assertEqual(report['counts']['eligible_races_scored'], 1)
        self.assertEqual(report['counts']['distance_elapsed_changed_distributions_scored'], 1)
        self.assertNotIn('metrics', report)
        self.assertNotIn('paired_hit1', report)
        self.assertNotIn(race_ids[0], json.dumps(report))
        for summary in details['metrics'].values():
            self.assertEqual(set(summary['trifecta']).intersection({f'hit{k}' for k in (1, 2, 4, 9, 12)}),
                             {f'hit{k}' for k in (1, 2, 4, 9, 12)})

    def test_cli_rejects_unprotected_runtime_and_second_attempt_before_replay(self):
        command = ['official-venue-transition', '--repo', '.', '--day', '2026-12-02',
                   '--index-commit', 'a' * 40, '--sealed-metrics', 'unused-venue-transition.json']
        with patch.object(replay, 'run_venue_transition') as run:
            with patch.dict('os.environ', {}, clear=True), redirect_stderr(StringIO()):
                self.assertEqual(keirin_gorical.main(command), 2)
            with (patch.object(keirin_gorical, '_require_protected_replay'),
                  patch.dict('os.environ', {'GITHUB_RUN_ATTEMPT': '2'}, clear=True),
                  redirect_stderr(StringIO())):
                self.assertEqual(keirin_gorical.main(command), 2)
            run.assert_not_called()
