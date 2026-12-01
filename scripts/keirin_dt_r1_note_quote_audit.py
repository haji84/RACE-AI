"""Audit coverage of saved same-card trifecta prices without reading results."""

from collections import Counter
from hashlib import sha256

from race_ai import keirin_market_quote_archive as market
from race_ai import keirin_nationwide_cipher_history as git
from race_ai import keirin_official_run_history as codec
from race_ai import keirin_public_forecast_odds as odds
from research.chatgpt_dt_r1.policy import clock


SCHEMA = 'DT_R1_NOTE_SAME_CARD_QUOTE_AUDIT_V1'
DAY = '2026-12-01'
RUN_ID = '46515175482'
FORECAST_RACES = 83
FORECAST_ARCHIVE_COMMIT = '662251b728b78191ea084f96c688fd7d04399f8e'
FORECAST_FROZEN_AT = '2026-12-01T06:21:18.065166+09:00'
QUOTE_RACES = 66
QUOTE_ARCHIVE_COMMIT = 'f5a8cc97c395f7723fab69facba004918ce0213b'
QUOTE_SEALED_AT = '2026-12-01T06:21:25.192014+09:00'
QUOTE_PATH = 'market-odds/2026-12-01/1796073685-46515175482.sealed.json'
QUOTE_CIPHER_SHA256 = '2d122f1ee9deae2c85efca6b40c9583735a9dcd7a3012f3abb97d8a8b0650303'
MAX_QUOTE_BYTES = 8 * 1024 * 1024 + 1


def _need(condition, reason):
    if not condition:
        raise ValueError('DT_R1_NOTE_QUOTE_AUDIT_' + reason)


def _read_quotes(work, private, day, sealed):
    raw = git.read_blob_bytes(work, QUOTE_ARCHIVE_COMMIT, QUOTE_PATH, max_bytes=MAX_QUOTE_BYTES)
    _need(raw is not None and sha256(raw).hexdigest() == QUOTE_CIPHER_SHA256, 'CIPHER_SHA')
    header = codec._checked_cipher(raw)
    _need(header['day_jst'] == day and clock(header['observed_at']) == sealed, 'ENVELOPE')
    packet = codec.verified_evidence_reader(private)(raw)
    _need(type(packet) is dict and set(packet) == {'schema', 'day_jst', 'book', 'source_pins', 'safe_report'}
          and packet['schema'] == market.SCHEMA and packet['day_jst'] == day, 'BOOK_SCOPE')
    book = odds.checked(packet['book'])
    _need(book['day'] == day and clock(book['published_at']) == sealed and len(book['races']) == QUOTE_RACES
          and packet['safe_report'] == dict(day_jst=day, source_races=QUOTE_RACES), 'BOOK_SCOPE')
    market._checked_pins(book, packet['source_pins'])
    return {row['race_id']: row for row in book['races']}, packet['source_pins']


def _source_hold(original, quote, pin, *, calculated, frozen):
    evidence = original['evidence']
    if pin['bytes_sha256'] != evidence['source_sha256']:
        return 'SOURCE_SHA_MISMATCH'
    if quote['source_url'] != evidence['source_url']:
        return 'SOURCE_URL_MISMATCH'
    if pin['starter_cars'] != original['forecast']['starters'] or pin['starter_cars'] != original['selection']['starter_cars']:
        return 'STARTERS_MISMATCH'
    observed = clock(quote['observed_at'])
    if observed != clock(evidence['observed_at']):
        return 'OBSERVATION_MISMATCH'
    cutoff = clock(evidence['published_cutoff_at'])
    if not (clock(quote['source_at']) <= observed <= calculated <= frozen < cutoff):
        return 'QUOTE_NOT_PRE_CALCULATION'
    return None


def audit(work, proof, originals, private, now):
    """Join authenticated originals after the caller checks canonical Git ancestry."""
    receipt = proof.receipt
    frozen, sealed = (clock(at) for at in (FORECAST_FROZEN_AT, QUOTE_SEALED_AT))
    checked_at = now()
    _need(receipt['day_jst'] == DAY and receipt['producer_run_id'] == RUN_ID
          and receipt['producer_run_attempt'] == 1 and receipt['archive_commit'] == FORECAST_ARCHIVE_COMMIT
          and receipt['new_forecasts'] == len(originals) == FORECAST_RACES
          and clock(receipt['forecasts_frozen_at']) == frozen
          and proof.started <= frozen <= proof.logged <= checked_at and frozen < sealed <= checked_at,
          'ORIGINAL_SCOPE')
    _need(QUOTE_PATH == f'market-odds/{DAY}/{int(sealed.timestamp())}-{RUN_ID}.sealed.json', 'QUOTE_PATH')
    quotes, pins = _read_quotes(work, private, DAY, sealed)

    holds = Counter()
    matches = presealed = fixed = selected = quoted = full = partial = 0
    for rid, original in originals.items():
        tickets = original['selection']['tickets']
        anchor = original['forecast']['trifectas'][0]['cars']
        _need(1 <= len(tickets) <= 12 and tickets[0] == anchor, 'ORIGINAL_SELECTION')
        selected += len(tickets)
        quote = quotes.get(rid)
        if quote is None:
            holds['QUOTE_CARD_ABSENT'] += 1
            continue
        calculated = clock(original['evidence']['calculated_at'])
        reason = _source_hold(original, quote, pins[rid], calculated=calculated, frozen=frozen)
        if reason is not None:
            holds[reason] += 1
            continue
        matches += 1
        presealed += int(sealed <= calculated)
        prices = quote['quotes']
        fixed += int('-'.join(map(str, anchor)) in prices)
        covered = sum('-'.join(map(str, ticket)) in prices for ticket in tickets)
        quoted += covered
        full += int(covered == len(tickets))
        partial += int(0 < covered < len(tickets))

    return dict(schema=SCHEMA, state='SAME_CARD_QUOTE_COVERAGE_MEASURED', day_jst=DAY,
        producer_run_id=RUN_ID, producer_run_attempt=1, forecast_archive_commit=FORECAST_ARCHIVE_COMMIT,
        forecast_frozen_at=FORECAST_FROZEN_AT, quote_archive_commit=QUOTE_ARCHIVE_COMMIT,
        quote_cipher_sha256=QUOTE_CIPHER_SHA256, quote_envelope_at=QUOTE_SEALED_AT, market='trifecta',
        registered_forecasts=FORECAST_RACES, quote_archive_races=QUOTE_RACES,
        quote_cards_outside_originals=len(quotes.keys() - originals.keys()),
        source_matched_pre_calculation_races=matches, source_matched_sealed_before_calculation_races=presealed,
        source_matched_not_sealed_before_calculation_races=matches - presealed, holds=dict(holds),
        fixed_one=dict(requested_races=FORECAST_RACES, races_with_quote=fixed, coverage=fixed / FORECAST_RACES,
                       same_card_races_without_numeric_anchor=matches - fixed),
        adaptive=dict(requested_races=FORECAST_RACES, selected_tickets=selected, quoted_tickets=quoted,
                      races_with_all_quotes=full, races_with_partial_quotes=partial,
                      same_card_races_without_selected_quotes=matches - full - partial,
                      ticket_coverage=quoted / selected, complete_race_coverage=full / FORECAST_RACES),
        target_result_reads=0, outcome_checks=0, payout_evaluation='NOT_RUN',
        provider_source_requests=0, state_writes=0, production_promoted=False)
