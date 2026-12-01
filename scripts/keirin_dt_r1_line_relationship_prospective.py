"""Compare frozen DT-R1 research models on authenticated official cards."""
import argparse
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1 import official_line_relationships, order_only_future_candidate
from research.chatgpt_dt_r1 import official_line_relationship_trial as trial
from research.chatgpt_dt_r1.official_history import OfficialHistory, POLICY as HISTORY_POLICY
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, clock, digest
from research.chatgpt_dt_r1.public_shortlists import MODEL_SHA as PUBLISHED_SHA
from scripts import keirin_dt_r1_back_auxiliary_prospective as auxiliary
from scripts import keirin_dt_r1_blind_day as blind
from scripts import keirin_dt_r1_future_settle as settlement
from scripts import keirin_dt_r1_future_shadow as shadow
from scripts.keirin_dt_r1_registered_results import result_snapshot as official_result_snapshot
from scripts import keirin_official_nationwide_continuation as continuation


LINE_STUDY = 'line-relationship'
BACK_THIRD_STUDY = 'back-third'
BACK_THIRD_SCOPE = 'ARCHIVED_BACK_THIRD_FIT_OFFICIAL_SEVEN_JST_DAY_RESEARCH'
SAFE_REPLAY_ERRORS = {
    'MODEL_FROM_FUTURE', 'PRE_CUTOFF_15_MINUTES_REQUIRED', 'SOURCE_AFTER_PREDICTION',
    'CONTEXT_AFTER_PREDICTION', 'FORECAST_HOLD', 'EXACTA_MARGINAL_MISMATCH',
    'PROBABILITY_MASS_NOT_ONE', 'FIELD_SIZE_MISMATCH', 'INCOMPLETE_TRIFECTA_DISTRIBUTION',
    'INCOMPLETE_EXACTA_DISTRIBUTION', 'DT_R1_OFFICIAL_LINE_RELATIONSHIP_UNVERIFIED',
    'DT_R1_OFFICIAL_INPUT_NATIVE_SOURCE_PROJECTION_FAILED',
    'LINE_RELATIONSHIP_WEIGHT_PATH', 'LINE_RELATIONSHIP_WEIGHT_CIPHERTEXT',
    'LINE_RELATIONSHIP_WEIGHT_RECEIPT', 'LINE_RELATIONSHIP_MODEL_IDENTITY',
    'LINE_RELATIONSHIP_PAIRED_CARD_INPUT', 'LINE_RELATIONSHIP_FORECAST_MODEL_IDENTITY',
    'LINE_RELATIONSHIP_COMMON_CALCULATION_CLOCK', 'LINE_RELATIONSHIP_SUPPORT_RECEIPT',
    'BACK_AUXILIARY_COMMON_FORECASTS_REQUIRED', 'BACK_AUXILIARY_COMMON_INPUT_REQUIRED',
}


@dataclass(frozen=True)
class _Study:
    models: ModuleType
    prefix: str
    scope: str
    history_policy: str
    line_relationships: bool

    @property
    def schema(self):
        return f'DT_R1_OFFICIAL_{self.prefix}_PROSPECTIVE_V1'


_LINE = _Study(trial, 'LINE_RELATIONSHIP', 'ARCHIVED_TWO_YEAR_FITS_OFFICIAL_SEVEN_JST_DAY_RESEARCH',
               official_line_relationships.LINE_RELATIONSHIP_SCOPE, True)
SAVED = 'LINE_RELATIONSHIP_PROSPECTIVE_CIPHER_SAVED'
READY = 'LINE_RELATIONSHIP_PROSPECTIVE_READY_FOR_OFFICIAL_RESULTS'
SCORED = 'LINE_RELATIONSHIP_PROSPECTIVE_SCORED'
AUDITED = 'LINE_RELATIONSHIP_OFFICIAL_INPUTS_AND_WEIGHTS_VERIFIED'


def _study(name):
    if name == LINE_STUDY:
        return _LINE
    _need(name == BACK_THIRD_STUDY, 'FIXED_TRIAL_ARGUMENTS')
    from research.chatgpt_dt_r1 import back_third_trial
    return _Study(back_third_trial, 'BACK_THIRD', BACK_THIRD_SCOPE, HISTORY_POLICY, False)


