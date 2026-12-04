"""Evaluate the registered Beppu cohort from immutable, pre-cutoff GORICAL forecasts."""

from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .checkpoint_annotations import load_annotations
from .freeze import _slot, checked_baseline_half_lap_times
from .model import PHASES
from .official import T15, _half_lap_report
from .replay import _summarize, race_metrics
from .score_privacy import CHECKPOINT_METRICS_SCOPE, open_score_metrics, seal_score_metrics
from .settlement import (
    OfficialResultClockPending, _baseline_timing_score, _bound_timing_result, _now,
    _official_finish, _official_lookups, _utc, _verified_payload,
)
from .shadow_archive import _paths as forecast_paths, verify_day_records

SCHEMA = 'GORICAL_PROSPECTIVE_CHECKPOINT_AUDIT_V1'
PUBLIC_SCHEMA = 'GORICAL_PROSPECTIVE_CHECKPOINT_AUDIT_PUBLIC_V2'
CHECKPOINT_DAY = '2026-12-03'
_REGISTRATION = 'docs/evidence/gorical-611/dec3-beppu-prospective-checkpoint.registration.json'
_REGISTRATION_FILE_SHA = '61ed1cec82a95a7abbdba2b8dfbac7b76a54dfaa907717316fa0fdb3a1d833b1'
_PLAN_SHA = '9f5ead6b1e2439a33b469431079c1a7bb548985b4c1da52bdaa992990c222e87'


def _counts(values):
    return {key: count for key, count in values.items() if type(count) is int and count >= 0}


def seal_checkpoint_audit(repo, report, private_pem, *, checkpoint_scope=None):
    """Keep exact checkpoint and half-lap scores inside the authenticated owner envelope."""
    evidence = {key: report[key] for key in (
        'scope', 'day', 'archive_commit', 'as_of', 'registration_sha256', 'registration_archive',
        'forecast_and_result_binding_sha256', 'annotation_set_sha256',
    )}
    if 'result_set_sha256' in report:
        evidence['result_set_sha256'] = report['result_set_sha256']
    if checkpoint_scope is not None:
        evidence['checkpoint_scope_sha256'] = checked_sha(checkpoint_scope)
    evidence.update(
        schema=PUBLIC_SCHEMA, holds=_counts(report['holds']), archive_origin_holds=_counts(report['archive_origin_holds']),
        coverage=_counts(report['coverage']) | {
            'official_result_window_closed': report['coverage']['official_result_window_closed']},
        phases={phase: {
            'missing_reference': row['missing_reference'],
            'unassessed_without_authenticated_pair': row['unassessed_without_authenticated_pair'],
            'sources': {source: {'references': counts['references'], 'scored': counts['scored']}
                        for source, counts in row['sources'].items()},
        } for phase, row in report['phases'].items()},
        half_lap={key: report['half_lap'][key] for key in ('state', 'measurement_source', 'interval')}
        | {'coverage': _counts(report['half_lap']['coverage'])},
    )
    report_ref = digest(evidence)
    sealed = seal_score_metrics(repo, report['day'], report_ref=report_ref, scope=CHECKPOINT_METRICS_SCOPE,
                               observed_at=report['as_of'], metrics=report)
    if open_score_metrics(sealed, private_pem, report['day'], report_ref=report_ref,
                          scope=CHECKPOINT_METRICS_SCOPE) != report:
        raise ValueError('GORICAL_CHECKPOINT_METRICS_READBACK')
    return evidence | {'evidence_sha256': report_ref, 'metrics_cipher_sha256': sha256(sealed).hexdigest()}, sealed


