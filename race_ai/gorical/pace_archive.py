"""Retain verified, aggregate-only GORICAL pace evidence on the existing archive branch."""
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
from math import isfinite
import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.keirin_github_evidence_client import API, _job_for_artifact
from race_ai.keirin_github_origin_evidence import OriginPolicy, _bundle
from race_ai.keirin_official_run_history import MAX_CIPHER_BYTES
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from . import pace_calibration as pace
from . import score_privacy
from .official import T15
from .replay import JST
from .shadow_archive import PREFIX as GORICAL_PREFIX


PREFIX = f'{GORICAL_PREFIX}/pace-evidence'
FUTURE_PREFIX = f'{GORICAL_PREFIX}/pace-future'
_FUTURE_REVIEW_PREFIX = f'{FUTURE_PREFIX}/reviews'
WORKFLOW = '.github/workflows/keirin-gorical-pace.yml'
EVENTS = ('schedule', 'workflow_dispatch', 'repository_dispatch')
REPOSITORY = 'haji84/RACE-AI'
REPOSITORY_ID = 1416489937
SCHEMA = 'GORICAL_PACE_RETAINED_RESEARCH_V1'
PREFLIGHT = 'GORICAL_OFFICIAL_PACE_ROLLING_PREFLIGHT_V1'
VERDICT = 'GORICAL_OFFICIAL_PACE_EVALUATION_V1'
MAX_ZIP = 65_536
MAX_RETAINED = 8192
FUTURE_SCHEMA = 'GORICAL_OFFICIAL_PACE_FUTURE_REGISTRATION_V1'
FUTURE_HIT1_SELECTION_POLICY = 'TRIFECTA_HIT1_NON_REGRESSION_V1'
_HIT1_REGRESSION_REASON = 'TRIFECTA_HIT1_REGRESSION'
_HIT1_UNCERTAIN_STATE = 'HELD_FUTURE_HIT1_UNCERTAIN'
_FUTURE_REVIEW_SCHEMA = 'GORICAL_OFFICIAL_PACE_FUTURE_RETAINED_V1'
_FUTURE_REVIEW_PRIVATE_SCHEMA = 'GORICAL_OFFICIAL_PACE_FUTURE_RETAINED_V2'
FUTURE_WINDOW_DAYS = 7
FUTURE_MIN_DAYS = 4
_RETAINED_PACE_REPLAY_COUNT = 4
# Allow the existing bounded Git write and remote readback to finish before the
# first evaluation day begins, including a retry near midnight.
_FUTURE_ARCHIVE_RESERVE = timedelta(minutes=10)
_PACE_MODEL_PATHS = (
    'race_ai/gorical/model.py', 'race_ai/gorical/official.py', 'race_ai/gorical/replay.py',
    'race_ai/gorical/pace_calibration.py', 'race_ai/keirin_official_nationwide_records.py',
    'research/chatgpt_dt_r1/official_history.py', 'research/chatgpt_dt_r1/official_inputs.py',
    'research/chatgpt_dt_r1/policy.py', 'research/chatgpt_dt_r1/requirements.txt',
    'research/chatgpt_dt_r1/venues.py', 'research/chatgpt_dt_r1/fixtures/venue_geometry.json',
    'scripts/keirin_dt_r1_future_shadow.py',
)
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
          and all(is_repository(upstream.get(field)) for field in ('repository', 'head_repository'))
          and (upstream['event'] != 'repository_dispatch' or _is_actions_bot(upstream.get('actor'))), 'RUN')


def _is_actions_bot(value):
    return (type(value) is dict and type(value.get('id')) is int and value['id'] == 41898282
            and value.get('login') == 'github-actions[bot]' and value.get('type') == 'Bot')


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


def _pairing_upper_bound(report, paired_races, days):
    if 'paired_races_upper_bound' not in report:
        return {}
    bound = _count(report['paired_races_upper_bound'], len(days) * pace.EVALUATION_LIMIT)
    _need(not report['missing_days'] and paired_races <= bound, 'VERDICT_PAIRING_UPPER_BOUND')
    return dict(paired_races_upper_bound=bound)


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
                by_day=[by_day[day] for day in sorted(by_day)], **_pairing_upper_bound(report, paired_races, dates))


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
                              producer_artifact_name=name, producer_report_member=f'gorical-pace-{kind}.json',
                              allowed_events=EVENTS)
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
        fields = basic | extra
        _need(report['kind'] == 'verdict' and fields <= report.keys() <= fields | {'paired_races_upper_bound'}
              and report['schema'] == VERDICT,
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
        _pairing_upper_bound(report, pairs, report['evaluation_days'])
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


def _future_registration(retained, registered_at, *, selection_policy=FUTURE_HIT1_SELECTION_POLICY):
    _need(selection_policy in (None, FUTURE_HIT1_SELECTION_POLICY), 'FUTURE_SELECTION_POLICY')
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
        **({'selection_policy': selection_policy} if selection_policy is not None else {}),
    ))


