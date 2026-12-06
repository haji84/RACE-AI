from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import venue_separation
from race_ai.gorical.venue_separation import previous_venue_counts
from scripts import keirin_gorical


def entrant(n):
    return {'number': n, 'rider_id': f'official:{n:06d}'}


def prior(day, venue, *riders, available_at=None, number=1):
    return dict(race_id=f"{day.replace('-', '')}{venue}{number:02}", activity_day=day,
                available_at=available_at or f'{day}T09:00:00+00:00',
                context={'venue': venue}, entrants=[entrant(rider) for rider in riders])


class PreviousVenueTests(TestCase):
    def setUp(self):
        self.card = dict(race_id='202612043811', cutoff_at='2026-12-04T11:12:00+00:00',
                         inputs_as_of='2026-12-04T10:57:00+00:00',
                         context={'venue': '38'}, entrants=[entrant(n) for n in range(1, 8)])

    def test_latest_known_venue_uses_only_earlier_available_sources_and_reports_nested_windows(self):
        rows = [
            prior('2026-12-02', '28', 1),
            prior('2026-12-02', '38', 2),
            prior('2026-11-25', '86', 3),
            prior('2026-12-03', '57', 4),
            prior('2026-12-02', '28', 5),
            prior('2026-12-03', '86', 5, available_at='2026-12-04T10:57:00+00:00'),
            prior('2026-12-04', '86', 6),
            prior('2026-11-19', '86', 7),
        ]
        counts = previous_venue_counts(self.card, rows)
        self.assertEqual(counts['target_starts'], 7)
        self.assertEqual(counts['missing_previous_starts'], 2)
        self.assertEqual(counts['same_venue_within_7_days'], 1)
        self.assertEqual(counts['different_venue_within_7_days'], 3)
        self.assertEqual(counts['geocoded_different_venue_within_7_days'], 2)
        self.assertEqual(counts['different_venue_within_14_days'], 4)
        self.assertEqual(counts['geocoded_different_venue_within_14_days'], 3)
        self.assertEqual(counts['separation_under_150_km_within_7_days'], 2)
        self.assertEqual(counts['separation_400_km_or_more_within_14_days'], 1)

    def test_new_official_target_venue_points_are_used_on_both_sides_of_separation(self):
        card = dict(self.card, race_id='202612042211', context={'venue': '22'})
        rows = [prior('2026-12-02', '26', 1), prior('2026-12-02', '34', 2),
                prior('2026-12-02', '57', 3)]
        counts = previous_venue_counts(card, rows)
        self.assertEqual(counts['different_venue_within_7_days'], 3)
        self.assertEqual(counts['geocoded_different_venue_within_7_days'], 2)
        self.assertEqual(counts['separation_under_150_km_within_7_days'], 2)

        card = dict(self.card, race_id='202612047511', context={'venue': '75'})
        counts = previous_venue_counts(card, [prior('2026-12-02', '74', 1)])
        self.assertEqual(counts['geocoded_different_venue_within_7_days'], 1)
        self.assertEqual(counts['separation_under_150_km_within_7_days'], 1)

    def test_toride_and_wakayama_use_published_facility_points(self):
        cases = (
            ('23', '26', 'under_150_km'),
            ('55', '23', '400_km_or_more'),
        )
        for target, previous, distance in cases:
            with self.subTest(target=target, previous=previous):
                card = dict(self.card, race_id=f'20261204{target}11', context={'venue': target})
                counts = previous_venue_counts(card, [prior('2026-12-02', previous, 1)])
                self.assertEqual(counts['different_venue_within_7_days'], 1)
                self.assertEqual(counts['geocoded_different_venue_within_7_days'], 1)
                self.assertEqual(counts[f'separation_{distance}_within_7_days'], 1)

    def test_prior_reference_gaps_use_only_the_latest_eligible_other_venue(self):
        rows = [
            prior('2026-12-01', '57', 1),
            prior('2026-12-03', '53', 1, available_at=self.card['inputs_as_of']),
            prior('2026-11-25', '45', 2),
            prior('2026-12-03', '38', 3),
            prior('2026-12-03', '36', 4),
            prior('2026-12-03', '53', 5),
            prior('2026-12-03', '57', 5),
            prior('2026-12-03', '61', 6),
            prior('2026-12-03', '81', 7),
        ]
        counts = previous_venue_counts(self.card, rows)
        self.assertEqual(counts['geocoded_different_venue_within_7_days'], 3)
        self.assertEqual({key: n for key, n in counts.items() if key.startswith('missing_previous_venue_point_')}, {
            'missing_previous_venue_point_57_days_1_to_7': 1,
            'missing_previous_venue_point_45_days_8_to_14': 1,
        })

        counts = previous_venue_counts(dict(self.card, context={'venue': '54'}), rows)
        self.assertFalse(any(key.startswith('missing_previous_venue_point_') for key in counts))

    def test_previous_venue_cells_require_multiple_races_and_partition_small_counts(self):
        recent = 'missing_previous_venue_point_53_days_1_to_7'
        earlier = 'missing_previous_venue_point_53_days_8_to_14'
        one_race = 'missing_previous_venue_point_57_days_1_to_7'
        counts = venue_separation._public_counts({recent: 3, earlier: 1, one_race: 4}, {
            recent: 2, earlier: 1, one_race: 1,
        })
        self.assertEqual(counts, {
            recent: 3,
            'missing_previous_venue_point_other_days_1_to_7': 4,
            'missing_previous_venue_point_other_days_8_to_14': 1,
        })

    def test_conflicting_latest_prior_venue_does_not_revive_an_older_one(self):
        rows = [prior('2026-12-01', '28', 1), prior('2026-12-02', '28', 1), prior('2026-12-02', '86', 1)]
        for order in (rows, list(reversed(rows))):
            with self.subTest(order=order):
                counts = previous_venue_counts(self.card, order)
                self.assertEqual(counts['ambiguous_previous_starts'], 1)
                self.assertEqual(counts['different_venue_within_14_days'], 0)
                self.assertEqual(counts['missing_previous_starts'], 6)


    def test_protected_reader_keeps_exact_result_history_and_emits_only_aggregate(self):
        race = self.card['race_id']
        cutoff = self.card['cutoff_at']
        index = 'f' * 40
        store = SimpleNamespace(head=index, index={'originals': {race: {'cutoff_at': cutoff}}})
        proof = {'history_receipt_sha256': 'b' * 64}
        inputs = SimpleNamespace(card=self.card, history=[prior('2026-12-02', '28', 1),
                                                         prior('2026-12-02', '53', 2),
                                                         prior('2026-12-02', '57', 3)],
                                 comparison_proof=proof)
        stdout = StringIO()
        with (patch('race_ai.gorical.venue_separation.records.RecordStore', return_value=store),
              patch('race_ai.gorical.venue_separation.records.prefetch_original_sources'),
              patch('race_ai.gorical.venue_separation.OfficialHistory'),
              patch('race_ai.gorical.venue_separation.GitHubEvidenceClient'),
              patch('race_ai.gorical.venue_separation._source_bundle', return_value=inputs) as read,
              patch.dict('os.environ', {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture'}),
              redirect_stdout(stdout)):
            result = keirin_gorical.main(['previous-venue-audit', '--repo', '.', '--day', '2026-12-04',
                                          '--index-commit', index])
        self.assertEqual(result, 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report['verified_races'], 1)
        self.assertEqual(report['counts']['geocoded_different_venue_within_7_days'], 2)
        self.assertEqual(report['counts']['missing_previous_venue_point_other_days_1_to_7'], 1)
        self.assertNotIn('missing_previous_venue_point_57_days_1_to_7', report['counts'])
        self.assertNotIn('official:000002', stdout.getvalue())
        self.assertEqual(report['input_set_sha256'], venue_separation.digest([proof]))
        self.assertNotIn('official:000001', stdout.getvalue())
        self.assertNotIn(race, stdout.getvalue())
        self.assertEqual(read.call_args.args, (store, race))
        self.assertEqual(read.call_args.kwargs['at'], self.card['inputs_as_of'])
        self.assertEqual(read.call_args.kwargs['history_lookback_days'], 14)


    def test_cutoff_that_has_not_elapsed_is_held_before_loading_rider_history(self):
        index = 'f' * 40
        race = self.card['race_id']
        observed = datetime(2026, 12, 4, 10, 56, tzinfo=timezone.utc)
        store = SimpleNamespace(head=index, index={'originals': {race: {'cutoff_at': self.card['cutoff_at']}}})
        with (patch.object(venue_separation, 'datetime', SimpleNamespace(now=lambda _: observed)),
              patch.object(venue_separation.records, 'RecordStore', return_value=store),
              patch.object(venue_separation.records, 'prefetch_original_sources'),
              patch.object(venue_separation, 'OfficialHistory'),
              patch.object(venue_separation, 'GitHubEvidenceClient'),
              patch.object(venue_separation, '_source_bundle') as read):
            report = venue_separation.run_venue_separation_audit('.', '2026-12-04', index, b'fixture', count=1)
        self.assertEqual(report['verified_races'], 0)
        self.assertEqual(report['counts'], {'cutoff_clock_pending': 1})
        read.assert_not_called()
