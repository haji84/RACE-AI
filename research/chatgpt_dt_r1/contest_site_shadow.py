"""Generate a private, unsealed DT-R1 contest pair from one saved entry card."""
from collections import defaultdict
from math import fsum

from race_ai.keirin_result_unread_racecard import _contest_slots, _snapshot_and_layout

from . import public_shortlists
from .policy import RACE_TIMEZONE, check_race_day, clock, digest, require, validate_forecast
from .prospective_contest import MARGIN
from .public_card_replay import card_from_kdreams


SCHEMA = 'DT_R1_SITE_CONTEST_SHADOW_PAIR_V1'
SCOPE = 'site_contest_shadow_unsealed_research'


def _uniform_forecast(direct, first, second):
    require(all(direct[key] == first[key] == second[key] for key in
                ('race_id', 'day', 'model_id', 'model_sha256', 'cohort', 'starters')),
            'DT_R1_SITE_CONTEST_ARM_IDENTITY')
    laws = [{tuple(row['cars']): row['probability'] for row in arm['trifectas']}
            for arm in (direct, first, second)]
    require(laws[0].keys() == laws[1].keys() == laws[2].keys(), 'DT_R1_SITE_CONTEST_TICKET_SUPPORT')
    triples, prefixes = [], defaultdict(list)
    for cars in laws[0]:
        probability = fsum((laws[1][cars], laws[2][cars])) / 2
        triples.append(dict(cars=list(cars), probability=probability))
        prefixes[cars[:2]].append(probability)
    exactas = [dict(cars=list(cars), probability=fsum(values)) for cars, values in prefixes.items()]
    return validate_forecast(dict(direct, scope=SCOPE, trifectas=triples, exactas=exactas,
        input_sha256=digest([SCOPE, first['input_sha256'], second['input_sha256']]),
        feature_input_sha256=digest([SCOPE, first['feature_input_sha256'], second['feature_input_sha256']])))


def predict_contest_pair(replay, *, race_id, raw, receipt, prediction_at, cutoff_hint=None):
    """Run the frozen Site model on the original entry and two conditional inputs.

    The caller supplies the saved receipt from its trusted source context and a
    loaded PublicCardReplay. This function binds the bytes and checks the
    supplied clocks. Independent cutoff-safe sealing and readback belong to
    the existing archive workflow. The returned pair stays private.
    """
    card = card_from_kdreams(race_id, raw, receipt, cutoff_hint=cutoff_hint)
    cutoff_at, observed_at = card['published_cutoff_at'], card['observed_at']
    day = f'{race_id[:4]}-{race_id[4:6]}-{race_id[6:8]}'
    check_race_day(day, cutoff_at)
    observed, predicted, cutoff = (clock(value) for value in (observed_at, prediction_at, cutoff_at))
    require(observed.astimezone(RACE_TIMEZONE).date() == predicted.astimezone(RACE_TIMEZONE).date() ==
            cutoff.astimezone(RACE_TIMEZONE).date() and observed <= predicted <= cutoff - MARGIN,
            'DT_R1_SITE_CONTEST_T15_CLOCK')
    snapshot, layout = _snapshot_and_layout(race_id=race_id, kdreams_raw=raw, kdreams_url=receipt['url'],
                                           netkeirin_raw=None, netkeirin_url=None)
    require(snapshot['competition'] != 'GIRLS' and card.get('line_status') == 'CONTESTED',
            'DT_R1_SITE_CONTEST_EXPLICIT_LINE_REQUIRED')
    cars = {rider['car'] for rider in card['riders']}
    groups, slots = _contest_slots(layout, cars)
    require(len(slots) == 1, 'DT_R1_SITE_CONTEST_EXACTLY_ONE_SLOT')
    slot, = slots
    require(any(len(group) >= 2 and group[1] == slot for group in groups),
            'DT_R1_SITE_CONTEST_FOLLOWER_SLOT_REQUIRED')

    direct = replay.predict(card, calculated_at=prediction_at)
    conditional = {name: value for name, value in card.items() if name != 'line_status'}
    hypotheses, laws = [], []
    for occupant, solo in (slot, slot[::-1]):
        assigned = [[occupant if position == slot else position for position in group] for group in groups]
        assigned.append([solo])
        forecast = replay.predict(dict(conditional, line_groups=assigned), calculated_at=prediction_at)['forecast']
        laws.append(forecast)
        hypotheses.append(dict(occupant_car=occupant, solo_car=solo, line_groups=assigned, weight=.5,
                               forecast_sha256=digest(forecast), input_sha256=forecast['input_sha256']))
    mixture = _uniform_forecast(direct['forecast'], *laws)
    selection = public_shortlists.select(mixture, cutoff_at=cutoff_at, source_at=observed_at,
                                         selected_at=prediction_at)
    return dict(schema=SCHEMA, scope=SCOPE, race_id=race_id, day_jst=day, prediction_at=prediction_at,
                source=dict(bytes_sha256=card['source_sha256'], receipt_sha256=digest(receipt),
                            observed_at=observed_at, cutoff_at=cutoff_at),
                direct=direct, mixture=dict(forecast=mixture, selection=selection), hypotheses=hypotheses,
                direct_forecast_sha256=digest(direct['forecast']), mixture_forecast_sha256=digest(mixture),
                independent_pre_cutoff_seal_verified=False, production_promoted=False)
