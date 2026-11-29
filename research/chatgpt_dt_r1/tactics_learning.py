"""DT-R1 research model for actor, maneuver and timing in documented events."""
from collections import Counter
from math import log

import numpy as np
from scipy.optimize import minimize
from scipy.special import logsumexp

from .model import _verify_feature_binding, digest
from .tactics_report import KINDS, WINDOWS


FEATURES = (
    'points_relative', 'style_nige', 'style_ryo', 'style_oi',
    'history_form_last10', 'history_same_venue_form', 'history_venue_half_lap_mean',
    'history_venue_half_lap_missing', 'line_known', 'line_size_fraction',
    'line_position_fraction', 'history_profile_opponent_strength_vs_field',
    'history_profile_teammate_strength_vs_field', 'history_profile_b_rate',
    'history_profile_b_count', 'history_dt_rival_pressure', 'history_dt_rival_strength_gap',
)
SCOPE = 'ONE_DOCUMENTED_EVENT_CONDITIONAL_ON_REPORTING_AND_SUPPORTED_CLASS'


def race_features(row):
    _verify_feature_binding(row, required=True)
    if row.get('cohort') != 'retrospective' or row.get('feature_status') != 'READY':
        raise ValueError('TACTICS_REQUIRES_READY_ARCHIVE_FEATURES')
    names = tuple(row['feature_names'])
    cars = [r['car'] for r in row['riders']]
    matrix = np.asarray(row['features'][:, [names.index(key) for key in FEATURES]], dtype=float)
    if len(set(cars)) != len(cars) or np.any(~np.isfinite(matrix)):
        raise ValueError('TACTICS_FEATURE_OR_ROSTER_INVALID')
    return cars, matrix


def _fit_head(inputs, targets, ridge=.3):
    combined = np.vstack(inputs)
    mean, scale = combined.mean(axis=0), combined.std(axis=0)
    scale[scale < 1e-6] = 1.
    length = max(map(len, inputs))
    x = np.zeros((len(inputs), length, len(mean) + 1))
    y = np.zeros((len(inputs), length, targets[0].shape[1]))
    valid = np.zeros(x.shape[:2], dtype=bool)
    for i, (row, labels) in enumerate(zip(inputs, targets, strict=True)):
        x[i, :len(row), :-1] = (row-mean)/scale
        x[i, :len(row), -1] = 1.
        y[i, :len(row)] = labels / labels.sum()
        valid[i, :len(row)] = True

    n, _, k = y.shape
    def objective(flat):
        weights = flat.reshape(x.shape[2], k)
        scores = np.where(valid[:, :, None], x @ weights, -np.inf)
        normal = logsumexp(scores, axis=(1, 2))
        expected = np.exp(scores-normal[:, None, None])
        observed = np.where(valid[:, :, None], scores, 0.)
        loss = float((normal-(observed*y).sum(axis=(1, 2))).mean()) + ridge*float(flat@flat)/2
        grad = np.einsum('nrf,nrk->fk', x, expected-y, optimize=True).ravel()/n + ridge*flat
        return loss, grad
    result = minimize(objective, np.zeros(x.shape[2]*k), method='L-BFGS-B', jac=True)
    if not result.success or not np.isfinite(result.fun):
        raise ValueError('TACTICS_OPTIMIZER_FAILED')
    return dict(mean=mean.tolist(), scale=scale.tolist(), weights=result.x.reshape(x.shape[2], k).tolist())


def _law(head, matrix):
    standardized = (np.asarray(matrix)-head['mean'])/head['scale']
    score = np.column_stack((standardized, np.ones(len(matrix)))) @ head['weights']
    return np.exp(score-logsumexp(score))


def _timed(matrix, cars, kind, car, kinds):
    chosen = matrix[cars.index(car)]
    return np.array([[*chosen, *(float(k == kind) for k in kinds)]])


