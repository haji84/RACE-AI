from datetime import date
from itertools import permutations
from math import exp
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from . import same_role_opponent_study as study
from .archive_prefix_role_residual_study import _conditional_shift
from .history_mix_study import exacta_marginal


def card(day, race='11', points=(90, 80, 70), groups=((1, 2), (3,)), outcome=(2, 3, 1)):
    field = [dict(car=car, identity_key=identity, identity_usable=True, competition_points=point)
             for (car, identity), point in zip(enumerate(('a', 'b', 'c'), 1), points, strict=True)]
    return dict(day=day, race_id=day.replace('-', '') + '01' + race, field_supported=True, riders=field,
                line_groups=list(groups), lines_known=bool(groups), lines_applicable=True,
                result_rows=[dict(car=car, rank=rank) for car, rank in enumerate(outcome, 1)])


class SameRoleOpponentTests(TestCase):
    def test_prior_pair_compares_same_observed_opponents_for_both_definitions(self):
        prior = study.prior_observations(card('2026-04-30', points=(90, None, 70)))
        riders = {row.identity: row for row in prior.observations}
        self.assertEqual(set(riders), {'a', 'c'})
        self.assertEqual(prior.missing_points, 1)
        self.assertEqual(riders['c'].role, 'solo')
        self.assertEqual(riders['c'].opponents, 1)
        self.assertEqual(riders['c'].raw, .5)
        self.assertAlmostEqual(riders['c'].adjusted, 1 - 1 / (1 + exp(2)))
        self.assertAlmostEqual(riders['a'].adjusted, -riders['c'].adjusted)

    def test_form_is_by_identity_and_missing_order_uses_the_role_free_values(self):
        previous = card('2026-04-30')
        today = date(2026, 5, 1)
        totals = study.role_totals(((date(2026, 4, 30), [previous]),), today, {})
        target = card(today.isoformat())
        target.pop('result_rows')
        target['riders'][0]['identity_key'], target['riders'][1]['identity_key'] = ('b', 'a')
        role_free, same_raw, same_adjusted, counts = study.prediction_columns(target, totals)
        self.assertEqual((same_raw[1], same_adjusted[1]), (0., 0.))
        self.assertNotEqual(role_free[3], 0.)
        self.assertNotEqual(same_raw[3], 0.)
        self.assertNotEqual(same_adjusted[3], 0.)
        self.assertEqual(counts['same_role_rider_rows'], 1)
        self.assertEqual(counts['same_role_solo'], 1)
        no_lines = dict(target, lines_known=False, line_groups=[])
        free, raw, adjusted, support = study.prediction_columns(no_lines, totals)
        self.assertEqual(free, role_free)
        self.assertEqual(set(raw.values()) | set(adjusted.values()), {0.})
        self.assertEqual(support['same_role_rider_rows'], 0)

    def test_prior_without_published_order_changes_neither_free_nor_role_form(self):
        today = date(2026, 5, 1)
        observed = card('2026-04-30')
        unknown = card('2026-04-30', race='12', groups=())
        earlier = date(2026, 4, 30)
        one = study.role_totals(((earlier, [observed]),), today, {})
        cache = {}
        both = study.role_totals(((earlier, [observed, unknown]),), today, cache)
        self.assertEqual(both, one)
        self.assertEqual(study._support(cache)['prior_races_without_published_order'], 1)

    def test_history_refuses_same_day_or_duplicate_race(self):
        today = date(2026, 5, 1)
        with self.assertRaisesRegex(ValueError, 'ROLE_OPPONENT_PAST_WINDOW'):
            study.role_totals(((today, [card(today.isoformat())]),), today, {})
        prior = date(2026, 4, 30)
        original = card(prior.isoformat())
        with self.assertRaisesRegex(ValueError, 'ROLE_OPPONENT_PAST_SOURCE'):
            study.role_totals(((prior, [original, original]),), today, {})

    def test_full_joint_is_coherent_and_third_given_first_two_is_unchanged(self):
        tickets = list(permutations((1, 2, 3, 4), 3))
        base = dict(zip(tickets, (rate / sum(range(1, 25)) for rate in range(1, 25)), strict=True))
        free = {1: .1, 2: -.2, 3: .05, 4: 0.}
        raw = {car: .1 * car for car in free}
        no_support = dict.fromkeys(free, 0.)
        result = study.prefix_laws(base, (free, raw, no_support), ((1., .8), (.7, .6), (.8, .5)))
        self.assertEqual(result['same_role_adjusted'], result['role_free_adjusted'])
        self.assertNotEqual(result['same_role_raw'], result['role_free_adjusted'])
        for law in result.values():
            self.assertAlmostEqual(sum(law.values()), 1.)
            self.assertAlmostEqual(sum(exacta_marginal(law).values()), 1.)
            self.assertLess(_conditional_shift(base, law), 1e-12)

    def test_may_archive_is_closed_if_fit_sha_fails(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / study.FIT_FILE).write_text('{}')
            with patch.object(study, '_development_archive') as read_archive:
                with self.assertRaisesRegex(ValueError, 'ROLE_OPPONENT_FIT_SHA'):
                    study.score_run(output, Path('keirin.db'), output, '0' * 64)
                read_archive.assert_not_called()
