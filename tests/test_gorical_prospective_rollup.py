"""Compare pooled matched forecasts and uncertainty using only fixture scores."""

from itertools import permutations
from math import fsum
import unittest

from race_ai.gorical.prospective_rollup import summarize_matched_days
from race_ai.gorical.replay import _summarize, paired_day_interval, race_metrics


DAY_1, DAY_2 = '2026-12-05', '2026-12-06'
DT = ('gorical-motion-v2', 'dt_r1', 'chatgpt-dt-r1', 'a' * 64, 'b' * 64)
CODEX = ('gorical-motion-v2', 'codex', 'learned-order', 'c' * 64, 'd' * 64)


def _score(probability, *, hit=True, market='trifecta'):
    depth, top_k = (3, 4) if market == 'trifecta' else (2, 2)
    tickets = list(permutations((1, 2, 3, 4), depth))
    favorite = tickets[0 if hit else -1]
    distribution = {
        '-'.join(map(str, ticket)): probability if ticket == favorite else (1 - probability) / (len(tickets) - 1)
        for ticket in tickets
    }
    return race_metrics(distribution, tickets[0], top_k=top_k)


class GoricalProspectiveRollupTests(unittest.TestCase):
    def test_one_day_or_no_pairs_leaves_interval_unavailable(self):
        pair = _score(.6), _score(.55)
        data = {
            DAY_1: {DT: {'trifecta': [pair]}},
            DAY_2: {DT: {'trifecta': []}, CODEX: {'exacta': []}},
        }
        group, = summarize_matched_days(data)
        self.assertEqual((group['paired_races'], group['paired_days']), (1, 1))
        self.assertTrue(group['information_clock_shared'])
        self.assertTrue(group['previous_results_replayed_for_existing'])
        self.assertIsNone(group['scores']['trifecta']['paired_jst_day_log_loss_ci95'])
        self.assertEqual(summarize_matched_days({}), [])

    def test_gorione_keeps_its_pin_and_marks_verified_history(self):
        gorione = (DT[0], 'gorione', DT[2], 'e' * 64, 'f' * 64)
        pair = (_score(.6), _score(.55))
        grouped = {row['arm']: row for row in summarize_matched_days({
            DAY_1: {DT: {'trifecta': [pair]}, gorione: {'trifecta': [pair]}}
        })}
        self.assertEqual(set(grouped), {'dt_r1', 'gorione'})
        self.assertEqual(grouped['gorione']['model_sha256'], gorione[3])
        self.assertTrue(grouped['gorione']['previous_results_replayed_for_existing'])

    def test_unequal_daily_sizes_are_pooled_and_intervals_cluster_by_day(self):
        first = [(_score(.61), _score(.57))]
        second = [(_score(.64, hit=False), _score(.55)),
                  (_score(.62, hit=False), _score(.44, hit=False))]
        exacta = [(_score(.73, market='exacta'), _score(.49, market='exacta'))]
        data = {
            DAY_1: {DT: {'trifecta': first}},
            DAY_2: {DT: {'trifecta': second, 'exacta': exacta}},
        }
        group, = summarize_matched_days(data)
        self.assertEqual((group['paired_races'], group['paired_days']), (3, 2))
        trifecta = group['scores']['trifecta']
        self.assertEqual(trifecta['gorical'], _summarize([a for a, _ in first + second]))
        self.assertEqual(trifecta['existing'], _summarize([b for _, b in first + second]))
        intervals = {
            day: [(a['log_loss'], b['log_loss']) for a, b in pairs]
            for day, pairs in ((DAY_1, first), (DAY_2, second))
        }
        self.assertEqual(trifecta['paired_jst_day_log_loss_ci95'], paired_day_interval(intervals))
        self.assertAlmostEqual(trifecta['gorical_minus_existing_log_loss'],
                               fsum(a['log_loss'] - b['log_loss'] for a, b in first + second) / 3)
        pooled = trifecta['gorical']['ece_10_equal_width']
        day_calibration = [_summarize([a for a, _ in pairs])['ece_10_equal_width'] for pairs in (first, second)]
        self.assertNotAlmostEqual(pooled, fsum(day_calibration) / 2)
        self.assertNotAlmostEqual(pooled, (day_calibration[0] + 2 * day_calibration[1]) / 3)
        exact = group['scores']['exacta']
        self.assertEqual((exact['gorical']['races'], exact['existing']['races'], exact['paired_days']), (1, 1, 1))
        self.assertIsNone(exact['paired_jst_day_log_loss_ci95'])

    def test_versions_and_markets_stay_separate_under_reordered_input(self):
        modified_file = (*DT[:4], 'e' * 64)
        modified_gorical = ('gorical-motion-v3', *DT[1:])
        first = (_score(.71), _score(.55))
        second = (_score(.49, hit=False), _score(.69))
        exacta = (_score(.52, market='exacta'), _score(.48, market='exacta'))
        forward = {
            DAY_1: {DT: {'trifecta': [first, second]}, modified_file: {'trifecta': [first]},
                    CODEX: {'exacta': [exacta]}, modified_gorical: {'trifecta': [first]}},
            DAY_2: {DT: {'trifecta': [second]}},
        }
        reverse = {
            day: {key: {market: list(reversed(pairs)) for market, pairs in reversed(list(markets.items()))}
                  for key, markets in reversed(list(groups.items()))}
            for day, groups in reversed(list(forward.items()))
        }
        reports = summarize_matched_days(forward)
        self.assertEqual(reports, summarize_matched_days(reverse))
        self.assertEqual(len(reports), 4)
        actual = {(row['gorical_model_version'], row['arm'], row['model_id'],
                   row['model_sha256'], row['model_file_sha256']): row for row in reports}
        self.assertEqual(actual[DT]['paired_races'], 3)
        self.assertEqual(actual[modified_file]['paired_races'], 1)
        self.assertEqual(actual[modified_gorical]['paired_races'], 1)
        self.assertEqual((actual[CODEX]['paired_races'], actual[CODEX]['paired_days']), (1, 1))
        self.assertEqual(set(actual[CODEX]['scores']), {'exacta'})
        self.assertFalse(actual[CODEX]['previous_results_replayed_for_existing'])
        for private in ('confidence', 'ticket', 'race_id'):
            self.assertNotIn(private, str(reports))
