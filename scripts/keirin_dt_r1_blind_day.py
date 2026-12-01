"""Freeze a date's result-blind DT-R1 replay before reading its official results."""
import argparse
from collections import Counter
import json
import os
import re
import sys
from datetime import timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib

from race_ai import keirin_github_origin_evidence as origin
from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient, MAX_BYTES as MAX_BUNDLE_BYTES
from research.chatgpt_dt_r1 import official_inputs, public_shortlists
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.pipeline import forecast_row, summarize_predictions
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest, validate_forecast
from scripts import keirin_dt_r1_future_settle as settlement
from scripts import keirin_dt_r1_future_shadow as shadow
from scripts import keirin_official_nationwide_continuation as continuation


SCHEMA = 'DT_R1_BLIND_DAY_OFFICIAL_REPLAY_V1'
SCOPE = 'RETROSPECTIVE_RESULT_BLIND_DAILY_REPLAY'
PROSPECTIVE_SCOPE = 'PROSPECTIVE_RESULTS_UNREAD_DAILY_BASELINE'
PROSPECTIVE_BASELINE_SAVED = 'PROSPECTIVE_BASELINE_CIPHER_SAVED'
FORECAST_MARGIN = timedelta(minutes=15)
TACTICS_SCHEMA = 'DT_R1_SAVED_DAY_TACTICS_INPUT_REPLAY_V1'
TACTICS_BACK_SCHEMA = 'DT_R1_SAVED_DAY_TACTICS_INPUT_REPLAY_V2'
TACTICS_SCOPE = 'SAVED_OFFICIAL_PRE_RACE_TACTICS_INPUT_AUDIT'
LINE_HOLD_SCHEMA = 'DT_R1_BLIND_DAY_LINE_HOLD_SUPPLEMENT_V1'
LINE_HOLD_SCOPE = 'RESULT_BLIND_OFFICIAL_STARTERS_WITH_UNRESOLVED_LINE'

_CIPHER_MEMBER = 'dt-r1-blind-day.sealed.json'
_WORKFLOW = '.github/workflows/keirin-result-live.yml'
_RESCORE_POLICY = origin.OriginPolicy(
    allowed_events=('workflow_dispatch',),
    producer_workflow_path=_WORKFLOW, readback_workflow_path=_WORKFLOW,
    producer_job_name='observe-results', readback_job_name='observe-results',
    producer_artifact_name='keirin-dt-r1-blind-day-cipher-{run_id}',
    readback_artifact_name='keirin-result-live-receipt-{run_id}',
    producer_report_member=_CIPHER_MEMBER, readback_report_member='summary.json',
)


def _earliest_cutoff(rows):
    earliest = min((clock(row['cutoff_at']) for row in rows), default=None)
    settlement.need(earliest is not None, 'BLIND_DAY_BASELINE_EMPTY')
    return earliest


def evaluate_day(day, race_ids, load_forecast, freeze, load_result, *, now):
    races = sorted(race_ids)
    settlement.need(races and len(races) == len(set(races)), 'BLIND_DAY_REGISTRY')
    forecasts, picks = {}, []
    for rid in races:
        try:
            loaded = load_forecast(rid)
            if loaded is None:
                picks.append(dict(race_id=rid, forecast_status='SAVED_PRERACE_SOURCE_MISSING'))
                continue
            candidate, source_at = loaded
            forecast = validate_forecast(candidate)
            settlement.need(forecast['race_id'] == rid and forecast['day'] == day, 'BLIND_DAY_FORECAST_BINDING')
            shortlist = public_shortlists.select(forecast, cutoff_at=forecast['cutoff_at'],
                source_at=source_at, selected_at=now().isoformat())
        except (ValueError, KeyError, TypeError, OSError) as error:
            picks.append(dict(race_id=rid, forecast_status=shadow._source_failure(
                'PRERACE_SOURCE_OR_FORECAST_UNVERIFIED', error)))
            continue
        picks.append(dict(race_id=rid, forecast_status='READY', cutoff_at=forecast['cutoff_at'],
            inputs_as_of=forecast['prediction_at'], adaptive_trifecta_points=len(shortlist['tickets']),
            trifecta_top12=[ticket['cars'] for ticket in forecast['trifectas'][:12]],
            exacta_top2=[ticket['cars'] for ticket in forecast['exactas'][:2]]))
        forecasts[rid] = forecast

    scope = PROSPECTIVE_SCOPE if load_result is None else SCOPE
    packet = dict(schema=SCHEMA, scope=scope, day_jst=day, model_id=public_shortlists.MODEL,
                  model_sha256=public_shortlists.MODEL_SHA, selection_policy=public_shortlists.POLICY,
                  forecasts_frozen_at=now().isoformat(), races=picks)
    if load_result is None:
        earliest = _earliest_cutoff(forecasts.values())
        deadline = earliest - FORECAST_MARGIN
        settlement.need(clock(packet['forecasts_frozen_at']) <= deadline, 'BLIND_DAY_BASELINE_T15')
    projection_sha = digest(packet)
    cipher_sha = checked_sha(freeze(packet, forecasts))
    settlement.need(projection_sha == digest(packet), 'BLIND_DAY_FREEZE_CHANGED')
    if load_result is not None:
        return _score_frozen(packet, forecasts, cipher_sha, load_result)
    settlement.need(now() <= deadline, 'BLIND_DAY_BASELINE_T15')
    return dict(_freeze_summary(packet, forecasts, cipher_sha), state=PROSPECTIVE_BASELINE_SAVED,
                earliest_forecast_cutoff_at=earliest.astimezone(continuation.form.JST).isoformat(),
                official_scorable=0, common_scorable=0, target_result_reads=0)


