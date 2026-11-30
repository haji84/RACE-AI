"""Check population binding and the public boundary using invented outcomes."""
from copy import deepcopy
import json
import unittest

from research.chatgpt_dt_r1 import fixed_one_probability_audit as stored
from research.chatgpt_dt_r1.test_fixed_one_probability_audit import forecast, outcome
from scripts import keirin_dt_r1_probability_rollup as rollup


def sample(day, case, first_probability, *, hit):
    race_id = day.replace('-', '') + '24' + str(case).zfill(2)
    entry = dict(forecast(race_id), day=day, prediction_at=f'{day}T10:40:00+09:00',
                 cutoff_at=f'{day}T11:02:00+09:00')
    for ticket in entry['trifectas']:
        ticket['probability'] = first_probability if ticket['cars'] == [1, 2, 3] else (1 - first_probability) / 5
    entry['exactas'] = [dict(cars=t['cars'][:2], probability=t['probability']) for t in entry['trifectas']]
    result = dict(outcome(race_id), day=day, top3=[1, 2, 3] if hit else [3, 2, 1])
    result['probability_evidence'].update(result_at=f'{day}T11:07:00+09:00',
        official_result_observed_at=f'{day}T11:06:00+09:00', cipher_sha256=f'{case:064x}')
    return stored._observe(entry, result, f'{case + 100:064x}')


def packet(day, run, cases):
    safe = dict(day_jst=day, reader_run_id=run, model_sha256=rollup.MODEL_SHA, schema=stored.SCHEMA,
        registered_races=len(cases) + 1, replayed_forecasts=len(cases), scored_races=len(cases),
        state='SEALED', calibration_status='MEASUREMENT_ONLY')
    return dict(safe, safe_report=dict(safe), markets={market: stored._summarize(cases, market)
                                                       for market in stored.MARKETS})


class FixedOneRollupTests(unittest.TestCase):
    def setUp(self):
        self.first = '2026-11-28'
        self.last = '2026-11-29'
        self.pins = {self.first: rollup.AuditPin('first', '123', 2, 'a' * 64),
                     self.last: rollup.AuditPin('last', '456', 1, 'b' * 64)}
        self.packets = {
            self.first: packet(self.first, '123', [sample(self.first, 1, .91, hit=True),
                                                   sample(self.first, 2, .65, hit=False)]),
            self.last: packet(self.last, '456', [sample(self.last, 3, .82, hit=True)]),
        }

    def test_thresholds_and_brier_use_all_verified_rows_and_publish_only_aggregates(self):
        result = rollup.combine(self.packets, pins=self.pins)
        tri = result['markets']['trifecta']
        self.assertEqual(result['registered_races'], 5)
        self.assertEqual(result['scored_races'], 3)
        self.assertEqual(tri['hits'], 2)
        self.assertEqual(tri['raw_thresholds'], [{'at_least': .9, 'n': 1, 'hits': 1},
                                                 {'at_least': .8, 'n': 2, 'hits': 2},
                                                 {'at_least': .6, 'n': 3, 'hits': 2}])
        self.assertAlmostEqual(tri['binary_brier'], ((.91 - 1)**2 + .65**2 + (.82 - 1)**2) / 3, places=6)
        raw = json.dumps(result)
        for forbidden in ('observations', 'selected_tickets', 'race_id', '202611282401', '0.91', 'forecast_cipher_sha256'):
            self.assertNotIn(forbidden, raw)

    def test_rejects_missing_date_wrong_original_count_and_inconsistent_market_lineage(self):
        with self.assertRaisesRegex(ValueError, 'ROLLUP_DAYS'):
            rollup.combine({self.first: self.packets[self.first]}, pins=self.pins)
        for field, changed, reason in (
                ('reader_run_id', '789', 'ROLLUP_REPORT_IDENTITY'),
                ('scored_races', 2, 'ROLLUP_REPORT_IDENTITY')):
            modified = deepcopy(self.packets)
            modified[self.last][field] = modified[self.last]['safe_report'][field] = changed
            with self.assertRaisesRegex(ValueError, reason):
                rollup.combine(modified, pins=self.pins)
        modified = deepcopy(self.packets)
        modified[self.last]['markets']['exacta']['observations'][0]['forecast_cipher_sha256'] = 'f' * 64
        with self.assertRaisesRegex(ValueError, 'ROLLUP_SHARED_RESULT_AND_FORECAST'):
            rollup.combine(modified, pins=self.pins)

    def test_late_forecast_does_not_enter_the_frozen_cohort(self):
        self.packets[self.last]['markets']['exacta']['observations'][0]['prediction_at'] = f'{self.last}T10:55:00+09:00'
        with self.assertRaisesRegex(ValueError, 'ROLLUP_RESULT_CLOCK'):
            rollup.combine(self.packets, pins=self.pins)
