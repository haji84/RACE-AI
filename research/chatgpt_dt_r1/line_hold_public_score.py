"""Aggregate a frozen DT-R1 supplement against public post-cutoff corroboration."""
from collections import Counter
from datetime import datetime
import re

from race_ai import keirin_secondary_result_consensus as consensus
from scripts.keirin_forward_score import confirmed_order
from scripts.keirin_public_site_results import validate_roster

from . import public_shortlists
from .pipeline import EXACTA_K, TRIFECTA_K, summarize_predictions
from .policy import RACE_TIMEZONE, check_race_day, checked_day, clock, digest, validate_forecast

SCHEMA = 'DT_R1_LINE_HOLD_PUBLIC_SCORE_V1'
SCOPE = 'KDREAMS_NETKEIRIN_POST_CUTOFF_CORROBORATION'
_RESULT_FIELDS = {'schema', 'date', 'checked_at', 'races'}
_RESULT_STATES = ('matched', 'held', 'pending', 'missing', 'malformed', 'roster_unverified')


def _need(ok, code):
    if not ok:
        raise ValueError('DT_R1_LINE_HOLD_PUBLIC_SCORE_' + code)


def _race_id(rid, day):
    return type(rid) is str and re.fullmatch(day.replace('-', '') + r'[0-9]{2}(?:0[1-9]|1[0-2])', rid)


def _check_frozen(forecasts, selections, day, as_of):
    _need(type(forecasts) is dict and type(selections) is dict and forecasts.keys() == selections.keys() and
          len(forecasts) <= public_shortlists.MAX_RACES, 'FORECAST_SELECTION_PARTITION')
    checked = {}
    for rid, raw in forecasts.items():
        prepared = validate_forecast(raw)
        _need(_race_id(rid, day) and prepared['race_id'] == rid and prepared['day'] == day and
              prepared['status'] == 'READY' and prepared['cohort'] == 'retrospective' and
              prepared['model_id'] == public_shortlists.MODEL and
              prepared['model_sha256'] == public_shortlists.MODEL_SHA and
              digest(raw.get('starters', prepared['starters'])) == digest(prepared['starters']),
              'FROZEN_FORECAST_IDENTITY')
        selection = selections[rid]
        _need(type(selection) is dict and set(selection) == public_shortlists.RACE_FIELDS, 'SELECTION_SCHEMA')
        cutoff, selected, source = (clock(selection[key]) for key in ('cutoff_at', 'selected_at', 'source_at'))
        _need(source < cutoff and source <= selected <= as_of, 'SELECTION_CLOCK')
        if prepared.get('prediction_at') is not None:
            _need(source <= clock(prepared['prediction_at']) <= selected, 'INPUT_CLOCK')
        rebuilt = public_shortlists.select(prepared, cutoff_at=selection['cutoff_at'],
            selected_at=selection['selected_at'], source_at=selection['source_at'])
        _need(digest(rebuilt) == digest(selection), 'SELECTION_CHANGED')
        checked[rid] = prepared
    return checked


def _index_results(results, day, as_of):
    if results is None:
        return {}, None
    _need(type(results) is dict and set(results) == _RESULT_FIELDS and
          results['schema'] == 'KEIRIN_PUBLISHED_RESULTS_V1' and results['date'] == day and
          type(results['races']) is list and len(results['races']) <= public_shortlists.MAX_RACES,
          'RESULT_SNAPSHOT_SCHEMA')
    checked_at = clock(results['checked_at'])
    _need(checked_day(day) <= checked_at.astimezone(RACE_TIMEZONE).date() and checked_at <= as_of,
          'RESULT_SNAPSHOT_CLOCK')
    indexed = {}
    for row in results['races']:
        _need(type(row) is dict and _race_id(row.get('race_id'), day), 'RESULT_RACE_ID')
        rid = row['race_id']
        _need(rid not in indexed, 'DUPLICATE_RESULT_RACE')
        indexed[rid] = row
    return indexed, checked_at


def _index_roster(roster, day, checked_at):
    if type(roster) is not dict or roster.get('date') != day or checked_at is None:
        return {}
    try:
        validate_roster(roster, consensus)
        if clock(roster['generated_at']) > checked_at:
            return {}
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return {}
    return {row['race_id']: row for row in roster['races']}


