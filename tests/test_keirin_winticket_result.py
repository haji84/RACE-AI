from unittest import TestCase

from scripts.keirin_winticket_result import parse_result


RACE = '20240101-24-01'
URL = 'https://www.winticket.jp/keirin/utsunomiya/raceresult/2024010124/1/1'


def detail(third_status='3', third_path='/keirin/cyclist/010003'):
    return f"""
        <html><head><title>宇都宮競輪 第４４回下野新聞社杯（2024年1月1日)1レース 結果【ウィンチケット競輪】</title></head>
        <body><h1>1 R F2 A級チャレンジ予選 終了 2024年1月1日</h1>
        <table><thead><tr><th>着</th><th>車</th><th>選手名</th><th>着差</th>
        <th>上り</th><th>決</th><th>SB</th></tr></thead><tbody>
        <tr><td>2</td><td>4</td><td><a href="/keirin/cyclist/010004">青選手</a></td>
        <td>３車身</td><td>15.2</td><td>逃</td><td>B</td></tr>
        <tr><td>1</td><td>1</td><td><a href="/keirin/cyclist/010001">白選手</a></td>
        <td></td><td>14.5</td><td>捲</td><td>S</td></tr>
        <tr><td>{third_status}</td><td>3</td><td><a href="{third_path}">赤選手</a></td>
        <td></td><td></td><td></td><td></td></tr></tbody></table></body></html>
    """.encode()


class WinticketResultTest(TestCase):
    def test_registration_and_finish_keep_their_race_car(self):
        received = parse_result(detail(third_status='欠'), RACE, URL)
        self.assertEqual(received['winning_method'], '捲')
        self.assertEqual(received['recorded_b'], 4)
        self.assertEqual(received['race_grade'], 'F2')
        self.assertEqual(received['race_stage'], '予選')
        self.assertEqual(received['winners'], [1])
        self.assertEqual(received['riders'][0]['registration'], '010001')
        self.assertEqual(received['riders'][1]['status'], 'absent')

    def test_foreign_and_duplicated_profile_ids_are_rejected(self):
        for path in ('https://other.example/keirin/cyclist/010003', '/keirin/cyclist/010001'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                parse_result(detail(third_path=path), RACE, URL)

    def test_two_winners_have_no_single_deciding_method(self):
        received = parse_result(detail(third_status='1同着'), RACE, URL)
        self.assertEqual(received['winners'], [1, 3])
        self.assertIsNone(received['winning_method'])

    def test_disqualified_rider_keeps_registration_when_detail_cells_are_collapsed(self):
        crowded = detail(third_status='失').decode().replace(
            '<td><a href="/keirin/cyclist/010003">赤選手</a></td>\n        '
            '<td></td><td></td><td></td><td></td>',
            '<td colspan="5"><a href="/keirin/cyclist/010003">赤選手</a></td>',
        )
        received = parse_result(crowded.encode(), RACE, URL)
        third = received['riders'][1]
        self.assertEqual(third['registration'], '010003')
        self.assertEqual(third['status'], 'disqualified')
        self.assertIsNone(third['finish_rank'])
        self.assertIsNone(third['marks'])
        self.assertIsNone(received['recorded_b'])
