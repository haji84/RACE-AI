"""Chronological GORICAL research on the existing pinned secondary archive."""

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from itertools import groupby
import math
from random import Random
from statistics import mean
from time import perf_counter
from zoneinfo import ZoneInfo

from research.chatgpt_dt_r1.data import load_archives

ARCHIVE_SCOPE = 'SECONDARY_ARCHIVE_REPLAY'
JST = ZoneInfo('Asia/Tokyo')
MIN_LAG_DAYS = 2
SMOOTHING = 1e-6
PHASE = 'FINAL_BACK'


def _boundary(day):
    return datetime.combine(day, time(), JST).isoformat()


def archived_card(row):
    """Project only known starters and a secondary identity into the replay card.

    The source has race dates but no verified pre-cutoff clock. The midnight
    values are date boundaries for this replay protocol. Target card ratings,
    lines, weather and result-derived fields are deliberately withheld.
    """
    day = date.fromisoformat(row['day'])
    race_id = row['race_id']
    if not row['field_supported']:
        return None, None
    entrants = []
    for rider in row['riders']:
        key = rider['identity_key']
        rider_id = (f'archive:{key}' if key and rider['identity_usable']
                    else f"race:{race_id}:{rider['car']}")
        entrants.append(dict(number=rider['car'], rider_id=rider_id))
    card = dict(race_id=race_id, scope=ARCHIVE_SCOPE, cutoff_at=_boundary(day),
                entrants=entrants, context=dict(venue=row['venue_code']))
    cars = {rider['number'] for rider in entrants}
    finish = row['finish']
    if row['result_status'] != 'COMPLETE' or not finish or set(finish) != cars or len(finish) != len(cars):
        return card, None
    back = [r['car'] for r in row['result_rows']
            if r['car'] in cars and r.get('sb_mark') in ('B', 'SB')]
    historical = dict(card, finish=finish, activity_day=day.isoformat(), available_at=_boundary(day + timedelta(days=MIN_LAG_DAYS - 1)),
                      back_leader=back[0] if len(back) == 1 else None,
                      back_leader_source='secondary_archive')
    return card, historical


def evaluation_cases(rows, first, last):
    """Freeze earlier availability before projecting the current day's labels."""
    if date.fromisoformat(first) > date.fromisoformat(last):
        raise ValueError('GORICAL_REPLAY_WINDOW')
    groups = groupby(sorted(rows, key=lambda row: (row['day'], row['race_id'])),
                     key=lambda row: row['day'])
    prior = []
    for day, day_rows in groups:
        if day > last:
            break
        observed = [(row, *archived_card(row)) for row in day_rows]
        if day >= first:
            cutoff = _boundary(date.fromisoformat(day))
            history = [row for row in prior if row['available_at'] < cutoff]
            for _, card, historical in observed:
                if historical is not None:
                    yield day, card, historical['finish'], historical['back_leader'], history
        prior.extend(historical for _, _, historical in observed if historical is not None)


def seed_for(race_id):
    return int.from_bytes(sha256(race_id.encode()).digest()[:8], 'big')


def _ticket(cars):
    return '-'.join(map(str, cars))


def race_metrics(distribution, finish, *, top_k=4, additional_cutoffs=()):
    truth = _ticket(finish)
    if (not distribution or truth not in distribution or
            any(not math.isfinite(value) or not 0 <= value <= 1 for value in distribution.values()) or
            not math.isclose(math.fsum(distribution.values()), 1, abs_tol=1e-9)):
        raise ValueError('GORICAL_INVALID_DISTRIBUTION')
    mass = SMOOTHING / len(distribution)
    probabilities = {key: (1 - SMOOTHING) * value + mass for key, value in distribution.items()}
    best = sorted(probabilities, key=lambda key: (-probabilities[key], key))
    correct = probabilities[truth]
    return {
        'log_loss': -math.log(correct),
        'brier': math.fsum(value * value for value in probabilities.values()) + 1 - 2 * correct,
        **{f'hit{k}': int(truth in best[:k]) for k in (1, top_k, *additional_cutoffs)},
        'confidence': probabilities[best[0]],
    }


def paired_day_interval(days, *, draws=1000):
    """Percentile interval for a paired mean difference; resample whole JST days."""
    return day_total_interval({
        day: (math.fsum(a - b for a, b in pairs), len(pairs)) for day, pairs in days.items() if pairs
    }, draws=draws)


def day_total_interval(days, *, draws=1000):
    """Bootstrap paired sufficient statistics without sharing individual scores."""
    clusters = [days[day] for day in sorted(days)]
    if len(clusters) < 2:
        return None
    rng = Random(611)
    means = []
    for _ in range(draws):
        sampled = rng.choices(clusters, k=len(clusters))
        means.append(math.fsum(total for total, _ in sampled) / sum(n for _, n in sampled))
    means.sort()
    return [means[int((draws - 1) * p)] for p in (.025, .975)]


def _summarize(rows):
    count = len(rows)
    bins = defaultdict(list)
    for row in rows:
        bins[min(int(row['confidence'] * 10), 9)].append(row)
    calibration = math.fsum(
        abs(sum(r['hit1'] for r in group) - math.fsum(r['confidence'] for r in group))
        for group in bins.values()
    ) / count
    hits = {key: sum(row[key] for row in rows) for key in rows[0] if key.startswith('hit')}
    return dict(races=count, **hits, log_loss=mean(row['log_loss'] for row in rows),
                brier=mean(row['brier'] for row in rows), ece_10_equal_width=calibration)


