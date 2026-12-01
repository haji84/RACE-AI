"""Read-only settlement of the first DT-R1 cohort or a registered JST day.

Re-authenticate the retained first originals and independent GitHub artifacts, then
reproduce original inputs and forecasts at their recorded clocks BEFORE any
result is opened. Use the existing official result replayer. No provider GET,
video, training, wager, new authority, original replacement or state write.
"""
from collections import Counter
from contextlib import ExitStack, contextmanager
from functools import partial
from hashlib import sha256
import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from race_ai import keirin_form_fall_blind_pdca as pdca
from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_official_paired_measurement import REPLAY_CODES
from race_ai.keirin_paired_measurement import _difference_ci
from research.chatgpt_dt_r1 import back_official_shadow, future_batch_retention as batch_retention
from research.chatgpt_dt_r1.future_retention_gate import (
    FIRST_DAY as DAY, FIRST_PRODUCER as PRODUCER, FIRST_READER as READER,
    FIRST_SOURCE_PARENT as PARENT, read_legacy_first_retention)
from research.chatgpt_dt_r1.official_history import (
    ArchiveHistoryCache, HALF_LAP_POLICY, OfficialHistory, POLICY as HISTORY_POLICY)
from research.chatgpt_dt_r1.official_feature_audit import OfficialFeatureAudit
from research.chatgpt_dt_r1.official_phase_source_audit import OfficialPhaseFieldAudit
from research.chatgpt_dt_r1.pipeline import forecast_row, summarize_predictions
from research.chatgpt_dt_r1.policy import clock, digest, validate_forecast
from research.chatgpt_dt_r1.replay_forecast_diagnostics import classify_control_difference, classify_difference
from scripts import keirin_dt_r1_future_shadow as shadow
from scripts import keirin_dt_r1_future_readback as reader
from scripts import keirin_official_nationwide_continuation as continuation
from scripts.keirin_dt_r1_owner_restore import BACK_RECEIPT

SCHEMA = 'DT_R1_FIRST_FUTURE_SETTLEMENT_V1'
DAY_SCHEMA = 'DT_R1_ARCHIVED_DAY_SETTLEMENT_V1'
AUDIT_SCHEMA = 'DT_R1_ARCHIVED_DAY_FIXED_ONE_AUDIT_V1'
CODEX_PRIMARY_SCHEMA = 'DT_R1_CODEX_PRIMARY_SETTLEMENT_V1'
CODEX_PRIOR_SCHEMA = 'DT_R1_CODEX_PRIOR_PAIR_SETTLEMENT_V1'
FIRST_SCOPE = 'FIRST_PINNED_DT_ONLY_COHORT'
DAY_SCOPE = 'REGISTERED_DAY_FIRST_T15_ORIGINALS'
AUDIT_SCOPE = 'REGISTERED_DAY_FIRST_T15_FIXED_ONE_PROBABILITY'
CODEX_PRIMARY_SCOPE = 'REGISTERED_DAY_FIRST_T15_EXACT_PRIMARY_PAIR'
CODEX_PRIOR_SCOPE = 'REGISTERED_DAY_AUTHENTICATED_PRIOR_EXACT_PAIR'
EXACT_PRIMARY_POLICY = 'EXACT_PRIMARY_COLD_MARKET_HELD_V1'
PRIMARY_NUMERICS_SCHEMA = 'DT_R1_PRIMARY_NUMERICS_REPLAY_V1'
PRIMARY_NUMERICS_SCOPE = 'NOV30_AUTHENTICATED_FIRST_ORIGINALS'
PRIMARY_NUMERICS_DAY = '2026-11-30'
PRIMARY_NUMERICS_ARCHIVE = '76b02fc7524a3ded5633080801cea653d205d5a3'
PRIMARY_NUMERICS_BATCHES = {'46277892836': 7, '46292049258': 23}
PRIMARY_NUMERICS_REGISTERED = 35
PRIMARY_PROFILE_SCHEMA = 'DT_R1_PRIMARY_FIXED_PROFILE_CONFIRMATION_V1'
PRIMARY_PROFILE_BATCH = '46292049258'
PRIMARY_PROFILE_REFERENCE_RUN = '46358221357'
PRIMARY_PROFILE_PYTHON = (3, 12, 16)
CODEX_PROFILE_SETTLEMENT_SCHEMA = 'DT_R1_CODEX_FIXED_PROFILE_SETTLEMENT_V1'
CODEX_PROFILE_NATIVE_RUNTIME = dict(exp_kernel='AVX512_SKX', blas_kernel='SkylakeX', blas_threads=4)
CODEX_PROFILE_ARCHIVE = 'ac8532994626ab97487f419361f18730db74d96d'
CODEX_PROFILE_BATCHES = {'46298693629': 7, '46300633475': 23}
ORDER_PROFILE_SCHEMA = 'DT_R1_ORDER_FIXED_PROFILE_DIAGNOSIS_V1'
ORDER_PROFILE_SCOPE = 'NOV30_FIXED_106_NATIVE_EXACT_REPLAY_SAMPLE'
ORDER_PROFILE_SETTLE_SCHEMA = 'DT_R1_ORDER_FIXED_PROFILE_SETTLEMENT_V1'
ORDER_PROFILE_SETTLE_SCOPE = 'NOV30_FIXED_106_EXACT_SECOND_BATCH'
ORDER_PROFILE_ARCHIVE = '41b08da259d85094faeeced22875185d7dfff0c6'
ORDER_PROFILE_PRODUCER = '46303930955'
ORDER_PROFILE_BATCHES = {'46288235694': 7, ORDER_PROFILE_PRODUCER: 23}
PDCA_TRIFECTA_POINTS = 4
BACK_ARMS = ('back_mixture', 'direct')
FINAL_RESULT_STATES = {'VERIFIED_NORMAL', 'NON_UNIQUE_TOP3', 'OFFICIAL_REFUND', 'OFFICIAL_CANCELLED'}


class SettlementError(ValueError):
    def __init__(self, reason, diagnostic=None):
        super().__init__('DT_R1_SETTLEMENT_' + reason)
        self.reason = reason
        self.diagnostic = diagnostic


def need(ok, reason, diagnostic=None):
    if not ok:
        raise SettlementError(reason, diagnostic)


@contextmanager
def _stage(reason):
    try:
        yield
    except SettlementError:
        raise
    except Exception:
        raise SettlementError(reason) from None


def _same(a, b):
    return digest(records.wire(a)) == digest(records.wire(b))


def _back_fixed_material(shared):
    """Mask numerical evidence only, keeping every other value and member fixed."""
    pair = shared['back_study']
    if type(pair) is not dict or type(pair.get('back_leader_estimate')) is not dict or type(pair.get('arms')) is not dict:
        raise ValueError('BACK_STUDY_STRUCTURE_UNVERIFIED')
    estimate = pair['back_leader_estimate']
    if not shadow._sha(pair['feature_input_sha256']) or not shadow._sha(estimate['estimate_sha256']):
        raise ValueError('BACK_STUDY_HASH_UNVERIFIED')
    arms = {}
    for name in BACK_ARMS:
        arm = pair['arms'][name]
        if type(arm) is not dict or not shadow._sha(arm['distribution_sha256']) or any(
            type(arm[key]) is not list for key in ('trifecta_top12', 'exacta_top2')
        ):
            raise ValueError('BACK_STUDY_MARKET_UNVERIFIED')
        arms[name] = dict(arm, distribution_sha256=None, trifecta_top12=None, exacta_top2=None)
    compact = dict(pair, feature_input_sha256=None, back_leader_estimate=dict(estimate, estimate_sha256=None),
                   arms=dict(pair['arms'], **arms))
    return dict(shared, back_study=compact)


def _verify_back_pair(shared, pair, material, *, requests, recovery, counts):
    expected = material(pair)
    if _same(shared, expected):
        counts['native_exact'] += 1
        return pair
    if recovery is not None:
        try:
            numeric_fields_changed = _same(_back_fixed_material(shared), _back_fixed_material(expected))
        except (KeyError, ValueError, TypeError):
            numeric_fields_changed = False
        counts['numeric_fields_changed' if numeric_fields_changed else 'fixed_material_changed'] += 1
        if numeric_fields_changed and len(requests) == 1:
            def matches(candidate):
                try:
                    return _same(shared, material(candidate))
                except (KeyError, ValueError, TypeError):
                    return False

            recovered = recovery.recover_back_pair(requests[0], matches=matches)
            if recovered is not None and matches(recovered):
                counts['alternate_exact'] += 1
                return recovered
    raise SettlementError('BACK_STUDY_MATERIAL_CHANGED')


def _restore_prior_distribution(saved, entry, original, manifest):
    """Bind an unchanged, previously reproduced distribution to the admitted card."""
    forecast = saved['forecast']
    checked = validate_forecast(forecast)
    bindings, clocks, model = entry['bindings'], entry['clocks'], manifest['model']
    row = saved['feature_row']
    need(forecast['race_id'] == original['race_id'] and forecast['day'] == original['day_jst'] and
         forecast['cohort'] == 'prospective' and forecast['status'] == 'READY' and
         all(forecast[key] == model[key] for key in ('model_id', 'model_sha256')) and
         forecast['input_sha256'] == row['input_sha256'] == bindings['input_sha256'] and
         row['feature_input_sha256'] == bindings['feature_input_sha256'] and
         row['source_attestation_sha256'] == bindings['source_receipt_sha256'] and
         digest(saved['shared_material']) == bindings['shared_material_sha256'] and
         all(clock(forecast[key]) == clock(clocks[key]) for key in ('prediction_at', 'cutoff_at')) and
         shadow._timely(clock(forecast['prediction_at']), clocks['cutoff_at']) and
         checked['starters'] == sorted(rider['car'] for rider in original['snapshot']['riders']),
         'PRIOR_PAIR_FORECAST_BINDING')
    return forecast


def _forecast_from_original(entry, raw, manifest, source, rid, private, trained, venues, client, cache,
                            *, history_sources=None, history_controls=None, history_replay_cache=None,
                            back_trial=None, back_pairs=None, back_holds=None, feature_rows=None,
                            personal_add=None, personal_pairs=None, personal_holds=None, numerical_probe=None,
                            read_forecast_evidence=None, exact_replay=None, control_exact_replay=None,
                            back_exact_replay=None, back_numeric_diagnostics=None,
                            primary_cold_controls=None, primary_numerical_counts=None,
                            authenticated_primary_rows=None, prior_distribution=None):
    meta = source.index['originals'][rid]
    need(sha256(raw).hexdigest() == entry['cipher']['sha256'], 'FORECAST_CIPHER_CHANGED')
    with _stage('FORECAST_DECRYPT_UNVERIFIED'):
        saved = (read_forecast_evidence(raw) if read_forecast_evidence is not None
                 else codec.decrypt_evidence(raw, private))
    clocks = entry['clocks']
    summary = manifest['summary']
    need(saved['schema'] == shadow.PRIVATE_SCHEMA and saved['day_jst'] == source.day and
         saved['race_id'] == rid and saved['observed_at'] == clocks['seal_started_at'] and
         saved['reader_run_id'] == summary['reader_run_id'] and
         saved['reader_code_commit'] == summary['reader_code_commit'] and
         saved['source_archive_commit'] == source.head and
         saved['source_registry_reference'] == source.index['registry'] and
         saved['source_original_reference'] == meta and
         meta['cutoff_at'] == clocks['cutoff_at'], 'FORECAST_SOURCE_BINDING')
    with _stage('OFFICIAL_INPUT_REPLAY_UNVERIFIED'):
        payload = source.read(meta, private)
        original, _ = records.admit_original(source, payload, private, origin_client=client,
                                             packet_cache=cache)
    need(original['race_id'] == rid and original['day_jst'] == source.day and
         original['snapshot']['published_cutoff_at'] == clocks['cutoff_at'], 'SOURCE_REPLAY_CHANGED')
    if prior_distribution is not None:
        return prior_distribution(saved, entry, original, manifest)
    sealed = saved['shared_material']
    input_replay_hold = 'FEATURE_OR_SOURCE_REPLAY_CHANGED'
    need(type(sealed) is dict and digest(sealed) == entry['bindings']['shared_material_sha256'],
         input_replay_hold, 'SEALED_SHARED_MATERIAL_CHANGED')
    personal_material = sealed.get('schema') == shadow.PERSONAL_STUDY_MATERIAL_SCHEMA
    shared = sealed.get('frozen_material') if personal_material else sealed
    if personal_material:
        need(type(shared) is dict and shared.get('schema') in (shadow.PAIRED_HISTORY_MATERIAL_SCHEMA,
             shadow.BACK_STUDY_MATERIAL_SCHEMA) and 'no_history_control' in shared, 'FEATURE_MATERIAL_SCHEMA')
    # The retained comparison arms ask the same authority about this one pinned original.
    verified_source_receipts = {}
    control_rows = [] if numerical_probe is not None or exact_replay is not None else None
    # The old input clock is used ONLY to reproduce already sealed bytes.
    with _stage('FEATURE_REPLAY_UNVERIFIED'):
        material_schema = shared['schema']
        back_material = material_schema == shadow.BACK_STUDY_MATERIAL_SCHEMA
        has_history = material_schema in (shadow.HISTORY_MATERIAL_SCHEMA, shadow.PAIRED_HISTORY_MATERIAL_SCHEMA)
        has_control = material_schema == shadow.PAIRED_HISTORY_MATERIAL_SCHEMA
        if back_material:
            has_history = 'history_policy' in shared
            has_control = 'no_history_control' in shared
            need('back_study' in shared and (has_history or not has_control), 'BACK_STUDY_MATERIAL_CHANGED')
        need(back_material or has_history or material_schema == shadow.LEGACY_MATERIAL_SCHEMA,
             'FEATURE_MATERIAL_SCHEMA')
        prior = None
        if has_history:
            need(shared.get('history_policy') == HISTORY_POLICY, 'HISTORY_POLICY_CHANGED')
            history_sources = {} if history_sources is None else history_sources
            if source.head not in history_sources:
                options = {'shared_replays': history_replay_cache} if history_replay_cache is not None else {}
                history_sources[source.head] = OfficialHistory(source, private, **options)
            prior = history_sources[source.head]
        row, replay_at, proof = shadow._candidate(
            store=source, payload=payload, original=original, trained=trained,
            venues=venues, private=private, client=client, cache=cache,
            clock=lambda: clock(clocks['input_at']), official_history=prior,
            verified_source_receipts=verified_source_receipts)
        control = None
        if has_control:
            control = shadow._no_history_forecast(store=source, payload=payload, original=original,
                trained=trained, venues=venues, private=private, client=client, cache=cache,
                input_at=clocks['input_at'], prediction_started_at=clocks['prediction_started_at'],
                verified_source_receipts=verified_source_receipts, diagnostic_rows=control_rows)
    feature_row = dict(row, features=row['features'].tolist(),
                       feature_names=list(row['feature_names']))
    need(clock(replay_at) == clock(clocks['input_at']) and
         row['input_sha256'] == entry['bindings']['input_sha256'] and
         row['feature_input_sha256'] == entry['bindings']['feature_input_sha256'] and
         row['source_attestation_sha256'] == entry['bindings']['source_receipt_sha256'],
         input_replay_hold, 'INPUT_CLOCK_OR_BINDINGS_CHANGED')
    need(_same(feature_row, saved['feature_row']), input_replay_hold, 'FEATURE_ROW_CHANGED')
    expected = shadow._shared_material(row, payload, original, source, proof, control=control)
    if back_material:
        base = {key: value for key, value in shared.items() if key != 'back_study'}
        base['schema'] = expected['schema']
    else:
        base = shared
    diagnostic = None
    if not _same(base, expected):
        changed = {key for key in base.keys() | expected.keys()
                   if not _same(base.get(key), expected.get(key)) or (key in base) != (key in expected)}
        diagnostic = 'REBUILT_SHARED_MATERIAL_CHANGED'
        if changed == {'no_history_control'}:
            diagnostic = classify_control_difference(base.get('no_history_control'), expected.get('no_history_control'))
    if numerical_probe is not None and control_rows and diagnostic in (None, 'NO_HISTORY_CONTROL_MARKET_HASH_ONLY_CHANGED'):
        numerical_probe.observe(trained, control_rows[0], base['no_history_control']['markets_sha256'],
                                expected['no_history_control']['markets_sha256'])
    cold_hold = (primary_cold_controls is not None and diagnostic == 'NO_HISTORY_CONTROL_MARKET_HASH_ONLY_CHANGED'
                 and shadow._sha(base['no_history_control']['markets_sha256'])
                 and shadow._sha(expected['no_history_control']['markets_sha256']))
    if primary_numerical_counts is not None:
        if cold_hold:
            primary_numerical_counts['cold_market_hash_held'] += 1
        elif diagnostic is None:
            primary_numerical_counts['cold_absent' if control is None else 'cold_native_exact'] += 1
    control_recovery = control_exact_replay if control_exact_replay is not None else exact_replay
    if cold_hold:
        primary_cold_controls['encountered'] += 1
    elif (primary_cold_controls is None and control_recovery is not None and control_rows and
          diagnostic == 'NO_HISTORY_CONTROL_MARKET_HASH_ONLY_CHANGED'):
        def matches_control(candidate):
            try:
                return (candidate['status'] == 'READY' and candidate['model_sha256'] == shadow.MODEL_SHA and
                        _same(base, shadow._shared_material(row, payload, original, source, proof,
                                                           control=candidate)))
            except (ValueError, KeyError, TypeError):
                return False

        recovered = control_recovery.recover(trained, control_rows[0], role='no_history_control',
            prediction_started_at=clocks['prediction_started_at'], prediction_at=clocks['prediction_at'],
            matches=matches_control)
        if recovered is not None and matches_control(recovered):
            control, diagnostic = recovered, None
    if diagnostic is not None and not cold_hold:
        raise SettlementError(input_replay_hold, diagnostic)
    replay = forecast_row(trained, row, prediction_at=clocks['prediction_started_at'], full=True)
    replay.update(prediction_at=clocks['prediction_at'],
        scope='DT_ONLY_FUTURE_SHADOW_PENDING_INDEPENDENT_READBACK',
        forecast_original_independently_read_back=False, production_promoted=False)
    forecast_replay_hold = 'FROZEN_FORECAST_REPLAY_CHANGED'
    need(replay['status'] == 'READY' and replay['model_sha256'] == shadow.MODEL_SHA,
         forecast_replay_hold, 'PREDICTION_NOT_READY')
    replay = records.wire(replay)
    sealed_forecast = records.wire(saved['forecast'])
    native_exact = digest(replay) == digest(sealed_forecast)
    if not native_exact:
        failure = classify_difference(sealed_forecast, replay)
        recovered = None
        if exact_replay is not None and failure == 'SMALL_NUMERIC_DIFFERENCE':
            recovered = exact_replay.recover(trained, row, role='forecast',
                prediction_started_at=clocks['prediction_started_at'], prediction_at=clocks['prediction_at'],
                matches=lambda candidate: _same(candidate, sealed_forecast))
        need(recovered is not None and _same(recovered, sealed_forecast), forecast_replay_hold, failure)
    checked = validate_forecast(saved['forecast'])
    need(checked['starters'] == sorted(r['car'] for r in original['snapshot']['riders']),
         'FORECAST_ROSTER_CHANGED')
    if authenticated_primary_rows is not None:
        authenticated_primary_rows[rid] = row
    if primary_numerical_counts is not None:
        primary_numerical_counts['native_exact' if native_exact else 'alternate_exact'] += 1
    if primary_cold_controls is not None:
        # Only the full exact primary forecast is admitted in these scopes.
        if cold_hold:
            primary_cold_controls['primary_replayed'] += 1
        else:
            primary_cold_controls['control_absent' if control is None else 'control_exact'] += 1
        return saved['forecast']
    if personal_add is not None:
        personal_add(payload=payload, original=original, baseline=row, prior=prior, prediction_at=replay_at)
    if feature_rows is not None:
        feature_rows[rid] = (row, original)
    if control is not None and history_controls is not None:
        history_controls[rid] = dict(control, prediction_at=clocks['prediction_at'])
    if back_material:
        try:
            with _stage('BACK_STUDY_RESTORE_UNVERIFIED'):
                need(callable(back_trial), 'BACK_STUDY_RESTORE_UNVERIFIED')
                restored = back_trial()
            with _stage('BACK_STUDY_REPLAY_UNVERIFIED'):
                requests = []
                if back_exact_replay is not None:
                    restored = partial(restored, prepare_replay=requests.append)
                pair = shadow._back_study_pair(restored, store=source, payload=payload, original=original,
                    private=private, client=client, cache=cache, input_at=clocks['input_at'],
                    official_history=prior, verified_source_receipts=verified_source_receipts)
                def material(candidate):
                    return shadow._shared_material(row, payload, original, source, proof,
                                                   control=control, back_study=candidate)

                counts = (Counter() if back_numeric_diagnostics is None else
                          back_numeric_diagnostics['primary_native' if native_exact else 'primary_alternate'])
                pair = _verify_back_pair(shared, pair, material, requests=requests,
                                         recovery=back_exact_replay, counts=counts)
                if back_pairs is not None:
                    arms = {name: dict(race_id=rid, day=source.day, status='READY',
                        input_sha256=row['input_sha256'], trifectas=pair['arms'][name]['trifectas'],
                        exactas=pair['arms'][name]['exactas']) for name in BACK_ARMS}
                    # The exact probability vector must reproduce the pre-cutoff commitment above.
                    lead = min(pair['back_leader_estimate']['probabilities'],
                               key=lambda rider: (-rider['probability'], rider['car']))
                    arms['back_mixture']['back_leader_top1'] = lead['car']
                    back_pairs[rid] = arms
        except SettlementError as error:
            if back_holds is not None:
                back_holds[rid] = error.reason if error.reason in (
                    'BACK_STUDY_RESTORE_UNVERIFIED', 'BACK_STUDY_MATERIAL_CHANGED') else 'BACK_STUDY_REPLAY_UNVERIFIED'
    if personal_material:
        try:
            with _stage('PERSONAL_STUDY_REPLAY_UNVERIFIED'):
                trial, hold = shadow.personal_trial(trained=trained, venues=venues, payload=payload,
                    original=original, baseline=row, prior=prior, prediction_at=clocks['input_at'])
                need(trial is not None and hold is None, 'PERSONAL_STUDY_REPLAY_UNVERIFIED')
                expected = shadow._personal_study_material(trial, row, trained, clocks['prediction_at'])
                need(set(sealed) == {'schema', 'frozen_material', 'personal_history_trial'} and
                     _same(sealed['personal_history_trial'], expected), 'PERSONAL_STUDY_MATERIAL_CHANGED')
                if personal_pairs is not None:
                    personal_pairs[rid] = dict(trial['forecast'], used_finishes=trial['used_finishes'])
        except SettlementError as error:
            if personal_holds is not None:
                personal_holds[rid] = error.reason
    return saved['forecast']


