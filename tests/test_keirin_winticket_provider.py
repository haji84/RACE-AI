"""Unit tests for WINTICKET public Keirin provider."""
from datetime import datetime, timedelta, timezone

from scripts import keirin_winticket_provider as wt

JST = timezone(timedelta(hours=9))


def test_collect_races_from_json_cups_and_schedules():
    payload = {
        'cups': [
            {
                'id': '2026121581',
                'venueId': '81',
                'startDate': '2026-12-15',
                'schedules': [
                    {'index': 3, 'date': '2026-12-17', 'races': [{'number': 5}, {'number': 9}]},
                ],
            }
        ]
    }
    found = {}
    wt._collect_races_from_json(payload, '20261217', found)
    assert ('81', 5) in found
    assert ('81', 9) in found
    ref = found[('81', 5)]
    assert ref['slug'] == 'kokura'
    assert ref['index'] == 3
    assert ref['result_url'] == 'https://www.winticket.jp/keirin/kokura/raceresult/2026121581/3/5'


def test_parse_winticket_lines_and_comments_normal_and_seri():
    data = {
        'entries': [
            {'number': 1, 'comment': '自力で頑張ります'},
            {'number': 2, 'comment': '1番の後ろへ'},
            {'number': 3, 'comment': '単騎で一発狙う'},
        ],
        'linePrediction': [[1, 2], [4, 5], [6, 7], [3]],
    }
    res = wt.parse_winticket_lines_and_comments_from_json(data, [1, 2, 3, 4, 5, 6, 7])
    assert res['line_groups'] == [[1, 2], [4, 5], [6, 7], [3]]
    assert not res['line_contested']
    assert res['comments'][1] == '自力で頑張ります'
    assert res['comments'][2] == '1番の後ろへ'

    # Contested (競り) formation
    seri_data = {
        'lines': [[[1], [2, 5]], [[4], [6]], [[3], [7]]],
    }
    res2 = wt.parse_winticket_lines_and_comments_from_json(seri_data, [1, 2, 3, 4, 5, 6, 7])
    assert res2['line_contested'] is True
    assert res2['contested_cars'] == [2, 5]


def test_parse_winticket_settlement_from_json_and_html():
    now = datetime(2026, 12, 17, 22, 15, tzinfo=JST)
    payload = {
        'payouts': [
            {'betType': 'trifecta', 'numbers': [3, 1, 5], 'payout': 6300, 'popularity': 24},
            {'betType': 'exacta', 'numbers': [3, 1], 'payout': 2070, 'popularity': 8},
            {'betType': 'trio', 'numbers': [5, 1, 3], 'payout': 410, 'popularity': 1},
            {'betType': 'quinella', 'numbers': [3, 1], 'payout': 300, 'popularity': 1},
        ]
    }
    s = wt.parse_winticket_settlement_from_json(payload, now)
    assert s is not None
    assert s['tri_combo'] == '3-1-5' and s['tri_payout'] == 6300 and s['tri_popularity'] == 24
    assert s['exa_combo'] == '3-1' and s['exa_payout'] == 2070
    assert s['trio_combo'] == '1=3=5' and s['trio_payout'] == 410
    assert s['qui_combo'] == '1=3' and s['qui_payout'] == 300

    html = """
    <html><body><table>
      <tr><td>3連単</td><td>4-2-1</td><td>2,670円</td><td>9番人気</td></tr>
      <tr><td>2車単</td><td>4-2</td><td>450円</td><td>1番人気</td></tr>
      <tr><td>3連複</td><td>1=2=4</td><td>1,020円</td><td>6番人気</td></tr>
      <tr><td>2車複</td><td>2=4</td><td>220円</td><td>1番人気</td></tr>
    </table></body></html>
    """
    s2 = wt.parse_winticket_settlement_from_html(html, now)
    assert s2 is not None
    assert s2['tri_combo'] == '4-2-1' and s2['tri_payout'] == 2670 and s2['tri_popularity'] == 9
    assert s2['qui_combo'] == '2=4' and s2['qui_payout'] == 220


def test_parse_winticket_racecard_to_parsed():
    ref = wt._make_race_ref('81', '2026121581', 3, 5)
    jdata = {
        'race': {
            'name': 'A級特一般',
            'grade': 'F2',
            'closeAt': '2026-12-17T22:00:00+09:00',
            'entries': [
                {'number': i, 'player': {'name': f'選手{i}', 'class': 'A2', 'style': '逃', 'age': 28},
                 'gear': 3.92, 'racePoint': 85.0 + i, 'winRate': 20.0, 'top2Rate': 40.0, 'top3Rate': 60.0, 'backCount': 5}
                for i in range(1, 8)
            ],
            'linePrediction': [[1, 2], [3, 4], [5, 6, 7]],
        }
    }
    res = wt.parse_winticket_racecard_to_parsed(jdata, ref, '20261217')
    assert res is not None
    parsed, cutoff = res
    assert cutoff == '22:00'
    assert parsed['race'][1] == '81' and parsed['race'][3] == '小倉' and parsed['race'][4] == 5
    assert len(parsed['entries']) == 7
    assert len(parsed['line_predictions']) == 7
    assert parsed['source_provider'] == 'winticket'


def test_jp_relay_allowlist_and_secret_routing(monkeypatch):
    from scripts.jp_relay import app as relay_app

    assert relay_app.validate_target_url('https://api.winticket.jp/v1/keirin/cups?date=20261218') is not None
    assert relay_app.validate_target_url('https://www.winticket.jp/keirin/racecard') is not None
    assert relay_app.validate_target_url('https://keirin.netkeiba.com/race/entry/?race_id=202612188101') is not None
    assert relay_app.validate_target_url('https://www.oddspark.com/keirin/ALLRaceResult.do?joCode=81&kaisaiBi=20261218') is not None
    # Disallow non-https, credentials, custom ports, and arbitrary hosts
    assert relay_app.validate_target_url('http://www.winticket.jp/keirin/') is None
    assert relay_app.validate_target_url('https://evil.example.com/foo') is None
    assert relay_app.validate_target_url('https://www.winticket.jp.evil.com/foo') is None
    assert relay_app.validate_target_url('https://user:pass@www.winticket.jp/keirin/') is None
    assert relay_app.validate_target_url('https://www.winticket.jp:8443/keirin/') is None

    captured = {}
    class _FakeResp:
        status = 200
        headers = {'Content-Type': 'application/json'}
        def read(self):
            return b'{"ok":true}'
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def _fake_urlopen(req, timeout=15.0):
        captured['url'] = req.full_url
        captured['secret'] = req.get_header('X-relay-secret')
        return _FakeResp()

    monkeypatch.setenv('JP_RELAY_URL', 'https://keirin-jp-relay-test.a.run.app/')
    monkeypatch.setenv('JP_RELAY_SECRET', 's3cr3t')
    monkeypatch.setattr(wt.urllib.request, 'urlopen', _fake_urlopen)
    st, raw, ctype = wt.fetch_bytes_via_jp_relay('https://api.winticket.jp/v1/keirin/cups?date=20261218')
    assert st == 200 and raw == b'{"ok":true}' and 'json' in ctype
    assert captured['url'].startswith('https://keirin-jp-relay-test.a.run.app/fetch?url=https%3A%2F%2Fapi.winticket.jp')
    assert captured['secret'] == 's3cr3t'


