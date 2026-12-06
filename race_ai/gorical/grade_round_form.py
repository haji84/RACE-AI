"""Compare a joint official grade and round feature on fixed retrospective cards."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import EXTENDED_RESEARCH_LOOKBACK_DAYS, OfficialHistory, _HistoryHold
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from .certified_rider_learning import _attach_truth, _fixed_targets, _registered_learning_study, _roster
from .model import MODEL_VERSION, SimulationConfig, predict
from .official import T15, _prior_scheduled_feature, _source_bundle, official_model_history_record
from .replay import _scores, _summarize, seed_for
from .round_stage import verified_scheduled_race_conditions


SCHEMA = 'GORICAL_OFFICIAL_GRADE_ROUND_FORM_V1'
_REGISTRATION = 'docs/evidence/gorical-611/official-grade-round-form-registration-20261206.json'
_ARMS = ('separate_grade_and_round', 'joint_grade_round')


def _venue_balanced_selection(races, count):
    venues = defaultdict(list)
    for rid in sorted(races, key=lambda value: (digest(value), value)):
        venues[rid[8:10]].append(rid)
    members = [venues[venue] for venue in sorted(venues)]
    balanced = [ids[ordinal] for ordinal in range(max(map(len, members), default=0))
                for ids in members if ordinal < len(ids)]
    return balanced[:count]


def _condition_arms(context, pair):
    grade, stage = pair
    control = {name: value for name, value in context.items() if name != 'grade_round'}
    for name, source in (('grade', grade), ('round_type', stage)):
        if source is not None:
            if control.get(name, source) != source:
                raise ValueError('GORICAL_GRADE_ROUND_CONDITION_MISMATCH')
            control[name] = source
    candidate = dict(control)
    if grade is not None and stage is not None:
        candidate['grade_round'] = f'{grade}/{stage}'
    return control, candidate


def _registration(repo, archive_commit, day):
    parent, parent_ref = _registered_learning_study(repo, archive_commit)
    plan = json.loads((repo / _REGISTRATION).read_bytes())
    registration = checked_sha(plan.pop('registration_sha256'))
    if (plan['schema'] != SCHEMA or digest(plan) != registration or plan['archive_commit'] != archive_commit
            or parent_ref != plan['parent_registration_sha256'] or plan['trials'] != SimulationConfig().trials
            or plan['selection'] != 'VENUE_ROUND_ROBIN_HASH_ORDER_WITHIN_VENUE' or plan['count_per_day'] != 24
            or plan['lookback_days'] != EXTENDED_RESEARCH_LOOKBACK_DAYS
            or plan['evaluation'].keys() != parent['evaluation'].keys() or day not in plan['evaluation']):
        raise ValueError('GORICAL_GRADE_ROUND_REGISTRATION')
    return plan, registration, parent['evaluation'][day]


def _histories(source, target_pair, reader, private_pem, prior_cache):
    by_id = {row['race_id']: row for row in source.comparison_args['history_args']['history_records']}
    at, target_day = source.card['inputs_as_of'], source.comparison_args['target']['day']
    riders = set(_roster(source.card).values())
    separate, joint, supported = [], [], set()
    coverage = Counter(prior_references=len(source.history), prior_verified_pair=0, prior_same_pair=0,
                       prior_other_grade_same_round=0, prior_condition_conflict_held=0)
    for row in source.history:
        prior = by_id[row['race_id']]
        if (checked_day(prior['day']) >= checked_day(target_day)
                or official_model_history_record(prior, at) != row):
            raise ValueError('GORICAL_GRADE_ROUND_PRIOR_BINDING')
        matching_riders = riders.intersection(_roster(row).values())
        pair = None
        if (matching_riders and prior.get('source_verified_at')
                and clock(prior['source_verified_at']) <= clock(prior['cutoff_at']) - T15):
            pair = _prior_scheduled_feature(prior, reader, private_pem, prior_cache,
                                            verified_scheduled_race_conditions)
        try:
            left, right = _condition_arms(row['context'], pair or (None, None))
        except ValueError:
            coverage['prior_condition_conflict_held'] += 1
            left, right = _condition_arms(row['context'], (None, None))
            pair = None
        separate.append(dict(row, context=left))
        joint.append(dict(row, context=right))
        if 'grade_round' in right:
            coverage['prior_verified_pair'] += 1
            if pair == target_pair:
                coverage['prior_same_pair'] += 1
                supported.update(matching_riders)
            elif pair[1] == target_pair[1]:
                coverage['prior_other_grade_same_round'] += 1
    coverage['rider_starts_with_same_pair'] = len(supported)
    return (separate, joint), coverage


def _registered_sample(repo, archive_commit, day, private_pem):
    plan, registration, parent_scope = _registration(repo, archive_commit, day)
    store = records.RecordStore(repo, day, index_commit=archive_commit, reuse_owner_key=True)
    frame = _fixed_targets(store, parent_scope)
    selected = _venue_balanced_selection(frame, plan['count_per_day'])
    binding = [[rid, store.index['originals'][rid]['evidence_sha256']] for rid in selected]
    if (not private_pem or len(selected) != plan['count_per_day']
            or digest(binding) != plan['evaluation'][day]['selected_scope_sha256']):
        raise ValueError('GORICAL_GRADE_ROUND_FIXED_SCOPE')
    return store, frame, selected, registration, plan['lookback_days']


def run_grade_round_form(repo, archive_commit, day, private_pem):
    store, frame, selected, registration, lookback = _registered_sample(repo, archive_commit, day, private_pem)
    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    config, venues, client, source_cache, prior_cache = SimulationConfig(), VenueStore.load(), GitHubEvidenceClient(), {}, {}
    counts = Counter(frame=len(frame), selected=len(selected), original_source_held=0, original_conditions_held=0,
                     verified_target_pair=0, same_pair_history_held=0, prior_references=0,
                     prior_verified_pair=0, prior_same_pair=0, prior_other_grade_same_round=0,
                     prior_condition_conflict_held=0, rider_starts_with_same_pair=0, predicted=0, changed_probability=0,
                     strict_result_held=0, scored=0)
    target_pairs, forecasts = Counter(), []
    records.prefetch_original_sources(store, selected)
    for rid in selected:
        meta = store.index['originals'][rid]
        at = clock(meta['cutoff_at']) - T15
        try:
            if clock(meta['observed_at']) > at:
                raise ValueError('GORICAL_GRADE_ROUND_ORIGINAL_CLOCK')
            source = _source_bundle(store, rid, private_pem=private_pem, client=client, cache=source_cache,
                                    reader=reader, venues=venues, at=at.isoformat(),
                                    history_lookback_days=lookback)
            if source.comparison_args['target']['race_class'] == 'L1':
                raise ValueError('GORICAL_GRADE_ROUND_DISCIPLINE')
        except (archive.GitCipherArchiveError, OSError):
            raise
        except (_HistoryHold, KeyError, TypeError, ValueError):
            counts['original_source_held'] += 1
            continue
        payload = source.comparison_args['payload']
        try:
            pair = verified_scheduled_race_conditions(payload, meta, source_cache[payload['producer_run_id']]['producer'])
            contexts = _condition_arms(source.card['context'], pair)
            if None in pair:
                raise ValueError('GORICAL_GRADE_ROUND_TARGET_PAIR_REQUIRED')
        except (KeyError, TypeError, ValueError):
            counts['original_conditions_held'] += 1
            continue
        counts['verified_target_pair'] += 1
        target_pairs[contexts[1]['grade_round']] += 1
        histories, coverage = _histories(source, pair, reader, private_pem, prior_cache)
        counts.update(coverage)
        if not coverage['prior_same_pair']:
            counts['same_pair_history_held'] += 1
            continue
        seed = seed_for(rid)
        arms = {arm: predict(dict(source.card, context=context), history, seed=seed, config=config)
                for arm, context, history in zip(_ARMS, contexts, histories, strict=True)}
        if any(r['model_version'] != MODEL_VERSION or r['coverage']['training_races'] != len(source.history)
               or r['seed'] != seed or clock(r['inputs_as_of']) != at for r in arms.values()):
            raise ValueError('GORICAL_GRADE_ROUND_FORECAST_BINDING')
        counts['predicted'] += 1
        counts['changed_probability'] += arms[_ARMS[0]]['trifecta'] != arms[_ARMS[1]]['trifecta']
        forecasts.append((rid, source.card, arms))
    frozen = digest([[rid, [[arms[arm]['input_sha256'], digest(arms[arm]['trifecta'])] for arm in _ARMS]]
                     for rid, _, arms in forecasts])
    scores = {arm: defaultdict(list) for arm in _ARMS}
    differences, outcome_bindings = [], []
    end = datetime.now(timezone.utc)
    reader._prefetch([(store, store.index['originals'][rid], store.index['results'][rid])
                      for rid, _, _ in forecasts], end)
    for rid, card, arms in forecasts:
        try:
            truth, revision = _attach_truth(store, reader, rid, card, end)
        except (archive.GitCipherArchiveError, OSError):
            raise
        except (_HistoryHold, KeyError, TypeError, ValueError):
            counts['strict_result_held'] += 1
            continue
        for arm in _ARMS:
            for market, row in _scores(arms[arm], truth, None).items():
                scores[arm][market].append(row)
        differences.append(scores[_ARMS[1]]['trifecta'][-1]['hit1'] - scores[_ARMS[0]]['trifecta'][-1]['hit1'])
        outcome_bindings.append([rid, revision])
        counts['scored'] += 1
    report = dict(schema=SCHEMA, day=day, archive_commit=archive_commit, registration_sha256=registration,
                  model_version=MODEL_VERSION, trials=config.trials, historical_lookback_days=lookback,
                  confidence='ONE_JST_DAY_RETROSPECTIVE', counts=dict(counts), verified_pairs=dict(target_pairs),
                  frozen_forecasts_sha256=frozen, official_outcomes_sha256=digest(outcome_bindings),
                  production_model_changed=False)
    metrics = {arm: {market: _summarize(rows) for market, rows in values.items()} for arm, values in scores.items()}
    paired = dict(main_ticket_improved=differences.count(1), main_ticket_worsened=differences.count(-1))
    if counts['scored'] >= 5:
        report['trifecta'] = {arm: values['trifecta'] for arm, values in metrics.items()}
        report['trifecta_pairing'] = paired
    return report, dict(report=report, metrics=metrics, pairing=paired)