def fit(samples, *, before, min_count=3):
    """Use only actual archived events paired with older pre-race matrices."""
    if not samples or any(row['day'] >= before for row in samples):
        raise ValueError('TACTICS_FIT_TIME_BOUNDARY')
    if len({row['race_id'] for row in samples}) != len(samples):
        raise ValueError('TACTICS_EXPECTS_ONE_SAMPLE_PER_RACE')
    events = Counter(event['kind'] for row in samples for event in row['events'])
    kinds = tuple(kind for kind in KINDS if events[kind] >= min_count)
    if len(kinds) < 2:
        raise ValueError('TACTICS_TOO_FEW_SUPPORTED_CLASSES')
    tallies = Counter(event['phase'] for row in samples for event in row['events'] if event['kind'] in kinds)
    phases = tuple(phase for phase in WINDOWS if tallies[phase] >= min_count)
    inputs, targets, time_inputs, time_targets = [], [], [], []
    for row in samples:
        cars, matrix = race_features(row)
        labels = np.zeros((len(cars), len(kinds)))
        for event in row['events']:
            car, kind, phase = event['car'], event['kind'], event['phase']
            if type(car) is not int or car not in cars or kind not in KINDS or (phase is not None and phase not in WINDOWS):
                raise ValueError('TACTICS_OBSERVED_EVENT_INVALID')
            if kind not in kinds:
                continue
            labels[cars.index(car), kinds.index(kind)] += 1
            if len(phases) > 1 and phase in phases:
                time_inputs.append(_timed(matrix, cars, kind, car, kinds))
                time_targets.append(np.eye(len(phases))[phases.index(phase)][None, :])
        if labels.any():
            inputs.append(matrix)
            targets.append(labels)
    model = dict(scope=SCOPE, features=list(FEATURES), kinds=list(kinds), phases=list(phases), train_before=before,
                 event=_fit_head(inputs, targets),
                 phase=_fit_head(time_inputs, time_targets) if time_inputs else None,
                 event_prior={k:(events[k]+1)/(sum(events[t] for t in kinds)+len(kinds)) for k in kinds},
                 phase_prior={p:(tallies[p]+1)/(sum(tallies[t] for t in phases)+len(phases)) for p in phases},
                 fit_races=len(inputs), fit_timed_events=len(time_inputs), minimum_class_count=min_count,
                 event_counts=dict(events),
                 phase_counts={phase:tallies[phase] for phase in WINDOWS})
    model['model_sha256'] = digest(model)
    return model


def forecast(model, row):
    """Probabilities are conditional on the report cohort and its enabled classes."""
    if row['day'] < model['train_before']:
        raise ValueError('TACTICS_FORECAST_TIME_BOUNDARY')
    cars, matrix = race_features(row)
    kinds = model['kinds']
    combos = []
    for car, probabilities in zip(cars, _law(model['event'], matrix), strict=True):
        for kind, probability in zip(kinds, probabilities, strict=True):
            timing = {}
            if model['phase'] is not None:
                estimate = _law(model['phase'], _timed(matrix, cars, kind, car, kinds))[0]
                timing = dict(zip(model['phases'], map(float, estimate), strict=True))
            combos.append(dict(car=car, kind=kind, probability=float(probability), phase_probabilities=timing))
    return sorted(combos, key=lambda v:(-v['probability'], v['car'], v['kind']))


def score(model, samples):
    total = Counter()
    for row in samples:
        combos = forecast(model, row)
        indexed = {(a['car'], a['kind']):a for a in combos}
        actual_supported = set()
        total['races'] += 1
        for actual in row['events']:
            key, phase = (actual['car'], actual['kind']), actual['phase']
            if key not in indexed:
                total['outside_learned_kind'] += 1
                continue
            item = indexed[key]
            actual_supported.add(key)
            total['events'] += 1
            total['event_loss'] -= log(item['probability'])
            total['event_prior_loss'] -= log(model['event_prior'][item['kind']]/len(row['riders']))
            if phase in item['phase_probabilities']:
                timing = item['phase_probabilities']
                total['timed_events'] += 1
                total['timing_hits'] += max(timing, key=timing.get) == phase
                total['timing_prior_hits'] += max(model['phase_prior'], key=model['phase_prior'].get) == phase
                total['timing_loss'] -= log(timing[phase])
                total['timing_prior_loss'] -= log(model['phase_prior'][phase])
        if actual_supported:
            total['evaluable_races'] += 1
            total['event_hit1'] += (combos[0]['car'],combos[0]['kind']) in actual_supported
            total['event_hit3'] += any((a['car'],a['kind']) in actual_supported for a in combos[:3])
    for name, count in (('event_loss','events'), ('event_prior_loss','events'),
                        ('timing_loss','timed_events'), ('timing_prior_loss','timed_events')):
        if total[count]:
            total[name] /= total[count]
    return dict(total)
