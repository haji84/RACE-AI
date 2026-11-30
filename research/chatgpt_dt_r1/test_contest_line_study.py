import unittest

from .contest_line_study import blend, contest_hypotheses, scenario_weight


def _record(groups, flags):
    return dict(line_status='CONTESTED', lines_applicable=True, published_line_groups=groups,
                riders=[dict(car=car, published_line_role='競り' if car in flags else '追込')
                        for car in range(1, 6)])


class ContestLineStudyTests(unittest.TestCase):
    def test_explicit_adjacent_rivals_become_two_complete_lineups(self):
        record = _record([[1, 2, 3, 4], [5]], {2, 3})
        rivals, layouts = contest_hypotheses(record)
        self.assertEqual(rivals, (2, 3))
        self.assertEqual(layouts, ([[1, 2, 4], [5], [3]], [[1, 3, 4], [5], [2]]))
        self.assertEqual(record['published_line_groups'], [[1, 2, 3, 4], [5]])
        self.assertIsNone(contest_hypotheses(_record([[1, 2, 3, 4], [5]], {2, 4})))
        self.assertIsNone(contest_hypotheses(_record([[1, 2, 3, 4], [4]], {2, 3})))

    def test_mixture_uses_same_support_and_keeps_both_scenarios(self):
        left = {(1, 2, 3): .8, (1, 3, 2): .2}
        right = {(1, 2, 3): .2, (1, 3, 2): .8}
        self.assertEqual(scenario_weight(0, 2), .5)
        self.assertAlmostEqual(scenario_weight(-1, 2) + scenario_weight(1, 2), 1)
        mixed = blend(left, right, .75)
        self.assertAlmostEqual(mixed[(1, 2, 3)], .65)
        self.assertAlmostEqual(mixed[(1, 3, 2)], .35)
        with self.assertRaisesRegex(ValueError, 'SUPPORT'):
            blend(left, {(3, 2, 1): 1.0}, .5)
