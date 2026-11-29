"""Project two authenticated result-blind originals to the existing public day schema."""
from copy import deepcopy
from datetime import timedelta
import re

from scripts import keirin_dt_r1_blind_day as blind

from . import line_hold_public_score, public_shortlists
from .policy import checked_day, checked_sha, clock, digest, validate_forecast

_MARGIN = timedelta(minutes=15)


def _need(ok, code):
    if not ok:
        raise ValueError('DT_R1_BLIND_PUBLIC_DAY_' + code)


def _registry(packet, day):
    picks = packet.get('races')
    _need(type(picks) in (list, tuple) and 0 < len(picks) <= public_shortlists.MAX_RACES, 'REGISTRY')
    indexed = {}
    for pick in picks:
        _need(type(pick) is dict, 'REGISTRY_ROW')
        rid, status = pick.get('race_id'), pick.get('forecast_status')
        _need(type(rid) is str and re.fullmatch(day.replace('-', '') + r'[0-9]{2}(?:0[1-9]|1[0-2])', rid) and
              rid not in indexed and type(status) is str and re.fullmatch(r'[A-Z0-9_]{1,100}', status),
              'REGISTRY_ROW')
        _need(status == 'READY' or set(pick) == {'race_id', 'forecast_status'}, 'REGISTRY_HOLD')
        indexed[rid] = pick
    return indexed


def _normal_selection(day, rid, pick, raw, frozen_at):
    forecast = validate_forecast(raw)
    _need(forecast['day'] == day and forecast['race_id'] == rid and forecast['status'] == 'READY' and
          forecast['cohort'] == 'prospective' and
          clock(forecast['prediction_at']) <= clock(forecast['cutoff_at']) - _MARGIN and
          digest(raw.get('starters', forecast['starters'])) == digest(forecast['starters']), 'NORMAL_FORECAST')
    row = public_shortlists.select(forecast, cutoff_at=forecast['cutoff_at'],
        source_at=forecast['prediction_at'], selected_at=frozen_at)
    expected = dict(race_id=rid, forecast_status='READY', cutoff_at=forecast['cutoff_at'],
        inputs_as_of=forecast['prediction_at'], adaptive_trifecta_points=len(row['tickets']),
        trifecta_top12=[ticket['cars'] for ticket in forecast['trifectas'][:12]],
        exacta_top2=[ticket['cars'] for ticket in forecast['exactas'][:2]])
    _need(digest(expected) == digest(pick), 'NORMAL_SELECTION_CHANGED')
    return row


def _supplement_selection(forecasts, selections, sources, day, *, frozen_at, published_at):
    line_hold_public_score.score(forecasts, selections, day=day, results=None, now=published_at)
    for rid, selection in selections.items():
        source = sources[rid]
        _need(type(source) is dict and source.get('line_status') in ('MISSING', 'CONTESTED') and
              checked_sha(source.get('receipt_sha256')) == forecasts[rid].get('source_attestation_sha256'),
              'SUPPLEMENT_SOURCE')
        checked_sha(source.get('source_sha256'))
        projected_at = clock(source.get('inputs_as_of'))
        _need(clock(selection['source_at']) <= clock(source.get('readback_at')) <= projected_at <=
              clock(source.get('calculated_at')) <= clock(selection['selected_at']) <= clock(frozen_at) and
              projected_at <= clock(selection['cutoff_at']) - _MARGIN, 'SUPPLEMENT_SOURCE_CLOCK')
    return deepcopy(list(selections.values()))


def project(day, normal_packet, normal_forecasts, supplement_doc, *, input_commit, published_at):
    """Publish the complete registry after both encrypted inputs have been authenticated."""
    checked_day(day)
    model = public_shortlists.MODEL
    model_sha = public_shortlists.MODEL_SHA
    policy = public_shortlists.POLICY
    _need(type(normal_packet) is dict and type(supplement_doc) is dict and
          normal_packet.get('schema') == blind.SCHEMA and normal_packet.get('scope') == blind.SCOPE and
          supplement_doc.get('schema') == blind.LINE_HOLD_SCHEMA and supplement_doc.get('scope') == blind.LINE_HOLD_SCOPE and
          normal_packet.get('day_jst') == supplement_doc.get('day_jst') == day and
          normal_packet.get('model_sha256') == supplement_doc.get('model_sha256') == model_sha and
          normal_packet.get('model_id') == supplement_doc.get('model_id', model) == model and
          normal_packet.get('selection_policy') == supplement_doc.get('selection_policy', policy) == policy,
          'PACKET_IDENTITY')
    normal_frozen = normal_packet.get('forecasts_frozen_at')
    extra_frozen = supplement_doc.get('forecasts_frozen_at')
    _need(max(clock(normal_frozen), clock(extra_frozen)) <= clock(published_at), 'FREEZE_AFTER_PUBLICATION')
    registry = _registry(normal_packet, day)
    ready = {rid for rid, pick in registry.items() if pick['forecast_status'] == 'READY'}
    complement = registry.keys() - ready
    forecasts, selections, sources = (supplement_doc.get(key) for key in ('forecasts', 'selections', 'source_evidence'))
    _need(type(normal_forecasts) is dict and normal_forecasts.keys() == ready and
          all(type(arm) is dict and arm.keys() == complement for arm in (forecasts, selections, sources)),
          'INCOMPLETE_OR_OVERLAPPING_DAY')
    normal_rows = [_normal_selection(day, rid, registry[rid], raw, normal_frozen)
                   for rid, raw in normal_forecasts.items()]
    extra_rows = _supplement_selection(forecasts, selections, sources, day,
        frozen_at=extra_frozen, published_at=published_at)
    return public_shortlists.project_day(day, model_sha256=model_sha, input_commit=input_commit,
        published_at=published_at, races=normal_rows + extra_rows)