def _prefetch_result_ciphers(store, race_ids):
    folder = f'{records.ROOT}/{store.day}'
    versions = (store.index['results'].get(rid) for rid in race_ids)
    paths = {f"{folder}/{revisions[-1]['evidence_sha256']}.sealed.json"
             for revisions in versions if revisions}
    try:
        archive.prefetch_pinned_blobs(store.repo, store.head, paths, (folder,))
    except archive.GitCipherArchiveError:
        # A cache warmup failure leaves each result to the existing verified reader.
        pass


def _result_row(result_store, rid, private, original_meta, now, *, phase_fields=None,
                include_probability_evidence=False, include_trifecta_payment=False, include_exacta_payment=False):
    row = dict(race_id=rid, day=result_store.day)
    current = result_store.index['originals'].get(rid)
    if current is None:
        return dict(row, result_status='NO_SAVED_OFFICIAL_ORIGINAL')
    versions = result_store.index['results'].get(rid, [])
    if not versions:
        return dict(row, result_status='MISSING_SAVED_RESULT')
    # An invalid latest revision must not cause silent fallback to an old one.
    meta = versions[-1]
    try:
        need(original_meta is None or current == original_meta, 'RESULT_ORIGINAL_CHANGED')
        with _stage('RESULT_REVISION_ORDER_UNVERIFIED'):
            clocks = [clock(revision['observed_at']) for revision in versions]
            need(all(earlier < later for earlier, later in zip(clocks, clocks[1:])),
                 'RESULT_REVISION_ORDER_UNVERIFIED')
        try:
            _, scored, final_capture = records._replay_saved_result(result_store, current, meta, private)
        except Exception as error:
            reason = REPLAY_CODES.get(str(error), 'OFFICIAL_RESULT_REPLAY_FAILED')
            raise SettlementError(reason) from None
        final = scored['official_result']
        cutoff = clock(current['cutoff_at'])
        observed = clock(final['observed_at'])
        cancelled = final['status'] == 'CANCELLED' and final['refund_status'] == 'FULL'
        need(final['race_id'] == rid and
             clock(final['official_cutoff_at']) == cutoff and
             observed <= clock(meta['observed_at']) <= now and (cancelled or cutoff < observed),
             'RESULT_CLOCK_OR_AUTHORITY')
        if cancelled:
            return dict(row, result_status='OFFICIAL_CANCELLED')
        if final['refund_status'] != 'NONE':
            return dict(row, result_status='OFFICIAL_REFUND')
        need(final['status'] == 'FINAL_NORMAL', 'RESULT_STATUS_UNSUPPORTED')
        triples = final['winning_triples']
        if len(triples) != 1:
            return dict(row, result_status='NON_UNIQUE_TOP3')
        top = triples[0]
        cars = {r['car'] for r in final['starters']}
        need(type(top) is list and len(top) == len(set(top)) == 3 and
             all(type(c) is int and c in cars for c in top), 'RESULT_TOP3_INVALID')
        back_leader = None
        if phase_fields is not None:
            raw_result = final_capture.get('raw_result') if isinstance(final_capture, dict) else None
            try:
                back_leader = phase_fields.add(raw_result, final)
            except Exception:
                # Keep the authenticated scoring row and account for skipped audit rows in the day summary.
                pass
        outcome = dict(row, result_status='VERIFIED_NORMAL', top3=top)
        if include_probability_evidence:
            outcome['probability_evidence'] = dict(result_at=meta['observed_at'],
                                                   official_result_observed_at=final['observed_at'],
                                                   cipher_sha256=meta['cipher_sha256'])
        if include_trifecta_payment and final.get('monetary_comparison_eligible') is True:
            outcome['trifecta_payouts_100yen'] = pdca._result(final, cars, rid)
        if include_exacta_payment:
            from race_ai.keirin_official_exacta_evidence import observe

            raw_result = final_capture.get('raw_result') if isinstance(final_capture, dict) else None
            outcome['exacta_evidence'] = observe(raw_result, final)
        if type(back_leader) is int and back_leader in cars:
            outcome['back_leader_car'] = back_leader
        return outcome
    except SettlementError as error:
        return dict(row, result_status='RESULT_REPLAY_UNVERIFIED', result_hold_reason=error.reason)
    except Exception:
        return dict(row, result_status='RESULT_REPLAY_UNVERIFIED',
                    result_hold_reason='OFFICIAL_RESULT_REPLAY_FAILED')


def _placing_pdca(rid, forecast, outcome, entry):
    """Feed the existing classifier with already authenticated in-memory originals."""
    top = sorted(forecast['trifectas'], key=lambda t: (-t['probability'], t['cars']))
    frozen = dict(race_id=rid, scope='registered', flow={},
        sealed_at=entry['clocks']['seal_started_at'], cutoff_at=entry['clocks']['cutoff_at'],
        tickets=[t['cars'] for t in top[:PDCA_TRIFECTA_POINTS]])
    official = dict(race_id=rid, winning_triples=[outcome['top3']])
    # The loaders have authenticated the frozen forecast and official result.
    # Those attestations apply only to these derived objects. This cohort did
    # not seal flow forecasts, so the classifier receives no flow observations.
    starters = sorted(rider['car'] for rider in forecast['riders'])
    return pdca.compare_race_development(race_id=rid, starters=starters,
        forecast=frozen, order=official, observations=[],
        verify_forecast=lambda value: value is frozen,
        verify_order=lambda value: value is official,
        verify_observation=lambda _: False)


def _fixed_point_hits(forecasts, results, error):
    score = summarize_predictions(forecasts, results)
    need(score['predicted_evaluable'] == len(results), error)
    return {market: {k: cell['hits'] for k, cell in score[market].items()} for market in ('trifecta', 'exacta')}


def _paired_one_point(results, *, baseline, baseline_forecasts, comparison, comparison_forecasts):
    """Measure the same official outcomes after both arms pass the fixed-point scorer."""
    count = len(results)
    report = dict(baseline=baseline, comparison=comparison,
                  interval_scope='EXPLORATORY_NOMINAL_WILSON_RACES_UNCLUSTERED')
    for market, width in (('trifecta', 3), ('exacta', 2)):
        gained = lost = 0
        for row in results:
            rid = row['race_id']
            target = tuple(row['top3'][:width])
            hits = []
            for forecasts in (baseline_forecasts, comparison_forecasts):
                first = min(forecasts[rid][market + 's'], key=lambda ticket: (-ticket['probability'], ticket['cars']))
                hits.append(tuple(first['cars']) == target)
            baseline_hit, comparison_hit = hits
            gained += comparison_hit and not baseline_hit
            lost += baseline_hit and not comparison_hit
        report[market] = dict(paired_races=count, difference=(gained - lost) / count if count else None,
                              difference_ci95=_difference_ci(gained, lost, count))
    return report


def _score_back_pairs(admitted, outcomes, back_pairs, back_holds, *, day_closed=False):
    paired_races = admitted.keys() & back_pairs.keys()
    held_races = admitted.keys() & back_holds.keys()
    need(not paired_races & held_races, 'BACK_STUDY_PAIR_PARTITION')
    if not paired_races and not held_races:
        return None
    paired_outcomes = [r for r in outcomes if r['race_id'] in paired_races]
    paired_rows = [r for r in paired_outcomes if r['result_status'] == 'VERIFIED_NORMAL']
    observed_back_rows = [r for r in paired_rows if 'back_leader_car' in r]
    back_predictions = [(r['back_leader_car'], back_pairs[r['race_id']]['back_mixture'].get('back_leader_top1'))
                        for r in observed_back_rows]
    back_evaluable = [(observed, predicted) for observed, predicted in back_predictions if predicted is not None]
    hits = sum(observed == predicted for observed, predicted in back_evaluable)
    # Do not publish incremental or degenerate matches with public B labels.
    publish_hits = (day_closed and not held_races and len(paired_outcomes) == len(paired_races) and
                    all(row['result_status'] in FINAL_RESULT_STATES for row in paired_outcomes) and
                    min(hits, len(back_evaluable) - hits) >= 2)
    summary = dict(registered_day=len(outcomes), retained_pairs=len(paired_races),
                   official_scorable_pairs=len(paired_rows), back_leader_observations=len(observed_back_rows),
                   back_leader_top1=dict(evaluable=len(back_evaluable),
                                         hits=hits if publish_hits else None),
                   replay_holds=dict(Counter(back_holds[rid] for rid in held_races)))
    arms = {name: {rid: back_pairs[rid][name] for rid in sorted(paired_races)} for name in BACK_ARMS}
    for name, forecasts in arms.items():
        summary[name] = _fixed_point_hits(list(forecasts.values()), paired_rows, 'BACK_STUDY_PAIR_DENOMINATOR')
    summary['paired_one_point'] = _paired_one_point(paired_rows, baseline='direct', baseline_forecasts=arms['direct'],
        comparison='back_mixture', comparison_forecasts=arms['back_mixture'])
    return summary


def _score_personal_pairs(admitted, outcomes, personal_pairs, personal_holds):
    paired_races = sorted(admitted.keys() & personal_pairs.keys())
    held_races = admitted.keys() & personal_holds.keys()
    need(not set(paired_races) & held_races, 'PERSONAL_STUDY_PAIR_PARTITION')
    if not paired_races and not held_races:
        return None
    paired = [r for r in outcomes if r['race_id'] in personal_pairs and r['race_id'] in admitted]
    scorable = [r for r in paired if r['result_status'] == 'VERIFIED_NORMAL']
    error = 'PERSONAL_STUDY_PAIR_DENOMINATOR'
    return dict(policy=shadow.PERSONAL_HISTORY_POLICY, prospectively_sealed=True,
        registered_day=len(outcomes), sealed_trials=len(paired_races) + len(held_races),
        retained_pairs=len(paired_races), official_scorable_pairs=len(scorable),
        pair_result_states=dict(Counter(r['result_status'] for r in paired)),
        replay_holds=dict(Counter(personal_holds[rid] for rid in held_races)),
        official_prior_personal_finish_exposures=sum(personal_pairs[rid]['used_finishes'] for rid in paired_races),
        archive_seven=_fixed_point_hits([admitted[rid] for rid in paired_races], scorable, error),
        seven_and_personal_days_8_to_30=_fixed_point_hits([personal_pairs[rid] for rid in paired_races], scorable, error),
        paired_one_point=_paired_one_point(scorable, baseline='archive_seven', baseline_forecasts=admitted,
            comparison='seven_and_personal_days_8_to_30', comparison_forecasts=personal_pairs))


