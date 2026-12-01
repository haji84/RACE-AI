"""Load the pinned recovered-line model and project its public shortlists."""

from base64 import b64decode, b64encode
from datetime import timedelta
from hashlib import sha256
import json
from math import fsum
import re
import stat

from race_ai import keirin_offer_points as offers
from race_ai.keirin_official_run_history import MAX_CIPHER_BYTES, decrypt_evidence
from . import public_shortlists as shortlist
from .policy import checked_cars, checked_day, clock, validate_forecast


MODEL = 'gorione'
MODEL_SHA = '3b44ca6740b3f4656a2a6052569927150abe6c1f19311ae4c180a8e42712639d'
MODEL_FILE_SHA = '01dfb820e906f675e43d9e023e66cc0b29d2143120b27e2e4d7afb058bc0677c'
FIT_COMMIT = '178f88bab433ce728c9116271f6aba6e5aea982f'
MODEL_DAY = '2026-11-30'
MODEL_SCHEMA = 'RACE_AI_KEIRIN_GORIONE_FIT_V1'
FIRST_DAY = '2026-12-01'
SCHEMA = 'RACE_AI_KEIRIN_PUBLIC_GORIONE_V1'
POLICY = 'gorione-public-ranked-mass-v1'
ODDS_POLICY = 'gorione-public-odds-capped-v2'
MARGIN = timedelta(minutes=15)
ARM_PINS = {'frozen_dt_r1': shortlist.MODEL_SHA, MODEL: MODEL_SHA}


def need(condition, code):
    if not condition:
        raise ValueError('GORIONE_' + code)


def load_model_bytes(raw):
    """Decode the exact fit artifact without changing its internal identity."""
    from .model import RankModel

    need(type(raw) is bytes and sha256(raw).hexdigest() == MODEL_FILE_SHA, 'MODEL_FILE_PIN')
    document = json.loads(raw)
    model = RankModel.from_dict(document)
    meta = model.fit_meta
    need(model.to_dict()['model_sha256'] == document['model_sha256'] == MODEL_SHA and
         len(model.feature_names) == 462 and meta['parameter_information_end_day'] == '2026-09-30' and
         meta['optimizer_converged'] is True, 'MODEL_IDENTITY')
    return model


def weight_packet(raw):
    """Prepare exact model bytes for the existing owner encryption codec."""
    load_model_bytes(raw)
    return dict(schema=MODEL_SCHEMA, day_jst=MODEL_DAY, model_b64=b64encode(raw).decode('ascii'),
                safe_report=dict(day_jst=MODEL_DAY, fit_commit=FIT_COMMIT, model_id=MODEL,
                                 model_sha256=MODEL_SHA, model_file_sha256=MODEL_FILE_SHA))


def load_encrypted_model(path, owner_private):
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_CIPHER_BYTES, 'WEIGHT_FILE')
    packet = decrypt_evidence(path.read_bytes(), owner_private)
    raw = b64decode(packet['model_b64'], validate=True)
    expected = dict(day_jst=MODEL_DAY, fit_commit=FIT_COMMIT, model_id=MODEL,
                    model_sha256=MODEL_SHA, model_file_sha256=MODEL_FILE_SHA)
    need(packet == dict(schema=MODEL_SCHEMA, day_jst=MODEL_DAY, model_b64=packet['model_b64'],
                        safe_report=expected), 'WEIGHT_PROVENANCE')
    return load_model_bytes(raw)


def predict(model, row, comparator, *, prediction_at):
    """Infer from the exact authenticated and previously frozen DT-R1 card."""
    from .pipeline import forecast_row

    need(row['day'] >= FIRST_DAY and row['cohort'] == 'prospective' and
         not any(row.get(key) for key in ('finish', 'top3', 'result_rows')) and
         all(row[key] == comparator[key] for key in (
             'race_id', 'day', 'input_sha256', 'source_attestation_sha256', 'feature_input_sha256')) and
         clock(row['context_as_of']) == clock(comparator['prediction_at']), 'REPLAY_FEATURE_BINDING')
    return validate_forecast(dict(forecast_row(model, row, prediction_at=prediction_at),
                                  inputs_as_of=row['context_as_of']))


