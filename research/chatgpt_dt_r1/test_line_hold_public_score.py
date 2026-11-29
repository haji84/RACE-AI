"""Only invented forecasts and result snapshots are used here."""
from copy import deepcopy
import unittest

from research.chatgpt_dt_r1 import line_hold_public_score as scorer
from research.chatgpt_dt_r1 import public_shortlists
from research.chatgpt_dt_r1.test_public_shortlists import sample


DAY = '2030-01-15'
CUTOFF = f'{DAY}T13:00:00+09:00'
SOURCE = f'{DAY}T09:00:00+09:00'
SELECTED = f'{DAY}T13:04:00+09:00'
OBSERVED = f'{DAY}T13:39:00+09:00'
NOW = f'{DAY}T14:00:00+09:00'


def fixtures(count=1, cars=(1, 2, 3)):
    forecasts, selections, entries = {}, {}, []
    for number in range(1, count + 1):
        rid = f'2030011562{number:02d}'
        forecast = dict(sample(cars=cars), race_id=rid, day=DAY)
        forecasts[rid] = forecast
        selections[rid] = public_shortlists.select(forecast, cutoff_at=CUTOFF, source_at=SOURCE,
                                                   selected_at=SELECTED)
        order = [3, 2, 1]
        comparison = dict(race_id=rid, authority='cross_source_reference',
            comparison_scope='POST_CUTOFF_REFERENCE', observed_at=OBSERVED, winning_3t=order,
            winning_2t=order[:2], payouts_100yen={'2t': 130, '3t': 250},
            sources=[dict(source_id='kdreams', checked_at=OBSERVED,
                url=f'https://keirin.kdreams.jp/hiroshima/racedetail/62203001150100{number:02d}/?pageType=result'),
                dict(source_id='netkeirin', checked_at=OBSERVED,
                url=f'https://keirin.netkeiba.com/race/result/?race_id={rid}')])
        entries.append(dict(race_id=rid, state='matched', comparison=comparison))
    return forecasts, selections, dict(schema='KEIRIN_PUBLISHED_RESULTS_V1', date=DAY,
                                       checked_at=OBSERVED, races=entries)


def roster_for(selections):
    rows = [dict(race_id=rid, date=DAY, venue='架空会場', race_no=int(rid[-2:]),
                 published_cutoff_at=selection['cutoff_at'],
                 source_url=f'https://keirin.kdreams.jp/hiroshima/racedetail/62203001150100{rid[-2:]}/',
                 observed_riders=[dict(number=number) for number in selection['starter_cars']])
            for rid, selection in selections.items()]
    return dict(schema='KEIRIN_PUBLIC_RESULT_ROSTER_V1', date=DAY, generated_at=SOURCE,
                forecast_asset_sha256='a'*64, races=rows)


