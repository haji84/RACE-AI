"""Retain verified, aggregate-only GORICAL pace evidence on the existing archive branch."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from math import isfinite
import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.keirin_github_evidence_client import API, _job_for_artifact
from race_ai.keirin_github_origin_evidence import OriginPolicy, _bundle
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from . import pace_calibration as pace
from .replay import JST
from .shadow_archive import PREFIX as GORICAL_PREFIX


PREFIX = f'{GORICAL_PREFIX}/pace-evidence'
FUTURE_PREFIX = f'{GORICAL_PREFIX}/pace-future'
WORKFLOW = '.github/workflows/keirin-gorical-pace.yml'
EVENTS = ('schedule', 'workflow_dispatch')
REPOSITORY = 'haji84/RACE-AI'
REPOSITORY_ID = 1416489937
SCHEMA = 'GORICAL_PACE_RETAINED_RESEARCH_V1'
PREFLIGHT = 'GORICAL_OFFICIAL_PACE_ROLLING_PREFLIGHT_V1'
VERDICT = 'GORICAL_OFFICIAL_PACE_EVALUATION_V1'
MAX_ZIP = 65_536
MAX_RETAINED = 8192
FUTURE_SCHEMA = 'GORICAL_OFFICIAL_PACE_FUTURE_REGISTRATION_V1'
FUTURE_WINDOW_DAYS = 7
FUTURE_MIN_DAYS = 4
# Allow the existing bounded Git write and remote readback to finish before the
# first evaluation day begins, including a retry near midnight.
_FUTURE_ARCHIVE_RESERVE = timedelta(minutes=10)
_PHASES = (('verdict', 'aggregate'), ('preflight', 'fit'))
_REASON_CODES = {'HALF_LAP_MAE_GAIN_UNCERTAIN', 'HALF_LAP_INTERVAL_REGRESSION', 'TRIFECTA_LOG_LOSS_REGRESSION',
                 'TRIFECTA_BRIER_REGRESSION', 'TRIFECTA_CALIBRATION_REGRESSION', 'TRIFECTA_TOP4_REGRESSION',
                 'BACK_LEADER_EVIDENCE_REQUIRED', 'BACK_LEADER_REGRESSION'}


def _need(ok, label):
    if not ok:
        raise ValueError('GORICAL_PACE_RETENTION_' + label)


def checked_signal(upstream, run_id, attempt, head):
    _need(type(run_id) is str and re.fullmatch('[1-9][0-9]{0,17}', run_id)
          and type(attempt) is str and re.fullmatch('[1-9][0-9]{0,8}', attempt)
          and type(head) is str and archive.COMMIT.fullmatch(head), 'ARGUMENTS')
    _need(type(upstream) is dict and upstream.get('id') == int(run_id)
          and upstream.get('run_attempt') == int(attempt) and upstream.get('head_sha') == head
          and upstream.get('path') == WORKFLOW and upstream.get('event') in EVENTS
          and upstream.get('head_branch') == 'main' and upstream.get('status') == 'completed'
          and all(is_repository(upstream.get(field)) for field in ('repository', 'head_repository')), 'RUN')


def is_repository(value):
    return (type(value) is dict and value.get('id') == REPOSITORY_ID
            and value.get('full_name') == REPOSITORY)


def _proof_list(data, field):
    items = data.get(field)
    _need(type(items) is list and all(type(item) is dict for item in items)
          and type(data.get('total_count')) is int and data['total_count'] == len(items) <= 100, 'INVENTORY')
    return items


def _sealed(report, schema):
    _need(type(report) is dict and report.get('schema') == schema, 'REPORT_SCHEMA')
    marker = checked_sha(report.get('evidence_sha256'))
    _need(digest({key: value for key, value in report.items() if key != 'evidence_sha256'}) == marker,
          'REPORT_DIGEST')
    return marker


def _count(value, limit):
    _need(type(value) is int and 0 <= value <= limit, 'COUNT')
    return value


def _plan(plan, head, completed, *, rolling=False):
    dates = plan['evaluation_days']
    _need(type(dates) is list and 1 <= len(dates) <= 4 and (not rolling or len(dates) == 4),
          'PLAN_DATES')
    archive_pin = plan['archive_commit']
    _need(plan == pace.study_plan(plan['fit_day'], archive_pin, head, last_day=dates[-1], now=completed),
          'PLAN_BINDING')
    return dict(fit_day=plan['fit_day'], evaluation_days=dates, official_index_commit=archive_pin)


def _preflight(report, head, completed):
    plan = _plan(report['plan'], head, completed, rolling=True)
    first = plan['fit_day']
    dates = plan['evaluation_days']
    indexed, geometry = (report[key] for key in ('indexed_races_upper_bound_by_day',
                                                   'geometry_races_upper_bound_by_day'))
    day_set = {first, *dates}
    _need(type(indexed) is dict and indexed.keys() == day_set
          and type(geometry) is dict and geometry.keys() == day_set, 'PREFLIGHT_DATES')
    for day in day_set:
        indexed_count = _count(indexed[day], pace.FIT_LIMIT if day == first else pace.EVALUATION_LIMIT)
        _count(geometry[day], indexed_count)
    state, counts = pace._rolling_coverage(indexed, geometry, first, dates)
    _need(all(type(report[key]) is int and report[key] == value for key, value in counts.items()),
          'PREFLIGHT_COUNTS')
    _need(report['state'] == state, 'PREFLIGHT_STATE')
    return dict(plan, state=state, counts=counts,
                by_day=[dict(day=day, indexed_upper_bound=indexed[day], geometry_upper_bound=geometry[day])
                        for day in (first, *dates)])


def _interval(interval):
    _need(interval is None or (type(interval) is list and len(interval) == 2
          and all(type(value) in (int, float) and isfinite(value) for value in interval)
          and interval[0] <= interval[1]), 'INTERVAL')
    return interval


def _metrics(arms, paired_races, starts):
    names = {'trifecta': 'hit4', 'exacta': 'hit2', 'winner': 'hit4', 'back_leader': 'hit4'}
    required = {'trifecta', 'exacta', 'winner'} if paired_races else set()
    result = {}
    for arm in ('current', 'candidate'):
        timing = arms[arm]['timing']
        _need(_count(timing['starts'], starts) == starts, 'TIMING_STARTS')
        measures = {key: timing[key] for key in ('mae_seconds', 'rmse_seconds', 'bias_seconds', 'interval_80_coverage')}
        if starts:
            _need(all(type(value) in (int, float) and isfinite(value) for value in measures.values())
                  and measures['mae_seconds'] >= 0 and measures['rmse_seconds'] >= 0
                  and 0 <= measures['interval_80_coverage'] <= 1, 'TIMING_METRICS')
        else:
            _need(all(value is None for value in measures.values()), 'TIMING_METRICS')
        scores = arms[arm]['scores']
        _need(type(scores) is dict and required <= scores.keys() <= names.keys(), 'ARM_MARKETS')
        projected = {}
        for market, metrics in scores.items():
            races = _count(metrics['races'], paired_races)
            _need(races > 0 and (market == 'back_leader' or races == paired_races), 'MARKET_RACES')
            hit_key = names[market]
            values = {key: metrics[key] for key in ('log_loss', 'brier', 'ece_10_equal_width')}
            _need(all(type(value) in (int, float) and isfinite(value) and value >= 0 for value in values.values())
                  and values['ece_10_equal_width'] <= 1, 'MARKET_METRICS')
            hit1, hit_top = _count(metrics['hit1'], races), _count(metrics[hit_key], races)
            _need(hit1 <= hit_top, 'MARKET_HITS')
            projected[market] = dict(values, races=races, hit1=hit1, **{hit_key: hit_top})
        result[arm] = dict(timing=dict(measures, starts=starts), scores=projected)
    _need(result['current']['scores'].keys() == result['candidate']['scores'].keys(), 'PAIRED_MARKETS')
    return result


def _verdict(report, head, completed):
    profile = report['profile']
    plan = _plan(profile['plan'], head, completed)
    _need(pace._validate_profile(profile, head) == profile['plan'], 'PROFILE')
    dates = plan['evaluation_days']
    by_day = {}
    _need(type(report['by_day']) is list and len(report['by_day']) <= len(dates), 'VERDICT_DAYS')
    for row in report['by_day']:
        day = row['day']
        _need(day in dates and day not in by_day, 'VERDICT_DAY')
        by_day[day] = dict(day=day, paired_races=_count(row['paired_races'], pace.EVALUATION_LIMIT),
                           evidence_sha256=checked_sha(row['evidence_sha256']))
    paired_days = sum(row['paired_races'] > 0 for row in by_day.values())
    paired_races = sum(row['paired_races'] for row in by_day.values())
    missing = sorted(set(dates) - by_day.keys())
    _need(report['missing_days'] == missing and report['paired_jst_days'] == paired_days
          and report['paired_races'] == paired_races and report['operational_model_changed'] is False
          and type(report['future_validation_races']) is int and report['future_validation_races'] == 0, 'VERDICT_SCOPE')
    starts = _count(report['paired_rider_starts'], paired_races * 9)
    timing = _interval(report['candidate_minus_current_mae_ci95_seconds'])
    ordering = _interval(report['candidate_minus_current_trifecta_log_loss_ci95'])
    arms = _metrics(report['arms'], paired_races, starts)
    reasons = []
    if profile['state'] != 'READY':
        state = profile['state']
    elif missing:
        state = 'HELD_EVALUATION_DAYS'
    elif paired_days < 4 or paired_races < pace.EVALUATION_MIN_RACES:
        state = 'HELD_PAIRED_EVALUATION_COVERAGE'
    else:
        reasons = pace._study_reasons(arms, timing)
        state = 'RETROSPECTIVE_REJECTED' if reasons else 'FUTURE_VALIDATION_REQUIRED'
    _need(report['state'] == state and report['reasons'] == reasons and set(reasons) <= _REASON_CODES, 'VERDICT_STATE')
    return dict(plan, state=state, reasons=reasons, profile_sha256=profile['evidence_sha256'],
                future_validation_races=0, operational_model_changed=False, arms=arms,
                final_pace_scale=profile['final_pace_scale'], missing_days=missing,
                counts=dict(paired_jst_days=paired_days, paired_races=paired_races, paired_rider_starts=starts,
                            training_races=profile['training']['paired_races'],
                            training_rider_starts=profile['training']['measured_starts']),
                candidate_minus_current_mae_ci95_seconds=timing,
                candidate_minus_current_trifecta_log_loss_ci95=ordering,
                by_day=[by_day[day] for day in sorted(by_day)])


def _retained(kind, head, attempt, proof):
    report = proof['report']
    evidence = _sealed(report, VERDICT if kind == 'verdict' else PREFLIGHT)
    projected = (_verdict if kind == 'verdict' else _preflight)(report, head, proof['completed_at'])
    selected = dict(projected, kind=kind, schema=report['schema'], report_evidence_sha256=evidence)
    source = dict(upstream_run_id=proof['run_id'], upstream_run_attempt=int(attempt), upstream_sha=head,
                  job_id=proof['job_id'], artifact_id=proof['artifact_id'], archive_sha256=proof['archive_sha256'],
                  report_sha256=sha256(next(iter(proof['members'].values()))).hexdigest(),
                  job_completed_at=proof['completed_at'].isoformat())
    content = dict(schema=SCHEMA, report=selected, source=source)
    return dict(content, evidence_sha256=digest(content))


def read_pace_evidence(client, run_id, attempt, head):
    """Authenticate the strongest available safe report from this exact completed attempt."""
    # Validate arguments before constructing a request. The workflow context is
    # independently validated by the runtime entry point.
    _need(type(run_id) is str and re.fullmatch('[1-9][0-9]{0,17}', run_id)
          and type(attempt) is str and re.fullmatch('[1-9][0-9]{0,8}', attempt), 'ARGUMENTS')
    root = f'/actions/runs/{run_id}'
    run = client.json(f'{root}/attempts/{attempt}')
    checked_signal(run, run_id, attempt, head)
    _need(run.get('url') == API + root, 'RUN_URL')
    artifacts = _proof_list(client.json(f'{root}/artifacts?per_page=100'), 'artifacts')
    candidates = []
    for kind, job_name in _PHASES:
        name = f'gorical-pace-{kind}-{attempt}'
        found = [item for item in artifacts if item.get('name') == name]
        _need(len(found) <= 1, 'ARTIFACT_AMBIGUOUS')
        if found and found[0].get('expired') is not True:
            candidates.append((kind, job_name, name, found[0]))
    if not candidates:
        return None
    jobs = _proof_list(client.json(f'{root}/jobs?per_page=100&filter=all'), 'jobs')
    exact = [job for job in jobs if job.get('run_attempt') == int(attempt)]
    for kind, job_name, name, item in candidates:
        matching = [job for job in exact if job.get('name') == job_name
                    and job.get('status') == 'completed' and job.get('conclusion') == 'success']
        if not matching:
            continue
        job = _job_for_artifact(matching, job_name, item)
        artifact_id = item.get('id')
        _need(type(artifact_id) is int and 0 < artifact_id < 10**18 and item.get('expired') is False
              and 0 < _count(item.get('size_in_bytes'), MAX_ZIP), 'ARTIFACT_SIZE_OR_ID')
        raw = client._read(f'/actions/artifacts/{artifact_id}/zip', archive=True)
        _need(type(raw) is bytes and 0 < len(raw) <= MAX_ZIP, 'ARTIFACT_BYTES')
        policy = OriginPolicy(producer_workflow_path=WORKFLOW, producer_job_name=job_name,
                              producer_artifact_name=name, producer_report_member=f'gorical-pace-{kind}.json')
        bundle = _bundle(dict(run=run, job=job, artifact=item, archive_bytes=raw), role='producer', policy=policy)
        return _retained(kind, head, attempt, bundle)
    return None


def _archive_record(retained):
    _sealed(retained, SCHEMA)
    _need(retained.keys() == {'schema', 'report', 'source', 'evidence_sha256'}, 'ARCHIVE_RECORD')
    report, source = retained['report'], retained['source']
    _need(source.keys() == {'upstream_run_id', 'upstream_run_attempt', 'upstream_sha', 'job_id', 'artifact_id',
                           'archive_sha256', 'report_sha256', 'job_completed_at'}, 'ARCHIVE_SOURCE')
    _need(all(0 < _count(source[key], 10**18 - 1) for key in ('upstream_run_id', 'job_id', 'artifact_id'))
          and 0 < _count(source['upstream_run_attempt'], 10**9 - 1)
          and type(source['upstream_sha']) is str and archive.COMMIT.fullmatch(source['upstream_sha']), 'ARCHIVE_RUN')
    for key in ('archive_sha256', 'report_sha256'):
        checked_sha(source[key])
    clock(source['job_completed_at'])
    day = checked_day(report['fit_day']).isoformat()
    evidence = checked_sha(report['report_evidence_sha256'])
    pin = report['official_index_commit']
    _need(type(pin) is str and archive.COMMIT.fullmatch(pin), 'ARCHIVE_PIN')
    basic = {'fit_day', 'evaluation_days', 'official_index_commit', 'state', 'counts',
             'kind', 'schema', 'report_evidence_sha256', 'by_day'}
    if report['kind'] == 'preflight':
        _need(report.keys() == basic and report['schema'] == PREFLIGHT, 'ARCHIVE_PREFLIGHT')
        for item in report['by_day']:
            _need(item.keys() == {'day', 'indexed_upper_bound', 'geometry_upper_bound'}, 'ARCHIVE_PREFLIGHT_DAY')
            checked_day(item['day'])
            _count(item['geometry_upper_bound'], _count(item['indexed_upper_bound'], pace.EVALUATION_LIMIT))
    else:
        extra = {'reasons', 'arms', 'profile_sha256', 'final_pace_scale', 'missing_days',
                 'candidate_minus_current_mae_ci95_seconds', 'candidate_minus_current_trifecta_log_loss_ci95',
                 'future_validation_races', 'operational_model_changed'}
        _need(report['kind'] == 'verdict' and report.keys() == basic | extra and report['schema'] == VERDICT,
              'ARCHIVE_VERDICT')
        for item in report['by_day']:
            _need(item.keys() == {'day', 'paired_races', 'evidence_sha256'}, 'ARCHIVE_VERDICT_DAY')
            checked_day(item['day'])
            checked_sha(item['evidence_sha256'])
            _count(item['paired_races'], pace.EVALUATION_LIMIT)
        for field in ('candidate_minus_current_mae_ci95_seconds', 'candidate_minus_current_trifecta_log_loss_ci95'):
            _interval(report[field])
        checked_sha(report['profile_sha256'])
        _need(type(report['reasons']) is list and set(report['reasons']) <= _REASON_CODES
              and report['operational_model_changed'] is False and _count(report['future_validation_races'], 0) == 0
              and (report['final_pace_scale'] is None or (type(report['final_pace_scale']) in (int, float)
                   and pace.MIN_FINAL_PACE_SCALE <= report['final_pace_scale'] <= pace.MAX_FINAL_PACE_SCALE)),
              'ARCHIVE_VERDICT_SCOPE')
        pairs = _count(report['counts']['paired_races'], 4 * pace.EVALUATION_LIMIT)
        starts = _count(report['counts']['paired_rider_starts'], pairs * 9)
        _need(_metrics(report['arms'], pairs, starts) == report['arms'], 'ARCHIVE_ARM_METRICS')
        for value in report['missing_days']:
            checked_day(value)
    for value in report['evaluation_days']:
        checked_day(value)
    _need(type(report['state']) is str and report['state'] in {
        'READY_FOR_AUTHENTICATED_FIT', 'HELD_INDEXED_TRAINING_COVERAGE', 'HELD_INDEXED_EVALUATION_COVERAGE',
        'HELD_TRAINING_GEOMETRY', 'HELD_EVALUATION_GEOMETRY', 'HELD_TRAINING_COVERAGE',
        'NO_PARAMETER_CHANGE', 'HELD_EVALUATION_DAYS', 'HELD_PAIRED_EVALUATION_COVERAGE',
        'RETROSPECTIVE_REJECTED', 'FUTURE_VALIDATION_REQUIRED',
    }, 'ARCHIVE_STATE')
    _need(type(report['counts']) is dict and report['counts'].keys() == ({
        'training_races_upper_bound', 'evaluation_races_upper_bound', 'indexed_evaluation_days',
        'training_geometry_races_upper_bound', 'evaluation_geometry_races_upper_bound', 'geometry_evaluation_days',
    } if report['kind'] == 'preflight' else {
        'paired_jst_days', 'paired_races', 'paired_rider_starts', 'training_races', 'training_rider_starts',
    }), 'ARCHIVE_COUNTS')
    for value in report['counts'].values():
        _count(value, 4 * pace.EVALUATION_LIMIT * 9)
    return report, pin, f'{PREFIX}/{day}/{evidence}.json'


def _future_registration(retained, registered_at):
    report, source = retained['report'], retained['source']
    if report['state'] != 'FUTURE_VALIDATION_REQUIRED':
        return None
    completed = clock(source['job_completed_at'])
    registered_at = clock(registered_at.isoformat())
    _need(report['kind'] == 'verdict' and completed <= registered_at, 'FUTURE_CLOCK')
    plan = pace.study_plan(report['fit_day'], report['official_index_commit'], source['upstream_sha'],
                           now=completed)
    days = report['evaluation_days']
    by_day = {row['day']: row['paired_races'] for row in report['by_day']}
    counts = report['counts']
    scale = report['final_pace_scale']
    _need(days == plan['evaluation_days'] and len(days) == FUTURE_MIN_DAYS
          and len(report['by_day']) == FUTURE_MIN_DAYS and by_day.keys() == set(days)
          and all(by_day.values()) and counts['paired_jst_days'] == FUTURE_MIN_DAYS
          and sum(by_day.values()) == counts['paired_races'] >= pace.EVALUATION_MIN_RACES
          and counts['training_races'] >= pace.FIT_MIN_RACES
          and counts['training_rider_starts'] >= pace.FIT_MIN_STARTS
          and type(scale) in (int, float) and scale != 1
          and not report['missing_days'] and not report['reasons']
          and not pace._study_reasons(report['arms'], report['candidate_minus_current_mae_ci95_seconds']),
          'FUTURE_QUALIFICATION')
    first = (registered_at + _FUTURE_ARCHIVE_RESERVE).astimezone(JST).date() + timedelta(days=1)
    last = first + timedelta(days=FUTURE_WINDOW_DAYS - 1)
    return pace._seal(dict(
        schema=FUTURE_SCHEMA, state='REGISTERED_SHADOW', operational_model_changed=False,
        registered_at=registered_at.isoformat(), first_day=first.isoformat(), last_day=last.isoformat(),
        minimum_paired_jst_days=FUTURE_MIN_DAYS, minimum_paired_races=pace.EVALUATION_MIN_RACES,
        final_pace_scale=scale, study_fit_day=report['fit_day'],
        official_index_commit=report['official_index_commit'], qualification_code_sha=source['upstream_sha'],
        qualification_report_sha256=report['report_evidence_sha256'], profile_sha256=report['profile_sha256'],
        retained_evidence_sha256=retained['evidence_sha256'],
    ))


def _future_path(day):
    return f'{FUTURE_PREFIX}/{day.isoformat()}.json'


def _future_overlaps(repo, head, registration):
    first = checked_day(registration['first_day'])
    overlap = {_future_path(first + timedelta(days=offset))
               for offset in range(1 - FUTURE_WINDOW_DAYS, FUTURE_WINDOW_DAYS)}
    _, paths = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', head, '--', FUTURE_PREFIX)
    return bool(overlap.intersection(paths.splitlines()))


def _now():
    return datetime.now(timezone.utc)


def append_pace_evidence(repo, retained, *, synthetic_local=False, now=_now):
    """Write one immutable aggregate revision; repeated reports retain the first receipt."""
    report, pin, path = _archive_record(retained)
    registration = _future_registration(retained, now())
    content = (json.dumps(retained, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()
    _need(len(content) <= MAX_RETAINED, 'ARCHIVE_BYTES')
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    for _ in range(3):
        head = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, head, okay=True)
        _need(status == 0, 'INDEX_ANCESTRY')
        previous = archive.read_blob_bytes(repo, head, path, max_bytes=MAX_RETAINED)
        if previous is not None:
            stored = json.loads(previous)
            stored_report, _, stored_path = _archive_record(stored)
            _need(stored_path == path and stored_report == report, 'ARCHIVE_CONFLICT')
            return dict(written=False, archive_commit=head, readback_commit=head,
                        retained_evidence_sha256=stored['evidence_sha256'])
        files, future = {path: content}, {}
        if registration is not None:
            registration = _future_registration(retained, now())
            if _future_overlaps(repo, head, registration):
                future = dict(future_registration_state='HELD_OVERLAPPING_FUTURE_WINDOW')
            else:
                files[_future_path(checked_day(registration['first_day']))] = (
                    json.dumps(registration, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n'
                ).encode()
                future = dict(future_registration_state=registration['state'],
                              future_registration_sha256=registration['evidence_sha256'],
                              future_first_day=registration['first_day'], future_last_day=registration['last_day'])
        status, after = archive._push_archive_files(repo, head, files, 'archive(keirin): retain GORICAL pace evidence')
        if status == 0:
            readback = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
            status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', after, readback, okay=True)
            _need(status == 0 and all(archive.read_blob_bytes(repo, readback, item, max_bytes=MAX_RETAINED) == value
                                      for item, value in files.items()),
                  'ARCHIVE_READBACK')
            return dict(written=True, archive_commit=after, readback_commit=readback,
                        retained_evidence_sha256=retained['evidence_sha256'], **future)
    raise archive.GitCipherArchiveError('GORICAL_PACE_ARCHIVE_CONCURRENT_WRITE_EXHAUSTED')
