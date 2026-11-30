import unittest

import numpy as np

from research.chatgpt_dt_r1 import history_family_audit as audit
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.shared_line_scenarios import rank_choices


class HistoryFamilyAuditTests(unittest.TestCase):
    def test_defined_columns_have_one_family(self):
        names = ('points', 'history_numeric_log', 'history_half_lap_mean', 'history_agari_overall_relative',
                 'history_dt_recent_load_proxy', 'history_dt_discovery_08', 'context_venue_cant_deg')
        static, masks = audit.partition(names)
        self.assertEqual(static, [0])
        self.assertEqual(masks, [[1], [2, 3], [4], [5], [6]])

    def test_average_marginal_loss_splits_an_interaction(self):
        # Groups 0 and 1 have main effects plus a joint effect of six.
        activation = audit.SUBSETS
        costs = 1. + 2. * activation[:, 0] - activation[:, 1] + 6. * (activation[:, 0] * activation[:, 1])
        values = audit.attribute(np.column_stack((costs, costs * 2, costs * .5)))
        np.testing.assert_allclose(values, [[5., 10., 2.5], [2., 4., 1.], [0, 0, 0], [0, 0, 0], [0, 0, 0]],
                                   atol=1e-13, rtol=0)
        np.testing.assert_allclose(values.sum(axis=0), [7, 14, 3.5])

    def test_logit_reconstruction_matches_the_frozen_conditionals(self):
        names = ('points', 'history_numeric_log', 'history_half_lap_mean', 'history_dt_discovery_12')
        model = RankModel.zero(names)
        model.weights[:3] = [[.7, .12, .3, .5], [.1, -.6, .4, .2], [-.7, .1, -.5, .02]]
        model.pair_weights[1, 0] = .4
        model.pair_weights[2, 1] = -.2
        model.temperature = 1.3
        cars = [4, 2, 7, 1]
        cold = dict(riders=[dict(car=car) for car in cars], feature_names=names,
                    features=np.array([[1,.1,0,0], [2,.1,0,0], [3,.1,0,0], [4,.1,0,0]]),
                    line_groups=[[4, 7], [2, 1]], lines_known=True, lines_applicable=True)
        warm = dict(cold, features=cold['features'] + [[0, .2, .3, .5], [0, .4, .8, .1],
                                                     [0, .7, .3, .2], [0, .2, .8, .6]])
        ranked, prepared = audit.projection(model, cold, warm, audit.partition(names))
        self.assertEqual(ranked, cars)
        for side, document in ((0, cold), (-1, warm)):
            for values, oracle in zip(prepared['choices'], rank_choices(model, document)[1], strict=True):
                np.testing.assert_allclose(values[side], oracle, atol=5e-15, rtol=0)
        self.assertTrue(np.all(prepared['choices'][1][:, range(4), range(4)] == 0))
        self.assertTrue(np.allclose(prepared['choices'][2].sum(axis=-1), 1, atol=1e-14))
