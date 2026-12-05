"""Versioned selection from a GORICAL trifecta distribution."""

from itertools import permutations
from math import fsum, isfinite, sqrt

from .pairing import _complete_market


POLICY = 'gorical-variable-v1'
MAX_TICKETS = 12
_TARGET_MASS = .24
_CONFIDENCE_FIELDS = {
    'status', 'main_probability', 'selected_probability', 'selected_mc_standard_error', 'trials',
}


def _monte_carlo_error(mass, trials):
    adjusted = (mass * trials + .5) / (trials + 1)
    return sqrt(adjusted * (1 - adjusted) / trials)


def ranked_tickets(forecast):
    """Return the complete trifecta market in canonical probability order."""
    marginals = forecast['marginals']
    if (type(marginals) is not dict or not 3 <= len(marginals) <= 9
            or any(type(car) is not str or len(car) != 1 or car not in '123456789' for car in marginals)):
        raise ValueError('GORICAL_SELECTION_STARTERS')
    expected = {'-'.join(order) for order in permutations(marginals, 3)}
    law = forecast['trifecta']
    if not _complete_market(law, expected):
        raise ValueError('GORICAL_SELECTION_DISTRIBUTION')
    return sorted(law, key=lambda ticket: (-law[ticket], ticket))


def make_selection(forecast):
    ranked = ranked_tickets(forecast)
    law, trials = forecast['trifecta'], forecast['simulation']['trials']
    if type(trials) is not int or not 1 <= trials <= 100_000:
        raise ValueError('GORICAL_SELECTION_TRIALS')

    selected = []
    for ticket in ranked[:MAX_TICKETS]:
        if law[ticket] == 0:
            break
        selected.append(ticket)
        mass = min(1., fsum(law[pick] for pick in selected))
        error = _monte_carlo_error(mass, trials)
        if mass - error >= _TARGET_MASS:
            break
    # The sampling error describes the simulation. It is not a calibrated prediction interval.
    confidence = dict(status='UNCALIBRATED', main_probability=round(law[selected[0]], 6),
                      selected_probability=round(mass, 6), selected_mc_standard_error=round(error, 6),
                      trials=trials)
    return dict(policy=POLICY, tickets=selected, confidence=confidence)


def validate_selection_metadata(metadata):
    if type(metadata) is not dict or metadata.keys() != {'policy', 'confidence'} or metadata['policy'] != POLICY:
        raise ValueError('GORICAL_SELECTION_POLICY')
    confidence = metadata['confidence']
    if type(confidence) is not dict or confidence.keys() != _CONFIDENCE_FIELDS:
        raise ValueError('GORICAL_SELECTION_CONFIDENCE')
    if (confidence['status'] != 'UNCALIBRATED' or type(confidence['trials']) is not int
            or not 1 <= confidence['trials'] <= 100_000):
        raise ValueError('GORICAL_SELECTION_CONFIDENCE')
    main, mass, error = (confidence[key] for key in
                         ('main_probability', 'selected_probability', 'selected_mc_standard_error'))
    if (any(type(value) not in (int, float) or not isfinite(value) for value in (main, mass, error))
            or not 0 <= main <= mass <= 1 or not 0 <= error <= .5
            or (main == 0 and mass == 0)):
        raise ValueError('GORICAL_SELECTION_CONFIDENCE')