def _score_codex_pair(admitted, outcomes, codex, same_source, retained, holds, *,
                      replay_diagnostics=None, exact_probability_replay=None):
    comparable = admitted.keys() & codex.keys() & same_source
    registered = [dict(row, input_sha256=codex[row['race_id']]['input_sha256']) if row['race_id'] in codex else row
                  for row in outcomes]
    common = [row for row in outcomes if row['race_id'] in comparable]
    scorable = [row for row in common if row['result_status'] == 'VERIFIED_NORMAL']
    codex_total = summarize_predictions(list(codex.values()), registered)
    del codex_total['proper_scores']
    need(len(codex) + sum(holds.values()) == retained, 'CODEX_RETAINED_PARTITION')
    report = dict(registered_day=len(outcomes), codex_independently_timed=retained, codex_replayed=len(codex),
        dt_r1_replayed=len(admitted), same_source_originals=len(comparable), official_scorable_pairs=len(scorable),
        common_result_states=dict(Counter(row['result_status'] for row in common)), replay_holds=holds,
        replay_diagnostics=replay_diagnostics or {},
        codex_all_targets=codex_total, formal_three_way_races=0,
        common={name: _fixed_point_hits([forecasts[rid] for rid in sorted(comparable)], scorable,
                                         'CODEX_COMMON_RESULT_DENOMINATOR')
                for name, forecasts in (('dt_r1', admitted), ('codex', codex))},
        paired_one_point=_paired_one_point(scorable, baseline='codex', baseline_forecasts=codex,
            comparison='dt_r1', comparison_forecasts=admitted))
    if exact_probability_replay is not None:
        report['exact_probability_replay'] = exact_probability_replay
    return report


def _replay_registered(race_ids, day, entries, eligible, reader_holds, forecast_loader):
    need(len(race_ids) == len(set(race_ids)), 'DUPLICATE_REGISTRY')
    slots = {shadow.slot(day, rid): rid for rid in race_ids}
    by_slot = {e['slot_sha256']: e for e in entries}
    need(len(slots) == len(entries) == len(by_slot) and set(by_slot) == set(slots) and
         len(eligible) == len(set(eligible)) and set(eligible) <= set(slots) and
         all(by_slot[s]['state'] == shadow.READY for s in eligible), 'REGISTRY_SLOT_MISMATCH')
    eligible_slots = set(eligible)
    ready_slots = {s for s, e in by_slot.items() if e['state'] == shadow.READY}
    late_slots = {s for s, reason in reader_holds.items() if reason == 'SERVER_READBACK_AFTER_T15'}
    need(ready_slots - eligible_slots == late_slots and not eligible_slots & late_slots,
         'READER_SLOT_PARTITION')
    holds = Counter(e['reason'] for e in entries if e['state'] == 'HOLD')
    diagnostics = Counter()
    if late_slots:
        holds['SERVER_READBACK_AFTER_T15'] = len(late_slots)
    admitted = {}
    for s in eligible:
        rid = slots[s]
        try:
            f = forecast_loader(by_slot[s], rid)
            need(f['race_id'] == rid and f['day'] == day and
                 f['status'] == 'READY' and f['model_sha256'] == shadow.MODEL_SHA,
                 'FORECAST_IDENTITY')
            admitted[rid] = f
        except SettlementError as error:
            holds[error.reason] += 1
            if error.diagnostic is not None:
                diagnostics[error.diagnostic] += 1
        except Exception:
            holds['FORECAST_REPLAY_UNVERIFIED'] += 1
    need(len(admitted) + sum(holds.values()) == len(race_ids), 'FORECAST_COUNT_PARTITION')
    return by_slot, admitted, holds, diagnostics


def _score_registered(race_ids, day, entries, eligible, reader_holds, forecast_loader, result_loader,
                      *, history_controls=None, back_pairs=None, back_holds=None, personal_report=None,
                      personal_pairs=None, personal_holds=None, codex_report=None, prefetch_results=None,
                      back_day_closed=False, probability_audit=None):
    """Reverify all admitted forecast originals before opening any outcome."""
    replayed = _replay_registered(race_ids, day, entries, eligible, reader_holds, forecast_loader)
    return _score_replayed_registered(race_ids, day, eligible, replayed, result_loader,
        history_controls=history_controls, back_pairs=back_pairs, back_holds=back_holds,
        personal_report=personal_report, personal_pairs=personal_pairs, personal_holds=personal_holds,
        codex_report=codex_report, prefetch_results=prefetch_results, back_day_closed=back_day_closed,
        probability_audit=probability_audit)


def _score_replayed_registered(race_ids, day, eligible, replayed, result_loader, *, history_controls=None,
                               back_pairs=None, back_holds=None, personal_report=None, personal_pairs=None,
                               personal_holds=None, codex_report=None, prefetch_results=None,
                               back_day_closed=False, probability_audit=None, collect_placing=True):
    by_slot, admitted, holds, diagnostics = replayed
    if prefetch_results is not None:
        prefetch_results()
    outcomes, development = [], []
    for rid in race_ids:
        row = result_loader(rid)
        need(row['race_id'] == rid and row['day'] == day, 'RESULT_IDENTITY')
        if rid in admitted:
            row = dict(row, input_sha256=admitted[rid]['input_sha256'])
            if collect_placing and row['result_status'] == 'VERIFIED_NORMAL':
                development.append(_placing_pdca(rid, admitted[rid], row,
                                                  by_slot[shadow.slot(day, rid)]))
        outcomes.append(row)
    metrics = summarize_predictions(list(admitted.values()), outcomes)
    # A running series of exact probability means would disclose a private
    # outcome probability whenever a single newly verified result is added.
    del metrics['proper_scores']
    if probability_audit is not None:
        with _stage('FIXED_ONE_PROBABILITY_EVIDENCE_UNVERIFIED'):
            original_ciphers = {rid: by_slot[shadow.slot(day, rid)]['cipher']['sha256'] for rid in admitted}
            audit_receipt = probability_audit(admitted, outcomes, original_ciphers)
            need(audit_receipt['scored_races'] == metrics['predicted_evaluable'], 'PROBABILITY_AUDIT_DENOMINATOR')
    paired_races = set(admitted).intersection(history_controls or {})
    if paired_races:
        paired_rows = [row for row in outcomes if row['race_id'] in paired_races]
        paired = {}
        for name, forecasts in (('official_history', admitted), ('no_history', history_controls)):
            paired[name] = summarize_predictions([forecasts[rid] for rid in sorted(paired_races)], paired_rows)
            del paired[name]['proper_scores']
        scorable = [row for row in paired_rows if row['result_status'] == 'VERIFIED_NORMAL']
        need(paired['official_history']['predicted_evaluable'] == paired['no_history']['predicted_evaluable'] == len(scorable),
             'HISTORY_PAIR_DENOMINATOR')
        metrics['paired_history'] = dict(policy=shadow.HISTORY_CONTROL_POLICY,
            registered_day=len(race_ids), retained_pairs=len(paired_races), **paired,
            paired_one_point=_paired_one_point(scorable, baseline='no_history', baseline_forecasts=history_controls,
                comparison='official_history', comparison_forecasts=admitted))
    paired_back = _score_back_pairs(admitted, outcomes, back_pairs or {}, back_holds or {},
                                    day_closed=back_day_closed and len(admitted) == len(eligible))
    if paired_back is not None:
        metrics['paired_back'] = paired_back
    try:
        paired_personal = _score_personal_pairs(admitted, outcomes, personal_pairs or {}, personal_holds or {})
        if paired_personal is not None:
            metrics['paired_personal_history'] = paired_personal
    except Exception:
        metrics['paired_personal_history'] = dict(state='HOLD_PERSONAL_STUDY_SCORING_UNVERIFIED')
    if personal_report is not None:
        try:
            metrics['personal_history_study'] = personal_report(admitted, outcomes)
        except Exception:
            metrics['personal_history_study'] = dict(state='HOLD_PROFILE_STUDY_SCORING_UNVERIFIED',
                                                      prospectively_sealed=False)
    if codex_report is not None:
        try:
            metrics['paired_codex'] = codex_report(admitted, outcomes)
        except Exception:
            metrics['paired_codex'] = dict(state='HOLD_CODEX_PAIR_SCORING_UNVERIFIED', formal_three_way_races=0)
    result = dict(registered_races=len(race_ids), independently_timed_candidates=len(eligible),
                owner_originals_replayed=len(admitted), forecast_holds=dict(holds),
                forecast_replay_diagnostics=dict(diagnostics),
                result_states=dict(Counter(row['result_status'] for row in outcomes)),
                result_replay_holds=dict(Counter(row['result_hold_reason'] for row in outcomes
                                                 if 'result_hold_reason' in row)),
                pdca=dict(fixed_trifecta_points=PDCA_TRIFECTA_POINTS,
                          placing_checked=sum(d['placing']['formal'] for d in development),
                          flow_checked=sum(d['flow']['state'] in ('match', 'different') for d in development),
                          grade_counts=dict(Counter(d['grade'] for d in development if d['grade']))),
                metrics=metrics)
    if probability_audit is not None:
        result['fixed_one_probability_audit'] = audit_receipt
    return result


def _load_registry(store, private, manifest=None):
    meta = store.index['registry']
    need(meta is not None, 'SAVED_REGISTRY_MISSING')
    registry = records.replay_registry(store.read(meta, private))
    need(registry['event_day'] == store.day, 'REGISTRY_DAY')
    if manifest is not None:
        need({k: meta[k] for k in ('cipher_sha256', 'evidence_sha256')} == manifest['registry'],
             'REGISTRY_PIN')
        slots = {shadow.slot(store.day, rid) for rid in registry['registered_race_ids']}
        entries = manifest['entries']
        need(len(slots) == len(entries) and slots == {entry['slot_sha256'] for entry in entries},
             'REGISTRY_SLOT_MISMATCH')
    return registry


def _same_codex_peer(codex, dt):
    manifest = dt['manifest']
    peer = codex['manifest']['summary']
    return (peer['dt_producer_run_id'] == manifest['summary']['reader_run_id'] and
            peer['dt_manifest_sha256'] == sha256(codec._canonical(manifest)).hexdigest() and
            codex['entry']['bindings']['input_sha256'] == dt['entry']['bindings']['input_sha256'] and
            clock(codex['entry']['clocks']['cutoff_at']) == clock(dt['entry']['clocks']['cutoff_at']))


def _prepare_codex_pair(*, work, current, private, repo, client, slots, dt_selected, loaded, packet_cache,
                        read_forecast_evidence=None, require_fixed_cohort=False, probability_recovery=None,
                        prior_distribution=None):
    from research.chatgpt_dt_r1 import codex_future_candidate
    from scripts.keirin_codex_future_pair_replay import CodexReplayError, replay_codex_original

    model = codex_future_candidate.model_identity()
    with _stage('CODEX_RETENTION_AUTHENTICATION_FAILED'):
        retained = batch_retention.read_retained_forecasts(work, current.head, current.day, model['model_sha256'],
            slots, authenticate_batch=partial(reader.verify_saved_batch, client=client, codex=True),
            verify_registry=True, prefetch_blobs=True)
    if require_fixed_cohort:
        sizes = Counter(record['manifest']['summary']['reader_run_id'] for record in retained.values())
        need(set(retained) == set(dt_selected) and sizes == CODEX_PROFILE_BATCHES, 'CODEX_PROFILE_COHORT_CHANGED')
    if prior_distribution is not None:
        need(set(retained) == set(dt_selected), 'PRIOR_PAIR_CODEX_COHORT_CHANGED')
    trained = None
    if retained and prior_distribution is None:
        with _stage('CODEX_FROZEN_MODEL_UNVERIFIED'):
            trained = codex_future_candidate.load_frozen(repo, private, current.day)
    forecasts, compatible, holds, checked = {}, set(), Counter(), set()
    diagnostics = Counter()
    ordered_slots = retained
    replay_options = dict(read_forecast_evidence=read_forecast_evidence)
    if prior_distribution is not None:
        replay_options['prior_distribution'] = prior_distribution
    if probability_recovery is not None:
        replay_options['probability_recovery'] = probability_recovery
        if probability_recovery.profile_available:
            ordered_slots = sorted(retained, key=lambda slot: (
                clock(retained[slot]['entry']['clocks']['cutoff_at']), slot))
    for slot in ordered_slots:
        record = retained[slot]
        rid, manifest = slots[slot], record['manifest']
        info = manifest['summary']
        try:
            commit, run = info['source_archive_commit'], info['reader_run_id']
            if commit not in loaded:
                loaded[commit] = records.RecordStore(work, current.day, index_commit=commit, reuse_owner_key=True)
            source = loaded[commit]
            if run not in checked:
                registry = _load_registry(source, private, manifest)
                need(all(shadow.slot(source.day, item) in slots for item in registry['registered_race_ids']),
                     'CODEX_REGISTRY_LINEAGE')
                checked.add(run)
            need(source.index['originals'][rid] == current.index['originals'].get(rid), 'CODEX_SOURCE_ORIGINAL_CHANGED')
            raw = archive.read_blob_bytes(work, current.head, record['cipher_path'],
                                         max_bytes=batch_retention.MAX_ARCHIVE_BYTES + 1)
            forecast = replay_codex_original(record['entry'], raw, manifest, source, rid, private,
                                             trained, client, packet_cache, **replay_options)
            need(forecast['race_id'] == rid and forecast['day'] == current.day and forecast['status'] == 'READY' and
                 all(forecast[key] == model[key] for key in ('model_id', 'model_sha256')), 'CODEX_FORECAST_IDENTITY')
            if slot in dt_selected and _same_codex_peer(record, dt_selected[slot]):
                if require_fixed_cohort or prior_distribution is not None:
                    need(commit == dt_selected[slot]['manifest']['summary']['source_archive_commit'],
                         'CODEX_PROFILE_SOURCE_ARCHIVE_CHANGED')
                compatible.add(rid)
            forecasts[rid] = forecast
        except (SettlementError, CodexReplayError) as error:
            holds[error.reason] += 1
            if error.diagnostic is not None:
                diagnostics[error.diagnostic] += 1
        except Exception:
            holds['CODEX_ORIGINAL_REPLAY_UNVERIFIED'] += 1
    if require_fixed_cohort or prior_distribution is not None:
        need(len(compatible) == len(forecasts) == len(retained), 'CODEX_PROFILE_PEER_REPLAY_UNVERIFIED')
    return partial(_score_codex_pair, codex=forecasts, same_source=compatible, retained=len(retained),
                   holds=dict(holds), replay_diagnostics=dict(diagnostics),
                   exact_probability_replay=probability_recovery.report() if probability_recovery is not None else None)


