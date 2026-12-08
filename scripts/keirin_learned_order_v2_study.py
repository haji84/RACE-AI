"""Fit, calibrate, and paired-compare v1 vs v2 learned order models with S/A/B/C/D filtering.

Designed for GitHub Actions protected runners holding the two pinned private SQLite
archives (``keirin.db`` and ``keirin_2026q4.db``), while also supporting
``--allow-unpinned`` for local synthetic end-to-end tests.

Strict leakage controls:
- Chronological 3-way split identical to v1:
    TRAIN     = 2025-10-01 .. 2026-09-29 (payouts fetched_at < 2026-09-30)
    CALIBRATE = 2026-10-01 .. 2026-10-29 (payouts fetched_at < 2026-10-31)
    EVALUATE  = 2026-11-01 .. 2026-11-22 (frozen predictions written before payout read)
- SQLite read-only mode + column-level authorizer per stage.
- Isotonic calibrators and S/A/B/C/D quantile cutoffs fitted strictly on CALIBRATE.
- Day-level paired bootstrap 95% CI for v2 minus v1 on Hit@K and Log Loss.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import gzip
from hashlib import file_digest, sha256
import json
from math import fsum, log
import os
from pathlib import Path
import random
import re
import sqlite3
from unicodedata import normalize

from race_ai import keirin_dossier_conditions as dossier
from race_ai import keirin_learned_order as learned_v1
from race_ai import keirin_learned_order_v2 as learned_v2
from race_ai import keirin_nationwide_auto_generator as core
from race_ai import keirin_selection_filter as sel_filter
from race_ai.keirin_public_two_source_normalizer import _mark
from scripts.keirin_capture_official_form_history import _private_directory, _save_once

SCHEMA = 'RACE_AI_KEIRIN_LEARNED_ORDER_V2_STUDY_V1'
ARCHIVE_COMMIT = '2a1260fb0940ad11160b56a36f9c24cc4fb2f6d2'
ARCHIVE_SHAS = (
    '1bdad22b9744c9c5563f7bb1af31875170a3e6b7f4b0dd73fba8f98d645d8fc4',
    'd915560877493816b90df8bcd5e7bdef45557f57100b4cd40a3d017cd959334d',
)
TRAIN = ('20251001', '20260929')
CALIBRATE = ('20261001', '20261029')
EVALUATE = ('20261101', '20261122')
TRAIN_RESULTS_BEFORE = '20260930'
CALIBRATION_RESULTS_BEFORE = '20261031'

BASE_CARD_FIELDS = {
    'races': ('race_date', 'venue_code', 'rno', 'is_girls', 'grade', 'race_type'),
    'entries': (
        'race_date', 'venue_code', 'rno', 'kumiban', 'kyu', 'racer_class', 'kyaku_shitsu',
        'forecast_mark', 'keisoku_tokuten', 'recent_win_rate', 'recent_2rentai_rate',
        'recent_3rentai_rate', 'age', 'gear_ratio',
    ),
    'line_predictions': (
        'race_date', 'venue_code', 'rno', 'kumiban', 'line_no',
        'position_in_line', 'line_size', 'role',
    ),
}
OPTIONAL_ENTRY_FIELDS = ('h_count', 'b_count')
SETTLEMENT_FIELDS = {
    'payouts': ('race_date', 'venue_code', 'rno', 'bet_type', 'combination', 'payout', 'fetched_at'),
}
STYLE = {'逃': 'NIGE', '両': 'ALLROUND', '追': 'MARK', '捲': 'MAKURI', '差': 'SASHI'}
TRIFECTA_BUDGETS = (1, 2, 4, 6, 8, 9, 12)
EXACTA_BUDGETS = (1, 2)
FILTER_SERIES = (
    ('trifecta', 2),
    ('trifecta', 4),
    ('trifecta', 6),
    ('trifecta', 8),
    ('trifecta', 12),
    ('exacta', 1),
    ('exacta', 2),
)
MARKETS = {
    'trifecta': (3, '3連単', TRIFECTA_BUDGETS),
    'exacta': (2, '2車単', EXACTA_BUDGETS),
}
FLOOR = 1e-15


def _clock():
    return datetime.now(timezone.utc).isoformat()


def _sha(path: Path):
    with path.open('rb') as raw:
        return file_digest(raw, 'sha256').hexdigest()


def _available_columns(path: Path, table: str):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA query_only=ON')
        return {row[1] for row in db.execute(f'PRAGMA table_info({table})').fetchall()}


def _read(path: Path, fields: dict[str, tuple[str, ...]], window: tuple[str, str]):
    """Expose only declared columns and chronological window to the active stage."""
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA query_only=ON')
        db.set_authorizer(
            lambda action, table, column, *_: sqlite3.SQLITE_OK if (
                action == sqlite3.SQLITE_SELECT
                or (action == sqlite3.SQLITE_READ and column in fields.get(table, ()))
            ) else sqlite3.SQLITE_DENY
        )
        return {
            table: db.execute(
                f'SELECT {",".join(columns)} FROM {table} WHERE race_date BETWEEN ? AND ?',
                window,
            ).fetchall()
            for table, columns in fields.items()
        }


def _rid(row):
    value = str(row['race_date']) + f'{int(row["venue_code"]):02d}{int(row["rno"]):02d}'
    if not core.VENUE.fullmatch(value):
        raise ValueError('LEARNED_V2_STUDY_ARCHIVE_IDENTITY')
    return value


def _group(rows):
    by_race = defaultdict(list)
    for row in rows:
        by_race[_rid(row)].append(row)
    return by_race


def _line_groups(rows, cars, girls):
    """Return ``(line_groups, line_contested)`` without inventing missing lines."""
    if not rows:
        return ([[car] for car in cars], False) if girls else (None, False)
    if len(rows) != len(cars) or {row['kumiban'] for row in rows} != set(cars):
        return None, False
    contested = any('競' in (row['role'] or '') for row in rows)
    if contested:
        return None, True
    groups = defaultdict(list)
    for row in rows:
        if type(row['line_no']) is not int:
            return None, False
        groups[row['line_no']].append(row)
    out = []
    for _, members in sorted(groups.items()):
        if ({row['position_in_line'] for row in members} != set(range(1, len(members) + 1))
                or any(row['line_size'] != len(members) for row in members)):
            return None, False
        out.append([row['kumiban'] for row in sorted(members, key=lambda r: r['position_in_line'])])
    return out, False


def _cards_v1_v2(paths, window, *, venue_geometry=None):
    """Build synchronized v1 and v2 card dicts from the exact same SQLite rows."""
    v1_cards, v2_cards = {}, {}
    for path in paths:
        entry_cols = _available_columns(path, 'entries')
        fields = dict(BASE_CARD_FIELDS)
        present_optional = tuple(col for col in OPTIONAL_ENTRY_FIELDS if col in entry_cols)
        if present_optional:
            fields['entries'] = (*fields['entries'], *present_optional)
        tables = _read(path, fields, window)
        entries, lines = map(_group, (tables['entries'], tables['line_predictions']))
        for race in tables['races']:
            race_id = _rid(race)
            if race_id in v2_cards:
                raise ValueError('LEARNED_V2_STUDY_DUPLICATE_RACE')
            live = [row for row in entries[race_id] if '欠車' not in (row['kyu'] or '')]
            cars = sorted(row['kumiban'] for row in live)
            if not 3 <= len(cars) <= 9 or len(cars) != len(set(cars)) or any(not 1 <= c <= 9 for c in cars):
                v1_cards[race_id] = None
                v2_cards[race_id] = None
                continue
            v1_riders, v2_riders = [], []
            for row in live:
                try:
                    mark = _mark(normalize('NFKC', row['forecast_mark']), len(cars))
                except (TypeError, ValueError):
                    mark = None
                mark_val = mark if type(mark) is int else len(cars) + 1 if mark == 'UNMARKED' else None
                base_rider = dict(
                    car=row['kumiban'],
                    mark_rank=mark_val,
                    points=row['keisoku_tokuten'] or None,
                    win_rate=row['recent_win_rate'],
                    top2_rate=row['recent_2rentai_rate'],
                    top3_rate=row['recent_3rentai_rate'],
                    age=row['age'],
                    gear=row['gear_ratio'],
                    style=STYLE.get(row['kyaku_shitsu']),
                    rider_class=row['racer_class'],
                )
                v1_riders.append(base_rider)
                v2_riders.append(dict(
                    base_rider,
                    h_count=row['h_count'] if 'h_count' in present_optional else None,
                    b_count=row['b_count'] if 'b_count' in present_optional else None,
                ))
            classes = {r['rider_class'] for r in v1_riders}
            competition = (
                'GIRLS' if race['is_girls']
                else 'CHALLENGE' if classes == {'A3'}
                else 'A1_A2' if classes <= {'A1', 'A2'}
                else 'S' if classes <= {'SS', 'S1', 'S2'}
                else 'OTHER'
            )
            grade = {'FI': 'F1', 'FII': 'F2'}.get((race['grade'] or '').upper(), (race['grade'] or '').upper())
            round_stage = dossier.round_stage(race['race_type'])
            groups, contested = _line_groups(lines[race_id], cars, race['is_girls'])
            v1_cards[race_id] = dict(
                race_id=race_id,
                riders=v1_riders,
                line_groups=groups,
                meeting_grade=grade,
                round_stage=round_stage,
                competition=competition,
            )
            v2_cards[race_id] = dict(
                race_id=race_id,
                riders=v2_riders,
                line_groups=groups,
                line_contested=contested,
                meeting_grade=grade,
                round_stage=round_stage,
                competition=competition,
            )
    return dict(sorted(v1_cards.items())), dict(sorted(v2_cards.items()))


def _paid(rows, before):
    settled, conflicts = defaultdict(dict), set()
    for row in rows:
        cutoff = row['fetched_at']
        fetched = cutoff[:10].replace('-', '') if type(cutoff) is str else ''
        expected_width = {'3連単': 3, '2車単': 2}.get(row['bet_type'])
        if (expected_width is None
                or type(row['payout']) is not int
                or row['payout'] <= 0
                or (before is not None and (not re.fullmatch(r'20[0-9]{6}', fetched) or fetched >= before))
                or type(row['combination']) is not str):
            continue
        text = normalize('NFKC', row['combination']).strip()
        if re.fullmatch(r'[1-9]' + r'(-[1-9])' * (expected_width - 1), text):
            ticket = tuple(map(int, text.split('-')))
            if len(set(ticket)) == expected_width:
                key = (_rid(row), row['bet_type'])
                amount = row['payout']
                if settled[key].get(ticket, amount) != amount:
                    conflicts.add(key)
                settled[key][ticket] = amount
    return {key: dict(sorted(values.items())) for key, values in settled.items() if key not in conflicts}


def _settlements(paths, window, *, before=None):
    return _paid((row for path in paths for row in _read(path, SETTLEMENT_FIELDS, window)['payouts']), before)


def _labels(contexts, winners):
    for ctx in contexts:
        tickets = winners.get((ctx.race_id, '3連単'), ())
        if tickets and all(set(ticket) <= set(ctx.cars) for ticket in tickets):
            yield ctx, tickets


def _calibrate_v1(trained, contexts, payouts, *, threads=2):
    examples = list(_labels(contexts, payouts))
    if not examples:
        raise ValueError('LEARNED_V2_STUDY_NO_CALIBRATION_RACES')
    totals = dict.fromkeys(learned_v1.TEMPERATURES, 0.0)
    for basis, (_, winners) in zip(
        learned_v1.bases(trained, [ctx for ctx, _ in examples], threads=threads),
        examples,
        strict=True,
    ):
        for temp in totals:
            totals[temp] -= log(max(FLOOR, basis.winning_mass(winners, temp)))
    losses = {str(k): v / len(examples) for k, v in totals.items()}
    return dict(temperature=min(totals, key=totals.get), races=len(examples), log_loss=losses)


def _fit_filter_policies(v2_cal_joints, v2_cal_contexts, cal_payouts):
    """Fit S/A/B/C/D Isotonic selection policies strictly on the calibration window."""
    policies = {}
    for market, points in FILTER_SERIES:
        _, query, _ = MARKETS[market]
        cal_rows = []
        for ctx, joint in zip(v2_cal_contexts, v2_cal_joints, strict=True):
            actual = cal_payouts.get((ctx.race_id, query))
            if not actual:
                continue
            law = joint.trifectas() if market == 'trifecta' else joint.exactas()
            ranked = sorted(law, key=lambda order: (-law[order], order))
            if len(ranked) < points:
                continue
            hit = any(ticket in actual for ticket in ranked[:points])
            cal_rows.append((joint, ctx.meta, hit))
        if not cal_rows:
            continue
        cfg = sel_filter.FilterConfig(market=market, points=points, prefer_seven_car=True)
        policies[f'{market}_top{points}'] = sel_filter.SelectionFilterPolicy.fit(cal_rows, config=cfg)
    return policies


def _freeze_eval_forecasts(path: Path, v1_contexts, v1_joints, v2_contexts, v2_joints):
    """Persist all evaluation-window predictions before reading evaluation payouts."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'wb') as file:
        with gzip.GzipFile(fileobj=file, mode='wb', mtime=0) as output:
            for c1, j1, c2, j2 in zip(v1_contexts, v1_joints, v2_contexts, v2_joints, strict=True):
                if c1.race_id != c2.race_id:
                    raise ValueError('LEARNED_V2_STUDY_CONTEXT_ALIGNMENT')
                record = {
                    'race_id': c2.race_id,
                    'cars': list(c2.cars),
                    'meta': c2.meta,
                    'distributions': {
                        learned_v1.MODEL_ID: [[*t, p] for t, p in sorted(j1.trifectas().items()) if p > 0],
                        learned_v2.MODEL_ID: [[*t, p] for t, p in sorted(j2.trifectas().items()) if p > 0],
                    },
                }
                output.write(core.canonical(record) + b'\n')
        file.flush()
        os.fsync(file.fileno())
    return _sha(path)


