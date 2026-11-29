"""Restore an authenticated DT-R1 order-only original before reading any results."""
from contextlib import contextmanager
from hashlib import sha256

import numpy as np

from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1 import official_inputs, order_only_future_candidate
from research.chatgpt_dt_r1.features import FEATURE_NAMES
from research.chatgpt_dt_r1.future_batch_retention import _check_cipher
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.pipeline import validate_prediction_inputs
from research.chatgpt_dt_r1.policy import clock, digest
from research.chatgpt_dt_r1.replay_forecast_diagnostics import classify_difference
from scripts import keirin_dt_r1_future_shadow as shadow


HALF_LAP_COLUMNS = frozenset((
    'history_half_lap_mean', 'history_half_lap_log', 'history_half_lap_missing',
    'history_venue_half_lap_mean', 'history_venue_half_lap_log', 'history_venue_half_lap_missing',
))
HALF_LAP_UNCHANGED_COLUMNS = tuple(i for i, name in enumerate(FEATURE_NAMES) if name not in HALF_LAP_COLUMNS)
HALF_LAP_HOLD_REASONS = frozenset('ORDER_ONLY_REPLAY_' + reason for reason in (
    'HALF_LAP_HISTORY_CHANGED', 'HALF_LAP_CARD_CHANGED', 'HALF_LAP_FEATURES_CHANGED', 'HALF_LAP_UNVERIFIED',
))


class OrderOnlyReplayError(ValueError):
    """A safe reason code for withholding an unreplayable research forecast."""

    def __init__(self, reason, *, diagnostic=None):
        super().__init__(reason)
        self.diagnostic = diagnostic


def _need(ok, reason):
    if not ok:
        raise OrderOnlyReplayError('ORDER_ONLY_REPLAY_' + reason)


@contextmanager
def _stage(reason):
    try:
        yield
    except OrderOnlyReplayError:
        raise
    except Exception:
        raise OrderOnlyReplayError('ORDER_ONLY_REPLAY_' + reason) from None


def _check_manifest(manifest, entry, source, rid, *, order_only):
    report = manifest['summary']
    registry = {name: source.index['registry'][name] for name in ('evidence_sha256', 'cipher_sha256')}
    _need(manifest['schema'] == shadow.SCHEMA and
          manifest['model'] == shadow.shadow_identity(order_only=order_only) and
          report['scope'] == shadow._report_scope(False, order_only) and
          report['schema'] == shadow.shadow_summary_schema(order_only=order_only) and
          report['production_promoted'] is False and report['confidence'] == 'HOLD',
          'MANIFEST_IDENTITY')
    _need(report['day_jst'] == source.day and report['source_archive_commit'] == source.head and
          manifest['registry'] == registry, 'SOURCE_MANIFEST_BINDING')
    slot = shadow.slot(source.day, rid)
    _need(entry['slot_sha256'] == slot and
          [item for item in manifest['entries'] if item['slot_sha256'] == slot] == [entry] and
          entry['state'] == shadow.READY and entry['reason'] is None and
          entry['source_admitted'] is True, 'MANIFEST_SLOT')
    return report


def _check_clocks(entry, report, day, cutoff):
    clocks = entry['clocks']
    times = [clock(clocks[key]) for key in shadow.CLOCK_FIELDS]
    _need(set(clocks) == set(shadow.CLOCK_FIELDS) | {'cutoff_at'} and
          clocks['cutoff_at'] == cutoff and shadow._same_day(clock(cutoff), day) and
          all(shadow._same_day(at, day) for at in times) and times == sorted(times) and
          shadow._timely(times[-1], cutoff) and
          clock(report['started_at']) <= times[0] <= times[-1] <= clock(report['finished_at']),
          'CLOCK_BINDING')
    return clocks


def _check_feature_bindings(row, entry, rid, day, cutoff, input_at, count):
    pins = entry['bindings']
    _need(row['race_id'] == rid and row['day'] == day and row['cutoff_at'] == cutoff and
          row['context_as_of'] == input_at and len(row['feature_names']) == count and
          row['input_sha256'] == pins['input_sha256'] and
          row['feature_input_sha256'] == pins['feature_input_sha256'] and
          row['source_attestation_sha256'] == pins['source_receipt_sha256'],
          'FEATURE_BINDINGS')