def _score_archived_day(work, current, private, trained, venues, client, now, legacy, *, back_trial=None,
                        feature_audit=None, personal_study=None, codex_repo=None, progress=None,
                        phase_fields=None, exact_replay=None, probability_audit=None, control_exact_replay=None,
                        back_exact_replay=None,
                        probability_cold_controls=None, codex_primary_controls=None, diagnose_primary_numerics=False,
                        confirm_primary_profile=False, profile_result_store=None, profile_codex_store=None,
                        prior_pair_proof=None):
    prior_distribution = _restore_prior_distribution if prior_pair_proof is not None else None
    profile_pair = profile_result_store is not None
    need(prior_pair_proof is None or (codex_repo is not None and not any((legacy, profile_pair,
         diagnose_primary_numerics, exact_replay, back_trial, feature_audit, phase_fields, personal_study,
         probability_audit, codex_primary_controls))), 'PRIOR_PAIR_SETTLEMENT_SCOPE')
    need((profile_codex_store is not None) == profile_pair and
         (not profile_pair or (confirm_primary_profile and codex_repo is not None)), 'PRIMARY_PROFILE_PAIR_SCOPE')
    need(not confirm_primary_profile or diagnose_primary_numerics, 'PRIMARY_PROFILE_CONFIRMATION_REPLAY_ONLY')
    need(probability_cold_controls is None or probability_audit is not None,
         'PROBABILITY_PRIMARY_ONLY_REQUIRES_PINNED_AUDIT')
    need(codex_primary_controls is None or (codex_repo is not None and probability_audit is None),
         'CODEX_PRIMARY_ONLY_REQUIRES_PAIR_SETTLEMENT')
    need(control_exact_replay is None or (
         exact_replay is not None and control_exact_replay is not exact_replay and
         probability_cold_controls is None and codex_primary_controls is None and not diagnose_primary_numerics),
         'HISTORY_CONTROL_RECOVERY_SCOPE')
    need(back_exact_replay is None or (control_exact_replay is not None and
         back_exact_replay is not exact_replay and back_exact_replay is not control_exact_replay and back_trial is not None),
         'BACK_STUDY_RECOVERY_SCOPE')
    need(not diagnose_primary_numerics or (exact_replay is not None and all(option is None for option in
         (back_trial, feature_audit, personal_study, phase_fields, probability_audit,
          probability_cold_controls, codex_primary_controls)) and (codex_repo is None or profile_pair)),
         'PRIMARY_NUMERICS_REPLAY_ONLY')
    day = current.day
    with _stage('REGISTRY_REPLAY_UNVERIFIED'):
        registry = _load_registry(current, private)
        races = registry['registered_race_ids']
        slots = {shadow.slot(day, rid): rid for rid in races}
        race_set = set(races)
    with _stage('RETENTION_AUTHENTICATION_FAILED'):
        additional = batch_retention.read_retained_forecasts(work, current.head, day, shadow.MODEL_SHA, slots,
            authenticate_batch=partial(reader.verify_saved_batch, client=client), verify_registry=True,
            prefetch_blobs=True)
    selected, legacy_late = {}, {}
    if legacy:
        verified, origin = legacy
        manifest = verified['manifest']
        eligible = set(origin['eligible_slots'])
        need(not eligible.intersection(additional), 'DUPLICATE_FIRST_SLOT')
        need(eligible <= slots.keys(), 'REGISTRY_LINEAGE')
        selected = {entry['slot_sha256']: dict(entry=entry, manifest=manifest, cipher_path=None)
                    for entry in manifest['entries'] if entry['slot_sha256'] in eligible}
        legacy_late = origin['held_slots']
    legacy_count = len(selected)
    selected.update(additional)
    if prior_pair_proof is not None:
        need(len(selected) == prior_pair_proof['independently_replayed_pairs'] == 40 and len(races) == 59,
             'PRIOR_PAIR_COHORT_CHANGED')
    if diagnose_primary_numerics:
        batch_sizes = Counter(item['manifest']['summary']['reader_run_id'] for item in selected.values())
        need(day == PRIMARY_NUMERICS_DAY and current.head == PRIMARY_NUMERICS_ARCHIVE and not legacy and
             len(races) == PRIMARY_NUMERICS_REGISTERED and batch_sizes == PRIMARY_NUMERICS_BATCHES,
             'PRIMARY_NUMERICS_COHORT_CHANGED')
        need(not current.index['results'], 'PRIMARY_NUMERICS_TARGET_RESULTS_PRESENT')
        if profile_pair:
            need(profile_result_store.day == profile_codex_store.day == day and
                 profile_result_store.repo == profile_codex_store.repo == current.repo and
                 profile_codex_store.head == CODEX_PROFILE_ARCHIVE and not profile_codex_store.index['results'],
                 'PRIMARY_PROFILE_PAIR_ARCHIVE_CHANGED')
    sources, loaded = {}, {}
    with _stage('REGISTRY_REPLAY_UNVERIFIED'):
        for candidate in selected.values():
            manifest = candidate['manifest']
            summary = manifest['summary']
            run, commit = summary['reader_run_id'], summary['source_archive_commit']
            if run not in sources:
                if commit not in loaded:
                    loaded[commit] = records.RecordStore(work, day, index_commit=commit, reuse_owner_key=True)
                source = loaded[commit]
                if diagnose_primary_numerics:
                    need(not source.index['results'], 'PRIMARY_NUMERICS_TARGET_RESULTS_PRESENT')
                original_registry = _load_registry(source, private, manifest)
                need(set(original_registry['registered_race_ids']) <= race_set, 'REGISTRY_LINEAGE')
                sources[run] = source
    if progress is not None:
        progress('OFFICIAL_INPUT_PREFETCH_STARTED')
    prefetch = records.prefetch_original_sources(current, races)
    if progress is not None:
        progress('OFFICIAL_INPUT_PREFETCH_' + prefetch)
    entries, pinned_originals = [], {}
    cache, history_sources, history_controls, back_pairs, back_holds = {}, {}, {}, {}, {}
    history_replay_cache = ArchiveHistoryCache(current.repo, private)
    personal_pairs, personal_holds = {}, {}
    read_forecast_evidence = codec.verified_evidence_reader(private)
    replay_options = {'exact_replay': exact_replay} if exact_replay is not None else {}
    if prior_distribution is not None:
        replay_options['prior_distribution'] = prior_distribution
    if control_exact_replay is not None:
        replay_options['control_exact_replay'] = control_exact_replay
    back_numeric_diagnostics = None
    if back_exact_replay is not None:
        back_numeric_diagnostics = {'primary_native': Counter(), 'primary_alternate': Counter()}
        replay_options.update(back_exact_replay=back_exact_replay, back_numeric_diagnostics=back_numeric_diagnostics)
    primary_controls = codex_primary_controls if codex_primary_controls is not None else probability_cold_controls
    numerical_counts = Counter() if diagnose_primary_numerics else None
    if diagnose_primary_numerics:
        primary_controls = Counter()
        replay_options['primary_numerical_counts'] = numerical_counts
    if primary_controls is not None:
        replay_options['primary_cold_controls'] = primary_controls
    codex_report = None
    if codex_repo is not None and not profile_pair:
        try:
            probability_recovery = None
            if codex_primary_controls is not None:
                from research.chatgpt_dt_r1.codex_probability_recovery import CodexProbabilityRecovery
                probability_recovery = CodexProbabilityRecovery(codex_repo)
            pair_options = {} if prior_distribution is None else {'prior_distribution': prior_distribution}
            codex_report = _prepare_codex_pair(work=work, current=current, private=private, repo=codex_repo,
                client=client, slots=slots, dt_selected=selected, loaded=loaded, packet_cache=cache,
                read_forecast_evidence=read_forecast_evidence, probability_recovery=probability_recovery, **pair_options)
        except SettlementError as error:
            if prior_pair_proof is not None:
                raise
            state = 'HOLD_' + error.reason
            codex_report = lambda *_: dict(state=state, formal_three_way_races=0)
        except Exception:
            need(prior_pair_proof is None, 'PRIOR_PAIR_CODEX_ORIGINAL_AUTHENTICATION_FAILED')
            codex_report = lambda *_: dict(state='HOLD_CODEX_PAIR_REPLAY_UNVERIFIED', formal_three_way_races=0)
        if progress is not None:
            progress('CODEX_REPLAY_FINISHED')
    feature_rows = {} if feature_audit is not None else None
    personal_failed = False
    for slot, rid in slots.items():
        if slot in selected:
            candidate = selected[slot]
            entries.append(candidate['entry'])
            run = candidate['manifest']['summary']['reader_run_id']
            pinned_originals[rid] = sources[run].index['originals'][rid]
            continue
        reason = ('SAVED_ORIGINAL_MISSING' if rid not in current.index['originals'] else
                  legacy_late.get(slot, 'NO_RETAINED_FIRST_T15_ORIGINAL'))
        entries.append(dict(slot_sha256=slot, state='HOLD', reason=reason))

    def add_personal(**inputs):
        nonlocal personal_failed
        if not personal_failed:
            try:
                personal_study.add(**inputs)
            except Exception:
                personal_failed = True

    def report_personal(admitted, outcomes):
        need(not personal_failed, 'PERSONAL_HISTORY_RESEARCH_FAILED')
        return personal_study.report(admitted, outcomes)

    def forecast_loader(entry, rid):
        candidate = selected[entry['slot_sha256']]
        manifest = candidate['manifest']
        path = candidate['cipher_path']
        if path is None:
            raw = (Path(legacy[0]['directory']) / entry['cipher']['file']).read_bytes()
        else:
            raw = archive.read_blob_bytes(work, current.head, path,
                                         max_bytes=batch_retention.MAX_ARCHIVE_BYTES + 1)
        run = manifest['summary']['reader_run_id']
        source = sources[run]
        options = replay_options
        if confirm_primary_profile and run != PRIMARY_PROFILE_BATCH:
            options = dict(replay_options, exact_replay=None)
        return _forecast_from_original(entry, raw, manifest, source, rid, private, trained, venues, client, cache,
                                       history_sources=history_sources, history_controls=history_controls,
                                       history_replay_cache=history_replay_cache,
                                       back_trial=back_trial, back_pairs=back_pairs, back_holds=back_holds,
                                       feature_rows=feature_rows,
                                       personal_add=add_personal if personal_study is not None else None,
                                       personal_pairs=personal_pairs, personal_holds=personal_holds,
                                       read_forecast_evidence=read_forecast_evidence, **options)

    def prepare_result_reads():
        if progress is not None:
            progress('DT_REPLAY_FINISHED')
        _prefetch_result_ciphers(current, races)

    eligible = [slot for slot in slots if slot in selected]
    if prior_pair_proof is not None:
        replayed = _replay_registered(races, day, entries, eligible, {}, forecast_loader)
        admitted = replayed[1]
        need(len(admitted) == len(eligible) and all(current.index['originals'].get(rid) == pinned_originals[rid]
             for rid in admitted), 'PRIOR_PAIR_DT_ORIGINAL_AUTHENTICATION_FAILED')
        need(codex_report is not None, 'PRIOR_PAIR_CODEX_ORIGINAL_AUTHENTICATION_FAILED')
        return _score_replayed_registered(races, day, eligible, replayed,
            lambda rid: _result_row(current, rid, private, pinned_originals.get(rid), now()),
            codex_report=codex_report, prefetch_results=prepare_result_reads, collect_placing=False)
    if diagnose_primary_numerics:
        from research.chatgpt_dt_r1.replay_numerics import reported_runtime

        attempted_batches = Counter()

        def probe_forecast(entry, rid):
            before = exact_replay.counts['attempted']
            try:
                return forecast_loader(entry, rid)
            finally:
                if exact_replay.counts['attempted'] > before:
                    run = selected[entry['slot_sha256']]['manifest']['summary']['reader_run_id']
                    attempted_batches[run] += 1

        # Sample the opposite end of the frozen registry for the bounded
        # alternatives. The native verifier still evaluates all 30 originals.
        replayed = _replay_registered(races, day, entries, eligible[::-1], {}, probe_forecast)
        _, admitted, _, _ = replayed
        recovery = exact_replay.report()
        native, alternate = numerical_counts['native_exact'], numerical_counts['alternate_exact']
        need(native + alternate == len(admitted) and alternate == recovery['matched'],
             'PRIMARY_NUMERICS_EXACT_PARTITION')
        need(alternate <= sum(attempted_batches.values()) <= recovery['cases'], 'PRIMARY_NUMERICS_ATTEMPT_PARTITION')
        cold = {key: numerical_counts['cold_' + key] for key in ('native_exact', 'absent', 'market_hash_held')}
        need(len(admitted) <= sum(cold.values()) <= len(eligible), 'PRIMARY_NUMERICS_COLD_PARTITION')
        report = dict(registered_races=len(races), independently_timed_candidates=len(eligible),
                    authenticated_producer_counts=dict(batch_sizes), primary_model_sha256=shadow.MODEL_SHA,
                    primary=dict(native_exact=native, alternate_exact=alternate,
                                 unverified=len(eligible) - len(admitted)),
                    no_history_control=dict(cold, unverified=len(eligible) - sum(cold.values())),
                    native_runtime=reported_runtime(), alternate_replay=recovery,
                    alternate_cases_attempted_by_producer={run: attempted_batches[run] for run in batch_sizes},
                    alternate_case_order='REVERSE_PINNED_REGISTRY', target_result_reads=0)
        if confirm_primary_profile:
            need(sum(attempted_batches.values()) == attempted_batches[PRIMARY_PROFILE_BATCH] == recovery['attempted'],
                 'PRIMARY_PROFILE_ONE_ATTEMPT_PER_CASE')
            report['fixed_profile_confirmation'] = dict(producer_run_id=PRIMARY_PROFILE_BATCH,
                profile_reference_run_id=PRIMARY_PROFILE_REFERENCE_RUN, cohort_forecasts=batch_sizes[PRIMARY_PROFILE_BATCH])
        if profile_pair:
            report.update(target_result_checks_basis='PINNED_SLOTS_CHECKED', scoring_runs=0)
            if len(admitted) != len(selected):
                return dict(report, pair_hold='PRIMARY_PROFILE_DT_REPLAY_INCOMPLETE', target_result_checks=0)
            # Verify original metadata for the entire shared cohort before even
            # prefetching encrypted outcomes. Five unpaired slots stay in the
            # registered denominator and never reach the result reader.
            try:
                need(all(profile_result_store.index['originals'].get(rid) == pinned_originals[rid] ==
                         profile_codex_store.index['originals'].get(rid) for rid in admitted),
                     'PRIMARY_PROFILE_RESULT_ORIGINAL_CHANGED')
                with _stage('PRIMARY_PROFILE_RESULT_ORIGINAL_CIPHER_UNVERIFIED'):
                    for rid in admitted:
                        profile_result_store.read_cipher(pinned_originals[rid])
                codex_report = _prepare_codex_pair(work=work, current=profile_codex_store, private=private,
                    repo=codex_repo, client=client, slots=slots, dt_selected=selected, loaded=loaded,
                    packet_cache=cache, read_forecast_evidence=read_forecast_evidence, require_fixed_cohort=True)
            except SettlementError as error:
                return dict(report, pair_hold=error.reason, target_result_checks=0)
            except Exception:
                return dict(report, pair_hold='PRIMARY_PROFILE_PAIR_AUTHENTICATION_UNVERIFIED', target_result_checks=0)
            if progress is not None:
                progress('PINNED_PROFILE_PAIR_REPLAY_VERIFIED')
            del report['target_result_reads']

            def read_result(rid):
                if rid not in admitted:
                    return dict(race_id=rid, day=day, result_status='OUTSIDE_PINNED_PAIR_COHORT')
                return _result_row(profile_result_store, rid, private, pinned_originals[rid], now())

            scores = _score_replayed_registered(races, day, eligible, replayed, read_result, codex_report=codex_report,
                prefetch_results=lambda: _prefetch_result_ciphers(profile_result_store, admitted), collect_placing=False)
            report.update(result_states=scores['result_states'], result_replay_holds=scores['result_replay_holds'],
                          metrics=scores['metrics'], target_result_checks=len(admitted),
                          scoring_runs=int(scores['metrics']['paired_codex'].get('official_scorable_pairs', 0) > 0))
        return report

    result_audits = {'phase_fields': phase_fields} if phase_fields is not None else {}
    if probability_audit is not None:
        result_audits['include_probability_evidence'] = True
    back_day_closed = (registry['day_inventory_complete'] and
                       continuation.form._aware(now()).astimezone(continuation.form.JST).date().isoformat() > day)
    result = _score_registered(races, day, entries, eligible, {},
        forecast_loader, lambda rid: _result_row(current, rid, private, pinned_originals.get(rid), now(), **result_audits),
        history_controls=history_controls, back_pairs=back_pairs, back_holds=back_holds,
        personal_pairs=personal_pairs, personal_holds=personal_holds,
        personal_report=report_personal if personal_study is not None else None, codex_report=codex_report,
        prefetch_results=prepare_result_reads, back_day_closed=back_day_closed, probability_audit=probability_audit)
    if progress is not None:
        progress('RESULT_REPLAY_FINISHED')
    if exact_replay is not None:
        result['exact_numerical_replay'] = exact_replay.report()
    if control_exact_replay is not None:
        result['history_control_numerical_replay'] = control_exact_replay.report()
    if back_exact_replay is not None:
        result['back_study_numerical_replay'] = dict(back_exact_replay.report(), by_primary_replay=
            {mode: dict(counts) for mode, counts in back_numeric_diagnostics.items()})
    if phase_fields is not None:
        verified_count = result['result_states'].get('VERIFIED_NORMAL', 0)
        try:
            audit = phase_fields.report()
            counted = audit['verified_result_shapes'] + audit['unverified_result_shapes']
            need(0 <= counted <= verified_count, 'PHASE_FIELD_AUDIT_DENOMINATOR')
            result['official_phase_source_audit'] = dict(audit, scorer_verified_normal_results=verified_count,
                                                        uncounted_result_shapes=verified_count - counted)
        except Exception:
            result['official_phase_source_audit'] = dict(state='HOLD_PHASE_FIELD_AUDIT_ERROR',
                                                        scorer_verified_normal_results=verified_count)
    if feature_audit is not None:
        for row, original in feature_rows.values():
            try:
                feature_audit.add(row, original)
            except (KeyError, TypeError, ValueError):
                # Keep an unclassified feature row out of the diagnostic only.
                continue
        audit = feature_audit.report()
        result['feature_audit'] = dict(audit,
            unaudited_replayed_races=result['owner_originals_replayed'] - audit['audited_races'])
    return dict(result, day_inventory_complete=registry['day_inventory_complete'],
                missing_venues=len(registry['missing_venues']),
                timed_originals=dict(legacy=legacy_count, additional=len(additional)),
                authenticated_batch_count=len(sources))


