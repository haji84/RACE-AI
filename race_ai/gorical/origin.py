"""Bind a GORICAL shadow ciphertext to independent GitHub server records."""

from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
import re

from race_ai.keirin_github_origin_evidence import COMMIT, SHA, OriginPolicy, _bundle, _time
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, clock, digest


WORKFLOW = '.github/workflows/keirin-gorical-shadow.yml'
SOURCE_READY_NOTICE = 'keirin-official-sp-source-ready'
EARLY_SOURCE_READY_NOTICE = 'keirin-gorical-early-source-ready'
OFFICIAL_SOURCE_WORKFLOW = '.github/workflows/keirin-nationwide-ab-auto.yml'
DISPATCH_ACTOR = 'github-actions[bot]'
DISPATCH_ACTOR_ID = 41898282
POLICY = OriginPolicy(
    producer_workflow_path=WORKFLOW, readback_workflow_path=WORKFLOW,
    producer_job_name='freeze', readback_job_name='independent-readback',
    producer_artifact_name='gorical-shadow-frozen-{run_id}',
    readback_artifact_name='gorical-shadow-readback-{run_id}',
    producer_report_member='gorical-freeze.json', readback_report_member='gorical-readback.json',
    allowed_events=('workflow_dispatch', 'schedule', 'workflow_run', 'repository_dispatch'),
    minimum_margin_seconds=15 * 60,
)
SCHEMA = 'GORICAL_SHADOW_GITHUB_JOB_REPORT_V1'
# The published ZIP digest binds the full list of original slots at this archive revision.
READBACK_RETRY_SOURCES = {
    (47398219061, 1): ('aa10083ec36cb29c295dd032803a1c65d15fd933', '417ba7a9cca4f415b4308baf16a1d88820d48367',
                       '4a1847a299b96a4176872fd70277e0b5933e303a5ad908600cd8b616f21a68a4', 145270787536),
    (47398509358, 1): ('aa10083ec36cb29c295dd032803a1c65d15fd933', '37b8d890480269189ec4dfb24659d5bd0a32befa',
                       '5c9ddd2decc129a1d22af9a4613977901675838938d0a4262850c5bf7de859b7', 145272319090),
}
_FAILED_READBACK_FIELDS = ('id', 'run_id', 'head_sha', 'run_attempt', 'name', 'status', 'conclusion',
                           'started_at', 'completed_at')


def _need(valid, error):
    if not valid:
        raise ValueError(error)


def require_source_ready_dispatch(env, *, allow_supplement=False, allow_early_source=False):
    """Check the GitHub-supplied identity of a P1 wake-up."""
    _need(env.get('GITHUB_ACTOR') == DISPATCH_ACTOR and env.get('GITHUB_ACTOR_ID') == str(DISPATCH_ACTOR_ID),
          'GORICAL_UNTRUSTED_DISPATCH')
    with Path(env['GITHUB_EVENT_PATH']).open('rb') as event:
        raw = event.read(262_145)
    _need(len(raw) <= 262_144, 'GORICAL_UNTRUSTED_DISPATCH')
    notice = json.loads(raw)
    sender = notice.get('sender') if isinstance(notice, dict) else None
    _need(isinstance(sender, dict) and
          sender.get('login') == DISPATCH_ACTOR and sender.get('id') == DISPATCH_ACTOR_ID and
          sender.get('type') == 'Bot', 'GORICAL_UNTRUSTED_DISPATCH')
    action = notice.get('action')
    if action == SOURCE_READY_NOTICE:
        return notice
    if allow_early_source and action == EARLY_SOURCE_READY_NOTICE:
        _need(_official_source_payload(notice)['run_attempt'] == 1, 'GORICAL_UNTRUSTED_DISPATCH')
    elif allow_supplement:
        from .supplement import NOTICE, checked_notice

        _need(action == NOTICE and _source_repository(notice.get('repository')), 'GORICAL_UNTRUSTED_DISPATCH')
        checked_notice(notice.get('client_payload'))
    else:
        raise ValueError('GORICAL_UNTRUSTED_DISPATCH')
    return notice


def _source_repository(value):
    return (type(value) is dict and value.get('id') == POLICY.repository_id
            and value.get('full_name') == POLICY.repository_full_name)