def _freeze_summary(packet, forecasts, cipher_sha):
    picks = packet['races']
    return dict({key: value for key, value in packet.items() if key != 'races'},
                projection_sha256=digest(packet), forecast_cipher_sha256=cipher_sha,
                registered_races=len(picks), forecast_races=len(forecasts),
                forecast_holds=dict(Counter(pick['forecast_status'] for pick in picks if pick['forecast_status'] != 'READY')),
                target_result_reads_before_freeze=0, formal_three_way_races=0, production_promoted=False)


def _score_frozen(packet, forecasts, cipher_sha, load_result):
    day, picks = packet['day_jst'], packet['races']
    outcomes = []
    adaptive_hits = 0
    for pick in picks:
        rid = pick['race_id']
        outcome = load_result(rid)
        settlement.need(outcome['race_id'] == rid and outcome['day'] == day, 'BLIND_DAY_RESULT_BINDING')
        outcomes.append(outcome)
        if outcome['result_status'] == 'VERIFIED_NORMAL' and rid in forecasts:
            outcome['input_sha256'] = forecasts[rid]['input_sha256']
            tickets = pick['trifecta_top12'][:pick['adaptive_trifecta_points']]
            adaptive_hits += outcome['top3'] in tickets
    metrics = summarize_predictions(list(forecasts.values()), outcomes)
    official, common = metrics['evaluable'], metrics['predicted_evaluable']
    return dict(_freeze_summary(packet, forecasts, cipher_sha),
        state='RESULT_BLIND_DAY_SCORED' if common else 'HOLD_NO_VERIFIED_COMMON_RACE',
        official_scorable=official, common_scorable=common,
        trifecta=metrics['trifecta'], exacta=metrics['exacta'], result_holds=metrics['not_evaluable'],
        adaptive_point_counts=dict(Counter(str(pick['adaptive_trifecta_points']) for pick in picks
                                           if pick['forecast_status'] == 'READY')),
        adaptive_trifecta=dict(hits=adaptive_hits, predicted_rate=adaptive_hits / common if common else None,
                              all_target_rate=adaptive_hits / official if official else None))



def _cipher_member(packet):
    raw = packet['archive_bytes']
    reason = 'BLIND_DAY_PRODUCER_CIPHER_ZIP'
    settlement.need(type(raw) is bytes and 0 < len(raw) <= MAX_BUNDLE_BYTES and
                    packet['artifact']['digest'] == 'sha256:' + sha256(raw).hexdigest(), reason)
    try:
        with ZipFile(BytesIO(raw)) as bundle:
            entries = bundle.infolist()
            settlement.need(len(entries) == 1, reason)
            entry = entries[0]
            settlement.need(entry.filename == _CIPHER_MEMBER and not entry.is_dir() and
                not (entry.flag_bits & 1) and not stat.S_ISLNK(entry.external_attr >> 16) and
                entry.compress_type in (ZIP_STORED, ZIP_DEFLATED) and
                0 < entry.file_size <= codec.MAX_CIPHER_BYTES, reason)
            with bundle.open(entry) as stream:
                content = stream.read(codec.MAX_CIPHER_BYTES + 1)
            settlement.need(len(content) == entry.file_size, reason)
            return content
    except (BadZipFile, EOFError, OSError, RuntimeError, zlib.error):
        settlement.need(False, reason)


