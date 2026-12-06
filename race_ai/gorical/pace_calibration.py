"""Chronological champion/challenger study using only official half-lap evidence."""

from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone
from math import fsum, isfinite, sqrt
import re

from research.chatgpt_dt_r1.policy import checked_day, clock, digest

from .model import MAX_FINAL_PACE_SCALE, MIN_FINAL_PACE_SCALE, SimulationConfig, predict
from .official import T15, _source_bundle, official_history_record
from .replay import JST, _scores, day_total_interval, seed_for

PROFILE_SCHEMA = 'GORICAL_OFFICIAL_PACE_PROFILE_V1'
DAY_SCHEMA = 'GORICAL_OFFICIAL_PACE_DAY_V1'
FIT_LIMIT = 24
EVALUATION_LIMIT = 36
FIT_MIN_RACES = 8
FIT_MIN_STARTS = 32
EVALUATION_MIN_RACES = 100
_EVALUATION_DAY_COUNT = 4
_ARMS = ('current', 'candidate')


def study_plan(fit_day, index_commit, code_sha, *, last_day=None, now=None):
    if not all(re.fullmatch(r'[0-9a-f]{40}', pin) for pin in (index_commit, code_sha)):
        raise ValueError('GORICAL_PACE_FULL_PINS_REQUIRED')
    first = checked_day(fit_day)
    last = checked_day(last_day) if last_day else first + timedelta(days=_EVALUATION_DAY_COUNT)
    span = (last - first).days
    if not 1 <= span <= _EVALUATION_DAY_COUNT:
        raise ValueError('GORICAL_PACE_INVALID_EVALUATION_SPAN')
    days = [first + timedelta(days=offset) for offset in range(1, span + 1)]
    fit_end = datetime.combine(days[0], time(), JST)
    evaluation_end = datetime.combine(last + timedelta(days=1), time(), JST)
    if evaluation_end > (now if now is not None else datetime.now(timezone.utc)):
        raise ValueError('GORICAL_PACE_EVALUATION_WINDOW_NOT_ELAPSED')
    return dict(
        fit_day=fit_day, fit_results_before=fit_end.isoformat(),
        evaluation_days=[day.isoformat() for day in days], evaluation_results_before=evaluation_end.isoformat(),
        archive_commit=index_commit, code_sha=code_sha, trials=1000,
        fit_limit=FIT_LIMIT, evaluation_limit=EVALUATION_LIMIT, selection='RACE_ID_SHA256_ORDER',
        random_pairing='COMMON_SEED_THROUGH_FINAL_BACK_VARIABLE_LATE_DRAW_COUNTS',
    )


def _seal(record):
    payload = {key: value for key, value in record.items() if key != 'evidence_sha256'}
    return dict(payload, evidence_sha256=digest(payload))


def _selected_ids(store, limit):
    return sorted(store.index['originals'], key=lambda race_id: (seed_for(race_id), race_id))[:limit]


def _has_indexed_result_before(store, race_id, boundary):
    cutoff = clock(store.index['originals'][race_id]['cutoff_at'])
    return any(cutoff < clock(version['observed_at']) < boundary
               for version in store.index['results'].get(race_id, ()))


def _rolling_coverage(indexed_by_day, geometry_by_day, first, dates):
    indexed_evaluation = [indexed_by_day[day] for day in dates]
    geometry_evaluation = [geometry_by_day[day] for day in dates]
    counts = dict(training_races_upper_bound=indexed_by_day[first],
                  evaluation_races_upper_bound=sum(indexed_evaluation),
                  indexed_evaluation_days=sum(value > 0 for value in indexed_evaluation),
                  training_geometry_races_upper_bound=geometry_by_day[first],
                  evaluation_geometry_races_upper_bound=sum(geometry_evaluation),
                  geometry_evaluation_days=sum(value > 0 for value in geometry_evaluation))
    if counts['training_races_upper_bound'] < FIT_MIN_RACES:
        state = 'HELD_INDEXED_TRAINING_COVERAGE'
    elif (counts['indexed_evaluation_days'] < _EVALUATION_DAY_COUNT or
          counts['evaluation_races_upper_bound'] < EVALUATION_MIN_RACES):
        state = 'HELD_INDEXED_EVALUATION_COVERAGE'
    elif counts['training_geometry_races_upper_bound'] < FIT_MIN_RACES:
        state = 'HELD_TRAINING_GEOMETRY'
    elif (counts['geometry_evaluation_days'] < _EVALUATION_DAY_COUNT or
          counts['evaluation_geometry_races_upper_bound'] < EVALUATION_MIN_RACES):
        state = 'HELD_EVALUATION_GEOMETRY'
    else:
        state = 'READY_FOR_AUTHENTICATED_FIT'
    return state, counts