class ReplayStageError(settlement.SettlementError):
    def __init__(self, stage, error, completed, source_stage=None, *, study=_LINE):
        cause = str(error) if isinstance(error, ValueError) else None
        if cause not in SAFE_REPLAY_ERRORS and cause not in study.models.MODEL_HOLD_REASONS:
            cause = shadow._source_failure(source_stage, error) if source_stage else 'UNCLASSIFIED'
        diagnostic = dict(cause=cause, completed_replay_races=completed)
        if source_stage:
            diagnostic['source_stage'] = source_stage
        super().__init__(f'{study.prefix}_{stage}_UNVERIFIED', diagnostic)


def _need(ok, reason, study=_LINE):
    settlement.need(ok, f'{study.prefix}_{reason}')


def _scope(report, base_producer, study=_LINE):
    return dict(schema=study.schema, scope=study.scope, day_jst=report['day_jst'], base_producer_run_id=base_producer,
        base_model_sha256=PUBLISHED_SHA, model_sha256=study.models.MODEL_SHA256,
        model_archive_commit=study.models.ARCHIVE_COMMIT, official_history_policy=study.history_policy,
        registered_races=report['registered_races'], forecast_races=report['forecast_races'])


def _restore_study_baseline(current, *, repo, private, client, now, base_producer, prospective, study):
    source, races, baseline, report = auxiliary._restore_base(current, repo=repo, private=private,
                                                            client=client, now=now, base_run=base_producer)
    if prospective and current.day > auxiliary.DAY:
        _need(report.get('state') == blind.PROSPECTIVE_BASELINE_SAVED, 'PROSPECTIVE_BASELINE', study)
    return source, races, baseline, report


def _cases(source, baseline, *, private, client, now, deadline, record_stage, study=_LINE):
    record_stage('OFFICIAL_CARD_PREFETCH_FAILED')
    history = OfficialHistory(source, private, include_half_lap=study.line_relationships)
    cache = {}
    records.prefetch_original_sources(source, sorted(baseline))
    for rid, original_forecast in sorted(baseline.items()):
        _need(deadline is None or now() <= deadline, 'T15', study)
        record_stage('OFFICIAL_SOURCE_CIPHERTEXT_REPLAY_FAILED')
        payload = source.read(source.index['originals'][rid], private)
        original, _ = records.admit_original(source, payload, private, origin_client=client,
                                             packet_cache=cache, record_stage=record_stage)
        as_of = original_forecast['prediction_at']
        record_stage('OFFICIAL_PRIOR_HISTORY_REPLAY_FAILED')
        arguments = history.arguments(payload, original, as_of)
        record_stage('OFFICIAL_INPUT_PROJECTION_FAILED')
        base = order_only_future_candidate.prepare(payload, original, prediction_at=as_of,
            source_verifier=shadow._source_verifier(source, payload, private, client, cache, {}), **arguments)
        _need(base['race_id'] == rid and base['day'] == source.day and base['result_rows'] == [] and
              base['input_sha256'] == original_forecast['input_sha256'] and
              base['source_attestation_sha256'] == original_forecast['source_attestation_sha256'] and
              clock(base['cutoff_at']) == clock(original_forecast['cutoff_at']) and
              clock(base['context_as_of']) == clock(as_of), 'SOURCE_PROJECTION_CHANGED', study)
        enriched = None
        if study.line_relationships:
            record_stage('OFFICIAL_LINE_RELATIONSHIP_AUGMENT_FAILED')
            enriched = official_line_relationships.augment(base, prediction_at=as_of, **arguments)
        yield rid, base, enriched


def _top_changes(candidate, control):
    return {market: sum(control[rid][market][0]['cars'] != forecast[market][0]['cars']
                       for rid, forecast in candidate.items()) for market in ('trifectas', 'exactas')}


