"""Retrospective leader audit of three pinned, published visual observation rows."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import timedelta
from hashlib import sha256
from math import isfinite
from pathlib import Path
import re

from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_github_origin_evidence import _json_report
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from .model import PHASES, SimulationConfig, predict
from .official import T15, _source_bundle, official_history_record
from .replay import _summarize, race_metrics, seed_for

SCHEMA = 'GORICAL_RETAINED_VISUAL_PHASE_AUDIT_V1'
INDEX = '160d6dfbbf916abb4fbb88f3d72e860339d4f3fe'
SOURCE_CODE_SHA = '355295507c363d78b6f67583469fb6060ddef07a'
SOURCE_SHA256 = '5b94663ed835818baf26dd532f1ac92ecef74f1dbbd3e078e3634cc054863f07'
MAX_SOURCE_BYTES = 256 * 1024
_PHASE_SOURCE = {
    'FINAL_BACK': 'ARCHIVED_VISUAL_LEADER_CONFIRMED_BY_OFFICIAL_B_MARK_AND_REGISTRATION',
    'FINAL_HOME': 'ARCHIVED_VISUAL_LABELED_HOME_LEADER',
    'FOURTH_CORNER': 'ARCHIVED_VISUAL_CORNER_VICINITY_LEADER',
}


@dataclass(frozen=True)
class RetainedCase:
    race_id: str
    day: str
    visual_id: str
    visual_sha256: str
    original_sha256: str
    result_sha256: str


CASES = (
    RetainedCase(
        '202611218104', '2026-11-21', '20261121-81-04',
        'fd612b7372617ae156d23c82b9aa301dd8eb641dba2e1835793f8c301b568d80',
        '28589fa3518c75c1de596b7cb4f1312ca605d44153f734205d83a8f66f39fab9',
        '8b32f965ac673e97be3c5d1b726f8941440c35af1ce0a013a39e0f9941ac3cd4',
    ),
    RetainedCase(
        '202611218108', '2026-11-21', '20261121-81-08',
        '7e0c00a799176b9580695cb1db60229cf1a8513539bb76b98a9bca93e9194e26',
        'cbbace8fe5a7bbc54fbac4d10241e9b91dcc65835378c32a3d8bc6d63c7854e6',
        'f652dd103b7d94eafdf3e03e8dce20c24a207362d581bcaa3d9343f8e03c069b',
    ),
    RetainedCase(
        '202611238108', '2026-11-23', '20261123-81-08',
        '606da21192d2a0c76a2c7de9b2fb29b0283128b7f702efd1a9bbccddc5deefad',
        '2bd7c61db23289dcee8fe26b816229b020bb79e0b9b9369a9e39c66254183cbe',
        'c783ea71264d6b136241f6fa26bf29ec87c60bf1cb7ab9672d23980257633d48',
    ),
)


def _read_source(source_path):
    with Path(source_path).open('rb') as stream:
        raw = stream.read(MAX_SOURCE_BYTES + 1)
    if not 0 < len(raw) <= MAX_SOURCE_BYTES or sha256(raw).hexdigest() != SOURCE_SHA256:
        raise ValueError('GORICAL_RETAINED_PHASE_SOURCE_BLOB_MISMATCH')
    doc = _json_report(raw)
    if (type(doc) is not dict or type(doc.get('races')) is not list
            or len(doc['races']) != doc.get('observed_race_count')
            or any(type(row) is not dict for row in doc['races'])):
        raise ValueError('GORICAL_RETAINED_PHASE_SOURCE_SCHEMA')
    out = {}
    for case in CASES:
        matching = [row for row in doc['races'] if row.get('race_id') == case.visual_id]
        if len(matching) != 1 or digest(matching[0]) != case.visual_sha256:
            raise ValueError('GORICAL_RETAINED_PHASE_SOURCE_ROW_MISMATCH')
        out[case.race_id] = matching[0]
    return out


def _is_witness(checkpoint, source, roster):
    digest_offset = checkpoint.get('seconds_in_digest')
    car = checkpoint.get('first_car')
    return (checkpoint.get('basis') == 'archived_visual_witness' and isinstance(source, str) and bool(source)
            and checkpoint.get('public_page') == source and type(digest_offset) in (int, float)
            and isfinite(digest_offset) and digest_offset >= 0 and type(car) is int and car in roster)


def _labels(row, roster, official_back):
    checkpoints = defaultdict(list)
    for checkpoint in row['checkpoints']:
        checkpoints[checkpoint['phase']].append(checkpoint)
    source, labels, holds = row['source_page'], {}, []
    back = row['B_car']
    archived_back = [point for point in checkpoints['back'] if point.get('basis') == 'archived_visual_witness']
    if (row['B_basis'] != 'visually_observed' or type(back) is not int
            or row['published_B_car'] != back or not archived_back
            or any(not _is_witness(point, source, roster) or point['first_car'] != back for point in archived_back)):
        holds.append('final_back_visual_witness_held')
    elif type(official_back) is not int:
        holds.append('final_back_official_mark_missing')
    elif official_back != back:
        holds.append('final_back_official_mark_mismatch')
    elif (type(row['B_leader_registration']) is not str
          or re.fullmatch(r'(?!000000)[0-9]{6}', row['B_leader_registration']) is None
          or roster.get(back) != 'official:' + row['B_leader_registration']):
        holds.append('final_back_identity_held')
    else:
        labels['FINAL_BACK'] = back

    for kind, phase in (('corner', 'FOURTH_CORNER'), ('home', 'FINAL_HOME')):
        points = checkpoints[kind]
        if kind == 'home' and not points:
            continue
        if (len(points) != 1 or not _is_witness(points[0], source, roster)
                or (kind == 'corner' and (row['corner_basis'] != 'visually_observed'
                                          or points[0]['first_car'] != row['corner_car']))):
            holds.append(phase.lower() + '_visual_witness_held')
        else:
            labels[phase] = points[0]['first_car']
    return labels, tuple(holds)


def _pinned_truth(reader, store, case, original):
    versions = store.index['results'].get(case.race_id, ())
    if [row['evidence_sha256'] for row in versions] != [case.result_sha256]:
        raise ValueError('GORICAL_RETAINED_PHASE_RESULT_PIN')
    as_of = clock(versions[0]['observed_at']) + timedelta(microseconds=1)
    result = reader._latest(store, original, versions, as_of)
    if (not result or result['race_id'] != case.race_id
            or result['source_original_evidence_sha256'] != case.original_sha256
            or result['result_revision_evidence_sha256'] != case.result_sha256
            or clock(result['cutoff_at']) != clock(original['cutoff_at'])):
        raise ValueError('GORICAL_RETAINED_PHASE_RESULT_BINDING')
    truth = official_history_record(result, as_of.isoformat())
    if not truth:
        raise ValueError('GORICAL_RETAINED_PHASE_STRICT_FINISH_REQUIRED')
    return truth, checked_sha(result['result_source_sha256'])


def run_retained_phase_audit(repo, index_commit, private_pem, source_path):
    """Use authenticated historical inputs at T−15; hold unproved phase observations."""
    if index_commit != INDEX or not private_pem:
        raise ValueError('GORICAL_RETAINED_PHASE_REQUIRES_PINNED_ARCHIVE_AND_OWNER_KEY')
    rows = _read_source(source_path)
    client, cache, venues, config = GitHubEvidenceClient(), {}, VenueStore.load(), SimulationConfig()
    holds, forecasts = Counter(), []
    for day in sorted({case.day for case in CASES}):
        store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
        if store.head != index_commit:
            raise ValueError('GORICAL_RETAINED_PHASE_ARCHIVE_PIN')
        reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
        pinned = {case: store.index['originals'].get(case.race_id) for case in CASES if case.day == day}
        admitted = {case: original for case, original in pinned.items()
                    if original and original.get('evidence_sha256') == case.original_sha256}
        holds['pinned_original_held'] += len(pinned) - len(admitted)
        if admitted:
            records.prefetch_original_sources(store, tuple(case.race_id for case in admitted))
        for case, original in admitted.items():
            try:
                at = (clock(original['cutoff_at']) - T15).isoformat()
                inputs = _source_bundle(store, case.race_id, private_pem=private_pem, client=client,
                                        cache=cache, reader=reader, venues=venues, at=at)
                prediction = predict(inputs.card, inputs.history, seed=seed_for(case.race_id), config=config)
            except (KeyError, OSError, TypeError, ValueError):
                holds['official_input_or_forecast_held'] += 1
                continue
            forecasts.append((case, store, reader, original, inputs, prediction))

    references, pairs, bindings, paired_races = Counter(), defaultdict(list), [], 0
    for case, store, reader, original, inputs, prediction in forecasts:
        try:
            truth, result_sha = _pinned_truth(reader, store, case, original)
            roster = {item['number']: item['rider_id'] for item in inputs.card['entrants']}
            if (len(roster) != len(inputs.card['entrants']) or set(truth['finish']) != set(roster)
                    or roster != {item['number']: item['rider_id'] for item in truth['entrants']}):
                raise ValueError('GORICAL_RETAINED_PHASE_ROSTER_LINKAGE')
        except (KeyError, OSError, TypeError, ValueError):
            holds['official_result_or_roster_held'] += 1
            continue
        paired_races += 1
        labels, held = _labels(rows[case.race_id], roster, truth['back_leader'])
        holds.update(held)
        references.update(labels.keys())
        uniform = dict.fromkeys(map(str, roster), 1 / len(roster))
        for phase, leader in labels.items():
            try:
                distribution = prediction['phases'][phase]['leader']
                if distribution.keys() != uniform.keys():
                    raise ValueError('GORICAL_RETAINED_PHASE_FORECAST_FIELD')
                pairs[phase].append((race_metrics(distribution, [leader]), race_metrics(uniform, [leader])))
            except (AttributeError, ArithmeticError, KeyError, TypeError, ValueError):
                holds['phase_distribution_held'] += 1
                continue
            bindings.append(dict(visual_sha256=case.visual_sha256, inputs=inputs.comparison_proof,
                                 result_source_sha256=result_sha, phase=phase,
                                 distribution_sha256=digest(distribution), leader=leader))

    complete = all(len(pairs[phase]) == len(CASES) for phase in ('FINAL_BACK', 'FOURTH_CORNER'))
    phases = {}
    for phase in PHASES:
        scored = len(pairs[phase])
        # A singleton exposes its exact probability. A partial cohort can be
        # differenced against the complete cohort to recover the same value.
        scores = ({arm: _summarize([pair[i] for pair in pairs[phase]])
                   for i, arm in enumerate(('model', 'uniform'))}
                  if complete and scored == references[phase] and scored >= 2 else None)
        phases[phase] = dict(
            source=_PHASE_SOURCE.get(phase), references=references[phase], scored=scored,
            missing_reference=paired_races - references[phase],
            unassessed_without_authenticated_pair=len(CASES) - paired_races, scores=scores,
        )
    report = dict(
        schema=SCHEMA, scope='RETROSPECTIVE_WITH_VERIFIED_OFFICIAL_INPUTS',
        state='SCORED' if complete else 'HELD_INCOMPLETE_COHORT',
        archive_commit=index_commit, source_code_sha=SOURCE_CODE_SHA, source_sha256=SOURCE_SHA256,
        case_registration_sha256=digest([asdict(case) for case in CASES]),
        score_binding_sha256=digest(bindings), trials=config.trials,
        model_versions=sorted({prediction['model_version'] for _, _, _, _, _, prediction in forecasts}),
        coverage=dict(registered=len(CASES), forecast=len(forecasts), authenticated_pairs=paired_races,
                      replayed_with_prior_history=sum(bool(inputs.history) for _, _, _, _, inputs, _ in forecasts)),
        holds={reason: count for reason, count in sorted(holds.items()) if count}, phases=phases,
        verified_video_timing=0, verified_video_speed=0, genuine_pre_cutoff_gorical_originals=0, model_updates=0,
    )
    return report | {'evidence_sha256': digest(report)}