def _half_lap_support(ordinary, timed, target):
    ordinary_rows, timed_rows = ordinary['history_records'], timed['history_records']
    without_timing = [dict(item, result_rows=[dict(result, half_lap_seconds=None)
                      for result in item['result_rows']]) for item in timed_rows]
    _need(ordinary_rows == without_timing, 'HALF_LAP_HISTORY_CHANGED')
    target_ids = {rider['official_registration_id'] for rider in target['riders']}
    race_exposures = finish_exposures = 0
    for past in timed_rows:
        cars = {rider['car'] for rider in past['riders'] if rider['official_registration_id'] in target_ids}
        present = sum(item.get('half_lap_seconds') is not None and item['car'] in cars
                      for item in past['result_rows'])
        race_exposures += present > 0
        finish_exposures += present
    return race_exposures, finish_exposures


def _half_lap_comparison(row, ordinary, timed, source_verifier, *, payload, original, input_at,
                         prediction_at, trained):
    race_exposures, finish_exposures = _half_lap_support(ordinary, timed, row)
    comparison = order_only_future_candidate.prepare(payload, original, prediction_at=input_at,
        source_verifier=source_verifier, **timed)
    excluded = {'features', 'feature_input_sha256', 'history_evidence'}
    _need({k: v for k, v in row.items() if k not in excluded} ==
          {k: v for k, v in comparison.items() if k not in excluded}, 'HALF_LAP_CARD_CHANGED')
    base_support = row['history_evidence']['official_support']
    alternate_support = comparison['history_evidence']['official_support']
    _need(all(base_support[key] == alternate_support[key] for key in ('history_races', 'status')),
          'HALF_LAP_HISTORY_CHANGED')
    _need(len(FEATURE_NAMES) - len(HALF_LAP_UNCHANGED_COLUMNS) == len(HALF_LAP_COLUMNS) and
          np.array_equal(row['features'][:, HALF_LAP_UNCHANGED_COLUMNS],
                         comparison['features'][:, HALF_LAP_UNCHANGED_COLUMNS]), 'HALF_LAP_FEATURES_CHANGED')
    forecast = order_only_future_candidate.forecast(trained, comparison, prediction_at=prediction_at)
    return dict(forecast=forecast, features_changed=not np.array_equal(row['features'], comparison['features']),
                prior_timed_race_exposures=race_exposures, prior_timed_rider_finish_exposures=finish_exposures)