def _comparison_totals(arms, study):
    if study.line_relationships:
        candidate = arms['line_113']
        support = study.models.support_summary((len(row['starters']), row.get('line_relationship_support'))
                                               for row in candidate.values())
        return dict(support=support, top1_changes_vs_zero=_top_changes(candidate, arms['line_113_zero']))
    candidate = arms['third_back_predicted']
    return dict(support=dict(compared_races=len(candidate), rider_rows=sum(len(row['starters'])
                for row in candidate.values())), top1_changes_vs_uniform=_top_changes(candidate, arms['third_back_uniform']),
                top1_changes_vs_order_106=_top_changes(candidate, arms['order_106']))


def _write_cipher(destination, cipher):
    with destination.open('xb') as handle:
        handle.write(cipher)
        handle.flush()
        os.fsync(handle.fileno())
    return sha256(cipher).hexdigest()


def generate(current, *, repo, model_repo, private, public, destination, client, now, base_producer, study=_LINE):
    models_api = study.models
    arms = {arm: {} for arm in models_api.MODEL_SHA256}
    stage = 'BASE_RESTORE'
    source_stage = None

    def record_stage(value):
        nonlocal source_stage
        source_stage = value

    try:
        source, _, baseline, report = _restore_study_baseline(current, repo=repo, private=private,
            client=client, now=now, base_producer=base_producer, prospective=destination is not None, study=study)
        safe = dict(_scope(report, base_producer, study), **auxiliary._base_pins(report),
                    target_result_reads=0, provider_source_requests=0, state_writes=0, production_promoted=False)
        deadline = min(clock(row['cutoff_at']) for row in baseline.values()) - auxiliary.MARGIN
        replay_only = destination is None
        _need(replay_only or now() <= deadline, 'T15', study)
        stage = 'WEIGHT_RESTORE'
        models = models_api.load_models(model_repo, private)
        stage = 'CARD_REPLAY'
        cases = _cases(source, baseline, private=private, client=client, now=now,
                       deadline=None if replay_only else deadline, record_stage=record_stage, study=study)
        for rid, base, enriched in cases:
            if replay_only:
                # Reproduce the admitted input clock in memory; no sealed prediction is issued.
                prediction_at = base['context_as_of']
            else:
                calculated = now()
                _need(calculated <= deadline, 'T15', study)
                prediction_at = calculated.isoformat()
            stage = 'CANDIDATE_FORECAST'
            inputs = (base, enriched) if study.line_relationships else (base,)
            for arm, forecast in models_api.predict(models, *inputs, prediction_at=prediction_at).items():
                arms[arm][rid] = forecast
            stage = 'CARD_REPLAY'
        stage = 'MATCHED_DISTRIBUTIONS'
        checked = models_api.validate_arms(dict(frozen_dt_r1=baseline, **arms))
        stage = 'AUDIT_TOTALS'
        totals = _comparison_totals(checked, study)
        if replay_only:
            return dict(safe, **totals, state=f'{study.prefix}_OFFICIAL_INPUTS_AND_WEIGHTS_VERIFIED', new_forecasts=0,
                        replayed_races=len(baseline), replayed_candidate_distributions=sum(map(len, arms.values())))
    except settlement.SettlementError:
        raise
    except Exception as error:
        completed = min(map(len, arms.values()))
        raise ReplayStageError(stage, error, completed,
                               source_stage if stage == 'CARD_REPLAY' else None, study=study) from None

    frozen = now()
    _need(frozen <= deadline, 'T15', study)
    frozen_at = frozen.isoformat()
    document = dict(_scope(report, base_producer, study), **auxiliary._base_pins(report), forecasts_frozen_at=frozen_at,
        arms={arm: checked[arm] for arm in models_api.MODEL_SHA256},
        safe_report={key: safe[key] for key in auxiliary._COHORT_FIELDS})
    cipher = codec.seal_evidence(document, public, current.day, frozen_at)
    _need(now() <= deadline, 'T15', study)
    cipher_sha = _write_cipher(destination, cipher)
    _need(now() <= deadline, 'T15', study)
    return dict(safe, **totals, state=f'{study.prefix}_PROSPECTIVE_CIPHER_SAVED', forecasts_frozen_at=frozen_at,
        forecast_cipher_sha256=cipher_sha, packet_sha256=digest(document), new_forecasts=len(baseline))


