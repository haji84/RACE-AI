from collections import Counter
from datetime import datetime, timezone
from itertools import permutations
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from race_ai.gorical import ticket_policy_review as review


def fixture_forecast():
    tickets = ['-'.join(combo) for combo in permutations('1234', 3)]
    return {'trifecta': dict(zip(tickets, [.19, .14, .13, .12, .11, .09, .07, .06, .05, .04] + [0.] * 14)),
            'marginals': {car: {} for car in '1234'}, 'simulation': {'trials': 1000}}


def at(day, hour):
    return datetime(2026, 12, day, hour, tzinfo=timezone.utc)


def case(day, race, *, revisions, clock=None):
    forecast = fixture_forecast()
    tickets = tuple(forecast['trifecta'])
    return review._Case(f'202612{day:02}86{race:02}', f'2026-12-{day:02}', clock or at(day, 1),
                        f'{day * 100 + race:064x}', forecast,
                        tuple(review._Result(available, f'{race + idx:064x}', tickets[outcome]
                                             if outcome is not None else None)
                              for idx, (available, outcome) in enumerate(revisions)))


class TicketPolicyReviewTests(unittest.TestCase):
    def test_same_day_diagnostics_and_no_public_metrics(self):
        cohorts = [case(2, 1, revisions=[(at(2, 2), 0)]), case(2, 2, revisions=[(at(2, 3), 4)])]
        public, private = review._report(cohorts, ('2026-12-02',), 'a' * 40, Counter(), at=at(3, 0))
        self.assertEqual(public['state'], 'HELD_INSUFFICIENT_CHRONOLOGICAL_SUPPORT')
        self.assertEqual(public['counts']['scored_races'], 2)
        self.assertEqual(public['counts']['candidate_paired_races'], 0)
        self.assertNotIn('default_scores', public)
        self.assertNotIn(cohorts[0].race_id, str(public))
        self.assertEqual(set(private['default_scores']), {'gorical-variable-v1', 'fixed-top4'})
        self.assertEqual(private['default_scores']['fixed-top4']['average_tickets'], 4)
        self.assertEqual(private['default_scores']['gorical-variable-v1']['main_hit1'], .5)
        self.assertFalse(private['operational_policy_changed'])

    def test_training_chronology_and_corrected_labels(self):
        pending = case(1, 1, revisions=[(at(1, 2), 0), (at(2, 1), 4), (at(2, 3), None)])
        self.assertIsNone(review._visible_result(pending, at(1, 2)))
        self.assertEqual(review._visible_result(pending, at(2, 1)).outcome, '1-2-3')
        self.assertEqual(review._visible_result(pending, at(2, 2)).outcome, '1-4-2')
        self.assertIsNone(review._visible_result(pending, at(2, 4)).outcome)

    def test_calibration_is_monotone_and_arms_preserve_main_ticket(self):
        past = [case(day, race, revisions=[(at(day, 2), race % 10)])
                for day in (1, 2) for race in range(1, 11)]
        accumulator = review._Calibration()
        for row in past:
            ranked = review._ranked(row.forecast)
            masses = review._prefix_masses(row.forecast, ranked)
            accumulator.update(row.day, [review._bin(mass) for mass in masses], ranked, row.revisions[0].outcome, 1)
        calibration = accumulator.rates()
        self.assertEqual(calibration, sorted(calibration))
        self.assertTrue(all(0 <= value <= 1 for value in calibration))
        present = [case(day, 12, revisions=[(at(day, 2), 0)]) for day in (3, 4)]
        public, private = review._report(past + present, tuple(f'2026-12-{i:02}' for i in range(1, 5)),
                                         'b' * 40, Counter(), at=at(5, 0))
        self.assertEqual(public['state'], 'REPLAYED_RESEARCH_ONLY')
        self.assertEqual(public['counts']['candidate_paired_races'], 2)
        self.assertEqual(len(private['paired_scores']), 6)
        self.assertEqual({row['main_hit1'] for row in private['paired_scores'].values()}, {1.})
        self.assertTrue(all(1 <= row['average_tickets'] <= 12 for row in private['paired_scores'].values()))

    def test_archive_slots_conflict_before_any_score_and_open_day_is_rejected(self):
        first = {'slot_sha256': '1' * 64, 'cipher_sha256': '2' * 64}
        other = dict(first, cipher_sha256='3' * 64)
        proof = {'evidence_sha256': '4' * 64, 'latest_server_evidence_at': at(2, 0).isoformat()}
        first_item, other_item = (first, b'cipher', proof), (other, b'changed', proof)
        with patch.object(review, 'verify_day_records', return_value=[first_item, first_item, other_item]), \
             patch.object(review, '_verified_payload', side_effect=lambda row, *_: (row, {'race_id': '202612028601'})), \
             patch.object(review, 'RecordStore') as store, patch.object(review, '_case') as evaluate, \
             patch.object(review, 'prefetch_day_record_blobs') as prefetch:
            store.return_value.head = 'a' * 40
            public, _ = review.run_ticket_policy_review('.', ['2026-12-02'], 'a' * 40, 'test', at=at(3, 0))
            evaluate.assert_not_called()
            self.assertEqual(public['counts']['conflicting_originals'], 1)
            self.assertEqual(public['counts']['duplicate_originals_ignored'], 1)
            with self.assertRaisesRegex(ValueError, 'CLOSED'):
                review.run_ticket_policy_review('.', ['2026-12-02'], 'a' * 40, 'test', at=at(2, 14))
            self.assertEqual(store.call_count, 1)
            prefetch.assert_called_once_with('.', 'a' * 40, '2026-12-02')


    def test_screen_holds_small_cohorts_and_requires_future_evidence_for_a_gain(self):
        base = dict(races=100, main_hit1=.1, average_tickets=6, selection_brier=.21)
        candidate = dict(base, average_tickets=4, selection_brier=.20)
        days = {f'2026-12-0{index}': [(True, True)] * 25 for index in range(1, 5)}
        self.assertEqual(review._screen_candidate(base, candidate, days)['state'],
                         'INDEPENDENT_FUTURE_VALIDATION_REQUIRED')
        self.assertEqual(review._screen_candidate(base, candidate, {'2026-12-01': days['2026-12-01']})['state'],
                         'HELD_INSUFFICIENT_PAIRED_HISTORY')
        self.assertEqual(review._screen_candidate(base, dict(candidate, main_hit1=.09), days)['state'],
                         'REJECTED_MAIN_RANK_CHANGED')
        self.assertEqual(review._screen_candidate(base, dict(candidate, selection_brier=.24), days)['state'],
                         'REJECTED_SELECTION_CALIBRATION_REGRESSION')
        worse = {day: [(False, True)] * 25 for day in days}
        self.assertEqual(review._screen_candidate(base, candidate, worse)['state'],
                         'REJECTED_SELECTED_HIT_REGRESSION')

    def test_revised_official_result_replayed_at_each_strict_boundary(self):
        race, day = '202612028601', '2026-12-02'
        original = {'race_id': race, 'evidence_sha256': '1' * 64}
        cutoff = at(2, 1).isoformat()
        first, second, late = (at(2, 2), at(2, 3), at(3, 0))
        forecast = fixture_forecast()
        payload = dict(race_id=race, day_jst=day, forecast=forecast, cutoff_at=cutoff,
                       input_at='2026-12-02T00:45:00+00:00', source_record_sha256=review.digest(original))
        proof = dict(evidence_sha256='5' * 64, latest_server_evidence_at=payload['input_at'])
        rows = [dict(race_id=race, day=day, cutoff_at=cutoff, result_at=ts.isoformat(),
                     result_revision_evidence_sha256=str(index + 2) * 64,
                     result_source_sha256='9' * 64, source_original_evidence_sha256=original['evidence_sha256'],
                     source_admission_status='ADMITTED', result_admission_status='ADMITTED',
                     official_result_authenticated=True, venue_code='86',
                     riders=[dict(car=car, official_registration_id=f'{car:06}', competition_points=90)
                             for car in range(1, 5)],
                     result_rows=[dict(car=car, rank=place, status='FINISHED')
                                  for place, car in enumerate(order, 1)])
                for index, (ts, order) in enumerate(zip((first, second, late), ((1, 2, 3, 4), (2, 1, 3, 4), (3, 2, 1, 4))))]
        store = SimpleNamespace(index={'results': {race: [
            {'observed_at': row['result_at'], 'evidence_sha256': row['result_revision_evidence_sha256']}
            for row in rows]}})

        def lookups(_store, _pem, as_of):
            allowed = [row for row in rows if review.clock(row['result_at']) < as_of]
            return (lambda _race: (original, lambda: allowed[-1],
                                   [row['result_revision_evidence_sha256'] for row in allowed])), None, None

        with patch.object(review, '_official_lookups', side_effect=lookups) as mocked:
            replayed = review._case(store, payload, proof, 'key', late, lookups(store, 'key', late)[0], Counter())
            mocked.assert_called_once_with(store, 'key', second)
        self.assertEqual([(row.available_at, row.outcome) for row in replayed.revisions],
                         [(first, '1-2-3'), (second, '2-1-3')])
        self.assertEqual(review._visible_result(replayed, second).outcome, '1-2-3')

        changed_forecast = dict(forecast, marginals={car: {} for car in '123'})
        with self.assertRaisesRegex(ValueError, 'DISTRIBUTION'):
            review._case(store, dict(payload, forecast=changed_forecast), proof, 'key', late,
                         lookups(store, 'key', late)[0], Counter())


if __name__ == '__main__':
    unittest.main()
