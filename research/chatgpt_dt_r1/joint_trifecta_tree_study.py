"""Study one independent joint LightGBM law on the existing development archive."""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from functools import lru_cache
from hashlib import sha256
from itertools import permutations
import json
from pathlib import Path
import signal
import sqlite3
from time import monotonic

import numpy as np
from scipy.optimize import minimize_scalar
from scipy.special import logsumexp

from scripts import keirin_dt_r1_future_shadow as frozen_source

from . import order_only_future_candidate
from .archive_line_order_only_study import build_history, mask_roles
from .boosted_first_study import _features, week_groups
from .data import PINNED_SOURCE_SHA256, REQUIRED_COLUMNS, SOURCE_COMMIT, _canonical, _key, _normalize, _verify_file
from .features import FEATURE_NAMES
from .frozen_followup import blind_target, check
from .historical_replay import digest_file
from .history_mix_study import METRICS, PROPER_METRICS, RANK_METRICS, _score, exacta_marginal, paired_difference
from .model import MODEL_ID, PAIR_NAMES, pair_features
from .pipeline import _result_key, write_private_json
from .policy import digest


PREREGISTRATION = 7287746920
PERIODS = dict(fit=('2026-03-01', '2026-04-30'), calibrate=('2026-05-01', '2026-05-31'),
               june=('2026-06-01', '2026-06-30'), july=('2026-07-01', '2026-07-31'))
ARCHIVE_RANGE = ('2026-02-22', '2026-07-31')
PEERS = ('frozen_462', 'frozen_106', 'joint_tree')
EXPECTED_COMMON = dict(fit=4565, calibrate=2292, june=2244, july=2393)
RIDERS = ('points_relative', 'points_missing', 'line_leader', 'line_size_fraction', 'history_form_last5',
          'history_count_last5', 'history_half_lap_mean', 'history_half_lap_missing')
RELATIONS = ('same_line', 'selected_predecessor', 'selected_successor')
PAIRS = ((1, 0), (2, 0), (2, 1))
COLUMNS = tuple(f'place{place}_{feature}' for place in range(1, 4) for feature in RIDERS) + tuple(
    f'pair_{later + 1}_{earlier + 1}_{feature}' for later, earlier in PAIRS for feature in RELATIONS) + ('starter_count',)
RIDER_INDICES = [FEATURE_NAMES.index(name) for name in RIDERS]
PAIR_INDICES = [PAIR_NAMES.index(name) for name in RELATIONS]
TREE = dict(learning_rate=.04, max_depth=5, num_leaves=31, min_data_in_leaf=200, lambda_l2=12., max_bin=63,
            num_threads=1, deterministic=True, force_col_wise=True, seed=462, verbosity=-1)
ROUNDS, MAX_SECONDS = 100, 420


