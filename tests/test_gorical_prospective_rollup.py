"""Compare pooled matched forecasts and uncertainty using only fixture scores."""

from itertools import permutations
from math import fsum
import unittest

from race_ai.gorical import prospective_rollup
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
    def test_common_races_share_each_denominator_and_keep_exact_model_versions(self):
        gorione = ('gorione', DT[2], 'e' * 64, 'f' * 64)
        version = DT[0]

        def race(probability):
            return {
                identity: {
                    market: (_score(probability, market=market), _score(other, market=market))
                    for market in ('trifecta', 'exacta')
                }
                for identity, other in ((DT[1:], .4), (CODEX[1:], .5), (gorione, .6))
            }

        first, second, changed = race(.72), race(.50), race(.60)
        changed[(*CODEX[1:4], 'f' * 64)] = changed.pop(CODEX[1:])
        inputs = {
            DAY_1: {'prepared_races': 3, 'pairs': [(version, first), (version, changed)]},
            DAY_2: {'prepared_races': 2, 'pairs': [(version, second)]},
        }
        report = prospective_rollup.summarize_common_matched_days(inputs)
        self.assertEqual((report['prepared_races'], report['paired_races'], report['paired_jst_days']), (5, 3, 2))
        self.assertEqual([row['paired_races'] for row in report['days']], [2, 1])
        first_group, other_group = sorted(report['cohorts'], key=lambda group: -group['paired_races'])
        self.assertEqual((first_group['paired_races'], first_group['paired_jst_days']), (2, 2))
        self.assertEqual((other_group['paired_races'], other_group['paired_jst_days']), (1, 1))
        for market in ('trifecta', 'exacta'):
            scores = [arm['scores'][market] for arm in first_group['model_comparisons']]
            expected = _summarize([first[DT[1:]][market][0], second[DT[1:]][market][0]])
            self.assertEqual([row['gorical'] for row in scores], [expected] * 3)
            self.assertEqual({row['existing']['races'] for row in scores}, {2})
        reverse = {day: dict(data, pairs=list(reversed(data['pairs'])))
                   for day, data in reversed(list(inputs.items()))}
        self.assertEqual(report, prospective_rollup.summarize_common_matched_days(reverse))

    def test_common_summary_rejects_partial_cases_instead_of_assembling_a_cohort(self):
        pair = _score(.6), _score(.55)
        inputs = {DAY_1: {'prepared_races': 1, 'pairs': [(DT[0], {DT[1:]: {'trifecta': pair}})]}}
        with self.assertRaisesRegex(ValueError, 'COMMON_MATCHED'):
            prospective_rollup.summarize_common_matched_days(inputs)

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
        self.assertEqual(group['scores']['trifecta']['gorical_minus_existing_hit1_rate'], 0)
        self.assertIsNone(group['scores']['trifecta']['paired_jst_day_hit1_ci95'])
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
        hit_intervals = {
            day: [(a['hit1'], b['hit1']) for a, b in pairs]
            for day, pairs in ((DAY_1, first), (DAY_2, second))
        }
        self.assertAlmostEqual(trifecta['gorical_minus_existing_hit1_rate'], -1 / 3)
        self.assertEqual(trifecta['paired_jst_day_hit1_ci95'], paired_day_interval(hit_intervals))
        pooled = trifecta['gorical']['ece_10_equal_width']
        day_calibration = [_summarize([a for a, _ in pairs])['ece_10_equal_width'] for pairs in (first, second)]
        self.assertNotAlmostEqual(pooled, fsum(day_calibration) / 2)
        self.assertNotAlmostEqual(pooled, (day_calibration[0] + 2 * day_calibration[1]) / 3)
        exact = group['scores']['exacta']
        self.assertEqual((exact['gorical']['races'], exact['existing']['races'], exact['paired_days']), (1, 1, 1))
        self.assertIsNone(exact['paired_jst_day_log_loss_ci95'])
        self.assertEqual(exact['gorical_minus_existing_hit1_rate'], 0)
        self.assertIsNone(exact['paired_jst_day_hit1_ci95'])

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
