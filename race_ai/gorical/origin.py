"""Bind a GORICAL shadow ciphertext to independent GitHub server records."""

from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
import re

from race_ai.keirin_github_origin_evidence import COMMIT, SHA, OriginPolicy, _bundle, _time
from research.chatgpt_dt_r1.policy import digest


WORKFLOW = '.github/workflows/keirin-gorical-shadow.yml'
SOURCE_READY_NOTICE = 'keirin-official-sp-source-ready'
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


def _need(valid, error):
    if not valid:
        raise ValueError(error)


def require_source_ready_dispatch(env, *, allow_supplement=False):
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
    if allow_supplement and action != SOURCE_READY_NOTICE:
        from .supplement import NOTICE, checked_notice

        repository = notice.get('repository')
        _need(action == NOTICE and type(repository) is dict
              and repository.get('id') == POLICY.repository_id
              and repository.get('full_name') == POLICY.repository_full_name, 'GORICAL_UNTRUSTED_DISPATCH')
        checked_notice(notice.get('client_payload'))
    else:
        _need(action == SOURCE_READY_NOTICE, 'GORICAL_UNTRUSTED_DISPATCH')
    return notice


def checked_row(row):
    _need(isinstance(row, dict) and set(row) == {'slot_sha256', 'cipher_sha256', 'cutoff_at', 'archive_commit'},
          'GORICAL_ORIGIN_REPORT_ROW_FIELDS')
    slot, cipher, commit = (row[k] for k in ('slot_sha256', 'cipher_sha256', 'archive_commit'))
    _need(isinstance(slot, str) and SHA.fullmatch(slot) and isinstance(cipher, str) and SHA.fullmatch(cipher)
          and isinstance(commit, str) and COMMIT.fullmatch(commit), 'GORICAL_ORIGIN_REPORT_ROW_VALUE')
    return dict(row, cutoff_at=_time(row['cutoff_at']).isoformat())


def evidence_report(role, rows, archive_revision, *, pace_trials=None, ordered_mc_calibration_trials=None,
                    final_lap_slots=None, early_half_lap_slots=None):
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
    for key, trials, error in (
        ('pace_trials', pace_trials, 'GORICAL_ORIGIN_PACE_REPORT_INVALID'),
        ('ordered_mc_calibration_trials', ordered_mc_calibration_trials, 'GORICAL_ORIGIN_ORDERED_MC_REPORT_INVALID'),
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
        final_lap_slots=report.get('final_lap_slots'), early_half_lap_slots=report.get('early_half_lap_slots')),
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
                         producer, readback):
    """Verify same-run independent clocks. The separate payload reader verifies AES and source binding."""
    expected = checked_row(expected)
    _need(isinstance(raw_cipher, bytes) and raw_cipher and sha256(raw_cipher).hexdigest() == expected['cipher_sha256'] and
          isinstance(expected_run_id, str) and re.fullmatch('[1-9][0-9]{0,16}', expected_run_id) and
          isinstance(expected_code_sha, str) and COMMIT.fullmatch(expected_code_sha),
          'GORICAL_ARCHIVED_CIPHER_OR_RUN_INVALID')
    first = _shadow_bundle(producer, 'producer')
    second = _shadow_bundle(readback, 'readback')
    _need(str(first['run_id']) == str(second['run_id']) == expected_run_id and
          first['commit'] == second['commit'] == expected_code_sha and
          producer['run']['event'] == readback['run']['event'] and
          first['job_id'] != second['job_id'] and first['artifact_id'] != second['artifact_id'] and
          (not first['runner_id'] or not second['runner_id'] or first['runner_id'] != second['runner_id']) and
          first['completed_at'] <= second['started_at'], 'GORICAL_INDEPENDENT_GITHUB_JOBS_REQUIRED')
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
    pace_trial_sha = second['report'].get('pace_trials', {}).get(expected['slot_sha256'])
    if pace_trial_sha is not None:
        receipt['pace_trial_sha256'] = pace_trial_sha
    ordered_trial_sha = second['report'].get('ordered_mc_calibration_trials', {}).get(expected['slot_sha256'])
    if ordered_trial_sha is not None:
        receipt['ordered_mc_calibration_sha256'] = ordered_trial_sha
    if expected['slot_sha256'] in second['report'].get('final_lap_slots', ()):
        receipt['baseline_final_lap_verified'] = True
    runners = first['runner_id'], second['runner_id']
    if (expected['slot_sha256'] in second['report'].get('early_half_lap_slots', ()) and margin > minimum_margin
            and all(type(runner) is int and runner > 0 for runner in runners) and runners[0] != runners[1]):
        receipt['baseline_early_half_lap_verified'] = True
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