def _development_archive(archive, *, day_range=ARCHIVE_RANGE, expected=PINNED_SOURCE_SHA256):
    """Reuse the pinned normalization without changing the frozen inference files."""
    try:
        first, last = map(date.fromisoformat, day_range)
        if [first.isoformat(), last.isoformat()] != list(day_range) or first > last:
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError('JOINT_ARCHIVE_DAY_RANGE') from None
    path, source_hash, size = _verify_file(archive, expected)
    bounds = first.strftime('%Y%m%d'), last.strftime('%Y%m%d')
    predicate = ' WHERE race_date BETWEEN ? AND ?'
    counts, grouped = {}, {}
    with sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA trusted_schema=OFF')
        check([tuple(row) for row in db.execute('PRAGMA quick_check')] == [('ok',)], 'JOINT_ARCHIVE_INTEGRITY')
        for table, required in REQUIRED_COLUMNS.items():
            kind = db.execute('SELECT type FROM sqlite_master WHERE name=?', (table,)).fetchone()
            cols = {row[1] for row in db.execute('PRAGMA table_info(' + table + ')')}
            check(kind is not None and kind[0] == 'table' and required <= cols, 'JOINT_ARCHIVE_SCHEMA')
        for table in ('entries', 'line_predictions', 'results'):
            by_race = defaultdict(list)
            for item in db.execute('SELECT * FROM ' + table + predicate, bounds):
                by_race[_key(item)].append(dict(item))
            grouped[table] = by_race
            counts[table] = sum(map(len, by_race.values()))
        rows = [_normalize(dict(race), *(grouped[table].get(_key(race), []) for table in
                          ('entries', 'line_predictions', 'results')), source_hash)
                for race in db.execute('SELECT * FROM races' + predicate + ' ORDER BY race_date,venue_code,rno', bounds)]
    rows.sort(key=lambda row: (row['day'], row['race_id']))
    counts['races'] = len(rows)
    check(not any(row['day'] < day_range[0] or row['day'] > day_range[1] for row in rows)
          and len({row['race_id'] for row in rows}) == len(rows), 'JOINT_ARCHIVE_SCOPE_OR_DUPLICATE')
    manifest = dict(schema='CHAT_DT_R1_COMMON_ARCHIVE_SOURCES_V1', cohort='retrospective',
                    sources=[dict(file=path.name, sha256=source_hash, bytes=size)],
                    raw_result_bytes_included_in_source_hash=True, model_features_included=False,
                    pre_cutoff_attestation=False, query_day_range=list(day_range))
    return rows, dict(dataset_sha256=sha256(_canonical(manifest)).hexdigest(), query_rows=counts)


@lru_cache(maxsize=7)
def _ticket_positions(n):
    return np.asarray(list(permutations(range(n), 3)), dtype=np.intp)


def joint_design(card):
    """Enumerate all ordered triples; car numbers index riders only."""
    cars = np.asarray([rider['car'] for rider in card['riders']])
    values = np.asarray(card['features'])
    n = len(cars)
    check(3 <= n <= 9 and len(set(cars)) == n and tuple(card['feature_names']) == FEATURE_NAMES
          and values.shape == (n, len(FEATURE_NAMES)), 'JOINT_CARD_INVALID')
    positions = np.argsort(cars)[_ticket_positions(n)]
    triples = tuple(map(tuple, cars[positions].tolist()))
    pairs = pair_features(card)[:, :, PAIR_INDICES]
    columns = [values[:, RIDER_INDICES][positions].reshape(len(positions), -1)]
    columns.extend(pairs[positions[:, later], positions[:, earlier], :] for later, earlier in PAIRS)
    columns.append(np.full((len(positions), 1), n))
    matrix = np.column_stack(columns).astype(np.float32)
    check(matrix.shape == (n * (n - 1) * (n - 2), len(COLUMNS)) and np.isfinite(matrix).all(),
          'JOINT_TICKET_FEATURES_INVALID')
    return triples, matrix


def joint_law(tickets, raw_scores, temperature):
    values = np.asarray(raw_scores, dtype=float)
    check(values.shape == (len(tickets),) and values.size > 0 and np.isfinite(values).all()
          and .5 <= temperature <= 3., 'JOINT_LOGITS_INVALID')
    logits = values / temperature
    return dict(zip(tickets, np.exp(logits - logsumexp(logits)).tolist(), strict=True))


def _days(records, period):
    for day, rows, earlier in week_groups(records, *PERIODS[period]):
        history = build_history(earlier)
        masked = [mask_roles(row) for row in rows]
        cards = [history.transform(blind_target(row)) for row in masked]
        yield day, rows, masked, cards, history


def _eligible(card):
    return card['feature_status'] == 'READY' and len(card['riders']) >= 3


