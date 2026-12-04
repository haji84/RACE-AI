"""Read an exact-scope, already retained public checkpoint receipt without decryption."""

from datetime import datetime
from hashlib import sha256
import json
import re

from race_ai.keirin_github_evidence_client import API, _server_time
from race_ai.keirin_github_origin_evidence import COMMIT, MAX_ARCHIVE_BYTES, SHA, _report
from research.chatgpt_dt_r1.policy import checked_day, clock, digest

from .model import PHASES
from .score_privacy import CHECKPOINT_METRICS_SCOPE, check_score_metrics
from .weather_trial_receipts import _id, _inventory, _matches_job, _matches_run, _named, _step

_PREFIX = 'gorical-checkpoint-metrics-'
_RECEIPT = 'checkpoint-receipt.json'
_METRICS = 'gorical-checkpoint.metrics.sealed.json'
_OFFICIAL = 'Score exact GORICAL originals against the retained official result revision'
_AUDIT = 'Audit the registered checkpoint forecasts at the authenticated result pin'
_UPLOAD = 'Run actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9'
_SCHEMA = 'GORICAL_PROSPECTIVE_CHECKPOINT_AUDIT_PUBLIC_V2'
_OUTER = {'code_sha', 'run_id', 'run_attempt', 'metrics_cipher_sha256', 'evidence_sha256'}
_PUBLIC = {
    'schema', 'scope', 'day', 'archive_commit', 'as_of', 'registration_sha256', 'registration_archive',
    'forecast_and_result_binding_sha256', 'annotation_set_sha256', 'result_set_sha256', 'checkpoint_scope_sha256',
    'holds', 'archive_origin_holds', 'coverage', 'phases', 'half_lap',
}
_SOURCE_LABELS = {'official_result', 'editorial_explicit', 'editorial_continuity', 'reviewed_video'}
_REPO_ID = 1416489937
_MISS = (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError)


def _need(valid):
    if not valid:
        raise ValueError('GORICAL_CHECKPOINT_RETAINED_RECEIPT_INVALID')


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _count(value, limit):
    return type(value) is int and 0 <= value <= limit


def _phase_counts(phases, authenticated):
    _need(type(phases) is dict and phases.keys() == set(PHASES))
    annotations = initial_references = 0
    for phase, row in phases.items():
        _need(type(row) is dict and row.keys() == {'missing_reference', 'unassessed_without_authenticated_pair', 'sources'}
              and _count(row['missing_reference'], authenticated)
              and type(row['unassessed_without_authenticated_pair']) is int
              and row['unassessed_without_authenticated_pair'] == 5 - authenticated
              and type(row['sources']) is dict and row['sources'].keys() <= _SOURCE_LABELS)
        present = authenticated - row['missing_reference']
        total = 0
        for source, counts in row['sources'].items():
            _need(type(counts) is dict and counts.keys() == {'references', 'scored'}
                  and _count(counts['references'], present) and counts['references'] > 0
                  and type(counts['scored']) is int
                  and counts['scored'] == (0 if phase == 'INITIAL' else counts['references'])
                  and (source != 'official_result' or phase in ('FINAL_BACK', 'GOAL')))
            total += counts['references']
            if source != 'official_result':
                annotations += counts['references']
        if phase == 'INITIAL':
            initial_references = total
        _need(present <= total and (phase != 'GOAL'
              or row['sources'].get('official_result', {}).get('scored', 0) == authenticated))
    return annotations, initial_references


def _check_timing(timing, authenticated):
    _need(type(timing) is dict and timing.keys() == {'state', 'measurement_source', 'interval', 'coverage'}
          and timing['measurement_source'] == 'KEIRIN_JP_OFFICIAL_AGARI'
          and timing['interval'] == 'INDIVIDUAL_FINAL_BACK_CROSSING_TO_FINISH_CROSSING'
          and timing['state'] in ('OFFICIAL_HALF_LAP_TIMES_MATCHED', 'HOLD_NO_MATCHED_OFFICIAL_HALF_LAP_TIMES',
                                  'HOLD_COHORT_TIMING_AGGREGATION'))
    counts = timing['coverage']
    _need(type(counts) is dict and 'matched_rider_starts' in counts
          and counts.keys() <= {'matched_rider_starts', 'races_with_timing',
                                'races_without_frozen_half_lap', 'missing_official_rider_times'}
          and all(_count(count, authenticated if key != 'matched_rider_starts' else authenticated * 9)
                  for key, count in counts.items()))
    timed, starts = counts.get('races_with_timing', 0), counts['matched_rider_starts']
    _need(timed + counts.get('races_without_frozen_half_lap', 0)
          + counts.get('missing_official_rider_times', 0) == authenticated and timed <= starts <= timed * 9
          and timing['state'] == ('OFFICIAL_HALF_LAP_TIMES_MATCHED' if timed >= 2 else
                                  'HOLD_COHORT_TIMING_AGGREGATION' if timed else
                                  'HOLD_NO_MATCHED_OFFICIAL_HALF_LAP_TIMES'))