def _official_source_payload(notice):
    payload = notice.get('client_payload')
    _need(_source_repository(notice.get('repository')) and type(payload) is dict
          and payload.keys() == {'run_id', 'run_attempt', 'head_sha', 'day'}, 'GORICAL_OFFICIAL_SOURCE_EVENT')
    run_id, attempt, head, day = (payload[key] for key in ('run_id', 'run_attempt', 'head_sha', 'day'))
    _need(type(run_id) is int and 0 < run_id < 10**18 and type(attempt) is int and 0 < attempt < 10**9
          and type(head) is str and COMMIT.fullmatch(head)
          and type(day) is str and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', day),
          'GORICAL_OFFICIAL_SOURCE_IDENTITY')
    return payload


def checked_official_source_notice(env, *, now):
    payload = _official_source_payload(require_source_ready_dispatch(env))
    _need(payload['day'] == now.astimezone(RACE_TIMEZONE).date().isoformat(), 'GORICAL_OFFICIAL_SOURCE_IDENTITY')
    return payload


def verify_official_source_ready(client, env, *, now):
    payload = checked_official_source_notice(env, now=now)
    run_id, attempt, head = (payload[key] for key in ('run_id', 'run_attempt', 'head_sha'))
    source = client.json(f'/actions/runs/{run_id}/attempts/{attempt}')
    _need(source.get('id') == run_id and source.get('run_attempt') == attempt and source.get('head_sha') == head
          and source.get('path') == OFFICIAL_SOURCE_WORKFLOW and source.get('head_branch') == 'main'
          and source.get('status') in ('in_progress', 'completed')
          and source.get('event') in ('schedule', 'workflow_dispatch')
          and all(_source_repository(source.get(field)) for field in ('repository', 'head_repository')),
          'GORICAL_OFFICIAL_SOURCE_RUN')
    inventory = client.json(f'/actions/runs/{run_id}/jobs?per_page=100&filter=all')
    rows = inventory.get('jobs')
    _need(type(rows) is list and type(inventory.get('total_count')) is int
          and inventory['total_count'] == len(rows) <= 100 and all(type(row) is dict for row in rows),
          'GORICAL_OFFICIAL_SOURCE_JOB_LIST')
    jobs = []
    for name in ('official-sp-capture', 'official-sp-independent-readback'):
        matches = [row for row in rows if row.get('name') == name
                   and type(row.get('run_attempt')) is int and row['run_attempt'] == attempt]
        _need(len(matches) == 1, 'GORICAL_OFFICIAL_SOURCE_JOB')
        job, = matches
        _need(type(job.get('id')) is int and job['id'] > 0 and job.get('run_id') == run_id
              and job.get('head_sha') == head and job.get('status') == 'completed'
              and job.get('conclusion') == 'success', 'GORICAL_OFFICIAL_SOURCE_JOB')
        jobs.append(job)
    capture, readback = jobs
    seen = clock(readback['completed_at'])
    _need(capture['id'] != readback['id']
          and clock(capture['started_at']) <= clock(capture['completed_at']) <= clock(readback['started_at'])
          <= seen <= now and seen.astimezone(RACE_TIMEZONE).date().isoformat() == payload['day'],
          'GORICAL_OFFICIAL_SOURCE_CLOCK')
    return dict(run_id=run_id, run_attempt=attempt, head_sha=head, day=payload['day'], readback_job_id=readback['id'])


def checked_row(row):
    _need(isinstance(row, dict) and set(row) == {'slot_sha256', 'cipher_sha256', 'cutoff_at', 'archive_commit'},
          'GORICAL_ORIGIN_REPORT_ROW_FIELDS')
    slot, cipher, commit = (row[k] for k in ('slot_sha256', 'cipher_sha256', 'archive_commit'))
    _need(isinstance(slot, str) and SHA.fullmatch(slot) and isinstance(cipher, str) and SHA.fullmatch(cipher)
          and isinstance(commit, str) and COMMIT.fullmatch(commit), 'GORICAL_ORIGIN_REPORT_ROW_VALUE')
    return dict(row, cutoff_at=_time(row['cutoff_at']).isoformat())


