"""Conditional order trees v3: 100% odds-independent rider history & line-pair synergy extension.

Extends ``keirin_learned_order_v2`` (keeping v1 and v2 completely unchanged) by adding
strictly chronological, leak-free pre-race rider form and line-partnership history features:
  1. Recent form (last 5 / 15 runs): avg finish rank, win/top2/top3 rate, form trend.
  2. Closing kick & aggression: recent-5 mean agari (last-half-lap time) & field-relative agari,
     recent-5 B (back) & S (standing) mark rates.
  3. Post-incident risk: incident/crash flag within last 3 runs.
  4. Current meeting (今節) form: runs & avg rank at the same venue within the last 1..3 days.
  5. Venue affinity: rider's historical top-2 rate at this specific velodrome.
  6. Line-pair synergy: historical same-line count & 1-2 finish rate between line partners
     (both as static partner features and conditional stage-2/3 interaction with the 1st-place rider).

Strictly odds-independent: odds are NEVER accepted as model inputs.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
from math import isfinite, log1p
from pathlib import Path
import sqlite3
from typing import Any

import lightgbm as lgb
import numpy as np
from scipy.optimize import minimize_scalar

from . import keirin_learned_order_v2 as v2
from . import keirin_nationwide_auto_generator as core
from .keirin_joint_finish import JointFinish

SCHEMA = 'RACE_AI_KEIRIN_LEARNED_ORDER_V3'
MODEL_ID = 'keirin-conditional-order-trees-v3'
NAN = float('nan')

HISTORY_NUMERIC = (
    'hist_runs_log',
    'hist_recent5_avg_rank',
    'hist_recent5_win_rate',
    'hist_recent5_top2_rate',
    'hist_recent5_top3_rate',
    'hist_recent5_agari_mean',
    'hist_recent5_agari_rel_field',
    'hist_recent5_b_rate',
    'hist_recent5_s_rate',
    'hist_recent3_incident_flag',
    'hist_form_trend',
    'hist_meeting_runs',
    'hist_meeting_avg_rank',
    'hist_venue_top2_rate',
    'pair_coop_runs_log',
    'pair_coop_onetwo_rate',
)

BASE = v2.BASE + HISTORY_NUMERIC
CONDITIONAL_V3 = (
    'prev1_form_diff',
    'prev1_agari_diff',
    'pair_with_prev1_coop_rate',
    'follower_chigire_risk',
    'follower_agari_gap_risk',
    'third_in_line_detach_risk',
    'other_line_when_follower_weak',
)
CONDITIONAL = v2.CONDITIONAL + CONDITIONAL_V3
FEATURES = BASE + CONDITIONAL
CATEGORICAL = v2.CATEGORICAL
NUM_ROUNDS = v2.NUM_ROUNDS
TEMPERATURE_BOUNDS = v2.TEMPERATURE_BOUNDS


def _norm_name(name: str | None) -> str:
    if not name:
        return ''
    return ''.join(str(name).split())


def _parse_ymd(ymd: str) -> int:
    """Convert YYYYMMDD string to ordinal day integer for fast meeting-window math."""
    try:
        return datetime.strptime(ymd[:8], '%Y%m%d').toordinal()
    except ValueError:
        return 0


class RiderHistoryIndex:
    """Strictly chronological pre-race rider & line-pair history index (zero same-day leakage).

    Every lookup for a race on ``race_date`` (YYYYMMDD) ONLY reads completed runs with
    ``run_date < race_date`` (strictly earlier calendar days).
    """

    def __init__(self):
        # rider_name -> sorted list of (ymd_str, ordinal, venue_code, rank, agari, has_b, has_s, is_inc)
        self._rider_runs: dict[str, list[tuple[str, int, str, int | None, float | None, int, int, int]]] = {}
        self._rider_dates: dict[str, list[str]] = {}
        # (name_a, name_b) canonical sorted pair -> sorted list of (ymd_str, is_onetwo)
        self._pair_runs: dict[tuple[str, str], list[tuple[str, int]]] = {}
        self._pair_dates: dict[tuple[str, str], list[str]] = {}

    @classmethod
    def build_from_archives(cls, archive_paths: list[Path] | tuple[Path, ...]) -> 'RiderHistoryIndex':
        """Load historical results and line partnerships from one or more SQLite archives."""
        idx = cls()
        # Deduplicate across overlapping archives by (race_date, venue_code, rno, kumiban)
        raw_results: dict[tuple[str, str, int, int], tuple[str, int | None, float | None, int, int, int]] = {}
        raw_lines: dict[tuple[str, str, int, int], int] = {}

        for path in archive_paths:
            con = sqlite3.connect(f'file:{Path(path)}?mode=ro', uri=True)
            try:
                res_rows = con.execute(
                    'SELECT race_date, venue_code, rno, kumiban, racer_name, rank, agari, sb_mark, is_incident '
                    'FROM results'
                ).fetchall()
                for ymd, vcode, rno, car, name, rank, agari, sb, inc in res_rows:
                    if not ymd or not name:
                        continue
                    key = (str(ymd), str(vcode).zfill(2), int(rno), int(car))
                    rname = _norm_name(name)
                    if not rname:
                        continue
                    rk = int(rank) if rank is not None and str(rank).isdigit() else None
                    ag = float(agari) if agari is not None and isfinite(float(agari)) and 8.0 <= float(agari) <= 20.0 else None
                    sb_str = str(sb or '').upper()
                    has_b = 1 if 'B' in sb_str else 0
                    has_s = 1 if 'S' in sb_str else 0
                    is_inc = 1 if inc else 0
                    raw_results[key] = (rname, rk, ag, has_b, has_s, is_inc)

                line_rows = con.execute(
                    'SELECT race_date, venue_code, rno, kumiban, line_no FROM line_predictions'
                ).fetchall()
                for ymd, vcode, rno, car, lno in line_rows:
                    if ymd and lno is not None and int(lno) > 0:
                        raw_lines[(str(ymd), str(vcode).zfill(2), int(rno), int(car))] = int(lno)
            finally:
                con.close()

        # Group by race to populate rider runs and same-line pair synergy
        by_race: dict[tuple[str, str, int], list[tuple[int, str, int | None, float | None, int, int, int]]] = defaultdict(list)
        for (ymd, vcode, rno, car), vals in raw_results.items():
            by_race[(ymd, vcode, rno)].append((car, *vals))

        rider_buckets: dict[str, list] = defaultdict(list)
        pair_buckets: dict[tuple[str, str], list] = defaultdict(list)

        for (ymd, vcode, rno), members in sorted(by_race.items()):
            ord_day = _parse_ymd(ymd)
            by_line: dict[int, list[tuple[str, int | None]]] = defaultdict(list)
            for car, rname, rk, ag, has_b, has_s, is_inc in members:
                rider_buckets[rname].append((ymd, ord_day, vcode, rk, ag, has_b, has_s, is_inc))
                lno = raw_lines.get((ymd, vcode, rno, car))
                if lno is not None:
                    by_line[lno].append((rname, rk))
            for _, line_members in by_line.items():
                if len(line_members) < 2:
                    continue
                for i in range(len(line_members)):
                    n1, r1 = line_members[i]
                    for j in range(i + 1, len(line_members)):
                        n2, r2 = line_members[j]
                        if n1 == n2:
                            continue
                        pair_key = (n1, n2) if n1 < n2 else (n2, n1)
                        is_onetwo = 1 if (r1 in (1, 2) and r2 in (1, 2)) else 0
                        pair_buckets[pair_key].append((ymd, is_onetwo))

        for rname, runs in rider_buckets.items():
            runs.sort(key=lambda x: x[0])
            idx._rider_runs[rname] = runs
            idx._rider_dates[rname] = [x[0] for x in runs]

        for pkey, pruns in pair_buckets.items():
            pruns.sort(key=lambda x: x[0])
            idx._pair_runs[pkey] = pruns
            idx._pair_dates[pkey] = [x[0] for x in pruns]

        return idx

    def rider_features(self, rider_name: str, race_date: str, venue_code: str) -> dict[str, float]:
        """Compute strictly pre-``race_date`` rolling features for one rider."""
        rname = _norm_name(rider_name)
        dates = self._rider_dates.get(rname)
        if not dates:
            return {k: NAN for k in HISTORY_NUMERIC if k.startswith('hist_')}
        cut = bisect_left(dates, race_date)
        if cut == 0:
            return {k: NAN for k in HISTORY_NUMERIC if k.startswith('hist_')}

        prior = self._rider_runs[rname][:cut]
        recent5 = prior[-5:]
        recent15 = prior[-15:]
        recent3 = prior[-3:]

        r5_ranks = [x[3] for x in recent5 if x[3] is not None]
        r15_ranks = [x[3] for x in recent15 if x[3] is not None]
        r5_agari = [x[4] for x in recent5 if x[4] is not None]

        r5_avg_rank = sum(r5_ranks) / len(r5_ranks) if r5_ranks else NAN
        r5_win = sum(1 for r in r5_ranks if r == 1) / len(r5_ranks) if r5_ranks else NAN
        r5_top2 = sum(1 for r in r5_ranks if r <= 2) / len(r5_ranks) if r5_ranks else NAN
        r5_top3 = sum(1 for r in r5_ranks if r <= 3) / len(r5_ranks) if r5_ranks else NAN
        r15_top2 = sum(1 for r in r15_ranks if r <= 2) / len(r15_ranks) if r15_ranks else NAN
        form_trend = (r5_top2 - r15_top2) if (isfinite(r5_top2) and isfinite(r15_top2)) else NAN

        r5_ag_mean = sum(r5_agari) / len(r5_agari) if r5_agari else NAN
        r5_b_rate = sum(x[5] for x in recent5) / len(recent5)
        r5_s_rate = sum(x[6] for x in recent5) / len(recent5)
        r3_inc = 1.0 if any(x[7] for x in recent3) else 0.0

        # Current meeting (今節): same venue within 1..3 days before race_date
        target_ord = _parse_ymd(race_date)
        vcode = str(venue_code).zfill(2)
        meeting_ranks = [
            x[3] for x in reversed(prior[-10:])
            if x[2] == vcode and 1 <= (target_ord - x[1]) <= 3 and x[3] is not None
        ]
        meeting_runs = float(len(meeting_ranks))
        meeting_avg_rank = (sum(meeting_ranks) / len(meeting_ranks)) if meeting_ranks else NAN

        # Venue affinity (all prior runs at same velodrome)
        venue_ranks = [x[3] for x in prior if x[2] == vcode and x[3] is not None]
        venue_top2 = (
            sum(1 for r in venue_ranks if r <= 2) / len(venue_ranks)
            if len(venue_ranks) >= 2 else NAN
        )

        return {
            'hist_runs_log': log1p(len(prior)),
            'hist_recent5_avg_rank': r5_avg_rank,
            'hist_recent5_win_rate': r5_win,
            'hist_recent5_top2_rate': r5_top2,
            'hist_recent5_top3_rate': r5_top3,
            'hist_recent5_agari_mean': r5_ag_mean,
            'hist_recent5_agari_rel_field': NAN,  # filled at race level
            'hist_recent5_b_rate': r5_b_rate,
            'hist_recent5_s_rate': r5_s_rate,
            'hist_recent3_incident_flag': r3_inc,
            'hist_form_trend': form_trend,
            'hist_meeting_runs': meeting_runs,
            'hist_meeting_avg_rank': meeting_avg_rank,
            'hist_venue_top2_rate': venue_top2,
        }

    def pair_synergy(self, name_a: str, name_b: str, race_date: str) -> tuple[int, float]:
        """Return strictly pre-``race_date`` ``(coop_runs, onetwo_rate)`` for a rider pair."""
        na, nb = _norm_name(name_a), _norm_name(name_b)
        if not na or not nb or na == nb:
            return 0, NAN
        pkey = (na, nb) if na < nb else (nb, na)
        dates = self._pair_dates.get(pkey)
        if not dates:
            return 0, NAN
        cut = bisect_left(dates, race_date)
        if cut == 0:
            return 0, NAN
        prior = self._pair_runs[pkey][:cut]
        n = len(prior)
        # Bayesian smoothing toward 0.20 prior with strength 2 to avoid 1/1 overfitting
        rate = (sum(x[1] for x in prior) + 0.4) / (n + 2.0)
        return n, rate

    def enrich_card(
        self,
        v2_card: dict[str, Any],
        *,
        car_to_name: dict[int, str],
    ) -> dict[str, Any]:
        """Return a new v3 card enriched with strictly pre-race rider history & pair synergy."""
        rid = v2_card['race_id']
        race_date = rid[:8]
        venue_code = rid[8:10]
        riders = [dict(r) for r in v2_card['riders']]
        groups = v2_card.get('line_groups')

        # Build direct partner map from line_groups (leader <-> follower)
        partner_of: dict[int, int] = {}
        if groups:
            for g in groups:
                if len(g) >= 2:
                    partner_of[g[0]] = g[1]
                    for idx in range(1, len(g)):
                        partner_of[g[idx]] = g[idx - 1]

        # Compute per-rider history
        agari_vals = []
        per_car_hist: dict[int, dict[str, float]] = {}
        for r in riders:
            car = int(r['car'])
            rname = car_to_name.get(car, '')
            hf = self.rider_features(rname, race_date, venue_code)
            partner_car = partner_of.get(car)
            if partner_car is not None and partner_car in car_to_name:
                pn, prate = self.pair_synergy(rname, car_to_name[partner_car], race_date)
                hf['pair_coop_runs_log'] = log1p(pn) if pn > 0 else 0.0
                hf['pair_coop_onetwo_rate'] = prate
            else:
                hf['pair_coop_runs_log'] = 0.0
                hf['pair_coop_onetwo_rate'] = NAN
            if isfinite(hf['hist_recent5_agari_mean']):
                agari_vals.append(hf['hist_recent5_agari_mean'])
            per_car_hist[car] = hf

        field_agari = (sum(agari_vals) / len(agari_vals)) if agari_vals else NAN
        for r in riders:
            car = int(r['car'])
            hf = per_car_hist[car]
            if isfinite(hf['hist_recent5_agari_mean']) and isfinite(field_agari):
                hf['hist_recent5_agari_rel_field'] = hf['hist_recent5_agari_mean'] - field_agari
            r['history_features'] = hf

        # Pairwise cooperation matrix for conditional stage-2/3 lookup
        pair_coop_matrix: dict[str, float] = {}
        cars_sorted = sorted(int(r['car']) for r in riders)
        for i, c1 in enumerate(cars_sorted):
            n1 = car_to_name.get(c1, '')
            for c2 in cars_sorted[i + 1:]:
                n2 = car_to_name.get(c2, '')
                pn, prate = self.pair_synergy(n1, n2, race_date)
                if pn > 0 and isfinite(prate):
                    pair_coop_matrix[f'{c1}-{c2}'] = prate
                    pair_coop_matrix[f'{c2}-{c1}'] = prate

        return {
            **v2_card,
            'riders': riders,
            'pair_coop_matrix': pair_coop_matrix,
        }


@dataclass(frozen=True)
class ContextV3:
    race_id: str
    cars: tuple[int, ...]
    static: np.ndarray
    lines: tuple[int, ...] | None
    pair_coop: np.ndarray  # (n_cars, n_cars) historical 1-2 rate (NaN if none)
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
        age_idx = BASE.index('age')
        form_idx = BASE.index('hist_recent5_avg_rank')
        agari_idx = BASE.index('hist_recent5_agari_mean')

        # Pre-compute the direct follower's weakness behind prefix[0] (if any)
        prev1_follower_weakness = np.nan
        if len(prefix) >= 1 and self.lines is not None:
            p0 = prefix[0]
            p0_line = self.lines[p0]
            p0_pos = self.static[p0, pos_idx]
            p0_pts = self.static[p0, pts_idx]
            if np.isfinite(p0_pos) and np.isfinite(p0_pts):
                for j in range(len(self.cars)):
                    if j != p0 and self.lines[j] == p0_line and self.static[j, pos_idx] == p0_pos + 1.0:
                        f_pts = self.static[j, pts_idx]
                        f_age = self.static[j, age_idx]
                        if np.isfinite(f_pts):
                            gap = max(0.0, float(p0_pts - f_pts))
                            age_mult = max(0.5, (float(f_age) - 25.0) / 15.0) if np.isfinite(f_age) else 1.0
                            prev1_follower_weakness = gap * age_mult
                        break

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
                    is_direct_f = ((same_line == 1.0) & (pos_diff == 1.0)).astype(np.float32)
                    conditioned[:, 11] = is_direct_f
                    conditioned[:, 12] = ((same_line == 1.0) & (pos_diff == -1.0)).astype(np.float32)
                    conditioned[:, 13] = (
                        (same_line == 0.0) & (data[:, pos_idx] == 1.0)
                    ).astype(np.float32)
                    # Feature 18: follower_chigire_risk (direct follower pts gap x age)
                    pts_gap = np.maximum(0.0, self.static[previous, pts_idx] - data[:, pts_idx])
                    age_factor = np.where(
                        np.isfinite(data[:, age_idx]),
                        np.maximum(0.0, data[:, age_idx] - 30.0) / 10.0,
                        1.0,
                    )
                    conditioned[:, 18] = np.where(is_direct_f == 1.0, pts_gap * age_factor, 0.0).astype(np.float32)
                    # Feature 19: follower_agari_gap_risk (direct follower slower agari vs leader)
                    ag_gap = np.maximum(0.0, data[:, agari_idx] - self.static[previous, agari_idx])
                    conditioned[:, 19] = np.where(is_direct_f == 1.0, ag_gap, 0.0).astype(np.float32)
                    # Feature 21: other_line_when_follower_weak (other-line stalker opportunity)
                    if np.isfinite(prev1_follower_weakness):
                        conditioned[:, 21] = np.where(same_line == 0.0, prev1_follower_weakness, 0.0).astype(np.float32)
            conditioned[:, 5 + place] = data[:, pts_idx] - self.static[previous, pts_idx]
            conditioned[:, 7 + place] = self.static[previous, style_idx]
            conditioned[:, 9 + place] = self.static[previous, pos_idx]
            if place == 0:
                # Stage 2/3 conditional history & pair-synergy vs 1st-place rider
                conditioned[:, 15] = data[:, form_idx] - self.static[previous, form_idx]
                conditioned[:, 16] = data[:, agari_idx] - self.static[previous, agari_idx]
                conditioned[:, 17] = self.pair_coop[list(options), previous]
        if len(prefix) == 2 and self.lines is not None:
            is_sweep = ((conditioned[:, 1] == 1.0) & (conditioned[:, 2] == 1.0)).astype(np.float32)
            conditioned[:, 14] = is_sweep
            # Feature 20: third_in_line_detach_risk (3rd in same line when leader is much stronger / older 3rd rider)
            p0 = prefix[0]
            pts_gap3 = np.maximum(0.0, self.static[p0, pts_idx] - data[:, pts_idx])
            age_f3 = np.where(
                np.isfinite(data[:, age_idx]),
                np.maximum(0.5, (data[:, age_idx] - 25.0) / 15.0),
                1.0,
            )
            # Makuri/Allround winner makes 3rd-in-line detachment more likely than steady Nige
            p0_style = self.static[p0, style_idx]
            makuri_mult = 1.5 if p0_style in (1.0, 3.0) else 0.8
            conditioned[:, 20] = np.where(is_sweep == 1.0, pts_gap3 * age_f3 * makuri_mult, 0.0).astype(np.float32)
        return options, np.column_stack((data, conditioned))


def context(race: dict[str, Any], *, venue_geometry=None) -> ContextV3:
    """Translate v3 enriched card (odds-free) into ContextV3 feature matrix."""
    # Reject any odds field to guarantee strict odds independence
    if 'odds' in race or 'odds_map' in race or 'market_probs' in race:
        raise ValueError('LEARNED_ORDER_V3_ODDS_FORBIDDEN')

    # Strip v3-only keys before passing to v2.context so v2 contract stays strict
    v2_riders = []
    hist_by_car: dict[int, dict[str, float]] = {}
    for r in race['riders']:
        r_copy = {k: val for k, val in r.items() if k != 'history_features'}
        v2_riders.append(r_copy)
        hist_by_car[int(r['car'])] = dict(r.get('history_features') or {})

    v2_card = {
        k: val for k, val in race.items()
        if k != 'pair_coop_matrix'
    }
    v2_card['riders'] = v2_riders
    base_ctx = v2.context(v2_card, venue_geometry=venue_geometry)

    n = len(base_ctx.cars)
    hist_mat = np.full((n, len(HISTORY_NUMERIC)), np.nan, dtype=np.float32)
    for idx, car in enumerate(base_ctx.cars):
        hf = hist_by_car.get(car, {})
        for j, col in enumerate(HISTORY_NUMERIC):
            val = hf.get(col)
            if val is not None and type(val) in (int, float) and isfinite(float(val)):
                hist_mat[idx, j] = float(val)

    pair_mat = np.full((n, n), np.nan, dtype=np.float32)
    raw_pairs = race.get('pair_coop_matrix') or {}
    car_to_idx = {car: i for i, car in enumerate(base_ctx.cars)}
    for k_str, val in raw_pairs.items():
        parts = str(k_str).split('-')
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            c1, c2 = int(parts[0]), int(parts[1])
            if c1 in car_to_idx and c2 in car_to_idx and isfinite(float(val)):
                pair_mat[car_to_idx[c1], car_to_idx[c2]] = float(val)

    static_v3 = np.column_stack((base_ctx.static, hist_mat))
    return ContextV3(
        race_id=base_ctx.race_id,
        cars=base_ctx.cars,
        static=static_v3,
        lines=base_ctx.lines,
        pair_coop=pair_mat,
        meta=dict(base_ctx.meta),
    )


def fit(
    examples,
    *,
    num_rounds=NUM_ROUNDS,
    learning_rate=0.05,
    num_leaves=31,
    min_data_in_leaf=160,
    feature_fraction=0.80,
    l2=8.0,
    threads=2,
):
    """Fit conditional LightGBM order booster on v3 feature matrix (identical objective to v2)."""
    rows, targets, offsets = [], [], [0]
    for ctx, winners in examples:
        place_of = {car: i for i, car in enumerate(ctx.cars)}
        # Accept either a single (c1, c2, c3) tuple or a collection of winning triples (ties)
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        for finish in finish_list:
            if not all(c in place_of for c in finish[:3]):
                continue
            chosen = []
            for winner in finish[:3]:
                options, matrix = ctx.choices(tuple(chosen))
                target = options.index(place_of[winner])
                rows.append(matrix)
                targets.append(target)
                offsets.append(offsets[-1] + len(options))
                chosen.append(place_of[winner])
    x = np.vstack(rows)
    y = np.asarray(targets, dtype=np.int32)
    off = np.asarray(offsets, dtype=np.int32)

    def objective(preds, _data):
        probs = v2.group_softmax(preds, off)
        grad = probs.copy()
        grad[off[:-1] + y] -= 1.0
        hess = np.maximum(probs * (1.0 - probs), 1e-6)
        return grad, hess

    dataset = lgb.Dataset(
        x,
        label=np.zeros(len(x), dtype=np.float32),
        feature_name=list(FEATURES),
        categorical_feature=[FEATURES.index(name) for name in CATEGORICAL],
        free_raw_data=False,
    )
    params = {
        'objective': objective,
        'boosting_type': 'gbdt',
        'learning_rate': learning_rate,
        'num_leaves': num_leaves,
        'min_data_in_leaf': min_data_in_leaf,
        'feature_fraction': feature_fraction,
        'feature_fraction_seed': 20261209,
        'lambda_l2': l2,
        'deterministic': True,
        'force_row_wise': True,
        'num_threads': threads,
        'seed': 20261209,
        'verbose': -1,
    }
    booster = lgb.train(params, dataset, num_boost_round=num_rounds)
    tree_text = booster.model_to_string()
    manifest = {
        'schema': SCHEMA,
        'model_id': MODEL_ID,
        'features': list(FEATURES),
        'categorical': list(CATEGORICAL),
        'num_rounds': num_rounds,
        'learning_rate': learning_rate,
        'num_leaves': num_leaves,
        'min_data_in_leaf': min_data_in_leaf,
        'feature_fraction': feature_fraction,
        'l2': l2,
        'tree_sha256': hashlib.sha256(tree_text.encode('utf-8')).hexdigest(),
        'training_races': len(examples),
        'training_groups': len(targets),
    }
    return booster, manifest, tree_text


def load_frozen(manifest, tree_text):
    if manifest.get('schema') != SCHEMA or manifest.get('model_id') != MODEL_ID:
        raise ValueError('LEARNED_ORDER_V3_MANIFEST_SCHEMA')
    if list(manifest.get('features', [])) != list(FEATURES):
        raise ValueError('LEARNED_ORDER_V3_MANIFEST_FEATURES')
    if hashlib.sha256(tree_text.encode('utf-8')).hexdigest() != manifest.get('tree_sha256'):
        raise ValueError('LEARNED_ORDER_V3_TREE_SHA')
    return lgb.Booster(model_str=tree_text)


def bases(trained, contexts, *, batch_size=64, threads=2):
    return v2.bases(trained, contexts, batch_size=batch_size, threads=threads)


def predict(trained, contexts, *, temperature=1.0, threads=2):
    return v2.predict(trained, contexts, temperature=temperature, threads=threads)


def calibrate_temperature(trained, examples, *, bounds=TEMPERATURE_BOUNDS, threads=2):
    return v2.calibrate_temperature(trained, examples, bounds=bounds, threads=threads)
