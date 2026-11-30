"""Freeze or replay the fixed DT-R1 auxiliary comparison in the protected workflow."""
import argparse
from datetime import timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from race_ai import keirin_github_origin_evidence as origin
from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1 import official_inputs, public_shortlists
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest
from scripts import keirin_dt_r1_blind_day as blind
from scripts import keirin_dt_r1_future_readback as readback_runtime
from scripts import keirin_dt_r1_future_settle as settlement
from scripts import keirin_dt_r1_future_shadow as shadow
from scripts import keirin_official_nationwide_continuation as continuation

SCHEMA = 'DT_R1_BACK_AUXILIARY_PROSPECTIVE_V1'
SCOPE = 'SAME_OFFICIAL_CARD_PROSPECTIVE_RESEARCH'
DAY = '2026-11-30'
BASE_RUN = '46284792196'
REGISTERED = 35
COMMON = 30
MARGIN = timedelta(minutes=15)
ARMS = ('direct', 'back_auxiliary')
_BASE_FIELDS = ('source_archive_commit', 'base_forecast_cipher_sha256', 'base_projection_sha256')
_COHORT_FIELDS = ('day_jst', 'registered_races', 'forecast_races')


def _need(ok, reason):
    settlement.need(ok, 'BACK_AUXILIARY_' + reason)


def _scope(model_sha):
    _need(set(model_sha) == set(ARMS) and len(set(model_sha.values())) == len(ARMS), 'MODEL_PINS')
    return dict(schema=SCHEMA, scope=SCOPE, day_jst=DAY, base_producer_run_id=BASE_RUN,
        base_model_sha256=public_shortlists.MODEL_SHA,
        model_sha256={arm: checked_sha(model_sha[arm]) for arm in ARMS},
        registered_races=REGISTERED, forecast_races=COMMON)


def _base_pins(report):
    return dict(source_archive_commit=report['source_archive_commit'],
        base_forecast_cipher_sha256=checked_sha(report['forecast_cipher_sha256']),
        base_projection_sha256=checked_sha(report['projection_sha256']))


def _restore_base(current, *, repo, private, client, now, base_run=BASE_RUN):
    day = current.day
    packet, forecasts, report = blind._restore_private_projection(client, base_run, day, private, now)
    source = blind._frozen_source(repo, day, report['source_archive_commit'], current.head)
    races = sorted(settlement._load_registry(source, private)['registered_race_ids'])
    originals = source.index['originals']
    _need(type(report['registered_races']) is int and type(forecasts) is dict and 0 < len(forecasts) <= len(races) and
          forecasts.keys() <= originals.keys(), 'FIXED_COHORT')
    if day == DAY:
        _need(base_run == BASE_RUN and (len(races), len(forecasts)) == (REGISTERED, COMMON) and
              forecasts.keys() == originals.keys(), 'FIXED_COHORT')
    blind._verify_frozen_races(packet, forecasts, report, races, originals)
    _need(races == sorted(settlement._load_registry(current, private)['registered_race_ids']) and
          current.index['originals'].keys() <= set(races) and
          all(current.index['originals'].get(rid) == meta for rid, meta in originals.items()),
          'SOURCE_INDEX_LINEAGE')
    return source, races, forecasts, report


