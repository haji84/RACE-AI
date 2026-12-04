"""Learn DT-R1 finishing odds conditional on documented rider movements."""
from collections import defaultdict
from math import fsum,isclose

import numpy as np

from .features import _bind_feature_input
from .model import fit_ranker
from .rider_line_history import _groups
from .tactics_learning import FEATURES, forecast as forecast_moves, race_features
from .tactics_report import KINDS, WINDOWS


MOVEMENT_FEATURES = (
    *(f'move_actor_{kind.lower()}' for kind in KINDS),
    *(f'move_actor_{stage.lower()}' for stage in WINDOWS),
    'move_same_line_ahead', 'move_same_line_behind', 'move_other_line',
)
LAYOUT = FEATURES + MOVEMENT_FEATURES


def observed_moves(flow):
    """Use named, observed actions while keeping generic attack/follow evidence distinct."""
    return [dict(car=rider['car'], kind=event['kind'], phase=event['phase'])
            for rider in flow['riders'] for event in rider['events']
            if event['kind'] in KINDS and event['source'] in ('official_report','reviewed_video')]


def condition(row, moves=()):
    """Bind only supplied scenario inputs. The race's result is never inspected."""
    cars, baseline = race_features(row)
    indexes = {car:i for i,car in enumerate(cars)}
    groups = {car:(i,j) for i,group in enumerate(_groups(row,indexes)) for j,car in enumerate(group)}
    additional = np.zeros((len(cars),len(MOVEMENT_FEATURES)))
    for move in moves:
        car, kind = move['car'],move['kind']
        if type(car) is not int or car not in indexes or kind not in KINDS:
            raise ValueError('MOVEMENT_SCENARIO_ROSTER_OR_KIND')
        phase = move.get('phase')
        if phase is not None and phase not in WINDOWS:
            raise ValueError('MOVEMENT_SCENARIO_PHASE')
        timing = move.get('phase_probabilities', {phase:1.} if phase else {})
        if (not set(timing) <= set(WINDOWS)
            or any(type(p) not in (int,float) or not np.isfinite(p) or not 0. <= p <= 1. for p in timing.values())
            or (timing and not isclose(fsum(timing.values()),1.,abs_tol=1e-9))):
            raise ValueError('MOVEMENT_SCENARIO_TIMING_MASS')
        actor = indexes[car]
        weight = 1. / len(moves)
        additional[actor,KINDS.index(kind)] += weight
        for stage, p in timing.items():
            additional[actor,len(KINDS)+WINDOWS.index(stage)] += weight*p
        if groups:
            line, position = groups[car]
            for other, (g, j) in groups.items():
                if other == car:
                    continue
                offset = -1 if g != line else -3 if position < j else -2
                additional[indexes[other],offset] += weight
    return _bind_feature_input(dict(row, features=np.column_stack((baseline,additional)),
                                    feature_names=LAYOUT,
                                    feature_version=row['feature_version']+'+movement-finish-v1'))


def fit_arms(samples, *, before):
    """Keep the labelled races and outcome targets identical across both arms."""
    inputs = [condition(row,row['observed_moves']) for row in samples]
    # Do not let the presence or amounts of documented movement enter the control.
    unconditioned = [condition(row) for row in samples]
    fixed = [not name.startswith('move_') for name in LAYOUT]
    return {
        'control':fit_ranker(unconditioned,before=before,feature_mask=fixed,use_pairs=True),
        'conditional':fit_ranker(inputs,before=before,use_pairs=True),
    }


def forecast(rankers, tactic_model, row):
    """Race-day research projection using only pre-race conditions and predicted moves."""
    if any(row['day']<=m.fit_meta['training_last_day'] for m in rankers.values()):
        raise ValueError('MOVEMENT_FINISH_FORECAST_TRAINING_BOUNDARY')
    control = rankers['control'].distribution(condition(row))
    mixture = defaultdict(float)
    scenarios = forecast_moves(tactic_model,row)
    for event in scenarios:
        predicted = rankers['conditional'].distribution(condition(row,[event]))
        for ticket in predicted['trifectas']:
            mixture[tuple(ticket['cars'])] += event['probability']*ticket['probability']
    if not isclose(fsum(mixture.values()),1.,abs_tol=1e-8):
        raise ValueError('MOVEMENT_FINISH_SCENARIO_MASS')
    combined = [{'cars':list(cars),'probability':p}
                for cars,p in sorted(mixture.items(),key=lambda item:(-item[1],item[0]))]
    return {'control':control['trifectas'],'predicted_moves':combined}
