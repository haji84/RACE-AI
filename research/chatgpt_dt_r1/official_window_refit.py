"""Refit the DT-R1 ranker using the fields available from ordinary official history."""
from argparse import ArgumentParser
from collections import Counter, deque
from contextlib import closing
from datetime import date, timedelta
from hashlib import sha256
from itertools import groupby
import json
from pathlib import Path
from subprocess import check_output
from time import monotonic

import numpy as np

from scripts.keirin_dt_r1_future_shadow import MODEL_SHA, load_frozen

from .data import PINNED_SOURCE_SHA256, SOURCE_COMMIT, _key, _normalize, _outcomes, _verify_file, input_digest
from .features import FeatureBuilder, _bind_feature_input, _history_key
from .frozen_followup import check
from .history_mix_study import PROPER_METRICS, paired_difference
from .history_window_study import history_projection, prior_builder
from .model import RankModel, fit_ranker, fit_temperature
from .official_history import LOOKBACK_DAYS
from .pipeline import _result_key, write_private_json
from .recent_venue_form import feature_inputs, summarize
from .shared_line_scenarios import archive_reader, dated_rows, indexed_rows, rank_choices, score_market, joint_from_choices


PERIODS = {'fit': ('2026-01-01', '2026-06-30'), 'calibrate': ('2026-07-01', '2026-07-31'),
           'score': ('2026-08-01', '2026-08-31')}
MODEL_ARMS = ('refit_no_history', 'refit_window')
ARMS = ('frozen_no_history', 'frozen_window', *MODEL_ARMS)
RIDGE = .01
ITERATIONS = 160
FIT_FILE = 'fitted-models.json'
SCHEMA = 'DT_R1_OFFICIAL_WINDOW_REFIT_V1'
EXPECTED_CENSUS = {'fit': 13664, 'calibrate': 2416, 'score': 2350}


def official_style_history(row):
    # This duplicates the observed fields and roster requirements, not the
    # official archive's identities, source clocks, revisions or refund proof.
    identity_keys = [_history_key(rider) for rider in row['riders']]
    if any(key is None for key in identity_keys) or len(set(identity_keys)) != len(identity_keys):
        return None
    projected = history_projection(row)
    if projected is None or sum(type(result['rank']) is int for result in projected['result_rows']) < 3:
        return None
    return dict(projected, riders=[dict(rider, rider_class=None) for rider in projected['riders']])


def official_style_card(row):
    riders = []
    for rider in row['riders']:
        age, style = rider['age'], rider['style']
        win, top2, top3 = (rider[key] for key in ('win_rate', 'top2_rate', 'top3_rate'))
        top2 = top2 if win is not None and top2 is not None and top2 >= win else None
        top3 = top3 if win is not None and top3 is not None and top3 >= win else None
        if top2 is not None and top3 is not None and top2 > top3:
            top2 = top3 = None
        masked = dict(rider, published_line_role=None, gear_ratio=None,
                      age=age if age is not None and 18 <= age <= 80 else None,
                      style=style if style in ('NIGE', 'RYO', 'OI') else 'UNKNOWN',
                      top2_rate=top2, top3_rate=top3)
        masked['missing_fields'] = [key for key in
            ('competition_points', 'age', 'gear_ratio', 'win_rate', 'top2_rate', 'top3_rate') if masked[key] is None]
        riders.append(masked)
    card = dict(row, riders=riders)
    card['input_sha256'] = input_digest(card)
    return card


def target_hold(row):
    riders = row['riders']
    identities = [_history_key(rider) for rider in riders]
    if not row['field_supported'] or not 5 <= len(riders) <= 9 or any(key is None for key in identities) or (
            len(set(identities)) != len(riders)):
        return 'held_roster'
    if row['lines_applicable'] and not row['lines_known']:
        return 'held_line'
    if any(rider['competition_points'] is None or rider['win_rate'] is None for rider in riders):
        return 'held_profile'
    return None


