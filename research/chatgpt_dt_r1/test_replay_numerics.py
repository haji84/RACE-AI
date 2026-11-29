"""Synthetic checks for the source-free inference subprocess."""

from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np

from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.policy import digest
from research.chatgpt_dt_r1.replay_numerics import OrderNumericalProbe


class OrderNumericalProbeTests(unittest.TestCase):
    def test_default_subprocess_reproduces_exact_market_with_no_values_in_report(self):
        model = RankModel.zero(('synthetic',))
        model.weights[:, 0] = [1., 2., -1., .25]
        row = dict(riders=[{'car': car} for car in (1, 2, 3, 4)],
                   feature_names=model.feature_names, features=np.arange(4.).reshape(-1, 1),
                   lines_known=False)
        markets = model.distribution(row)
        expected = digest({market: markets[market] for market in ('trifectas', 'exactas')})
        repo = Path(__file__).resolve().parents[2]
        with patch.dict('os.environ', {'GITHUB_TOKEN': 'fixture_token',
                                      'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture_key'}):
            probe = OrderNumericalProbe(repo)
            probe.observe(model, row, expected, expected)
        report = probe.report()
        self.assertEqual(report['probed_controls'], 1)
        self.assertEqual(report['profiles']['default']['expected_matches'], 1)
        self.assertEqual(report['profiles']['default']['native_matches'], 1)
        rendered = str(report)
        for value in ('fixture_token', 'fixture_key', expected, 'cars', 'probability'):
            self.assertNotIn(value, rendered)