def freeze(current, *, repo, model_repo, private, public, destination, client, models_api, now):
    source, _, baseline, report = _restore_base(current, repo=repo, private=private, client=client, now=now)
    earliest = min(clock(forecast['cutoff_at']) for forecast in baseline.values())
    _need(now() <= earliest - MARGIN, 'T15')
    models = models_api.load_models(model_repo, private)
    arms = {arm: {} for arm in ARMS}
    cache = {}
    records.prefetch_original_sources(source, sorted(baseline))
    for rid, comparator in sorted(baseline.items()):
        _need(now() <= earliest - MARGIN, 'T15')
        payload = source.read(source.index['originals'][rid], private)
        original, _ = records.admit_original(source, payload, private, origin_client=client, packet_cache=cache)
        prediction_at = comparator['prediction_at']
        row = official_inputs.prepare(payload, original, prediction_at=prediction_at,
            source_verifier=shadow._source_verifier(source, payload, private, client, cache, {}))
        _need(row['race_id'] == rid and row['day'] == DAY and row['result_rows'] == [] and
              row['input_sha256'] == comparator['input_sha256'] and
              row['source_attestation_sha256'] == comparator['source_attestation_sha256'] and
              clock(row['cutoff_at']) == clock(comparator['cutoff_at']) and
              clock(row['context_as_of']) == clock(prediction_at), 'SOURCE_PROJECTION_CHANGED')
        candidates = models_api.predict(models, row, prediction_at=prediction_at)
        _need(set(candidates) == set(ARMS), 'FORECAST_ARMS')
        for arm in ARMS:
            arms[arm][rid] = candidates[arm]
    checked = models_api.validate_arms(dict(frozen_dt_r1=baseline, **arms))
    arms = {arm: checked[arm] for arm in ARMS}
    frozen = now()
    _need(frozen <= earliest - MARGIN, 'T15')
    headers = dict(_scope(models_api.MODEL_SHA256), **_base_pins(report), forecasts_frozen_at=frozen.isoformat())
    private_doc = dict(headers, arms=arms,
        safe_report=dict(day_jst=DAY, registered_races=REGISTERED, forecast_races=COMMON))
    cipher = codec.seal_evidence(private_doc, public, DAY, headers['forecasts_frozen_at'])
    _need(now() <= earliest - MARGIN, 'T15')
    with destination.open('xb') as handle:
        handle.write(cipher)
        handle.flush()
        os.fsync(handle.fileno())
    _need(now() <= earliest - MARGIN, 'T15')
    return dict(headers, state='BACK_AUXILIARY_PROSPECTIVE_CIPHER_SAVED',
        forecast_cipher_sha256=sha256(cipher).hexdigest(), packet_sha256=digest(private_doc),
        target_result_reads=0, new_forecasts=COMMON, provider_source_requests=0,
        state_writes=0, production_promoted=False)


def _restore_trial(client, producer_run, private, models_api, now, *, scope=None,
                   saved_state='BACK_AUXILIARY_PROSPECTIVE_CIPHER_SAVED', optional_fields=()):
    scope = _scope(models_api.MODEL_SHA256) if scope is None else scope
    cohort = {key: scope[key] for key in _COHORT_FIELDS}
    bundle = client.read_run_bundle(producer_run, policy=blind._RESCORE_POLICY)
    producer = bundle['producer']
    readback = origin._bundle(bundle['readback'], role='readback', policy=blind._RESCORE_POLICY)
    report = readback['report']
    _need(str(readback['run_id']) == producer_run != scope['base_producer_run_id'] and
          report['reader_run_id'] == producer_run and report['reader_code_commit'] == readback['commit'] and
          all(producer[key] == bundle['readback'][key] for key in ('run', 'job')) and
          all(bundle[role]['run'].get('status') == 'completed' and
              bundle[role]['run'].get('conclusion') == 'success' for role in ('producer', 'readback')),
          'PRODUCER_LINEAGE')
    _need(all(report[key] == value for key, value in scope.items()) and
          report['state'] == saved_state and
          report['production_promoted'] is False and report['new_forecasts'] == cohort['forecast_races'] and
          all(type(report[key]) is int for key in ('registered_races', 'forecast_races', 'new_forecasts')) and
          all(type(report[key]) is int and report[key] == 0 for key in
              ('target_result_reads', 'provider_source_requests', 'state_writes')), 'PRODUCER_RECEIPT')
    frozen_at = report['forecasts_frozen_at']
    frozen = clock(frozen_at)
    cipher_uploaded = origin._time(producer['artifact']['created_at'])
    summary_uploaded = origin._time(bundle['readback']['artifact']['created_at'])
    witnessed = readback['completed_at']
    _need(readback['started_at'] <= frozen <= min(cipher_uploaded, summary_uploaded) and
          max(cipher_uploaded, summary_uploaded) <= witnessed <= now(), 'SERVER_WITNESS_CLOCK')
    raw = blind._cipher_member(producer)
    envelope = origin._json_report(raw)
    _need(sha256(raw).hexdigest() == checked_sha(report['forecast_cipher_sha256']) and
          envelope['day_jst'] == cohort['day_jst'] and envelope['observed_at'] == frozen_at, 'PRODUCER_CIPHER')
    private_doc = codec.decrypt_evidence(raw, private)
    base_pins = {key: report[key] for key in _BASE_FIELDS}
    extra = {key: private_doc[key] for key in optional_fields if key in private_doc}
    _need(digest(private_doc) == checked_sha(report['packet_sha256']) and
          private_doc == dict(scope, **base_pins, forecasts_frozen_at=frozen_at,
            arms=private_doc['arms'], safe_report=cohort, **extra), 'PRIVATE_PACKET')
    return private_doc, dict(report, server_witness_at=witnessed.isoformat(), producer_job_id=readback['job_id'],
                             producer_started_at=readback['started_at'].isoformat())