def read_registration(repo, day):
    if day != CHECKPOINT_DAY:
        raise ValueError('GORICAL_CHECKPOINT_DAY_NOT_REGISTERED')
    raw = (Path(repo) / _REGISTRATION).read_bytes()
    if sha256(raw).hexdigest() != _REGISTRATION_FILE_SHA:
        raise ValueError('GORICAL_CHECKPOINT_REGISTRATION_CHANGED')
    plan = json.loads(raw)
    contents = {key: value for key, value in plan.items() if key != 'plan_sha256'}
    if (plan['plan_sha256'] != _PLAN_SHA or digest(contents) != _PLAN_SHA
            or tuple(plan['phases']) != PHASES or plan['samples_with_official_results_at_registration'] != 0):
        raise ValueError('GORICAL_CHECKPOINT_INVALID_REGISTRATION')
    return plan


def _closed_result_revisions(registration, index, at):
    """Select the latest retained revisions without opening any private payload."""
    if index['day_jst'] != registration['day']:
        return None
    revisions = {}
    for case in registration['cases']:
        race = case['race_id']
        cutoff = clock(case['cutoff_at'])
        original = index['originals'].get(race)
        observed = index['results'].get(race)
        if (not original or original['evidence_sha256'] != case['official_original_sha256']
                or clock(original['cutoff_at']) != cutoff or not observed
                or clock(observed[-1]['observed_at']) <= cutoff
                or any(clock(row['observed_at']) >= at for row in observed)):
            return None
        revisions[race] = observed[-1]
    return revisions


def _result_set_digest(registration, revisions):
    return digest(dict(registration_sha256=registration['plan_sha256'],
                       results={race: checked_sha(row['evidence_sha256']) for race, row in revisions.items()}))


def checkpoint_input_scope(repo, day, index_commit, *, as_of, expected_result_set, code_sha, now=_now):
    """Identify the closed study inputs independently of later unrelated archive updates."""
    from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY

    at = clock(as_of)
    if at > _utc(now()):
        raise OfficialResultClockPending('GORICAL_CHECKPOINT_AUTOMATIC_CLOCK_PENDING')
    if not archive.COMMIT.fullmatch(code_sha):
        raise ValueError('GORICAL_CHECKPOINT_SCOPE_CODE')
    registration = read_registration(repo, day)
    store = records.RecordStore(repo, day, index_commit=index_commit)
    base = registration['archive_commit']
    status, _ = archive._cmd(store.repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                             base, store.head, okay=True)
    if status != 0:
        raise ValueError('GORICAL_CHECKPOINT_RESULT_INDEX_NOT_DESCENDED')
    revisions = _closed_result_revisions(registration, store.index, at)
    if revisions is None or _result_set_digest(registration, revisions) != checked_sha(expected_result_set):
        raise ValueError('GORICAL_CHECKPOINT_AUTOMATIC_RESULT_SET_MISMATCH')

    cases, paths, slots = {}, [], set()
    for race in sorted(revisions):
        original = store.index['originals'][race]
        versions = store.index['results'][race]
        cases[race] = dict(original=original, results=versions)
        paths.extend(archive._refs(race) + archive._form_refs(race))
        paths.extend(f"{records.ROOT}/{day}/{meta['evidence_sha256']}.sealed.json"
                     for meta in [original, *versions])
        slot = _slot(day, race)
        slots.add(slot)
        paths.extend(forecast_paths(slot, day))
    _, tree = archive._cmd(store.repo, '--no-replace-objects', 'ls-tree', '-r', '--full-tree', store.head,
                            '--', *sorted(set(paths)))
    origin_holds = Counter()
    origins = [proof['evidence_sha256'] for _, _, proof in verify_day_records(
        repo, store.head, day, slots=slots, holds=origin_holds)]
    annotations = load_annotations(repo, registration, as_of=at)
    return digest(dict(day=day, registration_sha256=registration['plan_sha256'], case_records=cases,
                       input_blobs=tree.splitlines(), origins=sorted(origins), origin_holds=dict(origin_holds),
                       annotation_set_sha256=digest(annotations), code_sha=code_sha,
                       owner_public_sha256=sha256((Path(repo) / OWNER_PUBLIC_KEY).read_bytes()).hexdigest()))


