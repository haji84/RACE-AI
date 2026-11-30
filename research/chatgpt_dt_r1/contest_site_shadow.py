"""Generate a private, unsealed DT-R1 contest pair from one saved entry card."""
from collections import defaultdict
from datetime import timedelta
from hashlib import sha256
from math import fsum

from race_ai.keirin_result_unread_racecard import _contest_slots, _snapshot_and_layout

from . import public_shortlists
from .policy import RACE_TIMEZONE, check_race_day, checked_sha, clock, digest, require, validate_forecast
from .public_card_replay import _project, card_from_kdreams


SCHEMA = 'DT_R1_SITE_CONTEST_SHADOW_PAIR_V1'
SCOPE = 'site_contest_shadow_unsealed_research'
T15_MARGIN = timedelta(minutes=15)
_COMPARISON_FIELDS = {'projection', 'projection_sha256', 'direct_forecast_sha256',
                      'hypotheses', 'mixture', 'mixture_forecast_sha256'}
_HYPOTHESIS_FIELDS = {'occupant_car', 'solo_car', 'line_groups', 'weight', 'forecast_sha256',
                      'input_sha256', 'feature_input_sha256'}
_VARIABLE_FORECAST_FIELDS = {'scope', 'input_sha256', 'feature_input_sha256', 'trifectas', 'exactas'}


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


def _projection_from_raw(card, raw):
    require(sha256(raw).hexdigest() == card['source_sha256'], 'DT_R1_SITE_CONTEST_SOURCE_SHA')
    snapshot, layout = _snapshot_and_layout(race_id=card['race_id'], kdreams_raw=raw, kdreams_url=card['source_url'],
                                           netkeirin_raw=None, netkeirin_url=None)
    require(snapshot['competition'] != 'GIRLS' and card.get('line_status') == 'CONTESTED',
            'DT_R1_SITE_CONTEST_EXPLICIT_LINE_REQUIRED')
    cars = {rider['car'] for rider in card['riders']}
    groups, slots = _contest_slots(layout, cars)
    require(len(slots) == 1, 'DT_R1_SITE_CONTEST_EXACTLY_ONE_SLOT')
    slot, = slots
    require(any(len(group) >= 2 and group[1] == slot for group in groups),
            'DT_R1_SITE_CONTEST_FOLLOWER_SLOT_REQUIRED')
    return dict(source_sha256=card['source_sha256'], competition=snapshot['competition'], slot=list(slot),
                groups=[[list(position) if position == slot else position for position in group]
                        for group in groups])


def _scenarios(card, projection):
    require(type(projection) is dict and set(projection) == {'source_sha256', 'competition', 'slot', 'groups'} and
            projection['source_sha256'] == card['source_sha256'] and
            projection['competition'] in ('A1_A2', 'CHALLENGE', 'S') and card.get('line_status') == 'CONTESTED',
            'DT_R1_SITE_CONTEST_PROJECTION')
    slot, groups = projection['slot'], projection['groups']
    require(type(slot) is list and len(slot) == 2 and all(type(car) is int for car in slot) and
            type(groups) is list and bool(groups) and all(type(group) is list and group for group in groups),
            'DT_R1_SITE_CONTEST_PROJECTION_GROUPS')
    flat, disputed_slots = [], 0
    for group in groups:
        for position, item in enumerate(group):
            if type(item) is list:
                require(item == slot and all(type(car) is int for car in item) and position == 1,
                        'DT_R1_SITE_CONTEST_FOLLOWER_SLOT_REQUIRED')
                flat.extend(item)
                disputed_slots += 1
            else:
                require(type(item) is int, 'DT_R1_SITE_CONTEST_PROJECTION_CAR')
                flat.append(item)
    cars = {rider['car'] for rider in card['riders']}
    require(disputed_slots == 1 and len(flat) == len(cars) and set(flat) == cars,
            'DT_R1_SITE_CONTEST_PROJECTION_ROSTER')
    return [(occupant, solo, [[occupant if position == slot else position for position in group]
                              for group in groups] + [[solo]]) for occupant, solo in (slot, slot[::-1])]


def _conditional(card, groups):
    return {**{name: value for name, value in card.items() if name != 'line_status'}, 'line_groups': groups}


def _selection(forecast, card, calculated_at):
    return public_shortlists.select(forecast, cutoff_at=card['published_cutoff_at'],
                                    source_at=card['observed_at'], selected_at=calculated_at)


def _build_comparison(replay, original, projection):
    card, calculated = original['starter_input']['card'], original['evidence']['calculated_at']
    hypotheses, laws = [], []
    for occupant, solo, groups in _scenarios(card, projection):
        forecast = replay.predict(_conditional(card, groups), calculated_at=calculated)['forecast']
        laws.append(forecast)
        hypotheses.append(dict(occupant_car=occupant, solo_car=solo, line_groups=groups, weight=.5,
                               forecast_sha256=digest(forecast), input_sha256=forecast['input_sha256'],
                               feature_input_sha256=forecast['feature_input_sha256']))
    direct = original['forecast']
    mixture = _uniform_forecast(direct, *laws)
    return dict(projection=projection, projection_sha256=digest(projection),
                direct_forecast_sha256=digest(direct), hypotheses=hypotheses,
                mixture=dict(forecast=mixture, selection=_selection(mixture, card, calculated)),
                mixture_forecast_sha256=digest(mixture))


