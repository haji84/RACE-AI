from copy import deepcopy
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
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

    def test_real_entry_parser_binds_contest_cases_to_the_saved_roster_and_cutoff(self):
        from tests.test_keirin_result_unread_racecard import KDREAMS_URL, RACE_ID, kdreams_card

        points = {1: 103, 2: 101, 3: 91, 4: 92, 5: 89, 6: 72, 7: 72}
        raw = kdreams_card(cars=tuple(points), points=points, formation=(
            1, 'bracket_open', (2, '競り'), (3, '競り'), 'bracket_close', 4, 'space', 5, 6, 'space', 7,
        )).replace(b'<h2 class="title">', '<dl class="time"><dt>投票締切</dt><dd>13:00</dd></dl><h2 class="title">'.encode())
        digest = sha256(raw).hexdigest()
        observed = '2030-01-15T11:10:00+09:00'
        before = lambda: datetime.fromisoformat('2030-01-15T11:20:00+09:00')
        after = lambda: datetime.fromisoformat('2030-01-15T13:00:00+09:00')
        receipt = dict(url=KDREAMS_URL, bytes_sha256=digest, bytes=len(raw), status=200, captured_at=observed)
        target = dict(cutoff_at='2030-01-15T13:00:00+09:00', starter_cars=list(points))
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root/'raw').mkdir(mode=0o700)
            (root/'raw'/f'{digest}.html').write_bytes(raw)
            (root/'cards-observed.json').write_text(json.dumps([dict(race_id=RACE_ID, kdreams_receipt=receipt)]))
            proposals, holds, evidence = cards.prepare_contests(root, {RACE_ID:target}, now=before)
            self.assertFalse(holds)
            self.assertEqual(evidence[0]['source_sha256'], digest)
            self.assertEqual(proposals[0]['b']['registered_at'], before().isoformat())
            hypotheses = proposals[0]['b']['hypotheses']
            self.assertEqual([case['cars'] for case in hypotheses], [[2], [3]])
            self.assertTrue(all(case['tickets'] for case in hypotheses))
            self.assertTrue(hypotheses[0]['exacta'])
            self.assertEqual(hypotheses[1]['exacta'], [])
            self.assertFalse(cards.prepare_contests(root, {RACE_ID:target}, now=after)[0])
            self.assertFalse(cards.prepare_contests(root, {RACE_ID:dict(target, starter_cars=[1,2,3,4,5])}, now=before)[0])