def retry_source_identity(run):
    run_id, attempt, code = run['id'], run['run_attempt'], run['head_sha']
    _need(type(run_id) is int and 0 < run_id < 10**17 and type(attempt) is int and 0 < attempt < 10**9
          and type(code) is str and COMMIT.fullmatch(code), 'GORICAL_READBACK_RETRY_IDENTITY')
    return dict(run_id=str(run_id), attempt=attempt, code_sha=code)


def require_registered_readback_retry(producer, first, *, before):
    original = producer['run']
    identity = retry_source_identity(original)
    failed = producer['failed_readback']
    expected = (identity['code_sha'], first['report']['archive_revision'], first['archive_sha256'], failed['id'])
    _need(READBACK_RETRY_SOURCES.get((original['id'], identity['attempt'])) == expected
          and original.get('status') == 'completed' and original.get('conclusion') == 'failure'
          and producer['job'].get('run_attempt') == failed['run_attempt'] == identity['attempt']
          and failed['id'] != first['job_id'] and failed['name'] == POLICY.readback_job_name
          and failed['run_id'] == original['id'] and failed['head_sha'] == identity['code_sha']
          and failed['status'] == 'completed' and failed['conclusion'] == 'failure'
          and first['completed_at'] <= _time(failed['started_at']) <= _time(failed['completed_at']) <= before,
          'GORICAL_READBACK_RETRY_SOURCE_NOT_REGISTERED')
    return identity


def evidence_report(role, rows, archive_revision, *, pace_trials=None, ordered_mc_calibration_trials=None,
                    final_lap_slots=None, early_half_lap_slots=None, first_home_trials=None, retry_source=None):
    """Limit the uploaded job report to provenance and the official cutoff."""
    _need(role in ('producer', 'readback') and isinstance(rows, list) and 1 <= len(rows) <= 32
          and isinstance(archive_revision, str) and COMMIT.fullmatch(archive_revision), 'GORICAL_ORIGIN_REPORT_REQUIRED')
    by_slot = {}
    for item in rows:
        row = checked_row(item)
        _need(row['slot_sha256'] not in by_slot, 'GORICAL_ORIGIN_DUPLICATE_SLOT')
        by_slot[row['slot_sha256']] = row
    report = dict(schema=SCHEMA, role=role, archive_revision=archive_revision,
                  rows=[by_slot[key] for key in sorted(by_slot)])
    if retry_source is not None:
        _need(role == 'readback' and type(retry_source) is dict
              and retry_source.keys() == {'run_id', 'attempt', 'code_sha'}
              and type(retry_source['run_id']) is str and re.fullmatch(r'[1-9][0-9]{0,16}', retry_source['run_id'])
              and type(retry_source['attempt']) is int and 0 < retry_source['attempt'] < 10**9
              and type(retry_source['code_sha']) is str and COMMIT.fullmatch(retry_source['code_sha']),
              'GORICAL_READBACK_RETRY_IDENTITY')
        report['retry_source'] = retry_source
    for key, trials, error in (
        ('pace_trials', pace_trials, 'GORICAL_ORIGIN_PACE_REPORT_INVALID'),
        ('ordered_mc_calibration_trials', ordered_mc_calibration_trials, 'GORICAL_ORIGIN_ORDERED_MC_REPORT_INVALID'),
        ('first_home_trials', first_home_trials, 'GORICAL_ORIGIN_FIRST_HOME_REPORT_INVALID'),
    ):
        if trials is not None:
            _need(role == 'readback' and type(trials) is dict and trials
                  and trials.keys() <= by_slot.keys()
                  and all(type(marker) is str and SHA.fullmatch(marker) for marker in trials.values()), error)
            report[key] = dict(sorted(trials.items()))
    for field, slots, admitted, error in (
        ('final_lap_slots', final_lap_slots, by_slot, 'GORICAL_ORIGIN_FINAL_LAP_REPORT_INVALID'),
        ('early_half_lap_slots', early_half_lap_slots, final_lap_slots or (), 'GORICAL_ORIGIN_EARLY_HALF_LAP_REPORT_INVALID'),
    ):
        if slots is not None:
            _need(role == 'readback' and type(slots) is list and 1 <= len(slots) <= len(admitted)
                  and all(type(slot) is str and slot in admitted for slot in slots)
                  and len(set(slots)) == len(slots), error)
            report[field] = sorted(slots)
    return report