def _day_bootstrap_ci(day_deltas: dict[str, tuple[float, int]], *, samples=2000, seed=20261208):
    """Cluster-bootstrap 95% CI across evaluation days for weighted per-race delta."""
    days = sorted(day_deltas)
    if not days:
        return None
    rng = random.Random(seed)
    n_days = len(days)
    boots = []
    for _ in range(samples):
        chosen = [day_deltas[days[rng.randrange(n_days)]] for _ in range(n_days)]
        denom = sum(count for _, count in chosen)
        if denom > 0:
            boots.append(fsum(total for total, _ in chosen) / denom)
    if not boots:
        return None
    boots.sort()
    return [boots[int(0.025 * len(boots))], boots[min(len(boots) - 1, int(0.975 * len(boots)))]]


def _cases(meta):
    if meta is None:
        return ('all',)
    return (
        'all',
        f"field:{meta['field_size']}",
        f"lines:{'available' if meta['lines_known'] else 'unavailable'}",
        f"sole_nige:{'yes' if meta['is_sole_nige_race'] else 'no'}",
        f"competition:{meta.get('competition') or 'unknown'}",
        f"grade:{meta.get('meeting_grade') or 'unknown'}",
    )


def _measure(path: Path, expected_sha: str, eval_payouts: dict, policies: dict):
    """Score frozen v1 and v2 forecasts against evaluation-window payouts."""
    if _sha(path) != expected_sha:
        raise ValueError('LEARNED_V2_STUDY_TEST_FORECAST_CHANGED')

    from race_ai.keirin_joint_finish import JointFinish

    arms = (learned_v1.MODEL_ID, learned_v2.MODEL_ID)
    totals = defaultdict(Counter)
    day_hit_deltas = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    day_ll_deltas = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    rank_records = defaultdict(list)
    coverage = Counter()

    with gzip.open(path, 'rt') as handle:
        for line in handle:
            row = json.loads(line)
            race_id = row['race_id']
            day = race_id[:8]
            cars = tuple(row['cars'])
            meta = row['meta']
            coverage['evaluated_forecasts'] += 1

            raw_laws = {
                arm: {tuple(item[:3]): float(item[3]) for item in items}
                for arm, items in row['distributions'].items()
            }
            v2_joint = JointFinish(cars, raw_laws[learned_v2.MODEL_ID], tail=(0.0, 0.0))

            for market, (places, query, budgets) in MARKETS.items():
                actual = eval_payouts.get((race_id, query))
                if not actual:
                    continue
                coverage[f'{market}_settled'] += 1

                selections, probs, losses, multi_briers = {}, {}, {}, {}
                for arm in arms:
                    market_mass = defaultdict(float)
                    for order, p in raw_laws[arm].items():
                        market_mass[order[:places]] += p
                    selections[arm] = sorted(market_mass, key=lambda t: (-market_mass[t], t))
                    win_mass = fsum(market_mass.get(t, 0.0) for t in actual)
                    losses[arm] = -log(max(FLOOR, win_mass))
                    multi_briers[arm] = fsum(
                        (p - (1.0 if ticket in actual else 0.0)) ** 2
                        for ticket, p in market_mass.items()
                    )
                    probs[arm] = market_mass

                day_ll_deltas[market][day][0] += losses[learned_v2.MODEL_ID] - losses[learned_v1.MODEL_ID]
                day_ll_deltas[market][day][1] += 1

                for size in budgets:
                    if len(selections[learned_v1.MODEL_ID]) < size or len(selections[learned_v2.MODEL_ID]) < size:
                        continue
                    h1 = int(any(t in actual for t in selections[learned_v1.MODEL_ID][:size]))
                    h2 = int(any(t in actual for t in selections[learned_v2.MODEL_ID][:size]))
                    day_hit_deltas[f'{market}_top{size}'][day][0] += float(h2 - h1)
                    day_hit_deltas[f'{market}_top{size}'][day][1] += 1

                for group in _cases(meta):
                    bucket = totals[f'{group}/{market}']
                    bucket['races'] += 1
                    for arm in arms:
                        bucket[f'{arm}:log_loss_sum'] += losses[arm]
                        bucket[f'{arm}:multiclass_brier_sum'] += multi_briers[arm]
                        for size in budgets:
                            if len(selections[arm]) >= size:
                                hit = int(any(t in actual for t in selections[arm][:size]))
                                bucket[f'{arm}:Hit@{size}'] += hit
                                bucket[f'{arm}:Hit@{size}_n'] += 1

                for size in budgets:
                    series_key = f'{market}_top{size}'
                    policy = policies.get(series_key)
                    if policy is None or len(selections[learned_v2.MODEL_ID]) < size:
                        continue
                    decision = policy.evaluate_race(v2_joint, meta)
                    shortlist_tuples = [tuple(t) for t in decision['shortlist']]
                    hit = any(t in actual for t in shortlist_tuples)
                    payout_yen = sum(actual.get(t, 0) for t in shortlist_tuples)
                    rank_records[series_key].append({
                        'race_id': race_id,
                        'rank': decision['rank'],
                        'raw_set_prob': decision['raw_set_prob'],
                        'calibrated_set_prob': decision['calibrated_set_prob'],
                        'points': size,
                        'hit': hit,
                        'payout_yen': payout_yen,
                        'skip_reasons': decision['skip_reasons'],
                    })

    # Build paired summary
    paired_summary = {}
    for market, (_, _, budgets) in MARKETS.items():
        all_bucket = totals[f'all/{market}']
        n_races = all_bucket['races']
        entry = {
            'races': n_races,
            'v1_mean_log_loss': all_bucket[f'{learned_v1.MODEL_ID}:log_loss_sum'] / n_races if n_races else None,
            'v2_mean_log_loss': all_bucket[f'{learned_v2.MODEL_ID}:log_loss_sum'] / n_races if n_races else None,
            'log_loss_diff_v2_minus_v1': (
                (all_bucket[f'{learned_v2.MODEL_ID}:log_loss_sum']
                 - all_bucket[f'{learned_v1.MODEL_ID}:log_loss_sum']) / n_races
                if n_races else None
            ),
            'log_loss_diff_ci95': _day_bootstrap_ci(
                {d: (v[0], v[1]) for d, v in day_ll_deltas[market].items()}
            ),
            'v1_mean_multiclass_brier': (
                all_bucket[f'{learned_v1.MODEL_ID}:multiclass_brier_sum'] / n_races if n_races else None
            ),
            'v2_mean_multiclass_brier': (
                all_bucket[f'{learned_v2.MODEL_ID}:multiclass_brier_sum'] / n_races if n_races else None
            ),
            'hit_rates': {},
        }
        for size in budgets:
            n1 = all_bucket[f'{learned_v1.MODEL_ID}:Hit@{size}_n']
            n2 = all_bucket[f'{learned_v2.MODEL_ID}:Hit@{size}_n']
            r1 = all_bucket[f'{learned_v1.MODEL_ID}:Hit@{size}'] / n1 if n1 else None
            r2 = all_bucket[f'{learned_v2.MODEL_ID}:Hit@{size}'] / n2 if n2 else None
            entry['hit_rates'][f'Hit@{size}'] = {
                'v1_hits': all_bucket[f'{learned_v1.MODEL_ID}:Hit@{size}'],
                'v2_hits': all_bucket[f'{learned_v2.MODEL_ID}:Hit@{size}'],
                'races': min(n1, n2),
                'v1_rate': r1,
                'v2_rate': r2,
                'diff_v2_minus_v1': (r2 - r1) if (r1 is not None and r2 is not None) else None,
                'diff_ci95': _day_bootstrap_ci(
                    {d: (v[0], v[1]) for d, v in day_hit_deltas[f'{market}_top{size}'].items()}
                ),
            }
        paired_summary[market] = entry

    rank_selection = {
        key: sel_filter.summarize_rank_performance(rows)
        for key, rows in sorted(rank_records.items())
    }
    return {
        'coverage': dict(coverage),
        'v1_vs_v2_paired': paired_summary,
        'breakdown': {k: dict(v) for k, v in sorted(totals.items())},
        'rank_selection': rank_selection,
    }