def checked_arms(baseline, forecasts):
    from . import back_auxiliary_prospective as comparison

    arms = comparison.validate_arms(
        {'frozen_dt_r1': baseline, MODEL: forecasts}, pins=ARM_PINS, separate_input_clock=True)
    need(all(f['day'] >= FIRST_DAY and f['feature_input_sha256'] == arms['frozen_dt_r1'][rid]['feature_input_sha256']
             for rid, f in arms[MODEL].items()), 'COMMON_FEATURES')
    return arms


def select(forecast, frozen_at):
    f = validate_forecast(forecast)
    need(f['model_sha256'] == MODEL_SHA and f['model_id'] == shortlist.MODEL and
         f['cohort'] == 'prospective' and f['day'] >= FIRST_DAY and
         clock(f['inputs_as_of']) <= clock(f['prediction_at']) <= clock(frozen_at) <=
         clock(f['cutoff_at']) - MARGIN, 'SHORTLIST_CLOCK_OR_MODEL')
    ranked = f['trifectas']
    cap = min(shortlist.MAX_POINTS, len(ranked))
    count = next((n for n in range(1, cap + 1)
                  if fsum(item['probability'] for item in ranked[:n]) >= shortlist.COVERAGE_TARGET), None)
    return dict(race_id=f['race_id'], cutoff_at=f['cutoff_at'], source_at=f['inputs_as_of'],
                selected_at=frozen_at, starter_cars=f['starters'], tickets=[x['cars'] for x in ranked[:count or cap]],
                exacta_top2=[x['cars'] for x in f['exactas'][:2]],
                reason='COVERAGE_REACHED' if count is not None else 'MAX_POINTS')


def select_pair(forecast, baseline, frozen_at, baseline_frozen_at):
    row = select(forecast, frozen_at)
    control = shortlist.select(baseline, cutoff_at=row['cutoff_at'], source_at=row['source_at'],
                               selected_at=baseline_frozen_at)
    need(control['race_id'] == row['race_id'] and control['starter_cars'] == row['starter_cars'] and
         clock(control['selected_at']) <= clock(row['selected_at']), 'PUBLIC_PAIR_BINDING')
    row['dt_r1'] = dict(model_sha256=shortlist.MODEL_SHA, selected_at=control['selected_at'],
                       tickets=control['tickets'], exacta_top2=[t['cars'] for t in baseline['exactas'][:2]],
                       reason=control['reason'])
    return row


def _market_choices(forecast, prices, *, legacy):
    ranked = forecast['trifectas']
    orders = [item['cars'] for item in ranked]
    anchor = offers.anchor_quote(orders, prices)
    cap = min(offers.maximum(anchor, legacy=legacy), len(ranked))
    count = next((n for n in range(1, cap + 1)
                  if fsum(item['probability'] for item in ranked[:n]) >= shortlist.COVERAGE_TARGET), None)
    wide = 0
    if not legacy and fsum(item['probability'] for item in ranked[:offers.STANDARD_CAP]) < shortlist.COVERAGE_TARGET:
        wide = offers.upset_cap(orders, {tuple(item['cars']): item['probability'] for item in ranked[:offers.UPSET_CAP]})
    tickets = orders[:wide or count or cap]
    odds = offers.selected_prices(prices, tickets)
    exactas = forecast['exactas']
    exacta_count = 1 if exactas[0]['probability'] >= shortlist.COVERAGE_TARGET else 2
    reason = 'COVERAGE_REACHED' if count is not None else 'ODDS_CAP' if anchor is not None else 'MAX_POINTS'
    return dict(tickets=tickets, exacta_top2=[item['cars'] for item in exactas[:exacta_count]], odds=odds,
                reason=offers.UPSET_REASON if wide else reason)


