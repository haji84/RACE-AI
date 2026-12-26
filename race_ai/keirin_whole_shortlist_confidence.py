"""Confidence for the event that any actual trifecta candidate pays."""

from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from itertools import combinations, permutations
from math import fsum, isfinite
import re
from statistics import NormalDist

from .keirin_nationwide_auto_generator import VENUE, when
from .keirin_nationwide_forecast_view import JST
from .keirin_paired_measurement import _wilson

SCHEMA = 'RACE_AI_KEIRIN_WHOLE_SHORTLIST_CONFIDENCE_V2'
AUDIT_SCHEMA = 'RACE_AI_KEIRIN_WHOLE_SHORTLIST_ACCURACY_V1'
HISTORY_DAYS = 28
_FIT_MIN_RACES = 20
_VALIDATION_MIN_RACES = 30
_MIN_DAYS_PER_FOLD = 3
MIN_COHORT = 2 * _FIT_MIN_RACES + _VALIDATION_MIN_RACES
MIN_COHORT_DAYS = 3 * _MIN_DAYS_PER_FOLD
_FLOORS = dict(LOW=0., MEDIUM=.60, HIGH=.80, VERY_HIGH=.90)
_Z95 = NormalDist().inv_cdf(.975)


def _need(condition, code):
    if not condition:
        raise ValueError('KEIRIN_WHOLE_CONFIDENCE_' + code)


def _orders(values):
    orders = tuple(dict.fromkeys(tuple(order) for order in values))
    _need(bool(orders) and all(len(order) == len(set(order)) == 3 and
          all(type(car) is int and 1 <= car <= 9 for car in order) for order in orders), 'TICKETS')
    return orders


def _chance(value):
    return type(value) in (int, float) and isfinite(value) and 0 <= value <= 1


def official_hit(tickets, winners):
    """A settlement is one event, including when multiple winning tickets pay."""
    return bool(set(_orders(tickets)).intersection(_orders(winners)))


def joint_hit_probability(tickets, starters, distribution):
    """Sum calibrated mass of mutually exclusive official settlement atoms.

    A normal atom contains one order, while all winning orders of a dead heat
    share one atom. Require the complete normal support, including zero masses.
    The caller must separately admit the calibration and scope of the law.
    """
    selected = set(_orders(tickets))
    cars = set(starters)
    legal = set(permutations(cars, 3))
    _need(3 <= len(cars) == len(starters) <= 9 and
          all(type(car) is int and 1 <= car <= 9 for car in cars) and selected <= legal, 'STARTERS')
    atoms = {}
    for winners, mass in distribution.items():
        orders = frozenset(_orders(winners))
        _need(orders <= legal and orders not in atoms and _chance(mass), 'JOINT_ATOM')
        atoms[orders] = mass
    _need(all(frozenset((order,)) in atoms for order in legal) and
          abs(fsum(atoms.values()) - 1.) < 1e-9, 'JOINT_SUPPORT')
    return min(1., fsum(mass for winners, mass in atoms.items() if selected & winners))


@dataclass(frozen=True)
class Selection:
    race_id: str
    model: str
    policy: str
    revision: str
    selected_at: str
    cutoff_at: str
    tickets: tuple
    calibration_revision: str = field(default='', compare=False)

    def __post_init__(self):
        code = r'[a-z0-9]+(?:[-_][a-z0-9]+)*'
        cutoff = when(self.cutoff_at)
        _need(VENUE.fullmatch(self.race_id) and 1 <= int(self.race_id[-2:]) <= 12 and
              cutoff.astimezone(JST).strftime('%Y%m%d') == self.race_id[:8] and
              re.fullmatch(code, self.model) and len(self.model) <= 40 and
              re.fullmatch(code, self.policy) and len(self.policy) <= 80 and
              (self.revision == '' or re.fullmatch(r'[0-9a-f]{64}', self.revision)), 'IDENTITY')
        _need(self.calibration_revision == '' or re.fullmatch(r'[0-9a-f]{64}', self.calibration_revision),
              'CALIBRATION_REVISION')
        normalized = _orders(self.tickets)
        _need(len(normalized) <= 504, 'WIDTH')
        object.__setattr__(self, 'tickets', normalized)

    @property
    def series(self):
        return self.model, self.policy, self.revision, len(self.tickets)

    def calibration_series(self, *, joint=False):
        # A verified learning procedure may retain evidence across refreshed
        # inputs. An unconditional joint law still binds to the exact model.
        revision = self.revision if joint else self.calibration_revision or self.revision
        return self.model, self.policy, revision, len(self.tickets)

    @property
    def identity(self):
        return self.race_id, self.model, self.policy

    @property
    def race_day(self):
        return when(self.cutoff_at).astimezone(JST).date()


