import unittest

from race_ai import keirin_long_replay_cards as recovered
from race_ai import keirin_nationwide_auto_generator as baseline


class RecoveredCardTests(unittest.TestCase):
    def test_unwitnessed_all_zero_home_column_is_held(self):
        riders = [{'h_count': 0, 'b_count': count} for count in (0, 12, 1, 0, 6)]
        with self.assertRaisesRegex(ValueError, 'HISTORICAL_H_NOT_WITNESSED'):
            recovered.check_home_counts(riders)
        riders[1]['h_count'] = 10
        recovered.check_home_counts(riders)

    def test_historical_ranking_shares_the_sealed_model_core(self):
        riders = [dict(car=car, athlete_id=None, mark_rank=car,
                       competition_points=80 + car, recent_form_score=0.2,
                       h_count=car, b_count=car + 1, style='NIGE') for car in range(1, 6)]
        facts = dict(competition='A1_A2', round_stage='予選', round_rule=None,
                     line_groups=[[1, 2], [3], [4, 5]], riders=riders)
        clock = '2026-11-28T05:00:00+00:00'
        source = dict(url='https://example.com/card', bytes_sha256='a' * 64, captured_at=clock)
        sealed = baseline.generate_A_B(dict(facts, schema=baseline.SCHEMA,
            race_id='202611281101', as_of=clock, published_cutoff_at='2026-11-28T05:05:00+00:00',
            cutoff_source=source, source_pages=[dict(source, kind=kind)
                for kind in ('RACECARD', 'MARKS', 'LINE')]), generated_at=clock)
        historic = recovered.rank(facts)
        self.assertEqual(historic, {arm: sealed[arm]['ranked_tickets'] for arm in ('A', 'B')})
        with self.assertRaisesRegex(ValueError, 'LINE_GROUPS_NOT_AN_EXACT_STARTER_PARTITION'):
            recovered.rank(dict(facts, line_groups=[[1, 2], [2, 3], [4, 5]]))


if __name__ == '__main__':
    unittest.main()
