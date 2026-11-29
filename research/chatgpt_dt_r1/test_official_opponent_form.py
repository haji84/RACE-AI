"""Synthetic admission and matched support for the official opponent-form feature."""

from copy import deepcopy
from math import exp
import unittest

from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.features import _bind_feature_input
from research.chatgpt_dt_r1.official_inputs import IDENTITY_NAMESPACE
from research.chatgpt_dt_r1.official_opponent_form import opponent_form
from research.chatgpt_dt_r1.policy import digest
from research.chatgpt_dt_r1.test_official_tactics_input_audit import projection


def past(day='2026-11-28', *, number=1, entrants=((1, '000001', 100.),
         (2, '000004', 120.), (3, '000005', 80.)), outcomes=((1, 'FINISHED', 2),
         (2, 'FINISHED', 3), (3, 'FINISHED', 1))):
    def at(time):
        return f'{day}T{time}:00+09:00'

    riders = [dict(car=car, official_registration_id=registration, identity_usable=True,
                   identity_status='OFFICIAL_REGISTRATION_SOURCE_BOUND',
                   identity_key=digest(dict(namespace=IDENTITY_NAMESPACE, registration=registration)),
                   competition_points=points) for car, registration, points in entrants]
    row = dict(day=day, race_id=day.replace('-', '') + f'43{number:02d}', venue_code='43',
               cohort='prospective', identity_scope=IDENTITY_NAMESPACE, riders=riders, field_size=len(riders),
               source_admission_status='ADMITTED', result_admission_status='ADMITTED',
               source_available_at_verified=True, pre_cutoff_authenticated=True,
               official_result_authenticated=True, source_attestation_sha256='b'*64,
               result_source_sha256='c'*64, result_revision_evidence_sha256='d'*64, cutoff_at=at('14:00'),
               available_at=at('13:00'), source_verified_at=at('13:10'),
               result_source_observed_at=at('14:20'), result_at=at('14:25'),
               result_rows=[dict(car=car, status=status, rank=rank) for car, status, rank in outcomes])
    row['input_sha256'] = input_digest(row)
    return row


def target(rows):
    row = projection()
    history = sorted(rows, key=lambda race: (race['day'], race['race_id']))
    row['history_evidence']['official_support'] = dict(history_races=len(history),
        history_snapshot_sha256=digest(history), status='INDEPENDENTLY_VERIFIED' if history else 'MISSING_HISTORY',
        verification_receipt_sha256='e'*64 if history else None)
    return _bind_feature_input(row)


class OfficialOpponentFormTests(unittest.TestCase):
    def test_same_rank_against_strong_or_weak_opponent_changes_only_adjusted_form(self):
        weak = past(entrants=((1, '000001', 100.), (2, '000004', 80.), (3, '000005', 80.)))
        strong = past(entrants=((1, '000001', 100.), (2, '000004', 120.), (3, '000005', 120.)))
        against_weak = opponent_form(target([weak]), [weak])
        against_strong = opponent_form(target([strong]), [strong])
        self.assertEqual(against_strong['starts'], {1: 1, 2: 0, 3: 0})
        self.assertEqual(against_strong['pair_exposures'], against_weak['pair_exposures'])
        self.assertEqual(against_strong['pair_exposures'], 2)
        self.assertEqual(against_weak['plain'], against_strong['plain'])
        expectation = 1 / (1 + exp(2.))
        self.assertAlmostEqual(against_strong['adjusted'][1], (.5 - expectation) / 4)
        self.assertAlmostEqual(against_strong['adjusted'][1], -against_weak['adjusted'][1])
        self.assertEqual(against_strong['adjusted'][2], 0.)

    def test_registration_identity_controls_join_not_car_and_ineligible_pairs_are_missing(self):
        # Prior car 3 is today's car 1. It ties with prior car 1, and prior car 2
        # crashed before finishing. A valid earlier card has only one eligible peer.
        ineligible = past(entrants=((1, '000006', 100.), (2, '000004', 90.), (3, '000001', 100.)),
                          outcomes=((1, 'FINISHED', 1), (2, 'FALL_DNF', None), (3, 'FINISHED', 1)))
        earlier = past('2026-11-22', entrants=((1, '000001', 100.), (2, '000004', None), (3, '000005', 100.)))
        rows = [ineligible, earlier]
        result = opponent_form(target(rows), rows)
        self.assertEqual(result['starts'], {1: 1, 2: 0, 3: 0})
        self.assertEqual(result['pair_exposures'], 1)
        self.assertEqual(result['plain'][1], -.125)
        self.assertEqual(result['adjusted'], result['plain'])
        self.assertEqual(opponent_form(target([]), []),
                         dict(adjusted={1: 0., 2: 0., 3: 0.}, plain={1: 0., 2: 0., 3: 0.},
                              starts={1: 0, 2: 0, 3: 0}, pair_exposures=0))

    def test_time_hash_duplicate_and_identity_checks_fail_closed(self):
        row = past()
        cases = ([past('2026-11-29')], [past('2026-11-30')], [past('2026-11-21')], [row, row])
        for rows in cases:
            with self.subTest(size=len(rows)), self.assertRaises(ValueError):
                opponent_form(target(rows), rows)
        for change in (
            lambda r: r.update(result_at='2026-11-29T11:01:00+09:00'),
            lambda r: r['riders'][0].update(identity_key='0'*64),
            lambda r: r.update(official_result_authenticated=False),
            lambda r: r['result_rows'].pop(),
        ):
            changed = deepcopy(row)
            change(changed)
            changed['input_sha256'] = input_digest(changed)
            with self.assertRaises(ValueError):
                opponent_form(target([changed]), [changed])
        changed = deepcopy(row)
        changed['result_rows'][0].update(rank=1)
        with self.assertRaises(ValueError):
            opponent_form(target([row]), [changed])

    def test_per_start_averaging_precedes_shrinkage(self):
        yesterday = past(entrants=((1, '000001', 100.), (2, '000004', 100.), (3, '000005', 100.)),
                         outcomes=((1, 'FINISHED', 1), (2, 'FINISHED', 2), (3, 'FINISHED', 3)))
        earlier = past('2026-11-27', entrants=((1, '000001', 100.), (2, '000004', None), (3, '000005', 100.)),
                       outcomes=((1, 'FINISHED', 3), (2, 'FINISHED', 1), (3, 'FINISHED', 2)))
        rows = [earlier, yesterday]
        result = opponent_form(target(rows), rows)
        self.assertEqual(result['pair_exposures'], 3)
        self.assertEqual(result['starts'][1], 2)
        self.assertEqual(result['plain'][1], 0.)
        self.assertEqual(result['adjusted'][1], 0.)