def _legacy_batch(work, tip, client, contexts):
    with _stage('PRODUCER_AUTHENTICATION_FAILED'):
        verified = contexts.enter_context(reader.verified_producer(PRODUCER, client=client))
    with _stage('RETENTION_AUTHENTICATION_FAILED'):
        retention = read_legacy_first_retention(work, tip, verified, model_sha256=shadow.MODEL_SHA)
    with _stage('READBACK_AUTHENTICATION_FAILED'):
        origin = reader.verify_readback(verified, READER, client=client)
    manifest = verified['manifest']
    need(manifest['summary']['source_archive_commit'] == PARENT and
         manifest['summary']['day_jst'] == DAY and
         origin['manifest_sha256'] == retention['manifest_sha256'], 'BATCH_PIN')
    return verified, origin, retention


def _lazy_back_trial(contexts, repo, root, private):
    restored = None
    attempted = False

    def restore():
        nonlocal restored, attempted
        if not attempted:
            attempted = True
            restored = contexts.enter_context(back_official_shadow.restored_candidate(
                Path(repo) / BACK_RECEIPT, root, owner_private_pem=private))
        need(callable(restored), 'BACK_STUDY_RESTORE_UNVERIFIED')
        return restored

    return restore


ORDER_ONLY_SCHEMA = 'DT_R1_ORDER_ONLY_OFFICIAL_SETTLEMENT_V1'
ORDER_ONLY_SCOPE = 'DT_R1_ORDER_ONLY_PROSPECTIVE_OFFICIAL_RESULTS'
ORDER_NUMERICS_SCHEMA = 'DT_R1_ORDER_ONLY_NUMERICS_REPLAY_V1'
ORDER_NUMERICS_SCOPE = 'RETAINED_DT_R1_NO_HISTORY_CONTROL_NUMERICS'

ORDER_ONLY_HALF_LAP_SCOPE = 'AFTER_THE_FACT_ORDER_ONLY_OFFICIAL_HALF_LAP'
ORDER_ONLY_PROSPECTIVE_HALF_LAP_SCOPE = 'PROSPECTIVELY_SEALED_ORDER_ONLY_OFFICIAL_HALF_LAP'
ORDER_ONLY_HALF_LAP_UNVERIFIED = 'ORDER_ONLY_REPLAY_HALF_LAP_UNVERIFIED'

def _half_lap_scope(prospectively_sealed):
    return ORDER_ONLY_PROSPECTIVE_HALF_LAP_SCOPE if prospectively_sealed else ORDER_ONLY_HALF_LAP_SCOPE


def _order_half_lap_report(baseline, assessments, outcomes, *, prospectively_sealed=False):
    from scripts.keirin_dt_r1_order_only_replay import HALF_LAP_HOLD_REASONS, PROSPECTIVE_HALF_LAP_HOLD_REASONS

    computed, held = {}, Counter()
    counts = Counter()
    allowed_holds = PROSPECTIVE_HALF_LAP_HOLD_REASONS if prospectively_sealed else HALF_LAP_HOLD_REASONS
    for rid, original in baseline.items():
        assessment = assessments.get(rid, {})
        if 'forecast' not in assessment:
            reason = assessment.get('hold')
            held[reason if reason in allowed_holds else ORDER_ONLY_HALF_LAP_UNVERIFIED] += 1
            continue
        forecast = assessment['forecast']
        need(forecast['race_id'] == rid and forecast['input_sha256'] == original['input_sha256'],
             'ORDER_ONLY_HALF_LAP_FORECAST_BINDING')
        computed[rid] = forecast
        prior_races = assessment['prior_timed_race_exposures']
        prior_finishes = assessment['prior_timed_rider_finish_exposures']
        counts.update(races_with_timing_support=bool(prior_finishes),
            prior_timed_race_exposures=prior_races, prior_timed_rider_finish_exposures=prior_finishes,
            features_changed_races=assessment['features_changed'])
        for market in ('trifecta', 'exacta'):
            def top_one(arm):
                return min(arm[market + 's'], key=lambda ticket: (-ticket['probability'], ticket['cars']))['cars']

            counts[market + '_top_one_changed_races'] += top_one(original) != top_one(forecast)
    results = [result for result in outcomes if result['race_id'] in computed]
    common = [result for result in results if result['result_status'] == 'VERIFIED_NORMAL']
    scores = {name: _fixed_point_hits([forecasts[row['race_id']] for row in common], common,
                                    'ORDER_ONLY_HALF_LAP_SCORE_DENOMINATOR')
              for name, forecasts in (('order_only_106', baseline), ('order_only_106_with_half_lap', computed))}
    report = dict(scope=_half_lap_scope(prospectively_sealed), history_policy=HALF_LAP_POLICY,
        prospectively_sealed=prospectively_sealed and bool(computed),
        production_promoted=False, backed_originals=len(baseline), replayed_pairs=len(computed), holds=dict(held),
        common_official_scorable=len(common), result_states=dict(Counter(row['result_status'] for row in results)),
        races_with_timing_support=counts['races_with_timing_support'],
        prior_timed_race_exposures=counts['prior_timed_race_exposures'],
        prior_timed_rider_finish_exposures=counts['prior_timed_rider_finish_exposures'],
        features_changed_races=counts['features_changed_races'],
        trifecta_top_one_changed_races=counts['trifecta_top_one_changed_races'],
        exacta_top_one_changed_races=counts['exacta_top_one_changed_races'], arms=scores)
    if prospectively_sealed:
        report['paired_one_point'] = _paired_one_point(common, baseline='order_only_106', baseline_forecasts=baseline,
            comparison='order_only_106_with_half_lap', comparison_forecasts=computed)
    return report


def _order_scored_comparisons(outcomes, baseline, candidate):
    paired = _paired_one_point(outcomes, baseline='frozen_dt_r1', baseline_forecasts=baseline,
        comparison='order_only_dt_r1', comparison_forecasts=candidate)
    scores = {name: _fixed_point_hits(list(rows.values()), outcomes, 'ORDER_ONLY_SCORE_DENOMINATOR')
              for name, rows in (('frozen_dt_r1', baseline), ('order_only_dt_r1', candidate))}
    return dict(paired_one_point=paired, metrics=dict(predicted_evaluable=len(outcomes), arms=scores))


def _order_prefix_report(prefix_trials, outcomes):
    from research.chatgpt_dt_r1.order_only_future_candidate import PREFIX_TRIAL_POLICY

    comparable = [(prefix_trials[row['race_id']], row['top3']) for row in outcomes
                  if row['race_id'] in prefix_trials]
    return dict(policy=PREFIX_TRIAL_POLICY, replayed_policy_originals=len(prefix_trials),
        common_official_scorable=len(comparable), joint_top_hits=sum(trial['joint_best'] == result for trial, result in comparable),
        exacta_prefix_rule_hits=sum(trial['exacta_first'] == result for trial, result in comparable))


def _score_fixed_order_profile(report, replayed, prefix_trials, result_store, private, now):
    expected = ORDER_PROFILE_BATCHES[ORDER_PROFILE_PRODUCER]
    need(report['independently_timed_candidates'] == expected and report['registered_races'] == PRIMARY_NUMERICS_REGISTERED,
         'ORDER_PROFILE_SETTLEMENT_DENOMINATOR')
    summary = dict(report, both_replayed=len(replayed), outside_comparison=report['registered_races'] - expected,
                   target_result_checks=0, target_result_checks_basis='PINNED_SLOTS_CHECKED', scoring_runs=0)
    if len(replayed) != expected:
        return dict(summary, pair_hold='ORDER_PROFILE_REPLAY_INCOMPLETE')
    if set(prefix_trials) != replayed.keys():
        return dict(summary, pair_hold='ORDER_PROFILE_PREFIX_REPLAY_INCOMPLETE')
    if not all(result_store.index['originals'].get(rid) == meta for rid, (_, _, meta) in replayed.items()):
        return dict(summary, pair_hold='ORDER_PROFILE_RESULT_ORIGINAL_CHANGED')
    try:
        for _, _, meta in replayed.values():
            result_store.read_cipher(meta)
    except (ValueError, KeyError, TypeError, OSError):
        return dict(summary, pair_hold='ORDER_PROFILE_RESULT_ORIGINAL_CIPHER_UNVERIFIED')
    _prefetch_result_ciphers(result_store, replayed)
    baseline, candidate, outcomes = {}, {}, []
    result_states = Counter()
    for rid, (frozen, trial, meta) in replayed.items():
        result = _result_row(result_store, rid, private, meta, now())
        result_states[result['result_status']] += 1
        if result['result_status'] == 'VERIFIED_NORMAL':
            baseline[rid], candidate[rid] = frozen, trial
            outcomes.append(dict(result, input_sha256=frozen['input_sha256']))
    return dict(summary, **_order_scored_comparisons(outcomes, baseline, candidate),
        common_official_scorable=len(outcomes), paired_result_states=dict(result_states),
        trifecta_prefix_trial=_order_prefix_report(prefix_trials, outcomes),
        target_result_checks=len(replayed), scoring_runs=int(bool(outcomes)))


def _diagnose_order_profile(work, current, private, trained, venues, client, *, repo, recovery, progress=None,
                            result_store=None, now=None):
    from research.chatgpt_dt_r1 import order_only_future_candidate
    from research.chatgpt_dt_r1.replay_numerics import MAX_DIAGNOSTIC_CASES, reported_runtime
    from scripts.keirin_dt_r1_order_only_replay import OrderOnlyReplayError, replay_order_only

    need(current.day == PRIMARY_NUMERICS_DAY and current.head == ORDER_PROFILE_ARCHIVE and not current.index['results'],
         'ORDER_PROFILE_ARCHIVE_CHANGED')
    if result_store is not None:
        need(result_store.day == current.day and result_store.repo == current.repo and callable(now),
             'ORDER_PROFILE_RESULT_ARCHIVE_CHANGED')
    registry = _load_registry(current, private)
    slots = {shadow.slot(current.day, rid): rid for rid in registry['registered_race_ids']}
    need(len(slots) == PRIMARY_NUMERICS_REGISTERED, 'ORDER_PROFILE_REGISTRY_CHANGED')
    identity = order_only_future_candidate.model_identity()
    retained = batch_retention.read_retained_forecasts(work, current.head, current.day, identity['model_sha256'], slots,
        authenticate_batch=partial(reader.verify_saved_batch, client=client, order_only=True),
        verify_registry=True, prefetch_blobs=True)
    baseline = batch_retention.read_retained_forecasts(work, current.head, current.day, shadow.MODEL_SHA, slots,
        authenticate_batch=partial(reader.verify_saved_batch, client=client), verify_registry=True, prefetch_blobs=True)
    candidate_batches = Counter(item['manifest']['summary']['reader_run_id'] for item in retained.values())
    baseline_batches = Counter(item['manifest']['summary']['reader_run_id'] for item in baseline.values())
    need(candidate_batches == ORDER_PROFILE_BATCHES and baseline_batches == PRIMARY_NUMERICS_BATCHES and
         set(retained) == set(baseline), 'ORDER_PROFILE_COHORT_CHANGED')
    cohort = [slot for slot in slots if slot in retained and
              retained[slot]['manifest']['summary']['reader_run_id'] == ORDER_PROFILE_PRODUCER]
    need(all(baseline[slot]['manifest']['summary']['reader_run_id'] == PRIMARY_PROFILE_BATCH and
             _same_codex_peer(retained[slot], baseline[slot]) and
             retained[slot]['manifest']['summary']['source_archive_commit'] ==
             baseline[slot]['manifest']['summary']['source_archive_commit'] for slot in cohort),
         'ORDER_PROFILE_BASELINE_PEER_CHANGED')
    parents = {baseline[slot]['manifest']['summary']['source_archive_commit'] for slot in cohort}
    need(len(parents) == 1, 'ORDER_PROFILE_SOURCE_ARCHIVE_CHANGED')
    source = records.RecordStore(work, current.day, index_commit=parents.pop(), reuse_owner_key=True)
    need(not source.index['results'], 'ORDER_PROFILE_TARGET_RESULTS_PRESENT')
    _load_registry(source, private, retained[cohort[0]]['manifest'])
    _load_registry(source, private, baseline[cohort[0]]['manifest'])
    candidate = order_only_future_candidate.load_frozen(repo)
    read_evidence = codec.verified_evidence_reader(private)
    histories = {source.head: OfficialHistory(source, private)}
    cache, numeric, holds = {}, Counter(), Counter()
    selected = cohort[:MAX_DIAGNOSTIC_CASES] if result_store is None else cohort
    replayed, prefixes = {}, {}
    native_matches = baseline_matches = 0
    for slot in selected:
        rid, peer, trial = slots[slot], baseline[slot], retained[slot]
        try:
            peer_raw = archive.read_blob_bytes(work, current.head, peer['cipher_path'], max_bytes=codec.MAX_CIPHER_BYTES + 1)
            rows = {}
            prior_exact = numeric['alternate_exact']
            frozen = _forecast_from_original(peer['entry'], peer_raw, peer['manifest'], source, rid, private,
                trained, venues, client, cache, history_sources=histories, read_forecast_evidence=read_evidence,
                exact_replay=recovery, primary_cold_controls=Counter(), primary_numerical_counts=numeric,
                authenticated_primary_rows=rows)
            need(numeric['alternate_exact'] == prior_exact + 1, 'ORDER_PROFILE_FIXED_BASELINE_UNVERIFIED')
            baseline_matches += 1
            trial_raw = archive.read_blob_bytes(work, current.head, trial['cipher_path'], max_bytes=codec.MAX_CIPHER_BYTES + 1)
            options = {'prefix_trials': prefixes} if result_store is not None else {}
            replayed_trial = replay_order_only(trial['entry'], trial_raw, trial['manifest'], source, rid, private, candidate, client,
                cache, baseline_entry=peer['entry'], baseline_manifest=peer['manifest'], baseline_row=rows[rid],
                official_history=histories[source.head], read_forecast_evidence=read_evidence, **options)
            if result_store is not None:
                replayed[rid] = (frozen, replayed_trial, source.index['originals'][rid])
            native_matches += 1
        except SettlementError as error:
            holds[error.reason] += 1
        except OrderOnlyReplayError as error:
            holds[error.diagnostic or str(error)] += 1
        except Exception:
            holds['ORDER_PROFILE_ORIGINAL_UNVERIFIED'] += 1
    need(native_matches + sum(holds.values()) == len(selected), 'ORDER_PROFILE_SAMPLE_PARTITION')
    if progress is not None:
        progress('ORDER_PROFILE_SAMPLE_FINISHED' if result_store is None else 'ORDER_PROFILE_COHORT_REPLAY_FINISHED')
    cold = {key: numeric['cold_' + key] for key in ('native_exact', 'absent', 'market_hash_held')}
    runtime = reported_runtime()
    need(runtime == CODEX_PROFILE_NATIVE_RUNTIME, 'ORDER_PROFILE_NATIVE_RUNTIME_CHANGED')
    fixed = recovery.report()
    need(baseline_matches == fixed['matched'] <= fixed['attempted'] <= fixed['cases'] <= len(selected),
         'ORDER_PROFILE_FIXED_SAMPLE_PARTITION')
    report = dict(registered_races=len(slots), independently_timed_candidates=len(cohort),
        trial_producer_run_id=ORDER_PROFILE_PRODUCER, baseline_producer_run_id=PRIMARY_PROFILE_BATCH,
        candidate_model_sha256=identity['model_sha256'], baseline_model_sha256=shadow.MODEL_SHA,
        sample_order='FIRST_PINNED_REGISTRY_SLOTS', sample_limit=MAX_DIAGNOSTIC_CASES, sampled_candidates=len(selected),
        fixed_baseline_exact=baseline_matches, native_candidate_exact=native_matches, replay_holds=dict(holds),
        no_history_control=dict(cold, unverified=len(selected) - sum(cold.values())),
        native_runtime=runtime, fixed_baseline_recovery=fixed)
    if result_store is not None:
        del report['sample_order'], report['sample_limit'], report['sampled_candidates']
        return _score_fixed_order_profile(report, replayed, prefixes, result_store, private, now)
    return report