def rolling_study_plan(repo, index_commit, code_sha, *, now):
    """Bound the closed window by indexed results and independently by timely venue geometry."""
    from race_ai import keirin_official_nationwide_records as records
    from research.chatgpt_dt_r1.venues import VenueStore

    today = clock(now.isoformat()).astimezone(JST).date()
    first = (today - timedelta(days=_EVALUATION_DAY_COUNT + 1)).isoformat()
    plan = study_plan(first, index_commit, code_sha, now=now)
    venues = VenueStore.load()
    indexed_by_day, geometry_by_day = {}, {}
    for day in (first, *plan['evaluation_days']):
        fit = day == first
        limit = plan['fit_limit'] if fit else plan['evaluation_limit']
        boundary = clock(plan['fit_results_before'] if fit else plan['evaluation_results_before'])
        store = records.RecordStore(repo, day, index_commit=index_commit)
        if store.head != index_commit:
            raise ValueError('GORICAL_PACE_INDEX_BINDING_CHANGED')
        indexed_by_day[day] = geometry_by_day[day] = 0
        for race_id in _selected_ids(store, limit):
            if not _has_indexed_result_before(store, race_id, boundary):
                continue
            cutoff = clock(store.index['originals'][race_id]['cutoff_at'])
            indexed_by_day[day] += 1
            geometry = venues.features(race_id[8:10], day, (cutoff - T15).isoformat())
            geometry_by_day[day] += geometry['venue_circumference_m'] is not None

    state, counts = _rolling_coverage(indexed_by_day, geometry_by_day, first, plan['evaluation_days'])
    return _seal(dict(schema='GORICAL_OFFICIAL_PACE_ROLLING_PREFLIGHT_V1', plan=plan, state=state,
                      indexed_races_upper_bound_by_day=indexed_by_day,
                      geometry_races_upper_bound_by_day=geometry_by_day, **counts))


def _check_record(record, schema):
    if record['schema'] != schema or _seal(record) != record:
        raise ValueError('GORICAL_PACE_EVIDENCE_CHANGED')


def _fit_from_summary(plan, training):
    summary_fields = {'paired_races', 'measured_starts', 'coverage'}
    coverage_fields = {'attempted', 'source_held', 'geometry_held', 'simulated',
                       'strict_official_result_held', 'indexed_result_held', 'official_result_verification_held',
                       'strict_finish_held', 'missing_official_rider_times', 'official_timing_held'}
    if (set(training) - {'simulated_to_official_ratio'} != summary_fields
            or not isinstance(training['coverage'], dict) or set(training['coverage']) - coverage_fields
            or any(type(count) is not int or count < 0 for count in (
                training['paired_races'], training['measured_starts'], *training['coverage'].values()
            ))):
        raise ValueError('GORICAL_PACE_TRAINING_SUMMARY_INVALID')
    state, scale = 'HELD_TRAINING_COVERAGE', None
    ratio = training.get('simulated_to_official_ratio')
    if ratio is not None:
        if (training['paired_races'] < FIT_MIN_RACES or training['measured_starts'] < FIT_MIN_STARTS
                or type(ratio) not in (int, float) or not isfinite(ratio) or ratio <= 0):
            raise ValueError('GORICAL_PACE_TRAINING_RATIO_INVALID')
        confidence = training['measured_starts'] / (training['measured_starts'] + FIT_MIN_STARTS)
        scale = round(max(MIN_FINAL_PACE_SCALE, min(MAX_FINAL_PACE_SCALE, 1 + (ratio - 1) * confidence)), 6)
        state = 'NO_PARAMETER_CHANGE' if scale == 1 else 'READY'
    return _seal(dict(schema=PROFILE_SCHEMA, plan=plan, state=state, training=training, final_pace_scale=scale))


def fit_profile(plan, support):
    training = {key: support[key] for key in ('paired_races', 'measured_starts')}
    training['coverage'] = support.get('coverage', {})
    if (training['paired_races'] >= FIT_MIN_RACES and training['measured_starts'] >= FIT_MIN_STARTS
            and support['official_seconds'] > 0 and support['simulated_seconds'] > 0):
        training['simulated_to_official_ratio'] = round(support['simulated_seconds'] / support['official_seconds'], 12)
    return _fit_from_summary(plan, training)