def _restore_private_projection(client, producer_run, day, private, now):
    bundle = client.read_run_bundle(producer_run, policy=_RESCORE_POLICY)
    producer = bundle['producer']
    readback = origin._bundle(bundle['readback'], role='readback', policy=_RESCORE_POLICY)
    report = readback['report']
    # Both immutable uploads must come from the very same verified job and
    # attempt. The client checks producer artifact lineage and transport hash.
    settlement.need(str(readback['run_id']) == producer_run and
        readback['commit'] == report['reader_code_commit'] and
        all(producer[key] == bundle['readback'][key] for key in ('run', 'job')) and
        readback['started_at'] <= origin._time(producer['artifact']['created_at']) <= readback['completed_at'] and
        all(bundle[role]['run'].get('status') == 'completed' and
            bundle[role]['run'].get('conclusion') == 'success' for role in ('producer', 'readback')),
        'BLIND_DAY_PRODUCER_LINEAGE')
    state = report['state']
    scope = PROSPECTIVE_SCOPE if state == PROSPECTIVE_BASELINE_SAVED else SCOPE
    fixed = dict(schema=SCHEMA, scope=scope, day_jst=day, model_id=public_shortlists.MODEL,
                 model_sha256=public_shortlists.MODEL_SHA, selection_policy=public_shortlists.POLICY)
    common, forecasts_count = report['common_scorable'], report['forecast_races']
    if state == PROSPECTIVE_BASELINE_SAVED:
        count_and_archive_match = (common == 0 and report['result_archive_commit'] is None and
            all(type(report.get(key)) is int and report[key] == 0
                for key in ('official_scorable', 'target_result_reads')))
    else:
        count_and_archive_match = (state == ('RESULT_BLIND_DAY_SCORED' if common else 'HOLD_NO_VERIFIED_COMMON_RACE') and
                                   report['source_archive_commit'] == report['result_archive_commit'])
    settlement.need(all(report[key] == value for key, value in fixed.items()) and
        type(common) is int and type(forecasts_count) is int and 0 <= common <= forecasts_count and
        _exit_status(report) == 0 and count_and_archive_match and report['reader_run_id'] == producer_run and
        report['provider_source_requests'] == report['state_writes'] == 0 and
        type(report['target_result_reads_before_freeze']) is int and report['target_result_reads_before_freeze'] == 0 and
        report['production_promoted'] is False, 'BLIND_DAY_PRODUCER_RECEIPT')
    pin = report['source_archive_commit']
    settlement.need(type(pin) is str and archive.COMMIT.fullmatch(pin), 'BLIND_DAY_PRODUCER_SOURCE_PIN')

    raw = _cipher_member(producer)
    cipher_sha = sha256(raw).hexdigest()
    frozen_at = report['forecasts_frozen_at']
    envelope = origin._json_report(raw)
    settlement.need(cipher_sha == report['forecast_cipher_sha256'] and envelope['day_jst'] == day and
        envelope['observed_at'] == frozen_at and
        readback['started_at'] <= clock(frozen_at) <= min(readback['completed_at'], now()),
        'BLIND_DAY_PRODUCER_FREEZE_BINDING')
    private_payload = codec.decrypt_evidence(raw, private)
    packet, forecasts = private_payload['safety_projection'], private_payload['forecasts']
    settlement.need(private_payload == dict(schema=SCHEMA, scope=scope, day_jst=day, source_archive_commit=pin,
            model_sha256=public_shortlists.MODEL_SHA, safety_projection=packet, forecasts=forecasts,
            safe_report=dict(day_jst=day, registered_races=report['registered_races'],
                             forecast_races=report['forecast_races'])) and
        packet == dict(fixed, forecasts_frozen_at=frozen_at, races=packet['races']) and
        digest(packet) == report['projection_sha256'],
        'BLIND_DAY_PRODUCER_PRIVATE_BINDING')
    if state == PROSPECTIVE_BASELINE_SAVED:
        earliest = _earliest_cutoff(forecasts.values())
        frozen = clock(frozen_at)
        settlement.need(clock(report['earliest_forecast_cutoff_at']) == earliest and
            frozen <= min(origin._time(bundle[role]['artifact']['created_at']) for role in ('producer', 'readback')) and
            readback['completed_at'] <= earliest - FORECAST_MARGIN and
            all(readback['started_at'] <= clock(forecast['prediction_at']) <= frozen for forecast in forecasts.values()),
            'BLIND_DAY_BASELINE_SERVER_T15')
    return packet, forecasts, report