def _verified_rows(bundle, role):
    report = bundle['report']
    _need(isinstance(report, dict) and report == evidence_report(
        role, report.get('rows'), report.get('archive_revision'), pace_trials=report.get('pace_trials'),
        ordered_mc_calibration_trials=report.get('ordered_mc_calibration_trials'),
        final_lap_slots=report.get('final_lap_slots'), early_half_lap_slots=report.get('early_half_lap_slots'),
        first_home_trials=report.get('first_home_trials'), retry_source=report.get('retry_source')),
          'GORICAL_ORIGIN_REPORT_ROLE_OR_SCHEMA')
    return {row['slot_sha256']: row for row in report['rows']}


def _shadow_bundle(packet, role):
    bundle = _bundle(packet, role=role, policy=POLICY)
    if packet['run']['event'] == 'repository_dispatch':
        actor = packet['run'].get('actor')
        _need(isinstance(actor, dict) and actor.get('id') == DISPATCH_ACTOR_ID and
              actor.get('login') == DISPATCH_ACTOR and actor.get('type') == 'Bot',
              'GORICAL_ORIGIN_DISPATCH_ACTOR')
    return bundle


def verify_shadow_origin(expected, *, raw_cipher, expected_run_id, expected_code_sha, archive_revision,
                         producer, readback, allow_readback_retry=False):
    """Verify independent clocks for the original producer or its explicit pre-cutoff readback retry."""
    expected = checked_row(expected)
    _need(isinstance(raw_cipher, bytes) and raw_cipher and sha256(raw_cipher).hexdigest() == expected['cipher_sha256'] and
          isinstance(expected_run_id, str) and re.fullmatch('[1-9][0-9]{0,16}', expected_run_id) and
          isinstance(expected_code_sha, str) and COMMIT.fullmatch(expected_code_sha),
          'GORICAL_ARCHIVED_CIPHER_OR_RUN_INVALID')
    first = _shadow_bundle(producer, 'producer')
    second = _shadow_bundle(readback, 'readback')
    _need(str(first['run_id']) == expected_run_id and first['commit'] == expected_code_sha and
          first['job_id'] != second['job_id'] and first['artifact_id'] != second['artifact_id'] and
          (not first['runner_id'] or not second['runner_id'] or first['runner_id'] != second['runner_id']) and
          first['completed_at'] <= second['started_at'], 'GORICAL_INDEPENDENT_GITHUB_JOBS_REQUIRED')
    retry_source = second['report'].get('retry_source')
    if allow_readback_retry:
        retry = readback['run']
        source_identity = require_registered_readback_retry(producer, first, before=_time(retry['created_at']))
        _need(first['run_id'] != second['run_id'] and
              all(type(item['runner_id']) is int and item['runner_id'] > 0 for item in (first, second)) and
              retry.get('event') == 'workflow_dispatch' and type(retry.get('run_attempt')) is int
              and retry['run_attempt'] == readback['job'].get('run_attempt') == 1
              and retry_source == source_identity, 'GORICAL_READBACK_RETRY_BINDING')
    else:
        _need(first['run_id'] == second['run_id'] and second['commit'] == expected_code_sha
              and producer['run']['event'] == readback['run']['event'] and retry_source is None,
              'GORICAL_INDEPENDENT_GITHUB_JOBS_REQUIRED')
    verified_at = second['completed_at']
    margin = _time(expected['cutoff_at']) - verified_at
    minimum_margin = timedelta(seconds=POLICY.minimum_margin_seconds)
    _need(margin >= minimum_margin, 'GORICAL_SERVER_PRE_CUTOFF_MARGIN_NOT_PROVEN')
    _need(first['report'].get('archive_revision') == second['report'].get('archive_revision') == archive_revision,
          'GORICAL_READBACK_ARCHIVE_REVISION_MISMATCH')
    original_rows, readback_rows = _verified_rows(first, 'producer'), _verified_rows(second, 'readback')
    _need(original_rows.get(expected['slot_sha256']) == readback_rows.get(expected['slot_sha256']) == expected,
          'GORICAL_READBACK_DOES_NOT_MATCH')
    receipt = dict(expected, schema='GORICAL_PRE_CUTOFF_ORIGIN_V1', run_id=expected_run_id,
                   code_sha=expected_code_sha, archive_revision=archive_revision, latest_server_evidence_at=verified_at.isoformat(),
                   job_ids=[first['job_id'], second['job_id']],
                   artifact_ids=[first['artifact_id'], second['artifact_id']],
                   artifact_zip_digests=[first['archive_sha256'], second['archive_sha256']])
    if allow_readback_retry:
        receipt['readback_retry'] = retry_source_identity(readback['run'])
    pace_trial_sha = second['report'].get('pace_trials', {}).get(expected['slot_sha256'])
    if pace_trial_sha is not None:
        receipt['pace_trial_sha256'] = pace_trial_sha
    ordered_trial_sha = second['report'].get('ordered_mc_calibration_trials', {}).get(expected['slot_sha256'])
    if ordered_trial_sha is not None:
        receipt['ordered_mc_calibration_sha256'] = ordered_trial_sha
    if expected['slot_sha256'] in second['report'].get('final_lap_slots', ()):
        receipt['baseline_final_lap_verified'] = True
    runners = first['runner_id'], second['runner_id']
    if margin > minimum_margin and all(type(runner) is int and runner > 0 for runner in runners) and runners[0] != runners[1]:
        if expected['slot_sha256'] in second['report'].get('early_half_lap_slots', ()):
            receipt['baseline_early_half_lap_verified'] = True
        first_home = second['report'].get('first_home_trials', {}).get(expected['slot_sha256'])
        if first_home is not None:
            receipt['first_home_trial_sha256'] = first_home
    return dict(receipt, evidence_sha256=digest(receipt))


