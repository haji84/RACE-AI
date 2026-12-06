"""Fixed research hypotheses for verified previous-venue separation."""

import re

from research.chatgpt_dt_r1.policy import clock, digest

from .official import T15
from .venue_separation import JST, VENUE_POINTS, _latest_previous_venues, _separation_band


SCHEMA = 'RACE_AI_GORICAL_VENUE_TRANSITION_DISTRIBUTION_V1'
MODES = ('elapsed', 'distance_elapsed')
_MAX_AGE_DAYS = 7
_PRIOR_DAY_FORM_SHIFT = -0.08
_HALF_LIFE_DAYS = 2
_DISTANCE_MULTIPLIERS = {
    'under_150_km': 0.5,
    '150_to_under_400_km': 1.0,
    '400_km_or_more': 1.5,
}
RULE_SHA256 = digest(dict(
    rule='LATEST_OFFICIAL_VENUE_TRANSITION_FORM_V1',
    maximum_age_days=_MAX_AGE_DAYS,
    prior_day_form_shift=_PRIOR_DAY_FORM_SHIFT,
    half_life_days=_HALF_LIFE_DAYS,
    distance_multipliers=_DISTANCE_MULTIPLIERS,
    venue_points_sha256=digest(VENUE_POINTS),
))
_OFFICIAL_RIDER = re.compile(r'official:(?!000000)[0-9]{6}')
_OFFICIAL_RACE = re.compile(r'20[0-9]{10}')


def _admitted_observations(history, as_of):
    for available, race_id, race_at, entrants, _, _, context, _, activity_day in history:
        day = activity_day or (race_at.astimezone(JST).date() if race_at else None)
        if (day is None or available >= as_of or _OFFICIAL_RACE.fullmatch(race_id) is None
                or day.strftime('%Y%m%d') != race_id[:8]):
            continue
        venue = context.get('venue')
        yield day, venue if venue == race_id[8:10] else None, [rider['rider_id'] for rider in entrants.values()]


def transition_form_shifts(card, history, as_of, mode):
    """Use only already-admitted strict results available by the forecast clock."""
    if type(mode) is not str or mode not in MODES:
        raise ValueError('GORICAL_VENUE_TRANSITION_MODE')
    cutoff = clock(card['cutoff_at'])
    target_day = cutoff.astimezone(JST).date()
    venue = card['context'].get('venue')
    race_id = card['race_id']
    if (as_of != cutoff - T15 or _OFFICIAL_RACE.fullmatch(race_id) is None
            or race_id[:8] != target_day.strftime('%Y%m%d') or venue != race_id[8:10]):
        raise ValueError('GORICAL_VENUE_TRANSITION_TARGET')
    riders = {rider['rider_id']: car for car, rider in card['cars'].items()}
    if len(riders) != len(card['cars']) or any(_OFFICIAL_RIDER.fullmatch(rider) is None for rider in riders):
        raise ValueError('GORICAL_VENUE_TRANSITION_RIDER')
    if venue not in VENUE_POINTS:
        return {}

    latest = _latest_previous_venues(set(riders), target_day, _admitted_observations(history, as_of))
    shifts = {}
    for rider, (age, options) in latest.items():
        if age > _MAX_AGE_DAYS or len(options) != 1:
            continue
        prior_venue, = options
        if prior_venue == venue or prior_venue not in VENUE_POINTS:
            continue
        band = _separation_band(prior_venue, venue)
        scale = _DISTANCE_MULTIPLIERS[band] if mode == 'distance_elapsed' else 1.0
        shifts[riders[rider]] = _PRIOR_DAY_FORM_SHIFT * 2 ** (-(age - 1) / _HALF_LIFE_DAYS) * scale
    return shifts