def archive_days(archive, start, end, geometry, *, make_forecasts=None):
    path, source_sha = archive
    warmup = start - timedelta(days=LOOKBACK_DAYS)
    start_sql, end_sql = warmup.strftime('%Y%m%d'), end.strftime('%Y%m%d')
    dates = (start_sql, end_sql)
    with closing(archive_reader(path, ('races', 'entries', 'line_predictions'))) as db:
        entries = indexed_rows(db, 'entries', dates)
        lines = indexed_rows(db, 'line_predictions', dates)
        races = sorted(map(dict, dated_rows(db, 'races', dates, columns=
            'race_date, venue_code, rno, race_type, grade, fetched_at')), key=_key)
    check(races and str(races[0]['race_date']) == start_sql and str(races[-1]['race_date']) == end_sql,
          'OFFICIAL_WINDOW_ARCHIVE_RANGE')
    cold = FeatureBuilder()
    previous = deque()
    for encoded, rows in groupby(races, key=lambda row: str(row['race_date'])):
        records = []
        for race in rows:
            key = _key(race)
            raw = _normalize(race, entries[key], lines[key], [], source_sha)
            records.append((key, official_style_card(raw)))
        day = date.fromisoformat(records[0][1]['day'])
        check(len(records) == len({raw['race_id'] for _, raw in records}), 'OFFICIAL_WINDOW_DUPLICATE_CARD')
        while previous and (day - previous[0][0]).days > LOOKBACK_DAYS:
            previous.popleft()
        pre_result = {}
        holds = {}
        if day >= start:
            historic = prior_builder(previous, day, LOOKBACK_DAYS)
            for key, row in records:
                holds[key] = target_hold(row)
                if holds[key] is not None:
                    continue
                arms = (feature_inputs(cold, row, geometry), feature_inputs(historic, row, geometry))
                check((arms[0] is None) == (arms[1] is None), 'OFFICIAL_WINDOW_FEATURE_HOLD_MISMATCH')
                check(arms[1] is not None, 'OFFICIAL_WINDOW_SUPPORTED_CARD_UNREADY')
                pre_result[key] = (arms, make_forecasts(arms) if make_forecasts is not None else None)
        # A separate connection can open results only after this date's
        # feature frames and, for evaluation, every predicted law are ready.
        with closing(archive_reader(path, ('results',))) as db:
            result_rows = indexed_rows(db, 'results', (encoded, encoded))
        labeled, prior = [], []
        for key, row in records:
            finished = dict(row, **_outcomes(result_rows[key], {rider['car'] for rider in row['riders']}))
            projected = official_style_history(finished)
            if projected is not None:
                prior.append(projected)
            if day >= start:
                labeled.append((finished, pre_result.get(key), holds[key]))
        previous.append((day, prior))
        if day >= start:
            yield day.isoformat(), labeled


def matched_cases(rows, counts):
    for row, both, reason in rows:
        counts['registered'] += 1
        if both is None:
            counts['input_held'] += 1
            counts[reason] += 1
            continue
        counts['predicted'] += 1
        key = _result_key(row)
        if key is None:
            counts['result_held'] += 1
            continue
        counts['common'] += 1
        warm = both[0][1]
        evidence = warm['history_evidence']['rider_evidence'].values()
        numeric = [item['numeric_finishes'] for item in evidence]
        counts['riders'] += len(numeric)
        counts['riders_with_prior_finishes'] += sum(value > 0 for value in numeric)
        counts['races_with_prior_finishes'] += int(any(numeric))
        counts['prior_finish_exposures'] += sum(numeric)
        yield row, tuple(key), both


def validate_counts(phase, counts):
    check(counts['registered'] == EXPECTED_CENSUS[phase] and counts['common'] > 0 and
          counts['registered'] == counts['predicted'] + counts['input_held'] and
          counts['predicted'] == counts['common'] + counts['result_held'] and
          counts['input_held'] == sum(counts[reason] for reason in ('held_roster', 'held_line', 'held_profile')),
          'OFFICIAL_WINDOW_COUNTS')