def _verify_frozen_races(packet, forecasts, report, race_ids, originals):
    picks = packet['races']
    settlement.need(type(picks) is list and type(forecasts) is dict and len(race_ids) == len(set(race_ids)) and
        [pick['race_id'] for pick in picks] == sorted(race_ids) and
        len(picks) == report['registered_races'] and
        len(forecasts) == report['forecast_races'] and
        set(forecasts) == {pick['race_id'] for pick in picks if pick['forecast_status'] == 'READY'},
        'BLIND_DAY_PRODUCER_REGISTRY')
    for pick in picks:
        rid, status = pick['race_id'], pick['forecast_status']
        if status != 'READY':
            settlement.need(set(pick) == {'race_id', 'forecast_status'} and
                type(status) is str and re.fullmatch(r'[A-Z0-9_]{1,100}', status) and
                ((rid not in originals) == (status == 'SAVED_PRERACE_SOURCE_MISSING')),
                'BLIND_DAY_PRODUCER_HOLD')
            continue
        forecast = validate_forecast(forecasts[rid])
        official = originals[rid]
        settlement.need(forecast['race_id'] == official['race_id'] == rid and forecast['day'] == packet['day_jst'] and
            forecast['status'] == 'READY' and forecast['cohort'] == 'prospective' and
            clock(forecast['cutoff_at']) == clock(official['cutoff_at']) and
            clock(forecast['prediction_at']) <= clock(official['cutoff_at']) - FORECAST_MARGIN,
            'BLIND_DAY_PRODUCER_FORECAST_BINDING')
        # This policy's point count uses the sealed probabilities only. The
        # successful original job already checked the independently admitted
        # card source time. The input clock satisfies the same temporal gate.
        shortlist = public_shortlists.select(forecast, cutoff_at=forecast['cutoff_at'],
            source_at=forecast['prediction_at'], selected_at=packet['forecasts_frozen_at'])
        settlement.need(pick == dict(race_id=rid, forecast_status='READY', cutoff_at=forecast['cutoff_at'],
            inputs_as_of=forecast['prediction_at'], adaptive_trifecta_points=len(shortlist['tickets']),
            trifecta_top12=[ticket['cars'] for ticket in forecast['trifectas'][:12]],
            exacta_top2=[ticket['cars'] for ticket in forecast['exactas'][:2]]),
            'BLIND_DAY_PRODUCER_SELECTION_BINDING')


def _frozen_source(repo, day, pin, current_head):
    status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                             pin, current_head, okay=True)
    settlement.need(status == 0, 'BLIND_DAY_PRODUCER_SOURCE_ANCESTRY')
    return records.RecordStore(repo, day, index_commit=pin, reuse_owner_key=True)


def _admitted_replay(current, *, repo, day, private, producer_run, client, now):
    packet, forecasts, report = _restore_private_projection(client, producer_run, day, private, now)
    pin = report['source_archive_commit']
    source = _frozen_source(repo, day, pin, current.head)
    races = sorted(settlement._load_registry(source, private)['registered_race_ids'])
    latest_races = sorted(settlement._load_registry(current, private)['registered_race_ids'])
    originals = source.index['originals']
    _verify_frozen_races(packet, forecasts, report, races, originals)
    current_originals = current.index['originals']
    missing_at_freeze = {pick['race_id'] for pick in packet['races']
                         if pick['forecast_status'] == 'SAVED_PRERACE_SOURCE_MISSING'}
    settlement.need(races == latest_races and
        all(current_originals.get(rid) == original for rid, original in originals.items()) and
        current_originals.keys() - originals.keys() <= missing_at_freeze and
        all(current.index['results'].get(rid, [])[:len(revisions)] == revisions
            for rid, revisions in source.index['results'].items()), 'BLIND_DAY_RESULT_INDEX_LINEAGE')
    return source, races, packet, forecasts, report


def _rescore(current, *, repo, day, private, producer_run, client, now):
    source, races, packet, forecasts, report = _admitted_replay(
        current, repo=repo, day=day, private=private, producer_run=producer_run, client=client, now=now)
    current_originals = current.index['originals']
    settlement._prefetch_result_ciphers(current, races)
    result = _score_frozen(packet, forecasts, report['forecast_cipher_sha256'],
        lambda rid: settlement._result_row(current, rid, private, current_originals.get(rid), now()))
    return result, source.head


def _audit_tactics_inputs(head, *, repo, day, private, producer_run, client, now, include_back=False):
    """Measure source support at frozen clocks without opening target results or fitting a model."""
    from research.chatgpt_dt_r1.official_tactics_input_audit import OfficialTacticsInputAudit

    packet, forecasts, receipt = _restore_private_projection(client, producer_run, day, private, now)
    pin = receipt['source_archive_commit']
    source = _frozen_source(repo, day, pin, head)
    race_ids = settlement._load_registry(source, private)['registered_race_ids']
    originals = source.index['originals']
    _verify_frozen_races(packet, forecasts, receipt, race_ids, originals)
    print(f'DT_R1_TACTICS_AUDIT_SOURCE_VERIFIED {len(forecasts)} {pin}', file=sys.stderr, flush=True)
    audit = OfficialTacticsInputAudit(include_back=include_back)
    holds = Counter()
    for _, row, history, hold in _tactics_input_rows(
            source, forecasts, day=day, private=private, client=client, include_back=include_back):
        if hold:
            holds[hold] += 1
            continue
        try:
            audit.add(row, timing_verified=True,
                      back_history_records=history if include_back else None,
                      line_history_records=history)
        except (ValueError, KeyError, TypeError, OSError):
            holds['TACTICS_INPUT_COVERAGE_UNVERIFIED'] += 1

    support = audit.report()
    count = support['audited_races']
    settlement.need(count + sum(holds.values()) == len(forecasts), 'BLIND_DAY_TACTICS_DENOMINATOR')
    return dict(schema=TACTICS_BACK_SCHEMA if include_back else TACTICS_SCHEMA, scope=TACTICS_SCOPE, day_jst=day,
        state='OFFICIAL_TACTICS_INPUTS_AUDITED' if count else 'HOLD_NO_VERIFIED_TACTICS_INPUTS',
        registered_races=len(race_ids), producer_forecast_races=len(forecasts),
        producer_unforecasted_races=len(race_ids) - len(forecasts), audit_holds=dict(holds),
        source_archive_commit=pin, tactics_input_support=support,
        forecast_cipher_sha256=receipt['forecast_cipher_sha256'], projection_sha256=receipt['projection_sha256'],
        target_result_reads=0, new_forecasts=0, provider_source_requests=0, state_writes=0,
        formal_three_way_races=0, production_promoted=False)


