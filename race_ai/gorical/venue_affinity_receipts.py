"""Authenticate the GitHub producers for the fixed venue-affinity comparison."""

from hashlib import sha256
import json

from race_ai.keirin_github_evidence_client import _server_time
from race_ai.keirin_github_origin_evidence import OriginPolicy, _bundle
from research.chatgpt_dt_r1.policy import clock, digest

from .score_privacy import VENUE_AFFINITY_METRICS_SCOPE, open_score_metrics
from .venue_affinity_pool import RETAINED_SHARDS, pool_retained_venue_affinity
from .venue_affinity_split import EVAL_DAYS
from .weather_trial_receipts import _id, _step


WORKFLOW = '.github/workflows/keirin-gorical-round-form.yml'
PRODUCER_HEAD = '9fbd0b75f34d2217f08d3eb392ad511e54703a28'
_REPORT = 'gorical-venue-affinity.json'
_SEALED = 'gorical-venue-affinity.sealed.json'
_POLICY = OriginPolicy(allowed_events=('workflow_dispatch',), producer_workflow_path=WORKFLOW,
                       readback_workflow_path=WORKFLOW, producer_job_name='replay',
                       producer_artifact_name='gorical-venue-affinity-{run_id}-1', producer_report_member=_REPORT,
                       producer_archive_members=(_REPORT, _SEALED))


def _require(condition, reason):
    if not condition:
        raise ValueError('GORICAL_VENUE_AFFINITY_PRODUCER_' + reason)


def read_venue_affinity_shard(client, run_id):
    """Return the public receipt, ciphertext and immutable GitHub source binding."""
    packet = client.read_run_bundle(str(run_id), policy=_POLICY, attempt=1, producer_only=True)['producer']
    item = _bundle(packet, role='producer', policy=_POLICY)
    run, job, artifact = (packet[key] for key in ('run', 'job', 'artifact'))
    _require(item['run_id'] == run_id and item['commit'] == PRODUCER_HEAD
             and run['run_attempt'] == job['run_attempt'] == 1 and run['status'] == 'completed'
             and run['conclusion'] == 'success' and artifact['expired'] is False, 'RELEASE')
    # Several mutually exclusive upload steps have the same implicit Actions name.
    job = dict(job, steps=[step for step in job['steps'] if step['conclusion'] != 'skipped'])
    _, admitted_at = _step(job, 'Validate retained venue shard scope')
    score_start, score_end = _step(job, 'Compare cutoff-verified venue affinity')
    upload_start, upload_end = _step(job, 'Run actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9')
    created = _server_time(artifact['created_at'])
    sealed = item['members'][_SEALED]
    sealed_at = clock(json.loads(sealed)['observed_at']).replace(microsecond=0)
    _require(admitted_at <= score_start <= sealed_at <= score_end <= upload_start <= created <= upload_end
             and created < _server_time(artifact['expires_at']), 'CHRONOLOGY')
    report = item['report'].copy()
    evidence = report.pop('evidence_sha256')
    cipher = report.pop('metrics_cipher_sha256')
    _require(report['day'] in EVAL_DAYS and evidence == digest(report) and cipher == sha256(sealed).hexdigest(),
             'ARTIFACT')
    binding = dict(run_id=run_id, job_id=item['job_id'], artifact_id=item['artifact_id'],
                   artifact_zip_sha256=item['archive_sha256'], evidence_sha256=evidence, cipher_sha256=cipher)
    return report, sealed, binding


def score_venue_affinity_runs(client, run_ids, private_pem):
    """Decrypt each authenticated artifact and emit only the all-shard aggregate."""
    _require(len(run_ids) == len(RETAINED_SHARDS) and all(_id(run) for run in run_ids)
             and len(set(run_ids)) == len(run_ids) and private_pem, 'RUN_SELECTION')
    packets, source_bindings = [], []
    for run_id in sorted(run_ids):
        report, sealed, binding = read_venue_affinity_shard(client, run_id)
        private = open_score_metrics(sealed, private_pem, report['day'], report_ref=binding['evidence_sha256'],
                                     scope=VENUE_AFFINITY_METRICS_SCOPE)
        _require(private['report'] == report, 'ENCRYPTED_REPORT')
        source_bindings.append(binding)
        packets.append(private)
    aggregate = pool_retained_venue_affinity(packets)
    aggregate.pop('evidence_sha256')
    aggregate.update(producer_code_sha=PRODUCER_HEAD, source_runs=list(sorted(run_ids)),
                     native_sources_sha256=digest(source_bindings))
    return dict(aggregate, evidence_sha256=digest(aggregate))
