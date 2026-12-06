from copy import deepcopy
from datetime import date, datetime, timedelta
import unittest

from race_ai.gorical.completed_activity import completed_activity_days
from research.chatgpt_dt_r1.official_inputs import IDENTITY_NAMESPACE
from research.chatgpt_dt_r1.policy import digest


AT = datetime.fromisoformat('2026-12-03T15:10:00+00:00')  # Dec 4 JST.
TARGET_DAY = date(2026, 12, 4)


def _source(age, cars=(1, 2, 3, 4, 5), race=1):
    day = (TARGET_DAY - timedelta(days=age)).isoformat()
    riders = []
    for identity, car in enumerate(cars, 100001):
        registration = str(identity)
        riders.append(dict(car=car, official_registration_id=registration, identity_usable=True,
                           identity_status='OFFICIAL_REGISTRATION_SOURCE_BOUND', identity_key=digest(
                               {'namespace': IDENTITY_NAMESPACE, 'registration': registration})))
    return dict(day=day, race_id=day.replace('-', '') + f'28{race:02}',
                cutoff_at=day + 'T00:30:00+09:00', available_at=day + 'T00:01:00+09:00',
                source_verified_at=day + 'T00:05:00+09:00', source_admission_status='ADMITTED',
                pre_cutoff_authenticated=True, source_available_at_verified=True, source_attestation_sha256='a'*64,
                identity_scope=IDENTITY_NAMESPACE, field_size=len(riders), riders=riders)


def _past(age=1, *, race=1, statuses=None, ranks=None):
    source = _source(age, (2, 4, 1, 5, 3), race)
    statuses = statuses or ('FINISHED',)*5
    ranks = ranks or (1, 1, 3, 4, 5)
    return dict(source, official_result_authenticated=True, result_admission_status='ADMITTED',
                source_original_evidence_sha256='b'*64, result_source_sha256='c'*64,
                result_revision_evidence_sha256='d'*64,
                result_source_observed_at=source['day'] + 'T01:00:00+09:00',
                result_at=source['day'] + 'T02:00:00+09:00',
                result_rows=[dict(car=rider['car'], status=status, rank=rank, cancelled=False, absence=False)
                             for rider, status, rank in zip(source['riders'], statuses, ranks, strict=True)])


class GoricalCompletedActivityTests(unittest.TestCase):
    def test_ambiguous_chiba_history_cannot_enter_through_extra_completions(self):
        prior = _past()
        chiba = dict(prior, race_id=prior['race_id'][:8] + '3201', venue_code='32')
        self.assertEqual(completed_activity_days(_source(0), [chiba], [], AT), {})

    def test_verified_dead_heat_and_partial_dnf_use_registered_rider_not_car_number(self):
        dead_heat = _past()
        with_dnf = _past(6, statuses=('FALL_FINISHED', 'DISQUALIFIED', 'FINISHED', 'FALL_DNF', 'OTHER_DNF'),
                         ranks=(1, None, 2, None, None))
        clean = _past(2, ranks=(1, 2, 3, 4, 5))
        history = [with_dnf, deepcopy(with_dnf), dead_heat, clean, _past(1, race=2), _past(7), _past(0)]
        original = deepcopy(history)
        self.assertEqual(completed_activity_days(_source(0), history, [], AT),
                         {1: (1, 1, 6), 2: (1, 1), 3: (1, 1, 6), 4: (1, 1), 5: (1, 1)})
        self.assertEqual(history, original)
        self.assertEqual(completed_activity_days(_source(0), history, [{'race_id': dead_heat['race_id']}], AT),
                         {1: (1, 6), 2: (1,), 3: (1, 6), 4: (1,), 5: (1,)})

    def test_incomplete_roster_invalid_rank_or_status_and_conflicting_revision_hold_race(self):
        row = _past()
        incomplete = dict(row, result_rows=row['result_rows'][:-1])
        duplicate_car = dict(row, result_rows=row['result_rows'][:-1] + [row['result_rows'][0]])
        bad_place = _past(ranks=(1, 2, 3, 4, 4.0))
        skipped_place = _past(ranks=(1, 2, 2, 5, 5))
        unresolved = _past(statuses=('FINISHED',)*4 + ('UNKNOWN',), ranks=(1, 1, 3, 4, None))
        ambiguous_identity = deepcopy(row)
        ambiguous_identity['riders'][0]['identity_usable'] = False
        corrected = dict(row, result_revision_evidence_sha256='e'*64)
        cases = dict(incomplete=[incomplete], duplicate_car=[duplicate_car], bad_place=[bad_place],
                     skipped_place=[skipped_place], unresolved=[unresolved], ambiguous_identity=[ambiguous_identity],
                     corrected_first=[corrected, row], corrected_last=[row, corrected])
        for case, rows in cases.items():
            with self.subTest(case=case):
                self.assertEqual(completed_activity_days(_source(0), rows, [], AT), {})

    def test_rechecks_original_and_result_clock_bounds_before_learning(self):
        row = _past()
        cases = (
            dict(result_at=AT.isoformat()), dict(result_at=(AT + timedelta(seconds=1)).isoformat()),
            dict(result_source_observed_at=row['cutoff_at']),
            dict(result_source_observed_at='2026-12-03T02:01:00+09:00'),
            dict(source_verified_at=row['cutoff_at']), dict(available_at=row['cutoff_at']),
            dict(pre_cutoff_authenticated=False), dict(source_available_at_verified=False),
            dict(official_result_authenticated=False), dict(result_admission_status='HELD'),
            dict(result_revision_evidence_sha256=None), dict(source_original_evidence_sha256=None),
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.assertEqual(completed_activity_days(_source(0), [dict(row, **overrides)], [], AT), {})
        almost = dict(row, result_at=(AT - timedelta(microseconds=1)).isoformat())
        self.assertEqual(completed_activity_days(_source(0), [almost], [], AT), {car: (1,) for car in range(1, 6)})
        self.assertEqual(completed_activity_days(_source(0), [row], [], AT + timedelta(minutes=6)), {})
        with self.assertRaises(ValueError):
            completed_activity_days(_source(0), [row], [], AT.replace(tzinfo=None))