def _validate_profile(profile, code_sha=None):
    _check_record(profile, PROFILE_SCHEMA)
    plan = profile['plan']
    if (plan != study_plan(plan['fit_day'], plan['archive_commit'], plan['code_sha'],
                           last_day=plan['evaluation_days'][-1])
            or profile != _fit_from_summary(plan, profile['training'])
            or (code_sha is not None and code_sha != plan['code_sha'])):
        raise ValueError('GORICAL_PACE_PROFILE_SCOPE_CHANGED')
    return plan


def _timing_totals(pairs):
    return dict(
        starts=len(pairs), absolute_error=fsum(abs(error) for error, _ in pairs),
        squared_error=fsum(error ** 2 for error, _ in pairs),
        signed_error=fsum(error for error, _ in pairs),
        inside_80=sum(inside for _, inside in pairs),
    )


def _outcome_totals(rows):
    bins = defaultdict(list)
    for row in rows:
        bins[min(int(row['confidence'] * 10), 9)].append(row)
    return dict(
        races=len(rows), log_loss=fsum(row['log_loss'] for row in rows), brier=fsum(row['brier'] for row in rows),
        hits={key: sum(row[key] for row in rows) for key in rows[0] if key.startswith('hit')},
        bins={str(index): [sum(row['hit1'] for row in group), fsum(row['confidence'] for row in group)]
              for index, group in bins.items()},
    )


def _summarize_outcomes(rows):
    races = sum(row['races'] for row in rows)
    keys = rows[0]['hits']
    calibration = fsum(
        abs(fsum(row['bins'].get(str(index), (0, 0))[0] for row in rows)
            - fsum(row['bins'].get(str(index), (0, 0))[1] for row in rows))
        for index in range(10)
    )
    return dict(
        races=races, **{key: sum(row['hits'][key] for row in rows) for key in keys},
        log_loss=fsum(row['log_loss'] for row in rows) / races, brier=fsum(row['brier'] for row in rows) / races,
        ece_10_equal_width=calibration / races,
    )


def _summarize_arm(reports, arm):
    totals = [row['timings'][arm] for row in reports]
    starts = sum(row['starts'] for row in totals)
    markets = sorted({market for row in reports for market in row['outcomes'][arm]})
    return dict(
        timing=dict(
            starts=starts,
            mae_seconds=fsum(row['absolute_error'] for row in totals) / starts if starts else None,
            rmse_seconds=sqrt(fsum(row['squared_error'] for row in totals) / starts) if starts else None,
            bias_seconds=fsum(row['signed_error'] for row in totals) / starts if starts else None,
            interval_80_coverage=sum(row['inside_80'] for row in totals) / starts if starts else None,
        ),
        scores={market: _summarize_outcomes([row['outcomes'][arm][market] for row in reports
                                             if market in row['outcomes'][arm]]) for market in markets},
    )


def _study_reasons(arms, interval):
    current, candidate = (arms[arm] for arm in _ARMS)
    reasons = []
    if interval is None or interval[1] >= 0:
        reasons.append('HALF_LAP_MAE_GAIN_UNCERTAIN')
    if abs(candidate['timing']['interval_80_coverage'] - .8) > abs(current['timing']['interval_80_coverage'] - .8):
        reasons.append('HALF_LAP_INTERVAL_REGRESSION')
    before, after = (arm['scores']['trifecta'] for arm in (current, candidate))
    for key, reason in (
        ('log_loss', 'TRIFECTA_LOG_LOSS_REGRESSION'), ('brier', 'TRIFECTA_BRIER_REGRESSION'),
        ('ece_10_equal_width', 'TRIFECTA_CALIBRATION_REGRESSION'),
    ):
        if after[key] > before[key]:
            reasons.append(reason)
    if after['hit4'] < before['hit4']:
        reasons.append('TRIFECTA_TOP4_REGRESSION')
    before, after = (arm['scores'].get('back_leader') for arm in (current, candidate))
    if not before or not after:
        reasons.append('BACK_LEADER_EVIDENCE_REQUIRED')
    elif after['races'] != before['races'] or after['log_loss'] > before['log_loss']:
        reasons.append('BACK_LEADER_REGRESSION')
    return reasons


def _pairing_upper_bound(row):
    """Add uncertain reads back while keeping proven ineligible starts out."""
    coverage = row.get('coverage')
    if (type(coverage) is not dict or not {'attempted', 'simulated'} <= coverage.keys()
            or any(type(count) is not int or count < 0 for count in coverage.values())):
        return None
    indexed_held = coverage.get('indexed_result_held', 0)
    source_held = coverage.get('source_held', 0)
    geometry_held = coverage.get('geometry_held', 0)
    result_held = coverage.get('official_result_verification_held', 0)
    strict_finish_held = coverage.get('strict_finish_held', 0)
    timing_held = coverage.get('official_timing_held', 0)
    paired = row['paired_races']
    attempted, simulated = coverage['attempted'], coverage['simulated']
    if (attempted > EVALUATION_LIMIT or attempted != simulated + indexed_held + source_held + geometry_held
            or simulated != paired + result_held + strict_finish_held + timing_held
            or coverage.get('strict_official_result_held', 0) != indexed_held + result_held + strict_finish_held):
        return None
    return paired + source_held + result_held + timing_held


