"""Retrospective official check of same-trial finish and last-half-lap times."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from math import fsum, log
from pathlib import Path

from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from .model import MODEL_VERSION, SimulationConfig, predict
from .official import OFFICIAL_REPLAY, T15, _source_bundle, official_history_record
from .replay import JST, _summarize, paired_day_interval, race_metrics, seed_for

DAYS = ('2026-11-29', '2026-11-30', '2026-12-01', '2026-12-02')
ARCHIVE = 'dc9dd255ff5d2f595977f4b242ce97768ab5538a'
PUBLIC_SCHEMA = 'GORICAL_OFFICIAL_JOINT_FINISH_TIME_PUBLIC_V1'
INTERVAL_PUBLIC_SCHEMA = 'GORICAL_OFFICIAL_JOINT_FINISH_INTERVAL_PUBLIC_V1'
_INTERVAL_BOUND_ATOL = 1e-12
_ARMS = ('same_trial', 'factorized_exacta_timing')
_COUNTS = ('attempted', 'official_input_held', 'authenticated_inputs', 'geometry_or_forecast_held',
           'simulated', 'strict_result_held', 'strict_matches', 'exact_timing_revision_held',
           'missing_top2_timing', 'ambiguous_top2_timing', 'paired_outcomes')


def _official_interval(top2, times):
    """Use the native display units to bound winner minus runner-up elapsed time."""
    if any(car not in times for car in top2):
        return None
    (winner, winner_unit), (second, second_unit) = (
        tuple(Decimal(str(value)) for value in times[car]) for car in top2
    )
    difference, radius = winner - second, winner_unit + second_unit
    return difference - radius, difference + radius


def _official_faster(top2, times):
    """Treat touching display intervals as ambiguous as well as overlapping ones."""
    interval = _official_interval(top2, times)
    if interval is None:
        return None
    lower, upper = interval
    if upper < 0:
        return True
    if lower > 0:
        return False
    return None


def _interval_case_metrics(samples, official_pair, interval):
    """Score joint and factorized mass with identical exacta and timing marginals."""
    cars, top2, seconds = samples
    winner, second = official_pair
    exacta = (top2[:, 0] == winner) & (top2[:, 1] == second)
    differences = seconds[:, cars.index(winner)] - seconds[:, cars.index(second)]
    lower, upper = map(float, interval)
    compatible = (differences >= lower - _INTERVAL_BOUND_ATOL) & (differences <= upper + _INTERVAL_BOUND_ATOL)
    trials = len(exacta)
    exacta_draws = int(exacta.sum())
    masses = (float((exacta & compatible).mean()), exacta_draws * int(compatible.sum()) / trials ** 2)
    scores = {arm: dict(raw_mass=mass, log_loss=-log((trials * mass + .5) / (trials + 1)))
              for arm, mass in zip(_ARMS, masses, strict=True)}
    return dict(scores, exacta_draws=exacta_draws)


def _bound_official_timing(store, meta, versions, finish, private_pem):
    from research.chatgpt_dt_r1.official_history import _project_authenticated
    from research.chatgpt_dt_r1.official_phase_source_audit import verified_half_lap_measurements

    revision_sha = checked_sha(finish['result_revision_evidence_sha256'])
    revisions = [row for row in versions if row['evidence_sha256'] == revision_sha]
    if len(revisions) != 1 or clock(revisions[0]['observed_at']) != clock(finish['result_at']):
        raise ValueError('GORICAL_JOINT_FINISH_REVISION')
    (row, _, _), capture, final = _project_authenticated(store, meta, revisions[0], private_pem)
    required = ('race_id', 'cutoff_at', 'result_at', 'source_original_evidence_sha256',
                'result_revision_evidence_sha256', 'result_source_sha256', 'riders', 'result_rows')
    if any(row[field] != finish[field] for field in required):
        raise ValueError('GORICAL_JOINT_FINISH_TIMING_BINDING')
    raw = capture.get('raw_result') if isinstance(capture, dict) else None
    return verified_half_lap_measurements(raw, final)


def _registrations(entrants):
    return {(rider['number'], rider['rider_id']) for rider in entrants}


def _pairs_for_day(store, reader, private_pem, client, cache, venues, config, *, timing_intervals=False):
    from race_ai import keirin_official_nationwide_records as records

    counts = Counter(dict.fromkeys(_COUNTS, 0))
    index = store.index
    selected = sorted(index['originals'])[:96]
    counts['attempted'] = len(selected)
    records.prefetch_original_sources(store, selected)
    forecasts = {}
    sampling = {'_include_joint_finish_samples': True} if timing_intervals else {'include_joint_finish_time': True}
    for race_id in selected:
        meta = index['originals'][race_id]
        cutoff = clock(meta['cutoff_at'])
        at = (cutoff - T15).isoformat()
        try:
            inputs = _source_bundle(store, race_id, private_pem=private_pem, client=client, cache=cache,
                                    reader=reader, venues=venues, at=at)
            card = inputs.card
            if card['race_id'] != race_id or clock(card['inputs_as_of']) != clock(at) or clock(card['cutoff_at']) != cutoff:
                raise ValueError('GORICAL_JOINT_FINISH_INPUT_BINDING')
            roster = _registrations(card['entrants'])
        except (KeyError, TypeError, ValueError, OSError):
            counts['official_input_held'] += 1
            continue
        counts['authenticated_inputs'] += 1
        prediction = None
        if 'lap_m' in card['context']:
            try:
                prediction = predict(card, inputs.history, seed=seed_for(race_id), config=config,
                                     include_half_lap_times=True, **sampling)
            except ValueError as error:
                if str(error) != 'GORICAL_HALF_LAP_CROSSING_UNAVAILABLE':
                    raise
        counts['simulated' if prediction is not None else 'geometry_or_forecast_held'] += 1
        forecasts[race_id] = roster, prediction

    results = []
    audit = []
    as_of = datetime.now(timezone.utc)
    for race_id, (roster, prediction) in forecasts.items():
        meta, versions = index['originals'][race_id], index['results'].get(race_id, ())
        try:
            row = reader._latest(store, meta, versions, as_of)
            truth = official_history_record(row, as_of.isoformat()) if row else None
            if (not truth or truth['race_id'] != race_id or _registrations(truth['entrants']) != roster
                    or clock(row['cutoff_at']) != clock(meta['cutoff_at'])
                    or row['source_original_evidence_sha256'] != meta['evidence_sha256']):
                raise ValueError('GORICAL_JOINT_FINISH_RESULT_BINDING')
        except (KeyError, TypeError, ValueError):
            counts['strict_result_held'] += 1
            continue
        counts['strict_matches'] += 1
        if prediction is None:
            continue
        try:
            times = _bound_official_timing(store, meta, versions, row, private_pem)
        except (KeyError, TypeError, ValueError):
            counts['exact_timing_revision_held'] += 1
            continue
        top2 = truth['finish'][:2]
        if any(car not in times for car in top2):
            counts['missing_top2_timing'] += 1
            continue
        faster = _official_faster(top2, times)
        if faster is None:
            counts['ambiguous_top2_timing'] += 1
            if not timing_intervals:
                continue
        counts['paired_outcomes'] += 1
        if timing_intervals:
            metrics = _interval_case_metrics(prediction['_joint_finish_samples'], top2, _official_interval(top2, times))
        else:
            metrics = {}
            for arm in _ARMS:
                chance = prediction['joint_finish_time'][arm]
                metrics[arm] = race_metrics({'1': chance, '2': 1 - chance}, [1 if faster else 2], top_k=1)
        results.append(metrics)
        audit.append(dict(input_sha256=prediction['input_sha256'], training_sha256=prediction['training_sha256'],
                          source_sha256=meta['evidence_sha256'], result_sha256=row['result_revision_evidence_sha256'],
                          seed=prediction['seed']))
    return counts, results, digest(audit)


def run_joint_finish_time(repo, day, *, index_commit, private_pem, timing_intervals=False):
    from race_ai import keirin_official_nationwide_records as records
    from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
    from research.chatgpt_dt_r1.official_history import OfficialHistory
    from research.chatgpt_dt_r1.venues import VenueStore

    if (day != DAYS[0] or index_commit != ARCHIVE or not private_pem
            or datetime.now(timezone.utc).astimezone(JST).date() <= checked_day(DAYS[-1])):
        raise ValueError('GORICAL_JOINT_FINISH_FIXED_ARCHIVE')
    repo = Path(repo).resolve()
    config = SimulationConfig()
    client, cache, venues = GitHubEvidenceClient(), {}, VenueStore.load()
    reader = None
    per_day, observations, bindings = {}, {}, {}
    for date in DAYS:
        store = records.RecordStore(repo, date, index_commit=index_commit, reuse_owner_key=True)
        if store.head != index_commit:
            raise ValueError('GORICAL_JOINT_FINISH_ARCHIVE_BINDING')
        if reader is None:
            reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
        else:
            reader = reader.for_day(store)
        per_day[date], observations[date], bindings[date] = _pairs_for_day(
            store, reader, private_pem, client, cache, venues, config, timing_intervals=timing_intervals)
    all_results = [row for rows in observations.values() for row in rows]
    total = sum(per_day.values(), Counter())
    interval = paired_day_interval({
        date: [(row['same_trial']['log_loss'], row['factorized_exacta_timing']['log_loss']) for row in rows]
        for date, rows in observations.items()
    })
    comparison = 'INCONCLUSIVE'
    if interval is not None:
        if interval[1] < 0:
            comparison = 'SAME_TRIAL_FAVORED'
        elif interval[0] > 0:
            comparison = 'FACTORIZED_FAVORED'
    missing = 'HELD_NO_OFFICIAL_INTERVALS' if timing_intervals else 'HELD_NO_UNAMBIGUOUS_PAIRS'
    public = dict(schema=INTERVAL_PUBLIC_SCHEMA if timing_intervals else PUBLIC_SCHEMA,
                  scope=OFFICIAL_REPLAY, archive_commit=index_commit,
                  days=list(DAYS), model_version=MODEL_VERSION, trials_per_case=config.trials,
                  counts={key: total[key] for key in _COUNTS}, per_day=per_day,
                  paired_days=sum(bool(rows) for rows in observations.values()),
                  state='SCORED_RESEARCH_ONLY' if all_results else missing,
                  timing_comparison=comparison, independent_future_races=0, operational_model_changed=False)
    metrics = dict(report=public, paired_input_result_sha256=bindings, same_trial_minus_factorized_log_loss_ci95=interval)
    if timing_intervals:
        metrics['endpoint'] = 'OFFICIAL_EXACTA_AND_LAST_HALF_LAP_DIFFERENCE_INSIDE_DISPLAY_INTERVAL_V1'
        metrics['zero_exacta_support_races'] = sum(row['exacta_draws'] == 0 for row in all_results)
        metrics['scores'] = {
            arm: dict(races=len(all_results),
                      mean_log_loss=fsum(row[arm]['log_loss'] for row in all_results) / len(all_results),
                      zero_raw_mass_races=sum(row[arm]['raw_mass'] == 0 for row in all_results))
            for arm in _ARMS
        } if all_results else {}
    else:
        metrics['endpoint'] = 'OFFICIAL_WINNER_OWN_LAST_HALF_LAP_FASTER_THAN_RUNNER_UP_V1'
        metrics['scores'] = {arm: _summarize([row[arm] for row in all_results]) for arm in _ARMS} if all_results else {}
    return public, metrics