def _tactics_input_rows(source, forecasts, *, day, private, client, include_back):
    records.prefetch_original_sources(source, forecasts)
    prior = OfficialHistory(source, private, include_half_lap=True, include_back=include_back)
    cache = {}
    originals = source.index['originals']
    for rid, frozen in forecasts.items():
        stage = 'OFFICIAL_PRERACE_SOURCE_UNVERIFIED'
        try:
            payload = source.read(originals[rid], private)
            original, _ = records.admit_original(source, payload, private,
                origin_client=client, packet_cache=cache)
            at = frozen['prediction_at']
            stage = 'OFFICIAL_HISTORY_PROJECTION_UNVERIFIED'
            history = prior.arguments(payload, original, at)
            row = official_inputs.prepare(payload, original, prediction_at=at,
                source_verifier=shadow._source_verifier(source, payload, private, client, cache, {}), **history)
            stage = 'FROZEN_SOURCE_OR_CLOCK_CHANGED'
            settlement.need(row['race_id'] == rid and row['day'] == day and not row['result_rows'] and
                clock(row['context_as_of']) == clock(at) and all(row[key] == frozen[key] for key in
                    ('input_sha256', 'source_attestation_sha256')), 'BLIND_DAY_TACTICS_SOURCE_BINDING')
            stage = 'TACTICS_INPUT_COVERAGE_UNVERIFIED'
            history_records = history['history_records']
        except (ValueError, KeyError, TypeError, OSError):
            yield rid, None, None, stage
            continue
        yield rid, row, history_records, None


def _replay_prior_back_head(current, *, repo, model_repo, day, private, producer_run, client, now):
    from research.chatgpt_dt_r1 import official_prior_back_head as head

    settlement.need(current.head == head.RESULT_PIN, 'B_HEAD_RESULT_PIN_MISMATCH')
    source, races, _, frozen, receipt = _admitted_replay(
        current, repo=repo, day=day, private=private, producer_run=producer_run, client=client, now=now)
    settlement.need(source.head == head.SOURCE_PIN, 'B_HEAD_SOURCE_PIN_MISMATCH')
    settlement.need((len(races), len(frozen)) == (head.REPLAY_REGISTRY_SIZE, head.REPLAY_COHORT_SIZE),
                    'B_HEAD_FIXED_COHORT_MISMATCH')
    models = head.load_models(model_repo, private)
    predictions, input_holds, result_holds = {}, Counter(), Counter()
    for rid, row, history, hold in _tactics_input_rows(
            source, frozen, day=day, private=private, client=client, include_back=True):
        if hold:
            input_holds[hold] += 1
            continue
        try:
            earlier = validate_forecast(frozen[rid])
            settlement.need(clock(row['cutoff_at']) == clock(earlier['cutoff_at']) and
                tuple(sorted(rider['car'] for rider in row['riders'])) == tuple(earlier['starters']),
                'B_HEAD_FROZEN_CARD_MISMATCH')
            predictions[rid] = head.replay_probabilities(models, row, history, inputs_as_of=row['context_as_of'])
        except (ValueError, KeyError, TypeError, OSError):
            input_holds['B_HEAD_PROJECTION_UNVERIFIED'] += 1

    # Finish both arms on the full input cohort before opening any target result.
    settlement.need(len(predictions) + sum(input_holds.values()) == len(frozen), 'B_HEAD_INPUT_PARTITION')
    phases = settlement.OfficialPhaseFieldAudit()
    common = []
    if predictions:
        settlement._prefetch_result_ciphers(current, predictions)
    for rid, (probabilities, supported, riders) in predictions.items():
        outcome = settlement._result_row(current, rid, private, source.index['originals'][rid], now(),
                                         phase_fields=phases)
        status = outcome['result_status']
        leader = outcome.get('back_leader_car')
        if status != 'VERIFIED_NORMAL':
            result_holds[status] += 1
        elif type(leader) is not int or any(leader not in arm for arm in probabilities.values()):
            result_holds['OFFICIAL_B_LABEL_UNAVAILABLE'] += 1
        else:
            common.append((leader, probabilities, supported, riders))
    settlement.need(len(common) + sum(result_holds.values()) == len(predictions), 'B_HEAD_RESULT_PARTITION')
    return dict(schema=head.REPLAY_SCHEMA, scope=head.REPLAY_SCOPE, day_jst=day,
        state='OFFICIAL_PRIOR_BACK_HEAD_REPLAY_SCORED' if common else 'HOLD_NO_OFFICIAL_B_COMMON',
        registered_races=len(races), producer_forecast_races=len(frozen),
        producer_unforecasted_races=len(races) - len(frozen), replayed_races=len(predictions),
        source_archive_commit=source.head, result_archive_commit=current.head,
        forecast_cipher_sha256=receipt['forecast_cipher_sha256'], projection_sha256=receipt['projection_sha256'],
        model_sha256=dict(zip(head.ARMS, (head.BASE_SHA, head.CANDIDATE_SHA), strict=True)),
        input_holds=dict(input_holds), result_holds=dict(result_holds),
        replayed_races_with_prior=sum(supported > 0 for _, supported, _ in predictions.values()),
        replayed_riders_with_prior=sum(supported for _, supported, _ in predictions.values()),
        replayed_rider_rows=sum(riders for _, _, riders in predictions.values()),
        target_result_checks=len(predictions), new_forecasts=0, provider_source_requests=0,
        state_writes=0, formal_three_way_races=0, production_promoted=False, **head.summarize(common))