def reduce_row(row, names, selected):
    # Same input receipt contract after projecting to the compact fit coordinates.
    return _bind_feature_input(dict(row, feature_names=names, features=row['features'][:, selected]))


def expand_model(compact, names, selected):
    indices = np.asarray(selected, dtype=int)
    model = RankModel.zero(names)
    model.mean[indices] = compact.mean
    model.scale[indices] = compact.scale
    model.weights[:, indices] = compact.weights
    model.pair_weights = compact.pair_weights.copy()
    model.temperature = compact.temperature
    included = np.zeros(len(names), dtype=bool)
    included[indices] = compact.fit_meta['feature_mask']
    model.fit_meta = dict(compact.fit_meta, feature_mask=included.tolist(),
                          supervised_coordinates=list(compact.feature_names))
    return model


def model_training(fit_rows, tune_rows, frozen):
    names = frozen.feature_names
    varied = np.zeros(len(names), dtype=bool)
    for row in fit_rows:
        varied |= np.any(row['features'] != row['features'][0], axis=0)
    keep = np.flatnonzero(varied & np.asarray(frozen.fit_meta['feature_mask'], dtype=bool))
    selected_names = tuple(names[i] for i in keep)
    compact_fit = [reduce_row(row, selected_names, keep) for row in fit_rows]
    compact_tune = [reduce_row(row, selected_names, keep) for row in tune_rows]
    begin, end = PERIODS['calibrate']
    model = fit_ranker(compact_fit, before=begin, ridge=RIDGE, use_pairs=True, max_iter=ITERATIONS)
    mapped = fit_temperature(model, compact_tune, start_day=begin, end_day=end)
    mapped.fit_meta['projection'] = 'retrospective_same_fields_as_ordinary_official_history'
    mapped.fit_meta['feature_digest_required'] = True
    return expand_model(mapped, names, keep)


def contract(repo):
    return dict(schema=SCHEMA, code_sha=check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip(),
                model_sha256=MODEL_SHA, source_commit=SOURCE_COMMIT, archive_sha256=PINNED_SOURCE_SHA256['keirin.db'],
                dates={name: list(days) for name, days in PERIODS.items()},
                history_days=LOOKBACK_DAYS, ridge=RIDGE, iterations=ITERATIONS, expected_census=EXPECTED_CENSUS)


def train(repo, archive, output):
    start = monotonic()
    frozen, geometry = load_frozen(repo)
    fit_start = date.fromisoformat(PERIODS['fit'][0])
    tune_start, tune_end = map(date.fromisoformat, PERIODS['calibrate'])
    frames = {phase: [[], []] for phase in ('fit', 'calibrate')}
    coverage = {phase: Counter() for phase in frames}
    for day, rows in archive_days(archive, fit_start, tune_end, geometry):
        phase = 'fit' if day < tune_start.isoformat() else 'calibrate'
        for row, truth, (both, _) in matched_cases(rows, coverage[phase]):
            for idx, card in enumerate(both):
                frames[phase][idx].append(dict(card, top3=list(truth), finish=row['finish']))
    for phase, counts in coverage.items():
        validate_counts(phase, counts)

    models, models_timing = {}, {}
    for idx, arm in enumerate(MODEL_ARMS):
        time_start = monotonic()
        fitted = model_training(frames['fit'][idx], frames['calibrate'][idx], frozen)
        models[arm] = fitted.to_dict()
        models_timing[arm] = round(monotonic() - time_start, 3)
        frames['fit'][idx].clear()
        frames['calibrate'][idx].clear()
    result = dict(contract(repo), coverage={phase: dict(counts) for phase, counts in coverage.items()},
                  models=models, model_fitting_seconds=models_timing, fit_seconds=round(monotonic() - start, 3))
    path = write_private_json(output / FIT_FILE, result)
    return dict(fit_sha256=sha256(path.read_bytes()).hexdigest(), coverage=result['coverage'],
                fit_seconds=result['fit_seconds'], model_timing=models_timing,
                models={name: dict(sha=model['model_sha256'], temperature=model['temperature'],
                                   converged=model['fit_meta']['optimizer_converged'],
                                   used_columns=len(model['fit_meta']['supervised_coordinates']))
                        for name, model in models.items()})


