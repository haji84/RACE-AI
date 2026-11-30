import unittest

from research.chatgpt_dt_r1 import archive_prefix_switch_study as trial

DIRECT = (1, 2, 3)
ALTERNATE = (3, 4, 1)


def distribution(*, alternate_is_second):
    other = .14 if alternate_is_second else .235
    scores = {DIRECT: .24, (1, 2, 4): .06, ALTERNATE: .23, (3, 4, 2): .20,
              (2, 1, 3): other, (2, 4, 3): .27 - other}
    exactas = {}
    for ticket, mass in scores.items():
        exactas[ticket[:2]] = exactas.get(ticket[:2], 0.) + mass
    return {name: [{'cars': order, 'probability': mass} for order, mass in values.items()]
            for name, values in (('trifectas', scores), ('exactas', exactas))}


class PrefixSwitchStudyTests(unittest.TestCase):
    def test_switch_permutes_only_the_existing_top_two(self):
        choice = trial.prediction_choice(distribution(alternate_is_second=True))
        rule = trial.SwitchRule('field_size', 4., True)
        self.assertEqual(choice.top_two, (DIRECT, ALTERNATE))
        self.assertEqual(choice.first(rule), ALTERNATE)
        self.assertEqual(choice.first(), DIRECT)
        self.assertEqual(choice.exacta, ALTERNATE[:2])

    def test_lower_ranked_alternate_is_ineligible(self):
        choice = trial.prediction_choice(distribution(alternate_is_second=False))
        self.assertEqual(choice.alternate, ALTERNATE)
        self.assertNotIn(ALTERNATE, choice.top_two)
        self.assertEqual(choice.first(trial.SwitchRule('field_size', 4., True)), DIRECT)

    def test_selection_gate_stops_before_opening_may(self):
        choice = trial.prediction_choice(distribution(alternate_is_second=True))
        reached = []

        def load_period(phase):
            reached.append(phase)
            self.assertNotEqual(phase, 'evaluation')
            return {'2026-02-01': [trial.ScoredChoice(choice, ALTERNATE)] * 30}, {'common': 30}

        result = trial.study(load_period)
        self.assertEqual(reached, ['discovery', 'selection'])
        self.assertEqual(result['state'], 'STOP_SELECTION_GATE')
        self.assertFalse(result['selected_for_independent_validation'])


if __name__ == '__main__':
    unittest.main()