def _future_path(day):
    return f'{FUTURE_PREFIX}/{day.isoformat()}.json'


def _future_paths(repo, head):
    _, paths = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', head, '--', FUTURE_PREFIX)
    return set(paths.splitlines())


def _active_future_paths(repo, pin, day):
    possible = [_future_path(day - timedelta(days=offset)) for offset in range(FUTURE_WINDOW_DAYS)]
    _, paths = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', pin,
                           '--', *possible, timeout=3)
    return set(paths.splitlines())


def _future_overlaps(repo, head, registration):
    first = checked_day(registration['first_day'])
    overlap = {_future_path(first + timedelta(days=offset))
               for offset in range(1 - FUTURE_WINDOW_DAYS, FUTURE_WINDOW_DAYS)}
    return bool(overlap & _future_paths(repo, head))


def read_future_registration(repo, pin, day):
    """Read the one qualifying registration available at this official archive pin."""
    day = checked_day(day)
    official._check_archive_commit(repo, pin)
    paths = _active_future_paths(repo, pin, day)
    if not paths:
        return None
    _need(len(paths) == 1, 'FUTURE_OVERLAP')
    path = paths.pop()
    raw = archive.read_blob_bytes(repo, pin, path, max_bytes=MAX_RETAINED)
    _need(raw is not None, 'FUTURE_SUBSCRIPTION_MISSING')
    registration = json.loads(raw)
    _sealed(registration, FUTURE_SCHEMA)
    first = checked_day(registration['first_day'])
    registered_at = clock(registration['registered_at'])
    _need(path == _future_path(first) and first <= day <= checked_day(registration['last_day']),
          'FUTURE_WINDOW_BINDING')

    fit_day = checked_day(registration['study_fit_day']).isoformat()
    qualification = checked_sha(registration['qualification_report_sha256'])
    verdict_path = f'{PREFIX}/{fit_day}/{qualification}.json'
    verdict_bytes = archive.read_blob_bytes(repo, pin, verdict_path, max_bytes=MAX_RETAINED)
    _need(verdict_bytes is not None, 'FUTURE_VERDICT_MISSING')
    retained = json.loads(verdict_bytes)
    _, original_pin, stored_path = _archive_record(retained)
    _need(stored_path == verdict_path and _future_registration(
        retained, registered_at, selection_policy=registration.get('selection_policy')) == registration,
          'FUTURE_QUALIFICATION_BINDING')

    _, introduced = archive._cmd(repo, '--no-replace-objects', 'log', '--first-parent', '--no-renames',
                                 '--diff-filter=A', '-1', '--format=%H', pin, '--', path)
    _need(bool(archive.COMMIT.fullmatch(introduced)), 'FUTURE_INTRODUCTION_MISSING')
    _, changes = archive._cmd(repo, '--no-replace-objects', 'diff-tree', '--no-commit-id', '--no-renames',
                              '--name-status', '-r', introduced)
    _need(set(changes.splitlines()) == {f'A\t{path}', f'A\t{verdict_path}'}
          and archive.read_blob_bytes(repo, introduced, path, max_bytes=MAX_RETAINED) == raw
          and archive.read_blob_bytes(repo, introduced, verdict_path, max_bytes=MAX_RETAINED) == verdict_bytes,
          'FUTURE_ATOMIC_REGISTRATION')
    _, commit_clock = archive._cmd(repo, '--no-replace-objects', 'show', '-s', '--format=%cI', introduced)
    committed = clock(commit_clock)
    lineage, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', original_pin, introduced,
                              okay=True)
    _need(lineage == 0 and registered_at.replace(microsecond=0) <= committed
          and committed.astimezone(JST).date() < first, 'FUTURE_ARCHIVE_CLOCK_OR_LINEAGE')
    return registration