def _score_order_only_day(work, current, private, trained, venues, client, now, *, repo, producer_run,
                          progress=None, compare_order_half_lap=False, diagnose_order_numerics=False,
                          prospective_order_half_lap=False):
    from research.chatgpt_dt_r1 import order_only_future_candidate
    from scripts.keirin_dt_r1_order_only_replay import OrderOnlyReplayError, replay_order_only
    from scripts.keirin_dt_r1_future_readback import verify_saved_batch

    numerical_probe = candidate_probe = exact_replay = None
    if diagnose_order_numerics:
        from research.chatgpt_dt_r1.replay_numerics import OrderNumericalProbe
        numerical_probe = OrderNumericalProbe(repo)
        candidate_probe = OrderNumericalProbe(repo, order_only=True)
    elif prospective_order_half_lap:
        from research.chatgpt_dt_r1.replay_numerics import ExactReplayRecovery, reported_runtime

        # Allow the frozen forecast and its no-history control to replay for
        # each member of the seven-race comparison, within one time budget.
        exact_replay = ExactReplayRecovery(repo, report_profiles=True, case_limit=14)
    registry = _load_registry(current, private)
    races = {shadow.slot(current.day, rid): rid for rid in registry['registered_race_ids']}
    candidate_identity = order_only_future_candidate.model_identity()
    retained = batch_retention.read_retained_forecasts(work, current.head, current.day,
        candidate_identity['model_sha256'], races, authenticate_batch=partial(verify_saved_batch,
            client=client, order_only=True), verify_registry=True, prefetch_blobs=True)
    selected = {slot_sha: original for slot_sha, original in retained.items()
                if original['manifest']['summary']['reader_run_id'] == producer_run}
    baseline = batch_retention.read_retained_forecasts(work, current.head, current.day, shadow.MODEL_SHA,
        selected, authenticate_batch=partial(verify_saved_batch, client=client), prefetch_blobs=True)
    candidate = order_only_future_candidate.load_frozen(repo)
    read_evidence = codec.verified_evidence_reader(private)
    sources, histories, cache = {}, {}, {}
    replay_holds, result_states, forecast_diagnostics = Counter(), Counter(), Counter()
    replayed, prefix_trials = {}, {}
    half_lap_histories, half_lap_trials, half_lap_results = {}, {}, []
    half_lap_enabled = compare_order_half_lap or prospective_order_half_lap
    for slot_sha, item in selected.items():
        rid = races[slot_sha]
        peer = baseline.get(slot_sha)
        if peer is None:
            replay_holds['FROZEN_FIRST_ORIGINAL_MISSING'] += 1
            continue
        source_head = item['manifest']['summary']['source_archive_commit']
        if source_head not in sources:
            sources[source_head] = records.RecordStore(work, current.day, index_commit=source_head, reuse_owner_key=True)
            histories[source_head] = OfficialHistory(sources[source_head], private)
        source = sources[source_head]
        if peer['manifest']['summary']['source_archive_commit'] != source_head:
            replay_holds['OFFICIAL_INPUT_ARCHIVE_CHANGED'] += 1
            continue
        try:
            peer_raw = archive.read_blob_bytes(work, current.head, peer['cipher_path'], max_bytes=codec.MAX_CIPHER_BYTES + 1)
            candidate_raw = archive.read_blob_bytes(work, current.head, item['cipher_path'], max_bytes=codec.MAX_CIPHER_BYTES + 1)
            half_lap_options = {}
            if half_lap_enabled:
                if source_head not in half_lap_histories:
                    try:
                        # Establish the shared history before frozen replay authenticates prior results.
                        half_lap_histories[source_head] = histories[source_head].with_half_lap(source)
                    except Exception:
                        half_lap_histories[source_head] = None
                timed_history = half_lap_histories[source_head]
                if timed_history is None:
                    half_lap_trials[rid] = dict(hold=ORDER_ONLY_HALF_LAP_UNVERIFIED)
                else:
                    half_lap_options = dict(half_lap_history=timed_history, half_lap_trials=half_lap_trials,
                                            prospective_half_lap=prospective_order_half_lap)
            rows = {}
            frozen = _forecast_from_original(peer['entry'], peer_raw, peer['manifest'], source, rid, private,
                trained, venues, client, cache, history_sources=histories, feature_rows=rows,
                read_forecast_evidence=read_evidence, numerical_probe=numerical_probe, exact_replay=exact_replay)
            trial = replay_order_only(item['entry'], candidate_raw, item['manifest'], source, rid, private,
                candidate, client, cache, baseline_entry=peer['entry'], baseline_manifest=peer['manifest'],
                baseline_row=rows[rid][0], official_history=histories[source_head],
                read_forecast_evidence=read_evidence, prefix_trials=prefix_trials,
                numerical_probe=candidate_probe, **half_lap_options)
        except (ValueError, TypeError, KeyError, OSError) as error:
            if isinstance(error, SettlementError):
                reason = error.reason
                if (reason in {'FROZEN_FORECAST_REPLAY_CHANGED', 'FEATURE_OR_SOURCE_REPLAY_CHANGED'}
                        and error.diagnostic is not None):
                    forecast_diagnostics[error.diagnostic] += 1
            elif isinstance(error, OrderOnlyReplayError):
                reason = str(error)
                if error.diagnostic is not None:
                    forecast_diagnostics[error.diagnostic] += 1
            else:
                reason = 'ORDER_ONLY_REPLAY_UNVERIFIED'
            replay_holds[reason] += 1
            continue
        replayed[rid] = (frozen, trial, source.index['originals'][rid])
    if progress is not None:
        progress('ORDER_ONLY_ORIGINAL_REPLAY_FINISHED')
    if numerical_probe is not None:
        need(len(selected) == len(replayed) + sum(replay_holds.values()), 'ORDER_ONLY_REPLAY_DENOMINATOR')
        return dict(registered_races=len(races), trial_producer_run_id=producer_run,
                    baseline_model_sha256=shadow.MODEL_SHA, trial_model_sha256=candidate_identity['model_sha256'],
                    retained_trial_first_originals=len(selected), both_replayed=len(replayed),
                    target_result_reads=0, replay_holds=dict(replay_holds),
                    forecast_replay_diagnostics=dict(forecast_diagnostics), numerics=numerical_probe.report(),
                    order_only_numerics=candidate_probe.report())
    _prefetch_result_ciphers(current, replayed)
    baseline_forecasts, candidate_forecasts, outcomes = {}, {}, []
    for rid, (frozen, trial, original_meta) in replayed.items():
        result = _result_row(current, rid, private, original_meta, now())
        result_states[result['result_status']] += 1
        if half_lap_enabled:
            half_lap_results.append(result)
        if result['result_status'] != 'VERIFIED_NORMAL':
            continue
        result['input_sha256'] = frozen['input_sha256']
        baseline_forecasts[rid], candidate_forecasts[rid] = frozen, trial
        outcomes.append(result)
    if progress is not None:
        progress('ORDER_ONLY_RESULT_REPLAY_FINISHED')
    need(len(selected) == sum(result_states.values()) + sum(replay_holds.values()), 'ORDER_ONLY_REPLAY_DENOMINATOR')
    report = dict(registered_races=len(races), trial_producer_run_id=producer_run,
        baseline_model_sha256=shadow.MODEL_SHA, trial_model_sha256=candidate_identity['model_sha256'],
        retained_trial_first_originals=len(selected), retained_frozen_first_originals_for_trial=len(baseline),
        both_replayed=sum(result_states.values()), common_official_scorable=len(outcomes),
        replay_holds=dict(replay_holds), paired_result_states=dict(result_states),
        **_order_scored_comparisons(outcomes, baseline_forecasts, candidate_forecasts))
    if forecast_diagnostics:
        report['forecast_replay_diagnostics'] = dict(forecast_diagnostics)
    if exact_replay is not None:
        report['exact_numerical_replay'] = exact_replay.report()
        report['numerical_runtime'] = reported_runtime()
    if prefix_trials:
        report['trifecta_prefix_trial'] = _order_prefix_report(prefix_trials, outcomes)
    if half_lap_enabled:
        backed = {rid: item[1] for rid, item in replayed.items()}
        try:
            report['order_half_lap_study'] = _order_half_lap_report(backed, half_lap_trials, half_lap_results,
                                                                  prospectively_sealed=prospective_order_half_lap)
        except Exception:
            report['order_half_lap_study'] = dict(scope=_half_lap_scope(prospective_order_half_lap),
                history_policy=HALF_LAP_POLICY, prospectively_sealed=False,
                production_promoted=False, backed_originals=len(backed),
                state='HOLD_ORDER_ONLY_HALF_LAP_SCORE_UNVERIFIED')
    return report


def _numerical_diagnosis_state(result):
    candidate = result['order_only_numerics']
    candidate_evaluated = any(profile['evaluated'] for profile in candidate['profiles'].values())
    control_evaluated = any(profile['evaluated'] for profile in result['numerics']['profiles'].values())
    state = ('DT_ORDER_NUMERICS_DIAGNOSED' if candidate_evaluated or control_evaluated
             else 'HOLD_NO_NUMERICAL_CONTROL_EVALUATED')
    if candidate_evaluated:
        return state, 'EVALUATED'
    if not candidate['eligible_forecasts']:
        return state, 'HOLD_NO_ELIGIBLE_FORECAST'
    return state, 'HOLD_NO_PROFILE_EVALUATED'


def _codex_primary_denominators(result, controls):
    candidates = result['independently_timed_candidates']
    primary = result['owner_originals_replayed']
    exact = controls['control_exact']
    absent = controls['control_absent']
    held = controls['primary_replayed']
    encountered = controls['encountered']
    need(exact + absent + held == primary and 0 <= held <= encountered <= candidates and
         encountered - held <= candidates - primary, 'CODEX_PRIMARY_ONLY_DENOMINATOR')
    return dict(replay_policy=EXACT_PRIMARY_POLICY, primary=dict(independently_timed=candidates, replayed=primary),
                no_history_control=dict(exact_among_replayed_primary=exact, absent_among_replayed_primary=absent,
                    market_hash_held_among_replayed_primary=held, market_hash_mismatch_encountered=encountered,
                    market_hash_mismatch_primary_held=encountered - held, scored_pairs=0))


def _preflight_fixed_profile_runtime(repo, day, commit, *, order_profile=False, require_pinned_python=False):
    from research.chatgpt_dt_r1.replay_numerics import ExactReplayRecovery, HASWELL_AVX2_PROFILE, reported_runtime

    observed = reported_runtime()
    if (order_profile or require_pinned_python) and sys.version_info[:3] != PRIMARY_PROFILE_PYTHON:
        reason = 'ORDER_PROFILE_PYTHON_RUNTIME_CHANGED' if order_profile else 'CODEX_PROFILE_PYTHON_RUNTIME_CHANGED'
    elif any(observed.get(field) is None for field in CODEX_PROFILE_NATIVE_RUNTIME):
        reason = 'CODEX_PROFILE_NATIVE_RUNTIME_UNVERIFIED'
    elif observed != CODEX_PROFILE_NATIVE_RUNTIME:
        reason = 'CODEX_PROFILE_NATIVE_RUNTIME_CHANGED'
    else:
        # The recovery report lists settings supported by this host without
        # attempting a replay or changing the native inference settings.
        try:
            recovery = ExactReplayRecovery(repo, report_profiles=True, confirm_haswell_avx2=True)
            if HASWELL_AVX2_PROFILE in recovery.report()['profiles']:
                return recovery, None
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
        reason = 'CODEX_PROFILE_FIXED_ALTERNATE_UNAVAILABLE'
    hold = dict(schema=CODEX_PROFILE_SETTLEMENT_SCHEMA, scope=CODEX_PRIMARY_SCOPE, day_jst=day,
        state='HOLD_CODEX_PROFILE_RUNTIME_UNVERIFIED', reason=reason, native_runtime=observed,
        required_native_runtime=dict(CODEX_PROFILE_NATIVE_RUNTIME), registered_races=None,
        independently_timed_candidates=None, same_source_originals=None, official_scorable_pairs=None,
        reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'],
        python_version='.'.join(map(str, sys.version_info[:3])), target_result_reads=0, target_result_checks=0,
        scoring_runs=0, provider_source_requests=0, state_writes=0, training_runs=0, new_forecasts=0,
        formal_three_way_races=0, production_promoted=False)
    if order_profile:
        hold.update(schema=ORDER_PROFILE_SCHEMA, scope=ORDER_PROFILE_SCOPE, state='HOLD_ORDER_PROFILE_RUNTIME_UNVERIFIED',
                    reason=reason.replace('CODEX_PROFILE_', 'ORDER_PROFILE_'), sampled_candidates=0,
                    planned_registered_races=PRIMARY_NUMERICS_REGISTERED,
                    planned_candidates=ORDER_PROFILE_BATCHES[ORDER_PROFILE_PRODUCER])
    return None, hold


