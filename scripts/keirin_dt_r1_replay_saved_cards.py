"""Freeze DT-R1 research forecasts from retained, result-free Kdreams captures."""

from argparse import ArgumentParser
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from race_ai import keirin_official_public_source as official_source
from race_ai import keirin_official_run_history as codec
from race_ai import keirin_public_forecasts as public
from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay, SCOPE, card_from_kdreams
from research.chatgpt_dt_r1.public_shortlists import MODEL, MODEL_SHA, POLICY
from scripts.keirin_capture_public_two_sources import private_dir
from scripts.keirin_note_collect_inputs import _read
from scripts.keirin_official_day_pipeline import restore_private_snapshot_json
from scripts.keirin_publish_result_unread import _source


SCHEMA = 'DT_R1_SAVED_KDREAMS_CARD_REPLAY_V1'
OWNER_KEY = 'docs/evidence/2026-11-18/keirin_owner_existing_rsa_public_spki3072.pem'


def prepare(repo, schedule_path, capture_dir, *, now):
    schedule_raw = _read(schedule_path, public.MAX_BYTES)
    schedule = restore_private_snapshot_json(public._json(schedule_raw))
    public.need(official_source.reparse_day_schedule(schedule), 'DT_R1_REPLAY_OFFICIAL_SCHEDULE')
    day = schedule['day_jst']
    registered = {row['race_id']: row for row in schedule['races']}
    root = private_dir(capture_dir)
    manifest_raw = _read(root / 'cards-observed.json', public.MAX_BYTES)
    observed = public._json(manifest_raw)
    public.need(type(observed) is list and 0 < len(observed) <= len(registered) and all(
        type(row) is dict and set(row) == {'race_id', 'kdreams_receipt'} and row['race_id'] in registered
        for row in observed), 'DT_R1_REPLAY_CAPTURE_MANIFEST')
    public.need(len({row['race_id'] for row in observed}) == len(observed), 'DT_R1_REPLAY_DUPLICATE_CARD')

    replay = PublicCardReplay(repo)
    forecasts, selections, source_evidence = {}, {}, {}
    holds, sources, clocks, fields = Counter(), Counter(), Counter(), Counter()
    for row in sorted(observed, key=lambda row: row['race_id']):
        rid = row['race_id']
        try:
            receipt = row['kdreams_receipt']
            raw, _ = _source(root, receipt, generated_at=now)
            card = card_from_kdreams(rid, raw, receipt)
            expected = {rider['car'] for rider in registered[rid]['starters']}
            public.need({rider['car'] for rider in card['riders']} == expected, 'DT_R1_REPLAY_STARTER_MISMATCH')
            actual_cutoff = public.when(registered[rid]['official_cutoff_at'])
            public.need(public.when(card['observed_at']) < actual_cutoff, 'DT_R1_REPLAY_OFFICIAL_CLOCK')
            result = replay.predict(card, calculated_at=now.isoformat())
            sources[result['evidence']['line_status']] += 1
            clocks['agrees_with_official' if public.when(card['published_cutoff_at']) == actual_cutoff
                   else 'differs_from_official'] += 1
            fields['rider_rows'] += len(card['riders'])
            for key in ('points', 'rider_class', 'b_count', 'gear_ratio', 'win_rate', 'top2_rate', 'top3_rate'):
                fields[key] += sum(rider.get(key) is not None for rider in card['riders'])
            forecasts[rid], selections[rid] = result['forecast'], result['selection']
            source_evidence[rid] = dict(result['evidence'], official_cutoff_at=actual_cutoff.isoformat())
        except (ValueError, KeyError, TypeError, OSError) as error:
            reason = str(error)
            holds[reason if re.fullmatch('[A-Z_0-9]{1,110}', reason) else 'REPLAY_INPUT_UNVERIFIED'] += 1

    safe = dict(schema=SCHEMA, scope=SCOPE, day_jst=day, model_id=MODEL, model_sha256=MODEL_SHA,
                policy=POLICY, registered_races=len(registered), captured_races=len(observed),
                forecast_races=len(forecasts), absent_capture_races=len(registered)-len(observed),
                forecast_holds=dict(holds), line_states=dict(sources), source_clocks=dict(clocks),
                rider_field_rows=dict(fields), source_rider_history_rows=0, official_prospective_races=0,
                target_result_reads_before_freeze=0, provider_requests=0,
                capture_manifest_sha256=sha256(manifest_raw).hexdigest(),
                official_schedule_sha256=sha256(schedule_raw).hexdigest(),
                adaptive_point_counts=dict(Counter(str(len(row['tickets'])) for row in selections.values())))
    return dict(schema=SCHEMA, scope=SCOPE, day_jst=day, model_sha256=MODEL_SHA,
                forecasts=forecasts, selections=selections, source_evidence=source_evidence, safe_report=safe)


def freeze(repo, packet, target, *, frozen_at):
    day = packet['day_jst']
    packet = dict(packet, forecasts_frozen_at=frozen_at.isoformat())
    raw = codec.seal_evidence(packet, (Path(repo) / OWNER_KEY).read_bytes(), day, packet['forecasts_frozen_at'])
    with Path(target).open('xb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    public.need(sha256(Path(target).read_bytes()).hexdigest() == sha256(raw).hexdigest(),
                'DT_R1_REPLAY_CIPHER_READBACK')
    return dict(packet['safe_report'], frozen_at=packet['forecasts_frozen_at'],
                forecast_cipher_sha256=sha256(raw).hexdigest())


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--schedule', type=Path, required=True)
    parser.add_argument('--capture-dir', type=Path, required=True)
    parser.add_argument('--cipher-output', type=Path, required=True)
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    packet = prepare(args.repo, args.schedule, args.capture_dir, now=now)
    if not packet['forecasts']:
        print(json.dumps(packet['safe_report'], sort_keys=True))
        return 2
    recorded = freeze(args.repo, packet, args.cipher_output, frozen_at=datetime.now(timezone.utc))
    print(json.dumps(recorded, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