def _complete(receipt):
    required = {'annotations_bound', 'annotations_held', 'missing_verified_forecasts', 'official_result_window_closed',
                'official_results_authenticated', 'races_with_official_result_versions', 'registered', 'verified_forecasts'}
    coverage, holds = receipt['coverage'], receipt['holds']
    _need(type(coverage) is dict and coverage.keys() == required and coverage['official_result_window_closed'] is True
          and all(type(coverage[key]) is int and coverage[key] == value for key, value in (
              ('annotations_held', 0), ('missing_verified_forecasts', 0), ('races_with_official_result_versions', 5),
              ('registered', 5), ('verified_forecasts', 5)))
          and _count(coverage['official_results_authenticated'], 5)
          and _count(coverage['annotations_bound'], len(PHASES) * len(_SOURCE_LABELS) * 5)
          and receipt['archive_origin_holds'] == {} and type(holds) is dict
          and holds.keys() <= {'normal_official_result_unavailable', 'initial_lap_crossing_forecast_unavailable'}
          and all(_count(value, 5 * (len(_SOURCE_LABELS) - 1)) and value > 0 for value in holds.values()))
    authenticated = coverage['official_results_authenticated']
    annotations, initial_references = _phase_counts(receipt['phases'], authenticated)
    _need(authenticated + holds.get('normal_official_result_unavailable', 0) == 5
          and annotations == coverage['annotations_bound']
          and initial_references == holds.get('initial_lap_crossing_forecast_unavailable', 0))
    _check_timing(receipt['half_lap'], authenticated)


def _checked_receipt(receipt, sealed, *, scope, day, code_sha, as_of, result_set_sha256, run_id):
    _need(type(receipt) is dict and receipt.keys() == _PUBLIC | _OUTER and receipt['schema'] == _SCHEMA
          and receipt['scope'] == 'INDEPENDENT_PRE_CUTOFF_CHECKPOINT_FORECASTS'
          and receipt['day'] == day and receipt['code_sha'] == code_sha and receipt['run_id'] == str(run_id)
          and type(receipt['run_attempt']) is str and re.fullmatch('[1-9][0-9]{0,8}', receipt['run_attempt'])
          and receipt['checkpoint_scope_sha256'] == scope and receipt['result_set_sha256'] == result_set_sha256
          and all(_matches(COMMIT, receipt[key]) for key in ('archive_commit', 'registration_archive'))
          and all(_matches(SHA, receipt[key]) for key in (
              'registration_sha256', 'forecast_and_result_binding_sha256', 'annotation_set_sha256'))
          and clock(receipt['as_of']) <= as_of and receipt['metrics_cipher_sha256'] == sha256(sealed).hexdigest())
    proof = digest({key: value for key, value in receipt.items() if key not in _OUTER})
    _need(proof == receipt['evidence_sha256'])
    _complete(receipt)
    check_score_metrics(sealed, day, report_ref=proof, scope=CHECKPOINT_METRICS_SCOPE)
    _need(clock(json.loads(sealed)['observed_at']) == clock(receipt['as_of']))
    return int(receipt['run_attempt'])


def _retained(client, artifact, scope, *, day, code_sha, as_of, result_set_sha256):
    lineage = artifact.get('workflow_run')
    artifact_id = artifact.get('id')
    _need(type(lineage) is dict and _id(artifact_id) and _id(lineage.get('id')) and artifact.get('expired') is False
          and artifact.get('name') == _PREFIX + scope and lineage.get('head_sha') == code_sha
          and lineage.get('head_branch') == 'main'
          and lineage.get('repository_id') == lineage.get('head_repository_id') == _REPO_ID
          and type(artifact.get('size_in_bytes')) is int and 0 < artifact['size_in_bytes'] <= MAX_ARCHIVE_BYTES
          and type(artifact.get('digest')) is str and re.fullmatch('sha256:[a-f0-9]{64}', artifact['digest']))
    path = f'/actions/artifacts/{artifact_id}'
    _need(artifact.get('url') == API + path and artifact.get('archive_download_url') == API + path + '/zip')
    created = _server_time(artifact.get('created_at'))
    _need(created < _server_time(artifact.get('expires_at')))

    wire = client._read(path + '/zip', archive=True)
    _need(len(wire) == artifact['size_in_bytes'])
    receipt, files = _report(wire, _RECEIPT, artifact['digest'], (_RECEIPT, _METRICS))
    run_id = lineage['id']
    attempt = _checked_receipt(receipt, files[_METRICS], scope=scope, day=day, code_sha=code_sha, as_of=as_of,
                               result_set_sha256=result_set_sha256, run_id=run_id)
    path = f'/actions/runs/{run_id}/attempts/{attempt}'
    run = client.json(path)
    _need(_matches_run(run, run_id, code_sha) and run['run_attempt'] == attempt
          and run.get('status') in ('in_progress', 'completed'))
    jobs = _inventory(client, path + '/jobs?per_page=100', 'jobs')
    job = _named(jobs, 'checkpoint-audit')
    official = _named(jobs, 'official-score')
    _need(_matches_job(job, run, attempt) and _matches_job(official, run, attempt))
    _, official_end = _step(official, _OFFICIAL)
    compute_start, compute_end = _step(job, _AUDIT)
    upload_start, upload_end = _step(job, _UPLOAD)
    _need(official_end <= _server_time(official['completed_at']) <= _server_time(job['started_at'])
          and clock(receipt['as_of']) <= compute_start <= compute_end <= upload_start <= created <= upload_end)
    return dict(artifact_id=artifact_id, artifact_zip_sha256=artifact['digest'][7:], receipt=receipt)


def find_retained_checkpoint(client, scope, *, day, code_sha, as_of, result_set_sha256):
    """Return only a complete exact-scope proof; any unverifiable candidate is a cache miss."""
    try:
        _need(_matches(SHA, scope) and _matches(SHA, result_set_sha256) and _matches(COMMIT, code_sha)
              and checked_day(day).isoformat() == day)
        at = clock(as_of.isoformat() if isinstance(as_of, datetime) else as_of)
        path = '/actions/artifacts?per_page=100&name=' + _PREFIX + scope
        records = _inventory(client, path, 'artifacts')
    except _MISS:
        return None
    for artifact in sorted(records, key=lambda row: row['id']):
        try:
            return _retained(client, artifact, scope, day=day, code_sha=code_sha, as_of=at,
                             result_set_sha256=result_set_sha256)
        except _MISS:
            continue
    return None
