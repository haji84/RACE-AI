"""Freeze a bounded research pair with official inputs and older certified rider history."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from itertools import permutations
import json
from math import fsum, isclose
import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import LOOKBACK_DAYS, OfficialHistory, _HistoryHold
from research.chatgpt_dt_r1.policy import check_race_day, checked_day, checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueGeometry, VenueStore

from .certified_rider_learning import (_certified_history, _paired_forecasts, _registered_learning_study,
                                      _roster, _training_arms)
from .evolution import ordered_half_count_score_inputs
from .model import MODEL_VERSION, SimulationConfig
from .official import T15, _complete_geometry, _HISTORICAL_GEOMETRY, _source_bundle
from .retained_mens_rider_venue import (ARCHIVE_PIN as FIT_HISTORY_PIN, FIT_HISTORY_MANIFEST_SHA256,
                                       _qualified_fit_history)
from .score_privacy import CERTIFIED_HISTORY_CAPTURE_SCOPE, open_score_metrics, seal_score_metrics


SCHEMA = 'GORICAL_OLDER_CERTIFIED_HISTORY_CAPTURE_V1'
_PRIVATE = 'GORICAL_OLDER_CERTIFIED_HISTORY_CAPTURE_PRIVATE_V1'
_REGISTRATION = 'docs/evidence/gorical-611/certified-history-capture-registration-20261206.json'
_DATED_REGISTRATION = 'docs/evidence/gorical-611/dated-venue-future-registration-20261207.json'
_DATED_REGISTRATION_SHA256 = '33cdaaef9115480fc54c3f943c0176815881d141f80f48902959e105bf8f4f5e'
_DATED_TARGET_ARCHIVE = '5be40564df865b594d3d0b7c9526fb785448b9f7'
_DATED_VARIANT = 'RETAINED_DATED_KOKURA_VENUE_V1'
_MODEL_ARMS = ('current_7d', 'with_certified')
_CALIBRATED = 'certified_half_count'
_DATED_ARM = 'with_dated_venue'


def _now():
    return datetime.now(timezone.utc)


def _require_before(value, deadline):
    instant = clock(value) if isinstance(value, str) else value
    if instant >= deadline:
        raise ValueError('GORICAL_CERTIFIED_CAPTURE_DEADLINE')


def _target_slice(originals, first, last, *, venue_code=None):
    start, finish = clock(first), clock(last)
    return sorted((rid for rid, row in originals.items() if start <= clock(row['cutoff_at']) <= finish
                   and (venue_code is None or rid[8:10] == venue_code)),
                  key=lambda rid: (clock(originals[rid]['cutoff_at']), rid))


def _read_scope(repo, target_commit, *, fetch_index=True):
    dated = target_commit == _DATED_TARGET_ARCHIVE
    plan = json.loads((repo / (_DATED_REGISTRATION if dated else _REGISTRATION)).read_bytes())
    registration = checked_sha(plan.pop('registration_sha256'))
    day = checked_day(plan['day']).isoformat()
    check_race_day(day, plan['cutoff_from'])
    check_race_day(day, plan['cutoff_to'])
    if (plan['schema'] != SCHEMA or digest(plan) != registration or plan['target_archive_commit'] != target_commit
            or not 1 <= plan['targets'] <= 14 or plan['trials'] != SimulationConfig().trials
            or plan['lookback_days'] != LOOKBACK_DAYS or plan['selection'] != 'FIXED_ORIGINALS_ONLY'
            or plan['calibration'] != 'ORDERED_HALF_COUNT_WEIGHT_1'
            or plan.get('variant') != (_DATED_VARIANT if dated else None)
            or not clock(plan['input_at']) < clock(plan['cutoff_from']) - T15):
        raise ValueError('GORICAL_CERTIFIED_CAPTURE_REGISTRATION')
    venue_code = None
    if dated:
        record = VenueGeometry(**plan['geometry']['record'])
        checked_sha(plan['admitted_training_sha256'])
        checked_sha(plan['geometry']['evidence_sha256'])
        if (registration != _DATED_REGISTRATION_SHA256 or plan['venue_code'] != record.venue_code
                or record.venue_code != '81' or record.geometry_scope != 'dated'
                or clock(record.retrieved_at) > clock(plan['input_at']) or plan['promotion_allowed'] is not False
                or plan['training_archive_commit'] != FIT_HISTORY_PIN
                or plan['training_registration_sha256'] != FIT_HISTORY_MANIFEST_SHA256
                or plan['primary_metric'] != 'TRIFECTA_HIT_AT_1'
                or plan['minimum_public_matches'] != 5
                or plan['primary_arms'] != [_MODEL_ARMS[1], _DATED_ARM]):
            raise ValueError('GORICAL_CERTIFIED_CAPTURE_DATED_REGISTRATION')
        venue_code = record.venue_code
    if fetch_index:
        records.fetch_partial_head(repo, with_ancestry=True)
    store = records.RecordStore(repo, day, index_commit=target_commit, reuse_owner_key=True)
    raw = archive.read_blob_bytes(store.repo, store.head, store.path, max_bytes=records.MAX_INDEX_BYTES)
    originals = store.index['originals']
    selected = {rid: originals[rid] for rid in _target_slice(originals, plan['cutoff_from'], plan['cutoff_to'],
                                                            venue_code=venue_code)}
    binding = [[rid, row['evidence_sha256'], row['cutoff_at']] for rid, row in selected.items()]
    if (raw is None or sha256(raw).hexdigest() != plan['target_index_sha256']
            or len(selected) != plan['targets'] or digest(binding) != plan['target_scope_sha256']):
        raise ValueError('GORICAL_CERTIFIED_CAPTURE_FIXED_SCOPE')
    deadline = min(clock(row['cutoff_at']) for row in selected.values()) - T15
    return plan, registration, store, selected, deadline


def _dated_venue_history(plan, card, history):
    at = card['inputs_as_of']
    if clock(at) != clock(plan['input_at']):
        raise ValueError('GORICAL_CERTIFIED_CAPTURE_DATED_CLOCK')
    record = VenueGeometry(**plan['geometry']['record'])
    if record.geometry_scope != 'dated' or card['context'].get('venue') != record.venue_code:
        raise ValueError('GORICAL_CERTIFIED_CAPTURE_DATED_GEOMETRY')
    venues = VenueStore([record])
    enriched, supported = [], 0
    for row in history:
        context = row['context']
        facts = venues.features(context.get('venue'), row['activity_day'], at)
        geometry = _complete_geometry({key: facts[field] for key, field in _HISTORICAL_GEOMETRY.items()})
        if geometry is not None and geometry['lap_m'] == card['context'].get('lap_m'):
            supported += 1
            row = dict(row, context=dict(context, **geometry))
        enriched.append(row)
    return enriched, supported


def _capture_arms(report):
    return (*_MODEL_ARMS, _CALIBRATED, _DATED_ARM) if report.get('variant') == _DATED_VARIANT else (*_MODEL_ARMS, _CALIBRATED)


def _case(rid, meta, card, forecasts, used, baseline):
    current, expanded = (forecasts[arm] for arm in _MODEL_ARMS)
    ability_changed = any((before['baseline'], before['form']) != (
        expanded['rider_state'][car]['baseline'], expanded['rider_state'][car]['form'])
                          for car, before in current['rider_state'].items())
    return dict(race_id=rid, cutoff_at=meta['cutoff_at'], roster={str(car): rider for car, rider in _roster(card).items()},
                source_sha256=meta['evidence_sha256'], additional_races=len(used - baseline),
                ability_changed=ability_changed,
                training=[[forecasts[arm]['input_sha256'], forecasts[arm]['training_sha256']] for arm in _MODEL_ARMS],
                trifecta={_MODEL_ARMS[0]: current['trifecta'], _MODEL_ARMS[1]: expanded['trifecta'],
                          _CALIBRATED: ordered_half_count_score_inputs(expanded)['trifecta']})


def _valid_joint(values, expected):
    return (type(values) is dict and values.keys() == expected
            and all(type(p) in (float, int) and 0 <= p <= 1 for p in values.values())
            and isclose(fsum(values.values()), 1., rel_tol=0., abs_tol=1e-9))


def _checked_capture_payload(report, payload, selected):
    if (payload.get('schema') != _PRIVATE or digest(payload) != report['frozen_cases_sha256']
            or report.get('variant') not in (None, _DATED_VARIANT)
            or type(payload.get('cases')) is not list or len(payload['cases']) != report['counts']['captured']):
        raise ValueError('GORICAL_CERTIFIED_CAPTURE_PRIVATE_BINDING')
    dated = report.get('variant') == _DATED_VARIANT
    seen = set()
    venue_counts = Counter(with_dated_venue_history=0, dated_venue_distribution_changed=0)
    for case in payload['cases']:
        rid, roster = case['race_id'], case['roster']
        if (rid in seen or rid not in selected or case['cutoff_at'] != selected[rid]['cutoff_at']
                or case['source_sha256'] != selected[rid]['evidence_sha256']
                or clock(report['input_at']) > clock(case['cutoff_at']) - T15
                or not 3 <= len(roster) <= 9 or not set(roster) <= set('123456789')
                or len(set(roster.values())) != len(roster)
                or any(re.fullmatch(r'official:(?!000000)\d{6}', rider) is None for rider in roster.values())
                or len(case['training']) != 2 or any(len(item) != 2 for item in case['training'])
                or type(case['additional_races']) is not int or case['additional_races'] < 0
                or type(case['ability_changed']) is not bool):
            raise ValueError('GORICAL_CERTIFIED_CAPTURE_CASE_BINDING')
        checked_sha(case['source_attestation_sha256'])
        for pair in case['training']:
            for ref in pair:
                checked_sha(ref)
        if (case['training'][0][1] != case['training'][1][1]) != bool(case['additional_races']):
            raise ValueError('GORICAL_CERTIFIED_CAPTURE_TRAINING_BINDING')
        seen.add(rid)
        laws = case['trifecta']
        expected = {'-'.join(order) for order in permutations(roster, 3)}
        if (set(laws) != set(_capture_arms(report))
                or any(not _valid_joint(law, expected) for law in laws.values())):
            raise ValueError('GORICAL_CERTIFIED_CAPTURE_LAW')
        baseline, expanded, calibrated = (laws[arm] for arm in (*_MODEL_ARMS, _CALIBRATED))
        if not case['additional_races'] and (baseline != expanded or case['ability_changed']):
            raise ValueError('GORICAL_CERTIFIED_CAPTURE_LAW')
        trials = report['trials']
        denominator = 2 * trials + len(expected)
        if calibrated != {ticket: (2 * round(trials * p) + 1) / denominator for ticket, p in expanded.items()}:
            raise ValueError('GORICAL_CERTIFIED_CAPTURE_CALIBRATED_LAW')
        if dated:
            reference = case['dated_venue']
            support, training = reference['history_races'], reference['training']
            if (type(support) is not int or not 0 <= support <= case['additional_races']
                    or len(training) != 2 or checked_sha(training[1]) != case['training'][1][1]
                    or (not support and (laws[_DATED_ARM] != expanded or training != case['training'][1]))):
                raise ValueError('GORICAL_CERTIFIED_CAPTURE_DATED_LAW')
            checked_sha(training[0])
            venue_counts['with_dated_venue_history'] += bool(support)
            venue_counts['dated_venue_distribution_changed'] += laws[_DATED_ARM] != expanded
        elif 'dated_venue' in case:
            raise ValueError('GORICAL_CERTIFIED_CAPTURE_DATED_LAW')
    if dated and any(type(report['counts'].get(key)) is not int or report['counts'][key] != value
                     for key, value in venue_counts.items()):
        raise ValueError('GORICAL_CERTIFIED_CAPTURE_DATED_COUNTS')
    return len(seen)


def capture_older_history(repo, target_commit, private_pem, sealed_path):
    started = _now()
    plan, registration, store, selected, deadline = _read_scope(repo, target_commit)
    _require_before(started, deadline)
    at, training_archive = plan['input_at'], plan['training_archive_commit']
    if clock(at) > started:
        raise ValueError('GORICAL_CERTIFIED_CAPTURE_INPUT_CLOCK')
    earliest_standard = checked_day(plan['day']) - timedelta(days=LOOKBACK_DAYS)
    dated = plan.get('variant') == _DATED_VARIANT
    if dated:
        audit, certified = _qualified_fit_history(repo, training_archive, private_pem, now=started)
        if (audit['candidate_manifest_sha256'] != plan['training_registration_sha256']
                or audit['admitted_training_sha256'] != plan['admitted_training_sha256']
                or any(checked_day(day) >= earliest_standard for day in audit['history_days'])):
            raise ValueError('GORICAL_CERTIFIED_CAPTURE_DATED_TRAINING')
    else:
        prior_study, ref = _registered_learning_study(repo, training_archive)
        if (ref != plan['training_registration_sha256']
                or any(checked_day(day) >= earliest_standard for day in prior_study['training'])):
            raise ValueError('GORICAL_CERTIFIED_CAPTURE_HISTORY_SCOPE')
        certified = _certified_history(repo, training_archive, private_pem, prior_study)
    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    venues, client, cache, config = VenueStore.load(), GitHubEvidenceClient(), {}, SimulationConfig()
    counts = Counter(registered=len(selected), source_held=0, captured=0, with_added_history=0,
                     ability_changed=0, trifecta_distribution_changed=0)
    if dated:
        counts.update(with_dated_venue_history=0, dated_venue_distribution_changed=0)
    cases, all_used = [], set()
    records.prefetch_original_sources(store, selected)
    for rid, meta in selected.items():
        _require_before(_now(), deadline)
        try:
            if clock(meta['observed_at']) > clock(at):
                raise ValueError('GORICAL_CERTIFIED_CAPTURE_ORIGINAL_CLOCK')
            source = _source_bundle(store, rid, private_pem=private_pem, client=client, cache=cache,
                                    reader=reader, venues=venues, at=at)
            if source.comparison_args['target'].get('race_class') == 'L1':
                raise ValueError('GORICAL_CERTIFIED_CAPTURE_DISCIPLINE')
        except archive.GitCipherArchiveError:
            raise
        except (_HistoryHold, KeyError, TypeError, ValueError):
            counts['source_held'] += 1
            continue
        histories, used = _training_arms(source.card, source.history, certified, plan['day'])
        baseline = {row['race_id'] for row in histories[_MODEL_ARMS[0]]}
        history_arms = {arm: histories[arm] for arm in _MODEL_ARMS}
        modes, support = {}, 0
        if dated:
            enriched, support = _dated_venue_history(plan, source.card, histories[_MODEL_ARMS[1]])
            history_arms.update({_MODEL_ARMS[1]: enriched, _DATED_ARM: enriched})
            if used - baseline:
                modes = {_MODEL_ARMS[1]: 'nationwide', _DATED_ARM: 'venue' if support else 'nationwide'}
        forecasts = _paired_forecasts(source.card, history_arms, config, venue_modes=modes)
        case = _case(rid, meta, source.card, forecasts, used, baseline)
        case['source_attestation_sha256'] = source.comparison_proof['source_attestation_sha256']
        if dated:
            venue = forecasts[_DATED_ARM]
            case['trifecta'][_DATED_ARM] = venue['trifecta']
            case['dated_venue'] = dict(history_races=support, training=[venue['input_sha256'], venue['training_sha256']])
            counts['with_dated_venue_history'] += bool(support)
            counts['dated_venue_distribution_changed'] += venue['trifecta'] != forecasts[_MODEL_ARMS[1]]['trifecta']
        cases.append(case)
        all_used.update(used)
        counts['captured'] += 1
        counts['with_added_history'] += bool(case['additional_races'])
        counts['ability_changed'] += case['ability_changed']
        counts['trifecta_distribution_changed'] += case['trifecta'][_MODEL_ARMS[0]] != case['trifecta'][_MODEL_ARMS[1]]
    sealed_at = _now()
    _require_before(sealed_at, deadline)
    if not cases:
        raise ValueError('GORICAL_CERTIFIED_CAPTURE_NO_ADMITTED_TARGET')
    payload = dict(schema=_PRIVATE, cases=cases)
    report = dict(schema=SCHEMA, study='BOUNDED_PROSPECTIVE_RESEARCH_SHADOW', day=plan['day'],
                  registration_sha256=registration, target_archive_commit=target_commit,
                  source_scope_sha256=plan['target_scope_sha256'], training_archive_commit=training_archive,
                  model_version=MODEL_VERSION, trials=config.trials, input_at=at, started_at=started.isoformat(),
                  sealed_at=sealed_at.isoformat(), readback_deadline=deadline.isoformat(),
                  counts=dict(counts), distinct_certified_races_used=len(all_used),
                  certified_races_authenticated=len(certified), frozen_cases_sha256=digest(payload))
    if dated:
        report['variant'] = _DATED_VARIANT
    _checked_capture_payload(report, payload, selected)
    evidence = digest(report)
    raw = seal_score_metrics(repo, plan['day'], report_ref=evidence, scope=CERTIFIED_HISTORY_CAPTURE_SCOPE,
                             observed_at=report['sealed_at'], metrics=payload)
    _require_before(_now(), deadline)
    with sealed_path.open('xb') as output:
        output.write(raw)
    return dict(report, evidence_sha256=evidence, metrics_cipher_sha256=sha256(raw).hexdigest())


def readback_older_history(repo, target_commit, private_pem, report, sealed):
    started = _now()
    plan, registration, _, selected, deadline = _read_scope(repo, target_commit)
    _require_before(started, deadline)
    evidence = checked_sha(report['evidence_sha256'])
    fields = {key: val for key, val in report.items() if key not in ('evidence_sha256', 'metrics_cipher_sha256')}
    if (digest(fields) != evidence or sha256(sealed).hexdigest() != report['metrics_cipher_sha256']
            or report['schema'] != SCHEMA or report['registration_sha256'] != registration
            or report.get('variant') != plan.get('variant')
            or report['target_archive_commit'] != target_commit or report['day'] != plan['day']
            or report['input_at'] != plan['input_at'] or report['trials'] != plan['trials']
            or report['model_version'] != MODEL_VERSION or clock(report['readback_deadline']) != deadline
            or not clock(report['input_at']) <= clock(report['started_at']) <= clock(report['sealed_at']) <= started
            or codec._checked_cipher(sealed)['observed_at'] != report['sealed_at']):
        raise ValueError('GORICAL_CERTIFIED_CAPTURE_RECEIPT_BINDING')
    payload = open_score_metrics(sealed, private_pem, plan['day'], report_ref=evidence,
                                 scope=CERTIFIED_HISTORY_CAPTURE_SCOPE)
    count = _checked_capture_payload(report, payload, selected)
    finished = _now()
    _require_before(finished, deadline)
    return dict(schema=SCHEMA + '_INDEPENDENT_READBACK', capture_evidence_sha256=evidence,
                metrics_cipher_sha256=sha256(sealed).hexdigest(), cases=count,
                frozen_cases_sha256=report['frozen_cases_sha256'], readback_at=finished.isoformat(),
                target_archive_commit=target_commit)