def market_pair(forecast, baseline, frozen_at, book, *, legacy=False):
    """Apply the same cutoff-time book and point rules to both trained arms."""
    row = select_pair(forecast, baseline, frozen_at, frozen_at)
    prices = offers.fresh_prices(book, row['race_id'], clock(frozen_at), row['starter_cars'])
    row.update(_market_choices(validate_forecast(forecast), prices, legacy=legacy))
    row['dt_r1'].update(_market_choices(validate_forecast(baseline), prices, legacy=legacy))
    return row


def _exactas(tickets, roster, *, revised):
    need(type(tickets) is list and len(tickets) in ((1, 2) if revised else (2,)), 'PUBLIC_EXACTAS')
    pairs = {checked_cars(ticket, 2) for ticket in tickets}
    need(len(pairs) == len(tickets) and all(set(pair) <= set(roster) for pair in pairs), 'PUBLIC_EXACTAS')


def checked(packet):
    need(type(packet) is dict and set(packet) == shortlist.DAY_FIELDS and
         packet['schema'] == SCHEMA and packet['model_id'] == MODEL and packet['model_sha256'] == MODEL_SHA and
         packet['policy'] in (POLICY, ODDS_POLICY) and type(packet['input_commit']) is str and
         re.fullmatch(r'[0-9a-f]{40}', packet['input_commit']), 'PUBLIC_PACKET')
    day = checked_day(packet['day']).isoformat()
    published = shortlist._public_clock(packet['published_at'])
    rows = packet['races']
    revised = packet['policy'] == ODDS_POLICY
    extra = {'odds'} if revised else set()
    need(day >= FIRST_DAY and type(rows) is list and 0 < len(rows) <= shortlist.MAX_RACES, 'PUBLIC_DAY_OR_COUNT')
    for row in rows:
        need(type(row) is dict and set(row) == shortlist.RACE_FIELDS | {'exacta_top2', 'dt_r1'} | extra, 'PUBLIC_ROW')
        selection = {key: row[key] for key in shortlist.RACE_FIELDS}
        shortlist._row(selection, day, published, market_policy=revised)
        need((revised or row['reason'] not in ('ODDS_CAP', offers.UPSET_REASON)) and
             clock(row['selected_at']) <= clock(row['cutoff_at']) - MARGIN, 'PUBLIC_SELECTION')
        _exactas(row['exacta_top2'], row['starter_cars'], revised=revised)
        control = row['dt_r1']
        need(type(control) is dict and set(control) == {'model_sha256', 'selected_at', 'tickets', 'exacta_top2', 'reason'} | extra and
             control['model_sha256'] == shortlist.MODEL_SHA and
             clock(control['selected_at']) <= clock(row['selected_at']), 'PUBLIC_PAIR_BINDING')
        shortlist._row(dict(selection, **{key: control[key] for key in ('selected_at', 'tickets', 'reason')}),
                       day, published, market_policy=revised)
        _exactas(control['exacta_top2'], row['starter_cars'], revised=revised)
        if revised:
            for arm in (row, control):
                upset = arm['reason'] == offers.UPSET_REASON
                offers.validate_prices(arm['odds'], arm['tickets'], clock(arm['selected_at']), upset=upset, legacy=not upset)
        else:
            need(control['reason'] != offers.UPSET_REASON, 'PUBLIC_PAIR_BINDING')
    need(len({row['race_id'] for row in rows}) == len(rows), 'PUBLIC_DUPLICATES')
    return packet


def project_day(day, input_commit, published_at, rows, *, policy=POLICY):
    return checked(dict(schema=SCHEMA, day=day, model_id=MODEL, model_sha256=MODEL_SHA,
                        policy=policy, input_commit=input_commit, published_at=published_at,
                        races=sorted(rows, key=lambda row: row['race_id'])))
