"""Measure the effect of the registered, independently authenticated rider history."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_official_rider_history import NON_NUMERIC, NUMERIC
from research.chatgpt_dt_r1.official_history import LOOKBACK_DAYS, OfficialHistory, _HistoryHold
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore
from scripts.keirin_gorical_nationwide_inventory import official_starter_projections

from .model import MODEL_VERSION, SimulationConfig, _admit_history, _history_digest, predict
from .official import (T15, _admitted_result_at, _entrants, _read_official_target,
                       official_model_history_record, official_race)
from .replay import _scores, _summarize, paired_day_interval, seed_for
from .rider_training_admission import _registered_training_day, _registered_training_scope


SCHEMA = 'GORICAL_CERTIFIED_RIDER_LEARNING_REPLAY_V1'
_REGISTRATION = 'docs/evidence/gorical-611/certified-rider-learning-registration-20261206.json'
_ARMS = ('current_7d', 'without_certified', 'with_certified')
_OUTCOMES = ('trifecta', 'exacta', 'winner')
_TRUTH_HOLD = 'GORICAL_CERTIFIED_EVALUATION_TRUTH'


class _CertifiedNonNormalFinish(ValueError):
    """The exact official revision records a non-normal finish."""


def _roster(row):
    return {rider['number']: rider['rider_id'] for rider in row['entrants']}


def _training_arms(card, current, certified, first_holdout):
    at = clock(card['inputs_as_of'])
    target_riders = set(_roster(card).values())
    certified_by_race, current_by_race = {}, {}
    for source, by_race in ((current, current_by_race), (certified, certified_by_race)):
        for row in source:
            rid, day = row['race_id'], row['activity_day']
            if (day >= first_holdout or rid == card['race_id'] or not rid.startswith(day.replace('-', ''))
                    or rid in by_race):
                raise ValueError('GORICAL_CERTIFIED_HISTORY_SCOPE')
            if clock(row['available_at']) >= at or target_riders.isdisjoint(_roster(row).values()):
                if source is current:
                    raise ValueError('GORICAL_CERTIFIED_BASELINE_AVAILABILITY')
                continue
            by_race[rid] = row
    for rid in current_by_race.keys() & certified_by_race.keys():
        base, added = current_by_race[rid], certified_by_race[rid]
        if (_roster(base) != _roster(added) or base['finish'] != added['finish']
                or clock(base['available_at']) != clock(added['available_at'])):
            raise ValueError('GORICAL_CERTIFIED_HISTORY_REVISION_MISMATCH')
    merged = certified_by_race | current_by_race
    without = {rid: row for rid, row in current_by_race.items() if rid not in certified_by_race}
    return {arm: [rows[rid] for rid in sorted(rows)] for arm, rows in
            zip(_ARMS, (current_by_race, without, merged))}, set(certified_by_race)


def _paired_forecasts(card, histories, config, *, venue_modes=None):
    seed, at = seed_for(card['race_id']), clock(card['inputs_as_of'])
    arms, cached = {}, {}
    venue_modes = venue_modes or {}
    for arm, history in histories.items():
        normalized, _ = _admit_history(history, card['race_id'], at)
        training = _history_digest(normalized)
        mode = venue_modes.get(arm, 'current')
        key = (training, mode)
        options = {} if mode == 'current' else {'_venue_affinity_mode': mode}
        version = MODEL_VERSION if mode == 'current' else MODEL_VERSION + '-venue-affinity-' + mode
        if key not in cached:
            cached[key] = predict(card, history, seed=seed, config=config, **options)
        result = cached[key]
        if (len(normalized) != len(history) or result['training_sha256'] != training
                or result['coverage']['training_races'] != len(history) or result['model_version'] != version
                or result['seed'] != seed or result['simulation']['trials'] != config.trials
                or clock(result['inputs_as_of']) != at or clock(result['cutoff_at']) != clock(card['cutoff_at'])):
            raise ValueError('GORICAL_CERTIFIED_FORECAST_BINDING')
        arms[arm] = result
    return arms


def _prior_history(reader, priors, card, at):
    target_riders = set(_roster(card).values())
    target_ids = {identity.removeprefix('official:') for identity in target_riders}
    eligible = reader._select_priors(priors, at, target_ids)
    reader._prefetch(eligible, at)
    retained = []
    for store, original, revisions in eligible:
        try:
            row = reader._latest(store, original, revisions, at)
            history = official_model_history_record(row, at.isoformat()) if row else None
        except _HistoryHold:
            continue
        if history and not target_riders.isdisjoint(_roster(history).values()):
            retained.append(history)
    return retained


def _fixed_targets(store, expected):
    raw = archive.read_blob_bytes(store.repo, store.head, store.path, max_bytes=records.MAX_INDEX_BYTES)
    originals, results = store.index['originals'], store.index['results']
    joined = sorted(rid for rid in originals.keys() & results.keys() if results[rid])
    binding = [[rid, originals[rid]['evidence_sha256'], [r['evidence_sha256'] for r in results[rid]]]
               for rid in joined]
    if (raw is None or sha256(raw).hexdigest() != expected['index_sha256']
            or len(joined) != expected['potential_targets'] or digest(binding) != expected['scope_sha256']):
        raise ValueError('GORICAL_CERTIFIED_EVALUATION_SCOPE')
    return joined


def _certified_nonnormal(row, roster, ending):
    if _admitted_result_at(row, ending.isoformat()) is None:
        return False
    entrants = _entrants(row)
    results = row['result_rows']
    cars = [result['car'] for result in results]
    if (len(entrants) != len(roster) or _roster({'entrants': entrants}) != roster
            or any(type(car) is not int for car in cars) or len(cars) != len(roster) or set(cars) != roster.keys()):
        return False
    places = Counter()
    has_incident = False
    for result in results:
        status, rank = result['status'], result['rank']
        if status in NUMERIC and type(rank) is int and 1 <= rank <= len(roster):
            places[rank] += 1
        elif status not in NON_NUMERIC or rank is not None:
            return False
        has_incident |= status != 'FINISHED'
    next_place = 1
    for place, count in sorted(places.items()):
        if place != next_place:
            return False
        next_place += count
    return bool(places) and (has_incident or any(count > 1 for count in places.values()))


def _attach_truth(store, reader, rid, case, ending, *, revisions=None):
    meta = store.index['originals'][rid]
    versions = store.index['results'][rid] if revisions is None else revisions
    if not versions:
        raise ValueError(_TRUTH_HOLD)
    row = reader._latest(store, meta, versions, ending)
    if (row is None or row['race_class'] == 'L1' or row['race_id'] != rid
            or clock(row['cutoff_at']) != clock(meta['cutoff_at'])
            or row['source_original_evidence_sha256'] != meta['evidence_sha256']
            or row['result_revision_evidence_sha256'] != versions[-1]['evidence_sha256']):
        raise ValueError(_TRUTH_HOLD)
    revision = checked_sha(row['result_revision_evidence_sha256'])
    roster = _roster(case)
    truth = official_model_history_record(row, ending.isoformat())
    if truth is None and _certified_nonnormal(row, roster, ending):
        raise _CertifiedNonNormalFinish(_TRUTH_HOLD)
    if truth is None or _roster(truth) != roster:
        raise ValueError(_TRUTH_HOLD)
    return truth['finish'], revision


def _metric_report(paired):
    groups = {arm: defaultdict(list) for arm in _ARMS}
    for rows in paired.values():
        for arms in rows:
            for arm, values in arms.items():
                for market, score in values.items():
                    groups[arm][market].append(score)
    summary = {arm: {market: _summarize(rows) for market, rows in values.items() if rows}
               for arm, values in groups.items()}
    difference = {}
    for base in _ARMS[:2]:
        deltas = {}
        for market in _OUTCOMES:
            by_day = {day: [(item['with_certified'][market], item[base][market]) for item in items]
                      for day, items in paired.items()}
            hits = {day: [(new['hit1'], old['hit1']) for new, old in items] for day, items in by_day.items()}
            contrasts = [new - old for day in hits.values() for new, old in day]
            deltas[market] = dict(hit1_gains=contrasts.count(1), hit1_losses=contrasts.count(-1),
                                  hit1_rate_delta_interval=paired_day_interval(hits),
                                  log_loss_delta_interval=paired_day_interval({
                                      day: [(new['log_loss'], old['log_loss']) for new, old in items]
                                      for day, items in by_day.items()}))
        difference[base] = deltas
    return dict(scores=summary, with_certified_against=difference)


def _registered_learning_study(repo, archive_commit):
    study = json.loads((repo / _REGISTRATION).read_bytes())
    registration = checked_sha(study.pop('registration_sha256'))
    train, evaluation = study['training'], study['evaluation']
    if (study['schema'] != 'GORICAL_CERTIFIED_RIDER_LEARNING_REGISTRATION_V1'
            or study['archive_commit'] != archive_commit or digest(study) != registration
            or tuple(study['study_arms']) != _ARMS or study['trials'] != SimulationConfig().trials
            or not train or not evaluation or max(train) >= min(evaluation)):
        raise ValueError('GORICAL_CERTIFIED_LEARNING_REGISTRATION')
    return study, registration


def _certified_history(repo, archive_commit, private_pem, study):
    if not private_pem:
        raise ValueError('GORICAL_CERTIFIED_LEARNING_REGISTRATION')
    train = study['training']
    scope, admission = _registered_training_scope(repo, archive_commit)
    if admission != study['admission_scope_sha256'] or train.keys() != scope['days'].keys():
        raise ValueError('GORICAL_CERTIFIED_ADMISSION_SCOPE')
    records.fetch_partial_head(repo, with_ancestry=True)
    starters, lineage = official_starter_projections(repo, scope['starter_projection_commit'], train)
    certified = []
    for day, expected in train.items():
        before = len(certified)
        report, as_of = _registered_training_day(repo, scope, day, private_pem, starters, lineage,
                                                 retained_history=certified)
        if (report['admitted_scope_sha256'], len(certified) - before, as_of.isoformat()) != (
            expected['scope_sha256'], expected['admitted'], expected['result_as_of']
        ):
            raise ValueError('GORICAL_CERTIFIED_ADMISSION_RECEIPT_CHANGED')
    return certified


def _freeze_forecasts(repo, archive_commit, private_pem, certified, evaluation, *, arm_names=_ARMS):
    stores = {day: records.RecordStore(repo, day, index_commit=archive_commit, reuse_owner_key=True)
              for day in evaluation}
    reader = OfficialHistory(next(iter(stores.values())), private_pem, include_back=True,
                             preselect_by_verified_roster=True)
    venues, client, cache = VenueStore.load(), GitHubEvidenceClient(), {}
    config, first_holdout = SimulationConfig(), min(evaluation)
    counts, forecasts = {}, {}
    for day, store in stores.items():
        selected = _fixed_targets(store, evaluation[day])
        counts[day] = Counter(registered=len(selected), source_held=0, forecast_held=0, paired=0, result_held=0,
                              paired_with_certified=0, paired_with_added_history=0, ability_or_form_changed=0,
                              trifecta_distribution_changed=0)
        forecasts[day] = []
        priors = []
        for offset in range(LOOKBACK_DAYS, 0, -1):
            earlier = (checked_day(day) - timedelta(days=offset)).isoformat()
            if earlier >= first_holdout:
                continue
            past = reader._store(earlier)
            priors.extend((past, past.index['originals'][rid], versions)
                          for rid, versions in past.index['results'].items())
        records.prefetch_original_sources(store, selected)
        for rid in selected:
            meta = store.index['originals'][rid]
            at = clock(meta['cutoff_at']) - T15
            try:
                if clock(meta['observed_at']) > at:
                    raise ValueError('GORICAL_CERTIFIED_EVALUATION_CUTOFF')
                _, _, _, target = _read_official_target(store, rid, private_pem=private_pem, client=client, cache=cache,
                                                         at=at.isoformat())
                if (target['race_id'] != rid or clock(target['cutoff_at']) != at + T15
                        or target.get('race_class') == 'L1'):
                    raise ValueError('GORICAL_CERTIFIED_EVALUATION_SOURCE_BINDING')
                card = official_race(target, at.isoformat(), venues=venues)
            except archive.GitCipherArchiveError:
                raise
            except (_HistoryHold, KeyError, TypeError, ValueError):
                counts[day]['source_held'] += 1
                continue
            try:
                normal = _prior_history(reader, priors, card, at)
                histories, used = _training_arms(card, normal, certified, first_holdout)
                output = _paired_forecasts(card, {arm: histories[arm] for arm in arm_names}, config)
            except archive.GitCipherArchiveError:
                raise
            except (_HistoryHold, KeyError, TypeError, ValueError):
                counts[day]['forecast_held'] += 1
                continue
            added = used - {row['race_id'] for row in histories['current_7d']}
            forecasts[day].append((rid, card, output, used, added))
    return stores, reader, counts, forecasts


def run_certified_rider_learning(repo, archive_commit, private_pem):
    study, registration = _registered_learning_study(repo, archive_commit)
    certified = _certified_history(repo, archive_commit, private_pem, study)
    evaluation = study['evaluation']
    stores, reader, counts, forecasts = _freeze_forecasts(repo, archive_commit, private_pem, certified, evaluation)
    config, first_holdout = SimulationConfig(), min(evaluation)
    # All models and histories for both days are fixed before replaying evaluation results.
    frozen = digest([[day, rid, [[arms[arm]['input_sha256'], digest(arms[arm]['trifecta'])] for arm in _ARMS]]
                     for day, cases in forecasts.items() for rid, _, arms, _, _ in cases])
    ending = datetime.now(timezone.utc)
    stats, supported, additional = defaultdict(list), defaultdict(list), defaultdict(list)
    bindings, unique_cohort, unique_additions = [], set(), set()
    for day, cases in forecasts.items():
        store = stores[day]
        reader._prefetch([(store, store.index['originals'][rid], store.index['results'][rid])
                          for rid, _, _, _, _ in cases], ending)
        for rid, card, arms, used, added in cases:
            try:
                truth, revision = _attach_truth(store, reader, rid, card, ending)
            except archive.GitCipherArchiveError:
                raise
            except (_HistoryHold, KeyError, TypeError, ValueError):
                counts[day]['result_held'] += 1
                continue
            scored = {arm: _scores(result, truth, None) for arm, result in arms.items()}
            stats[day].append(scored)
            counts[day]['paired'] += 1
            if used:
                counts[day]['paired_with_certified'] += 1
                unique_cohort.update(used)
                supported[day].append(scored)
            if added:
                counts[day]['paired_with_added_history'] += 1
                unique_additions.update(added)
                additional[day].append(scored)
            current, candidate = arms['current_7d'], arms['with_certified']
            counts[day]['ability_or_form_changed'] += any(
                (state['baseline'], state['form']) != (candidate['rider_state'][car]['baseline'],
                                                     candidate['rider_state'][car]['form'])
                for car, state in current['rider_state'].items())
            counts[day]['trifecta_distribution_changed'] += current['trifecta'] != candidate['trifecta']
            bindings.append([revision, [arms[arm]['input_sha256'] for arm in _ARMS], current['seed']])
    total = Counter()
    for value in counts.values():
        total.update(value)
    if total['paired'] == 0 or not unique_cohort:
        raise ValueError('GORICAL_CERTIFIED_LEARNING_NO_VERIFIED_MATCH')
    report = dict(schema=SCHEMA, archive_commit=archive_commit, registration_sha256=registration,
                  model_version=MODEL_VERSION, trials=config.trials, official_training_cohort=len(certified),
                  used_certified_races=len(unique_cohort), used_additional_races=len(unique_additions),
                  primary='TRIFECTA_HIT_AT_1', holdout_kind='RETROSPECTIVE_NO_HOLDOUT_LABELS_IN_TRAINING',
                  frozen_forecast_scope_sha256=frozen, baseline_history_before_day=first_holdout,
                  count_by_day={day: dict(value) for day, value in counts.items()}, counts=dict(total),
                  paired_input_result_sha256=digest(bindings), operational_model_changed=False,
                  results=_metric_report(stats))
    metrics = dict(report=report, certified_support_only=_metric_report(supported),
                   additional_support_only=_metric_report(additional))
    return report, metrics
