from copy import deepcopy
from datetime import datetime
from itertools import permutations
from types import SimpleNamespace
import json
import unittest
from unittest.mock import patch

from research.chatgpt_dt_r1.policy import clock, digest

from race_ai.gorical import weather_trial_scoring as score


RACE = '202612034801'
DAY = '2026-12-03'
INPUT = '2026-12-03T03:30:00Z'
CUTOFF = '2026-12-03T04:00:00Z'
RESULT_AT = '2026-12-03T04:05:00Z'
AT = datetime.fromisoformat('2026-12-03T04:06:00+00:00')
SOURCE_PIN, RESULT_PIN, REVISION = '1' * 40, '2' * 40, '3' * 64


def _market(width, selection):
    return {'-'.join(ticket): float(''.join(ticket) == selection)
            for ticket in permutations('123', width)}


def _arm(selection, mean):
    return dict(
        schema='RACE_AI_GORICAL_DISTRIBUTION_V1', race_id=RACE, seed=123, model_version='stable',
        cutoff_at=CUTOFF, inputs_as_of=INPUT, config={'trials': 1000}, training_sha256='a' * 64,
        trifecta=_market(3, selection), exacta=_market(2, selection[:2]),
        phases={'GOAL': {'leader': _market(1, selection[0])}, 'FINAL_BACK': {'leader': _market(1, selection[1])}},
        half_lap_times={car: dict(mean_seconds=mean, p10_seconds=mean - 0.6, p90_seconds=mean + 0.6)
                        for car in '123'},
    )