def _scores(prediction, finish, back):
    scores = {
        'trifecta': race_metrics(prediction['trifecta'], finish[:3]),
        'exacta': race_metrics(prediction['exacta'], finish[:2], top_k=2),
        'winner': race_metrics(prediction['phases']['GOAL']['leader'], finish[:1]),
    }
    if back is not None:
        scores['back_leader'] = race_metrics(prediction['phases'][PHASE]['leader'], [back])
    return scores


def run_replay(archive_paths, *, first, last, predict, config, alternatives=None):
    """Return aggregate evidence only. Per-race inputs and forecasts stay local."""
    started = perf_counter()
    rows, audit = load_archives(archive_paths)
    registered = [row for row in rows if first <= row['day'] <= last]
    if first < audit['first_day'] or last > audit['last_day'] or not registered:
        raise ValueError('GORICAL_REPLAY_WINDOW_OUTSIDE_ARCHIVE')
    arms = {'dynamic': config, 'without_history': config} | (alternatives or {})
    results = {name: defaultdict(list) for name in arms}
    fields = defaultdict(list)
    deltas = defaultdict(lambda: defaultdict(list))
    alternative_deltas = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    profiles = {}
    coverage = Counter()
    ability_trend_by_arm = defaultdict(Counter)
    rider_ids = set()
    training_races = set()
    race_days = set()
    trial_counts = set()
    for day, card, finish, back, history in evaluation_cases(rows, first, last):
        race_days.add(day)
        rider_ids.update(r['rider_id'] for r in card['entrants'] if r['rider_id'].startswith('archive:'))
        training_races.update(row['race_id'] for row in history)
        seed = seed_for(card['race_id'])
        scores = {}
        for name, profile in arms.items():
            prediction = predict(card, [] if name == 'without_history' else history, seed=seed, config=profile)
            profiles[name] = prediction['config']
            if profiles[name].get('ability_trend'):
                support = prediction['coverage']
                eligible = support['ability_trend_eligible_rider_starts']
                adjusted = support['ability_trend_adjusted_rider_starts']
                ability_trend_by_arm[name].update(
                    eligible_rider_starts=eligible, adjusted_rider_starts=adjusted,
                    races_with_eligible_riders=bool(eligible), races_with_adjustment=bool(adjusted))
            scores[name] = _scores(prediction, finish, back)
            for outcome, metrics in scores[name].items():
                results[name][outcome].append(metrics)
            if name == 'dynamic':
                trial_counts.add(prediction['simulation']['trials'])
        previously_seen = {r['rider_id'] for row in history for r in row['entrants']}
        coverage['entrant_starts'] += len(card['entrants'])
        coverage['entrant_starts_with_prior_history'] += sum(
            r['rider_id'] in previously_seen for r in card['entrants'])
        field = len(card['entrants'])
        coverage['strict_finishes'] += 1
        for outcome, control in scores['dynamic'].items():
            deltas[outcome][day].append((control['log_loss'], scores['without_history'][outcome]['log_loss']))
            for name in alternatives or ():
                alternative_deltas[name][outcome][day].append((scores[name][outcome]['log_loss'],
                                                                control['log_loss']))
        fields[field].append(scores['dynamic']['trifecta'])
    if not coverage['strict_finishes']:
        raise ValueError('GORICAL_NO_STRICT_TEST_RESULTS')
    held = Counter(row['result_status'] if row['field_supported'] else 'UNSUPPORTED_FIELD'
                   for row in registered if not archived_card(row)[1])
    replay_coverage = dict(coverage, registered=len(registered), held=dict(held),
                           unique_historical_races=len(training_races), unique_evaluation_archive_identities=len(rider_ids),
                           official_registration_ids=0, authentic_pre_cutoff_predictions=0,
                           video_observations=0, unverified_result_marker=PHASE)
    if ability_trend_by_arm:
        replay_coverage['ability_trend_by_arm'] = {name: dict(counts) for name, counts in ability_trend_by_arm.items()}
    return dict(
        schema='GORICAL_REPLAY_REPORT_V1', scope=ARCHIVE_SCOPE, model_version=prediction['model_version'],
        simulation=dict(config=profiles['dynamic'], profiles=profiles,
                        numpy_version=prediction['simulation']['numpy_version'],
                        seed_rule='FIRST_U64_OF_RACE_ID_SHA256', realized_trials=sorted(trial_counts)),
        dataset={key: audit[key] for key in ('dataset_sha256', 'sources', 'unique_races', 'observed_days',
                                               'first_day', 'last_day', 'line_statuses', 'fields',
                                               'result_statuses', 'ambiguous_identity_riders')},
        period=dict(first=first, last=last, scored_days=len(race_days),
                    minimum_calendar_lag_days=MIN_LAG_DAYS, fresh_prior_dates_per_test_day=True),
        coverage=replay_coverage,
        scores={arm: {name: _summarize(values) for name, values in outcomes.items()}
                for arm, outcomes in results.items()},
        trifecta_by_field={str(field): _summarize(values) for field, values in sorted(fields.items())},
        dynamic_minus_without_history_log_loss_ci95={name: paired_day_interval(values)
                                                     for name, values in deltas.items()},
        candidate_minus_dynamic_log_loss_ci95={
            name: {outcome: paired_day_interval(days) for outcome, days in outcomes.items()}
            for name, outcomes in alternative_deltas.items()
        },
        probability_floor_uniform_mix=SMOOTHING, replay_output_only=True,
        elapsed_seconds=round(perf_counter() - started, 3),
    )