def _fit(records):
    import lightgbm
    from .winner_residual_study import _group_objective

    check(lightgbm.__version__ == '4.6.0', 'JOINT_LIGHTGBM_VERSION')
    frames, labels, sizes = [], [], []
    for _, rows, _, cards, _ in _days(records, 'fit'):
        for raw, card in zip(rows, cards, strict=True):
            truth = _result_key(raw)
            if truth is None or not _eligible(card):
                continue
            tickets, matrix = joint_design(card)
            label = np.zeros(len(tickets), dtype=np.float32)
            label[tickets.index(truth)] = 1.
            labels.append(label)
            frames.append(matrix)
            sizes.append(len(tickets))
    check(len(sizes) == EXPECTED_COMMON['fit'], 'JOINT_FIT_DENOMINATOR')
    sizes = np.asarray(sizes)
    starts = np.r_[0, np.cumsum(sizes)[:-1]]
    labels = np.concatenate(labels)
    check(np.all(np.add.reduceat(labels, starts) == 1.), 'JOINT_ONE_LABEL_PER_RACE')
    data = lightgbm.Dataset(np.concatenate(frames), label=labels, feature_name=list(COLUMNS))
    frames.clear()
    offsets = np.zeros(len(labels), dtype=np.float32)

    def objective(raw_scores, dataset):
        return _group_objective(raw_scores, dataset.get_label(), offsets, starts, sizes)

    fitted = lightgbm.train(dict(TREE, objective=objective), data, num_boost_round=ROUNDS)
    check(fitted.current_iteration() == ROUNDS, 'JOINT_TREE_COUNT')
    return fitted, dict(races=len(sizes), ticket_rows=len(labels), trees=fitted.current_iteration())


def _predict_day(cards, fitted):
    selected = {i: joint_design(card) for i, card in enumerate(cards) if _eligible(card)}
    if not selected:
        return {}
    ticket_rows = [matrix for _, matrix in selected.values()]
    boundaries = np.cumsum([len(matrix) for matrix in ticket_rows])[:-1]
    raw = fitted.predict(np.concatenate(ticket_rows), raw_score=True, num_threads=1)
    scores = np.split(raw, boundaries)
    return {i: (tickets, raw_scores) for (i, (tickets, _)), raw_scores in zip(selected.items(), scores, strict=True)}


def _calibrate(records, fitted, *, fixed_temperature=None):
    samples = []
    for _, rows, _, cards, _ in _days(records, 'calibrate'):
        forecasts = _predict_day(cards, fitted)
        for i, (tickets, raw_scores) in forecasts.items():
            truth = _result_key(rows[i])
            if truth is not None:
                samples.append((raw_scores, tickets.index(truth)))
    check(len(samples) == EXPECTED_COMMON['calibrate'], 'JOINT_CALIBRATION_DENOMINATOR')

    def loss(temperature):
        return float(np.mean([logsumexp(scores / temperature) - scores[index] / temperature
                              for scores, index in samples]))

    if fixed_temperature is None:
        optimum = minimize_scalar(loss, bounds=(.5, 3.), method='bounded', options=dict(xatol=1e-5))
        check(optimum.success and np.isfinite(optimum.fun), 'JOINT_TEMPERATURE_FIT')
        fixed_temperature = float(optimum.x)
    check(.5 <= fixed_temperature <= 3., 'JOINT_TEMPERATURE_BINDING')
    return dict(races=len(samples), temperature=fixed_temperature,
                tri_log_loss_before=loss(1.), tri_log_loss_after=loss(fixed_temperature))


def _control_law(model, row):
    return {tuple(ticket['cars']): ticket['probability'] for ticket in model.distribution(row)['trifectas']}


def _favorite(probabilities):
    return min(probabilities, key=lambda ticket: (-probabilities[ticket], ticket))


