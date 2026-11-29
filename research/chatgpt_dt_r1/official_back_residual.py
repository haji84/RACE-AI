"""Experimental winner-only correction from independently admitted past B marks.

This pure fit assumes the caller already authenticated pre-race inputs and
past B observations. It never reads source documents or current-race outcomes.
"""

from collections.abc import Mapping
from itertools import permutations
from math import fsum, isclose, isfinite, log
from numbers import Real
import re

import numpy as np
from scipy.optimize import brentq

from research.chatgpt_dt_r1.boosted_first_study import marginal, reweight_joint, softmax
from research.chatgpt_dt_r1.policy import checked_day


RIDGE = .05
BETA_BOUNDS = (-2., 2.)
MIN_CASES = 30
_CASE_FIELDS = {'day', 'race_id', 'joint', 'winner'}


def _need(valid, reason):
    if not valid:
        raise ValueError('DT_R1_OFFICIAL_BACK_RESIDUAL_' + reason)


def _real(value):
    return isinstance(value, Real) and not isinstance(value, bool) and isfinite(value)


def _winner_inputs(joint, values):
    _need(isinstance(joint, Mapping) and joint and isinstance(values, Mapping), 'INPUT')
    for order in joint:
        _need(type(order) is tuple and len(order) == 3 and
              all(type(car) is int and 1 <= car <= 9 for car in order), 'TRIFECTA_ORDER')
    cars = sorted({car for order in joint for car in order})
    _need(3 <= len(cars) <= 9 and all(type(car) is int for car in values) and
          set(cars) == values.keys() and set(permutations(cars, 3)) == joint.keys(), 'ROSTER')
    _need(all(_real(p) and 0 <= p <= 1 for p in joint.values()) and
          isclose(fsum(joint.values()), 1., rel_tol=0., abs_tol=1e-10), 'JOINT_MASS')
    first = marginal(joint, count=1)
    _need(all(p > 0 for p in first.values()), 'WINNER_SUPPORT')
    return cars, np.array([log(first[car,]) for car in cars])


def _features(joint, back_form):
    cars, logits = _winner_inputs(joint, back_form)
    feature = []
    for car in cars:
        evidence = back_form[car]
        _need(isinstance(evidence, Mapping), 'OBSERVATION')
        observed, leads = evidence.get('observed_starts'), evidence.get('back_leads')
        _need(type(observed) is int and type(leads) is int and 0 <= leads <= observed <= 30, 'OBSERVATION')
        feature.append((leads - observed / len(cars)) / (observed + 3))
    return cars, logits, np.asarray(feature)


def _numeric_features(joint, values):
    cars, logits = _winner_inputs(joint, values)
    _need(all(_real(value) and -1. <= value <= 1. for value in values.values()), 'NUMERIC_FEATURE')
    return cars, logits, np.array([values[car] for car in cars])


def _adjust(joint, values, coefficient, make_design):
    _need(_real(coefficient) and BETA_BOUNDS[0] <= coefficient <= BETA_BOUNDS[1], 'COEFFICIENT')
    cars, logits, feature = make_design(joint, values)
    if coefficient == 0 or np.ptp(feature) == 0:
        return dict(joint)
    probabilities = softmax(logits + coefficient * feature, 1.)
    return reweight_joint(joint, dict(zip(cars, map(float, probabilities), strict=True)))


def adjust_joint(joint, back_form, coefficient):
    """Return the same order support with only the winner marginal reweighted."""
    return _adjust(joint, back_form, coefficient, _features)


def adjust_numeric_joint(joint, values, coefficient):
    """Reweight the winner marginal using already verified, bounded scalar inputs."""
    return _adjust(joint, values, coefficient, _numeric_features)


def fit_coefficient(cases, *, before):
    """Fit the single coefficient on an iterable of older, admitted training cases.

    Each case contains day, race_id, joint, back_form, and winner. Only the
    frozen winner marginal and the declared past-B feature enter the fit.
    """
    return _fit(cases, before=before, field='back_form', make_design=_features)


def fit_numeric_coefficient(cases, *, before):
    """Fit the same single-coefficient model on admitted numeric features."""
    return _fit(cases, before=before, field='features', make_design=_numeric_features)


def _fit(cases, *, before, field, make_design):
    boundary = checked_day(before)
    fields = _CASE_FIELDS | {field}
    seen, design = set(), []
    for case in cases:
        _need(isinstance(case, Mapping) and case.keys() == fields, 'CASE_SCHEMA')
        day, rid, winner = checked_day(case['day']), case['race_id'], case['winner']
        _need(day < boundary and type(rid) is str and
              re.fullmatch(f'{day:%Y%m%d}[0-9]{{2}}(?:0[1-9]|1[0-2])', rid) is not None and
              rid[8:10] != '00', 'TRAINING_DATE_OR_RACE')
        _need(rid not in seen, 'DUPLICATE_RACE')
        seen.add(rid)
        cars, logits, feature = make_design(case['joint'], case[field])
        _need(type(winner) is int and winner in cars, 'WINNER_LABEL')
        design.append((logits, feature, cars.index(winner)))
    _need(len(design) >= MIN_CASES, 'MINIMUM_CASES')
    _need(any(np.ptp(feature) > 0 for _, feature, _ in design), 'NO_INFORMATION')

    def slope(beta):
        # Derivative of mean winner cross-entropy plus the ridge penalty.
        return fsum(float(softmax(logits + beta * feature, 1.) @ feature - feature[index])
                    for logits, feature, index in design) / len(design) + RIDGE * beta

    low, high = BETA_BOUNDS
    if slope(low) >= 0:
        return low
    if slope(high) <= 0:
        return high
    return float(brentq(slope, low, high, xtol=1e-12))
