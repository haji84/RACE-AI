"""Freeze a date's result-blind DT-R1 replay before reading its official results."""
import argparse
from collections import Counter
import json
import os
import sys
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1 import public_shortlists
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.pipeline import forecast_row, summarize_predictions
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest, validate_forecast
from scripts import keirin_dt_r1_future_settle as settlement
from scripts import keirin_dt_r1_future_shadow as shadow
from scripts import keirin_official_nationwide_continuation as continuation


SCHEMA = 'DT_R1_BLIND_DAY_OFFICIAL_REPLAY_V1'
SCOPE = 'RETROSPECTIVE_RESULT_BLIND_DAILY_REPLAY'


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

    packet = dict(schema=SCHEMA, scope=SCOPE, day_jst=day, model_id=public_shortlists.MODEL,
                  model_sha256=public_shortlists.MODEL_SHA, selection_policy=public_shortlists.POLICY,
                  forecasts_frozen_at=now().isoformat(), races=picks)
    projection_sha = digest(packet)
    cipher_sha = checked_sha(freeze(packet, forecasts))
    settlement.need(projection_sha == digest(packet), 'BLIND_DAY_FREEZE_CHANGED')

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
    return dict(schema=SCHEMA, scope=SCOPE, day_jst=day, model_id=public_shortlists.MODEL,
        model_sha256=public_shortlists.MODEL_SHA, selection_policy=public_shortlists.POLICY,
        forecasts_frozen_at=packet['forecasts_frozen_at'],
        state='RESULT_BLIND_DAY_SCORED' if common else 'HOLD_NO_VERIFIED_COMMON_RACE',
        projection_sha256=projection_sha, forecast_cipher_sha256=cipher_sha,
        registered_races=len(races), forecast_races=len(forecasts), official_scorable=official, common_scorable=common,
        trifecta=metrics['trifecta'], exacta=metrics['exacta'], result_holds=metrics['not_evaluable'],
        forecast_holds=dict(Counter(pick['forecast_status'] for pick in picks if pick['forecast_status'] != 'READY')),
        adaptive_point_counts=dict(Counter(str(pick['adaptive_trifecta_points']) for pick in picks
                                           if pick['forecast_status'] == 'READY')),
        adaptive_trifecta=dict(hits=adaptive_hits, predicted_rate=adaptive_hits / common if common else None,
                              all_target_rate=adaptive_hits / official if official else None),
        target_result_reads_before_freeze=0, formal_three_way_races=0, production_promoted=False)


def run(*, repo, private_root, owner_public_pem, owner_private_pem, day, cipher_output,
        now=continuation.now_utc):
    repo, root, day, public, commit = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=day, clock=now, mode='study')
    settlement.need(day <= now().astimezone(continuation.form.JST).date().isoformat(), 'BLIND_DAY_FUTURE')
    trained, venues = shadow.load_frozen(repo)
    with TemporaryDirectory(prefix='dt-blind-day-', dir=root) as folder:
        work = Path(folder)
        archive._cmd(work, 'init', '--quiet', '--template=')
        archive._cmd(work, 'remote', 'add', 'origin', f'https://github.com/{archive.REPO}.git')
        archive._cmd(work, 'config', '--local', 'remote.origin.promisor', 'true')
        archive._cmd(work, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        pin = records.fetch_partial_head(work, with_ancestry=True)
        store = records.RecordStore(work, day, index_commit=pin, reuse_owner_key=True)
        race_ids = settlement._load_registry(store, owner_private_pem)['registered_race_ids']
        records.prefetch_original_sources(store, race_ids)
        client, cache = GitHubEvidenceClient(), {}
        prior = OfficialHistory(store, owner_private_pem)

        def predict(rid):
            meta = store.index['originals'].get(rid)
            if meta is None:
                return None
            payload = store.read(meta, owner_private_pem)
            original, _ = records.admit_original(store, payload, owner_private_pem,
                origin_client=client, packet_cache=cache)
            as_of = clock(meta['cutoff_at']) - timedelta(minutes=15)
            row, at, _ = shadow._candidate(store=store, payload=payload, original=original,
                trained=trained, venues=venues, private=owner_private_pem, client=client, cache=cache,
                clock=lambda: as_of, official_history=prior)
            settlement.need(not row['result_rows'], 'BLIND_DAY_TARGET_RESULTS_IN_INPUT')
            return forecast_row(trained, row, prediction_at=at), original['snapshot']['as_of']

        def freeze(packet, forecasts):
            cipher = codec.seal_evidence(dict(schema=SCHEMA, day_jst=day, scope=SCOPE,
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

        result = evaluate_day(day, race_ids, predict, freeze, outcome, now=now)
    return dict(result, reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'],
                source_archive_commit=pin, result_archive_commit=pin, provider_source_requests=0, state_writes=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--owner-public-pem', type=Path, required=True)
    parser.add_argument('--cipher-output', type=Path, required=True)
    parser.add_argument('--day', required=True)
    args = parser.parse_args()
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(args), owner_private_pem=private)
    except Exception as exc:
        reason = exc.reason if isinstance(exc, settlement.SettlementError) else 'BLIND_DAY_RUNTIME_UNVERIFIED'
        report = dict(schema=SCHEMA, scope=SCOPE, state='HOLD_BLIND_DAY_UNVERIFIED', reason=reason,
                      production_promoted=False)
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0 if report['state'] == 'RESULT_BLIND_DAY_SCORED' else 2


if __name__ == '__main__':
    raise SystemExit(main())