def _evaluate(records, period, fitted, temperature, frozen, ordered, venues, at):
    days, coverage = {}, Counter()
    prefix_hits = 0
    as_of = at.isoformat()
    for day, rows, masked, cards, history in _days(records, period):
        predictions = _predict_day(cards, fitted)
        frozen_cards = _features([masked[i] for i in predictions], history, frozen, venues, as_of)
        laws = {i: (_control_law(frozen, wide), _control_law(ordered, cards[i]), joint_law(*item, temperature))
                for (i, item), wide in zip(predictions.items(), frozen_cards, strict=True)}
        coverage.update(registered=len(rows), three_way_input_ready=len(laws))
        daily = {arm: Counter() for arm in PEERS}
        for i, row in enumerate(rows):
            truth = _result_key(row)
            if truth is None:
                coverage['result_held'] += 1
                continue
            if i not in laws:
                coverage['input_held'] += 1
                continue
            coverage['common'] += 1
            frozen_law, order_law, candidate_law = laws[i]
            check(frozen_law.keys() == order_law.keys() == candidate_law.keys(), 'JOINT_COMMON_TICKET_SUPPORT')
            for arm, law in zip(PEERS, laws[i], strict=True):
                daily[arm].update(_score(law, truth))
                daily[arm]['n'] += 1
            prefix = _favorite(exacta_marginal(order_law))
            prefix_hits += truth == _favorite({ticket: mass for ticket, mass in order_law.items() if ticket[:2] == prefix})
            base_first, candidate_first = map(_favorite, (order_law, candidate_law))
            changed = base_first != candidate_first
            coverage.update(first_changed_vs_106=changed, gained_vs_106=changed and candidate_first == truth,
                            lost_vs_106=changed and base_first == truth)
        if daily['joint_tree']['n']:
            days[day.isoformat()] = daily
    n = coverage['common']
    check(n == EXPECTED_COMMON[period] and n + coverage['result_held'] + coverage['input_held'] == coverage['registered'],
          'JOINT_EVALUATION_DENOMINATOR')
    metrics = {}
    for arm in PEERS:
        totals = sum((day[arm] for day in days.values()), Counter())
        check(totals['n'] == n, 'JOINT_MATCHED_DENOMINATOR')
        metrics[arm] = dict(hits={key: totals[key] for key in RANK_METRICS},
                            proper={key: totals[key] / n for key in PROPER_METRICS})
    trial, peer = metrics['joint_tree'], metrics['frozen_106']
    gate = dict(
        trifecta_one=trial['hits']['tri1'] > max(prefix_hits, *(metrics[arm]['hits']['tri1'] for arm in PEERS[:2])),
        exacta_one=trial['hits']['ex1'] >= max(metrics[arm]['hits']['ex1'] for arm in PEERS[:2]),
        proper=all(trial['proper'][name] <= peer['proper'][name] + 1e-12 for name in PROPER_METRICS),
    )
    return dict(coverage=dict(coverage), metrics=metrics, frozen_106_exacta_first_trifecta_one=prefix_hits,
                paired_difference={arm: paired_difference(days, 'joint_tree', arm, metrics=METRICS)
                                   for arm in PEERS[:2]},
                gate=gate, gate_passed=all(gate.values()))


def _model_artifact(tree, temperature, dataset):
    return dict(schema='dt-r1-joint-trifecta-tree-research-v1', model_id=MODEL_ID, tree=tree,
                settings=TREE, rounds=ROUNDS, temperature=temperature, features=list(COLUMNS),
                fit_period=list(PERIODS['fit']), calibration_period=list(PERIODS['calibrate']),
                dataset_sha256=dataset, preregistration_issue_comment=PREREGISTRATION)


def _resume_fitted(path, expected_file_sha, dataset):
    import lightgbm
    from .runtime import _private_path

    path = _private_path(path)
    check(digest_file(path) == expected_file_sha and lightgbm.__version__ == '4.6.0', 'JOINT_RESUME_FILE_OR_RUNTIME')
    saved = json.loads(path.read_bytes())
    timestamp = datetime.fromisoformat(saved['frozen_at'])
    model_hash = saved['model_sha256']
    artifact = _model_artifact(saved['tree'], saved['temperature'], dataset)
    check(timestamp.tzinfo is not None and timestamp <= datetime.now(timezone.utc)
          and saved == dict(artifact, frozen_at=saved['frozen_at'], model_sha256=model_hash)
          and digest(artifact) == model_hash, 'JOINT_RESUME_ARTIFACT_BINDING')
    fitted = lightgbm.Booster(model_str=artifact['tree'])
    check(fitted.current_iteration() == ROUNDS and fitted.feature_name() == list(COLUMNS), 'JOINT_RESUME_TREE_SCHEMA')
    ticket_rows = fitted.dump_model()['tree_info'][0]['tree_structure']['internal_count']
    check(type(ticket_rows) is int and 6 * EXPECTED_COMMON['fit'] <= ticket_rows <= 504 * EXPECTED_COMMON['fit'],
          'JOINT_RESUME_TRAINING_SIZE')
    return fitted, artifact, timestamp, dict(races=EXPECTED_COMMON['fit'], ticket_rows=ticket_rows, trees=ROUNDS)