def _validated_trial(document, baseline, base_report, lineage, models_api):
    _need({key: document[key] for key in _BASE_FIELDS} == _base_pins(base_report), 'BASE_CHANGED')
    earliest = min(clock(forecast['cutoff_at']) for forecast in baseline.values())
    _need(clock(document['forecasts_frozen_at']) <= clock(lineage['server_witness_at']) <= earliest - MARGIN,
          'SERVER_T15')
    arms = document['arms']
    _need(type(arms) is dict and set(arms) == set(ARMS), 'FORECAST_ARMS')
    return models_api.validate_arms(dict(frozen_dt_r1=baseline, **arms)), earliest


def _authenticate_independent_readback(client, run_id, *, producer, expected, latest,
                                       ready_state='BACK_AUXILIARY_PROSPECTIVE_READY_FOR_OFFICIAL_RESULTS'):
    policy = readback_runtime.POLICY
    bundle = client.read_run_bundle(run_id, policy=policy)['readback']
    reader = origin._bundle(bundle, role='readback', policy=policy)
    report = reader['report']
    _need(str(reader['run_id']) == run_id != expected['producer_run_id'] and
          reader['job_id'] != producer['producer_job_id'] and
          reader['commit'] == producer['reader_code_commit'] == report['reader_code_commit'] and
          bundle['run']['status'] == 'completed' and bundle['run']['conclusion'] == 'success',
          'INDEPENDENT_READBACK_LINEAGE')
    _need(report == dict(expected, reader_run_id=run_id, reader_code_commit=reader['commit'],
                         readback_verified_at=report['readback_verified_at'],
                         state=ready_state,
                         target_result_reads=0, target_result_lookups=0, common_scorable=0),
          'INDEPENDENT_READBACK_BINDING')
    observed = clock(report['readback_verified_at'])
    upload = origin._time(bundle['artifact']['created_at'])
    _need(clock(producer['server_witness_at']) <= reader['started_at'] <= observed <= upload <=
          reader['completed_at'] <= latest, 'INDEPENDENT_READBACK_DEADLINE')
    return dict(independent_readback_run_id=run_id, independent_readback_job_id=reader['job_id'],
                independent_readback_completed_at=reader['completed_at'].isoformat(),
                independent_readback_receipt_sha256=reader['archive_sha256'])