def plan_checkpoint_audit(repo, day, index_commit, *, at, result_notice=None, completion=None,
                          settlement_wakeup=False):
    """Plan an audit only after the existing scorer has verified the triggering writer."""
    if day != CHECKPOINT_DAY or sum((result_notice is not None, completion is not None, settlement_wakeup)) != 1:
        return None
    if result_notice is not None and result_notice['day'] != day:
        return None
    at = _utc(at)
    registration = read_registration(repo, day)
    if at <= max(clock(case['cutoff_at']) for case in registration['cases']):
        return None
    store = records.RecordStore(repo, day, index_commit=index_commit)
    revisions = _closed_result_revisions(registration, store.index, at)
    if revisions is None:
        return None
    latest = max(revisions.values(), key=lambda row: (clock(row['observed_at']), row['evidence_sha256']))
    producer = result_notice if result_notice is not None else completion
    if producer is not None and (latest['producer_run_id'] != str(producer['run_id'])
                                 or latest['producer_commit'] != producer['head_sha']
                                 or (result_notice is not None
                                     and latest['evidence_sha256'] != result_notice['result_sha256'])):
        return None
    return dict(day=day, archive_commit=index_commit, as_of=at.isoformat(),
                result_set_sha256=_result_set_digest(registration, revisions))


def _matching_annotation(label, race, original, revision, registrations):
    return (label['race_id'] == race and label['official_original_sha256'] == original['evidence_sha256']
            and label['result_revision_sha256'] == revision
            and label['registration_id'] == registrations.get(label['car']))


def _phase_report(references, scores, registered, assessed_pairs, closed):
    phases = {}
    for phase in PHASES:
        sources = {}
        for source, races in sorted(references[phase].items()):
            pairs = scores[phase][source]
            summary = None
            if closed and len(pairs) >= 2:
                reference = _summarize([uniform for _, uniform in pairs])
                summary = dict(model=_summarize([model for model, _ in pairs]),
                               uniform=dict(log_loss=reference['log_loss'], brier=reference['brier']))
            sources[source] = dict(references=len(races), scored=len(pairs), scores=summary)
        matched_races = set().union(*references[phase].values())
        phases[phase] = dict(missing_reference=assessed_pairs - len(matched_races),
                             unassessed_without_authenticated_pair=registered - assessed_pairs,
                             sources=sources)
    return phases


