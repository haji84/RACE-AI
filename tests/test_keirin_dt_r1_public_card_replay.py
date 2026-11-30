import copy
from hashlib import sha256
from math import fsum
from pathlib import Path
import unittest

from tests.test_keirin_result_unread_racecard import KDREAMS_URL, RACE_ID, kdreams_card

from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay, card_from_kdreams
from research.chatgpt_dt_r1.public_shortlists import COVERAGE_TARGET, MAX_POINTS, MODEL_SHA


REPO = Path(__file__).resolve().parents[1]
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


KDREAMS_CUTOFF = '2030-01-15T20:15:00+09:00'
KDREAMS_CAPTURED = '2030-01-15T16:00:00+09:00'
KDREAMS_REPLAYED = '2030-01-15T21:00:00+09:00'


def source_page(**kwargs):
    later_fields = ('S', 'B', '逃', '捲', '差', 'マ', '1着', '2着', '3着', '着外', '勝率', '2連対率', '3連対率')
    time = '<dl class="time"><dt>発走予定</dt><dd>20:20</dd><dt>投票締切</dt><dd>20:15</dd></dl>'
    base = kdreams_card(**kwargs).replace(('<th>例</th>' * 13).encode(),
        ''.join(f'<th>{field}</th>' for field in later_fields).encode()).replace(
            b'</h2></div></div>', f'</h2>{time}</div></div>'.encode(), 1)
    statistics = (4, 16, 2, 3, 4, 5, 6, 7, 8, 9, 20, 40, 70)
    return base.replace(b'<td>99</td>' * 13,
                        ''.join(f'<td>{value}</td>' for value in statistics).encode())


def receipt(raw):
    return dict(url=KDREAMS_URL, bytes_sha256=sha256(raw).hexdigest(), bytes=len(raw),
                status=200, captured_at=KDREAMS_CAPTURED)


class TestKdreamsCardReplay(unittest.TestCase):
    def test_only_scoped_card_fields_are_carried_forward(self):
        raw = source_page()
        projected = card_from_kdreams(RACE_ID, raw, receipt(raw), cutoff_hint=KDREAMS_CUTOFF)
        self.assertEqual(projected['published_cutoff_at'], KDREAMS_CUTOFF)
        self.assertEqual(projected['round_stage'], 'PRELIMINARY')
        self.assertEqual(projected['line_groups'], [[1, 2], [3, 4, 5]])
        self.assertEqual(projected['riders'][0], dict(car=1, rider_class='A2', points=90.25,
            style='NIGE', b_count=16, gear_ratio=3.92, win_rate=.20, top2_rate=.40, top3_rate=.70))
        self.assertIsNone(projected['competition'])

    def test_confirmed_result_widgets_do_not_change_distribution(self):
        replay = PublicCardReplay(REPO)
        raws = [source_page(), source_page(misleading_dom='<div>確定着順と払戻 5-4-3 45000円</div>')]
        forecasts = [replay.predict(card_from_kdreams(RACE_ID, raw, receipt(raw)),
                                    calculated_at=KDREAMS_REPLAYED) for raw in raws]
        self.assertNotEqual(forecasts[0]['evidence']['source_sha256'], forecasts[1]['evidence']['source_sha256'])
        for key in ('trifectas', 'exactas'):
            self.assertEqual(forecasts[0]['forecast'][key], forecasts[1]['forecast'][key])
        self.assertEqual(forecasts[0]['selection']['tickets'], forecasts[1]['selection']['tickets'])
        self.assertEqual(forecasts[1]['forecast']['cohort'], 'retrospective')

    def test_contested_line_and_missing_history_do_not_prevent_a_forecast(self):
        raw = source_page(formation=(1, 'bracket_open', 2, 3, 'bracket_close', 'space', 4, 5))
        projection = card_from_kdreams(RACE_ID, raw, receipt(raw))
        self.assertEqual(projection['line_status'], 'CONTESTED')
        self.assertNotIn('line_groups', projection)
        result = PublicCardReplay(REPO).predict(projection, calculated_at=KDREAMS_REPLAYED)
        self.assertEqual(result['evidence']['line_status'], 'CONTESTED')
        self.assertEqual(result['evidence']['registered_riders'], 0)
        self.assertEqual(result['evidence']['history_races'], 0)
        self.assertIn(len(result['selection']['tickets']), range(1, MAX_POINTS + 1))

    def test_result_free_card_rejects_fractional_back_count(self):
        raw = source_page().replace(b'<td>16</td><td>2</td>', b'<td>16.5</td><td>2</td>', 1)
        with self.assertRaisesRegex(ValueError, 'PUBLISHED_H_B_NOT_INTEGER'):
            card_from_kdreams(RACE_ID, raw, receipt(raw))

    def test_source_receipts_and_clock_are_checked(self):
        raw = source_page()
        for changes, hint in [({'bytes_sha256': '0' * 64}, None), ({'status': 302}, None),
                              ({'captured_at': KDREAMS_CUTOFF}, None), ({}, '2030-01-15T20:16:00+09:00'),
                              ({'url': KDREAMS_URL.replace('0003/', '0004/')}, None)]:
            with self.subTest(changes=changes, hint=hint), self.assertRaises(ValueError):
                card_from_kdreams(RACE_ID, raw, {**receipt(raw), **changes}, cutoff_hint=hint)


if __name__ == '__main__':
    unittest.main()