def run(repo, archive, output, *, resume_path=None, resume_sha=None):
    started = monotonic()
    check(archive.name == 'keirin.db', 'JOINT_ARCHIVE_NAME')
    # Check both exact inference packages before fitting anything new.
    frozen, venues = frozen_source.load_frozen(repo)
    order = order_only_future_candidate.load_frozen(repo)
    records, audit = _development_archive(archive)
    if resume_path is None:
        trained, train = _fit(records)
        calibration = _calibrate(records, trained)
        artifact = _model_artifact(trained.model_to_string(), calibration['temperature'], audit['dataset_sha256'])
        frozen_at = datetime.now(timezone.utc)
        frozen_artifact = write_private_json(output / 'fitted-model.json', dict(
            artifact, model_sha256=digest(artifact), frozen_at=frozen_at.isoformat()))
    else:
        trained, artifact, frozen_at, train = _resume_fitted(resume_path, resume_sha, audit['dataset_sha256'])
        calibration = _calibrate(records, trained, fixed_temperature=artifact['temperature'])
        frozen_artifact = resume_path
    model_hash = digest(artifact)
    print(f'Candidate frozen and calibrated on {calibration["races"]} races; beginning the two fixed comparisons.',
          flush=True)
    results = {name: _evaluate(records, name, trained, calibration['temperature'], frozen, order, venues, frozen_at)
               for name in ('june', 'july')}
    return dict(schema='DT_R1_JOINT_TRIFECTA_TREE_STUDY_V1', model_id=MODEL_ID,
                preregistration_issue_comment=PREREGISTRATION, source_commit=SOURCE_COMMIT,
                archive_sha256=PINNED_SOURCE_SHA256[archive.name], dataset_sha256=audit['dataset_sha256'],
                archive_query_days=ARCHIVE_RANGE, archive_query_rows=audit['query_rows'], model_sha256=model_hash,
                frozen_file_sha256=digest_file(frozen_artifact), resumed_frozen_fit=resume_path is not None,
                frozen_at=frozen_at.isoformat(), controls=dict(frozen_462=frozen_source.MODEL_SHA,
                    frozen_106=order_only_future_candidate.MODEL_SHA), code_sha256=digest_file(Path(__file__)),
                feature_names=COLUMNS, periods=PERIODS, prior_jst_days=7, training=train, calibration=calibration,
                development=results, continued=all(row['gate_passed'] for row in results.values()),
                official_registration_and_precutoff_verified=False, production_promoted=False,
                elapsed_seconds=round(monotonic() - started, 6))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('private_output', type=Path)
    parser.add_argument('--repo', type=Path, default=Path.cwd())
    parser.add_argument('--resume-fitted', type=Path)
    parser.add_argument('--resume-file-sha256')
    args = parser.parse_args()
    if bool(args.resume_fitted) != bool(args.resume_file_sha256):
        parser.error('--resume-fitted and --resume-file-sha256 must be supplied together')
    signal.alarm(MAX_SECONDS)
    try:
        report = run(args.repo, args.archive, args.private_output,
                     resume_path=args.resume_fitted, resume_sha=args.resume_file_sha256)
        write_private_json(args.private_output / 'aggregate.json', report)
    finally:
        signal.alarm(0)
    print({name: row['coverage'] for name, row in report['development'].items()}, flush=True)


if __name__ == '__main__':
    main()
