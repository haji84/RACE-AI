"""Set public point limits from pre-cutoff rankings and timely odds."""

from datetime import timedelta
from math import isfinite

from .keirin_nationwide_auto_generator import when


STANDARD_CAP = 8
UPSET_CAP = 12
UPSET_REASON = 'UPSET_SPREAD'
UPSET_POLICY = 'upset-spread-v1'
UPSET_MIN_SUPPORT_RATIO = .50
UPSET_MAX_WINNER_SHARE = .50
QUOTE_AGE = timedelta(minutes=5)


def ticket_key(order):
    return '-'.join(map(str, order))


def valid_quote(value):
    return type(value) in (int, float) and isfinite(value) and 1 <= value < 9999.9


def maximum(anchor, *, legacy=False):
    if anchor is not None and anchor <= 10:
        return 2
    if anchor is not None and anchor <= 20:
        return 4
    return UPSET_CAP if legacy and anchor is not None and anchor >= 100 else STANDARD_CAP


def valid_upset_shape(tickets):
    return STANDARD_CAP < len(tickets) <= UPSET_CAP and len({ticket[0] for ticket in tickets}) >= 3


def upset_cap(tickets, support):
    """Find the widest existing prefix with credible, competing winners.

    Support can come from a model law or an uncalibrated model score. Only
    ratios are used here. This assigns neither a hit probability nor confidence.
    """
    if not tickets:
        return 0
    peak = max(support.get(tuple(ticket), 0) for ticket in tickets[:UPSET_CAP])
    if not isfinite(peak) or peak <= 0:
        return 0
    eligible = 0
    by_winner = {}
    for count, ticket in enumerate(tickets[:UPSET_CAP], 1):
        weight = support.get(tuple(ticket), 0) / peak
        if not isfinite(weight) or weight < UPSET_MIN_SUPPORT_RATIO:
            break
        by_winner[ticket[0]] = by_winner.get(ticket[0], 0) + weight
        if (count > STANDARD_CAP and len(by_winner) >= 3 and
                max(by_winner.values()) <= UPSET_MAX_WINNER_SHARE * sum(by_winner.values())):
            eligible = count
    return eligible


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


def validate_prices(prices, tickets, selected, *, upset=False, legacy=False):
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
    if not (valid_upset_shape(tickets) if upset else len(tickets) <= maximum(anchor, legacy=legacy)):
        raise ValueError('KEIRIN_OFFER_ODDS_CAP')
