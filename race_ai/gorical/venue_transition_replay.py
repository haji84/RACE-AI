"""Evaluate the fixed previous-venue hypothesis on historical official originals."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import sha256
import json
from time import perf_counter

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import EXTENDED_RESEARCH_LOOKBACK_DAYS, OfficialHistory, _HistoryHold
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from .certified_rider_learning import _attach_truth
from .model import MODEL_VERSION, SimulationConfig, predict
from .official import T15, _source_bundle
from .replay import seed_for
from .venue_affinity import _score, _summary


SCHEMA = 'GORICAL_OFFICIAL_VENUE_TRANSITION_REPLAY_V1'
ARMS = ('current', 'elapsed', 'distance_elapsed')
_DAY = '2026-12-02'
_ARCHIVE = '20a960e6acdfefadd8d48fc7046201db887cdc7e'
_ORIGINALS = 41
_REGISTRATION = 'docs/evidence/gorical-611/official-venue-transition-registration-20261206.json'
_MENS_CLASSES = ('S', 'A12', 'A3')


def _registered_sample(repo, archive_commit, day, private_pem, *, qualification=False):
    if archive_commit != _ARCHIVE or not private_pem:
        raise ValueError('GORICAL_VENUE_TRANSITION_REGISTRATION')
    if qualification:
        from .venue_transition_qualification import read_registration

        registered = read_registration(repo)
        if day not in registered['days']:
            raise ValueError('GORICAL_VENUE_TRANSITION_REGISTRATION')
        registration, plan = registered['registration_sha256'], registered['days'][day]
    else:
        from .venue_transition import RULE_SHA256

        plan = json.loads((repo / _REGISTRATION).read_bytes())
        registration = checked_sha(plan.pop('registration_sha256'))
        if (day != _DAY or digest(plan) != registration or plan['schema'] != SCHEMA
                or plan['day'] != day or plan['archive_commit'] != archive_commit
                or plan['original_count'] != _ORIGINALS or plan['trials'] != SimulationConfig().trials
                or plan['history_days'] != EXTENDED_RESEARCH_LOOKBACK_DAYS or tuple(plan['arms']) != ARMS
                or plan['rule_sha256'] != RULE_SHA256):
            raise ValueError('GORICAL_VENUE_TRANSITION_REGISTRATION')
    store = records.RecordStore(repo, day, index_commit=archive_commit, reuse_owner_key=True)
    originals = store.index['originals']
    selected = sorted(originals)
    binding = [[race_id, originals[race_id]['evidence_sha256']] for race_id in selected]
    if (store.head != archive_commit or len(binding) != plan['original_count']
            or digest(binding) != plan['original_scope_sha256']):
        raise ValueError('GORICAL_VENUE_TRANSITION_FIXED_SCOPE')
    if qualification:
        raw = archive.read_blob_bytes(store.repo, store.head, store.path, max_bytes=records.MAX_INDEX_BYTES)
        if raw is None or sha256(raw).hexdigest() != plan['index_sha256']:
            raise ValueError('GORICAL_VENUE_TRANSITION_FIXED_SCOPE')
    return store, selected, registration


def _forecast_arms(source):
    from .venue_transition import RULE_SHA256, SCHEMA as TRANSITION_DISTRIBUTION_SCHEMA

    card, history = source.card, source.history
    configuration = SimulationConfig()
    seed, as_of = seed_for(card['race_id']), clock(card['inputs_as_of'])
    cutoff = clock(card['cutoff_at'])
    arms, support = {}, {}
    for arm in ARMS:
        options = {} if arm == 'current' else {'_venue_transition_mode': arm}
        forecast = predict(card, history, seed=seed, config=configuration, **options)
        expected = configuration.forecast_config()
        version, schema = MODEL_VERSION, 'RACE_AI_GORICAL_DISTRIBUTION_V1'
        if arm != 'current':
            version += f'-venue-transition-{arm}'
            schema = TRANSITION_DISTRIBUTION_SCHEMA
            expected.update(venue_transition_mode=arm, venue_transition_rule_sha256=RULE_SHA256)
            support[arm] = forecast['coverage']['venue_transition_eligible_starts']
        if (forecast['race_id'] != card['race_id'] or forecast['seed'] != seed
                or forecast['schema'] != schema or forecast['model_version'] != version
                or clock(forecast['inputs_as_of']) != as_of or clock(forecast['cutoff_at']) != cutoff
                or forecast['simulation']['trials'] != configuration.trials
                or forecast['coverage']['training_races'] != len(history)
                or forecast['config'] != expected):
            raise ValueError('GORICAL_VENUE_TRANSITION_FORECAST_BINDING')
        arms[arm] = forecast
    eligible = support['elapsed']
    if (len({forecast['training_sha256'] for forecast in arms.values()}) != 1
            or type(eligible) is not int or not 0 <= eligible <= len(card['entrants'])
            or support['distance_elapsed'] != eligible
            or (not eligible and any(forecast['trifecta'] != arms['current']['trifecta']
                                     for forecast in arms.values()))):
        raise ValueError('GORICAL_VENUE_TRANSITION_PAIRED_FORECAST_BINDING')
    return arms, eligible


def run_venue_transition(repo, archive_commit, day, private_pem, *, qualification=False):
    from .venue_transition import RULE_SHA256

    started = perf_counter()
    store, selected, registration = _registered_sample(repo, archive_commit, day, private_pem,
                                                       qualification=qualification)
    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    client, venues, cache = GitHubEvidenceClient(), VenueStore.load(), {}
    counts = Counter(registered=len(selected), original_clock_held=0, source_held=0,
                     discipline_held=0, predicted=0, result_held=0, scored=0,
                     eligible_rider_starts=0, eligible_races=0, eligible_races_scored=0,
                     distance_elapsed_changed_distributions_scored=0)
    records.prefetch_original_sources(store, selected)
    cases, commitments = [], []
    for race_id in selected:
        meta = store.index['originals'][race_id]
        at = clock(meta['cutoff_at']) - T15
        if clock(meta['observed_at']) > at:
            counts['original_clock_held'] += 1
            continue
        try:
            source = _source_bundle(store, race_id, private_pem=private_pem, client=client, cache=cache,
                                    reader=reader, venues=venues, at=at.isoformat(),
                                    history_lookback_days=EXTENDED_RESEARCH_LOOKBACK_DAYS)
            if source.card['race_id'] != race_id or clock(source.card['inputs_as_of']) != at:
                raise ValueError('GORICAL_VENUE_TRANSITION_SOURCE_BINDING')
            race_class = source.comparison_args['target']['race_class']
        except (archive.GitCipherArchiveError, OSError):
            raise
        except (_HistoryHold, KeyError, TypeError, ValueError):
            counts['source_held'] += 1
            continue
        if race_class not in _MENS_CLASSES:
            counts['discipline_held'] += 1
            continue
        arms, eligible = _forecast_arms(source)
        counts.update(predicted=1, eligible_rider_starts=eligible, eligible_races=int(eligible > 0))
        commitments.append([race_id, source.comparison_proof, [
            [arm, forecast['input_sha256'], digest(forecast['trifecta'])] for arm, forecast in arms.items()
        ]])
        cases.append((race_id, source.card, arms, eligible))
    frozen = digest(commitments)
    ending = datetime.now(timezone.utc)
    result_index = store.index['results']
    reader._prefetch([(store, store.index['originals'][race_id], result_index[race_id])
                      for race_id, *_ in cases if result_index.get(race_id)], ending)

    scores, outcomes = defaultdict(list), []
    paired = {arm: Counter(gain=0, loss=0, unchanged=0) for arm in
              ('elapsed_vs_current', 'distance_elapsed_vs_current', 'distance_elapsed_vs_elapsed')}
    for race_id, card, arms, eligible in cases:
        try:
            truth, revision = _attach_truth(store, reader, race_id, card, ending)
        except (archive.GitCipherArchiveError, OSError):
            raise
        except (_HistoryHold, KeyError, TypeError, ValueError):
            counts['result_held'] += 1
            continue
        outcomes.append([race_id, revision])
        counts.update(scored=1, eligible_races_scored=int(eligible > 0),
                      distance_elapsed_changed_distributions_scored=int(
                          arms['distance_elapsed']['trifecta'] != arms['elapsed']['trifecta']))
        results = {arm: _score(forecast, truth) for arm, forecast in arms.items()}
        for arm, score in results.items():
            scores[arm].append(score)
        for comparison, changes in paired.items():
            candidate, baseline = comparison.split('_vs_')
            delta = results[candidate][0]['hit1'] - results[baseline][0]['hit1']
            changes['gain' if delta > 0 else 'loss' if delta < 0 else 'unchanged'] += 1

    scope = 'FIXED_RETROSPECTIVE_SAME_OFFICIAL_RACES'
    if qualification:
        from .venue_transition_qualification import DAY_SCOPE
        scope = DAY_SCOPE
    report = dict(schema=SCHEMA, day=day, archive_commit=archive_commit,
                  sample_registration_sha256=registration, venue_transition_rule_sha256=RULE_SHA256,
                  baseline_model_version=MODEL_VERSION, trials=SimulationConfig().trials,
                  history_days=EXTENDED_RESEARCH_LOOKBACK_DAYS, arms=list(ARMS), counts=dict(counts),
                  frozen_forecasts_sha256=frozen, official_outcomes_sha256=digest(outcomes),
                  scope=scope, independent_future_races=0,
                  production_model_changed=False)
    metrics = dict(report=report, metrics={arm: _summary(values) for arm, values in scores.items()},
                   paired_hit1={arm: dict(changes) for arm, changes in paired.items()},
                   elapsed_seconds=perf_counter() - started)
    if qualification:
        # Preserve paired row order and JSON types in the owner-only packet.
        metrics['private_paired_scores'] = {
            arm: [[tickets, ranks, [list(row) for row in top3]] for tickets, ranks, top3 in scores[arm]]
            for arm in ARMS
        }
    return report, metrics