def read_compatible_future_registration(repo, pin, day, code_commit):
    """Allow other releases to use the registration when the evaluated code matches."""
    _need(type(code_commit) is str and archive.COMMIT.fullmatch(code_commit), 'FUTURE_CODE_PIN')
    registration = read_future_registration(repo, pin, day)
    if registration is None:
        return None
    qualification = registration['qualification_code_sha']
    if code_commit == qualification:
        return registration
    for commit in (code_commit, qualification):
        present, _ = archive._cmd(repo, '--no-replace-objects', 'cat-file', '-e', f'{commit}^{{commit}}', okay=True)
        if present:
            archive._cmd(repo, 'fetch', '--no-tags', '--no-write-fetch-head', '--depth=1',
                         '--filter=blob:none', '--no-recurse-submodules', 'origin', commit)
    changed, _ = archive._cmd(repo, '--no-replace-objects', 'diff', '--quiet', '--no-ext-diff', qualification,
                             code_commit, '--', *_PACE_MODEL_PATHS, okay=True)
    _need(changed in (0, 1), 'FUTURE_CODE_COMPARISON')
    return None if changed else registration


def _future_registration_worker(output, repo, pin, day, code_commit):
    from .comparators import _silence_worker

    _silence_worker()
    with output:
        try:
            output.send(read_compatible_future_registration(repo, pin, day, code_commit))
        except (KeyError, OSError, TypeError, ValueError):
            return


def read_future_registration_with_budget(repo, pin, day, code_commit):
    """Keep optional registration verification outside the primary clock budget."""
    _need(type(pin) is str and archive.COMMIT.fullmatch(pin), 'FUTURE_INDEX_PIN')
    if not _active_future_paths(repo, pin, checked_day(day)):
        return None
    from .comparators import _bounded_worker

    try:
        result = _bounded_worker(_future_registration_worker, (repo, pin, day, code_commit), 8)
    except TimeoutError as error:
        raise ValueError('GORICAL_PACE_REGISTRATION_LOOKUP_TIMEOUT') from error
    _need(result is None or type(result) is dict, 'FUTURE_SUBSCRIPTION_UNAVAILABLE')
    return result


def _future_review_tree(repo, pin, registration):
    first = checked_day(registration['first_day'])
    days = [(first + timedelta(days=offset)).isoformat() for offset in range(FUTURE_WINDOW_DAYS)]
    paths = [f'{official.ROOT}/{day}/index.json' for day in days]
    paths.extend(f'{GORICAL_PREFIX}/{day}' for day in days)
    _, tree = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '--full-tree', pin, '--', *paths)
    return digest(dict(registration_sha256=registration['evidence_sha256'], input_trees=tree.splitlines()))


def _future_review_path(registration, scope):
    return f"{_FUTURE_REVIEW_PREFIX}/{checked_sha(registration['evidence_sha256'])}/{checked_sha(scope)}.json"


def _future_metrics_path(path):
    return path.removesuffix('.json') + '.metrics.sealed.json'


def public_future_review_report(report):
    fields = ('registration_sha256', 'first_day', 'last_day', 'observed_at', 'state', 'final_pace_scale',
              'paired_jst_days', 'paired_races', 'paired_rider_starts', 'missing_days', 'operational_model_changed')
    value = {field: report[field] for field in fields}
    reasons = _REASON_CODES
    if 'selection_policy' in report:
        _need(report['selection_policy'] == FUTURE_HIT1_SELECTION_POLICY, 'FUTURE_SELECTION_POLICY')
        value['selection_policy'] = report['selection_policy']
        reasons = reasons | {_HIT1_REGRESSION_REASON}
    _need(type(report['reasons']) is list and all(reason in reasons for reason in report['reasons']),
          'FUTURE_REVIEW_REASONS')
    value.update(schema='GORICAL_OFFICIAL_PACE_FUTURE_PUBLIC_V2', reasons=report['reasons'],
                 by_day=[{key: row[key] for key in ('day', 'paired_races', 'paired_rider_starts')}
                         for row in report['by_day']])
    return value


def _future_review_metrics_ref(document):
    return digest({key: value for key, value in document.items()
                   if key not in ('evidence_sha256', 'metrics_cipher_sha256')})


def _closed_future_windows(paths, today):
    for path in sorted(paths, reverse=True):
        name = path.removeprefix(FUTURE_PREFIX + '/')
        if not re.fullmatch(r'20[0-9]{2}-[0-9]{2}-[0-9]{2}\.json', name):
            continue
        first = checked_day(name.removesuffix('.json'))
        last = first + timedelta(days=FUTURE_WINDOW_DAYS - 1)
        if last < today:
            yield first, last


