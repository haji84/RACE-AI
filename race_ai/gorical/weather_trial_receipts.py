"""Recognize an already retained weather score without opening private results."""

from datetime import timedelta
from hashlib import sha256
from io import BytesIO
import re
import stat
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib

from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import API, GitHubEvidenceError, _server_time, need
from race_ai.keirin_github_origin_evidence import COMMIT, MAX_ARCHIVE_BYTES, MAX_REPORT_BYTES, SHA, _json_report
from race_ai.keirin_nationwide_cipher_history import _cmd
from research.chatgpt_dt_r1.policy import checked_day, clock, digest

from .weather_trial import SCORE, SCOPE, STUDY
from .weather_trial_scoring import SCHEMA as SCORE_SCHEMA

_PREFIX = 'gorical-weather-auto-scores-'
_WORKFLOW = '.github/workflows/keirin-gorical-score.yml'
_REPORT = 'evidence.json'
_SCHEMA = 'GORICAL_WEATHER_AUTOMATIC_SCORE_V1'
_ORIGIN_HASHES = {'trial_sha256', 'weather_attestation_sha256', 'producer_archive_sha256', 'readback_archive_sha256'}
_ORIGIN_FIELDS = _ORIGIN_HASHES | {
    'race_id', 'study_sha256', 'code_sha', 'run_id', 'producer_artifact_created_at',
    'readback_completed_at', 'readback_seconds_before_t15',
}
_SCORE_FIELDS = {'schema', 'scope', 'state', 'archive_commit', 'result_revision_sha256',
                 'coverage', 'holds', 'encrypted_score_sha256'}
_COVERAGE = {'result_candidates', 'scored_races', 'later_paired_origins_skipped', 'source_binding_held', 'origin_held',
             'inventory_held', 'origin_availability_held', 'official_pair_held'}
_SCORE_COVERAGE = {'paired_races', 'paired_final_back_races', 'paired_timed_races', 'paired_timed_rider_starts'}
_SCORE_HOLDS = {'missing_forecast_half_lap', 'forecast_half_lap_held', 'official_timing_reader_held',
                'official_timing_result_held', 'official_timing_binding_held', 'official_timing_measurements_held',
                'missing_official_rider_times', 'insufficient_half_lap_aggregation', 'missing_official_final_back'}
_OFFICIAL_STEP = 'Score exact GORICAL originals against the retained official result revision'
_COMPUTE_STEP = 'Score the earliest independent weather pair per official result'
_UPLOAD_STEP = 'Run actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9'
_REPO_ID = 1416489937


def _require(ok):
    if not ok:
        raise ValueError('GORICAL_WEATHER_SCORE_RECEIPT_INVALID')


def _match(regex, value):
    return type(value) is str and regex.fullmatch(value) is not None


def _id(value):
    return type(value) is int and 0 < value < 10**18


def _pairs(expected, code_sha):
    _require(_match(COMMIT, code_sha) and type(expected) is list and 1 <= len(expected) <= 24)
    races = []
    for row in expected:
        _require(type(row) is dict and row.keys() == {'race_id', 'trial_sha256', 'result_revision_sha256'}
                 and all(_match(SHA, row[key]) for key in ('trial_sha256', 'result_revision_sha256')))
        race = row['race_id']
        _require(type(race) is str and re.fullmatch(r'20[0-9]{10}', race)
                 and race[8:10] == STUDY['venue_code'] and 1 <= int(race[10:]) <= 12)
        day = _day(race)
        checked_day(day)
        _require(STUDY['first_day_jst'] <= day <= STUDY['last_day_jst'])
        races.append(race)
    _require(races == sorted(set(races)))
    return digest(expected)


def _day(race):
    return f'{race[:4]}-{race[4:6]}-{race[6:8]}'


def _inventory(client, path, field):
    wire = client.json(path)
    rows, count = wire.get(field), wire.get('total_count')
    need(type(rows) is list and type(count) is int and 0 <= count == len(rows) <= 100
         and all(type(row) is dict for row in rows), 'GITHUB_EVIDENCE_PAGINATION_INCOMPLETE')
    need(all(_id(row.get('id')) for row in rows) and len({row['id'] for row in rows}) == count,
         'GORICAL_WEATHER_SCORE_AMBIGUOUS_INVENTORY')
    return rows


