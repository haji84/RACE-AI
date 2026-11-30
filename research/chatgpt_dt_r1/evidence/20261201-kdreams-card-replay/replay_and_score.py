"""Reproduce the fixed November 28 study from an owner-preserved private capture."""
from argparse import ArgumentParser
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from subprocess import check_output
from time import monotonic

from research.chatgpt_dt_r1.line_hold_public_score import score
from research.chatgpt_dt_r1.policy import clock, digest
from scripts.keirin_dt_r1_replay_saved_cards import freeze, prepare

DAY = '2026-11-28'
RESULT_PIN = 'a933eab80cbeb8248b9d6dc6bd3b291445f66a14'


def read_published(section):
    return check_output(['gh', 'api', '-H', 'Accept: application/vnd.github.raw+json',
                         f'repos/haji84/RACE-AI/contents/{section}/{DAY}.json?ref={RESULT_PIN}'], timeout=22)


def run(repo, source, evidence):
    revision = check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
    start = monotonic()
    packet = prepare(repo, source / 'official-schedule.json', source, now=datetime.now(timezone.utc))
    if packet['day_jst'] != DAY or len(packet['forecasts']) != 7:
        raise ValueError('NOV28_CAPTURE_EXPECTED')
    projection = {'forecasts': packet['forecasts'], 'selections': packet['selections']}
    forecast_digest = digest(projection)
    sealed = evidence / 'nov28-forecasts.sealed.json'
    receipt = freeze(repo, packet, sealed, frozen_at=datetime.now(timezone.utc))
    if sha256(sealed.read_bytes()).hexdigest() != receipt['forecast_cipher_sha256']:
        raise ValueError('NOV28_FREEZE_READBACK')
    freeze_seconds = monotonic() - start

    results_raw = read_published('results')
    roster_raw = read_published('rosters')
    results = json.loads(results_raw)
    selected = [row for row in results['races'] if row['race_id'] in packet['forecasts']]
    for row in selected:
        if row['state'] == 'matched':
            end = clock(packet['source_evidence'][row['race_id']]['official_cutoff_at'])
            comparison = row['comparison']
            if not (end < clock(comparison['observed_at']) and
                    all(end < clock(source['checked_at']) for source in comparison['sources'])):
                raise ValueError('NOV28_RESULT_SOURCE_OFFICIAL_CLOCK')
    if digest(projection) != forecast_digest:
        raise ValueError('NOV28_FROZEN_PROJECTION_CHANGED')
    scored = score(packet['forecasts'], packet['selections'], day=DAY, results=results,
                   now=datetime.now(timezone.utc), roster=json.loads(roster_raw), allow_distinct_cutoffs=True)
    receipt.update(code_commit=revision, forecast_projection_sha256=forecast_digest,
                   capture_and_seal_seconds=round(freeze_seconds, 3), elapsed_seconds=round(monotonic()-start, 3),
                   result_state_commit=RESULT_PIN, result_sha256=sha256(results_raw).hexdigest(),
                   result_roster_sha256=sha256(roster_raw).hexdigest(), target_result_checks_after_freeze=len(selected),
                   post_official_cutoff_matched_observations=sum(row['state'] == 'matched' for row in selected),
                   target_day_result_source='EXISTING_TWO_PROVIDER_PUBLIC_CORROBORATION', score=scored)
    with (evidence / 'nov28-replay-aggregate.json').open('x') as stream:
        json.dump(receipt, stream, ensure_ascii=False, sort_keys=True, indent=2)
        stream.write('\n')


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    run(args.repo, args.source, args.output)
