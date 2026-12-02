from hashlib import sha256
import json
import unittest

from race_ai import keirin_official_sp_receipt as receipt
from race_ai.gorical.race_distance import RaceDistanceHold, scheduled_race_distance


RACE_ID = '202612022801'
RENDERER = '<script type="text/javascript" src="/sp/static/js/SC0201_v.js"></script>'


def receipt_page(*, header=None, result_cd=0, renderer=RENDERER, extra=None):
    if header is None:
        header = dict(selRaceNo=1, txtEventDate='2026/12/02', kyori=2025, syukai=5)
    captured = json.dumps(dict(resultCd=result_cd, C0201data=header), ensure_ascii=False)
    other = f'jsonData["XX123"]= {json.dumps(extra)};' if extra is not None else ''
    raw = (f'<html><head>{renderer}</head><body><script>var jsonData = {{}};'
           f'jsonData["SC0201"]= {captured};{other}</script></body></html>').encode()
    return receipt._body(raw, sha256(raw).hexdigest())


class ScheduledRaceDistanceTest(unittest.TestCase):
    def test_official_bound_renderer_reads_only_exact_fields_and_digits(self):
        self.assertEqual(scheduled_race_distance(receipt_page(), RACE_ID), (2025, 5))
        header = dict(selRaceNo=1, txtEventDate='2026/12/02', kyori='２，０２５', syukai='５')
        self.assertEqual(scheduled_race_distance(receipt_page(header=header), RACE_ID), (2025, 5))
        header.update(kyori='1,625', syukai=4)
        self.assertEqual(scheduled_race_distance(receipt_page(header=header), RACE_ID), (1625, 4))
        header.update(kyori='2825', syukai='7')
        self.assertEqual(scheduled_race_distance(receipt_page(header=header), RACE_ID), (2825, 7))

    def test_wrong_race_status_or_missing_header_is_held(self):
        for race_id in ('202612022802', '202612032801', '202602302801', '202612020001', '202612022813', 'private-id'):
            with self.subTest(race_id=race_id), self.assertRaises(RaceDistanceHold) as hold:
                scheduled_race_distance(receipt_page(), race_id)
            self.assertEqual(hold.exception.stage, 'HEADER_BINDING')
        for status in (False, '0', 1):
            with self.subTest(status=status), self.assertRaises(RaceDistanceHold) as hold:
                scheduled_race_distance(receipt_page(result_cd=status), RACE_ID)
            self.assertEqual(hold.exception.stage, 'HEADER_BINDING')
        for race_no, day in ((True, '2026/12/02'), ('1', '2026/12/02'), (1, '2026-12-02')):
            header = dict(selRaceNo=race_no, txtEventDate=day, kyori=2025, syukai=5)
            with self.assertRaises(RaceDistanceHold) as hold:
                scheduled_race_distance(receipt_page(header=header), RACE_ID)
            self.assertEqual(hold.exception.stage, 'HEADER_BINDING')
        with self.assertRaises(RaceDistanceHold) as hold:
            scheduled_race_distance(receipt_page(header={}, renderer=''), RACE_ID)
        self.assertEqual(hold.exception.stage, 'HEADER_BINDING')

    def test_exact_executable_renderer_is_required(self):
        for render in ('<!-- ' + RENDERER + ' -->', '<template>' + RENDERER + '</template>',
                       RENDERER.replace('text/javascript', 'application/json'),
                       RENDERER.replace('/sp/static/js/', 'https://other.invalid/sp/static/js/'),
                       RENDERER.replace('_v.js', '_v.js?unverified'), RENDERER * 2):
            with self.subTest(render=render), self.assertRaises(RaceDistanceHold) as hold:
                scheduled_race_distance(receipt_page(renderer=render), RACE_ID)
            self.assertEqual(hold.exception.stage, 'RENDERER_UNVERIFIED')

    def test_missing_or_invalid_fields_have_safe_fixed_stages(self):
        base = dict(selRaceNo=1, txtEventDate='2026/12/02', kyori=2025, syukai=5)
        incomplete = dict(base)
        del incomplete['kyori']
        for header in (incomplete, dict(base, kyori=None), dict(base, syukai='')):
            with self.subTest(header=header), self.assertRaises(RaceDistanceHold) as hold:
                scheduled_race_distance(receipt_page(header=header, extra={'C0201data': base}), RACE_ID)
            self.assertEqual(hold.exception.stage, 'FIELD_MISSING')
        for changes in (dict(kyori=True), dict(kyori=2025.0), dict(kyori='2,02,5'), dict(kyori='②025'),
                        dict(kyori='2025m-private'), dict(kyori=' 2025 '), dict(kyori='10,000'),
                        dict(kyori=0), dict(syukai='1,005'), dict(syukai={'laps': 5}), dict(syukai=21)):
            with self.subTest(changes=changes), self.assertRaises(RaceDistanceHold) as hold:
                scheduled_race_distance(receipt_page(header=dict(base, **changes)), RACE_ID)
            self.assertEqual(hold.exception.stage, 'FIELD_INVALID')
            self.assertEqual(str(hold.exception), 'GORICAL_SCHEDULED_RACE_DISTANCE_UNVERIFIED')
