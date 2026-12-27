import json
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

    def test_winticket_published_zero_is_distinct_from_missing_home(self):
        rid = '202606011103'
        cutoff = '2026-06-01T16:48:00+09:00'
        names = {1: '架空太郎', 2: '架空花子'}
        riders = [dict(car=car, competition_points=81, recent_form_score=.25, b_count=4) for car in names]
        entries = [dict(number=car, raceId='031120260601', absent=False, playerId=str(car)) for car in names]
        players = [dict(id=str(car), name=name) for car, name in names.items()]
        records = [dict(playerId=str(car), racePoint=81, firstRate=25, back=4, home=0, hasHome=True)
                   for car in names]
        query = dict(queryKey=['keirin/race/common', 'FETCH_KEIRIN_RACE',
                              dict(cupId='2026053011', index=3, raceNumber=3)],
                     state=dict(data=dict(entries=entries, players=players, records=records,
                         schedule=dict(id='2026060111', date='20260601', cupId='2026053011', index=3),
                         race=dict(id='031120260601', scheduleId='2026060111', number=3, closeAt=1780300080))))
        url = 'https://www.winticket.jp/keirin/hakodate/racecard/2026053011/3/3'

        def raw():
            state = json.dumps(dict(tanStackQuery=dict(queries=[query])))
            return f'<head><link rel="canonical" href="{url}"></head><script>window.__PRELOADED_STATE__ = {state}</script>'.encode()

        self.assertEqual(recovered._winticket_home_counts(raw(), rid, cutoff, names, riders)[0], {1: 0, 2: 0})
        records[1]['hasHome'] = False
        with self.assertRaisesRegex(ValueError, 'WINTICKET_H_NOT_PUBLISHED'):
            recovered._winticket_home_counts(raw(), rid, cutoff, names, riders)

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

    def test_official_home_witness_must_describe_the_target_race_at_its_historical_clock(self):
        source = dict(mode='VISIBLE_PUBLIC_BROWSER_MANUAL_TRANSCRIPTION', publisher='KEIRIN.JP',
            schedule_url='https://keirin.jp/pc/raceschedule?scym=01&scyy=2023',
            display_url='https://keirin.jp/pc/racelive', displayed_updated_at='2023-01-15T07:03:00+09:00',
            published_cutoff_at='2023-01-15T19:27:00+09:00', published_start_at='2023-01-15T19:30:00+09:00',
            observed_at='2026-12-06T22:52:00+09:00')
        rid = '202301151310'
        card = dict(schema=recovered.OFFICIAL_MANUAL_CARD, race_id=rid, race_day='2023-01-15',
                    venue_code='13', race_number=10, source=source, riders=[
                        dict(car=1, name='架空 太郎', competition_points=81.43, h_count=11,
                             win_rate_percent=16, b_count=5)])
        comparison = (rid, '2023-01-15T19:25:00+09:00', {1: '架空太郎'}, [
            dict(car=1, competition_points=81.44, recent_form_score=.166, b_count=5)])
        self.assertEqual(recovered._official_home_counts(json.dumps(card).encode(), *comparison)[0], {1: 11})
        source['displayed_updated_at'] = '2026-12-06T07:03:00+09:00'
        with self.assertRaisesRegex(ValueError, 'OFFICIAL_ARCHIVED_CARD_RACE_OR_CLOCK'):
            recovered._official_home_counts(json.dumps(card).encode(), *comparison)


if __name__ == '__main__':
    unittest.main()