def retain_server_evidence(packets):
    """Keep only public server lineage and the two digest-bound safe-report ZIPs."""
    from base64 import b64encode

    saved = {}
    fields = {
        'run': ('id', 'url', 'head_sha', 'head_branch', 'event', 'path', 'run_attempt', 'created_at'),
        'job': ('id', 'run_id', 'url', 'run_url', 'head_sha', 'head_branch', 'name', 'status',
                'conclusion', 'run_attempt', 'runner_id', 'started_at', 'completed_at'),
        'artifact': ('id', 'url', 'archive_download_url', 'name', 'created_at', 'digest'),
    }
    for role in ('producer', 'readback'):
        packet = packets[role]
        bundle = _shadow_bundle(packet, role)
        _verified_rows(bundle, role)
        _need(len(packet['archive_bytes']) <= 24_576, 'GORICAL_SERVER_PROOF_ARCHIVE_LIMIT')
        copied = {key: {name: packet[key][name] for name in names if name in packet[key]}
                  for key, names in fields.items()}
        if role == 'producer' and packet['run']['id'] != packets['readback']['run']['id']:
            copied['run'].update(status=packet['run']['status'], conclusion=packet['run']['conclusion'])
            copied['failed_readback'] = {key: packet['failed_readback'][key] for key in _FAILED_READBACK_FIELDS}
        if packet['run']['event'] == 'repository_dispatch':
            copied['run']['actor'] = {key: packet['run']['actor'][key] for key in ('id', 'login', 'type')}
        for name in ('repository', 'head_repository'):
            copied['run'][name] = {key: packet['run'][name][key] for key in ('id', 'full_name')}
        copied['artifact']['workflow_run'] = {
            key: packet['artifact']['workflow_run'][key]
            for key in ('id', 'repository_id', 'head_repository_id', 'head_branch', 'head_sha')
        }
        copied['archive_base64'] = b64encode(packet['archive_bytes']).decode('ascii')
        saved[role] = copied
    return dict(schema='GORICAL_STORED_GITHUB_SERVER_EVIDENCE_V1', packets=saved)


def restore_server_evidence(document):
    """Restore the bounded exact report bytes for a later independent review."""
    from base64 import b64decode

    _need(document.get('schema') == 'GORICAL_STORED_GITHUB_SERVER_EVIDENCE_V1',
          'GORICAL_STORED_SERVER_EVIDENCE_SCHEMA')
    packets = {}
    for role in ('producer', 'readback'):
        retained = dict(document['packets'][role])
        wire = retained.pop('archive_base64')
        _need(isinstance(wire, str) and len(wire) <= 32_768, 'GORICAL_SERVER_PROOF_ARCHIVE_LIMIT')
        retained['archive_bytes'] = b64decode(wire, validate=True)
        _verified_rows(_shadow_bundle(retained, role), role)
        packets[role] = retained
    return packets
