from datetime import datetime, timezone
from itertools import permutations
from math import fsum
from unittest import TestCase

from race_ai.gorical.certified_calibration import _fit_revisions_before, _mix_ordered_law


class CertifiedCalibrationTest(TestCase):
    def test_fit_excludes_revisions_at_or_after_first_holdout_t15(self):
        freeze = datetime(2026, 12, 1, 23, 42, tzinfo=timezone.utc)
        eligible = dict(observed_at='2026-12-02T08:41:59.999999+09:00')
        boundary = dict(observed_at='2026-12-02T08:42:00+09:00')
        late = dict(observed_at='2026-12-03T01:00:00+00:00')
        self.assertEqual(_fit_revisions_before([eligible, boundary, late], freeze), [eligible])

    def test_ordered_mixture_preserves_ticket_order_and_coherent_marginals(self):
        raw = {'-'.join(order): 0.0 for order in permutations('1234', 3)}
        raw.update({'1-2-3': .50, '2-3-1': .25, '4-1-2': .25})
        fixed = {ticket: (2000 * p + 1) / (2000 + len(raw)) for ticket, p in raw.items()}
        law = _mix_ordered_law(raw, fixed, .75)
        self.assertEqual(sorted(law['trifecta'], key=lambda ticket: (-law['trifecta'][ticket], ticket)),
                         sorted(raw, key=lambda ticket: (-raw[ticket], ticket)))
        self.assertAlmostEqual(fsum(law['trifecta'].values()), 1)
        self.assertGreater(min(law['trifecta'].values()), 0)
        for prefix, probability in law['exacta'].items():
            self.assertAlmostEqual(probability, fsum(p for ticket, p in law['trifecta'].items()
                                                      if ticket.startswith(prefix + '-')))
        for car, values in law['phases']['GOAL']['positions'].items():
            self.assertAlmostEqual(values[0], law['phases']['GOAL']['leader'][car])
            for place in range(3):
                self.assertAlmostEqual(values[place], fsum(p for ticket, p in law['trifecta'].items()
                                                           if ticket.split('-')[place] == car))
