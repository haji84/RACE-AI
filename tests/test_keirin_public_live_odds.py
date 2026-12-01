"""Two-market live display odds use the retained Kdreams source structure."""
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from race_ai import keirin_public_live_odds as live
from scripts import keirin_publish_live_odds as publisher
from tests.test_keirin_public_forecast_odds import CARS, DAY, RID, URL, page as trifecta_page
from tests.test_keirin_result_unread_racecard import KDREAMS_URL, kdreams_card


CUTOFF = DAY + 'T18:00:00+09:00'
BEFORE = DAY + 'T17:57:45+09:00'
AFTER = DAY + 'T18:04:45+09:00'
WANTED = {'3t': {'1-3-4'}, '2t': {'1-3', '3-1', '4-1'}}


def _price(first, second):
    return 9999.9 if (first, second) == (4, 1) else first * 10 + second + .1


def page():
    header = ''.join(f'<th class="n{car}">{car}</th>' for car in CARS)
    cells = ''.join(f'<tr><th class="n{second}">{second}</th>' + ''.join(
        f'<td>{_price(first, second) if first != second else ""}</td>' for first in CARS) +
        f'<th class="n{second}">{second}</th></tr>' for second in CARS)
    popularity = ''.join(f'<td><span class="num">{first}-{second}</span>'
                         f'<span class="odds">{_price(first, second)}</span></td>'
                         for first in CARS for second in CARS if first != second)
    exacta = (f'<div id="JS_ODDSCONTENTS_2shatan"><div class="odds_table_wrapper"><table>'
              f'<tr>{header}</tr><tr></tr>{cells}</table></div><div class="oddspop_table_wrapper">'
              f'<table><tr>{popularity}</tr></table></div></div>')
    tri = trifecta_page().decode().split('</head><body>', 1)[1]
    status, odds = tri.split('<div id="JS_ODDSCONTENTS_3rentan">', 1)
    status += '<div id="JS_ODDSSTATUS_2shatan"><p class="time">2026/11/26 17:55現在</p></div>'
    entry = kdreams_card(cars=CARS).decode().replace(KDREAMS_URL, URL)
    entry = entry.replace('<h2 class="title">', '<dl class="time"><dt>投票締切</dt><dd>18:00</dd></dl><h2 class="title">')
    return entry.replace('</body></html>', f'<div class="odds_header"><h4 class="title"></h4>{status}</div>'
                         '<div id="JS_ODDSCONTENTS_3rentan">' + odds.replace('</body></html>', '') +
                         exacta + '</body></html>').encode()


def parse(raw, *, cutoff=CUTOFF, observed=BEFORE, source_url=URL, cars=CARS, wanted=WANTED):
    return live.parse(raw, race_id=RID, url=source_url, starters=cars, cutoff_at=cutoff,
                      observed_at=observed, wanted=wanted)