def replay_order_only(entry, raw, manifest, source, rid, private, trained, client, cache, *,
                      baseline_entry, baseline_manifest, baseline_row,
                      official_history=None, read_forecast_evidence=None, prefix_trials=None,
                      half_lap_history=None, half_lap_trials=None):
    """Verify both slot bindings and restore the candidate's exact sealed forecast in memory.

    The caller authenticates both retained namespaces and independently replays
    the baseline to obtain baseline_row before invoking this comparison.
    """
    with _stage('MANIFEST_UNVERIFIED'):
        report = _check_manifest(manifest, entry, source, rid, order_only=True)
        baseline_report = _check_manifest(baseline_manifest, baseline_entry, source, rid, order_only=False)
        peer = {name: report[name] for name in shadow.CODEX_PEER_FIELDS}
        _need(peer == dict(dt_producer_run_id=baseline_report['reader_run_id'],
                           dt_manifest_sha256=sha256(codec._canonical(baseline_manifest)).hexdigest()) and
              baseline_report['reader_run_id'] != report['reader_run_id'], 'BASELINE_PEER')
        meta = source.index['originals'][rid]
        cutoff = meta['cutoff_at']
    with _stage('CLOCK_UNVERIFIED'):
        clocks = _check_clocks(entry, report, source.day, cutoff)
        baseline_clocks = _check_clocks(baseline_entry, baseline_report, source.day, cutoff)
        input_at = baseline_clocks['input_at']
        _need(clock(input_at) <= clock(clocks['input_at']), 'BASELINE_CLOCK')
    with _stage('CIPHER_UNVERIFIED'):
        _check_cipher(raw, entry, source.day)
        saved = (read_forecast_evidence(raw) if read_forecast_evidence is not None
                 else codec.decrypt_evidence(raw, private))
        _need(type(saved) is dict and
              sha256(codec._canonical(saved)).hexdigest() == entry['cipher']['plaintext_sha256'],
              'PLAINTEXT_BINDING')
    with _stage('SOURCE_UNVERIFIED'):
        expected_metadata = dict(schema=shadow.ORDER_ONLY_PRIVATE_SCHEMA,
            day_jst=source.day, race_id=rid, observed_at=clocks['seal_started_at'],
            reader_run_id=report['reader_run_id'], reader_code_commit=report['reader_code_commit'],
            source_archive_commit=source.head, source_registry_reference=source.index['registry'],
            source_original_reference=meta, safe_report=dict(day_jst=source.day, scope=report['scope'],
                new_forecasts=1, confidence='HOLD', independently_admitted_new_forecasts=0))
        private_sections = {'shared_material', 'feature_row', 'forecast'}
        _need(digest({key: value for key, value in saved.items() if key not in private_sections}) ==
              digest(expected_metadata) and private_sections <= saved.keys(), 'SOURCE_BINDING')
        payload = source.read(meta, private)
        original, _ = records.admit_original(source, payload, private, origin_client=client, packet_cache=cache)
        _need(original['race_id'] == rid and original['day_jst'] == source.day and
              original['snapshot']['published_cutoff_at'] == cutoff, 'SOURCE_REPLAY_CHANGED')
    with _stage('FEATURE_REPLAY_UNVERIFIED'):
        _check_feature_bindings(baseline_row, baseline_entry, rid, source.day, cutoff,
                                input_at, baseline_manifest['model']['feature_count'])
        prior = OfficialHistory(source, private) if official_history is None else official_history
        proof = {}
        ordinary = prior.arguments(payload, original, input_at)
        source_verifier = shadow._source_verifier(source, payload, private, client, cache, proof,
            verified_source_receipts={} if half_lap_trials is not None else None)
        row = order_only_future_candidate.prepare(payload, original, prediction_at=input_at,
            source_verifier=source_verifier, **ordinary)
        _need(row['input_sha256'] == baseline_row['input_sha256'] and
              row['source_proof'] == baseline_row['source_proof'], 'BASELINE_SOURCE_CHANGED')
        support = row['history_evidence']['official_support']
        _need(digest(support) == digest(baseline_row['history_evidence']['official_support']),
              'BASELINE_HISTORY_CHANGED')
        _check_feature_bindings(row, entry, rid, source.day, cutoff, input_at, manifest['model']['feature_count'])
        shared = dict(schema=shadow.ORDER_ONLY_MATERIAL_SCHEMA, **peer, baseline_input_at=input_at,
            source_archive_commit=source.head, source_projection_sha256=digest(official_inputs.source_projection(payload, original)),
            source_original_reference=meta, source_verification=proof,
            input_sha256=row['input_sha256'], history=support)
        if 'trifecta_prefix_trial' in saved['shared_material']:
            shared['trifecta_prefix_trial'] = order_only_future_candidate.prefix_trial(saved['forecast'])
        shared_sha = digest(shared)
        _need(shared_sha == entry['bindings']['shared_material_sha256'] == digest(saved['shared_material']),
              'MATERIAL_CHANGED')
        feature_row = dict(row, features=row['features'].tolist(), feature_names=list(row['feature_names']))
        _need(digest(records.wire(feature_row)) == digest(saved['feature_row']), 'FEATURE_ROW_CHANGED')
    with _stage('FORECAST_UNVERIFIED'):
        expected = order_only_future_candidate.forecast(
            trained, row, prediction_at=clocks['prediction_started_at'], full=True)
        validate_prediction_inputs(row, prediction_at=clocks['prediction_at'], model_meta=trained.fit_meta)
        expected.update(prediction_at=clocks['prediction_at'],
            scope=report['scope'] + '_PENDING_INDEPENDENT_READBACK',
            forecast_original_independently_read_back=False, production_promoted=False)
        replayed_forecast = records.wire(expected)
        if digest(replayed_forecast) != digest(saved['forecast']):
            raise OrderOnlyReplayError('ORDER_ONLY_REPLAY_FORECAST_CHANGED',
                                       diagnostic=classify_difference(saved['forecast'], replayed_forecast))
        if prefix_trials is not None and 'trifecta_prefix_trial' in shared:
            prefix_trials[rid] = shared['trifecta_prefix_trial']
    if half_lap_trials is not None:
        try:
            timed = half_lap_history.arguments(payload, original, input_at)
            half_lap_trials[rid] = _half_lap_comparison(row, ordinary, timed, source_verifier,
                payload=payload, original=original, input_at=input_at,
                prediction_at=clocks['prediction_started_at'], trained=trained)
        except Exception as error:
            reason = str(error) if isinstance(error, OrderOnlyReplayError) else None
            half_lap_trials[rid] = dict(hold=reason if reason in HALF_LAP_HOLD_REASONS
                                        else 'ORDER_ONLY_REPLAY_HALF_LAP_UNVERIFIED')
    return saved['forecast']
