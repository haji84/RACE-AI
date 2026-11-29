"""Synthetic exactness and admission tests for the official B residual."""

from copy import deepcopy
from datetime import date, timedelta
from itertools import permutations
from math import fsum
import unittest

from research.chatgpt_dt_r1.official_back_residual import BETA_BOUNDS, adjust_joint, fit_coefficient


def example():
    cars = (1, 2, 3, 4)
    first = dict(zip(cars, (.15, .35, .25, .25), strict=True))
    probabilities = {}
    for winner in cars:
        suffixes = list(permutations((car for car in cars if car != winner), 2))
        for index, (second, third) in enumerate(suffixes, 1):
            probabilities[winner, second, third] = first[winner] * index / 21
    return probabilities, {
        1: {'observed_starts': 3, 'back_leads': 3},
        2: {'observed_starts': 3, 'back_leads': 0},
        3: {'observed_starts': 0, 'back_leads': 0},
        4: {'observed_starts': 1, 'back_leads': 0},
    }


def first_mass(joint, car):
    return fsum(mass for order, mass in joint.items() if order[0] == car)


def training(count=36):
    joint, form = example()
    rows = []
    for index in range(count):
        day = date(2026, 11, 1) + timedelta(days=index // 3)
        rows.append(dict(day=day.isoformat(), race_id=f'{day:%Y%m%d}35{1 + index % 3:02d}',
                         joint=joint, back_form=form, winner=1))
    return rows


class OfficialBackResidualTests(unittest.TestCase):
    def test_winner_mass_reweight_keeps_all_conditionals_and_roster(self):
        before, form = example()
        after = adjust_joint(before, form, 1.)
        self.assertEqual(after.keys(), before.keys())
        self.assertAlmostEqual(fsum(after.values()), 1.)
        self.assertGreater(first_mass(after, 1), first_mass(before, 1))
        self.assertLess(first_mass(after, 2), first_mass(before, 2))
        for order in before:
            self.assertAlmostEqual(before[order] / first_mass(before, order[0]),
                                   after[order] / first_mass(after, order[0]))
        self.assertAlmostEqual((first_mass(after, 1) / first_mass(after, 3)) /
                               (first_mass(before, 1) / first_mass(before, 3)),
                               1.4549914146182013)

    def test_no_information_and_zero_coefficient_are_exact_identities(self):
        joint, informative = example()
        self.assertEqual(adjust_joint(joint, informative, 0.), joint)
        for entry in ({'observed_starts': 0, 'back_leads': 0},
                      {'observed_starts': 3, 'back_leads': 1}):
            with self.subTest(entry=entry):
                form = dict.fromkeys(informative, entry)
                self.assertEqual(adjust_joint(joint, form, 1.), joint)
                rows = [dict(row, back_form=form) for row in training()]
                with self.assertRaisesRegex(ValueError, 'NO_INFORMATION'):
                    fit_coefficient(rows, before='2026-12-01')

    def test_fit_is_bounded_and_rejects_bad_chronology_labels_and_duplicates(self):
        rows = training()
        beta = fit_coefficient(rows, before='2026-12-01')
        self.assertGreater(beta, 0.)
        self.assertLessEqual(beta, BETA_BOUNDS[1])
        negative = [dict(row, winner=2) for row in rows]
        self.assertLess(fit_coefficient(negative, before='2026-12-01'), 0.)
        for subset, before in (
            (rows[:29], '2026-12-01'),
            (rows, rows[-1]['day']),
            ([*rows, rows[0]], '2026-12-01'),
            ([dict(rows[0], winner=9), *rows[1:]], '2026-12-01'),
        ):
            with self.subTest(before=before, size=len(subset)), self.assertRaises(ValueError):
                fit_coefficient(subset, before=before)

    def test_roster_probability_and_mark_validation_before_identity_path(self):
        joint, form = example()
        for corrupted in (
            {car: v for car, v in form.items() if car != 2},
            form | {2: {'observed_starts': 0, 'back_leads': 1}},
            form | {2: {'observed_starts': 31, 'back_leads': 1}},
            form | {2: {'observed_starts': True, 'back_leads': 0}},
        ):
            with self.subTest(corrupted=corrupted), self.assertRaises(ValueError):
                adjust_joint(joint, corrupted, 0.)
        invalid = deepcopy(joint)
        invalid[next(iter(invalid))] = float('nan')
        with self.assertRaises(ValueError):
            adjust_joint(invalid, form, 1.)
        with self.assertRaises(ValueError):
            adjust_joint(joint, form, 2.1)
        last = next(reversed(joint))
        incomplete = dict(joint)
        incomplete[next(iter(joint))] += incomplete.pop(last)
        with self.assertRaises(ValueError):
            adjust_joint(incomplete, form, 1.)