def _line_hold_supplement(*, repo, store, day, source_run, public, private, cipher_output, now):
    from research.chatgpt_dt_r1 import official_line_hold_inputs as line_hold

    client = GitHubEvidenceClient()
    cards, source_holds = line_hold.restore_cards(store, source_run, private, client=client, now=now())
    registered = set(settlement._load_registry(store, private)['registered_race_ids'])
    settlement.need(set(cards) <= registered, 'LINE_HOLD_CURRENT_DAY_REGISTRY')
    model, venues = shadow.load_frozen(repo)
    history = OfficialHistory(store, private)
    forecasts, selections, origins = {}, {}, {}
    for rid, (card, evidence) in cards.items():
        try:
            calculated_at = now()
            input_deadline = clock(card['official_cutoff_at']) - line_hold.MARGIN
            input_at = min(calculated_at, input_deadline).isoformat()
            target = line_hold._target(card, evidence, prediction_at=input_at)
            # The source was witnessed by T−15. This supplement does not yet
            # have an independent server-time proof for the forecast itself.
            target['cohort'] = 'retrospective'
            forecast = validate_forecast(line_hold.forecast_target(target, input_at, model, venues, history=history))
            shortlist = public_shortlists.select(forecast, cutoff_at=card['official_cutoff_at'],
                source_at=target['available_at'], selected_at=now().isoformat())
        except (ValueError, KeyError, TypeError, OSError):
            continue
        forecasts[rid], selections[rid] = forecast, shortlist
        origins[rid] = dict(evidence, calculated_at=calculated_at.isoformat(), inputs_as_of=input_at,
                            line_status=card['line_status'], source_sha256=card['source_sha256'])

    frozen_at = now().isoformat()
    summary = dict(day_jst=day, registered_races=len(registered), forecast_races=len(forecasts),
                   source_cards_verified=len(cards), source_cards_held=source_holds,
                   forecast_holds=len(cards)-len(forecasts))
    safe = dict(summary, schema=LINE_HOLD_SCHEMA, scope=LINE_HOLD_SCOPE,
        state='LINE_HOLD_BLIND_FORECASTS_FROZEN' if forecasts else 'HOLD_NO_VERIFIED_LINE_HOLD_FORECAST',
        model_sha256=shadow.MODEL_SHA, source_archive_commit=store.head, line_hold_source_run_id=source_run,
        source_registry_archive_commit=next((proof.get('store_sha') for _, proof in cards.values()), None),
        forecasts_frozen_at=frozen_at, adaptive_point_counts=dict(Counter(str(len(row['tickets']))
            for row in selections.values())), results_read=0, target_result_reads_before_freeze=0,
        provider_source_requests=0, state_writes=0, prospective_forecasts=0, production_promoted=False)
    if not forecasts:
        return safe
    private_doc = dict(schema=LINE_HOLD_SCHEMA, scope=LINE_HOLD_SCOPE, day_jst=day,
        model_sha256=shadow.MODEL_SHA, source_archive_commit=store.head, line_hold_source_run_id=source_run,
        forecasts_frozen_at=frozen_at, forecasts=forecasts, selections=selections, source_evidence=origins,
        safe_report=summary)
    cipher = codec.seal_evidence(private_doc, public, day, frozen_at)
    with cipher_output.open('xb') as file:
        file.write(cipher)
        file.flush()
        os.fsync(file.fileno())
    return dict(safe, forecast_cipher_sha256=sha256(cipher).hexdigest(), packet_sha256=digest(private_doc))