@dataclass(frozen=True)
class CalibratedJoint:
    # The supplying model must independently prove calibration of a complete
    # official-settlement law and authenticate the joint forecast clock.
    race_id: str
    model: str
    policy: str
    revision: str
    available_at: str
    starters: tuple
    masses: tuple

    def for_selection(self, selection):
        _need((self.race_id, self.model, self.policy, self.revision) ==
              (selection.race_id, selection.model, selection.policy, selection.revision) and
              self.revision and when(self.available_at) <= when(selection.selected_at) < when(selection.cutoff_at),
              'JOINT_SELECTION_BINDING')
        _need(len(dict(self.masses)) == len(self.masses), 'JOINT_DUPLICATE_ATOM')
        return joint_hit_probability(selection.tickets, self.starters, dict(self.masses))


@dataclass(frozen=True)
class Observation:
    selection: Selection
    context: tuple
    result_at: str
    winners: tuple
    information_sha256: str = ''
    joint: CalibratedJoint | None = None


def race_context(selection, *, snapshot=None, starters=(), weather=None):
    """Use only source facts known at selection. Represent missing fields."""
    snapshot = snapshot or {}
    riders = snapshot.get('riders', ())
    lines = snapshot.get('line_groups', ())
    styles = Counter(row['style'] for row in riders)
    points = [row['competition_points'] for row in riders]
    leaders = Counter(ticket[0] for ticket in selection.tickets)
    return (
        ('venue', selection.race_id[8:10]),
        ('field', str(len(starters) or len(riders)) if starters or riders else 'UNKNOWN'),
        ('competition', snapshot.get('competition', 'UNKNOWN')),
        ('round', snapshot.get('round_stage', 'UNKNOWN')),
        ('weather', weather if weather in ('CLEAR', 'CLOUD', 'DRY', 'RAIN', 'SNOW', 'INDOOR') else 'UNKNOWN'),
        ('lines', f'{len(lines)}/{max(map(len, lines))}/{sum(len(line) == 1 for line in lines)}' if lines else 'UNKNOWN'),
        ('rider_styles', '/'.join(f'{style}:{n}' for style, n in sorted(styles.items())) if styles else 'UNKNOWN'),
        ('rider_spread', str(int(max(points) - min(points)) // 5) if points else 'UNKNOWN'),
        ('possible_leaders', str(len(leaders))),
        ('leader_concentration', str(int(max(leaders.values()) * 4 / len(selection.tickets)))),
    )


def _rate(rows):
    return sum(hit for _, hit, _ in rows) / len(rows)


def _context_fit(rows):
    base = _rate(rows)
    counts = defaultdict(Counter)
    for obs, hit, _ in rows:
        for feature in obs.context:
            counts[feature][bool(hit)] += 1

    def predict(context):
        estimates = [base]
        for feature in context:
            observed = counts.get(feature)
            if observed:
                n = observed.total()
                estimates.append((observed[True] + 12 * base) / (n + 12))
        return fsum(estimates) / len(estimates)

    return predict


def _isotonic(samples):
    """Calibrate fitted hit scores on a later, disjoint set of race days."""
    blocks = []
    tied = defaultdict(list)
    for score, hit in samples:
        tied[score].append(hit)
    for score, hits in sorted(tied.items()):
        blocks.append((score, sum(hits), len(hits)))
        while len(blocks) > 1 and blocks[-2][1] * blocks[-1][2] > blocks[-1][1] * blocks[-2][2]:
            hi, wins, n = blocks.pop()
            _, previous_wins, previous_n = blocks.pop()
            blocks.append((hi, previous_wins + wins, previous_n + n))
    bounds = [row[0] for row in blocks]

    def predict(score):
        _, hits, n = blocks[min(bisect_left(bounds, score), len(bounds) - 1)]
        return hits / n

    return predict


def _grade(probability, bands):
    return next((label for label, limit in reversed(tuple(bands.items())) if probability >= limit), None)


def _band_limits(probabilities):
    # Keep previous minimum quality floors. Select the operative cut points
    # from the calibration set and require independent validation of each band.
    return {label: min(matches) for label, floor in _FLOORS.items()
            if (matches := [p for p in probabilities if p >= floor])}


def _sample(summary):
    n = len(summary)
    hits = sum(hit for _, hit, _ in summary)
    return dict(n=n, hits=hits, days=len({obs.selection.race_day for obs, _, _ in summary}),
                ci95=_wilson(hits, n, _Z95))


def _fit_series(training, calibration, validation, joint):
    if joint:
        predict = lambda _context, mass: mass
    else:
        prior = _context_fit(training)
        adjusted = _isotonic((prior(obs.context), hit) for obs, hit, _ in calibration)
        predict = lambda context, _mass: adjusted(prior(context))
    limits = _band_limits([predict(obs.context, mass) for obs, _, mass in calibration])
    groups = defaultdict(list)
    for obs, hit, mass in validation:
        probability = predict(obs.context, mass)
        groups[_grade(probability, limits)].append((obs, hit, probability))
    basis = 'CALIBRATED_JOINT' if joint else None
    if not joint:
        # Both forecasts face the same later races. The constant uses only
        # calibration days from this model, selection policy and ticket count.
        baseline = _rate(calibration)
        scored = [row for group in groups.values() for row in group]
        if (len({probability for _, _, probability in scored}) > 1 and
                fsum((probability - hit) ** 2 for _, hit, probability in scored) <
                fsum((baseline - hit) ** 2 for _, hit, _ in scored)):
            basis = 'RACE_CONTEXT_VALIDATED'
    return predict, limits, groups, basis


def _early_fold(observations):
    days = sorted({obs.selection.race_day for obs in observations})
    for day in days[_MIN_DAYS_PER_FOLD:]:
        deadline = datetime.combine(day, time.min, JST)
        before = [obs for obs in observations if obs.selection.race_day < day and when(obs.result_at) < deadline]
        if len(before) >= _FIT_MIN_RACES and len({obs.selection.race_day for obs in before}) >= _MIN_DAYS_PER_FOLD:
            return before, [obs for obs in observations if obs.selection.race_day >= day]
    return [], []


def _fit_observations(observations, joint):
    training, remaining = _early_fold(observations)
    calibration, validation = _early_fold(remaining)
    if not training or not calibration:
        return None

    def outcomes(rows):
        return [(obs, official_hit(obs.selection.tickets, obs.winners),
                 obs.joint.for_selection(obs.selection) if joint else None) for obs in rows]

    return _fit_series(outcomes(training), outcomes(calibration), outcomes(validation), joint)


def fit(observations, *, day):
    """Accumulate unseen race days after chronological training and calibration."""
    target = date.fromisoformat(day)
    earliest = target - timedelta(days=HISTORY_DAYS)
    end = datetime.combine(target, time.min, JST)
    bins = defaultdict(list)
    seen = set()
    for obs in observations:
        selection = obs.selection
        joint = obs.joint is not None
        identity = selection.identity
        _need(identity not in seen, 'OBSERVATION_DUPLICATE')
        seen.add(identity)
        series = selection.calibration_series(joint=joint)
        if not series[2] or not earliest <= selection.race_day < target:
            continue
        cutoff, selected, result = map(when, (selection.cutoff_at, selection.selected_at, obs.result_at))
        if selected < cutoff < result < end:
            bins[(series, joint)].append(obs)
    return {key: _fit_observations(rows, joint=key[1]) for key, rows in bins.items()}


def conservative_low(reason='INSUFFICIENT', validation=None):
    return dict(state='EVIDENCE_LIMITED_' + reason, grade='LOW', probability=None,
                validation=validation or dict(n=0, hits=0, days=0, ci95=None))


def assess(selection, context, fitted, *, joint=None):
    series = selection.calibration_series(joint=joint is not None)
    if not series[2]:
        return conservative_low('MODEL_PROVENANCE')
    model = fitted.get((series, joint is not None))
    if model is None:
        return conservative_low()
    predict, limits, groups, basis = model
    probability = predict(context, joint.for_selection(selection) if joint is not None else None)
    grade = _grade(probability, limits)
    sample = groups[grade]
    evidence = _sample(sample)
    if grade is None or evidence['n'] < _VALIDATION_MIN_RACES or evidence['days'] < _MIN_DAYS_PER_FOLD:
        return conservative_low(validation=evidence)
    if basis is None:
        return conservative_low('RACE_CONTEXT', evidence)
    actual = evidence['hits'] / evidence['n']
    lo, hi = evidence['ci95']
    floor = _FLOORS[grade]
    expected = fsum(prob for _, _, prob in sample) / evidence['n']
    if (probability < floor or actual < floor or abs(actual - expected) > .10 or
            abs(actual - probability) > .10 or not lo <= probability <= hi or (floor >= .80 and lo < floor)):
        return conservative_low('ERROR', evidence)
    return dict(state='GRADED', grade=grade, probability=probability,
                validation=dict(evidence, probability_basis=basis))


def freeze_row(selection, assessment, frozen_at):
    _need(when(selection.selected_at) <= when(frozen_at) < when(selection.cutoff_at), 'PRE_CUTOFF_FREEZE')
    row = dict(race_id=selection.race_id, model=selection.model, policy=selection.policy, revision=selection.revision,
               cutoff_at=selection.cutoff_at, selected_at=selection.selected_at, frozen_at=frozen_at,
               tickets=[list(ticket) for ticket in selection.tickets], **assessment)
    if selection.calibration_revision:
        row['calibration_revision'] = selection.calibration_revision
    return row


def from_frozen(row):
    return Selection(row['race_id'], row['model'], row['policy'], row['revision'], row['selected_at'],
                     row['cutoff_at'], row['tickets'], row.get('calibration_revision', ''))


def append_frozen(previous, additions):
    """Never replace any accepted ticket list, time, grade, or hold."""
    values = {}
    for row in (*previous, *additions):
        selection = from_frozen(row)
        _need(when(selection.selected_at) <= when(row['frozen_at']) < when(selection.cutoff_at), 'BAD_FREEZE')
        values.setdefault(selection.identity, row)
    return [values[key] for key in sorted(values)]


def score_frozen(rows, observations):
    """Report exact issued outcomes and strictly paired comparable models."""
    frozen = {from_frozen(row): row for row in rows}
    totals = defaultdict(Counter)
    comparable = defaultdict(dict)
    pairs = defaultdict(Counter)
    for obs in observations:
        selection = obs.selection
        row = frozen.pop(selection, None)
        if row is None or when(obs.result_at) <= when(selection.cutoff_at):
            continue
        model, policy, revision, points = selection.series
        name = model, policy, revision, row.get('calibration_revision', ''), points, row['grade'] or 'HOLD'
        hit = official_hit(selection.tickets, obs.winners)
        totals[name]['n'] += 1
        totals[name]['hits'] += hit
        if row['state'].startswith('EVIDENCE_LIMITED_'):
            totals[name]['evidence_limited'] += 1
        if obs.information_sha256:
            comparable[(selection.race_id, points, obs.information_sha256)][(model, policy, revision)] = hit
    for (_, points, _), matched in comparable.items():
        for (left, left_hit), (right, right_hit) in combinations(sorted(matched.items()), 2):
            if left[0] != right[0]:
                count = pairs[(left, right, points)]
                count['n'] += 1
                count['left_hits'] += left_hit
                count['right_hits'] += right_hit
    return dict(
        groups=[dict(model=model, policy=policy, revision=rev, points=points, grade=grade,
                     rate=count['hits'] / count['n'], **count)
                | ({'calibration_revision': family} if family else {})
                for (model, policy, rev, family, points, grade), count in sorted(totals.items())],
        paired=[dict(models=[list(left), list(right)], points=points, n=count['n'],
                     hits=[count['left_hits'], count['right_hits']],
                     rates=[count['left_hits'] / count['n'], count['right_hits'] / count['n']])
                for (left, right, points), count in sorted(pairs.items())],
    )
