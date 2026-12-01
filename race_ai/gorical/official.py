"""An independent model's read-only adapter to RACE-AI's official archives."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import perf_counter

from research.chatgpt_dt_r1.policy import clock, digest

from .replay import _scores, _summarize, seed_for

OFFICIAL_REPLAY = 'REPLAY_OF_AUTHENTICATED_OFFICIAL_INPUTS'
T15 = timedelta(minutes=15)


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


def run_official_replay(*, repo, day, index_commit, private_pem, count, predict, config):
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
    cases = {}
    coverage = Counter()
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
    measured = defaultdict(list)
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
            continue
        for outcome, score in _scores(prediction, truth['finish'], truth['back_leader']).items():
            measured[outcome].append(score)
    return dict(
        schema='GORICAL_OFFICIAL_REPLAY_V1', scope=OFFICIAL_REPLAY, day=day, archive_commit=store.head,
        model_version=model_version, saved_input_candidates=len(ids), attempted=min(count, len(ids)),
        replayed_inputs=len(cases), genuine_gorical_pre_cutoff_originals=0, coverage=dict(coverage),
        scores={key: _summarize(values) for key, values in measured.items()},
        elapsed_seconds=round(perf_counter() - started, 3),
    )
