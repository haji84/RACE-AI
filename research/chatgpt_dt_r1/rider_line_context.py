"""Reuse earlier DT-R1 rider features in the planned lineup's race context."""
from math import fsum

import numpy as np

from .features import FEATURE_INDEX, FEATURE_NAMES, _bind_feature_input
from .model import _verify_feature_binding
from .rider_line_history import LINE_RELATIONSHIP_NAMES, _groups


LINE_CONTEXT_NAMES = (
    'line_context_teammate_class_form_vs_field',
    'line_context_own_class_form_as_second',
    'line_context_own_class_form_as_third',
    'line_context_venue_form_gap_to_predecessor',
    'line_context_bank_agari_gap_to_predecessor',
    'line_context_bank_agari_pair_observed',
)


def augment_line_context(row):
    """Describe the declared setup, with no target race results or motion labels."""
    names = FEATURE_NAMES + LINE_RELATIONSHIP_NAMES
    if tuple(row['feature_names']) != names:
        raise ValueError('LINE_CONTEXT_REQUIRES_RELATIONSHIP_FEATURES')
    _verify_feature_binding(row, required=True)
    indexes = {rider['car']: index for index, rider in enumerate(row['riders'])}
    extra = np.zeros((len(indexes), len(LINE_CONTEXT_NAMES)))
    matrix = row['features']
    class_form = matrix[:, FEATURE_INDEX['history_same_class_form']]
    class_known = matrix[:, FEATURE_INDEX['history_same_class_missing']] == 0.
    venue_form = matrix[:, FEATURE_INDEX['history_same_venue_form']]
    venue_known = matrix[:, FEATURE_INDEX['history_same_venue_missing']] == 0.
    agari = matrix[:, FEATURE_INDEX['history_venue_half_lap_mean']]
    agari_known = matrix[:, FEATURE_INDEX['history_venue_half_lap_missing']] == 0.
    field_form = float(class_form[class_known].mean()) if class_known.any() else .5
    for group in _groups(row, indexes):
        members = [indexes[car] for car in group]
        for place, rider in enumerate(members):
            teammate_form = [class_form[peer] for peer in members if peer != rider and class_known[peer]]
            if teammate_form:
                extra[rider, 0] = fsum(teammate_form) / len(teammate_form) - field_form
            if place in (1, 2) and class_known[rider]:
                extra[rider, place] = class_form[rider] - .5
            if place:
                predecessor = members[place - 1]
                if venue_known[rider] and venue_known[predecessor]:
                    extra[rider, 3] = venue_form[rider] - venue_form[predecessor]
                # The source is the final half-lap. It supplies a timing context,
                # not a measurement of acceleration or response to an attack.
                if agari_known[rider] and agari_known[predecessor]:
                    extra[rider, 4:6] = agari[predecessor] - agari[rider], 1.
    return _bind_feature_input(dict(row, features=np.column_stack((matrix, extra)),
                                    feature_names=names + LINE_CONTEXT_NAMES,
                                    feature_version=row['feature_version'] + '+line-context-v1'))