def next_closed_future_review(repo, pin, at):
    """Select one elapsed window or an elapsed window with amended official inputs."""
    official._check_archive_commit(repo, pin)
    today = clock(at.isoformat()).astimezone(JST).date()
    paths = _future_paths(repo, pin)
    for first, last in _closed_future_windows(paths, today):
        registration = read_future_registration(repo, pin, last.isoformat())
        _need(registration is not None and registration['first_day'] == first.isoformat(), 'FUTURE_REVIEW_WINDOW')
        scope = _future_review_tree(repo, pin, registration)
        if _future_review_path(registration, scope) not in paths:
            return registration, scope
    return None


def _checked_future_review(repo, head, registration, path, raw, private_pem):
    from .pace_prospective import EVALUATION_SCHEMA

    record = json.loads(raw)
    schema = record.get('schema')
    _need(schema in (_FUTURE_REVIEW_SCHEMA, _FUTURE_REVIEW_PRIVATE_SCHEMA), 'FUTURE_RESEARCH_HISTORY')
    _sealed(record, schema)
    report = record['report']
    encrypted = None
    if schema == _FUTURE_REVIEW_PRIVATE_SCHEMA:
        fields = {'schema', 'official_index_commit', 'scoring_code_commit', 'input_tree_sha256', 'report',
                  'research_decision', 'metrics_cipher_sha256', 'evidence_sha256'}
        _need(record.keys() == fields, 'FUTURE_REVIEW_PUBLIC_FIELDS')
        encrypted = archive.read_blob_bytes(repo, head, _future_metrics_path(path), max_bytes=MAX_CIPHER_BYTES)
        _need(bool(private_pem) and encrypted is not None
              and sha256(encrypted).hexdigest() == record['metrics_cipher_sha256'], 'FUTURE_REVIEW_METRICS_PAIR')
        report = score_privacy.open_score_metrics(encrypted, private_pem, registration['last_day'],
                                                   report_ref=_future_review_metrics_ref(record),
                                                   scope=score_privacy.PACE_REVIEW_SCOPE)
        _need(public_future_review_report(report) == record['report'], 'FUTURE_REVIEW_PUBLIC_BINDING')
    _sealed(report, EVALUATION_SCHEMA)
    _need(report['registration_sha256'] == registration['evidence_sha256']
          and report.get('selection_policy') == registration.get('selection_policy')
          and path == _future_review_path(registration, record['input_tree_sha256'])
          and type(record['official_index_commit']) is str and archive.COMMIT.fullmatch(record['official_index_commit']),
          'FUTURE_RESEARCH_HISTORY_BINDING')
    return record, report, encrypted


def _prior_future_review(repo, head, registration, private_pem):
    identity = checked_sha(registration['evidence_sha256'])
    prefix = f'{_FUTURE_REVIEW_PREFIX}/{identity}/'
    _, listing = archive._cmd(repo, '--no-replace-objects', 'log', '--first-parent', '--no-renames',
                              '--diff-filter=A', '-1', '--format=', '--name-only', head, '--', prefix)
    if not listing:
        return None
    entries = listing.splitlines()
    paths = [path for path in entries
             if not re.fullmatch(re.escape(prefix) + r'[a-f0-9]{64}\.metrics\.sealed\.json', path)]
    _need(len(paths) == 1 and set(entries) <= {paths[0], _future_metrics_path(paths[0])}, 'FUTURE_RESEARCH_HISTORY')
    raw = archive.read_blob_bytes(repo, head, paths[0], max_bytes=MAX_RETAINED)
    _need(raw is not None, 'FUTURE_RESEARCH_HISTORY')
    return _checked_future_review(repo, head, registration, paths[0], raw, private_pem)