class TestWeatherTrialScoring(unittest.TestCase):
    def setUp(self):
        self.original = dict(race_id=RACE, evidence_sha256='4' * 64, cutoff_at=CUTOFF)
        self.latest = dict(race_id=RACE, day=DAY, cutoff_at=CUTOFF, result_at=RESULT_AT,
                           source_original_evidence_sha256=self.original['evidence_sha256'],
                           result_source_sha256='5' * 64, result_revision_evidence_sha256=REVISION)
        self.source = SimpleNamespace(head=SOURCE_PIN, index={'originals': {RACE: self.original}})
        self.selected = SimpleNamespace(head=RESULT_PIN, repo='unused')
        self.timed = dict(self.latest, result_rows=[dict(car=car, half_lap_seconds=12.0) for car in (1, 2)])
        self.truth = dict(finish=[1, 2, 3], back_leader=2)
        self.revisions = [REVISION]
        self.trial = dict(race_id=RACE, day_jst=DAY, cutoff_at=CUTOFF, inputs_as_of=INPUT,
                          source_archive_commit=SOURCE_PIN, source_record_sha256=digest(self.original),
                          arms=dict(control=_arm('321', 13.0), off_track_humidity=_arm('123', 12.5)))

    def run_trial(self, at=AT, ancestor=0):
        with (patch.object(score.records, 'RecordStore', side_effect=(self.source, self.selected)),
              patch.object(score.archive, '_cmd', return_value=(ancestor, '')),
              patch.object(score, '_official_lookups',
                           return_value=(lambda _: (self.original, self.latest, self.revisions),
                                         lambda _: (self.original, self.timed, self.revisions),
                                         lambda _: (self.original, self.latest, self.revisions))),
              patch('race_ai.gorical.settlement.official_history_record',
                    side_effect=lambda row, at: self.truth if clock(row['result_at']) < clock(at) else None)):
            return score.score_trial('.', self.trial, RESULT_PIN, b'fixture', at=at)

    def test_one_same_result_pair_and_timing_subset_are_aggregate_only(self):
        report = self.run_trial()
        self.assertEqual(report['state'], 'SCORED')
        self.assertEqual(report['result_revision_sha256'], REVISION)
        self.assertEqual(report['coverage'], dict(paired_races=1, paired_final_back_races=1,
                                                  paired_timed_races=1, paired_timed_rider_starts=2))
        self.assertEqual(report['scores']['control']['trifecta']['hit1'], 0)
        self.assertEqual(report['scores']['off_track_humidity']['trifecta']['hit1'], 1)
        self.assertEqual(report['half_lap']['control']['mean_absolute_error_seconds'], 1)
        self.assertEqual(report['half_lap']['off_track_humidity']['empirical_80pct_interval_coverage'], 1)
        self.assertEqual(report['evidence_sha256'], digest({k: v for k, v in report.items() if k != 'evidence_sha256'}))
        rendered = json.dumps(report, allow_nan=False)
        for private in (RACE, '1-2-3', 'rider_state', 'half_lap_times', 'source_record_sha256'):
            self.assertNotIn(private, rendered)

    def test_source_mismatch_or_divergent_pin_holds_both_arms(self):
        self.assertIn('source_archive_not_ancestor', self.run_trial(ancestor=1)['holds'])
        self.trial['source_record_sha256'] = 'b' * 64
        after = self.run_trial()
        self.assertIn('official_original_mismatch', after['holds'])
        self.assertEqual(after['scores'], {})

    def test_missing_or_mismatched_result_and_unready_clock_do_not_score(self):
        self.latest = None
        self.assertIn('official_result_unavailable', self.run_trial()['holds'])
        self.latest = deepcopy(self.timed)
        self.revisions = ['6' * 64]
        self.assertIn('official_revision_mismatch', self.run_trial()['holds'])
        self.revisions = [REVISION]
        self.assertEqual(self.run_trial(at=datetime.fromisoformat(RESULT_AT))['coverage']['paired_races'], 0)

    def test_timing_revision_isolated_from_outcome_and_missing_back_is_explicit(self):
        self.timed['result_revision_evidence_sha256'] = '9' * 64
        self.truth['back_leader'] = None
        report = self.run_trial()
        self.assertIn('official_timing_result_held', report['holds'])
        self.assertIn('missing_official_final_back', report['holds'])
        self.assertEqual(report['state'], 'SCORED')
        self.assertEqual(report['coverage']['paired_timed_rider_starts'], 0)
        self.assertEqual(report['scores']['control'].keys(), {'trifecta', 'exacta', 'winner'})

    def test_incomplete_market_and_asymmetric_timing_are_not_treated_as_pairs(self):
        self.trial['arms']['off_track_humidity']['half_lap_times'].pop('3')
        report = self.run_trial()
        self.assertIn('forecast_half_lap_held', report['holds'])
        self.assertEqual(report['coverage']['paired_races'], 1)
        self.trial['arms']['off_track_humidity']['trifecta'].pop('3-1-2')
        report = self.run_trial()
        self.assertIn('forecast_distribution_held', report['holds'])
        self.assertEqual(report['coverage']['paired_races'], 0)

    def test_singleton_timing_does_not_release_individual_error(self):
        self.timed['result_rows'] = self.timed['result_rows'][:1]
        report = self.run_trial()
        self.assertEqual(report['coverage']['paired_timed_rider_starts'], 1)
        self.assertIn('insufficient_half_lap_aggregation', report['holds'])
        self.assertEqual(report['half_lap'], {})

    def test_native_predict_arm_laws_match_the_official_scoring_contract(self):
        from race_ai.gorical.model import SimulationConfig, predict

        card = dict(race_id=RACE, inputs_as_of=INPUT, cutoff_at=CUTOFF, context={'lap_m': 400},
                    entrants=[dict(number=car, rider_id=f'fixture-{car}') for car in range(1, 4)])
        cfg = SimulationConfig(trials=40, max_trials=40)
        varying = card | {'context': card['context'] | {'humidity_pct': 82}}
        self.trial['arms'] = dict(
            control=predict(card, [], seed=65, config=cfg, include_half_lap_times=True),
            off_track_humidity=predict(varying, [], seed=65, config=cfg, include_half_lap_times=True),
        )
        self.assertEqual(self.run_trial()['state'], 'SCORED')