def combine_reports(profile, day_reports):
    plan = _validate_profile(profile)
    expected = set(plan['evaluation_days'])
    by_day = {}
    for row in day_reports:
        _check_record(row, DAY_SCHEMA)
        day = row['day']
        if day in by_day or day not in expected or row['profile_sha256'] != profile['evidence_sha256']:
            raise ValueError('GORICAL_PACE_INCOMPATIBLE_EVALUATION_DAY')
        current, candidate = (row['timings'][arm] for arm in _ARMS)
        races = row['paired_races']
        if (current['starts'] != candidate['starts'] or bool(current['starts']) != bool(races)
                or set(row['outcomes']['current']) != set(row['outcomes']['candidate'])
                or any(row['outcomes'][arm].get('trifecta', {}).get('races', 0) != races for arm in _ARMS)):
            raise ValueError('GORICAL_PACE_UNPAIRED_DAY')
        by_day[day] = row
    reports = [by_day[day] for day in sorted(by_day)]
    arms = {arm: _summarize_arm(reports, arm) for arm in _ARMS}
    pairs = sum(row['paired_races'] for row in reports)
    eligible = {day: row for day, row in by_day.items() if row['paired_races']}
    timing_ci = day_total_interval({
        day: (row['timings']['candidate']['absolute_error'] - row['timings']['current']['absolute_error'],
              row['timings']['current']['starts'])
        for day, row in eligible.items()
    })
    ordering_ci = day_total_interval({
        day: (row['outcomes']['candidate']['trifecta']['log_loss'] - row['outcomes']['current']['trifecta']['log_loss'],
              row['paired_races']) for day, row in eligible.items()
    })
    reasons = []
    if profile['state'] != 'READY':
        state = profile['state']
    elif set(by_day) != expected:
        state = 'HELD_EVALUATION_DAYS'
    elif len(eligible) < _EVALUATION_DAY_COUNT or pairs < EVALUATION_MIN_RACES:
        state = 'HELD_PAIRED_EVALUATION_COVERAGE'
    else:
        reasons = _study_reasons(arms, timing_ci)
        state = 'RETROSPECTIVE_REJECTED' if reasons else 'FUTURE_VALIDATION_REQUIRED'
    bounds = [_pairing_upper_bound(row) for row in reports]
    pairing_bound = (dict(paired_races_upper_bound=sum(bounds))
                     if set(by_day) == expected and all(bound is not None for bound in bounds) else {})
    return _seal(dict(
        schema='GORICAL_OFFICIAL_PACE_EVALUATION_V1', state=state, reasons=reasons, profile=profile,
        missing_days=sorted(expected - set(by_day)), paired_jst_days=len(eligible), paired_races=pairs,
        paired_rider_starts=arms['current']['timing']['starts'], arms=arms,
        candidate_minus_current_mae_ci95_seconds=timing_ci,
        candidate_minus_current_trifecta_log_loss_ci95=ordering_ci,
        by_day=[{key: row[key] for key in ('day', 'paired_races', 'evidence_sha256')} for row in reports],
        future_validation_races=0, operational_model_changed=False,
        **pairing_bound,
    ))


def _official_timing(row, cars):
    return {
        str(item['car']): item['half_lap_seconds'] for item in row['result_rows']
        if str(item['car']) in cars and item.get('half_lap_seconds') is not None
    }


def _paired_timing(summaries, observed):
    return [
        (summaries[car]['mean_seconds'] - seconds,
         summaries[car]['p10_seconds'] <= seconds <= summaries[car]['p90_seconds'])
        for car, seconds in observed.items()
    ]