def run_settlement(*, repo, private_root, owner_public_pem, owner_private_pem, day=DAY,
                   archived_day=False, compare_personal_history=False, compare_codex=False,
                   order_only_producer=None, compare_order_half_lap=False, diagnose_order_numerics=False,
                   prospective_order_half_lap=False, recover_exact_numerics=False,
                   probability_audit_archive=None, probability_audit_output=None,
                   probability_audit_primary_only=False, compare_codex_primary_only=False,
                   codex_primary_avx2_archive=None, history_avx2_archive=None,
                   order_half_lap_avx2_archive=None, codex_prior_pair_archive=None,
                   diagnose_primary_numerics=False, confirm_primary_profile=False,
                   settle_codex_primary_profile=False,
                   diagnose_order_profile=False, settle_order_profile=False,
                   now=continuation.now_utc, progress=None):
    order_profile = diagnose_order_profile or settle_order_profile
    need(not (diagnose_order_profile and settle_order_profile), 'ORDER_PROFILE_MODE_AMBIGUOUS')
    need(not order_profile or (archived_day and day == PRIMARY_NUMERICS_DAY and
        order_only_producer == ORDER_PROFILE_PRODUCER and not any((compare_codex, compare_codex_primary_only,
        compare_personal_history, compare_order_half_lap, prospective_order_half_lap, diagnose_order_numerics,
        recover_exact_numerics, probability_audit_archive is not None, probability_audit_output is not None,
        probability_audit_primary_only, diagnose_primary_numerics, confirm_primary_profile, settle_codex_primary_profile))),
        'ORDER_PROFILE_REQUIRES_ONLY_PINNED_DAY_AND_PRODUCER')
    need(not settle_codex_primary_profile or (diagnose_primary_numerics and confirm_primary_profile),
         'CODEX_PROFILE_SETTLEMENT_REQUIRES_PINNED_REPLAY')
    need(not confirm_primary_profile or diagnose_primary_numerics, 'PRIMARY_PROFILE_CONFIRMATION_REPLAY_ONLY')
    need(not confirm_primary_profile or sys.version_info[:3] == PRIMARY_PROFILE_PYTHON,
         'PRIMARY_PROFILE_PYTHON_RUNTIME_CHANGED')
    need(not diagnose_primary_numerics or (archived_day and day == PRIMARY_NUMERICS_DAY and not any((
        compare_codex, compare_codex_primary_only, compare_personal_history, order_only_producer is not None,
        compare_order_half_lap, diagnose_order_numerics, prospective_order_half_lap, recover_exact_numerics,
        probability_audit_archive is not None, probability_audit_output is not None, probability_audit_primary_only))),
        'PRIMARY_NUMERICS_REQUIRES_ONLY_PINNED_DAY')
    need(not compare_codex_primary_only or (archived_day and day is not None and not any((
        compare_codex, compare_personal_history, order_only_producer is not None, compare_order_half_lap,
        diagnose_order_numerics, prospective_order_half_lap, recover_exact_numerics,
        probability_audit_archive is not None, probability_audit_output is not None, probability_audit_primary_only))),
        'CODEX_PRIMARY_ONLY_REQUIRES_ONLY_EXPLICIT_DAY')
    need(codex_primary_avx2_archive is None or (compare_codex_primary_only and archived_day and day is not None
         and type(codex_primary_avx2_archive) is str and archive.COMMIT.fullmatch(codex_primary_avx2_archive)),
         'CODEX_PRIMARY_AVX2_REQUIRES_PINNED_PAIR_SETTLEMENT')
    need(history_avx2_archive is None or (recover_exact_numerics and archived_day and day is not None
         and type(history_avx2_archive) is str and archive.COMMIT.fullmatch(history_avx2_archive)
         and ((probability_audit_archive is None and probability_audit_output is None)
              or (probability_audit_primary_only and probability_audit_archive == history_avx2_archive))),
         'HISTORY_AVX2_REQUIRES_PINNED_EXACT_SETTLEMENT')
    profile_archive = codex_primary_avx2_archive or history_avx2_archive
    need(codex_prior_pair_archive is None or (compare_codex_primary_only and archived_day and profile_archive is None
         and type(codex_prior_pair_archive) is str and archive.COMMIT.fullmatch(codex_prior_pair_archive)),
         'PRIOR_PAIR_REQUIRES_PINNED_PRIMARY_SETTLEMENT')
    need(order_half_lap_avx2_archive is None or (prospective_order_half_lap and profile_archive is None
         and type(order_half_lap_avx2_archive) is str and archive.COMMIT.fullmatch(order_half_lap_avx2_archive)),
         'ORDER_HALF_LAP_AVX2_REQUIRES_PINNED_PROSPECTIVE_SETTLEMENT')
    need(not (compare_order_half_lap or prospective_order_half_lap) or
         (archived_day and day is not None and order_only_producer is not None),
         'ORDER_HALF_LAP_REQUIRES_EXPLICIT_DAY_AND_ORDER_ONLY_PRODUCER')
    need(not (compare_order_half_lap and prospective_order_half_lap), 'ORDER_HALF_LAP_SCOPE_AMBIGUOUS')
    need(not diagnose_order_numerics or (archived_day and day is not None and order_only_producer is not None
         and not any((compare_order_half_lap, prospective_order_half_lap, compare_personal_history, compare_codex))),
         'ORDER_NUMERICS_REQUIRES_ONLY_EXPLICIT_DAY_AND_PRODUCER')
    need(not recover_exact_numerics or (archived_day and day is not None and order_only_producer is None and
         not any((compare_order_half_lap, prospective_order_half_lap, compare_personal_history,
                  compare_codex, diagnose_order_numerics))), 'EXACT_NUMERICS_REQUIRES_ONLY_EXPLICIT_DAY')
    need(not probability_audit_primary_only or
         (probability_audit_archive is not None and probability_audit_output is not None),
         'PROBABILITY_PRIMARY_ONLY_REQUIRES_PINNED_AUDIT')
    fixed_probability_profile = probability_audit_primary_only and day == PRIMARY_NUMERICS_DAY
    need(not fixed_probability_profile or sys.version_info[:3] == PRIMARY_PROFILE_PYTHON,
         'PROBABILITY_AUDIT_PYTHON_RUNTIME_CHANGED')
    probability_cold_controls = Counter() if probability_audit_primary_only else None
    codex_primary_controls = Counter() if compare_codex_primary_only else None
    if probability_audit_archive is not None or probability_audit_output is not None:
        need(recover_exact_numerics and archived_day and day is not None and
             type(probability_audit_archive) is str and archive.COMMIT.fullmatch(probability_audit_archive) and
             isinstance(probability_audit_output, Path), 'PROBABILITY_AUDIT_REQUIRES_EXACT_DAY_AND_ARCHIVE')
    with _stage('PROTECTED_RUNTIME_UNVERIFIED'):
        repo, root, day, owner_public, commit = continuation._runtime(repo=repo, private_root=private_root,
            owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=day,
            clock=now, mode='study')
    order_native_runtime = None
    if order_half_lap_avx2_archive is not None:
        # Measure the process that will run both comparison arms before opening the archive.
        from research.chatgpt_dt_r1.replay_numerics import HASWELL_AVX2_RUNTIME, reported_runtime

        order_native_runtime = reported_runtime()
        if order_native_runtime != HASWELL_AVX2_RUNTIME:
            return dict(schema=ORDER_ONLY_SCHEMA, scope=ORDER_ONLY_SCOPE, day_jst=day,
                state='HOLD_ORDER_HALF_LAP_AVX2_RUNTIME_UNVERIFIED', native_runtime=order_native_runtime,
                required_native_runtime=dict(HASWELL_AVX2_RUNTIME), requested_archive_commit=order_half_lap_avx2_archive,
                trial_producer_run_id=order_only_producer, reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'],
                target_result_reads=0, scoring_runs=0, provider_source_requests=0, state_writes=0,
                training_runs=0, new_forecasts=0, formal_three_way_races=0, production_promoted=False)
    profile_recovery = None
    if settle_codex_primary_profile or order_profile or profile_archive is not None:
        options = {'require_pinned_python': True} if profile_archive is not None else {}
        profile_recovery, hold = _preflight_fixed_profile_runtime(repo, day, commit, order_profile=order_profile, **options)
        if hold is not None:
            if settle_order_profile:
                hold.update(schema=ORDER_PROFILE_SETTLE_SCHEMA, scope=ORDER_PROFILE_SETTLE_SCOPE)
            elif codex_primary_avx2_archive is not None:
                hold.update(schema=CODEX_PRIMARY_SCHEMA, requested_archive_commit=profile_archive)
            elif history_avx2_archive is not None:
                hold.update(schema=DAY_SCHEMA, scope=DAY_SCOPE, requested_archive_commit=profile_archive,
                            state='HOLD_DT_HISTORY_PROFILE_RUNTIME_UNVERIFIED')
            return hold
    need(archived_day or day == DAY, 'FIRST_BATCH_ONLY')
    need(not compare_personal_history or archived_day, 'PROFILE_STUDY_REQUIRES_EXPLICIT_DAY')
    need(not compare_codex or archived_day, 'CODEX_PAIR_REQUIRES_EXPLICIT_DAY')
    if order_only_producer is not None:
        need(archived_day and not compare_personal_history and not compare_codex and
             type(order_only_producer) is str and archive.RUN.fullmatch(order_only_producer), 'ORDER_ONLY_SETTLEMENT_SCOPE')
    prior_pair_proof = None
    client = GitHubEvidenceClient()
    if codex_prior_pair_archive is not None:
        from scripts import keirin_dt_r1_prior_pair_evidence as prior_pair

        with _stage('PRIOR_PAIR_RECEIPT_UNVERIFIED'):
            prior_pair_proof = prior_pair.authenticate_prior_pair(client, day)
        trained, venues = None, None
    else:
        with _stage('FROZEN_MODEL_UNVERIFIED'):
            trained, venues = shadow.load_frozen(repo)
    with TemporaryDirectory(prefix='dt-settle-', dir=root) as tmp, ExitStack() as contexts:
        work = Path(tmp)
        with _stage('ARCHIVE_FETCH_UNVERIFIED'):
            archive._cmd(work, 'init', '--quiet', '--template=')
            archive._cmd(work, 'remote', 'add', 'origin', f'https://github.com/{archive.REPO}.git')
            archive._cmd(work, 'config', '--local', 'remote.origin.promisor', 'true')
            archive._cmd(work, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
            result_tip = tip = records.fetch_partial_head(work, with_ancestry=True)
            fixed_archive = profile_archive or order_half_lap_avx2_archive or codex_prior_pair_archive
            if fixed_archive is not None:
                records._check_archive_commit(work, fixed_archive)
                result_tip = tip = fixed_archive
            elif probability_audit_archive is not None:
                records._check_archive_commit(work, probability_audit_archive)
                tip = probability_audit_archive
            elif diagnose_primary_numerics:
                records._check_archive_commit(work, PRIMARY_NUMERICS_ARCHIVE)
                tip = PRIMARY_NUMERICS_ARCHIVE
                if settle_codex_primary_profile:
                    records._check_archive_commit(work, CODEX_PROFILE_ARCHIVE)
            elif order_profile:
                records._check_archive_commit(work, ORDER_PROFILE_ARCHIVE)
                tip = ORDER_PROFILE_ARCHIVE
        legacy = _legacy_batch(work, tip, client, contexts) if day == DAY and order_only_producer is None else None
        with _stage('REGISTRY_REPLAY_UNVERIFIED'):
            current = records.RecordStore(work, day, index_commit=tip, reuse_owner_key=archived_day)
        if prior_pair_proof is not None:
            base_pin = prior_pair_proof['prior_forecast_archive_commit']
            with _stage('PRIOR_PAIR_ORIGINAL_TREES_UNVERIFIED'):
                records._check_archive_commit(work, base_pin)
                source = records.RecordStore(work, day, index_commit=base_pin, reuse_owner_key=True)
                prior_pair.verify_unchanged_originals(work, source, current)
            result = _score_archived_day(work, current, owner_private_pem, trained, venues, client, now, legacy,
                codex_repo=repo, progress=progress, prior_pair_proof=prior_pair_proof)
            paired = result['metrics']['paired_codex']
            state = ('DT_CODEX_PRIOR_PAIR_RESCORED' if paired.get('official_scorable_pairs', 0)
                     else 'HOLD_NO_VERIFIED_CODEX_PRIOR_RESULT')
            result.pop('pdca', None)
            result['owner_originals_restored'] = result.pop('owner_originals_replayed')
            return dict(schema=CODEX_PRIOR_SCHEMA, scope=CODEX_PRIOR_SCOPE, day_jst=day, state=state,
                **result, **prior_pair_proof, forecast_archive_commit=base_pin, result_archive_commit=tip,
                reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'],
                primary_forecasts_recomputed=0, provider_source_requests=0, state_writes=0,
                new_forecasts=0, training_runs=0, formal_three_way_races=0, production_promoted=False)
        if order_profile:
            settlement = {}
            if settle_order_profile:
                with _stage('ORDER_PROFILE_RESULT_ARCHIVE_UNVERIFIED'):
                    settlement = dict(result_store=records.RecordStore(work, day, index_commit=result_tip,
                                                                      reuse_owner_key=True), now=now)
            result = _diagnose_order_profile(work, current, owner_private_pem, trained, venues, client, repo=repo,
                recovery=profile_recovery, progress=progress, **settlement)
            if settle_order_profile:
                state = ('DT_ORDER_PROFILE_RESULTS_SCORED' if result.get('common_official_scorable', 0)
                         else 'HOLD_NO_VERIFIED_ORDER_PROFILE_PAIR')
                return dict(schema=ORDER_PROFILE_SETTLE_SCHEMA, scope=ORDER_PROFILE_SETTLE_SCOPE,
                    state=state, day_jst=day, **result, forecast_archive_commit=tip, result_archive_commit=result_tip,
                    reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'],
                    python_version='.'.join(map(str, sys.version_info[:3])), provider_source_requests=0,
                    state_writes=0, new_forecasts=0, training_runs=0, formal_three_way_races=0, production_promoted=False)
            state = ('DT_ORDER_PROFILE_DIAGNOSED' if result['fixed_baseline_exact']
                     else 'HOLD_ORDER_PROFILE_BASELINE_UNVERIFIED')
            return dict(schema=ORDER_PROFILE_SCHEMA, scope=ORDER_PROFILE_SCOPE, state=state, day_jst=day, **result,
                forecast_archive_commit=tip, reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'],
                python_version='.'.join(map(str, sys.version_info[:3])), target_result_reads=0, scoring_runs=0,
                provider_source_requests=0, state_writes=0, new_forecasts=0, training_runs=0,
                formal_three_way_races=0, production_promoted=False)
        if diagnose_primary_numerics:
            from research.chatgpt_dt_r1.replay_numerics import ExactReplayRecovery

            pair_options = {}
            if settle_codex_primary_profile:
                with _stage('CODEX_PROFILE_ARCHIVE_UNVERIFIED'):
                    pair_options = dict(codex_repo=repo, profile_result_store=records.RecordStore(
                        work, day, index_commit=result_tip, reuse_owner_key=True), profile_codex_store=records.RecordStore(
                            work, day, index_commit=CODEX_PROFILE_ARCHIVE, reuse_owner_key=True))
            if profile_recovery is None:
                profile_recovery = ExactReplayRecovery(repo, report_profiles=True,
                    confirm_haswell_avx2=confirm_primary_profile)
            result = _score_archived_day(work, current, owner_private_pem, trained, venues, client, now,
                None, progress=progress, exact_replay=profile_recovery, diagnose_primary_numerics=True,
                confirm_primary_profile=confirm_primary_profile, **pair_options)
            if settle_codex_primary_profile:
                paired = result.get('metrics', {}).get('paired_codex', {})
                state = ('DT_CODEX_PROFILE_PAIR_SCORED' if paired.get('official_scorable_pairs', 0)
                         else 'HOLD_NO_VERIFIED_CODEX_PROFILE_PAIR')
                return dict(schema=CODEX_PROFILE_SETTLEMENT_SCHEMA, scope=CODEX_PRIMARY_SCOPE, day_jst=day, state=state,
                    **result, forecast_archive_commit=tip, codex_forecast_archive_commit=CODEX_PROFILE_ARCHIVE,
                    result_archive_commit=result_tip, reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'],
                    python_version='.'.join(map(str, sys.version_info[:3])), provider_source_requests=0, state_writes=0,
                    training_runs=0, new_forecasts=0, formal_three_way_races=0, production_promoted=False)
            state = ('DT_PRIMARY_NUMERICS_DIAGNOSED' if result['no_history_control']['unverified'] <
                     result['independently_timed_candidates'] else 'HOLD_PRIMARY_NUMERICS_NO_VERIFIED_INPUTS')
            schema = PRIMARY_NUMERICS_SCHEMA
            if confirm_primary_profile:
                schema = PRIMARY_PROFILE_SCHEMA
                state = ('DT_PRIMARY_PROFILE_CONFIRMED' if result['primary']['alternate_exact']
                         else 'HOLD_PRIMARY_PROFILE_NOT_CONFIRMED')
                result['python_version'] = '.'.join(map(str, sys.version_info[:3]))
            return dict(schema=schema, scope=PRIMARY_NUMERICS_SCOPE, day_jst=day, state=state,
                        **result, forecast_archive_commit=tip, reader_code_commit=commit,
                        reader_run_id=os.environ['GITHUB_RUN_ID'], provider_source_requests=0, state_writes=0,
                        training_runs=0, new_forecasts=0, scoring_runs=0, formal_three_way_races=0,
                        production_promoted=False)
        if order_only_producer is not None:
            result = _score_order_only_day(work, current, owner_private_pem, trained, venues, client, now,
                                           repo=repo, producer_run=order_only_producer, progress=progress,
                                           compare_order_half_lap=compare_order_half_lap,
                                           diagnose_order_numerics=diagnose_order_numerics,
                                           prospective_order_half_lap=prospective_order_half_lap)
            scope_fields = dict(schema=ORDER_ONLY_SCHEMA, scope=ORDER_ONLY_SCOPE)
        elif archived_day:
            if progress is not None:
                progress('ARCHIVE_LOADED')
            personal = None
            if compare_personal_history:
                from research.chatgpt_dt_r1.official_personal_study import OfficialPersonalStudy
                personal = OfficialPersonalStudy(trained, venues)
            exact_replay = profile_recovery
            if exact_replay is None and (recover_exact_numerics or compare_codex_primary_only):
                from research.chatgpt_dt_r1.replay_numerics import ExactReplayRecovery
                exact_replay = (ExactReplayRecovery(repo, confirm_haswell_avx2=True)
                                if fixed_probability_profile else ExactReplayRecovery(repo))
            history_options = {}
            if history_avx2_archive is not None and probability_audit_archive is None:
                from research.chatgpt_dt_r1.replay_numerics import ExactReplayRecovery

                history_options['control_exact_replay'] = ExactReplayRecovery(repo, report_profiles=True,
                    confirm_haswell_avx2=True, confirmed_role='no_history_control')
                history_options['back_exact_replay'] = ExactReplayRecovery(repo, confirm_haswell_avx2=True,
                                                                          confirmed_role='back_study')
            probability_audit = None
            if probability_audit_archive is not None:
                from research.chatgpt_dt_r1.fixed_one_probability_audit import seal
                context = dict(day_jst=day, model_sha256=shadow.MODEL_SHA, result_archive_commit=tip,
                               reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'])
                if probability_audit_primary_only:
                    context['replay_policy'] = EXACT_PRIMARY_POLICY
                if fixed_probability_profile:
                    context['replay_profile_reference_run_id'] = PRIMARY_PROFILE_REFERENCE_RUN
                probability_audit = partial(seal, context=context, cipher_output=probability_audit_output,
                    owner_public=owner_public, owner_private=owner_private_pem, now=now)
            result = _score_archived_day(work, current, owner_private_pem, trained, venues,
                                         client, now, legacy[:2] if legacy else None,
                                         back_trial=_lazy_back_trial(contexts, repo, root, owner_private_pem),
                                         feature_audit=None if compare_codex_primary_only else OfficialFeatureAudit(trained),
                                         personal_study=personal,
                                         codex_repo=repo if compare_codex or compare_codex_primary_only else None,
                                         progress=progress, exact_replay=exact_replay,
                                         phase_fields=None if compare_codex_primary_only else OfficialPhaseFieldAudit(),
                                         probability_audit=probability_audit,
                                         probability_cold_controls=probability_cold_controls,
                                         codex_primary_controls=codex_primary_controls, **history_options)
            scope_fields = dict(schema=DAY_SCHEMA, scope=DAY_SCOPE)
        else:
            verified, origin, retention = legacy
            manifest = verified['manifest']
            with _stage('REGISTRY_REPLAY_UNVERIFIED'):
                source = records.RecordStore(work, day, index_commit=PARENT)
                races = _load_registry(source, owner_private_pem, manifest)['registered_race_ids']
                latest = _load_registry(current, owner_private_pem)['registered_race_ids']
                need(set(races) <= set(latest), 'REGISTRY_LINEAGE')
            cache = {}
            result = _score_registered(races, day, manifest['entries'], origin['eligible_slots'],
                origin['held_slots'], lambda e, rid: _forecast_from_original(e,
                    (Path(verified['directory']) / e['cipher']['file']).read_bytes(),
                    manifest, source, rid, owner_private_pem, trained, venues, client, cache),
                lambda rid: _result_row(current, rid, owner_private_pem, source.index['originals'].get(rid), now()))
            scope_fields = dict(schema=SCHEMA, scope=FIRST_SCOPE, retention=retention, producer_run_id=PRODUCER,
                independent_readback_run_id=READER, independent_server_evidence_at=origin['latest_server_evidence_at'],
                minimum_margin_seconds=origin['minimum_margin_seconds'], latest_registry_races=len(latest),
                added_after_frozen_registry=len(set(latest) - set(races)))
        if probability_audit_archive is not None:
            from research.chatgpt_dt_r1.replay_numerics import numerical_runtime

            audit_receipt = result['fixed_one_probability_audit']
            scope_fields = dict(schema=AUDIT_SCHEMA, scope=AUDIT_SCOPE)
            state = ('DT_FIXED_ONE_PROBABILITY_AUDIT_SEALED' if audit_receipt['state'] == 'SEALED'
                     else 'HOLD_NO_VERIFIED_PROBABILITY_OUTCOME')
            # A caller may pin an older revision; do not publish score changes across revisions.
            try:
                runtime = numerical_runtime()
            except (OSError, ValueError, TypeError, KeyError):
                runtime = dict(exp_kernel=None, blas_kernel=None, blas_threads=None)
            result = dict(registered_races=result['registered_races'],
                          independently_timed_candidates=result['independently_timed_candidates'],
                          official_normal_results=result['result_states'].get('VERIFIED_NORMAL', 0),
                          forecast_holds=result['forecast_holds'],
                          forecast_replay_diagnostics=result['forecast_replay_diagnostics'],
                          exact_numerical_replay=result['exact_numerical_replay'], numerical_runtime=runtime,
                          fixed_one_probability_audit=audit_receipt)
            if probability_cold_controls is not None:
                encountered = probability_cold_controls['encountered']
                replayed = probability_cold_controls['primary_replayed']
                need(0 <= replayed <= encountered <= result['independently_timed_candidates'],
                     'PROBABILITY_PRIMARY_ONLY_DENOMINATOR')
                result['primary_only_cold_controls'] = dict(
                    encountered=encountered, primary_replayed=replayed, primary_held=encountered - replayed)
        elif diagnose_order_numerics:
            scope_fields = dict(schema=ORDER_NUMERICS_SCHEMA, scope=ORDER_NUMERICS_SCOPE)
            state, result['order_only_numerics_state'] = _numerical_diagnosis_state(result)
        elif compare_codex_primary_only:
            scope_fields = dict(schema=CODEX_PRIMARY_SCHEMA, scope=CODEX_PRIMARY_SCOPE)
            result['exact_primary_comparison'] = _codex_primary_denominators(result, codex_primary_controls)
            result.pop('pdca')
            paired = result['metrics']['paired_codex']
            state = ('DT_CODEX_PRIMARY_PAIR_SCORED' if paired.get('official_scorable_pairs', 0)
                     else 'HOLD_NO_VERIFIED_CODEX_PRIMARY_PAIR')
        elif prospective_order_half_lap:
            state = ('DT_ORDER_HALF_LAP_PROSPECTIVE_SCORED'
                     if result['order_half_lap_study'].get('common_official_scorable', 0)
                     else 'HOLD_NO_VERIFIED_PROSPECTIVE_HALF_LAP_PAIR')
        else:
            state = ('DT_OFFICIAL_RESULTS_SCORED' if result['metrics']['predicted_evaluable']
                     else 'HOLD_NO_VERIFIED_PREDICTED_RESULT')
        if profile_archive is not None:
            # The preflight measured this native runtime before loading the archive.
            result.update(forecast_archive_commit=tip, native_runtime=dict(CODEX_PROFILE_NATIVE_RUNTIME),
                          python_version='.'.join(map(str, sys.version_info[:3])))
        if order_native_runtime is not None:
            result.update(forecast_archive_commit=tip, native_runtime=order_native_runtime,
                          python_version='.'.join(map(str, sys.version_info[:3])))
        return dict(**scope_fields, day_jst=day, state=state,
            **result, result_archive_commit=tip,
            reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'],
            video_required=False, provider_source_requests=0, state_writes=0,
            training_runs=0, new_forecasts=0, formal_three_way_races=0,
            confidence='HOLD', payout_evaluation='NOT_RUN', production_promoted=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--owner-public-pem', type=Path, required=True)
    parser.add_argument('--day', help='Explicit JST day to settle all registered slots')
    parser.add_argument('--compare-personal-history', action='store_true',
                        help='In-memory retrospective comparison on that explicit day')
    parser.add_argument('--compare-codex', action='store_true', help='Score both independently retained first originals')
    parser.add_argument('--compare-codex-primary-only', action='store_true',
                        help='Compare exactly replayed first originals, holding auxiliary cold market differences')
    parser.add_argument('--codex-primary-avx2-archive',
                        help='Pin both archives for measured Haswell/AVX2 DT-R1 retries in a primary Codex comparison')
    parser.add_argument('--codex-prior-pair-archive',
                        help='Pin a new result archive for the previously certified DT-R1 and Codex original pair')
    parser.add_argument('--history-avx2-archive',
                        help='Pin both archives and replay the frozen DT-R1 history control with measured AVX2')
    parser.add_argument('--order-only-producer', help='Score this independently retained order-only comparison batch')
    half_lap = parser.add_mutually_exclusive_group()
    half_lap.add_argument('--compare-order-half-lap', action='store_true',
                        help='In-memory after-the-fact comparison on retained order-only originals')
    half_lap.add_argument('--settle-prospective-order-half-lap', action='store_true',
                        help='Compare only half-lap alternatives sealed in their first originals')
    parser.add_argument('--order-half-lap-avx2-archive',
                        help='Pin the archive for prospective half-lap comparison on measured Haswell/AVX2')
    parser.add_argument('--diagnose-order-numerics', action='store_true',
                        help='Probe archived control markets without opening target race results')
    parser.add_argument('--diagnose-order-profile', action='store_true',
                        help='Check the pinned 11/30 fixed-106 sample on its native profile without results')
    parser.add_argument('--settle-order-profile', action='store_true',
                        help='Score the pinned 11/30 fixed-106 second batch after all exact replays')
    parser.add_argument('--diagnose-primary-numerics', action='store_true',
                        help='Diagnose the 11/30 frozen primary originals without opening target race results')
    parser.add_argument('--confirm-primary-profile', action='store_true',
                        help='Confirm only the pinned 11/30 Haswell and AVX2 profile')
    parser.add_argument('--settle-codex-primary-profile', action='store_true',
                        help='Score the pinned pre-cutoff pair only after every primary replay is authenticated')
    parser.add_argument('--recover-exact-numerics', action='store_true',
                        help='Try bounded numerical profiles on exact replay mismatches for the explicit day')
    parser.add_argument('--probability-audit-archive', help='Immutable result archive for the owner-only audit')
    parser.add_argument('--probability-audit-output', type=Path, help='Write only the sealed fixed-one probability audit')
    parser.add_argument('--probability-audit-primary-only', action='store_true',
                        help='Require exact primary replay and report deferred cold market hash differences')
    args = parser.parse_args(argv)
    if (args.diagnose_order_profile or args.settle_order_profile) and (
            args.day != PRIMARY_NUMERICS_DAY or args.order_only_producer != ORDER_PROFILE_PRODUCER):
        parser.error('order profile requires the pinned day and producer')
    if args.diagnose_order_profile and args.settle_order_profile:
        parser.error('select only one order profile mode')
    if args.settle_codex_primary_profile and not (args.diagnose_primary_numerics and args.confirm_primary_profile):
        parser.error('--settle-codex-primary-profile requires the pinned primary replay')
    if args.confirm_primary_profile and not args.diagnose_primary_numerics:
        parser.error('--confirm-primary-profile requires --diagnose-primary-numerics')
    if args.diagnose_primary_numerics and (args.day != PRIMARY_NUMERICS_DAY or any((args.compare_codex,
            args.compare_codex_primary_only, args.compare_personal_history, args.order_only_producer is not None,
            args.compare_order_half_lap, args.diagnose_order_numerics, args.settle_prospective_order_half_lap,
            args.recover_exact_numerics, args.probability_audit_primary_only, args.probability_audit_archive is not None,
            args.probability_audit_output is not None))):
        parser.error('--diagnose-primary-numerics requires only the pinned --day')
    if args.compare_codex_primary_only and (not args.day or any((args.compare_codex, args.compare_personal_history,
            args.order_only_producer is not None, args.compare_order_half_lap, args.diagnose_order_numerics,
            args.settle_prospective_order_half_lap, args.recover_exact_numerics, args.probability_audit_primary_only,
            args.probability_audit_archive is not None, args.probability_audit_output is not None))):
        parser.error('--compare-codex-primary-only requires --day without other studies')
    if args.codex_primary_avx2_archive is not None and (
            not args.compare_codex_primary_only or not args.day or
            not archive.COMMIT.fullmatch(args.codex_primary_avx2_archive)):
        parser.error('--codex-primary-avx2-archive requires a full archive SHA, --compare-codex-primary-only and --day')
    if args.codex_prior_pair_archive is not None and (
            not args.compare_codex_primary_only or not args.day or args.codex_primary_avx2_archive is not None
            or not archive.COMMIT.fullmatch(args.codex_prior_pair_archive)):
        parser.error('--codex-prior-pair-archive requires a full SHA and --compare-codex-primary-only with --day')
    if args.history_avx2_archive is not None and (
            not args.recover_exact_numerics or not args.day or not archive.COMMIT.fullmatch(args.history_avx2_archive)
            or not ((args.probability_audit_archive is None and args.probability_audit_output is None)
                    or (args.probability_audit_primary_only
                        and args.probability_audit_archive == args.history_avx2_archive))):
        parser.error('--history-avx2-archive requires a full archive SHA, --recover-exact-numerics and --day; '
                     'a combined probability audit requires --probability-audit-primary-only and the same archive SHA')
    if args.order_half_lap_avx2_archive is not None and (
            not args.settle_prospective_order_half_lap or not archive.COMMIT.fullmatch(args.order_half_lap_avx2_archive)):
        parser.error('--order-half-lap-avx2-archive requires a full archive SHA and --settle-prospective-order-half-lap')
    if args.compare_order_half_lap and (not args.day or not args.order_only_producer):
        parser.error('--compare-order-half-lap requires --day and --order-only-producer')
    if args.settle_prospective_order_half_lap and (not args.day or not args.order_only_producer or
            args.compare_personal_history or args.compare_codex):
        parser.error('--settle-prospective-order-half-lap requires --day and --order-only-producer only')
    if args.diagnose_order_numerics and (not args.day or not args.order_only_producer or any(
            (args.compare_order_half_lap, args.settle_prospective_order_half_lap,
             args.compare_personal_history, args.compare_codex))):
        parser.error('--diagnose-order-numerics requires --day and --order-only-producer only')
    if args.recover_exact_numerics and (not args.day or any(
            (args.order_only_producer, args.compare_order_half_lap, args.settle_prospective_order_half_lap,
             args.compare_personal_history, args.compare_codex, args.diagnose_order_numerics))):
        parser.error('--recover-exact-numerics requires --day without other comparisons')
    if args.probability_audit_primary_only and not all((args.recover_exact_numerics,
            args.probability_audit_archive, args.probability_audit_output)):
        parser.error('--probability-audit-primary-only requires a pinned fixed-one probability audit')
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()

    def report_stage(stage):
        print(f'DT_R1_SETTLEMENT_STAGE {stage}', file=sys.stderr, flush=True)

    try:
        report = run_settlement(repo=args.repo, private_root=args.private_root,
            owner_public_pem=args.owner_public_pem, owner_private_pem=private,
            day=args.day if args.day is not None else DAY, archived_day=args.day is not None,
            compare_personal_history=args.compare_personal_history, compare_codex=args.compare_codex,
            compare_codex_primary_only=args.compare_codex_primary_only,
            codex_primary_avx2_archive=args.codex_primary_avx2_archive,
            codex_prior_pair_archive=args.codex_prior_pair_archive,
            history_avx2_archive=args.history_avx2_archive,
            order_half_lap_avx2_archive=args.order_half_lap_avx2_archive,
            diagnose_primary_numerics=args.diagnose_primary_numerics,
            confirm_primary_profile=args.confirm_primary_profile,
            settle_codex_primary_profile=args.settle_codex_primary_profile,
            order_only_producer=args.order_only_producer, compare_order_half_lap=args.compare_order_half_lap,
            diagnose_order_numerics=args.diagnose_order_numerics,
            diagnose_order_profile=args.diagnose_order_profile,
            settle_order_profile=args.settle_order_profile,
            prospective_order_half_lap=args.settle_prospective_order_half_lap,
            recover_exact_numerics=args.recover_exact_numerics,
            probability_audit_archive=args.probability_audit_archive,
            probability_audit_output=args.probability_audit_output,
            probability_audit_primary_only=args.probability_audit_primary_only, progress=report_stage)
    except Exception as error:
        reason = (error.reason if isinstance(error, SettlementError)
                  else 'RUNTIME_OR_ORIGINAL_AUTHENTICATION_FAILED')
        if args.settle_order_profile:
            schema, scope = ORDER_PROFILE_SETTLE_SCHEMA, ORDER_PROFILE_SETTLE_SCOPE
        elif args.diagnose_order_profile:
            schema, scope = ORDER_PROFILE_SCHEMA, ORDER_PROFILE_SCOPE
        elif args.settle_codex_primary_profile:
            schema, scope = CODEX_PROFILE_SETTLEMENT_SCHEMA, CODEX_PRIMARY_SCOPE
        elif args.confirm_primary_profile:
            schema, scope = PRIMARY_PROFILE_SCHEMA, PRIMARY_NUMERICS_SCOPE
        elif args.diagnose_primary_numerics:
            schema, scope = PRIMARY_NUMERICS_SCHEMA, PRIMARY_NUMERICS_SCOPE
        elif args.codex_prior_pair_archive is not None:
            schema, scope = CODEX_PRIOR_SCHEMA, CODEX_PRIOR_SCOPE
        elif args.compare_codex_primary_only:
            schema, scope = CODEX_PRIMARY_SCHEMA, CODEX_PRIMARY_SCOPE
        elif args.probability_audit_archive is not None or args.probability_audit_output is not None:
            schema, scope = AUDIT_SCHEMA, AUDIT_SCOPE
        elif args.diagnose_order_numerics:
            schema, scope = ORDER_NUMERICS_SCHEMA, ORDER_NUMERICS_SCOPE
        elif args.order_only_producer:
            schema, scope = ORDER_ONLY_SCHEMA, ORDER_ONLY_SCOPE
        else:
            schema, scope = (DAY_SCHEMA, DAY_SCOPE) if args.day is not None else (SCHEMA, FIRST_SCOPE)
        report = dict(schema=schema, scope=scope,
            state='HOLD_SETTLEMENT_RUNTIME_OR_ORIGIN_UNVERIFIED', registered_races=None,
            reason=reason, production_promoted=False,
            formal_three_way_races=0, provider_source_requests=0, state_writes=0)
        requested_archive = args.codex_prior_pair_archive or args.codex_primary_avx2_archive or args.history_avx2_archive
        if requested_archive is not None:
            report['requested_archive_commit'] = requested_archive
        if args.diagnose_order_profile or (args.diagnose_primary_numerics and not args.settle_codex_primary_profile):
            report.update(target_result_reads=0, scoring_runs=0, training_runs=0, new_forecasts=0)
    finally:
        private = b''
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0 if report['state'] in ('DT_OFFICIAL_RESULTS_SCORED', 'DT_ORDER_NUMERICS_DIAGNOSED',
                                    'DT_FIXED_ONE_PROBABILITY_AUDIT_SEALED',
                                    'DT_ORDER_HALF_LAP_PROSPECTIVE_SCORED', 'DT_CODEX_PRIMARY_PAIR_SCORED',
                                    'DT_CODEX_PRIOR_PAIR_RESCORED',
                                    'DT_PRIMARY_NUMERICS_DIAGNOSED', 'DT_PRIMARY_PROFILE_CONFIRMED',
                                    'DT_CODEX_PROFILE_PAIR_SCORED', 'DT_ORDER_PROFILE_DIAGNOSED',
                                    'DT_ORDER_PROFILE_RESULTS_SCORED') else 2


if __name__ == '__main__':
    raise SystemExit(main())