def score_checkpoint_cohort(registration, registered_originals, verified_records, official_lookup, *,
                            private_pem, at, annotations=(), timing_lookup=None):
    """Score retained forecasts. Inputs come from the protected archive and fixed annotation reader."""
    at = _utc(at)
    if not private_pem:
        raise ValueError('GORICAL_CHECKPOINT_EXISTING_OWNER_KEY_REQUIRED')
    day = registration['day']
    cases = {case['race_id']: case for case in registration['cases']}
    slots = {_slot(day, race): race for race in cases}
    coverage, holds = Counter(), Counter()
    selected = {}
    for race, case in cases.items():
        original, result, revisions = official_lookup(race)
        if (not original or original != registered_originals.get(race)
                or original.get('evidence_sha256') != case['official_original_sha256']
                or clock(original['cutoff_at']) != clock(case['cutoff_at'])):
            holds['registered_original_mismatch'] += 1
            continue
        coverage['races_with_official_result_versions'] += bool(revisions)
        selected[race] = original, result, revisions
    closed = (coverage['races_with_official_result_versions'] == len(cases)
              and at > max(clock(case['cutoff_at']) for case in cases.values()))

    labels = defaultdict(list)
    for annotation in annotations:
        labels[annotation['race_id']].append(annotation)
    references = defaultdict(lambda: defaultdict(set))
    scores = defaultdict(lambda: defaultdict(list))
    timing_counts, timing_pairs = Counter(), []
    bindings = []
    seen = set()
    for row, raw, proof in verified_records:
        slot = row['slot_sha256']
        race = slots.get(slot)
        if race not in selected:
            continue
        if slot in seen:
            raise ValueError('GORICAL_CHECKPOINT_DUPLICATE_ORIGIN')
        seen.add(slot)
        original = selected[race][0]
        try:
            _, payload = _verified_payload(row, raw, proof, day, private_pem)
            if (payload['race_id'] != race or payload['source_record_sha256'] != digest(original)
                    or clock(payload['cutoff_at']) != clock(cases[race]['cutoff_at'])
                    or clock(proof['latest_server_evidence_at']) > at):
                raise ValueError('GORICAL_CHECKPOINT_FORECAST_WRONG_ORIGINAL')
        except (KeyError, TypeError, ValueError, OSError):
            holds['forecast_binding_held'] += 1
            continue
        coverage['verified_forecasts'] += 1
        bindings.append(dict(forecast_sha256=payload['forecast_sha256'], origin_sha256=proof['evidence_sha256']))
        reason, _, revision, admitted = _official_finish(payload, selected.__getitem__, at)
        if admitted is None:
            holds[reason] += 1
            continue
        coverage['official_results_authenticated'] += 1
        bindings[-1]['result_revision_sha256'] = revision
        truth, result, _ = admitted
        finish = truth['finish']
        field = dict.fromkeys(map(str, finish), 1 / len(finish))
        official_leaders = {'GOAL': finish[0]}
        if truth['back_leader'] in finish:
            official_leaders['FINAL_BACK'] = truth['back_leader']
        observed = [(phase, 'official_result', leader) for phase, leader in official_leaders.items()]
        registrations = {rider['car']: rider['official_registration_id'] for rider in result['riders']}
        for label in labels[race]:
            if not _matching_annotation(label, race, original, revision, registrations):
                continue
            if official_leaders.get(label['phase'], label['car']) != label['car']:
                holds['annotation_conflicts_with_official_result'] += 1
                continue
            observed.append((label['phase'], label['source'], label['car']))
            coverage['annotations_bound'] += 1
        for phase, source, leader in observed:
            references[phase][source].add(race)
            # The frozen baseline INITIAL distribution describes the starting order.
            if phase == 'INITIAL':
                holds['initial_lap_crossing_forecast_unavailable'] += 1
                continue
            try:
                saved = payload['forecast']['phases'][phase]['leader']
                if saved.keys() != field.keys():
                    raise ValueError('GORICAL_CHECKPOINT_FORECAST_FIELD')
                scores[phase][source].append((race_metrics(saved, [leader]), race_metrics(field, [leader])))
            except (KeyError, TypeError, ValueError, AttributeError):
                holds['phase_distribution_held'] += 1

        if 'baseline_half_lap_times' in payload:
            try:
                times = checked_baseline_half_lap_times(payload)
                pairs, held = _baseline_timing_score(times, result,
                    lambda: _bound_timing_result(payload, result, truth, at, timing_lookup))
            except (KeyError, TypeError, ValueError):
                pairs, held = None, 'baseline_timing_forecast_held'
            if pairs:
                timing_counts['races_with_timing'] += 1
                timing_pairs.extend(pairs)
            else:
                timing_counts[held or 'missing_official_rider_times'] += 1
        else:
            timing_counts['races_without_frozen_half_lap'] += 1
    timing = _half_lap_report(timing_counts, timing_pairs if closed and timing_counts['races_with_timing'] >= 2 else ())
    if timing_pairs and timing['coverage']['matched_rider_starts'] == 0:
        timing['state'] = 'HOLD_COHORT_TIMING_AGGREGATION'
        timing['coverage']['matched_rider_starts'] = len(timing_pairs)

    return dict(
        schema=SCHEMA, scope='INDEPENDENT_PRE_CUTOFF_CHECKPOINT_FORECASTS', day=day,
        registration_sha256=registration['plan_sha256'], registration_archive=registration['archive_commit'],
        forecast_and_result_binding_sha256=digest(sorted(bindings, key=lambda row: row['origin_sha256'])),
        coverage=dict(registered=len(cases), verified_forecasts=coverage['verified_forecasts'],
                      missing_verified_forecasts=len(cases) - coverage['verified_forecasts'],
                      races_with_official_result_versions=coverage['races_with_official_result_versions'],
                      official_result_window_closed=closed,
                      official_results_authenticated=coverage['official_results_authenticated'],
                      annotations_bound=coverage['annotations_bound'],
                      annotations_held=len(annotations) - coverage['annotations_bound']),
        holds=dict(sorted(holds.items())),
        phases=_phase_report(references, scores, len(cases), coverage['official_results_authenticated'], closed),
        half_lap=timing,
    )