def _day_samples(repo, plan, day, private_pem, *, profile=None):
    from race_ai import keirin_official_nationwide_records as records
    from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
    from research.chatgpt_dt_r1.official_history import OfficialHistory, _HistoryHold
    from research.chatgpt_dt_r1.venues import VenueStore

    if not private_pem:
        raise ValueError('GORICAL_PACE_OFFICIAL_KEY_REQUIRED')
    fit = profile is None
    limit = plan['fit_limit'] if fit else plan['evaluation_limit']
    boundary = clock(plan['fit_results_before'] if fit else plan['evaluation_results_before'])
    store = records.RecordStore(repo, day, index_commit=plan['archive_commit'], reuse_owner_key=True)
    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    client, cache, venues = GitHubEvidenceClient(), {}, VenueStore.load()
    selected = _selected_ids(store, limit)
    # The cohort is fixed first. Receipt clocks can rule out a score, but result
    # payloads still pass through the independent verifier after forecasting.
    result_candidates = [race_id for race_id in selected if _has_indexed_result_before(store, race_id, boundary)]
    records.prefetch_original_sources(store, result_candidates)
    coverage = Counter(attempted=len(selected))
    if len(result_candidates) < len(selected):
        held = len(selected) - len(result_candidates)
        coverage.update(indexed_result_held=held, strict_official_result_held=held)
    config = SimulationConfig(trials=plan['trials'], max_trials=plan['trials'])
    predictions = {}
    for race_id in result_candidates:
        meta = store.index['originals'][race_id]
        at = (clock(meta['cutoff_at']) - T15).isoformat()
        try:
            inputs = _source_bundle(store, race_id, private_pem=private_pem, client=client, cache=cache,
                                    reader=reader, venues=venues, at=at)
        except (KeyError, ValueError, OSError):
            coverage['source_held'] += 1
            continue
        if 'lap_m' not in inputs.card['context']:
            coverage['geometry_held'] += 1
            continue
        options = dict(seed=seed_for(race_id), config=config, include_half_lap_times=True)
        current = predict(inputs.card, inputs.history, **options)
        candidate = None if fit else predict(inputs.card, inputs.history,
                                            final_pace_scale=profile['final_pace_scale'], **options)
        predictions[race_id] = current, candidate
    coverage['simulated'] = len(predictions)
    timed_reader = reader.with_half_lap(store)
    samples = []
    for race_id, (current, candidate) in predictions.items():
        meta = store.index['originals'][race_id]
        # The shared history reader accepts equality, but a closed study only
        # sees versions sealed strictly before its registered boundary.
        revisions = [revision for revision in store.index['results'].get(race_id, ())
                     if clock(revision['observed_at']) < boundary]
        try:
            row = timed_reader._latest(store, meta, revisions, boundary)
            truth = official_history_record(row, boundary.isoformat()) if row else None
        except (_HistoryHold, KeyError, ValueError):
            row = truth = None
        if truth is None:
            coverage['strict_official_result_held'] += 1
            reason = 'official_result_verification_held' if row is None else 'strict_finish_held'
            coverage[reason] += 1
            continue
        starts = _official_timing(row, current['half_lap_times'])
        coverage['missing_official_rider_times'] += len(current['half_lap_times']) - len(starts)
        if not starts:
            coverage['official_timing_held'] += 1
            continue
        samples.append((current, candidate, starts, truth))
    return samples, dict(coverage)


def run_fit(repo, plan, private_pem):
    samples, coverage = _day_samples(repo, plan, plan['fit_day'], private_pem)
    support = dict(
        paired_races=len(samples), measured_starts=sum(len(observed) for _, _, observed, _ in samples),
        official_seconds=fsum(seconds for _, _, observed, _ in samples for seconds in observed.values()),
        simulated_seconds=fsum(current['half_lap_times'][car]['mean_seconds']
                               for current, _, observed, _ in samples for car in observed),
        coverage=coverage,
    )
    return fit_profile(plan, support)


def run_evaluation(repo, profile, day, private_pem, *, code_sha):
    plan = _validate_profile(profile, code_sha)
    if day not in plan['evaluation_days'] or profile['state'] != 'READY':
        raise ValueError('GORICAL_PACE_DAY_NOT_ENROLLED')
    samples, coverage = _day_samples(repo, plan, day, private_pem, profile=profile)
    timings = {arm: [] for arm in _ARMS}
    outcomes = {arm: defaultdict(list) for arm in _ARMS}
    for current, candidate, official, truth in samples:
        for arm, forecast in zip(_ARMS, (current, candidate), strict=True):
            timings[arm].extend(_paired_timing(forecast['half_lap_times'], official))
            for market, metrics in _scores(forecast, truth['finish'], truth['back_leader']).items():
                outcomes[arm][market].append(metrics)
    return _seal(dict(
        schema=DAY_SCHEMA, day=day, profile_sha256=profile['evidence_sha256'], paired_races=len(samples),
        coverage=coverage, timings={arm: _timing_totals(values) for arm, values in timings.items()},
        outcomes={arm: {market: _outcome_totals(rows) for market, rows in markets.items()}
                  for arm, markets in outcomes.items()},
    ))