def _hit1_future_verdict(report, state, reasons):
    if 'selection_policy' not in report:
        _need('candidate_minus_current_trifecta_hit1_ci95' not in report, 'FUTURE_SELECTION_POLICY')
        return state, reasons
    _need(report['selection_policy'] == FUTURE_HIT1_SELECTION_POLICY, 'FUTURE_SELECTION_POLICY')
    interval = _interval(report['candidate_minus_current_trifecta_hit1_ci95'])
    _need(interval is None or -1. <= interval[0] <= interval[1] <= 1., 'FUTURE_TRIFECTA_HIT1_INTERVAL')
    races = report['paired_races']
    if races:
        current, candidate = (report['arms'][arm]['scores']['trifecta'] for arm in ('current', 'candidate'))
        before, after = (_count(score['hit1'], races) for score in (current, candidate))
        _need(current['races'] == candidate['races'] == races
              and not (after < before and interval is not None and interval[0] >= 0)
              and not (after >= before and interval is not None and interval[1] < 0),
              'FUTURE_TRIFECTA_HIT1_COUNTS')
    if state in ('FUTURE_REJECTED', 'FUTURE_VALIDATED_SHADOW_ONLY') and interval is not None and interval[1] < 0:
        return 'FUTURE_REJECTED', [*reasons, _HIT1_REGRESSION_REASON]
    if state == 'FUTURE_VALIDATED_SHADOW_ONLY' and (interval is None or interval[0] < 0):
        return _HIT1_UNCERTAIN_STATE, reasons
    return state, reasons


def _research_pace_decision(report, previous):
    prior = 1.0 if previous is None else previous.get('research_decision', {}).get('selected_final_pace_scale', 1.0)
    scale = report['final_pace_scale']
    _need(type(prior) in (int, float) and prior in (1.0, scale), 'FUTURE_RESEARCH_PRIOR_SCALE')
    days, races = report['paired_jst_days'], report['paired_races']
    _need(type(days) is int and 0 <= days <= FUTURE_WINDOW_DAYS
          and type(races) is int and races >= days and report['missing_days'] == [], 'FUTURE_RESEARCH_COVERAGE')
    timing_interval = _interval(report['candidate_minus_current_mae_ci95_seconds'])
    expected, reasons = 'HELD_FUTURE_PAIRED_COVERAGE', []
    enough_pairs = days >= FUTURE_MIN_DAYS and races >= pace.EVALUATION_MIN_RACES
    if enough_pairs:
        reasons = pace._study_reasons(report['arms'], timing_interval)
        expected = 'FUTURE_REJECTED' if reasons else 'FUTURE_VALIDATED_SHADOW_ONLY'
    expected, reasons = _hit1_future_verdict(report, expected, reasons)
    _need(report['state'] == expected and report['reasons'] == reasons, 'FUTURE_RESEARCH_VERDICT')
    interval = _interval(report['candidate_minus_current_trifecta_log_loss_ci95'])
    good = report['state'] == 'FUTURE_VALIDATED_SHADOW_ONLY' and interval is not None and interval[1] < 0
    if good:
        state = 'RESEARCH_PACE_RETAINED' if prior == scale else 'RESEARCH_PACE_ADOPTED'
    elif prior == scale:
        state = 'RESEARCH_PACE_ROLLED_BACK'
    elif report['state'] == 'FUTURE_REJECTED':
        state = 'RESEARCH_PACE_REJECTED'
    else:
        state = 'RESEARCH_PACE_HELD'
    return dict(state=state, selected_final_pace_scale=scale if good else 1.0, previous_final_pace_scale=prior,
                prior_review_evidence_sha256=previous['evidence_sha256'] if previous else None,
                operational_model_changed=False)


