import unittest
from itertools import permutations

from race_ai.gorical.ticket_selection import make_selection


def forecast(cars, leaders=(), *, trials=1000):
    tickets = ['-'.join(order) for order in permutations(map(str, cars), 3)]
    tail = (1 - sum(leaders)) / (len(tickets) - len(leaders))
    law = dict(zip(tickets, [*leaders, *([tail] * (len(tickets) - len(leaders)))], strict=True))
    return dict(trifecta=law, marginals={str(car): {} for car in cars}, simulation={'trials': trials})


class GoricalTicketSelectionTests(unittest.TestCase):
    def test_selects_main_one_for_concentrated_law_and_twelve_for_diffuse_law(self):
        concentrated = make_selection(forecast(range(1, 8), (.6,)))
        self.assertEqual(concentrated['tickets'], ['1-2-3'])
        self.assertEqual(concentrated['confidence']['main_probability'], .6)
        self.assertEqual(concentrated['confidence']['status'], 'UNCALIBRATED')
        diffuse = make_selection(forecast(range(1, 8)))
        self.assertEqual(len(diffuse['tickets']), 12)
        self.assertEqual(diffuse['tickets'][0], '1-2-3')

    def test_larger_sampling_uncertainty_may_require_one_extra_ticket(self):
        leaders = (.145, .102, .08)
        stable = make_selection(forecast(range(1, 8), leaders, trials=16000))
        uncertain = make_selection(forecast(range(1, 8), leaders, trials=250))
        self.assertEqual(len(stable['tickets']), 2)
        self.assertEqual(len(uncertain['tickets']), 3)
        self.assertEqual(uncertain['tickets'][:2], stable['tickets'])

    def test_ties_are_canonical_and_small_fields_do_not_repeat_tickets(self):
        law = forecast((1, 3, 7))
        reversed_law = dict(law, trifecta=dict(reversed(tuple(law['trifecta'].items()))))
        selection = make_selection(law)
        self.assertEqual(selection, make_selection(reversed_law))
        self.assertEqual(selection['tickets'], ['1-3-7', '1-7-3'])

    def test_rejects_incomplete_or_invalid_distribution_and_trials(self):
        law = forecast((1, 3, 7))
        law['trifecta'].pop('1-3-7')
        with self.assertRaises(ValueError):
            make_selection(law)
        with self.assertRaises(ValueError):
            make_selection(forecast((1, 3, 7), trials=True))