def run_checkpoint_audit(repo, day, index_commit, private_pem, *, now=_now, as_of=None,
                         expected_result_set_sha256=None):
    """Use only the protected study inputs, authenticated results and archived original forecasts."""
    registration = read_registration(repo, day)
    if not private_pem:
        raise ValueError('GORICAL_CHECKPOINT_EXISTING_OWNER_KEY_REQUIRED')
    at = _utc(now())
    if (as_of is None) != (expected_result_set_sha256 is None):
        raise ValueError('GORICAL_CHECKPOINT_INCOMPLETE_AUTOMATIC_REQUEST')
    if as_of is not None:
        fixed_at = clock(as_of)
        if fixed_at > at:
            raise OfficialResultClockPending('GORICAL_CHECKPOINT_AUTOMATIC_CLOCK_PENDING')
        at = fixed_at
    annotations = load_annotations(repo, registration, as_of=at)
    base = records.RecordStore(repo, day, index_commit=registration['archive_commit'])
    result_store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
    parent, child = base.head, result_store.head
    status, _ = archive._cmd(result_store.repo, '--no-replace-objects', 'merge-base',
                             '--is-ancestor', parent, child, okay=True)
    if status != 0:
        raise ValueError('GORICAL_CHECKPOINT_RESULT_INDEX_NOT_DESCENDED')
    if expected_result_set_sha256 is not None:
        revisions = _closed_result_revisions(registration, result_store.index, at)
        if (revisions is None
                or _result_set_digest(registration, revisions) != checked_sha(expected_result_set_sha256)):
            raise ValueError('GORICAL_CHECKPOINT_AUTOMATIC_RESULT_SET_MISMATCH')
    cases = {case['race_id']: case for case in registration['cases']}
    for race, case in cases.items():
        meta = base.index['originals'][race]
        if (case['official_original_sha256'] != checked_sha(meta['evidence_sha256'])
                or clock(case['cutoff_at']) != clock(meta['cutoff_at'])
                or clock(case['t15_at']) != clock(case['cutoff_at']) - T15):
            raise ValueError('GORICAL_CHECKPOINT_REGISTERED_OFFICIAL_SOURCE_CHANGED')
        if any(clock(item['observed_at']) >= at for item in result_store.index['results'].get(race, ())):
            raise OfficialResultClockPending('GORICAL_CHECKPOINT_RESULT_CLOCK_PENDING')
    archive_holds = Counter()
    slots = {_slot(day, race) for race in cases}
    retained = verify_day_records(repo, child, day, holds=archive_holds, slots=slots)
    lookup, timing_lookup, _ = _official_lookups(result_store, private_pem, at)
    report = score_checkpoint_cohort(
        registration, base.index['originals'], retained, lookup, private_pem=private_pem, at=at,
        annotations=annotations, timing_lookup=timing_lookup)
    report.update(archive_commit=child, as_of=at.isoformat(), archive_origin_holds=dict(sorted(archive_holds.items())),
                  annotation_set_sha256=digest(annotations))
    if expected_result_set_sha256 is not None:
        report['result_set_sha256'] = expected_result_set_sha256
    return report | {'evidence_sha256': digest(report)}
