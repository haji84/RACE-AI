from contextlib import redirect_stderr
from io import StringIO
import json
from math import fsum
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai.gorical import venue_affinity as affinity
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

    def test_retained_shard_freezes_originals_before_outcomes_and_holds_missing_results(self):
        day = '2026-12-05'
        selected = tuple(f'{day.replace("-", "")}{venue:02d}01' for venue in range(11, 37))
        originals = {rid: {'cutoff_at': day + 'T15:00:00+09:00', 'observed_at': day + 'T14:45:00+09:00',
                           'evidence_sha256': f'{slot:064x}'} for slot, rid in enumerate(selected)}
        expected = selected[24:]
        frozen = None
        production_digest = affinity.digest

        def tracked_digest(value):
            nonlocal frozen
            result = production_digest(value)
            if (isinstance(value, list) and len(value) == len(expected)
                    and all(isinstance(row[1], list) for row in value) and tuple(row[0] for row in value) == expected):
                frozen = result
            return result

        class Index(dict):
            def __getitem__(inner_self, name):
                if name == 'results':
                    self.assertIsNotNone(frozen)
                    return {expected[1]: [{'evidence_sha256': 'e' * 64}]}
                return dict.__getitem__(inner_self, name)

        store = SimpleNamespace(index=Index(originals=originals))
        training_reader = object()
        evidence = {'scope': 'RETROSPECTIVE_FROZEN_HISTORY_DISJOINT_V1', 'archive_commit': 'f' * 40,
                    'training_manifest_sha256': 'a' * 64, 'evaluation_manifest_sha256': 'b' * 64,
                    'preliminary_study_sha256': 'c' * 64, 'selected_originals_sha256': 'd' * 64}
        sample = SimpleNamespace(store=store, selected=selected, history=training_reader, evidence=evidence)

        def source(_store, rid, *, reader, **_):
            self.assertIs(reader, training_reader)
            return SimpleNamespace(card={'context': {}, 'race_id': rid}, history=[],
                                   comparison_args={'target': {'race_class': 'S'}})

        result_reader = Mock()

        def new_result_reader(*_args, **_kwargs):
            self.assertIsNotNone(frozen)
            return result_reader

        prediction = {'input_sha256': '1' * 64, 'trifecta': {'1-2-3': 1.0}}
        arms = dict.fromkeys(affinity._MODES, prediction)
        modes = dict.fromkeys(affinity._MODES, 'nationwide')
        score = {'hit1': 1, 'hit2': 1, 'hit4': 1, 'hit9': 1, 'hit12': 1,
                 'log_loss': .22, 'brier': .04, 'confidence': .8}
        with (patch.object(affinity, 'load_retained_venue_affinity_sample', return_value=sample),
              patch.object(affinity, '_registered_sample') as legacy, patch.object(affinity, 'OfficialHistory', side_effect=new_result_reader),
              patch.object(affinity, 'GitHubEvidenceClient'), patch.object(affinity.VenueStore, 'load'),
              patch.object(affinity.records, 'prefetch_original_sources') as prefetch,
              patch.object(affinity, '_source_bundle', side_effect=source), patch.object(affinity, 'digest', side_effect=tracked_digest),
              patch.object(affinity, '_geographic_support', return_value={'venue': 0, 'peer': 0}),
              patch.object(affinity, '_forecast_modes', return_value=(arms, modes)),
              patch.object(affinity, '_attach_truth', return_value=([1, 2, 3], 'e' * 64)) as truth,
              patch.object(affinity, '_score', return_value=(score, {'first': 1}, [(.8, 1), (.1, 0)])),
              patch.object(affinity, '_summary', return_value={})):
            report, private = affinity.run_venue_affinity(Path('.'), 'f' * 40, day, b'key', retained_shard=1)
        legacy.assert_not_called()
        prefetch.assert_called_once_with(store, expected)
        truth.assert_called_once()
        self.assertIs(truth.call_args.args[1], result_reader)
        self.assertEqual(truth.call_args.args[2], expected[1])
        self.assertEqual(report['counts']['frame'], 26)
        self.assertEqual(report['counts']['selected'], 2)
        self.assertEqual(report['counts']['result_held'], 1)
        self.assertEqual(report['counts']['scored'], 1)
        self.assertEqual(report['modes'], list(affinity._MODES))
        self.assertEqual(report['frozen_forecasts_sha256'], frozen)
        self.assertEqual(report['retained_sample'], evidence)
        self.assertEqual(report['retained_shard'], {'index': 1, 'size': 24, 'total_shards': 2,
                         'selected_originals_sha256': production_digest([[rid, originals[rid]['evidence_sha256']] for rid in expected])})
        self.assertEqual(private['report'], report)
        paired = private['retained_paired_scores']
        self.assertEqual(paired['day'], day)
        self.assertEqual(production_digest(paired['selected_originals']), report['retained_shard']['selected_originals_sha256'])
        case, = paired['cases']
        self.assertEqual((case['race_id'], case['result_revision_sha256']), (expected[1], 'e' * 64))
        self.assertEqual(production_digest([[case['race_id'], case['result_revision_sha256']]]),
                         report['official_outcomes_sha256'])
        self.assertEqual(set(case['modes']), set(affinity._MODES))
        self.assertTrue(all(mode['trifecta'] == score for mode in case['modes'].values()))
        self.assertEqual(case['modes']['current']['top3_calibration_bins']['1']['count'], 1)
        self.assertNotIn('retained_paired_scores', report)
        self.assertNotIn(expected[0], json.dumps(report))
        self.assertNotIn(expected[1], json.dumps(report))

    def test_retained_bins_reproduce_pooled_top3_metrics_without_averaging_ece(self):
        trifecta = {'hit1': 1, 'log_loss': .2, 'brier': .02, 'confidence': .8}
        rows = [(trifecta, {'first': 1}, [(.51, 0), (.99, 1), (0., 0)]),
                (trifecta, {'first': 0}, [(.52, 1), (.9, 0), (1., 1)])]
        pooled = affinity._summary(rows)
        compact = [affinity._retained_case_score(row)['top3_calibration_bins'] for row in rows]
        bins = set().union(*(row.keys() for row in compact))
        total = sum(bucket['count'] for row in compact for bucket in row.values())
        ece = fsum(abs(fsum(row[bin_id]['residual_sum'] for row in compact if bin_id in row)) for bin_id in bins) / total
        brier = fsum(bucket['squared_error_sum'] for row in compact for bucket in row.values()) / total
        self.assertEqual(total, pooled['top3_rider_starts'])
        self.assertAlmostEqual(ece, pooled['top3_ece_10_equal_width'])
        self.assertAlmostEqual(brier, pooled['top3_brier'])
        self.assertNotAlmostEqual(ece, fsum(affinity._summary([row])['top3_ece_10_equal_width'] for row in rows) / 2)

    def test_retained_shard_rejects_negative_noninteger_and_empty_slices(self):
        with patch.object(affinity, 'load_retained_venue_affinity_sample', return_value=SimpleNamespace(selected=('one',))) as load:
            for invalid in (-1, True, '0'):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'RETAINED_SHARD'):
                    affinity.run_venue_affinity(Path('.'), 'f' * 40, '2026-12-05', b'key', retained_shard=invalid)
            load.assert_not_called()
            with self.assertRaisesRegex(ValueError, 'RETAINED_SHARD'):
                affinity.run_venue_affinity(Path('.'), 'f' * 40, '2026-12-05', b'key', retained_shard=1)

    def test_default_evaluator_preserves_preliminary_registration_and_report_contract(self):
        store = SimpleNamespace(index={'originals': {}, 'results': {}})
        reader = Mock()
        registered = 'a' * 64
        with (patch.object(affinity, 'load_retained_venue_affinity_sample') as load,
              patch.object(affinity, '_registered_sample', return_value=(store, ('held',), (), registered, 14)),
              patch.object(affinity, 'OfficialHistory', return_value=reader) as construct,
              patch.object(affinity, 'GitHubEvidenceClient'), patch.object(affinity.VenueStore, 'load'),
              patch.object(affinity.records, 'prefetch_original_sources')):
            report, private = affinity.run_venue_affinity(Path('.'), 'f' * 40, '2026-12-05', b'key')
        load.assert_not_called()
        construct.assert_called_once()
        reader._prefetch.assert_called_once()
        self.assertEqual(report['sample_registration_sha256'], registered)
        self.assertEqual(report['scope'], 'RETROSPECTIVE_PAIRED_OFFICIAL_RESULTS')
        self.assertEqual(report['history_policy'], 'PREVIOUS_JST_DAYS_AVAILABLE_BY_OWN_T15_INCLUDING_EARLIER_EVALUATION_DAYS')
        self.assertNotIn('retained_sample', report)
        self.assertNotIn('retained_shard', report)
        self.assertNotIn('retained_paired_scores', private)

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
