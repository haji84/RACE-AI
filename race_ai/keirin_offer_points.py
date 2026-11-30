"""Apply the display point limits to the same pre-cutoff odds evidence for all arms."""

from datetime import timedelta
from math import isfinite

from .keirin_nationwide_auto_generator import when


STANDARD_CAP = 8
HIGH_DIVIDEND_CAP = 12
QUOTE_AGE = timedelta(minutes=5)


def ticket_key(order):
    return '-'.join(map(str, order))


def valid_quote(value):
    return type(value) in (int, float) and isfinite(value) and 1 <= value < 9999.9


def maximum(anchor):
    if anchor is None or 20 < anchor < 100:
        return STANDARD_CAP
    if anchor <= 10:
        return 2
    return 4 if anchor <= 20 else HIGH_DIVIDEND_CAP


def fresh_prices(book, race_id, selected, starter_cars):
    if book is None:
        return None
    row = next((row for row in book['races'] if row['race_id'] == race_id), None)
    if row is None or row.get('starter_cars') != sorted(starter_cars):
        return None
    published_at = row.get('published_at', book['published_at'])
    source, observed, published = map(when, (row['source_at'], row['observed_at'], published_at))
    if not source <= observed <= published <= selected or selected - source > QUOTE_AGE:
        return None
    return dict(source_at=row['source_at'], observed_at=row['observed_at'], published_at=published_at,
                quotes=row['quotes'])


def anchor_quote(tickets, prices):
    quote = prices['quotes'].get(ticket_key(tickets[0])) if prices is not None else None
    return quote if valid_quote(quote) else None


def selected_prices(prices, tickets):
    if anchor_quote(tickets, prices) is None:
        return None
    quotes = prices['quotes']
    return dict(prices, quotes={key: quotes[key] for key in map(ticket_key, tickets)
                                if key in quotes and valid_quote(quotes[key])})


def validate_prices(prices, tickets, selected):
    anchor = None
    if prices is not None:
        if type(prices) is not dict or set(prices) != {'source_at', 'observed_at', 'published_at', 'quotes'}:
            raise ValueError('KEIRIN_OFFER_ODDS_SCHEMA')
        source, observed, published = (when(prices[key]) for key in ('source_at', 'observed_at', 'published_at'))
        quotes = prices['quotes']
        if not (source <= observed <= published <= selected and selected - source <= QUOTE_AGE and
                type(quotes) is dict and set(quotes) <= set(map(ticket_key, tickets)) and
                all(valid_quote(value) for value in quotes.values())):
            raise ValueError('KEIRIN_OFFER_ODDS_TIME_OR_TICKET')
        anchor = anchor_quote(tickets, prices)
        if anchor is None:
            raise ValueError('KEIRIN_OFFER_ODDS_ANCHOR')
    if len(tickets) > maximum(anchor):
        raise ValueError('KEIRIN_OFFER_ODDS_CAP')