def run(
    paths,
    root,
    *,
    threads=2,
    allow_unpinned=False,
    train_window=TRAIN,
    calibrate_window=CALIBRATE,
    evaluate_window=EVALUATE,
    train_results_before=TRAIN_RESULTS_BEFORE,
    calibration_results_before=CALIBRATION_RESULTS_BEFORE,
    v1_num_rounds=learned_v1.NUM_ROUNDS,
    v2_num_rounds=learned_v2.NUM_ROUNDS,
    min_data_in_leaf=160,
):
    import lightgbm as lgb

    root = _private_directory(root)
    if (root / 'report-v2.json').exists():
        raise ValueError('LEARNED_V2_STUDY_ALREADY_EXISTS')
    paths = tuple(Path(p) for p in paths)
    shas = tuple(_sha(p) for p in paths)
    if not allow_unpinned and shas != ARCHIVE_SHAS:
        raise ValueError('LEARNED_V2_STUDY_ARCHIVE_PIN')

    venue_geometry = learned_v2.load_venue_geometry()

    # 1. Fit v1 and v2 on identical chronological training window
    v1_train_cards, v2_train_cards = _cards_v1_v2(paths, train_window, venue_geometry=venue_geometry)
    train_payouts = _settlements(paths, train_window, before=train_results_before)

    v1_train_examples = list(_labels(
        (learned_v1.context(c) for c in v1_train_cards.values() if c is not None),
        train_payouts,
    ))
    v2_train_examples = list(_labels(
        (learned_v2.context(c, venue_geometry=venue_geometry) for c in v2_train_cards.values() if c is not None),
        train_payouts,
    ))

    if v1_num_rounds == learned_v1.NUM_ROUNDS and min_data_in_leaf == 160:
        trained_v1 = learned_v1.fit(v1_train_examples, train_through=train_window[1], threads=threads)
    else:
        # Synthetic/custom-budget v1 training using exact v1 features & objective
        v1_features, v1_labels, v1_lengths, v1_weights = [], [], [], []
        for race, winners in v1_train_examples:
            positions = {car: i for i, car in enumerate(race.cars)}
            for outcome in winners:
                order = tuple(positions[car] for car in outcome)
                for stage, winner in enumerate(order):
                    choices, rows = race.choices(order[:stage])
                    v1_features.append(rows)
                    v1_labels.extend(int(i == winner) for i in choices)
                    v1_weights.extend([1.0 / len(winners)] * len(choices))
                    v1_lengths.append(len(choices))
        import numpy as np

        offsets = np.r_[0, np.cumsum(v1_lengths)]
        w = np.asarray(v1_weights, dtype=np.float64)
        ds = lgb.Dataset(
            np.concatenate(v1_features),
            label=v1_labels,
            feature_name=list(learned_v1.FEATURES),
            categorical_feature=list(learned_v1.CATEGORICAL),
        )

        def obj(scores, data):
            p = learned_v1.group_softmax(scores, offsets)
            return (p - data.get_label()) * w, np.maximum(p * (1.0 - p), 1e-6) * w

        trained_v1 = lgb.train(
            dict(
                objective=obj, metric='None', learning_rate=0.05, num_leaves=31,
                min_data_in_leaf=min_data_in_leaf, lambda_l2=4, force_col_wise=True,
                deterministic=True, verbosity=-1, num_threads=threads, seed=20261128,
            ),
            ds,
            num_boost_round=v1_num_rounds,
        )

    trained_v2 = learned_v2.fit(
        v2_train_examples,
        train_through=train_window[1],
        threads=threads,
        num_boost_round=v2_num_rounds,
        min_data_in_leaf=min_data_in_leaf,
    )

    v2_tree_path = root / 'trees-v2.txt'
    _save_once(v2_tree_path, trained_v2.model_to_string().encode())
    trained_v2 = lgb.Booster(model_file=str(v2_tree_path))
    fitted_at = _clock()

    # 2. Calibrate temperatures and S/A/B/C/D Isotonic policies strictly on calibration window
    v1_cal_cards, v2_cal_cards = _cards_v1_v2(paths, calibrate_window, venue_geometry=venue_geometry)
    cal_payouts = _settlements(paths, calibrate_window, before=calibration_results_before)

    v1_cal_contexts = [learned_v1.context(c) for c in v1_cal_cards.values() if c is not None]
    v2_cal_contexts = [
        learned_v2.context(c, venue_geometry=venue_geometry)
        for c in v2_cal_cards.values() if c is not None
    ]
    v1_cal = _calibrate_v1(trained_v1, v1_cal_contexts, cal_payouts, threads=threads)
    v2_cal_examples = list(_labels(v2_cal_contexts, cal_payouts))
    v2_cal = learned_v2.calibrate_temperature(trained_v2, v2_cal_examples, threads=threads)

    v2_cal_joints = list(learned_v2.predict(
        trained_v2, v2_cal_contexts, temperature=v2_cal['temperature'], threads=threads,
    ))
    policies = _fit_filter_policies(v2_cal_joints, v2_cal_contexts, cal_payouts)

    gains = trained_v2.feature_importance(importance_type='gain')
    top_features = sorted(
        (
            {'feature': name, 'gain': float(gain)}
            for name, gain in zip(trained_v2.feature_name(), gains, strict=True)
        ),
        key=lambda row: -row['gain'],
    )[:25]

    manifest_v2 = {
        'model_id': learned_v2.MODEL_ID,
        'archive_commit': ARCHIVE_COMMIT if not allow_unpinned else 'CUSTOM_UNPINNED',
        'archive_sha256': list(shas),
        'features': list(learned_v2.FEATURES),
        'tree_sha256': _sha(v2_tree_path),
        'fit_window': list(train_window),
        'fit_results_before': train_results_before,
        'fit_labels': len(v2_train_examples),
        'fitted_at': fitted_at,
        'calibration_window': list(calibrate_window),
        'calibration_results_before': calibration_results_before,
        'calibration': v2_cal,
        'selection_policies': {k: p.to_dict() for k, p in policies.items()},
        'lightgbm': lgb.__version__,
        'evaluation_window': list(evaluate_window),
        'top_features_by_gain': top_features,
        'frozen_at': _clock(),
    }
    _save_once(root / 'model-v2.json', core.canonical(manifest_v2))

    # 3. Freeze all evaluation-window predictions BEFORE opening evaluation payouts
    v1_eval_cards, v2_eval_cards = _cards_v1_v2(paths, evaluate_window, venue_geometry=venue_geometry)
    eval_ids = sorted(rid for rid in v2_eval_cards if v1_eval_cards.get(rid) is not None and v2_eval_cards.get(rid) is not None)
    v1_eval_contexts = [learned_v1.context(v1_eval_cards[rid]) for rid in eval_ids]
    v2_eval_contexts = [learned_v2.context(v2_eval_cards[rid], venue_geometry=venue_geometry) for rid in eval_ids]

    v1_eval_joints = list(learned_v1.predict(trained_v1, v1_eval_contexts, temperature=v1_cal['temperature']))
    v2_eval_joints = list(learned_v2.predict(
        trained_v2, v2_eval_contexts, temperature=v2_cal['temperature'], threads=threads,
    ))

    eval_path = root / 'test-forecasts-v1-v2.jsonl.gz'
    eval_sha = _freeze_eval_forecasts(eval_path, v1_eval_contexts, v1_eval_joints, v2_eval_contexts, v2_eval_joints)

    # 4. Open evaluation payouts and score frozen forecasts
    eval_payouts = _settlements(paths, evaluate_window)
    measured = _measure(eval_path, eval_sha, eval_payouts, policies)

    report = {
        'schema': SCHEMA,
        'scope': 'RETROSPECTIVE_ARCHIVE_NO_PRE_CUTOFF_ATTESTATION',
        'v1_calibration': v1_cal,
        'v2_model': manifest_v2,
        'test_forecasts_sha256': eval_sha,
        'scored_at': _clock(),
        **measured,
    }
    _save_once(root / 'report-v2.json', core.canonical(report))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archives', nargs='+', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--threads', type=int, default=2)
    parser.add_argument('--allow-unpinned', action='store_true')
    args = parser.parse_args(argv)
    os.umask(0o077)
    result = run(args.archives, args.private_root, threads=args.threads, allow_unpinned=args.allow_unpinned)
    print(json.dumps({
        'private_root': str(args.private_root),
        'coverage': result['coverage'],
        'v1_vs_v2_paired': result['v1_vs_v2_paired'],
        'rank_selection_trifecta_top6': result['rank_selection'].get('trifecta_top6'),
        'rank_selection_trifecta_top8': result['rank_selection'].get('trifecta_top8'),
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
