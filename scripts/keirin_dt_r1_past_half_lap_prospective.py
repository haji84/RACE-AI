"""Freeze the preregistered past half-lap residual comparison before cutoff."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1 import order_only_future_candidate, public_shortlists
from research.chatgpt_dt_r1.features import FEATURE_INDEX
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, checked_sha, clock, digest
from scripts import keirin_dt_r1_back_auxiliary_prospective as auxiliary
from scripts import keirin_dt_r1_future_settle as settlement
from scripts import keirin_dt_r1_future_shadow as shadow
from scripts import keirin_official_nationwide_continuation as continuation

SCHEMA = 'DT_R1_PAST_HALF_LAP_PROSPECTIVE_V1'
SCOPE = 'OFFICIAL_PAST_HALF_LAP_PROSPECTIVE_RESEARCH'
SAVED_STATE = 'PAST_HALF_LAP_PROSPECTIVE_CIPHER_SAVED'
READY_STATE = 'PAST_HALF_LAP_PROSPECTIVE_READY_FOR_OFFICIAL_RESULTS'
SCORED_STATE = 'PAST_HALF_LAP_PROSPECTIVE_SCORED'
ARMS = ('timed_106', 'past_half_lap')


def _need(ok, reason):
    settlement.need(ok, 'PAST_HALF_LAP_' + reason)


def _scope(model_sha, day, base_producer, base_report):
    _need(set(model_sha) == set(ARMS) and len(set(model_sha.values())) == len(ARMS), 'MODEL_PINS')
    return dict(schema=SCHEMA, scope=SCOPE, day_jst=day, base_producer_run_id=base_producer,
        base_model_sha256=public_shortlists.MODEL_SHA, model_sha256={arm: checked_sha(model_sha[arm]) for arm in ARMS},
        registered_races=base_report['registered_races'], forecast_races=base_report['forecast_races'])


def _selection_changes(arms):
    baseline = arms['timed_106']
    return {arm: {market: sum(
        forecasts[rid][market + 's'][0]['cars'] != forecast[market + 's'][0]['cars']
        for rid, forecast in baseline.items()) for market in ('trifecta', 'exacta')}
        for arm, forecasts in arms.items() if arm != 'timed_106'}


def freeze(current, *, repo, model_repo, private, public, destination, client, models_api, now,
           base_producer=auxiliary.BASE_RUN):
    source, _, baseline, report = auxiliary._restore_base(current, repo=repo, private=private, client=client,
                                                         now=now, base_run=base_producer)
    deadline = min(clock(forecast['cutoff_at']) for forecast in baseline.values()) - auxiliary.MARGIN
    _need(now() <= deadline, 'T15')
    models = models_api.load_models(model_repo, private)
    history = OfficialHistory(source, private, include_half_lap=True)
    arms = {arm: {} for arm in ARMS}
    cache = {}
    timed_races = timed_rider_rows = rider_rows = 0
    records.prefetch_original_sources(source, sorted(baseline))
    for rid, comparator in sorted(baseline.items()):
        _need(now() <= deadline, 'T15')
        payload = source.read(source.index['originals'][rid], private)
        original, _ = records.admit_original(source, payload, private, origin_client=client, packet_cache=cache)
        at = comparator['prediction_at']
        row = order_only_future_candidate.prepare(payload, original, prediction_at=at,
            source_verifier=shadow._source_verifier(source, payload, private, client, cache, {}),
            **history.arguments(payload, original, at))
        _need(row['race_id'] == rid and row['day'] == current.day and row['result_rows'] == [] and
              row['input_sha256'] == comparator['input_sha256'] and
              row['source_attestation_sha256'] == comparator['source_attestation_sha256'] and
              clock(row['cutoff_at']) == clock(comparator['cutoff_at']) and
              clock(row['context_as_of']) == clock(at), 'SOURCE_PROJECTION_CHANGED')
        timed = int((row['features'][:, FEATURE_INDEX['history_half_lap_missing']] == 0.).sum())
        timed_races += int(timed > 0)
        timed_rider_rows += timed
        rider_rows += len(row['riders'])
        calculated = now()
        _need(calculated <= deadline, 'T15')
        candidates = models_api.predict(models, row, prediction_at=calculated.isoformat())
        _need(set(candidates) == set(ARMS), 'FORECAST_ARMS')
        for arm in ARMS:
            arms[arm][rid] = candidates[arm]
    checked = models_api.validate_arms(dict(frozen_dt_r1=baseline, **arms))
    frozen = now()
    _need(frozen <= deadline, 'T15')
    headers = dict(_scope(models_api.MODEL_SHA256, current.day, base_producer, report), **auxiliary._base_pins(report),
                   forecasts_frozen_at=frozen.isoformat())
    packet = dict(headers, arms={arm: checked[arm] for arm in ARMS},
        safe_report={key: headers[key] for key in auxiliary._COHORT_FIELDS})
    cipher = codec.seal_evidence(packet, public, current.day, headers['forecasts_frozen_at'])
    _need(now() <= deadline, 'T15')
    with destination.open('xb') as handle:
        handle.write(cipher)
        handle.flush()
        os.fsync(handle.fileno())
    _need(now() <= deadline, 'T15')
    return dict(headers, state=SAVED_STATE, forecast_cipher_sha256=sha256(cipher).hexdigest(),
        packet_sha256=digest(packet), target_result_reads=0, new_forecasts=len(baseline),
        provider_source_requests=0, state_writes=0, production_promoted=False,
        timing_support=dict(races=timed_races, timed_rider_rows=timed_rider_rows, rider_rows=rider_rows),
        top1_changes_vs_timed_106=_selection_changes(checked))


def _validated_trial(doc, baseline, base_report, lineage, models_api):
    _need({key: doc[key] for key in auxiliary._BASE_FIELDS} == auxiliary._base_pins(base_report), 'BASE_CHANGED')
    earliest = min(clock(forecast['cutoff_at']) for forecast in baseline.values())
    _need(clock(doc['forecasts_frozen_at']) <= clock(lineage['server_witness_at']) <=
          earliest - auxiliary.MARGIN, 'SERVER_T15')
    arms = doc['arms']
    _need(type(arms) is dict and set(arms) == set(ARMS), 'FORECAST_ARMS')
    started = clock(lineage['producer_started_at'])
    frozen = clock(doc['forecasts_frozen_at'])
    _need(all(started <= clock(forecast['prediction_at']) <= frozen for forecasts in arms.values()
              for forecast in forecasts.values()), 'FORECAST_GENERATION_CLOCK')
    return models_api.validate_arms(dict(frozen_dt_r1=baseline, **arms)), earliest


def evaluate(current, *, repo, private, producer_run, client, models_api, now, readback_run=None,
             base_producer=auxiliary.BASE_RUN):
    source, races, baseline, report = auxiliary._restore_base(current, repo=repo, private=private, client=client,
                                                             now=now, base_run=base_producer)
    scope = _scope(models_api.MODEL_SHA256, current.day, base_producer, report)
    doc, lineage = auxiliary._restore_trial(client, producer_run, private, models_api, now,
                                           scope=scope, saved_state=SAVED_STATE)
    arms, earliest = _validated_trial(doc, baseline, report, lineage, models_api)
    support = lineage['timing_support']
    top1_changes = _selection_changes(arms)
    _need(type(support) is dict and set(support) == {'races', 'timed_rider_rows', 'rider_rows'} and
          all(type(count) is int for count in support.values()) and
          support['rider_rows'] == sum(len(forecast['starters']) for forecast in arms['timed_106'].values()) and
          0 <= support['races'] <= len(arms['timed_106']) and
          support['races'] <= support['timed_rider_rows'] <= min(support['rider_rows'], 9 * support['races']) and
          top1_changes == lineage['top1_changes_vs_timed_106'], 'TIMING_OR_SELECTION_SUMMARY')
    safe = dict(scope, **auxiliary._base_pins(report), producer_run_id=producer_run,
        forecast_cipher_sha256=lineage['forecast_cipher_sha256'], packet_sha256=lineage['packet_sha256'],
        forecasts_frozen_at=doc['forecasts_frozen_at'], server_witness_at=lineage['server_witness_at'],
        provider_source_requests=0, new_forecasts=0, state_writes=0, production_promoted=False,
        timing_support=support, top1_changes_vs_timed_106=top1_changes)
    observed = now()
    deadline = earliest - auxiliary.MARGIN
    if readback_run is None:
        _need(observed <= deadline, 'INDEPENDENT_READBACK_DEADLINE')
        return dict(safe, state=READY_STATE, readback_verified_at=observed.isoformat(), target_result_reads=0,
                    target_result_lookups=0, common_scorable=0)
    proof = auxiliary._authenticate_independent_readback(client, readback_run, producer=lineage,
        expected=safe, latest=deadline, ready_state=READY_STATE)
    _need(earliest <= now(), 'SCORE_BEFORE_FIRST_CUTOFF')
    settlement._prefetch_result_ciphers(current, races)
    outcomes = [settlement._result_row(current, rid, private, source.index['originals'].get(rid), now())
                for rid in races]
    metrics = models_api.score(arms, outcomes)
    saved = sum(bool(current.index['results'].get(rid)) for rid in races)
    return dict(metrics, **safe, **proof, state=SCORED_STATE if metrics['common_scorable'] else READY_STATE,
        result_archive_commit=current.head, target_result_reads=saved, target_result_lookups=len(races))


def run(*, repo, private_root, owner_public_pem, owner_private_pem, day, base_producer=None,
        cipher_output=None, rescore_producer=None, readback_run=None, now=continuation.now_utc):
    from research.chatgpt_dt_r1 import past_half_lap_prospective as models_api

    trial_day = checked_day(day)
    if day == auxiliary.DAY and base_producer is None and rescore_producer is not None:
        base_producer = auxiliary.BASE_RUN
    run_ids = [value for value in (base_producer, rescore_producer, readback_run) if value is not None]
    valid_ids = all(type(value) is str and archive.RUN.fullmatch(value) for value in run_ids)
    _need(valid_ids and len(run_ids) == len(set(run_ids)) and base_producer is not None and
          (day == auxiliary.DAY and base_producer == auxiliary.BASE_RUN or trial_day > checked_day(auxiliary.DAY)) and
          ((cipher_output is not None and rescore_producer is None and readback_run is None) or
           (cipher_output is None and rescore_producer is not None)), 'FIXED_TRIAL_ARGUMENTS')
    _need(trial_day <= now().astimezone(RACE_TIMEZONE).date(), 'FUTURE_DAY')
    repo, root, day, public, revision = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=day, clock=now, mode='study')
    with TemporaryDirectory(prefix='dt-r1-past-half-lap-', dir=root) as folder:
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
                destination=cipher_output, client=client, models_api=models_api, now=now, base_producer=base_producer)
        else:
            report = evaluate(current, repo=work, private=owner_private_pem, producer_run=rescore_producer,
                client=client, models_api=models_api, now=now, readback_run=readback_run, base_producer=base_producer)
    return dict(report, reader_code_commit=revision, reader_run_id=os.environ['GITHUB_RUN_ID'])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--owner-public-pem', type=Path, required=True)
    parser.add_argument('--day', required=True)
    parser.add_argument('--cipher-output', type=Path)
    parser.add_argument('--base-producer', help='Frozen DT-R1 blind-day run used by both operations')
    parser.add_argument('--rescore-producer', help='Past half-lap forecast run to read back or score')
    parser.add_argument('--readback-run')
    args = parser.parse_args(argv)
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(args), owner_private_pem=private)
    except Exception as error:
        reason = error.reason if isinstance(error, settlement.SettlementError) else 'PAST_HALF_LAP_RUNTIME_UNVERIFIED'
        print(json.dumps(dict(schema=SCHEMA, scope=SCOPE, state='HOLD_PAST_HALF_LAP_PROSPECTIVE',
                              reason=reason, production_promoted=False), sort_keys=True))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