class LiveOddsTest(unittest.TestCase):
    def test_two_markets_have_distinct_timestamps_exacta_orientation_and_no_payout(self):
        row, issues = parse(page())
        self.assertFalse(issues)
        tri, exacta = row['markets']['3t'], row['markets']['2t']
        self.assertEqual(tri['quotes'], {'1-3-4': 21.5})
        self.assertEqual(exacta['quotes'], {'1-3': 13.1, '3-1': 31.1})
        self.assertEqual(exacta['checked_tickets'], ['1-3', '3-1', '4-1'])
        self.assertTrue(tri['source_at'].endswith('17:54:00+09:00'))
        self.assertTrue(exacta['source_at'].endswith('17:55:00+09:00'))
        self.assertEqual(datetime.fromisoformat(tri['observed_at']), datetime.fromisoformat(BEFORE))
        self.assertEqual(live.checked(dict(schema=live.SCHEMA, day=DAY, published_at=BEFORE, races=[row]))['races'],
                         [row])

    def test_unmarked_closed_market_is_unconfirmed_and_provider_final_respects_clock(self):
        raw = page()
        row, _ = parse(raw, observed=AFTER)
        self.assertEqual([m['state'] for m in row['markets'].values()], ['unconfirmed', 'unconfirmed'])
        marker = '<span class="icon_confirmed">確定オッズ</span>'.encode()
        marked = raw.replace(b'<h4 class="title"></h4>', b'<h4 class="title">'+marker+b'</h4>')
        row, _ = parse(marked, observed=AFTER)
        self.assertEqual(row['markets']['3t']['state'], 'unconfirmed')
        row, _ = parse(marked.replace(b'17:54', b'18:03'), observed=AFTER)
        self.assertEqual(row['markets']['3t']['state'], 'final')
        self.assertEqual(row['markets']['2t']['state'], 'unconfirmed')

    def test_held_market_and_missing_numeric_prices_are_distinct(self):
        wrong = page().replace(b'>13.1</span>', b'>25.4</span>')
        row, issues = parse(wrong)
        self.assertEqual(list(row['markets']), ['3t'])
        self.assertIn('2t', issues)
        row, issues = parse(page(), wanted={'2t': {'4-1'}})
        self.assertFalse(issues)
        self.assertEqual(row['markets']['2t']['quotes'], {})
        self.assertEqual(row['markets']['2t']['checked_tickets'], ['4-1'])

    def test_invalid_candidates_do_not_create_quotes_for_other_rosters_or_routes(self):
        with self.assertRaisesRegex(ValueError, 'LIVE_ODDS_STARTER_MISMATCH'):
            parse(page(), cars=[1, 2, 3, 4, 6])
        with self.assertRaises(ValueError):
            parse(page(), source_url=URL+'?pageType=result')
        row, issues = parse(page().replace(b'17:55', b'19:55'))
        self.assertNotIn('2t', row['markets'])
        self.assertIn('2t', issues)

    def test_latest_keeps_previous_market_on_failure_and_rejects_stale_and_open_over_final(self):
        row, _ = parse(page())
        previous = deepcopy(row)
        previous['markets']['3t'].update(state='final', observed_at=AFTER, source_at=DAY+'T18:03:00+09:00')
        incoming = deepcopy(row)
        incoming['markets'].pop('2t')
        self.assertEqual(publisher._merge_rows([previous], [incoming]), [previous])
        incoming['markets']['3t'].update(state='final', observed_at=AFTER, source_at=DAY+'T18:01:00+09:00')
        self.assertEqual(publisher._merge_rows([previous], [incoming]), [previous])
        incoming['markets']['3t'].update(source_at=DAY+'T18:04:00+09:00', quotes={'1-3-4': 25.4})
        merged, = publisher._merge_rows([previous], [incoming])
        self.assertEqual(merged['markets']['2t'], previous['markets']['2t'])
        self.assertEqual(merged['markets']['3t']['quotes'], {'1-3-4':25.4})

    def test_freshness_checks_far_open_numeric_and_recent_unconfirmed_but_never_repolls_final(self):
        later_cutoff = DAY + 'T22:00:00+09:00'
        displayed, _ = parse(page(), cutoff=later_cutoff)
        target = publisher.Target(later_cutoff, CARS, WANTED)
        at = datetime.fromisoformat(BEFORE) + timedelta(minutes=15)
        self.assertFalse(publisher._fresh(target, displayed, at))
        for market in displayed['markets'].values():
            market['quotes'] = {}
        self.assertTrue(publisher._fresh(target, displayed, at))

        closed, _ = parse(page(), observed=AFTER)
        target = publisher.Target(CUTOFF, CARS, WANTED)
        at = datetime.fromisoformat(AFTER)
        self.assertTrue(publisher._fresh(target, closed, at + timedelta(minutes=29)))
        self.assertFalse(publisher._fresh(target, closed, at + timedelta(minutes=30)))
        for market in closed['markets'].values():
            market['state'] = 'final'
        self.assertTrue(publisher._fresh(target, closed, at + timedelta(minutes=30)))

    def test_confirmed_quote_observation_clock_renews_when_open_prices_unchanged(self):
        row, _ = parse(page())
        previous = row['markets']['3t']
        now = (datetime.fromisoformat(previous['observed_at']) + timedelta(minutes=10)).isoformat()
        current = dict(previous, observed_at=now)
        self.assertEqual(publisher._merge_market(previous, current), current)

    def test_store_compare_and_swap_writes_only_live_projection(self):
        row, _ = parse(page())
        store = Mock()
        store.head.return_value = 'a' * 40
        store.commit.return_value = 'b' * 40
        path = f'live-odds/{DAY}.json'
        body = dict(schema=live.SCHEMA, day=DAY, published_at=BEFORE, races=[row])
        store.read_previous.side_effect = [None, publisher.public.canonical(body) + b'\n']
        store.run.return_value = (path+'\n').encode()
        result = publisher.publish(store, DAY, [row], now=lambda: datetime.fromisoformat(BEFORE))
        self.assertEqual(result['commit'], 'b'*40)
        self.assertEqual(list(store.commit.call_args.args[0]), [path])
        self.assertNotIn('market-odds', list(store.commit.call_args.args[0])[0])

    def test_same_run_capture_is_reused_and_provider_pause_short_circuits(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            content = page()
            digest = sha256(content).hexdigest()
            (root/'raw').mkdir()
            (root/'raw'/f'{digest}.html').write_bytes(content)
            receipt = dict(url=URL, bytes_sha256=digest, bytes=len(content), status=200, captured_at=BEFORE)
            (root/'cards-observed.json').write_text(json.dumps([dict(race_id=RID, kdreams_receipt=receipt)]))
            fetch, store, result_store = Mock(), Mock(), Mock()
            store.read_previous.return_value = None
            target = publisher.Target(CUTOFF, CARS, WANTED)
            with (patch.object(publisher.daily, 'source_state', return_value=('results', False, None)),
                  patch.object(publisher, 'public_targets', return_value=({RID:target}, 0)),
                  patch.object(publisher, 'publish', return_value={'published_races':1}) as write):
                output = publisher.run(DAY, store, result_store, root, captured_from=root, fetch=fetch,
                                       now=lambda: datetime.fromisoformat(BEFORE))
                self.assertEqual((output['captured_reused'], output['requests']), (1, 0))
                self.assertEqual(write.call_args.args[2][0]['markets']['2t']['quotes']['1-3'], 13.1)
            with patch.object(publisher.daily, 'source_state', return_value=('results', True, None)):
                output = publisher.run(DAY, store, result_store, root, captured_from=root, fetch=fetch)
                self.assertEqual(output['state'], 'LIVE_ODDS_PROVIDER_PAUSED')
            fetch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
