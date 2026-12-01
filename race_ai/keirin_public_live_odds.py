"""Timestamped Kdreams odds for the Site's public tickets, isolated from model inputs."""
from math import isfinite
import re

from . import keirin_public_forecast_odds as source
from . import keirin_public_forecasts as public
from .keirin_result_unread_racecard import _document, _kdreams_riders
from .keirin_public_two_source_normalizer import _kdreams_header_cutoff


SCHEMA = 'KEIRIN_PUBLIC_LIVE_ODDS_V1'
MARKETS = {'3t': ('3rentan', 3), '2t': ('2shatan', 2)}
STATES = ('open', 'final', 'unconfirmed')
when = public.when


def checked(body):
    public.need(type(body) is dict and set(body) == {'schema', 'day', 'published_at', 'races'} and
                body['schema'] == SCHEMA, 'LIVE_ODDS_SCHEMA')
    day = public.official._day(body['day'])
    posted = when(body['published_at'])
    races = body['races']
    public.need(type(races) is list and 0 < len(races) <= public.official.MAX_RACES, 'LIVE_ODDS_RACES')
    public.official._ids([row['race_id'] for row in races], day)
    for row in races:
        public.need(set(row) == {'race_id', 'cutoff_at', 'starter_cars', 'markets'} and
                    source._day(row['cutoff_at']) == day, 'LIVE_ODDS_ROW')
        cars = row['starter_cars']
        cutoff = when(row['cutoff_at'])
        public.need(type(cars) is list and 3 <= len(cars) <= 9 and cars == sorted(set(cars)) and
                    all(type(car) is int and 1 <= car <= 9 for car in cars), 'LIVE_ODDS_STARTERS')
        markets = row['markets']
        public.need(type(markets) is dict and bool(markets) and markets.keys() <= MARKETS.keys(), 'LIVE_ODDS_MARKETS')
        for key, market in markets.items():
            public.need(set(market) == {'source_url', 'source_at', 'observed_at', 'state', 'quotes', 'checked_tickets'} and
                        market['state'] in STATES, 'LIVE_ODDS_MARKET')
            source._source_url(row['race_id'], market['source_url'])
            observed = when(market['observed_at'])
            reported = when(market['source_at']) if market['source_at'] is not None else None
            public.need(observed <= posted and (reported is None or
                        (reported <= observed and source._day(market['source_at']) == day)), 'LIVE_ODDS_CLOCK')
            public.need((market['state'] != 'final' or (reported is not None and cutoff <= reported)) and
                        (market['state'] != 'open' or observed < cutoff), 'LIVE_ODDS_STATE_CLOCK')
            quotes = market['quotes']
            places = MARKETS[key][1]
            max_quotes = 504 if key == '3t' else 72
            checked_tickets = market['checked_tickets']
            public.need(type(checked_tickets) is list and len(checked_tickets) <= max_quotes and
                        checked_tickets == sorted(set(checked_tickets)) and all(
                re.fullmatch(fr'[1-9](?:-[1-9]){{{places-1}}}', combo) and
                len(set(combo.split('-'))) == places and set(map(int, combo.split('-'))) <= set(cars)
                for combo in checked_tickets), 'LIVE_ODDS_CHECKED_TICKETS')
            public.need(type(quotes) is dict and quotes.keys() <= set(checked_tickets) and all(
                type(quote) in (int, float) and isfinite(quote) and 1 <= quote < 9999.9
                for quote in quotes.values()), 'LIVE_ODDS_QUOTE')
    return body


def _exacta_table(market, cars):
    table = source._selection(market, '.odds_table_wrapper table')
    rows = table.select(':scope > tbody > tr, :scope > tr')
    public.need(len(rows) == len(cars) + 2, 'LIVE_ODDS_EXACTA_ROWS')
    firsts = [source._car(cell) for cell in rows[0].select(':scope > th[class]')]
    public.need(len(firsts) == len(cars) and set(firsts) == cars, 'LIVE_ODDS_EXACTA_FIRST')
    seconds, quotes = set(), {}
    for row in rows[2:]:
        labels = [source._car(cell) for cell in row.select(':scope > th[class]')]
        public.need(1 <= len(labels) <= 2 and len(set(labels)) == 1, 'LIVE_ODDS_EXACTA_SECOND')
        second = labels[0]
        cells = row.select(':scope > td')
        public.need(second in cars and second not in seconds and len(cells) == len(firsts), 'LIVE_ODDS_EXACTA_SECOND')
        seconds.add(second)
        quotes.update((f'{first}-{second}', source._number(cell))
                      for first, cell in zip(firsts, cells) if first != second)
    return quotes