def _protect_probability_scores(metrics, provenance, *, public, destination, now, study=_LINE):
    arms = {arm: dict(scores) for arm, scores in metrics['arms'].items()}
    proper = {arm: scores.pop('proper_scores') for arm, scores in arms.items()}
    day = provenance['day_jst']
    summary = dict(schema=f'DT_R1_{study.prefix}_PRIVATE_PROBABILITY_SCORE_V1', day_jst=day,
                   common_scorable=metrics['common_scorable'])
    document = dict(summary, safe_report=summary, comparison=provenance, proper_scores=proper)
    cipher = codec.seal_evidence(document, public, day, now().isoformat())
    return dict(metrics, arms=arms, probability_score_cipher_sha256=_write_cipher(destination, cipher))


def evaluate(current, *, repo, private, producer_run, client, now, base_producer, readback_run=None,
             score_output=None, public=None, study=_LINE):
    _need((readback_run is None) == (score_output is None), 'SCORE_CIPHER_OUTPUT_REQUIRED', study)
    source, races, baseline, report = _restore_study_baseline(current, repo=repo, private=private,
        client=client, now=now, base_producer=base_producer, prospective=True, study=study)
    scope = _scope(report, base_producer, study)
    document, proof = auxiliary._restore_trial(client, producer_run, private, study.models, now,
        scope=scope, saved_state=f'{study.prefix}_PROSPECTIVE_CIPHER_SAVED')
    _need({key: document[key] for key in auxiliary._BASE_FIELDS} == auxiliary._base_pins(report), 'BASE_CHANGED', study)
    earliest = min(clock(row['cutoff_at']) for row in baseline.values())
    deadline = earliest - auxiliary.MARGIN
    frozen, started = clock(document['forecasts_frozen_at']), clock(proof['producer_started_at'])
    _need(frozen <= clock(proof['server_witness_at']) <= deadline and
          all(started <= clock(row['prediction_at']) <= frozen
              for forecasts in document['arms'].values() for row in forecasts.values()), 'SERVER_T15', study)
    _need(set(document['arms']) == set(study.models.MODEL_SHA256), 'TRIAL_ARMS', study)
    arms = study.models.validate_arms(dict(frozen_dt_r1=baseline, **document['arms']))
    totals = _comparison_totals(arms, study)
    _need(all(proof.get(key) == value for key, value in totals.items()), 'SUPPORT_OR_ORDER_RECEIPT', study)
    safe = dict(scope, **auxiliary._base_pins(report), **totals, producer_run_id=producer_run,
        forecasts_frozen_at=document['forecasts_frozen_at'], server_witness_at=proof['server_witness_at'],
        forecast_cipher_sha256=proof['forecast_cipher_sha256'], packet_sha256=proof['packet_sha256'],
        provider_source_requests=0, new_forecasts=0, state_writes=0, production_promoted=False)
    observed = now()
    ready = f'{study.prefix}_PROSPECTIVE_READY_FOR_OFFICIAL_RESULTS'
    if readback_run is None:
        _need(observed <= deadline, 'INDEPENDENT_READBACK_DEADLINE', study)
        return dict(safe, state=ready, readback_verified_at=observed.isoformat(), target_result_reads=0,
                    target_result_lookups=0, common_scorable=0)
    readback = auxiliary._authenticate_independent_readback(client, readback_run, producer=proof,
        expected=safe, latest=deadline, ready_state=ready)
    _need(earliest <= now(), 'SCORE_BEFORE_FIRST_CUTOFF', study)
    settlement._prefetch_result_ciphers(current, races)
    outcomes = [settlement._result_row(current, rid, private, source.index['originals'].get(rid), now()) for rid in races]
    metrics = study.models.score(arms, outcomes)
    pending = sum(row['race_id'] in baseline and row['result_status'] not in settlement.FINAL_RESULT_STATES
                  for row in outcomes)
    provenance = dict(safe, **readback, result_archive_commit=current.head, forecast_results_pending=pending)
    protected = _protect_probability_scores(metrics, provenance, public=public, destination=score_output,
                                            now=now, study=study)
    return dict(provenance | protected, state=f'{study.prefix}_PROSPECTIVE_SCORED' if metrics['common_scorable'] else ready,
        target_result_reads=sum(bool(current.index['results'].get(rid)) for rid in races),
        target_result_lookups=len(races))