def evaluate(repo, archive, output, expected_fit):
    started = monotonic()
    fitted_raw = (output / FIT_FILE).read_bytes()
    check(sha256(fitted_raw).hexdigest() == expected_fit, 'OFFICIAL_WINDOW_FIT_SHA')
    fitted = json.loads(fitted_raw)
    metadata = contract(repo)
    check(all(fitted[key] == value for key, value in metadata.items()) and set(fitted['models']) == set(MODEL_ARMS),
          'OFFICIAL_WINDOW_FIT_CONTRACT')
    frozen, geometry = load_frozen(repo)
    models = tuple(RankModel.from_dict(fitted['models'][key]) for key in MODEL_ARMS)

    def predict(frames):
        pairs = ((frozen, frames[0]), (frozen, frames[1]), (models[0], frames[0]), (models[1], frames[1]))
        choices = [rank_choices(model, row) for model, row in pairs]
        cars = choices[0][0]
        check(all(ranked == cars for ranked, _ in choices), 'OFFICIAL_WINDOW_CHANGED_ROSTER')
        return cars, [joint_from_choices(probabilities) for _, probabilities in choices]

    stats = Counter()
    scores = {}
    period = tuple(map(date.fromisoformat, PERIODS['score']))
    for day, rows in archive_days(archive, *period, geometry, make_forecasts=predict):
        for _, truth, (_, (cars, laws)) in matched_cases(rows, stats):
            scores.setdefault(day, {arm: Counter() for arm in ARMS})
            for arm, values in zip(ARMS, score_market(cars, laws, truth), strict=True):
                scores[day][arm].update(dict(values, n=1))
    validate_counts('score', stats)
    differences = {other: paired_difference(scores, ARMS[-1], other) for other in ARMS[:-1]}
    gate = dict(trifecta_one=all(item['tri1']['delta'] > 0 for item in differences.values()),
                exacta_one=all(item['ex1']['delta'] >= 0 for item in differences.values()),
                proper=all(differences[arm][key]['delta'] <= 0
                           for arm in ('frozen_no_history', 'refit_no_history') for key in PROPER_METRICS))
    result = dict(metadata, scope='REUSED_ARCHIVE_NOT_PROSPECTIVE', fit_sha256=expected_fit,
                  fit_coverage=fitted['coverage'], scoring=dict(stats), metrics=summarize(scores, ARMS),
                  differences=differences, gate=gate, advance=all(gate.values()), fit_seconds=fitted['fit_seconds'],
                  evaluation_seconds=round(monotonic() - started, 3), independent_future_races=0, production_promoted=False)
    write_private_json(output / 'aggregate.json', result)
    return {key: result[key] for key in ('scoring', 'metrics', 'gate', 'advance', 'evaluation_seconds')}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--score-fit-sha')
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[2]
    output = args.output.resolve()
    check(args.archive.name == 'keirin.db' and repo not in (output, *output.parents) and
          output.is_dir() and output.stat().st_mode & 0o077 == 0, 'OFFICIAL_WINDOW_PRIVATE_PATH')
    path, source_sha, _ = _verify_file(args.archive, PINNED_SOURCE_SHA256)
    archive = (path, source_sha)
    result = evaluate(repo, archive, output, args.score_fit_sha) if args.score_fit_sha else train(repo, archive, output)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
