"""Compare cutoff-verified rider affinity scopes on a fixed official replay sample."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from math import fsum
from time import perf_counter

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import OfficialHistory, _HistoryHold
from research.chatgpt_dt_r1.policy import clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from .certified_rider_learning import _attach_truth, _roster
from .grade_round_form import _registered_sample
from .model import MODEL_VERSION, SimulationConfig, _venue_affinity_relation, predict
from .official import T15, _complete_geometry, _source_bundle, _with_historical_geometry
from .replay import _summarize, race_metrics, seed_for


SCHEMA = 'GORICAL_OFFICIAL_VENUE_AFFINITY_REPLAY_V1'
_MODES = ('current', 'nationwide', 'circumference', 'venue', 'hierarchical')


def _geographic_support(card, history):
    target_riders = set(_roster(card).values())
    supported = {'venue': set(), 'peer': set()}
    for prior in history:
        relation = _venue_affinity_relation(card['context'], prior['context'])
        if relation is not None:
            supported[relation].update(target_riders.intersection(_roster(prior).values()))
    return {relation: len(riders) for relation, riders in supported.items()}


def _planned_modes(support):
    # Share a simulation exactly when no rider can distinguish the two scopes.
    modes = dict(zip(_MODES, _MODES))
    if not support['venue']:
        modes['venue'] = 'nationwide'
        modes['hierarchical'] = 'circumference' if support['peer'] else 'nationwide'
    if not support['peer']:
        modes['circumference'] = modes['hierarchical'] = modes['venue']
    return modes


def _score(prediction, finish):
    trifecta = race_metrics(prediction['trifecta'], finish[:3], additional_cutoffs=(2, 9, 12))
    riders = prediction['marginals']
    top3 = sorted(riders, key=lambda car: (-riders[car]['top3'], int(car)))[:3]
    truth = set(map(str, finish[:3]))
    ranks = {}
    for index, label in enumerate(('first', 'second', 'third')):
        pick = min(riders, key=lambda car: (-riders[car]['ranks'][index], int(car)))
        ranks[label] = int(int(pick) == finish[index])
    ranks['top3_captured'] = len(truth.intersection(top3))
    return trifecta, ranks, [(rider['top3'], int(car in truth)) for car, rider in riders.items()]


def _summary(rows):
    trifecta, rank_rows, top3 = zip(*rows, strict=True)
    calibration = defaultdict(list)
    for riders in top3:
        for probability, actual in riders:
            calibration[min(int(10 * probability), 9)].append((probability, actual))
    starts = sum(map(len, calibration.values()))
    brier = fsum((p - y) ** 2 for group in calibration.values() for p, y in group) / starts
    ece = fsum(abs(fsum(p - y for p, y in group)) for group in calibration.values()) / starts
    return dict(trifecta=_summarize(trifecta), finish_counts={key: sum(row[key] for row in rank_rows)
                                                            for key in rank_rows[0]},
                top3_rider_starts=starts, top3_brier=brier, top3_ece_10_equal_width=ece)


def _forecast_modes(source, history, support):
    card = source.card
    seed, at = seed_for(card['race_id']), clock(card['inputs_as_of'])
    modes, computed = _planned_modes(support), {}
    config = SimulationConfig()
    for scope in dict.fromkeys(modes.values()):
        rows = source.history if scope == 'current' else history
        prediction = predict(card, rows, seed=seed, config=config, _venue_affinity_mode=scope)
        version, diagnostic_config = MODEL_VERSION, config.forecast_config()
        if scope != 'current':
            version += f'-venue-affinity-{scope}'
            diagnostic_config['venue_affinity_mode'] = scope
        if (prediction['model_version'] != version or prediction['coverage']['training_races'] != len(rows)
                or prediction['config'] != diagnostic_config or prediction['seed'] != seed
                or prediction['simulation']['trials'] != config.trials or clock(prediction['inputs_as_of']) != at):
            raise ValueError('GORICAL_VENUE_AFFINITY_FORECAST_BINDING')
        computed[scope] = prediction
    return {mode: computed[actual] for mode, actual in modes.items()}, modes


def run_venue_affinity(repo, archive_commit, day, private_pem):
    started = perf_counter()
    store, frame, selected, registration, lookback = _registered_sample(repo, archive_commit, day, private_pem)
    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    client, venues, cache = GitHubEvidenceClient(), VenueStore.load(), {}
    counts = Counter(frame=len(frame), selected=len(selected), source_held=0, geographic_provenance_held=0,
                     result_held=0, scored=0, simulations=0)
    groups, cases = defaultdict(Counter), []
    records.prefetch_original_sources(store, selected)
    for rid in selected:
        meta = store.index['originals'][rid]
        at = clock(meta['cutoff_at']) - T15
        try:
            if clock(meta['observed_at']) > at:
                raise ValueError('GORICAL_VENUE_AFFINITY_ORIGINAL_CLOCK')
            source = _source_bundle(store, rid, private_pem=private_pem, client=client, cache=cache,
                                    reader=reader, venues=venues, at=at.isoformat(), history_lookback_days=lookback)
            if source.comparison_args['target']['race_class'] == 'L1':
                raise ValueError('GORICAL_VENUE_AFFINITY_DISCIPLINE')
        except (archive.GitCipherArchiveError, OSError):
            raise
        except (_HistoryHold, KeyError, TypeError, ValueError):
            counts['source_held'] += 1
            continue
        geometry = _complete_geometry(source.card['context'])
        length, history = 'unknown', source.history
        if geometry is not None:
            length = f"{geometry['lap_m']:g}"
            try:
                history, _ = _with_historical_geometry(source, venues, geometry)
            except (archive.GitCipherArchiveError, OSError):
                raise
            except (_HistoryHold, KeyError, TypeError, ValueError):
                counts['geographic_provenance_held'] += 1
                continue
        support = _geographic_support(source.card, history)
        arms, modes = _forecast_modes(source, history, support)
        counts['simulations'] += len(set(modes.values()))
        groups[length]['predicted'] += 1
        cases.append((rid, source.card, length, support, arms, modes))
    frozen = digest([[rid, [[mode, modes[mode], arms[mode]['input_sha256'], digest(arms[mode]['trifecta'])]
                            for mode in _MODES]] for rid, _, _, _, arms, modes in cases])
    ending = datetime.now(timezone.utc)
    reader._prefetch([(store, store.index['originals'][rid], store.index['results'][rid])
                      for rid, *_ in cases], ending)
    by_group, outcomes = defaultdict(lambda: defaultdict(list)), []
    changes = {mode: Counter(nationwide_fallback=0, distribution_changed=0, hit1_gain=0, hit1_loss=0)
               for mode in _MODES}
    for rid, card, length, support, arms, modes in cases:
        try:
            truth, revision = _attach_truth(store, reader, rid, card, ending)
        except (archive.GitCipherArchiveError, OSError):
            raise
        except (_HistoryHold, KeyError, TypeError, ValueError):
            counts['result_held'] += 1
            continue
        counts['scored'] += 1
        groups[length].update(scored=1, same_venue_rider_starts=support['venue'], peer_rider_starts=support['peer'],
                              no_geographic_history=int(not any(support.values())))
        outcomes.append([rid, revision])
        scores = {mode: _score(arms[mode], truth) for mode in set(modes.values())}
        nationwide = arms['nationwide']['trifecta']
        for mode, actual in modes.items():
            score = scores[actual]
            for group in ('all', f'lap:{length}', f"venue:{card['context'].get('venue', 'unknown')}"):
                by_group[group][mode].append(score)
            delta = score[0]['hit1'] - scores['nationwide'][0]['hit1']
            changes[mode].update(nationwide_fallback=int(actual == 'nationwide'),
                                 distribution_changed=int(arms[mode]['trifecta'] != nationwide),
                                 hit1_gain=int(delta == 1), hit1_loss=int(delta == -1))
    metrics = {group: {mode: _summary(scores) for mode, scores in group_scores.items()}
               for group, group_scores in by_group.items()}
    report = dict(schema=SCHEMA, day=day, archive_commit=archive_commit, sample_registration_sha256=registration,
                  model_version=MODEL_VERSION, trials=SimulationConfig().trials, history_days=lookback,
                  modes=list(_MODES), counts=dict(counts), circumference_coverage={k: dict(v) for k, v in groups.items()},
                  frozen_forecasts_sha256=frozen, official_outcomes_sha256=digest(outcomes),
                  scope='RETROSPECTIVE_PAIRED_OFFICIAL_RESULTS',
                  history_policy='PREVIOUS_JST_DAYS_AVAILABLE_BY_OWN_T15_INCLUDING_EARLIER_EVALUATION_DAYS',
                  production_model_changed=False,
                  nationwide_fallback_races={mode: delta['nationwide_fallback'] for mode, delta in changes.items()
                                             if mode not in ('current', 'nationwide')})
    if counts['scored'] >= 5:
        report['trifecta'] = {mode: stats['trifecta'] for mode, stats in metrics['all'].items()}
    return report, dict(report=report, metrics=metrics, compared_to_nationwide={k: dict(v) for k, v in changes.items()},
                        elapsed_seconds=perf_counter() - started)