def _matches_run(run, run_id, head):
    return (type(run.get('id')) is int and run['id'] == run_id and _id(run.get('run_attempt'))
            and run.get('url') == f'{API}/actions/runs/{run_id}' and run.get('path') == _WORKFLOW
            and run.get('event') in ('repository_dispatch', 'workflow_run')
            and run.get('head_branch') == 'main' and run.get('head_sha') == head
            and all(type(run.get(key)) is dict and run[key].get('id') == _REPO_ID
                    and run[key].get('full_name') == 'haji84/RACE-AI' for key in ('repository', 'head_repository')))


def _completed(row):
    return row.get('status') == 'completed' and row.get('conclusion') == 'success'


def _window(row):
    start, end = (_server_time(row.get(field)) for field in ('started_at', 'completed_at'))
    _require(start <= end)
    return start, end


def _named(rows, name):
    matching = [row for row in rows if row.get('name') == name]
    _require(len(matching) == 1 and _completed(matching[0]))
    return matching[0]


def _step(job, name):
    steps = job.get('steps')
    _require(type(steps) is list and len(steps) <= 100 and all(type(step) is dict for step in steps))
    start, end = _window(_named(steps, name))
    job_start, job_end = _window(job)
    _require(job_start <= start <= end <= job_end)
    return start, end


def _attempt_for_upload(jobs, run, created):
    candidates = [
        job['run_attempt'] for job in jobs
        if job.get('name') == 'weather-result-score' and _completed(job)
        and _id(job.get('run_attempt')) and job['run_attempt'] <= run['run_attempt']
        and _matches_job(job, run, job['run_attempt'])
        and _window(job)[0] <= created <= _window(job)[1]
    ]
    _require(candidates)
    # Retry metadata can alias a successful job and its old clocks. The
    # earliest matching attempt must independently own the uploaded bytes.
    return min(candidates)


def _matches_job(job, run, attempt):
    return (type(job.get('run_id')) is int and job['run_id'] == run['id']
            and type(job.get('run_attempt')) is int and job['run_attempt'] == attempt
            and job.get('head_sha') == run['head_sha'] and job.get('run_url') == run['url'])


def _pending_jobs(jobs, run, attempt):
    for name in ('official-score', 'weather-result-score'):
        named = [job for job in jobs if job.get('name') == name and job.get('run_attempt') == attempt]
        if not named and run.get('status') == 'in_progress':
            return True
        if (len(named) == 1 and _matches_job(named[0], run, attempt)
                and named[0].get('status') in ('queued', 'pending', 'in_progress')):
            return True
    return False


def _attempt_windows(jobs, run, attempt, created):
    official = _named(jobs, 'official-score')
    weather = _named(jobs, 'weather-result-score')
    _require(all(_matches_job(job, run, attempt) for job in (official, weather)))
    _step(official, _OFFICIAL_STEP)
    _require(_window(official)[1] <= _window(weather)[0])
    compute = _step(weather, _COMPUTE_STEP)
    uploaded = _step(weather, _UPLOAD_STEP)
    _require(compute[1] <= uploaded[0] <= created <= uploaded[1])
    return compute


def _checked_members(raw):
    with ZipFile(BytesIO(raw)) as packet:
        entries = packet.infolist()
        names = {entry.filename for entry in entries}
        _require(2 <= len(entries) <= 25 and len(names) == len(entries) and _REPORT in names
                 and all(re.fullmatch(r'20[0-9]{10}/' + re.escape(SCORE), name) for name in names - {_REPORT})
                 and sum(entry.file_size for entry in entries) <= MAX_ARCHIVE_BYTES)
        data = {}
        for entry in entries:
            _require(not entry.is_dir() and not stat.S_ISLNK(entry.external_attr >> 16)
                     and not (entry.flag_bits & 1) and entry.compress_type in (ZIP_STORED, ZIP_DEFLATED)
                     and 0 < entry.file_size <= MAX_REPORT_BYTES)
            with packet.open(entry) as stream:
                content = stream.read(MAX_REPORT_BYTES + 1)
            _require(len(content) == entry.file_size)
            data[entry.filename] = content
        return data


def _coverage(counts, allowed, *, limit):
    return (type(counts) is dict and counts.keys() <= allowed and
            all(type(value) is int and 0 <= value <= limit for value in counts.values()))