class LineHoldPublicScoreTests(unittest.TestCase):
    def test_attainable_prefixes_score_on_common_races_without_leaking_tickets(self):
        forecasts, selections, results = fixtures()
        report = scorer.score(forecasts, selections, day=DAY, results=results, now=NOW,
                              roster=roster_for(selections))
        self.assertEqual(report['common_scorable'], 1)
        self.assertEqual({k: cell['hits'] for k, cell in report['trifecta'].items()},
                         {'1': 0, '2': 0, '4': 0, '9': 1, '12': 1})
        self.assertEqual(report['fixed_prefix_shortfalls']['trifecta'], {'9': 1, '12': 1})
        self.assertEqual(report['adaptive_trifecta']['hits'], 0)
        self.assertFalse(report['official_result_authenticated'])
        self.assertNotIn(next(iter(forecasts)), str(report))
        self.assertNotIn('probability', str(report))

    def test_result_states_are_disjoint_and_invalid_matches_never_score(self):
        forecasts, selections, results = fixtures(6)
        rid = list(forecasts)
        results['races'][1] = dict(race_id=rid[1], state='held', reason='source_disagreement')
        results['races'][2] = dict(race_id=rid[2], state='pending', reason='result_unpublished')
        results['races'][3]['comparison']['sources'][1]['source_id'] = 'kdreams'
        results['races'][4]['comparison']['winning_3t'] = [3, 2, 9]
        results['races'].pop()
        report = scorer.score(forecasts, selections, day=DAY, results=results, now=NOW,
                              roster=roster_for(selections))
        self.assertEqual(report['result_states'],
                         dict(matched=1, held=1, pending=1, malformed=2, missing=1, roster_unverified=0))
        self.assertEqual(report['common_scorable'], 1)

    def test_adaptive_and_fixed_exacta_share_the_validated_common_denominator(self):
        forecasts, selections, results = fixtures(cars=(1, 2, 3, 4, 5, 6, 7))
        proof = results['races'][0]['comparison']
        proof.update(winning_3t=[1, 2, 3], winning_2t=[1, 2])
        report = scorer.score(forecasts, selections, day=DAY, results=results, now=NOW,
                              roster=roster_for(selections))
        self.assertEqual(report['adaptive_trifecta']['hits'], 1)
        self.assertEqual(report['adaptive_trifecta']['scored_points'], 12)
        self.assertEqual(report['exacta']['1']['hits'], 1)
        self.assertEqual(report['exacta']['2']['predicted_rate'], 1.)
        self.assertEqual(report['fixed_prefix_shortfalls'], {'trifecta': {}, 'exacta': {}})

    def test_missing_snapshot_and_empty_coverage_remain_pending(self):
        forecasts, selections, _ = fixtures()
        report = scorer.score(forecasts, selections, day=DAY, results=None, now=NOW)
        self.assertEqual(report['result_states']['missing'], 1)
        self.assertEqual(report['common_scorable'], 0)
        self.assertIsNone(report['trifecta']['1']['predicted_rate'])

    def test_selection_and_model_tampering_fail_closed(self):
        forecasts, selections, _ = fixtures()
        rid = next(iter(forecasts))
        for selection_change in (dict(tickets=[[3, 2, 1]]), dict(source_at=CUTOFF),
                                 dict(selected_at=f'{DAY}T15:00:00+09:00'), dict(starter_cars=[True, 2, 3])):
            with self.subTest(selection_change=selection_change), self.assertRaises(ValueError):
                scorer.score(forecasts, {rid: dict(selections[rid], **selection_change)},
                             day=DAY, results=None, now=NOW)
        for forecast_change in (dict(model_sha256='1'*64), dict(cohort='prospective')):
            with self.subTest(forecast_change=forecast_change), self.assertRaises(ValueError):
                scorer.score({rid: dict(forecasts[rid], **forecast_change)}, selections,
                             day=DAY, results=None, now=NOW)

    def test_rejects_snapshot_duplicates_wrong_day_and_future_receipt(self):
        forecasts, selections, results = fixtures()
        variants = (dict(results, races=results['races'] * 2),
                    dict(results, date='2030-01-14'),
                    dict(results, checked_at=f'{DAY}T14:10:00+09:00'))
        for value in variants:
            with self.assertRaises(ValueError):
                scorer.score(forecasts, selections, day=DAY, results=value, now=NOW)

    def test_source_observation_at_or_before_original_cutoff_is_malformed(self):
        forecasts, selections, results = fixtures()
        for invalid_time in (SOURCE, CUTOFF):
            altered = deepcopy(results)
            altered['races'][0]['comparison']['sources'][0]['checked_at'] = invalid_time
            report = scorer.score(forecasts, selections, day=DAY, results=altered, now=NOW,
                                  roster=roster_for(selections))
            self.assertEqual(report['result_states']['malformed'], 1)
            self.assertEqual(report['common_scorable'], 0)

    def test_roster_must_match_exact_cutoff_and_all_starters(self):
        forecasts, selections, results = fixtures(cars=(1, 2, 3, 4, 5, 6, 7))
        roster = roster_for(selections)
        other_starter = deepcopy(roster)
        other_starter['races'][0]['observed_riders'][-1]['number'] = 8
        other_cutoff = deepcopy(roster)
        other_cutoff['races'][0]['published_cutoff_at'] = f'{DAY}T13:01:00+09:00'
        for source in (None, other_cutoff, other_starter, dict(roster, generated_at=NOW),
                       dict(roster, races=roster['races'] * 2)):
            with self.subTest(roster_case=source is None):
                report = scorer.score(forecasts, selections, day=DAY, results=results, now=NOW, roster=source)
                self.assertEqual(report['result_states']['roster_unverified'], 1)
                self.assertEqual(report['common_scorable'], 0)

    def test_day_review_with_two_cutoffs_requires_both_provider_observations_after_later_cutoff(self):
        forecasts, selections, results = fixtures()
        for displayed_cutoff in (f'{DAY}T12:58:00+09:00', f'{DAY}T13:02:00+09:00'):
            roster = roster_for(selections)
            roster['races'][0]['published_cutoff_at'] = displayed_cutoff
            report = scorer.score(forecasts, selections, day=DAY, results=results, now=NOW, roster=roster,
                                  allow_distinct_cutoffs=True)
            self.assertEqual(report['common_scorable'], 1)
            self.assertEqual(report['cutoff_evidence']['distinct_cutoffs_scored'], 1)
            early_observation = deepcopy(results)
            early_observation['races'][0]['comparison']['observed_at'] = max(CUTOFF, displayed_cutoff)
            rejected = scorer.score(forecasts, selections, day=DAY, results=early_observation, now=NOW,
                                    roster=roster, allow_distinct_cutoffs=True)
            self.assertEqual(rejected['result_states']['malformed'], 1)
            for source_time in (min(CUTOFF, displayed_cutoff), max(CUTOFF, displayed_cutoff)):
                early = deepcopy(results)
                early['races'][0]['comparison']['sources'][0]['checked_at'] = source_time
                rejected = scorer.score(forecasts, selections, day=DAY, results=early, now=NOW, roster=roster,
                                        allow_distinct_cutoffs=True)
                self.assertEqual(rejected['result_states']['malformed'], 1)
                self.assertEqual(rejected['common_scorable'], 0)
            roster['races'][0]['observed_riders'][-1]['number'] = 7
            wrong_starter = scorer.score(forecasts, selections, day=DAY, results=results, now=NOW, roster=roster,
                                         allow_distinct_cutoffs=True)
            self.assertEqual(wrong_starter['result_states']['roster_unverified'], 1)

    def test_day_review_rejects_a_display_cutoff_from_another_jst_day(self):
        forecasts, selections, results = fixtures()
        roster = roster_for(selections)
        roster['races'][0]['published_cutoff_at'] = '2030-01-14T23:58:00+09:00'
        report = scorer.score(forecasts, selections, day=DAY, results=results, now=NOW, roster=roster,
                              allow_distinct_cutoffs=True)
        self.assertEqual(report['result_states']['malformed'], 1)
        self.assertEqual(report['common_scorable'], 0)

    def test_absent_roster_does_not_change_existing_pending_state(self):
        forecasts, selections, results = fixtures()
        rid = next(iter(forecasts))
        results['races'] = [dict(race_id=rid, state='pending', reason='result_unpublished')]
        report = scorer.score(forecasts, selections, day=DAY, results=results, now=NOW, roster=None)
        self.assertEqual(report['result_states']['pending'], 1)
        self.assertEqual(report['result_states']['roster_unverified'], 0)


if __name__ == '__main__':
    unittest.main()