def read_research_pace_selection(repo, pin, first_day, target_day, code_commit, *, private_pem=None):
    """Use the current reviewed selection only in a later research replay."""
    from .pace_prospective import EVALUATION_SCHEMA

    first, target = checked_day(first_day), checked_day(target_day)
    last = first + timedelta(days=FUTURE_WINDOW_DAYS - 1)
    registration = read_compatible_future_registration(repo, pin, last.isoformat(), code_commit)
    _need(registration is not None and registration['first_day'] == first_day, 'FUTURE_RESEARCH_SELECTION_REGISTRATION')
    latest = _prior_future_review(repo, pin, registration, private_pem)
    _need(latest is not None, 'FUTURE_RESEARCH_SELECTION_UNAVAILABLE')
    record, report, encrypted = latest
    scope = _future_review_tree(repo, pin, registration)
    _need(record['input_tree_sha256'] == scope, 'FUTURE_RESEARCH_SELECTION_SCOPE')

    path = _future_review_path(registration, scope)
    _, entry = archive._cmd(repo, '--no-replace-objects', 'log', '--first-parent', '--no-renames',
                            '--diff-filter=A', '-1', '--format=%H%n%cI', pin, '--', path)
    lines = entry.splitlines()
    _need(len(lines) == 2 and archive.COMMIT.fullmatch(lines[0]), 'FUTURE_RESEARCH_SELECTION_INTRODUCTION')
    introduced, committed = lines[0], clock(lines[1])
    _, changes = archive._cmd(repo, '--no-replace-objects', 'diff-tree', '--no-commit-id', '--no-renames',
                              '--name-status', '-r', introduced)
    raw = archive.read_blob_bytes(repo, introduced, path, max_bytes=MAX_RETAINED)
    expected = [f'A\t{path}']
    if encrypted is not None:
        metrics_path = _future_metrics_path(path)
        expected.append(f'A\t{metrics_path}')
        _need(archive.read_blob_bytes(repo, introduced, metrics_path, max_bytes=MAX_CIPHER_BYTES) == encrypted,
              'FUTURE_RESEARCH_SELECTION_METRICS_IMMUTABILITY')
    _need(sorted(changes.splitlines()) == sorted(expected) and raw is not None and json.loads(raw) == record,
          'FUTURE_RESEARCH_SELECTION_IMMUTABILITY')

    _sealed(report, EVALUATION_SCHEMA)
    observed = clock(report['observed_at'])
    earliest_target_t15 = datetime.combine(target, time.min, JST) - T15
    _need(last < observed.astimezone(JST).date() and observed.replace(microsecond=0) <= committed
          and committed < earliest_target_t15, 'FUTURE_RESEARCH_SELECTION_CLOCK')
    _need(all(report[key] == registration[key] for key in ('first_day', 'last_day', 'final_pace_scale'))
          and report['operational_model_changed'] is False
          and archive.COMMIT.fullmatch(record['scoring_code_commit']), 'FUTURE_RESEARCH_SELECTION_BINDING')
    source_pin = record['official_index_commit']
    _, parent = archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', introduced + '^')
    lineage, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', source_pin, parent, okay=True)
    _need(lineage == 0 and _future_review_tree(repo, source_pin, registration) == scope,
          'FUTURE_RESEARCH_SELECTION_LINEAGE')

    previous = _prior_future_review(repo, parent, registration, private_pem)
    decision = _research_pace_decision(report, previous[0] if previous else None)
    _need(record['research_decision'] == decision, 'FUTURE_RESEARCH_SELECTION_DECISION')
    return dict(scope='RETAINED_PACE_RESEARCH_REPLAY', state=decision['state'],
                final_pace_scale=decision['selected_final_pace_scale'],
                registration_sha256=registration['evidence_sha256'], review_evidence_sha256=record['evidence_sha256'],
                input_tree_sha256=scope, review_archive_commit=introduced, operational_model_changed=False)


def plan_retained_pace_replay(repo, pin, code_commit, *, at, private_pem=None):
    """Schedule yesterday's research replay only from the latest closed study."""
    _need(type(code_commit) is str and archive.COMMIT.fullmatch(code_commit), 'FUTURE_CODE_PIN')
    official._check_archive_commit(repo, pin)
    as_of = clock(at.isoformat())
    today = as_of.astimezone(JST).date()
    latest = next(_closed_future_windows(_future_paths(repo, pin), today), None)
    if latest is None:
        return None
    day = (today - timedelta(days=1)).isoformat()
    store = official.RecordStore(repo, day, index_commit=pin)
    _need(store.head == pin, 'FUTURE_RESEARCH_REPLAY_INDEX')
    # Match the chronological replay's bounded, sorted original cohort.
    count = _RETAINED_PACE_REPLAY_COUNT
    cohort = sorted(store.index['originals'])[:count]
    revisions = [revision for race_id in cohort for revision in store.index['results'].get(race_id, ())]
    if not revisions or any(clock(revision['observed_at']) >= as_of for revision in revisions):
        return None
    first = latest[0].isoformat()
    selection = read_research_pace_selection(repo, pin, first, day, code_commit, private_pem=private_pem)
    if selection['state'] not in ('RESEARCH_PACE_ADOPTED', 'RESEARCH_PACE_RETAINED', 'RESEARCH_PACE_ROLLED_BACK'):
        return None
    return dict(day=day, study_first_day=first, archive_commit=pin, count=count,
                review_evidence_sha256=checked_sha(selection['review_evidence_sha256']))


