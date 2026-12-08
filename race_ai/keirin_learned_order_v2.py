"""Conditional ordered finishes v2 with tactical line and bank geometry features.

Non-destructive successor to ``keirin_learned_order`` (v1). Keeps v1 untouched so
frozen v1 SHA-256 verification and replay paths remain byte-for-byte intact.

Key Step 1 additions over v1:
- Tactical line features: sole-attacker detection (先行一車), line leader style,
  explicit solo/leader/second/third+ role flags, intra-line predecessor/successor
  point gaps, line strength ranks, and race-level field spread.
- Bank geometry features from ``research/chatgpt_dt_r1/fixtures/venue_geometry.json``:
  circumference, straight length, cant angle, home width, straight ratio,
  short/long bank flags, and straight x line_role interaction.
- Optional live-aligned inputs (``h_count``, ``b_count``) and explicit
  ``gear_missing`` indicator to mitigate training-serving skew.
- Continuous out-of-time temperature scaling via bounded scalar optimization.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
from itertools import permutations
import json
from math import fsum, isfinite, log, sqrt
from pathlib import Path

import numpy as np

from . import keirin_dossier_conditions as dossier
from . import keirin_nationwide_auto_generator as core
from .keirin_joint_finish import JointFinish

MODEL_ID = 'keirin-conditional-order-trees-v2'
RIDER_NUMERIC = (
    'mark_rank', 'points', 'win_rate', 'top2_rate', 'top3_rate',
    'age', 'gear', 'h_count', 'b_count',
)
STYLE = ('NIGE', 'MAKURI', 'SASHI', 'MARK', 'ALLROUND')
RIDER_CLASS = ('A3', 'A2', 'A1', 'S2', 'S1', 'SS', 'L1')

LINE_TACTICAL = (
    'line_role', 'line_size', 'leader_points_vs_field',
    'line_points_vs_field', 'line_points_max_vs_field',
    'is_solo', 'is_line_leader', 'is_line_second', 'is_line_third_plus',
    'leader_style', 'leader_b_count',
    'predecessor_points_gap', 'successor_points_gap',
    'line_avg_points_rank', 'line_max_points_rank', 'line_size_share',
    'nige_count_in_race', 'nige_leader_count', 'multi_line_count',
    'solo_count_in_race', 'is_sole_nige_race', 'is_sole_nige_line',
)
BANK_GEOMETRY = (
    'bank_circumference_m', 'bank_straight_m', 'bank_cant_deg',
    'bank_home_width_m', 'bank_straight_ratio',
    'is_short_bank', 'is_long_bank', 'straight_x_role',
)
BASE = (
    *RIDER_NUMERIC,
    'points_vs_field', 'points_gap_to_best', 'points_rank_in_field',
    'points_std_in_field', 'gear_missing', 'b_count_vs_field',
    'style', 'rider_class',
    *LINE_TACTICAL,
    *BANK_GEOMETRY,
    'field_size', 'lines_known', 'line_contested', 'line_count', 'largest_line',
    'venue', 'meeting_grade', 'round_stage', 'competition', 'mark_count',
)
CONDITIONAL = (
    'stage', 'same_line_first', 'same_line_second',
    'position_vs_first', 'position_vs_second',
    'points_vs_first', 'points_vs_second',
    'first_style', 'second_style', 'first_role', 'second_role',
    'is_direct_follower_of_first', 'is_direct_leader_of_first',
    'is_other_line_leader_vs_first', 'same_line_first_and_second',
)
FEATURES = BASE + CONDITIONAL
CATEGORICAL = (
    'style', 'rider_class', 'leader_style', 'venue',
    'meeting_grade', 'round_stage', 'competition',
    'first_style', 'second_style',
)
TEMPERATURE_BOUNDS = (0.4, 3.0)
TEMPERATURE_GRID = (0.7, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5)
NUM_ROUNDS = 200
NAN = float('nan')
FLOOR = 1e-15

_DEFAULT_VENUE_GEOMETRY_PATH = (
    Path(__file__).resolve().parent.parent
    / 'research' / 'chatgpt_dt_r1' / 'fixtures' / 'venue_geometry.json'
)
_GEOMETRY_KEYS = ('circumference_m', 'straight_m', 'cant_deg', 'home_width_m')


def _number(value):
    return float(value) if type(value) in (int, float) and isfinite(value) else NAN


def _category(value, choices):
    return float(choices.index(value)) if value in choices else NAN


def _mean(values):
    known = [value for value in values if isfinite(value)]
    return fsum(known) / len(known) if known else NAN


def _std(values):
    known = [value for value in values if isfinite(value)]
    if len(known) < 2:
        return NAN
    mu = fsum(known) / len(known)
    return sqrt(fsum((value - mu) ** 2 for value in known) / len(known))


@lru_cache(maxsize=4)
def load_venue_geometry(path=None):
    """Load nominal velodrome geometry keyed by 2-digit venue code."""
    target = Path(path) if path is not None else _DEFAULT_VENUE_GEOMETRY_PATH
    if not target.is_file():
        return {}
    raw = json.loads(target.read_text(encoding='utf-8'))
    records = raw.get('records', raw) if isinstance(raw, dict) else raw
    mapping = {}
    for row in records:
        if not isinstance(row, dict):
            continue
        code = str(row.get('venue_code', '')).zfill(2)
        if not code.isdigit() or len(code) != 2:
            continue
        mapping[code] = {
            key: _number(row.get(key)) for key in _GEOMETRY_KEYS
        }
    return mapping


def _resolve_bank(race, venue_geometry):
    explicit = race.get('bank_geometry')
    if explicit is not None:
        if type(explicit) is not dict or not set(explicit) <= set(_GEOMETRY_KEYS):
            raise ValueError('LEARNED_ORDER_V2_BANK_GEOMETRY')
        return {key: _number(explicit.get(key)) for key in _GEOMETRY_KEYS}
    store = load_venue_geometry() if venue_geometry is None else venue_geometry
    code = race['race_id'][8:10]
    row = store.get(code)
    if not isinstance(row, dict):
        return {key: NAN for key in _GEOMETRY_KEYS}
    return {key: _number(row.get(key)) for key in _GEOMETRY_KEYS}


def _dense_ranks(values):
    """1 = highest finite value; NaN remains NaN."""
    ordered = sorted({v for v in values.values() if isfinite(v)}, reverse=True)
    rank_of = {v: float(idx) for idx, v in enumerate(ordered, 1)}
    return {k: rank_of[v] if isfinite(v) else NAN for k, v in values.items()}


@dataclass(frozen=True)
class Context:
    race_id: str
    cars: tuple[int, ...]
    static: np.ndarray
    lines: tuple[int, ...] | None
    meta: dict = field(default_factory=dict)

    def choices(self, prefix):
        options = tuple(i for i in range(len(self.cars)) if i not in prefix)
        size = len(options)
        conditioned = np.full((size, len(CONDITIONAL)), np.nan, dtype=np.float32)
        conditioned[:, 0] = len(prefix)
        data = self.static[list(options)]
        pos_idx = BASE.index('line_role')
        pts_idx = BASE.index('points')
        style_idx = BASE.index('style')
        for place, previous in enumerate(prefix):
            if self.lines is not None:
                same_line = np.array(
                    [float(self.lines[i] == self.lines[previous]) for i in options],
                    dtype=np.float32,
                )
                pos_diff = data[:, pos_idx] - self.static[previous, pos_idx]
                conditioned[:, 1 + place] = same_line
                conditioned[:, 3 + place] = pos_diff
                if place == 0:
                    conditioned[:, 11] = ((same_line == 1.0) & (pos_diff == 1.0)).astype(np.float32)
                    conditioned[:, 12] = ((same_line == 1.0) & (pos_diff == -1.0)).astype(np.float32)
                    conditioned[:, 13] = (
                        (same_line == 0.0) & (data[:, pos_idx] == 1.0)
                    ).astype(np.float32)
            conditioned[:, 5 + place] = data[:, pts_idx] - self.static[previous, pts_idx]
            conditioned[:, 7 + place] = self.static[previous, style_idx]
            conditioned[:, 9 + place] = self.static[previous, pos_idx]
        if len(prefix) == 2 and self.lines is not None:
            conditioned[:, 14] = (
                (conditioned[:, 1] == 1.0) & (conditioned[:, 2] == 1.0)
            ).astype(np.float32)
        return options, np.column_stack((data, conditioned))


def context(race, *, venue_geometry=None):
    """Translate published card fields into v2 feature matrix. Missing stays NaN."""
    allowed = {
        'race_id', 'riders', 'line_groups', 'line_contested',
        'competition', 'meeting_grade', 'round_stage', 'bank_geometry',
    }
    if (type(race) is not dict or not set(race) <= allowed
            or not core.VENUE.fullmatch(race.get('race_id', ''))
            or type(race.get('riders')) is not list):
        raise ValueError('LEARNED_ORDER_V2_INPUT_FIELDS')
    riders = sorted(race['riders'], key=lambda row: row['car'])
    cars = tuple(row['car'] for row in riders)
    allowed_rider = {'car', 'style', 'rider_class', *RIDER_NUMERIC}
    if (not 3 <= len(cars) <= 9 or len(cars) != len(set(cars))
            or not all(type(car) is int and 1 <= car <= 9 for car in cars)
            or any(type(row) is not dict or not set(row) <= allowed_rider for row in riders)):
        raise ValueError('LEARNED_ORDER_V2_RIDER_FIELDS')

    contested = bool(race.get('line_contested', False))
    groups = race.get('line_groups')
    if groups is not None and (
        type(groups) is not list
        or not all(type(group) is list and group for group in groups)
        or sorted(car for group in groups for car in group) != list(cars)
    ):
        raise ValueError('LEARNED_ORDER_V2_LINE_PARTITION')

    bank = _resolve_bank(race, venue_geometry)
    circ = bank['circumference_m']
    straight = bank['straight_m']
    cant = bank['cant_deg']
    home_w = bank['home_width_m']
    straight_ratio = straight / circ if isfinite(straight) and isfinite(circ) and circ > 0 else NAN
    is_short_bank = float(circ <= 335.0) if isfinite(circ) else NAN
    is_long_bank = float(circ >= 500.0) if isfinite(circ) else NAN

    by_car = {row['car']: row for row in riders}
    points = {car: _number(by_car[car].get('points')) for car in cars}
    b_counts = {car: _number(by_car[car].get('b_count')) for car in cars}
    styles = {car: by_car[car].get('style') for car in cars}

    avg_points = _mean(points.values())
    finite_points = [v for v in points.values() if isfinite(v)]
    best_points = max(finite_points) if finite_points else NAN
    std_points = _std(points.values())
    points_ranks = _dense_ranks(points)
    avg_b = _mean(b_counts.values())
    mark_count = sum(1 <= _number(row.get('mark_rank')) <= len(cars) for row in riders)
    nige_count = float(sum(styles[car] == 'NIGE' for car in cars))

    assignment = {}
    line_avg_ranks = {}
    line_max_ranks = {}
    nige_leader_count = NAN
    multi_line_count = NAN
    solo_count = NAN
    is_sole_nige_race = NAN

    if groups is not None:
        for index, group in enumerate(groups):
            for pos, car in enumerate(group):
                assignment[car] = (index, pos + 1)
        line_avgs = {
            idx: _mean([points[m] for m in group]) for idx, group in enumerate(groups)
        }
        line_maxs = {
            idx: max((points[m] for m in group if isfinite(points[m])), default=NAN)
            for idx, group in enumerate(groups)
        }
        line_avg_ranks = _dense_ranks(line_avgs)
        line_max_ranks = _dense_ranks(line_maxs)
        nige_leader_count = float(sum(styles[group[0]] == 'NIGE' for group in groups))
        multi_line_count = float(sum(len(group) >= 2 for group in groups))
        solo_count = float(sum(len(group) == 1 for group in groups))
        is_sole_nige_race = float(nige_leader_count == 1.0)

    venue_int = int(race['race_id'][8:10])
    grade_cat = _category(race.get('meeting_grade'), tuple(sorted(dossier.GRADES)))
    round_cat = _category(race.get('round_stage'), tuple(dossier.ROUND_PATTERNS))
    comp_cat = _category(race.get('competition'), tuple(sorted(core.CLASSES)))
    lines_known = groups is not None and not contested

    rows = []
    for row in riders:
        car = row['car']
        pt = points[car]
        gear_val = _number(row.get('gear'))
        gear_missing = float(not isfinite(gear_val))
        b_val = b_counts[car]
        b_vs_field = b_val - avg_b if isfinite(b_val) and isfinite(avg_b) else NAN

        if groups is not None:
            line_id, pos = assignment[car]
            members = groups[line_id]
            lsize = len(members)
            leader = members[0]
            l_pts = [points[m] for m in members if isfinite(points[m])]
            leader_pt_gap = points[leader] - avg_points if isfinite(points[leader]) and isfinite(avg_points) else NAN
            line_pt_mean_gap = _mean(l_pts) - avg_points if l_pts and isfinite(avg_points) else NAN
            line_pt_max_gap = (max(l_pts) - avg_points) if l_pts and isfinite(avg_points) else NAN
            pred_gap = (
                pt - points[members[pos - 2]]
                if pos >= 2 and isfinite(pt) and isfinite(points[members[pos - 2]]) else NAN
            )
            succ_gap = (
                pt - points[members[pos]]
                if pos < lsize and isfinite(pt) and isfinite(points[members[pos]]) else NAN
            )
            sole_nige_line = float(is_sole_nige_race == 1.0 and styles[leader] == 'NIGE')
            tactical = (
                float(pos), float(lsize), leader_pt_gap, line_pt_mean_gap, line_pt_max_gap,
                float(lsize == 1), float(pos == 1 and lsize >= 2), float(pos == 2), float(pos >= 3),
                _category(styles[leader], STYLE), b_counts[leader],
                pred_gap, succ_gap,
                line_avg_ranks[line_id], line_max_ranks[line_id], float(lsize) / len(cars),
                nige_count, nige_leader_count, multi_line_count, solo_count,
                is_sole_nige_race, sole_nige_line,
            )
            straight_x_role = straight * pos if isfinite(straight) else NAN
        else:
            tactical = (
                NAN, NAN, NAN, NAN, NAN,
                NAN, NAN, NAN, NAN,
                NAN, NAN,
                NAN, NAN,
                NAN, NAN, NAN,
                nige_count, NAN, NAN, NAN,
                NAN, NAN,
            )
            straight_x_role = NAN

        bank_feats = (
            circ, straight, cant, home_w, straight_ratio,
            is_short_bank, is_long_bank, straight_x_role,
        )
        rows.append([
            *(_number(row.get(field)) for field in RIDER_NUMERIC),
            pt - avg_points if isfinite(pt) and isfinite(avg_points) else NAN,
            pt - best_points if isfinite(pt) and isfinite(best_points) else NAN,
            points_ranks[car],
            std_points,
            gear_missing,
            b_vs_field,
            _category(row.get('style'), STYLE),
            _category(row.get('rider_class'), RIDER_CLASS),
            *tactical,
            *bank_feats,
            float(len(cars)),
            float(lines_known),
            float(contested),
            float(len(groups)) if groups is not None else NAN,
            float(max(map(len, groups))) if groups is not None else NAN,
            float(venue_int),
            grade_cat,
            round_cat,
            comp_cat,
            float(mark_count),
        ])

    meta = {
        'race_id': race['race_id'],
        'venue_code': race['race_id'][8:10],
        'field_size': len(cars),
        'lines_known': lines_known,
        'line_contested': contested,
        'line_count': len(groups) if groups is not None else None,
        'is_sole_nige_race': bool(is_sole_nige_race == 1.0) if isfinite(is_sole_nige_race) else False,
        'nige_leader_count': int(nige_leader_count) if isfinite(nige_leader_count) else None,
        'points_std_in_field': std_points if isfinite(std_points) else None,
        'bank_circumference_m': circ if isfinite(circ) else None,
        'bank_straight_m': straight if isfinite(straight) else None,
        'competition': race.get('competition'),
        'meeting_grade': race.get('meeting_grade'),
        'round_stage': race.get('round_stage'),
    }
    return Context(
        race['race_id'],
        cars,
        np.array(rows, dtype=np.float32),
        tuple(assignment[car][0] for car in cars) if groups is not None else None,
        meta=meta,
    )


def group_softmax(logits, offsets):
    logits = np.asarray(logits, dtype=np.float64)
    lengths = np.diff(offsets)
    maxima = np.maximum.reduceat(logits, offsets[:-1])
    mass = np.exp(logits - np.repeat(maxima, lengths))
    return mass / np.repeat(np.add.reduceat(mass, offsets[:-1]), lengths)


def fit(
    examples,
    *,
    train_through,
    threads=2,
    num_boost_round=NUM_ROUNDS,
    learning_rate=0.04,
    num_leaves=31,
    min_data_in_leaf=160,
    lambda_l2=5.0,
    feature_fraction=0.85,
    seed=20261208,
):
    """Train one grouped softmax tree model for all three conditional prefix lengths."""
    import lightgbm as lgb

    features, labels, lengths, weights = [], [], [], []
    for race, winners in examples:
        if race.race_id[:8] > train_through or not winners:
            raise ValueError('LEARNED_ORDER_V2_TRAINING_PERIOD_OR_LABEL')
        positions = {car: i for i, car in enumerate(race.cars)}
        for outcome in winners:
            order = tuple(positions[car] for car in outcome)
            if len(order) != 3 or len(set(order)) != 3:
                raise ValueError('LEARNED_ORDER_V2_TRAINING_LABEL')
            for stage, winner in enumerate(order):
                choices, rows = race.choices(order[:stage])
                features.append(rows)
                labels.extend(int(i == winner) for i in choices)
                weights.extend([1.0 / len(winners)] * len(choices))
                lengths.append(len(choices))
    if not lengths:
        raise ValueError('LEARNED_ORDER_V2_NO_TRAINING_EXAMPLES')

    offsets = np.r_[0, np.cumsum(lengths)]
    weights = np.asarray(weights, dtype=np.float64)
    dataset = lgb.Dataset(
        np.concatenate(features),
        label=labels,
        feature_name=list(FEATURES),
        categorical_feature=list(CATEGORICAL),
    )

    def objective(scores, data):
        p = group_softmax(scores, offsets)
        return (p - data.get_label()) * weights, np.maximum(p * (1.0 - p), 1e-6) * weights

    params = dict(
        objective=objective,
        metric='None',
        learning_rate=learning_rate,
        num_leaves=num_leaves,
        min_data_in_leaf=min_data_in_leaf,
        lambda_l2=lambda_l2,
        feature_fraction=feature_fraction,
        force_col_wise=True,
        deterministic=True,
        verbosity=-1,
        num_threads=threads,
        seed=seed,
    )
    return lgb.train(params, dataset, num_boost_round=num_boost_round)


def load_frozen(manifest, tree_text):
    """Open a verified frozen v2 model payload."""
    import lightgbm as lgb

    temperature = manifest.get('calibration', {}).get('temperature')
    lo, hi = TEMPERATURE_BOUNDS
    if (manifest.get('model_id') != MODEL_ID
            or manifest.get('features') != list(FEATURES)
            or manifest.get('lightgbm') != lgb.__version__
            or type(tree_text) is not str
            or sha256(tree_text.encode()).hexdigest() != manifest.get('tree_sha256')
            or type(temperature) not in (int, float)
            or not isfinite(temperature)
            or not lo <= float(temperature) <= hi):
        raise ValueError('LEARNED_ORDER_V2_FROZEN_MODEL_MISMATCH')
    model = lgb.Booster(model_str=tree_text)
    if model.feature_name() != list(FEATURES):
        raise ValueError('LEARNED_ORDER_V2_FROZEN_FEATURE_LAYOUT')
    return model, float(temperature)


@dataclass(frozen=True)
class Basis:
    cars: tuple[int, ...]
    logits: np.ndarray
    groups: tuple
    offsets: np.ndarray

    def _conditionals(self, temperature):
        if not isfinite(temperature) or temperature <= 0:
            raise ValueError('LEARNED_ORDER_V2_TEMPERATURE')
        mass = group_softmax(self.logits / temperature, self.offsets)
        return {
            prefix: dict(zip(options, mass[a:b], strict=True))
            for (prefix, options), a, b in zip(
                self.groups, self.offsets[:-1], self.offsets[1:], strict=True
            )
        }

    def winning_mass(self, tickets, temperature):
        conditionals = self._conditionals(temperature)
        index = {car: pos for pos, car in enumerate(self.cars)}
        return fsum(
            conditionals[()][a] * conditionals[a,][b] * conditionals[a, b][c]
            for a, b, c in (tuple(index[car] for car in ticket) for ticket in tickets)
        )

    def joint(self, temperature=1.0):
        p = self._conditionals(temperature)
        trifectas = {
            (self.cars[a], self.cars[b], self.cars[c]): float(
                p[()][a] * p[a,][b] * p[a, b][c]
            )
            for a, b, c in permutations(range(len(self.cars)), 3)
        }
        return JointFinish(self.cars, trifectas, tail=(0.0, 0.0))


def bases(trained, contexts, *, batch_size=64, threads=2):
    for start in range(0, len(contexts), batch_size):
        batch = contexts[start:start + batch_size]
        arrays, descriptions, positions = [], [], [0]
        for race in batch:
            prefixes = [
                prefix for size in range(3)
                for prefix in permutations(range(len(race.cars)), size)
            ]
            groups, ends = [], [0]
            for prefix in prefixes:
                options, array = race.choices(prefix)
                arrays.append(array)
                groups.append((prefix, options))
                ends.append(ends[-1] + len(array))
            descriptions.append((tuple(groups), np.array(ends)))
            positions.append(positions[-1] + ends[-1])
        logits = trained.predict(np.concatenate(arrays), raw_score=True, num_threads=threads)
        for row, (groups, ends), a, b in zip(
            batch, descriptions, positions[:-1], positions[1:], strict=True
        ):
            yield Basis(row.cars, logits[a:b], groups, ends)


def predict(trained, contexts, *, temperature=1.0, threads=2):
    return (basis.joint(temperature) for basis in bases(trained, contexts, threads=threads))


def calibrate_temperature(trained, examples, *, bounds=TEMPERATURE_BOUNDS, threads=2):
    """Fit a continuous temperature scalar on out-of-time calibration examples."""
    items = list(examples)
    if not items:
        raise ValueError('LEARNED_ORDER_V2_NO_CALIBRATION_EXAMPLES')
    cached = list(zip(
        bases(trained, [ctx for ctx, _ in items], threads=threads),
        [winners for _, winners in items],
        strict=True,
    ))

    def mean_nll(temp):
        total = fsum(-log(max(FLOOR, basis.winning_mass(winners, temp))) for basis, winners in cached)
        return total / len(cached)

    grid_losses = {str(temp): mean_nll(temp) for temp in TEMPERATURE_GRID}
    try:
        from scipy.optimize import minimize_scalar

        res = minimize_scalar(mean_nll, bounds=bounds, method='bounded', options={'xatol': 1e-4})
        best_temp = float(res.x)
        best_loss = float(res.fun)
    except ImportError:
        best_temp = min(TEMPERATURE_GRID, key=lambda t: grid_losses[str(t)])
        best_loss = grid_losses[str(best_temp)]

    return {
        'temperature': round(best_temp, 6),
        'best_log_loss': best_loss,
        'races': len(cached),
        'grid_log_loss': grid_losses,
        'bounds': list(bounds),
    }