def _checked_case(row, expected, archive_commit, raw, compute, uploaded):
    _require(type(row) is dict and row.keys() == {'origin', 'evaluation'})
    origin, score = row['origin'], row['evaluation']
    _require(type(origin) is dict and origin.keys() == _ORIGIN_FIELDS
             and origin['race_id'] == expected['race_id'] and origin['trial_sha256'] == expected['trial_sha256']
             and origin['study_sha256'] == digest(STUDY) and _match(COMMIT, origin['code_sha'])
             and type(origin['run_id']) is str and re.fullmatch(r'[1-9][0-9]{0,17}', origin['run_id'])
             and all(_match(SHA, origin[key]) for key in _ORIGIN_HASHES)
             and type(origin['readback_seconds_before_t15']) is int and origin['readback_seconds_before_t15'] >= 0
             and clock(origin['producer_artifact_created_at']) <= clock(origin['readback_completed_at']) <= compute[0])
    _require(type(score) is dict and score.keys() == _SCORE_FIELDS and score['schema'] == SCORE_SCHEMA
             and score['scope'] == SCOPE and score['state'] == 'SCORED'
             and score['archive_commit'] == archive_commit
             and score['result_revision_sha256'] == expected['result_revision_sha256']
             and score['encrypted_score_sha256'] == sha256(raw).hexdigest()
             and _coverage(score['holds'], _SCORE_HOLDS, limit=1))
    counts = score['coverage']
    _require(_coverage(counts, _SCORE_COVERAGE, limit=9) and counts.keys() == _SCORE_COVERAGE
             and counts['paired_races'] == 1 and counts['paired_final_back_races'] <= 1
             and counts['paired_timed_races'] == int(counts['paired_timed_rider_starts'] != 0))
    envelope = codec._checked_cipher(raw)
    day = _day(expected['race_id'])
    # GitHub step clocks are rounded to seconds; ciphertext observation uses
    # an aware application clock at full precision.
    observed = clock(envelope['observed_at'])
    _require(envelope['day_jst'] == day and compute[0] <= observed < compute[1] + timedelta(seconds=1)
             and observed <= uploaded
             and envelope['report_sha256'] == sha256(codec._report_bytes(dict(day_jst=day, scope=SCOPE), day)).hexdigest())


def _checked_score_zip(raw, *, run_id, head, scope, compute, created, expected=None):
    try:
        members = _checked_members(raw)
        report = _json_report(members[_REPORT])
        _require(type(report) is dict and report.keys() == {
            'schema', 'scope_sha256', 'archive_commit', 'code_sha', 'run_id', 'coverage', 'state', 'races',
        } and report['schema'] == _SCHEMA and report['scope_sha256'] == scope and report['state'] == 'SCORED'
            and report['code_sha'] == head and report['run_id'] == str(run_id) and _match(COMMIT, report['archive_commit'])
            and _coverage(report['coverage'], _COVERAGE, limit=1000)
            and type(report['races']) is list and 1 <= len(report['races']) <= 24
            and report['coverage'].get('scored_races') == len(report['races'])
            and len(report['races']) <= report['coverage'].get('result_candidates', 0) <= 24)
        pairs = [
            dict(race_id=row['origin']['race_id'], trial_sha256=row['origin']['trial_sha256'],
                 result_revision_sha256=row['evaluation']['result_revision_sha256'])
            for row in report['races']
        ]
        names = {_REPORT, *(f"{row['race_id']}/{SCORE}" for row in pairs)}
        _require(_pairs(pairs, head) == scope and members.keys() == names
                 and (expected is None or pairs == expected))
        for row, pair in zip(report['races'], pairs, strict=True):
            _checked_case(row, pair, report['archive_commit'], members[f"{pair['race_id']}/{SCORE}"], compute, created)
    except (BadZipFile, EOFError, KeyError, OSError, RuntimeError, TypeError, ValueError, zlib.error):
        raise ValueError('GORICAL_WEATHER_SCORE_RECEIPT_INVALID') from None
    return report, pairs, members


