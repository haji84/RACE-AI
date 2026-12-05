"""Measure an official H-count input prior on one pinned historical cohort."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from math import fsum
import re

from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from .official import T15, _source_bundle, official_history_record, official_race
from .replay import JST, _scores, _summarize, seed_for


PROFILE_HOME_VERSION = 'gorical-official-profile-home-v1'
PROFILE_HOME_PUBLIC_SCHEMA = 'GORICAL_OFFICIAL_PROFILE_HOME_REPLAY_PUBLIC_V1'
PROFILE_HOME_DAY = '2026-12-02'
PROFILE_HOME_ARCHIVE = '20a960e6acdfefadd8d48fc7046201db887cdc7e'
_PRIVATE_SCHEMA = 'GORICAL_OFFICIAL_PROFILE_HOME_REPLAY_PRIVATE_V1'
_LIMIT, _TRIALS = 96, 1000
_IDENTITY = re.compile(r'[0-9]{6}')
_SOURCE_ERROR = 'GORICAL_PROFILE_HOME_OFFICIAL_SOURCE_BINDING'
_MODEL_ERROR = 'GORICAL_PROFILE_HOME_FORECAST_PAIR_BINDING'


def _require(condition, error):
    if not condition:
        raise ValueError(error)


@dataclass(frozen=True)
class _Evidence:
    race_id: str
    cutoff_at: str
    prediction_at: str
    riders: tuple[tuple[int, str, int], ...]
    snapshot_sha256: str
    origin_sha256: str
    source_attestation_sha256: str
    evidence_sha256: str


def _profile_home_evidence(inputs):
    from .model import _card

    card, at = _card(inputs.card)
    source, proof = inputs.comparison_args, inputs.comparison_proof
    target, payload, original, meta = (source[key] for key in ('target', 'payload', 'original', 'original_meta'))
    snapshot = original['snapshot']
    origin = original['origin_receipts']['baseline_origin']
    target_proof = target['source_proof']
    cutoff = clock(card['cutoff_at'])
    projection = official_race(target, at.isoformat())
    race_id = card['race_id']
    source_sha = checked_sha(proof['source_attestation_sha256'])
    origin_sha = checked_sha(proof['official_origin_sha256'])
    snapshot_sha = digest(snapshot)
    cipher_sha = checked_sha(original['baseline_cipher_sha256'])
    _require(at == cutoff - T15 and cutoff.astimezone(JST).date().isoformat() == PROFILE_HOME_DAY
             and target['day'] == payload['day_jst'] == original['day_jst'] == PROFILE_HOME_DAY
             and race_id == target['race_id'] == payload['race_id'] == original['race_id'] == meta['race_id']
             == snapshot['race_id'] == origin['race_id']
             and cutoff == clock(meta['cutoff_at']) == clock(projection['cutoff_at'])
             == clock(snapshot['published_cutoff_at']) == clock(origin['official_cutoff_at'])
             and clock(snapshot['as_of']) <= clock(origin['latest_server_evidence_at'])
             == clock(target['source_verified_at']) <= at and not card['scratches']
             and inputs.card['entrants'] == projection['entrants']
             and snapshot == payload['snapshot'] and snapshot_sha == original['baseline']['source_facts_sha256']
             and cipher_sha == payload['baseline_cipher_sha256'] == meta['baseline_cipher_sha256']
             == origin['cipher_sha256'] == target_proof['baseline_cipher_sha256']
             and origin['state'] == 'GITHUB_PRE_CUTOFF_ORIGIN_VERIFIED'
             and origin_sha == origin['evidence_sha256'] == target_proof['origin_receipt_sha256']
             == digest({key: value for key, value in origin.items() if key != 'evidence_sha256'})
             and source_sha == target['source_attestation_sha256'] == target_proof['source_receipt_sha256']
             and checked_sha(proof['normalized_card_sha256']) == target['input_sha256'], _SOURCE_ERROR)
    riders = []
    for row in snapshot['riders']:
        car, identity, count = (row[key] for key in ('car', 'athlete_id', 'h_count'))
        _require(type(car) is int and type(identity) is str and _IDENTITY.fullmatch(identity)
                 and identity != '000000' and type(count) is int and 0 <= count <= 200, _SOURCE_ERROR)
        riders.append((car, f'official:{identity}', count))
    facts = dict(race_id=race_id, cutoff_at=cutoff.isoformat(), prediction_at=at.isoformat(),
                 riders=tuple(sorted(riders)), snapshot_sha256=snapshot_sha, origin_sha256=origin_sha,
                 source_attestation_sha256=source_sha)
    evidence = _Evidence(**facts, evidence_sha256=digest(dict(rule=PROFILE_HOME_VERSION, **facts)))
    profile_home_shifts(evidence, card, at)
    return evidence


def profile_home_shifts(evidence, card, as_of):
    """Center the fixed official home-count prior over the exact captured field."""
    _require(isinstance(evidence, _Evidence), _SOURCE_ERROR)
    facts = asdict(evidence)
    bound_sha = facts.pop('evidence_sha256')
    for marker in (evidence.snapshot_sha256, evidence.origin_sha256, evidence.source_attestation_sha256):
        checked_sha(marker)
    _require(bound_sha == digest(dict(rule=PROFILE_HOME_VERSION, **facts))
             and evidence.race_id == card['race_id'] and evidence.cutoff_at == card['cutoff_at']
             and evidence.prediction_at == card['inputs_as_of']
             and as_of == clock(evidence.prediction_at) == clock(card['cutoff_at']) - T15
             and type(evidence.riders) is tuple
             and all(type(row) is tuple and len(row) == 3 and type(row[0]) is int
                     and type(row[2]) is int and 0 <= row[2] <= 200 for row in evidence.riders)
             and tuple((car, rider) for car, rider, _ in evidence.riders)
             == tuple((car, row['rider_id']) for car, row in sorted(card['cars'].items())), _SOURCE_ERROR)
    if len({count for _, _, count in evidence.riders}) == 1:
        return {}
    ratios = {car: count / (count + 8) for car, _, count in evidence.riders}
    field_mean = fsum(ratios.values()) / len(ratios)
    return {car: .16 * (ratio - field_mean) for car, ratio in ratios.items()}


def _forecasts(inputs, evidence, *, predict, config, base_version):
    seed = seed_for(evidence.race_id)
    options = dict(seed=seed, config=config)
    current = predict(inputs.card, inputs.history, **options)
    candidate = predict(inputs.card, inputs.history, _profile_home_evidence=evidence, **options)
    _require(current['model_version'] == base_version and candidate['model_version'] == PROFILE_HOME_VERSION
             and candidate['config']['profile_home_evidence_sha256'] == evidence.evidence_sha256
             and current['input_sha256'] != candidate['input_sha256']
             and current['training_sha256'] == candidate['training_sha256']
             and all(arm['race_id'] == evidence.race_id and arm['cutoff_at'] == evidence.cutoff_at
                     and arm['inputs_as_of'] == evidence.prediction_at and arm['seed'] == seed
                     and arm['simulation']['trials'] == _TRIALS for arm in (current, candidate))
             and all(current['phases'][phase] == candidate['phases'][phase] for phase in ('INITIAL', 'BELL')),
             _MODEL_ERROR)
    return current, candidate


def run_profile_home_replay(repo, day, *, index_commit, private_pem):
    """Replay both arms at identical T−15 inputs before reading official B and finish."""
    from race_ai import keirin_official_nationwide_records as records
    from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
    from race_ai.keirin_nationwide_cipher_history import GitCipherArchiveError
    from research.chatgpt_dt_r1.official_history import OfficialHistory
    from research.chatgpt_dt_r1.venues import VenueStore

    from .model import MODEL_VERSION, SimulationConfig, _card, predict

    _require((day, index_commit) == (PROFILE_HOME_DAY, PROFILE_HOME_ARCHIVE) and bool(private_pem),
             'GORICAL_PROFILE_HOME_REGISTERED_SCOPE_REQUIRED')
    boundary = datetime.combine(checked_day(day) + timedelta(days=1), time(), JST).astimezone(timezone.utc)
    _require(boundary <= datetime.now(JST), 'GORICAL_PROFILE_HOME_REGISTERED_SCOPE_NOT_CLOSED')
    store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
    _require(store.head == index_commit, 'GORICAL_PROFILE_HOME_OFFICIAL_INDEX_CHANGED')
    selected = sorted(store.index['originals'], key=lambda race_id: (seed_for(race_id), race_id))[:_LIMIT]
    coverage = Counter(attempted=len(selected), indexed_result_held=0, source_held=0, profile_held=0,
                       profile_no_variation_held=0, admitted=0, simulated_pairs=0, official_result_held=0,
                       strict_finish_held=0, official_back_held=0, paired_races=0,
                       changed_final_home_distributions=0, changed_trifecta_distributions=0)
    needed = {}
    for race_id in selected:
        cutoff = clock(store.index['originals'][race_id]['cutoff_at'])
        versions = [row for row in store.index['results'].get(race_id, ()) if clock(row['observed_at']) < boundary]
        if not any(cutoff < clock(row['observed_at']) for row in versions):
            coverage['indexed_result_held'] += 1
            continue
        needed[race_id] = cutoff, versions
    records.prefetch_original_sources(store, needed)
    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    client, cache, venues = GitHubEvidenceClient(), {}, VenueStore.load()
    config = SimulationConfig(trials=_TRIALS, max_trials=_TRIALS)
    forecasts = {}
    for race_id, (cutoff, _) in needed.items():
        try:
            inputs = _source_bundle(store, race_id, private_pem=private_pem, client=client, cache=cache,
                                    reader=reader, venues=venues, at=(cutoff - T15).isoformat())
        except GitCipherArchiveError:
            raise
        except (KeyError, TypeError, ValueError, OSError):
            coverage['source_held'] += 1
            continue
        try:
            evidence = _profile_home_evidence(inputs)
        except (KeyError, TypeError, ValueError):
            coverage['profile_held'] += 1
            continue
        if not profile_home_shifts(evidence, *_card(inputs.card)):
            coverage['profile_no_variation_held'] += 1
            continue
        coverage['admitted'] += 1
        forecasts[race_id] = evidence, _forecasts(inputs, evidence, predict=predict, config=config,
                                                 base_version=MODEL_VERSION)
    coverage['simulated_pairs'] = len(forecasts)

    pairs = defaultdict(list)
    lineage = []
    for race_id, (evidence, (current, candidate)) in forecasts.items():
        _, versions = needed[race_id]
        try:
            row = reader._latest(store, store.index['originals'][race_id], versions, boundary)
            _require(row is not None and row['race_id'] == race_id and clock(row['cutoff_at']).isoformat()
                     == evidence.cutoff_at and checked_sha(row['result_revision_evidence_sha256'])
                     == versions[-1]['evidence_sha256'], 'GORICAL_PROFILE_HOME_RESULT_BINDING')
            truth = official_history_record(row, boundary.isoformat())
        except GitCipherArchiveError:
            raise
        except (KeyError, TypeError, ValueError, OSError):
            coverage['official_result_held'] += 1
            continue
        if truth is None:
            coverage['strict_finish_held'] += 1
            continue
        back = truth['back_leader']
        if type(back) is not int or back not in truth['finish'] or truth['back_leader_source'] != 'official':
            coverage['official_back_held'] += 1
            continue
        coverage['changed_final_home_distributions'] += current['phases']['FINAL_HOME']['leader'] != (
            candidate['phases']['FINAL_HOME']['leader'])
        coverage['changed_trifecta_distributions'] += current['trifecta'] != candidate['trifecta']
        current_scores = _scores(current, truth['finish'], back)
        candidate_scores = _scores(candidate, truth['finish'], back)
        for market in ('trifecta', 'back_leader'):
            pairs[market].append((current_scores[market], candidate_scores[market]))
        lineage.append(dict(profile_evidence_sha256=evidence.evidence_sha256, training_sha256=current['training_sha256'],
                            current_input_sha256=current['input_sha256'], candidate_input_sha256=candidate['input_sha256'],
                            official_result_sha256=row['result_revision_evidence_sha256']))
    coverage['paired_races'] = len(lineage)
    scores = {'current': {}, 'candidate': {}}
    for market, results in pairs.items():
        scores['current'][market], scores['candidate'][market] = map(_summarize, zip(*results, strict=True))
    primary_direction = 'HELD'
    if lineage:
        delta = scores['candidate']['trifecta']['hit1'] - scores['current']['trifecta']['hit1']
        primary_direction = 'HIGHER' if delta > 0 else 'LOWER' if delta < 0 else 'UNCHANGED'
    common = dict(day=day, archive_commit=index_commit, model_version=PROFILE_HOME_VERSION,
                  primary_metric='TRIFECTA_HIT_AT_1', state='SCORED_RESEARCH_ONLY' if lineage else 'HELD_NO_PAIRED_RESULTS',
                  coverage=dict(coverage),
                  trials_per_arm=_TRIALS, independent_future_races=0,
                  operational_model_changed=False)
    private = dict(schema=_PRIVATE_SCHEMA, **common, primary_metric_direction=primary_direction,
                   scores=scores, lineage=lineage)
    private['evidence_sha256'] = digest(private)
    public = dict(schema=PROFILE_HOME_PUBLIC_SCHEMA, **common,
                  primary_metric_direction='HELD_SINGLE_PAIR' if len(lineage) == 1 else primary_direction,
                  private_evidence_sha256=private['evidence_sha256'])
    public['evidence_sha256'] = digest(public)
    return public, private