def run(*, repo, private_root, owner_public_pem, owner_private_pem, day, cipher_output=None, rescore_producer=None,
        audit_tactics_producer=None, audit_tactics_back=False, replay_prior_back_producer=None,
        line_hold_source_run=None, prospective_baseline=False, now=continuation.now_utc):
    settlement.need(sum(operation is not None for operation in (cipher_output, rescore_producer,
        audit_tactics_producer, replay_prior_back_producer)) == 1, 'BLIND_DAY_OUTPUT_OR_PRODUCER_REQUIRED')
    settlement.need(type(audit_tactics_back) is bool and (not audit_tactics_back or audit_tactics_producer is not None),
                    'TACTICS_BACK_AUDIT_REQUIRES_PRODUCER')
    settlement.need(line_hold_source_run is None or (cipher_output is not None and
        re.fullmatch(r'[1-9][0-9]{0,17}', line_hold_source_run) is not None), 'LINE_HOLD_SOURCE_RUN_REQUIRED')
    settlement.need(type(prospective_baseline) is bool and
        (not prospective_baseline or (cipher_output is not None and line_hold_source_run is None)),
        'BLIND_DAY_BASELINE_OUTPUT_REQUIRED')
    if replay_prior_back_producer is not None:
        from research.chatgpt_dt_r1 import official_prior_back_head as head

        settlement.need(day == head.REPLAY_DAY and replay_prior_back_producer == head.PRODUCER_RUN,
                        'B_HEAD_REPLAY_SCOPE_MISMATCH')
    repo, root, day, public, commit = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=day, clock=now, mode='study')
    current_day = now().astimezone(continuation.form.JST).date().isoformat()
    settlement.need(day <= current_day, 'BLIND_DAY_FUTURE')
    settlement.need(not prospective_baseline or day == current_day, 'BLIND_DAY_BASELINE_CURRENT_DAY')
    with TemporaryDirectory(prefix='dt-blind-day-', dir=root) as folder:
        work = Path(folder)
        archive._cmd(work, 'init', '--quiet', '--template=')
        archive._cmd(work, 'remote', 'add', 'origin', f'https://github.com/{archive.REPO}.git')
        archive._cmd(work, 'config', '--local', 'remote.origin.promisor', 'true')
        archive._cmd(work, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        pin = records.fetch_partial_head(work, with_ancestry=True)
        if replay_prior_back_producer is not None:
            records._check_archive_commit(work, head.RESULT_PIN)
            store = records.RecordStore(work, day, index_commit=head.RESULT_PIN, reuse_owner_key=True)
            result = _replay_prior_back_head(store, repo=work, model_repo=repo, day=day,
                private=owner_private_pem, producer_run=replay_prior_back_producer,
                client=GitHubEvidenceClient(), now=now)
            return dict(result, reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'],
                        replay_prior_back_producer_run_id=replay_prior_back_producer)
        if audit_tactics_producer is not None:
            result = _audit_tactics_inputs(pin, repo=work, day=day, private=owner_private_pem,
                producer_run=audit_tactics_producer, client=GitHubEvidenceClient(), now=now,
                include_back=audit_tactics_back)
            return dict(result, reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'],
                        audit_tactics_producer_run_id=audit_tactics_producer)
        store = records.RecordStore(work, day, index_commit=pin, reuse_owner_key=True)
        if line_hold_source_run is not None:
            supplement = _line_hold_supplement(repo=repo, store=store, day=day, source_run=line_hold_source_run,
                public=public, private=owner_private_pem, cipher_output=cipher_output, now=now)
            return dict(supplement, reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'])
        if rescore_producer is not None:
            result, source_pin = _rescore(store, repo=work, day=day, private=owner_private_pem,
                producer_run=rescore_producer, client=GitHubEvidenceClient(), now=now)
            return dict(result, reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'],
                        source_archive_commit=source_pin, result_archive_commit=pin,
                        rescore_producer_run_id=rescore_producer, provider_source_requests=0, state_writes=0)
        race_ids = settlement._load_registry(store, owner_private_pem)['registered_race_ids']
        if prospective_baseline:
            # Hold the cohort before replay if the earliest saved card has lost
            # its margin. Never silently drop that card by backdating the clock.
            baseline_deadline = _earliest_cutoff(store.index['originals'].values()) - FORECAST_MARGIN
            settlement.need(now() <= baseline_deadline, 'BLIND_DAY_BASELINE_T15')
        trained, venues = shadow.load_frozen(repo)
        records.prefetch_original_sources(store, race_ids)
        client, cache = GitHubEvidenceClient(), {}
        prior = OfficialHistory(store, owner_private_pem)
        input_ceiling = now()
        if prospective_baseline:
            settlement.need(input_ceiling <= baseline_deadline, 'BLIND_DAY_BASELINE_T15')

        def predict(rid):
            meta = store.index['originals'].get(rid)
            if meta is None:
                return None
            payload = store.read(meta, owner_private_pem)
            original, _ = records.admit_original(store, payload, owner_private_pem,
                origin_client=client, packet_cache=cache)
            as_of = input_ceiling if prospective_baseline else min(input_ceiling, clock(meta['cutoff_at']) - FORECAST_MARGIN)
            row, at, _ = shadow._candidate(store=store, payload=payload, original=original,
                trained=trained, venues=venues, private=owner_private_pem, client=client, cache=cache,
                clock=lambda: as_of, official_history=prior)
            settlement.need(not row['result_rows'], 'BLIND_DAY_TARGET_RESULTS_IN_INPUT')
            return forecast_row(trained, row, prediction_at=at), original['snapshot']['as_of']

        def freeze(packet, forecasts):
            cipher = codec.seal_evidence(dict(schema=SCHEMA, day_jst=day, scope=packet['scope'],
                source_archive_commit=pin, model_sha256=shadow.MODEL_SHA,
                safety_projection=packet, forecasts=forecasts,
                safe_report=dict(day_jst=day, registered_races=len(race_ids), forecast_races=len(forecasts))),
                public, day, packet['forecasts_frozen_at'])
            with cipher_output.open('xb') as file:
                file.write(cipher)
                file.flush()
                os.fsync(file.fileno())
            cipher_sha = sha256(cipher).hexdigest()
            print(f'DT_R1_BLIND_FORECASTS_FROZEN {len(forecasts)} {digest(packet)} {cipher_sha}',
                  flush=True, file=sys.stderr)
            return cipher_sha

        def outcome(rid):
            if rid == min(race_ids):
                settlement._prefetch_result_ciphers(store, race_ids)
            return settlement._result_row(store, rid, owner_private_pem, store.index['originals'].get(rid), now())

        result = evaluate_day(day, race_ids, predict, freeze, None if prospective_baseline else outcome, now=now)
    return dict(result, reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'],
                source_archive_commit=pin, result_archive_commit=None if prospective_baseline else pin,
                provider_source_requests=0, state_writes=0)


def _exit_status(report):
    finished = (report['state'] in {'RESULT_BLIND_DAY_SCORED', 'OFFICIAL_TACTICS_INPUTS_AUDITED',
                    'LINE_HOLD_BLIND_FORECASTS_FROZEN', 'OFFICIAL_PRIOR_BACK_HEAD_REPLAY_SCORED'} or
                (report['state'] in {'HOLD_NO_VERIFIED_COMMON_RACE', PROSPECTIVE_BASELINE_SAVED} and report['forecast_races'] > 0))
    return 0 if finished else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--owner-public-pem', type=Path, required=True)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument('--cipher-output', type=Path)
    operation.add_argument('--rescore-producer', metavar='RUN_ID')
    operation.add_argument('--audit-tactics-producer', metavar='RUN_ID')
    operation.add_argument('--replay-prior-back-producer', metavar='RUN_ID')
    parser.add_argument('--prospective-baseline', action='store_true')
    parser.add_argument('--audit-tactics-back', action='store_true')
    parser.add_argument('--line-hold-source-run', metavar='CAPTURE_RUN_ID')
    parser.add_argument('--day', required=True)
    args = parser.parse_args()
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(args), owner_private_pem=private)
    except Exception as exc:
        reason = exc.reason if isinstance(exc, settlement.SettlementError) else 'BLIND_DAY_RUNTIME_UNVERIFIED'
        schema, scope = SCHEMA, PROSPECTIVE_SCOPE if args.prospective_baseline else SCOPE
        if args.replay_prior_back_producer is not None:
            from research.chatgpt_dt_r1 import official_prior_back_head as head

            schema, scope = head.REPLAY_SCHEMA, head.REPLAY_SCOPE
        elif args.line_hold_source_run is not None:
            schema, scope = LINE_HOLD_SCHEMA, LINE_HOLD_SCOPE
        if args.audit_tactics_producer is not None:
            schema, scope = (TACTICS_BACK_SCHEMA if args.audit_tactics_back else TACTICS_SCHEMA), TACTICS_SCOPE
        report = dict(schema=schema, scope=scope, state='HOLD_BLIND_DAY_UNVERIFIED', reason=reason,
                      production_promoted=False)
        if args.prospective_baseline:
            report['target_result_reads'] = 0
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return _exit_status(report)


if __name__ == '__main__':
    raise SystemExit(main())
