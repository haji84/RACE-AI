import copy
from math import fsum
from pathlib import Path
import unittest

from .public_card_replay import PublicCardReplay
from .public_shortlists import COVERAGE_TARGET, MAX_POINTS, MODEL_SHA


REPO = Path(__file__).resolve().parents[2]
CALCULATED_AT = '2026-11-30T21:00:00+09:00'


def card():
    return dict(race_id='202611308110', published_cutoff_at='2026-11-30T19:15:00+09:00',
                observed_at='2026-11-30T16:00:00+09:00',
                source_url='https://github.com/haji84/RACE-AI/blob/state/keirin-note-view/index.json',
                source_sha256='a' * 64, competition='F1', round_stage='準決勝',
                line_groups=[[1, 3], [2, 5], [4]], riders=[
                    dict(car=car, points=98.7 + car, rider_class='S2',
                         style='逃' if car % 2 == 0 else '追', b_count=car,
                         registration='012345' if car == 1 else None)
                    for car in [5, 3, 1, 2, 4]])


class TestPublicCardReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.replay = PublicCardReplay(REPO)

    def test_exact_frozen_fit_and_both_clock_paths(self):
        source = card()
        timely = self.replay.predict(source, calculated_at='2026-11-30T17:00:00+09:00')
        late = self.replay.predict(source, calculated_at=CALCULATED_AT)
        forecast = late['forecast']
        self.assertEqual(forecast['model_sha256'], MODEL_SHA)
        self.assertEqual(forecast['cohort'], 'retrospective')
        self.assertIsNone(forecast['prediction_at'])
        self.assertIsNone(forecast['source_attestation_sha256'])
        self.assertEqual(len(forecast['trifectas']), 60)
        self.assertAlmostEqual(fsum(t['probability'] for t in forecast['trifectas']), 1.0)
        selection = late['selection']
        self.assertEqual(selection['starter_cars'], [1, 2, 3, 4, 5])
        n = len(selection['tickets'])
        self.assertIn(n, range(1, MAX_POINTS + 1))
        self.assertEqual(selection['tickets'], [t['cars'] for t in forecast['trifectas'][:n]])
        self.assertEqual(selection['tickets'], timely['selection']['tickets'])
        self.assertLess(fsum(t['probability'] for t in forecast['trifectas'][:n-1]), COVERAGE_TARGET)
        if n < MAX_POINTS:
            self.assertGreaterEqual(fsum(t['probability'] for t in forecast['trifectas'][:n]), COVERAGE_TARGET)
        self.assertEqual(late['evidence']['calculated_at'], CALCULATED_AT)
        self.assertEqual(late['evidence']['observed_at'], source['observed_at'])
        self.assertEqual(late['evidence']['history_status'], 'MISSING_HISTORY')
        self.assertEqual(late['evidence']['registered_riders'], 1)

    def test_unknown_lines_change_features_without_inventing_grouping(self):
        source = card()
        known = self.replay.predict(source, calculated_at=CALCULATED_AT)
        source.pop('line_groups')
        missing = self.replay.predict(source, calculated_at=CALCULATED_AT)
        self.assertEqual(known['evidence']['line_status'], 'KNOWN')
        self.assertEqual(missing['evidence']['line_status'], 'MISSING')
        self.assertNotEqual(known['forecast']['feature_input_sha256'], missing['forecast']['feature_input_sha256'])
        self.assertNotEqual(known['forecast']['trifectas'], missing['forecast']['trifectas'])

    def test_rejects_outcome_fields_and_invalid_bindings(self):
        for key, value in [('result_rows', []), ('top3', [1, 2, 3]), ('odds', {}),
                           ('observed_at', '2026-11-30T20:00:00+09:00'),
                           ('observed_at', '2026-11-30T22:00:00+09:00'),
                           ('line_groups', [[1, 2], [2, 3], [4, 5]]),
                           ('published_cutoff_at', '2026-12-01T19:15:00+09:00'),
                           ('source_url', 'https://example.com/raceresult/1'),
                           ('round_stage', {'result': [1, 2, 3]})]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.replay.predict({**card(), key: value}, calculated_at=CALCULATED_AT)
        for key, value in [('finish_position', 1), ('points', float('nan')), ('b_count', True),
                           ('registration', '000000')]:
            source = copy.deepcopy(card())
            source['riders'][0][key] = value
            with self.subTest(rider_key=key), self.assertRaises(ValueError):
                self.replay.predict(source, calculated_at=CALCULATED_AT)


if __name__ == '__main__':
    unittest.main()
