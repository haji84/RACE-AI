from copy import deepcopy
import unittest

from scripts import keirin_publish_racecard_forecasts as cards


class RacecardForecastTests(unittest.TestCase):
    def packet(self):
        return dict(schema=cards.SCHEMA, day='2026-12-01', published_at='2026-12-01T10:20:00+09:00',
                    model_sha256=cards.MODELS, races=[
                        dict(race_id='202612014301', cutoff_at='2026-12-01T10:00:00+09:00',
                             observed_at='2026-12-01T10:05:00+09:00', generated_at='2026-12-01T10:10:00+09:00',
                             starter_cars=[1, 2, 3, 5], models={
                                 arm: dict(trifecta=[[1, 2, 3]], exacta=[[1, 2]]) for arm in cards.ARMS})])

    def test_accepts_actual_after_cutoff_dates_in_the_separate_projection(self):
        packet = self.packet()
        self.assertEqual(cards.checked(packet), packet)
        self.assertTrue(cards.public.PATH.fullmatch('racecard-forecasts/2026-12-01.json'))

    def test_rejects_inverted_clocks_missing_trained_picks_and_roster_mismatch(self):
        for key, value in (('observed_at', '2026-12-01T10:15:00+09:00'), ('starter_cars', [1, 2, 4])):
            packet = self.packet()
            packet['races'][0][key] = value
            with self.assertRaises(ValueError):
                cards.checked(packet)
        packet = deepcopy(self.packet())
        packet['races'][0]['models']['gorione']['trifecta'] = []
        with self.assertRaisesRegex(ValueError, 'RACECARD_FORECAST_MODEL'):
            cards.checked(packet)