def contest_comparison_from_card(replay, original, *, raw):
    """Build the optional comparison before freezing the first Site original."""
    card = original['starter_input']['card']
    comparison = _build_comparison(replay, original, _projection_from_raw(card, raw))
    return checked_contest_comparison(dict(original, contest_comparison=comparison))


def checked_contest_comparison(original):
    """Check the complete saved comparison without repeating frozen model inference."""
    saved = original['contest_comparison']
    require(type(saved) is dict and set(saved) == _COMPARISON_FIELDS, 'DT_R1_SITE_CONTEST_COMPARISON')
    card, calculated = original['starter_input']['card'], original['evidence']['calculated_at']
    direct = original['forecast']
    require(original['evidence']['line_status'] == 'CONTESTED' and not original['evidence']['lines_known'],
            'DT_R1_SITE_CONTEST_DIRECT_EVIDENCE')
    require(saved['projection_sha256'] == digest(saved['projection']) and
            saved['direct_forecast_sha256'] == digest(direct), 'DT_R1_SITE_CONTEST_PROJECTION_BINDING')
    layouts = _scenarios(card, saved['projection'])
    hypotheses = saved['hypotheses']
    require(type(hypotheses) is list and len(hypotheses) == 2, 'DT_R1_SITE_CONTEST_HYPOTHESES')
    for hypothesis, (occupant, solo, groups) in zip(hypotheses, layouts, strict=True):
        require(type(hypothesis) is dict and set(hypothesis) == _HYPOTHESIS_FIELDS and
                type(hypothesis['occupant_car']) is int and hypothesis['occupant_car'] == occupant and
                type(hypothesis['solo_car']) is int and hypothesis['solo_car'] == solo and
                digest(hypothesis['line_groups']) == digest(groups) and hypothesis['weight'] == .5,
                'DT_R1_SITE_CONTEST_HYPOTHESIS')
        for field in ('forecast_sha256', 'input_sha256', 'feature_input_sha256'):
            checked_sha(hypothesis[field])
        projected = _project(_conditional(card, groups), calculated)
        require(projected['lines_known'] is True and projected['input_sha256'] == hypothesis['input_sha256'],
                'DT_R1_SITE_CONTEST_HYPOTHESIS_INPUT')

    mixture = saved['mixture']
    require(type(mixture) is dict and set(mixture) == {'forecast', 'selection'}, 'DT_R1_SITE_CONTEST_MIXTURE')
    forecast = mixture['forecast']
    require(type(forecast) is dict and set(forecast) == set(direct) and forecast['scope'] == SCOPE and
            all(forecast[key] == direct[key] for key in direct.keys() - _VARIABLE_FORECAST_FIELDS),
            'DT_R1_SITE_CONTEST_MIXTURE_IDENTITY')
    for field in ('input_sha256', 'feature_input_sha256'):
        require(forecast[field] == digest([SCOPE, *(h[field] for h in hypotheses)]),
                'DT_R1_SITE_CONTEST_MIXTURE_INPUT')
    require(forecast == validate_forecast(forecast) and saved['mixture_forecast_sha256'] == digest(forecast) and
            mixture['selection'] == _selection(forecast, card, calculated), 'DT_R1_SITE_CONTEST_MIXTURE_BINDING')
    return saved


def replay_contest_comparison(replay, original):
    """Recompute both arms from a validated first original before opening any labels."""
    saved = checked_contest_comparison(original)
    calculated = original['evidence']['calculated_at']
    direct = replay.predict(original['starter_input']['card'], calculated_at=calculated)
    require(all(original[key] == direct[key] for key in ('forecast', 'selection', 'evidence')),
            'DT_R1_SITE_CONTEST_DIRECT_REPLAY')
    require(_build_comparison(replay, original, saved['projection']) == saved, 'DT_R1_SITE_CONTEST_MIXTURE_REPLAY')
    return {'direct': original['forecast'], 'contest_uniform': saved['mixture']['forecast']}


def predict_contest_pair(replay, *, race_id, raw, receipt, prediction_at, cutoff_hint=None):
    """Run the frozen Site model on the original and two conditional inputs."""
    card = card_from_kdreams(race_id, raw, receipt, cutoff_hint=cutoff_hint)
    cutoff_at, observed_at = card['published_cutoff_at'], card['observed_at']
    day = f'{race_id[:4]}-{race_id[4:6]}-{race_id[6:8]}'
    check_race_day(day, cutoff_at)
    observed, predicted, cutoff = (clock(value) for value in (observed_at, prediction_at, cutoff_at))
    require(observed.astimezone(RACE_TIMEZONE).date() == predicted.astimezone(RACE_TIMEZONE).date() ==
            cutoff.astimezone(RACE_TIMEZONE).date() and observed <= predicted <= cutoff - T15_MARGIN,
            'DT_R1_SITE_CONTEST_T15_CLOCK')
    projection = _projection_from_raw(card, raw)
    direct = replay.predict(card, calculated_at=prediction_at)
    comparison = _build_comparison(replay, dict(direct, starter_input={'card': card}), projection)
    return dict(schema=SCHEMA, scope=SCOPE, race_id=race_id, day_jst=day, prediction_at=prediction_at,
                source=dict(bytes_sha256=card['source_sha256'], receipt_sha256=digest(receipt),
                            observed_at=observed_at, cutoff_at=cutoff_at),
                direct=direct, **comparison, independent_pre_cutoff_seal_verified=False, production_promoted=False)