def run(*, repo, private_root, owner_public_pem, owner_private_pem, day, base_producer,
        cipher_output=None, rescore_producer=None, readback_run=None, score_output=None,
        audit=False, comparison=LINE_STUDY, result_commit=None, result_snapshot=None, now=continuation.now_utc):
    study = _study(comparison)
    trial_day = checked_day(day)
    ids = [run_id for run_id in (base_producer, rescore_producer, readback_run) if run_id is not None]
    _need(type(audit) is bool and base_producer is not None and
          all(type(run_id) is str and archive.RUN.fullmatch(run_id) for run_id in ids) and len(ids) == len(set(ids)) and
          sum((audit, cipher_output is not None, rescore_producer is not None)) == 1 and
          (readback_run is None) == (score_output is None) and
          (readback_run is None or rescore_producer is not None) and
          (result_commit is None) == (result_snapshot is None) and
          (result_commit is None or readback_run is not None), 'FIXED_TRIAL_ARGUMENTS', study)
    initial_day = checked_day(auxiliary.DAY)
    _need((audit and trial_day == initial_day or trial_day > initial_day) and
          trial_day <= now().astimezone(RACE_TIMEZONE).date(), 'DAY_SCOPE', study)
    repo, root, day, public, revision = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=day, clock=now, mode='study')
    with TemporaryDirectory(prefix='dt-r1-line-relationship-', dir=root) as folder:
        work = Path(folder)
        archive._cmd(work, 'init', '--quiet', '--template=')
        archive._cmd(work, 'remote', 'add', 'origin', f'https://github.com/{archive.REPO}.git')
        archive._cmd(work, 'config', '--local', 'remote.origin.promisor', 'true')
        archive._cmd(work, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        head = records.fetch_partial_head(work, with_ancestry=True)
        current = records.RecordStore(work, day, index_commit=result_commit or head, reuse_owner_key=True)
        if result_snapshot is not None:
            _need(official_result_snapshot(current.index, day) == result_snapshot, 'RESULT_SNAPSHOT_CHANGED', study)
        client = GitHubEvidenceClient()
        if rescore_producer is None:
            report = generate(current, repo=work, model_repo=repo, private=owner_private_pem,
                public=public, destination=cipher_output, client=client, now=now, base_producer=base_producer,
                study=study)
        else:
            report = evaluate(current, repo=work, private=owner_private_pem, producer_run=rescore_producer,
                client=client, now=now, readback_run=readback_run, base_producer=base_producer,
                score_output=score_output, public=public, study=study)
    if result_snapshot is not None:
        report['result_snapshot_sha256'] = result_snapshot
    return dict(report, reader_code_commit=revision, reader_run_id=os.environ['GITHUB_RUN_ID'])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--owner-public-pem', type=Path, required=True)
    parser.add_argument('--day', required=True)
    parser.add_argument('--base-producer', required=True)
    parser.add_argument('--cipher-output', type=Path)
    parser.add_argument('--rescore-producer')
    parser.add_argument('--readback-run')
    parser.add_argument('--score-output', type=Path)
    parser.add_argument('--result-commit')
    parser.add_argument('--result-snapshot')
    parser.add_argument('--audit', action='store_true')
    parser.add_argument('--comparison', choices=(LINE_STUDY, BACK_THIRD_STUDY), default=LINE_STUDY)
    args = parser.parse_args(argv)
    prefix, scope = (('BACK_THIRD', BACK_THIRD_SCOPE) if args.comparison == BACK_THIRD_STUDY else
                     (_LINE.prefix, _LINE.scope))
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(args), owner_private_pem=private)
    except Exception as error:
        reason = error.reason if isinstance(error, settlement.SettlementError) else f'{prefix}_RUNTIME_UNVERIFIED'
        report = dict(schema=f'DT_R1_OFFICIAL_{prefix}_PROSPECTIVE_V1', scope=scope, state=f'HOLD_OFFICIAL_{prefix}_PROSPECTIVE',
                      reason=reason, production_promoted=False)
        if isinstance(error, ReplayStageError):
            report['diagnostic'] = error.diagnostic
        print(json.dumps(report, sort_keys=True))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