def evaluate(current, *, repo, private, producer_run, client, models_api, now, readback_run=None):
    document, lineage = _restore_trial(client, producer_run, private, models_api, now)
    source, races, baseline, report = _restore_base(current, repo=repo, private=private, client=client, now=now)
    arms, earliest = _validated_trial(document, baseline, report, lineage, models_api)
    safe = dict(_scope(models_api.MODEL_SHA256), **_base_pins(report), producer_run_id=producer_run,
        forecast_cipher_sha256=lineage['forecast_cipher_sha256'], packet_sha256=lineage['packet_sha256'],
        forecasts_frozen_at=document['forecasts_frozen_at'], server_witness_at=lineage['server_witness_at'],
        provider_source_requests=0, new_forecasts=0, state_writes=0, production_promoted=False)
    observed = now()
    deadline = earliest - MARGIN
    if readback_run is None:
        _need(observed <= deadline, 'INDEPENDENT_READBACK_DEADLINE')
        return dict(safe, state='BACK_AUXILIARY_PROSPECTIVE_READY_FOR_OFFICIAL_RESULTS',
                    readback_verified_at=observed.isoformat(), target_result_reads=0,
                    target_result_lookups=0, common_scorable=0)
    readback_proof = _authenticate_independent_readback(client, readback_run, producer=lineage,
                                                       expected=safe, latest=deadline)
    _need(earliest <= now(), 'SCORE_BEFORE_FIRST_CUTOFF')
    settlement._prefetch_result_ciphers(current, races)
    outcomes = [settlement._result_row(current, rid, private, source.index['originals'].get(rid), now())
                for rid in races]
    metrics = models_api.score(arms, outcomes)
    state = ('BACK_AUXILIARY_PROSPECTIVE_SCORED' if metrics['common_scorable'] else
             'BACK_AUXILIARY_PROSPECTIVE_READY_FOR_OFFICIAL_RESULTS')
    saved_results = sum(bool(current.index['results'].get(rid)) for rid in races)
    return dict(metrics, **safe, **readback_proof, state=state, result_archive_commit=current.head,
                target_result_reads=saved_results, target_result_lookups=len(races))


def run(*, repo, private_root, owner_public_pem, owner_private_pem, day, base_producer=None,
        cipher_output=None, rescore_producer=None, readback_run=None, now=continuation.now_utc):
    from research.chatgpt_dt_r1 import back_auxiliary_prospective as models_api

    _need(day == DAY and ((base_producer == BASE_RUN and cipher_output is not None and
                          rescore_producer is None and readback_run is None) or
                         (base_producer is None and cipher_output is None and rescore_producer is not None)),
          'FIXED_TRIAL_ARGUMENTS')
    repo, root, day, public, revision = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=day, clock=now, mode='study')
    with TemporaryDirectory(prefix='dt-r1-auxiliary-prospective-', dir=root) as folder:
        work = Path(folder)
        archive._cmd(work, 'init', '--quiet', '--template=')
        archive._cmd(work, 'remote', 'add', 'origin', f'https://github.com/{archive.REPO}.git')
        archive._cmd(work, 'config', '--local', 'remote.origin.promisor', 'true')
        archive._cmd(work, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        head = records.fetch_partial_head(work, with_ancestry=True)
        current = records.RecordStore(work, day, index_commit=head, reuse_owner_key=True)
        client = GitHubEvidenceClient()
        if cipher_output is not None:
            report = freeze(current, repo=work, model_repo=repo, private=owner_private_pem, public=public,
                            destination=cipher_output, client=client, models_api=models_api, now=now)
        else:
            report = evaluate(current, repo=work, private=owner_private_pem, producer_run=rescore_producer,
                              client=client, models_api=models_api, now=now, readback_run=readback_run)
    return dict(report, reader_code_commit=revision, reader_run_id=os.environ['GITHUB_RUN_ID'])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--owner-public-pem', type=Path, required=True)
    parser.add_argument('--day', required=True)
    parser.add_argument('--cipher-output', type=Path)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument('--base-producer')
    operation.add_argument('--rescore-producer')
    parser.add_argument('--readback-run', help='Independent prereace receipt required to read official results')
    args = parser.parse_args(argv)
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(args), owner_private_pem=private)
    except Exception as error:
        reason = error.reason if isinstance(error, settlement.SettlementError) else 'BACK_AUXILIARY_RUNTIME_UNVERIFIED'
        print(json.dumps(dict(schema=SCHEMA, scope=SCOPE, state='HOLD_BACK_AUXILIARY_PROSPECTIVE',
                              reason=reason, production_promoted=False), sort_keys=True))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