def _verified_packet(repo, client, artifact, code_sha, scope, *, expected=None):
    lineage = artifact.get('workflow_run')
    if type(lineage) is not dict:
        return None
    run_id, head, artifact_id = lineage.get('id'), lineage.get('head_sha'), artifact.get('id')
    name = _PREFIX + scope
    endpoint = f'/actions/artifacts/{artifact_id}'
    if not (_id(artifact_id) and _id(run_id) and _match(COMMIT, head)
            and artifact.get('name') in (name, f'{name}-{run_id}') and artifact.get('expired') is False
            and artifact.get('url') == API + endpoint
            and artifact.get('archive_download_url') == API + endpoint + '/zip'
            and lineage.get('head_branch') == 'main'
            and lineage.get('repository_id') == lineage.get('head_repository_id') == _REPO_ID
            and type(artifact.get('size_in_bytes')) is int and 0 < artifact['size_in_bytes'] <= MAX_ARCHIVE_BYTES
            and type(artifact.get('digest')) is str and re.fullmatch('sha256:[a-f0-9]{64}', artifact['digest'])):
        return None
    try:
        created = _server_time(artifact.get('created_at'))
        _require(created < _server_time(artifact.get('expires_at')))
    except ValueError:
        return None
    path = f'/actions/runs/{run_id}'
    run = client.json(path)
    if not _matches_run(run, run_id, head):
        return None
    status, _ = _cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', head, code_sha, okay=True)
    if status == 1:
        return None
    need(status == 0, 'GORICAL_WEATHER_SCORE_CODE_ANCESTRY_UNAVAILABLE')

    if run['run_attempt'] == 1:
        attempt = 1
    else:
        all_jobs = _inventory(client, path + '/jobs?per_page=100&filter=all', 'jobs')
        try:
            attempt = _attempt_for_upload(all_jobs, run, created)
        except ValueError:
            need(not _pending_jobs(all_jobs, run, run['run_attempt']), 'GORICAL_WEATHER_SCORE_JOB_METADATA_PENDING')
            return None
        run = client.json(f'{path}/attempts/{attempt}')
    if not (_matches_run(run, run_id, head) and run['run_attempt'] == attempt
            and run.get('status') in ('in_progress', 'completed')):
        return None
    jobs = _inventory(client, f'{path}/attempts/{attempt}/jobs?per_page=100', 'jobs')
    try:
        compute = _attempt_windows(jobs, run, attempt, created)
    except ValueError:
        need(not _pending_jobs(jobs, run, attempt), 'GORICAL_WEATHER_SCORE_JOB_METADATA_PENDING')
        return None

    raw = client._read(endpoint + '/zip', archive=True)
    zip_sha = sha256(raw).hexdigest()
    if len(raw) != artifact['size_in_bytes'] or artifact['digest'] != 'sha256:' + zip_sha:
        return None
    try:
        report, pairs, _ = _checked_score_zip(raw, run_id=run_id, head=head, scope=scope,
                                               compute=compute, created=created, expected=expected)
    except ValueError:
        return None
    receipt = dict(run_id=str(run_id), artifact_id=artifact_id, artifact_zip_sha256=zip_sha, scope_sha256=scope)
    return dict(receipt=receipt, zip=raw, pairs=pairs, head=head, run_attempt=attempt,
                result_archive_commit=report['archive_commit'], compute=tuple(t.isoformat() for t in compute),
                artifact_created_at=created.isoformat())


def _receipt(repo, client, artifact, expected, code_sha, scope):
    packet = _verified_packet(repo, client, artifact, code_sha, scope, expected=expected)
    return packet['receipt'] if packet is not None else None


def score_artifacts(client, run_id, source_head):
    _require(type(run_id) is str and re.fullmatch(r'[1-9][0-9]{0,16}', run_id)
             and _match(COMMIT, source_head))
    rows = _inventory(client, f'/actions/runs/{run_id}/artifacts?per_page=100', 'artifacts')
    pattern = _PREFIX + r'([a-f0-9]{64})(?:-' + run_id + r')?'
    for row in rows:
        name, lineage = row.get('name'), row.get('workflow_run')
        match = re.fullmatch(pattern, name) if type(name) is str else None
        if (match is not None and row.get('expired') is False and type(lineage) is dict
                and lineage.get('id') == int(run_id) and lineage.get('head_sha') == source_head):
            yield row, match[1]


def completed_score_packet(repo, client, run_id, attempt, source_head, code_sha):
    """Read an unambiguous native upload from an exact attempt, or its original owner."""
    _require((attempt is None or _id(attempt)) and _match(COMMIT, code_sha))
    candidates = []
    for row, scope in score_artifacts(client, run_id, source_head):
        packet = _verified_packet(repo, client, row, code_sha, scope)
        if packet is not None and (attempt is None or packet['run_attempt'] == attempt):
            candidates.append(packet)
    _require(len(candidates) == 1)
    return candidates[0]


def find_retained_score(repo, client, expected_pairs, code_sha):
    """Reuse only a prior authenticated artifact of this exact selected scope."""
    scope = _pairs(expected_pairs, code_sha)
    name = _PREFIX + scope
    rows = _inventory(client, '/actions/artifacts?per_page=100&name=' + name, 'artifacts')
    for item in sorted(rows, key=lambda row: row['id']):
        if item.get('name') != name:
            continue
        receipt = _receipt(repo, client, item, expected_pairs, code_sha, scope)
        if receipt is not None:
            return receipt
    return None
