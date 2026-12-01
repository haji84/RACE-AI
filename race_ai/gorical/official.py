"""An independent model's read-only adapter to RACE-AI's official archives."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import perf_counter

from research.chatgpt_dt_r1.policy import check_race_day, clock, digest

from .replay import JST, _scores, _summarize, seed_for

OFFICIAL_REPLAY = 'REPLAY_OF_AUTHENTICATED_OFFICIAL_INPUTS'
T15 = timedelta(minutes=15)
_CUTOFF_BANDS = (('morning', 6, 12), ('afternoon', 12, 18), ('evening', 18, 21), ('late', 21, 6))


@dataclass(frozen=True)
class OfficialInputs:
    card: dict
    history: list
    comparison_args: dict | None = None
    comparison_proof: dict | None = None


@dataclass(frozen=True)
class _VerifiedHistoryReceipt:
    receipt: dict

    def __call__(self, packet):
        if digest(packet) != self.receipt['payload_sha256']:
            raise ValueError('GORICAL_COMPARATOR_HISTORY_REQUEST_CHANGED')
        return self.receipt


def _entrants(row):
    return [dict(number=rider['car'], rider_id='official:' + rider['official_registration_id'],
                 pre_rating=rider['competition_points'], age=rider.get('age'), style=rider.get('style'))
            for rider in row['riders']]


def _context(row, venues=None, at=None):
    outcome = dict(venue=row['venue_code'], round_type=row.get('race_type'), grade=row.get('meeting_grade'))
    month = int(row['day'][5:7])
    outcome['season'] = ('winter', 'spring', 'summer', 'autumn')[month % 12 // 3]
    if venues is not None:
        geometry = venues.features(row['venue_code'], row['day'], at)
        outcome.update(lap_m=geometry['venue_circumference_m'], straight_m=geometry['venue_straight_m'],
                       bank_angle_deg=geometry['venue_cant_deg'], home_direction_deg=geometry['venue_home_bearing_deg'])
    return {key: value for key, value in outcome.items() if value is not None}


def official_race(row, prediction_at, *, venues=None):
    """Project an existing re-admitted official input for the model."""
    at, cutoff = clock(prediction_at), clock(row['cutoff_at'])
    if (row.get('source_admission_status') != 'ADMITTED' or
            row.get('source_available_at_verified') is not True or
            row.get('pre_cutoff_authenticated') is not True or
            not clock(row['source_verified_at']) <= at <= cutoff - T15):
        raise ValueError('GORICAL_OFFICIAL_SOURCE_NOT_AVAILABLE_BY_T15')
    race = dict(race_id=row['race_id'], cutoff_at=row['cutoff_at'], inputs_as_of=at.isoformat(),
                entrants=_entrants(row), context=_context(row, venues, prediction_at))
    if row.get('lines_known'):
        race['lines'] = row['line_groups']
    return race


def official_history_record(row, prediction_at):
    """Admit strict finishes available to the reader before the input clock."""
    if (row.get('source_admission_status') != 'ADMITTED' or
            row.get('result_admission_status') != 'ADMITTED' or row.get('official_result_authenticated') is not True):
        return None
    available = clock(row['result_at'])
    if not clock(row['cutoff_at']) < available < clock(prediction_at):
        return None
    entrants = _entrants(row)
    results = row['result_rows']
    if len(results) != len(entrants) or any(
        r['status'] != 'FINISHED' or type(r['rank']) is not int for r in results
    ):
        return None
    ordered = sorted(results, key=lambda r: r['rank'])
    finish = [r['car'] for r in ordered]
    if (set(finish) != {r['number'] for r in entrants} or
            [r['rank'] for r in ordered] != list(range(1, len(entrants) + 1))):
        return None
    return dict(race_id=row['race_id'], activity_day=row['day'], available_at=available.isoformat(), entrants=entrants,
                context=_context(row), finish=finish, back_leader=row.get('official_back_leader_car'),
                back_leader_source='official')


def _source_bundle(store, race_id, *, private_pem, client, cache, reader, venues, at):
    # Both the source and prior-result verifier come from the existing chain.
    # GORICAL consumes its facts without invoking an existing forecast model.
    from race_ai import keirin_official_nationwide_records as records
    from research.chatgpt_dt_r1 import official_inputs
    from scripts.keirin_dt_r1_future_shadow import _source_verifier

    meta = store.index['originals'][race_id]
    payload = store.read(meta, private_pem)
    original, _ = records.admit_original(store, payload, private_pem, origin_client=client, packet_cache=cache)
    target = official_inputs.project(payload, original, prediction_at=at,
        source_verifier=_source_verifier(store, payload, private_pem, client, cache, {}))
    support = reader._arguments_for_target(target, at)
    history_receipt = None

    def verify_history(packet):
        nonlocal history_receipt
        receipt = support['history_verifier'](packet)
        history_receipt = _VerifiedHistoryReceipt(receipt)
        return receipt

    history, verified_history = official_inputs._history(support['history_records'], target, at, verify_history)
    card, projected_history = official_race(target, at, venues=venues), [
        projected for row in history if (projected := official_history_record(row, at)) is not None
    ]
    return OfficialInputs(card, projected_history,
        dict(payload=payload, original=original, original_meta=meta, target=target,
             history_args=dict(history_records=history, history_verifier=history_receipt)),
        dict(normalized_card_sha256=target['input_sha256'],
             source_attestation_sha256=target['source_attestation_sha256'],
             official_origin_sha256=target['source_proof']['origin_receipt_sha256'],
             history_snapshot_sha256=verified_history['history_snapshot_sha256'],
             history_receipt_sha256=verified_history['verification_receipt_sha256'],
             history_races=verified_history['history_races']))


def _cutoff_band(day, cutoff_at):
    check_race_day(day, cutoff_at)
    hour = clock(cutoff_at).astimezone(JST).hour
    for name, start, end in _CUTOFF_BANDS:
        if start <= hour < end or start > end and (hour >= start or hour < end):
            return name
    raise ValueError('GORICAL_OFFICIAL_CUTOFF_BAND_UNAVAILABLE')


def _with_cutoff_time_band(inputs, original_meta):
    """Add only the verified archive clock feature to the research candidate."""
    source = inputs.comparison_args
    target = source['target']
    target_cutoff = original_meta['cutoff_at']
    if (target['source_admission_status'] != 'ADMITTED' or target['pre_cutoff_authenticated'] is not True
            or not target['race_id'] == original_meta['race_id'] == inputs.card['race_id']
            or not clock(target_cutoff) == clock(inputs.card['cutoff_at']) == clock(target['cutoff_at'])
            == clock(target['published_cutoff_at'])):
        raise ValueError('GORICAL_OFFICIAL_TARGET_CUTOFF_LINKAGE')
    band = _cutoff_band(target['day'], target_cutoff)
    card = dict(inputs.card, context=dict(inputs.card['context'], time_band=band))

    # The existing independent history verifier already bound these raw
    # projections to authentic original and result revisions at input time.
    source_history = source['history_args']['history_records']
    by_id = {row['race_id']: row for row in source_history}
    if len(by_id) != len(source_history):
        raise ValueError('GORICAL_OFFICIAL_HISTORY_CUTOFF_LINKAGE')
    history, prior_riders, same_band_riders = [], set(), set()
    input_at = clock(card['inputs_as_of'])
    support = Counter()
    for projected in inputs.history:
        row = by_id[projected['race_id']]
        if (row['source_admission_status'] != 'ADMITTED' or row['source_available_at_verified'] is not True
                or row['official_result_authenticated'] is not True
                or row['day'] != projected['activity_day'] or row['day'] >= target['day']
                or not clock(row['cutoff_at']) < clock(row['result_at']) == clock(projected['available_at']) < input_at
                or _entrants(row) != projected['entrants']
                or ('published_cutoff_at' in row and clock(row['published_cutoff_at']) != clock(row['cutoff_at']))):
            raise ValueError('GORICAL_OFFICIAL_HISTORY_CUTOFF_LINKAGE')
        prior_band = _cutoff_band(row['day'], row['cutoff_at'])
        history.append(dict(projected, context=dict(projected['context'], time_band=prior_band)))
        riders = {entrant['rider_id'] for entrant in projected['entrants']}
        prior_riders.update(riders)
        if prior_band == band:
            support['same_band_history_race_references'] += 1
            same_band_riders.update(riders)
    target_riders = {entrants['rider_id'] for entrants in card['entrants']}
    support.update(rider_starts=len(target_riders), history_race_references=len(history),
                   rider_starts_with_prior_history=len(target_riders & prior_riders),
                   rider_starts_with_same_band_history=len(target_riders & same_band_riders),
                   target_races_with_same_band_history=int(bool(target_riders & same_band_riders)))
    return card, history, band, support


def _cutoff_time_band_report(coverage, target_bands, matched):
    scores = {'current': {}, 'candidate': {}}
    for measure, pairs in matched.items():
        current, candidate = map(_summarize, zip(*pairs, strict=True))
        scores['current'][measure] = current
        scores['candidate'][measure] = candidate
    state = 'HOLD_NO_VALIDATED_CANDIDATE_INPUTS'
    if coverage['candidate_inputs']:
        state = 'HOLD_NO_CANDIDATE_FORECASTS'
    if coverage['candidate_forecasts']:
        state = 'HOLD_NO_PAIRED_OFFICIAL_RESULTS'
    if matched:
        state = 'PAIRED_RETROSPECTIVE_RESULTS'
    return dict(
        state=state, feature='time_band', feature_rule='AUTHENTICATED_ORIGINAL_CUTOFF_JST_V1',
        bins={name: dict(start_jst=f'{start:02}:00', end_jst_exclusive=f'{end:02}:00')
              for name, start, end in _CUTOFF_BANDS},
        coverage=dict(coverage), candidate_input_races_by_band=dict(sorted(target_bands.items())),
        scores=scores,
        candidate_minus_current_log_loss={
            market: scores['candidate'][market]['log_loss'] - scores['current'][market]['log_loss']
            for market in scores['candidate']
        },
        paired_jst_day_log_loss_ci95=dict.fromkeys(matched),
        independent_future_races=0,
    )


def run_official_replay(*, repo, day, index_commit, private_pem, count, predict, config,
                        compare_cutoff_time_band=False):
    """Recompute at T−15; select official truth after all forecasts are formed."""
    from race_ai import keirin_official_nationwide_records as records
    from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
    from research.chatgpt_dt_r1.official_history import OfficialHistory, _HistoryHold
    from research.chatgpt_dt_r1.venues import VenueStore

    if not 1 <= count <= 96 or not private_pem:
        raise ValueError('GORICAL_OFFICIAL_REPLAY_REQUIRES_EXISTING_OWNER_KEY_AND_BOUNDED_SAMPLE')
    started = perf_counter()
    store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    client, cache = GitHubEvidenceClient(), {}
    venues = VenueStore.load()
    ids = sorted(store.index['originals'])
    records.prefetch_original_sources(store, ids[:count])
    cases, banded = {}, {}
    coverage = Counter()
    band_coverage = Counter(dict(candidate_inputs=0, candidate_forecasts=0, paired_official_results=0))
    target_bands = Counter()
    model_version = None
    for race_id in ids[:count]:
        meta = store.index['originals'][race_id]
        at = (clock(meta['cutoff_at']) - T15).isoformat()
        try:
            inputs = _source_bundle(store, race_id, private_pem=private_pem, client=client, cache=cache,
                                    reader=reader, venues=venues, at=at)
        except (KeyError, ValueError, OSError):
            coverage['official_source_or_history_held'] += 1
            continue
        seed = seed_for(race_id)
        prediction = predict(inputs.card, inputs.history, seed=seed, config=config)
        cases[race_id] = prediction
        model_version = prediction['model_version']
        coverage['input_races_with_prior_history'] += bool(inputs.history)
        coverage['training_race_references'] += len(inputs.history)
        if compare_cutoff_time_band:
            try:
                card, history, band, support = _with_cutoff_time_band(inputs, meta)
            except (KeyError, TypeError, ValueError):
                band_coverage['official_cutoff_linkage_held'] += 1
                continue
            target_bands[band] += 1
            band_coverage.update(support)
            band_coverage['candidate_inputs'] += 1
            try:
                candidate = predict(card, history, seed=seed, config=config)
                if candidate['model_version'] != model_version:
                    raise ValueError('GORICAL_OFFICIAL_CANDIDATE_MODEL_CHANGED')
            except (KeyError, TypeError, ValueError, ArithmeticError):
                band_coverage['candidate_forecast_held'] += 1
                continue
            banded[race_id] = candidate
            band_coverage['candidate_forecasts'] += 1
    measured, matched = defaultdict(list), defaultdict(list)
    scored_at = datetime.now(timezone.utc)
    for race_id, prediction in cases.items():
        meta = store.index['originals'][race_id]
        try:
            row = reader._latest(store, meta, store.index['results'].get(race_id, []), scored_at)
            truth = official_history_record(row, scored_at.isoformat()) if row else None
        except (_HistoryHold, KeyError, ValueError):
            truth = None
        if truth is None:
            coverage['normal_official_result_unavailable'] += 1
            if race_id in banded:
                band_coverage['candidate_official_result_held'] += 1
            continue
        current = _scores(prediction, truth['finish'], truth['back_leader'])
        for outcome, score in current.items():
            measured[outcome].append(score)
        if race_id in banded:
            try:
                candidate_scores = _scores(banded[race_id], truth['finish'], truth['back_leader'])
                if set(candidate_scores) != set(current):
                    raise ValueError('GORICAL_OFFICIAL_CANDIDATE_SCORES_CHANGED')
            except (KeyError, TypeError, ValueError, ArithmeticError):
                band_coverage['candidate_scoring_held'] += 1
                continue
            for outcome, score in current.items():
                matched[outcome].append((score, candidate_scores[outcome]))
            band_coverage['paired_official_results'] += 1
    report = dict(
        schema='GORICAL_OFFICIAL_REPLAY_V1', scope=OFFICIAL_REPLAY, day=day, archive_commit=store.head,
        model_version=model_version, saved_input_candidates=len(ids), attempted=min(count, len(ids)),
        replayed_inputs=len(cases), genuine_gorical_pre_cutoff_originals=0, coverage=dict(coverage),
        scores={key: _summarize(values) for key, values in measured.items()},
        elapsed_seconds=round(perf_counter() - started, 3),
    )
    if compare_cutoff_time_band:
        report['cutoff_time_band_comparison'] = _cutoff_time_band_report(band_coverage, target_bands, matched)
    return report