def _result(row, selection, checked_at, roster_row, *, allow_distinct_cutoffs):
    if row is None:
        return 'missing', None
    state = row.get('state')
    if state in ('held', 'pending'):
        if 'comparison' in row or type(row.get('reason')) is not str or not row['reason']:
            return 'malformed', None
        return state, None
    if state != 'matched':
        return 'malformed', None
    if (roster_row is None or
            {rider['number'] for rider in roster_row['observed_riders']} != set(selection['starter_cars'])):
        return 'roster_unverified', None
    try:
        official_cutoff = clock(selection['cutoff_at'])
        displayed_cutoff = clock(roster_row['published_cutoff_at'])
        if official_cutoff != displayed_cutoff:
            if not allow_distinct_cutoffs:
                return 'roster_unverified', None
            check_race_day(roster_row['date'], roster_row['published_cutoff_at'])
        cutoff = max(official_cutoff, displayed_cutoff)
        comparison = row['comparison']
        _need(cutoff < clock(comparison['observed_at']) and
              all(cutoff < clock(source['checked_at']) for source in comparison['sources']), 'SOURCE_NOT_POST_CUTOFF')
        order = confirmed_order(row, cutoff.isoformat(), set(selection['starter_cars']), checked_at)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return 'malformed', None
    return 'matched', order


def score(forecasts, selections, *, day, results, now, roster=None, allow_distinct_cutoffs=False):
    """Score authenticated forecast inputs on the common distinct-provider result subset.

    The caller authenticates the encrypted forecast and pins both public
    documents to the same state commit. This compares the frozen starters and
    cutoff with the published result roster before admitting a corroborated order.
    Day review may score distinct published cutoffs after both clocks have passed.
    """
    as_of = clock(now.isoformat() if isinstance(now, datetime) else now)
    _need(checked_day(day) <= as_of.astimezone(RACE_TIMEZONE).date(), 'FUTURE_DAY')
    checked = _check_frozen(forecasts, selections, day, as_of)
    outcomes, checked_at = _index_results(results, day, as_of)
    roster_rows = _index_roster(roster, day, checked_at)
    states = Counter(dict.fromkeys(_RESULT_STATES, 0))
    shortfalls = {'trifecta': Counter(), 'exacta': Counter()}
    rows = []
    adaptive_hits = adaptive_scored_points = distinct_cutoffs_scored = 0
    for rid, prepared in checked.items():
        selection = selections[rid]
        roster_row = roster_rows.get(rid)
        state, order = _result(outcomes.get(rid), selection, checked_at, roster_row,
                               allow_distinct_cutoffs=allow_distinct_cutoffs)
        states[state] += 1
        rows.append(dict(race_id=rid, result_status=state, top3=order, input_sha256=prepared['input_sha256']))
        if state != 'matched':
            continue
        distinct_cutoffs_scored += clock(roster_row['published_cutoff_at']) != clock(selection['cutoff_at'])
        adaptive_hits += int(order in selection['tickets'])
        adaptive_scored_points += len(selection['tickets'])
        for market, sizes in (('trifecta', TRIFECTA_K), ('exacta', EXACTA_K)):
            for size in sizes:
                if len(prepared[market + 's']) < size:
                    shortfalls[market][str(size)] += 1
    metrics = summarize_predictions(list(checked.values()), rows)
    common = metrics['predicted_evaluable']
    _need(common == states['matched'], 'COMMON_DENOMINATOR')
    rate = adaptive_hits / common if common else None
    return dict(schema=SCHEMA, scope=SCOPE, day_jst=day,
        state='LINE_HOLD_PUBLIC_RESULTS_SCORED' if common else 'HOLD_NO_CORROBORATED_COMMON_RACE',
        model_id=public_shortlists.MODEL, model_sha256=public_shortlists.MODEL_SHA,
        selection_policy=public_shortlists.POLICY, forecast_races=len(checked), common_scorable=common,
        results_checked_at=checked_at.isoformat() if checked_at is not None else None, result_states=dict(states),
        cutoff_evidence=dict(same_cutoff_scored=common - distinct_cutoffs_scored,
                             distinct_cutoffs_scored=distinct_cutoffs_scored),
        trifecta=metrics['trifecta'], exacta=metrics['exacta'],
        fixed_prefix_policy='UP_TO_K_AVAILABLE_OUTCOMES',
        fixed_prefix_shortfalls={market: dict(counts) for market, counts in shortfalls.items()},
        adaptive_point_counts=dict(Counter(str(len(selection['tickets'])) for selection in selections.values())),
        adaptive_trifecta=dict(hits=adaptive_hits, predicted_rate=rate, all_target_rate=rate,
                                scored_points=adaptive_scored_points),
        official_result_authenticated=False, formal_three_way_races=0, production_promoted=False)