def _popular(section, quotes, places, *, require_all):
    popular = source._selection(section, '.oddspop_table_wrapper')
    seen = set()
    for cell in popular.select('td'):
        combo = source._text(cell.select_one('span.num'))
        if re.fullmatch(fr'[1-9](?:-[1-9]){{{places-1}}}', combo):
            public.need(combo in quotes and quotes[combo] == source._number(source._selection(cell, 'span.odds')),
                        'LIVE_ODDS_POPULAR_CROSSCHECK')
            seen.add(combo)
    public.need(bool(seen) and (not require_all or seen == quotes.keys()), 'LIVE_ODDS_POPULAR_CROSSCHECK')


def _market(doc, market, places, cars, race_id, url, observed, cutoff, actual_cutoff, confirmed, wanted):
    status = source._selection(doc, f'.odds_header #JS_ODDSSTATUS_{market}')
    timestamps = status.select('p.time')
    public.need(len(timestamps) <= 1, 'LIVE_ODDS_SOURCE_CLOCK')
    printed = source._text(timestamps[0]) if timestamps else ''
    source_at = None
    if printed:
        match = source.SOURCE_TIME.fullmatch(printed)
        public.need(match is not None, 'LIVE_ODDS_SOURCE_CLOCK')
        y, m, d, h, minute = match.groups()
        source_at = f'{y}-{m}-{d}T{h}:{minute}:00+09:00'
        public.need(source_at[:10].replace('-', '') == race_id[:8] and when(source_at) <= observed,
                    'LIVE_ODDS_SOURCE_CLOCK')
    section = source._selection(doc, f'#JS_ODDSCONTENTS_{market}')
    quotes = _exacta_table(section, cars) if places == 2 else source._table_quotes(section, cars)
    _popular(section, quotes, places, require_all=places == 2)
    final = confirmed and source_at is not None and max(cutoff, actual_cutoff) <= when(source_at)
    state = 'final' if final else 'open' if observed < min(cutoff, actual_cutoff) and not confirmed else 'unconfirmed'
    checked_tickets = sorted(wanted & quotes.keys())
    return dict(source_url=url, source_at=source_at, observed_at=observed.isoformat(), state=state,
                checked_tickets=checked_tickets,
                quotes={key: quotes[key] for key in checked_tickets if quotes[key] is not None and quotes[key] >= 1})


def parse(raw, *, race_id, url, starters, cutoff_at, observed_at, wanted):
    """Check market-specific prices and timestamps against the canonical entry and roster."""
    source._source_url(race_id, url)
    doc = _document(raw, url)
    content = source._selection(doc, 'section.raceinfo_section div.raceinfo_contents')
    riders, _ = _kdreams_riders(content)
    cars = set(starters)
    public.need(cars == riders.keys(), 'LIVE_ODDS_STARTER_MISMATCH')
    header = source._selection(content, ':scope > div.racecard_header')
    actual_cutoff = when(_kdreams_header_cutoff(header, race_id))
    observed, cutoff = when(observed_at), when(cutoff_at)
    confirmed = any(source._text(marker) == '確定オッズ'
                    for marker in doc.select('.odds_header h4.title > span.icon_confirmed'))
    markets, held = {}, {}
    for key, (name, places) in MARKETS.items():
        if not wanted.get(key):
            continue
        try:
            markets[key] = _market(doc, name, places, cars, race_id, url, observed, cutoff,
                                   actual_cutoff, confirmed, wanted[key])
        except (ValueError, TypeError) as error:
            reason = str(error)
            held[key] = reason if reason.startswith('KEIRIN_PUBLIC_') and reason.isascii() else 'INVALID_MARKET'
    return dict(race_id=race_id, cutoff_at=cutoff_at, starter_cars=starters, markets=markets), held