def append_future_review(repo, pin, code, registration, scope, report, *, private_pem=None, synthetic_local=False):
    """Retain the first safe aggregate for this exact official input tree."""
    from .pace_prospective import EVALUATION_SCHEMA

    _need(bool(private_pem) or synthetic_local, 'FUTURE_REVIEW_OWNER_KEY')
    _sealed(report, EVALUATION_SCHEMA)
    _need(type(pin) is str and archive.COMMIT.fullmatch(pin) and type(code) is str and archive.COMMIT.fullmatch(code)
          and report['registration_sha256'] == registration['evidence_sha256']
          and report.get('selection_policy') == registration.get('selection_policy')
          and all(report[key] == registration[key] for key in ('first_day', 'last_day', 'final_pace_scale'))
          and clock(report['observed_at']).astimezone(JST).date() > checked_day(registration['last_day'])
          and report['state'] in ('HELD_FUTURE_PAIRED_COVERAGE', _HIT1_UNCERTAIN_STATE, 'FUTURE_REJECTED',
                                  'FUTURE_VALIDATED_SHADOW_ONLY')
          and report['missing_days'] == []
          and report['operational_model_changed'] is False, 'FUTURE_REVIEW_BINDING')
    path = _future_review_path(registration, scope)
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    _need(read_future_registration(repo, pin, registration['last_day']) == registration
          and _future_review_tree(repo, pin, registration) == scope, 'FUTURE_REVIEW_INPUT')
    for _ in range(3):
        head = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
        lineage, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, head, okay=True)
        _need(lineage == 0, 'FUTURE_REVIEW_LINEAGE')
        if _future_review_tree(repo, head, registration) != scope:
            return dict(written=False, state='HELD_FUTURE_REVIEW_SCOPE_CHANGED', archive_commit=head)
        existing = archive.read_blob_bytes(repo, head, path, max_bytes=MAX_RETAINED)
        if existing is not None:
            saved, _, _ = _checked_future_review(repo, head, registration, path, existing, private_pem)
            return dict(written=False, archive_commit=head, retained_evidence_sha256=saved['evidence_sha256'],
                        research_decision=saved.get('research_decision'))
        prior = _prior_future_review(repo, head, registration, private_pem)
        previous = prior[0] if prior else None
        if previous:
            lineage, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                                      previous['official_index_commit'], pin, okay=True)
            _need(lineage == 0, 'FUTURE_RESEARCH_REVIEW_PIN_OUTDATED')
        decision = _research_pace_decision(report, previous)
        document = dict(schema=_FUTURE_REVIEW_SCHEMA, official_index_commit=pin, scoring_code_commit=code,
                        input_tree_sha256=scope, report=report, research_decision=decision)
        entries = {}
        if private_pem:
            document.update(schema=_FUTURE_REVIEW_PRIVATE_SCHEMA, report=public_future_review_report(report))
            report_ref = _future_review_metrics_ref(document)
            encrypted = score_privacy.seal_score_metrics(repo, registration['last_day'],
                                                         report_ref=report_ref,
                                                         scope=score_privacy.PACE_REVIEW_SCOPE,
                                                         observed_at=report['observed_at'], metrics=report)
            _need(score_privacy.open_score_metrics(encrypted, private_pem, registration['last_day'],
                                                   report_ref=report_ref,
                                                   scope=score_privacy.PACE_REVIEW_SCOPE) == report,
                  'FUTURE_REVIEW_METRICS_READBACK')
            document['metrics_cipher_sha256'] = sha256(encrypted).hexdigest()
            entries[_future_metrics_path(path)] = encrypted
        document = pace._seal(document)
        raw = (json.dumps(document, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()
        _need(len(raw) < MAX_RETAINED, 'FUTURE_REVIEW_BYTES')
        entries[path] = raw
        status, after = archive._push_archive_files(repo, head, entries, 'archive(keirin): GORICAL future pace review')
        if status == 0:
            head = official.fetch_partial_head(repo, with_ancestry=True, synthetic_local=synthetic_local)
            lineage, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', after, head, okay=True)
            _need(lineage == 0 and archive.read_blob_bytes(repo, head, path, max_bytes=MAX_RETAINED) == raw,
                  'FUTURE_REVIEW_READBACK')
            _checked_future_review(repo, head, registration, path, raw, private_pem)
            return dict(written=True, archive_commit=after, retained_evidence_sha256=document['evidence_sha256'],
                        research_decision=decision)
    raise archive.GitCipherArchiveError('GORICAL_PACE_FUTURE_REVIEW_CONCURRENT_WRITE_EXHAUSTED')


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
