"""Verify the distinct public GORIONE projection and clock boundary."""
from datetime import datetime
from itertools import permutations
import unittest
from unittest.mock import patch

from research.chatgpt_dt_r1 import gorione
from research.chatgpt_dt_r1.public_shortlists import MODEL_SHA as DT_SHA
from scripts import keirin_gorione_live as live


class GorioneProjectionTest(unittest.TestCase):
    def example(self):
        cars = [1, 2, 3, 4]
        def law(n, p):
            return [{'cars': list(ticket), 'probability': p}
                    for ticket in permutations(cars, n)]
        return dict(day='2026-12-01', race_id='202612012706', model_id='chatgpt-dt-r1',
                    model_sha256=gorione.MODEL_SHA, input_sha256='1' * 64,
                    source_attestation_sha256='2' * 64, feature_input_sha256='3' * 64,
                    status='READY', cohort='prospective', prediction_at='2026-12-01T11:00:00+09:00',
                    inputs_as_of='2026-12-01T10:59:00+09:00', cutoff_at='2026-12-01T11:20:00+09:00',
                    trifectas=law(3, 1 / 24), exactas=law(2, 1 / 12))

    def pair(self):
        f = self.example()
        b = dict(f, model_sha256=DT_SHA, prediction_at=f['inputs_as_of'])
        return f, b

    def test_separate_projection_has_no_private_distribution(self):
        f, b = self.pair()
        row = gorione.select_pair(f, b, '2026-12-01T11:02:00+09:00', '2026-12-01T11:01:00+09:00')
        self.assertEqual(len(row['tickets']), 5)
        self.assertEqual(row['exacta_top2'], [[1, 2], [1, 3]])
        self.assertEqual(row['dt_r1']['model_sha256'], DT_SHA)
        self.assertEqual(row['dt_r1']['selected_at'], '2026-12-01T11:01:00+09:00')
        self.assertEqual(row['dt_r1']['exacta_top2'], [[1, 2], [1, 3]])
        self.assertNotIn('probability', repr(row))
        packet = gorione.project_day('2026-12-01', 'a' * 40, '2026-12-01T11:10:00+09:00', [row])
        self.assertEqual(packet['model_id'], 'gorione')
        self.assertNotEqual(packet['model_sha256'], DT_SHA)

    def test_rejects_wrong_pin_and_too_late_selection(self):
        with self.assertRaises(ValueError):
            gorione.select(dict(self.example(), model_sha256=DT_SHA), '2026-12-01T11:02:00+09:00')
        with self.assertRaises(ValueError):
            gorione.select(self.example(), '2026-12-01T11:05:01+09:00')

    def test_public_validation_rejects_surprise_private_fields(self):
        f, b = self.pair()
        row = gorione.select_pair(f, b, '2026-12-01T11:02:00+09:00', '2026-12-01T11:01:00+09:00')
        with self.assertRaises(ValueError):
            gorione.project_day('2026-12-01', 'a' * 40, '2026-12-01T11:10:00+09:00',
                                [dict(row, feature_input_sha256='3' * 64)])

    def test_pair_requires_same_feature_digest(self):
        candidate = self.example()
        baseline = dict(candidate, model_sha256=DT_SHA, prediction_at=candidate['inputs_as_of'])
        rid = candidate['race_id']
        self.assertIn(rid, gorione.checked_arms({rid: baseline}, {rid: candidate})['gorione'])
        with self.assertRaisesRegex(ValueError, 'GORIONE_COMMON_FEATURES'):
            gorione.checked_arms({rid: baseline}, {rid: dict(candidate, feature_input_sha256='4' * 64)})

    def test_publication_appends_only_to_separate_lane_while_open(self):
        forecast, control = self.pair()
        forecasts = {forecast['race_id']: forecast}
        baseline = {control['race_id']: control}
        with patch.object(live.public, '_append_candidates', return_value={'state': 'GORIONE_PUBLIC_UPDATED'}) as append:
            ok = live.publish_rows(None, '2026-12-01', 'a' * 40, forecasts, '2026-12-01T11:02:00+09:00',
                                   lambda: datetime.fromisoformat('2026-12-01T11:10:00+09:00'), baseline=baseline,
                                   baseline_frozen_at='2026-12-01T11:01:00+09:00')
            self.assertEqual(ok['state'], 'GORIONE_PUBLIC_UPDATED')
            published = append.call_args.args
            self.assertEqual(published[2], 'gorione')
            self.assertEqual(published[1]['races'][0]['starter_cars'], [1, 2, 3, 4])
            with self.assertRaisesRegex(ValueError, 'GORIONE_PUBLICATION_CUTOFF'):
                live.publish_rows(None, '2026-12-01', 'a' * 40, forecasts, '2026-12-01T11:02:00+09:00',
                                  lambda: datetime.fromisoformat('2026-12-01T11:20:00+09:00'), baseline=baseline,
                                   baseline_frozen_at='2026-12-01T11:01:00+09:00')
            self.assertEqual(append.call_count, 1)


if __name__ == '__main__':
    unittest.main()
