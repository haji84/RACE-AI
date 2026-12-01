"""Measure fixed-one reliability from the pinned owner-only audits."""
import argparse
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
import json
from math import fsum
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1 import fixed_one_probability_audit as stored
from research.chatgpt_dt_r1.calibration import THRESHOLDS
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest, probability, require
from research.chatgpt_dt_r1.public_shortlists import MODEL, MODEL_SHA
from scripts import keirin_official_nationwide_continuation as continuation


SCHEMA = 'DT_R1_FIXED_ONE_PROBABILITY_ROLLUP_V1'
ARCHIVE_COMMIT = '3ca6c18b25840b9b522d7881292cca50363510bd'
ARCHIVE_DIRECTORY = 'research/chatgpt_dt_r1/evidence/20261130-fixed-one-probability'


@dataclass(frozen=True)
class AuditPin:
    path: str
    run_id: str
    scored: int
    cipher_sha256: str
    archive_commit: str = ARCHIVE_COMMIT


AUDITS = {
    '2026-11-28': AuditPin(f'{ARCHIVE_DIRECTORY}/2026-11-28-audit.sealed.json', '46329809066', 31,
                          '289a9219d233cdbd4e4a9d73367ab49ed8efb0b9ad62ecb45e45fbb58b1b7366'),
    '2026-11-29': AuditPin(f'{ARCHIVE_DIRECTORY}/2026-11-29-primary-only-audit.sealed.json', '46334981590', 51,
                          '2d5c4ec5a21c007615a9ff7002a576135afa1da8a7cbbfe1b5efe731db7cb99b'),
    '2026-11-30': AuditPin(f'{ARCHIVE_DIRECTORY}/2026-11-30-profile-replay-audit.sealed.json', '46432093731', 29,
                          'c5aa33cd22bfa6dfd7adb00966c96f27ac4340511e6a0a6fa88598241cd8d1fa'),
    '2026-12-01': AuditPin(
        'research/chatgpt_dt_r1/evidence/20261201-blind-day/dt-r1-fixed-one-probability-1955.sealed.json',
        '46628820764', 16, '1e41eba7362c4af1821f7445a59d48995dfd109b0ef89523cb0dabb1ae34ec3b',
        'd549764bef9568e5b46c8f3d88d2a1ea9c7da24c'),
}
AUDIT_FIELDS = {'official_result_observed_at', 'result_at', 'forecast_cipher_sha256', 'result_cipher_sha256',
                'hit', 'selection_sha256'}
SHARED_FIELDS = ('input_sha256', 'prediction_at', 'cutoff_at', 'official_result_observed_at', 'result_at',
                 'forecast_cipher_sha256', 'result_cipher_sha256')


def _market_rows(packet, day, pin, market):
    report = packet['markets'][market]
    rows = {}
    for row in report['observations']:
        race_id = row['race_id']
        require(type(race_id) is str and len(race_id) == 12 and race_id.isascii() and race_id.isdigit() and
                race_id.startswith(day.replace('-', '')) and race_id not in rows, 'ROLLUP_RACE_IDENTITY')
        require((row['day'], row['model_id'], row['model_sha256'], row['cohort'], row['market']) ==
                (day, MODEL, MODEL_SHA, 'prospective', market) and row['status'] == 'SELECTED' and
                row['requested_k'] == row['ticket_count'] == 1 and type(row['hit']) is int and row['hit'] in (0, 1),
                'ROLLUP_FIXED_ONE_IDENTITY')
        cutoff = clock(row['cutoff_at'])
        require(clock(row['prediction_at']) <= cutoff - timedelta(minutes=15) and
                cutoff < clock(row['official_result_observed_at']) <= clock(row['result_at']), 'ROLLUP_RESULT_CLOCK')
        for key in ('input_sha256', 'forecast_cipher_sha256', 'result_cipher_sha256'):
            checked_sha(row[key])
        p = probability(row['raw_coverage'])
        ticket, = row['selected_tickets']
        require(p == probability(ticket['probability']) and
                row['selection_sha256'] == digest({key: value for key, value in row.items() if key not in AUDIT_FIELDS}),
                'ROLLUP_ORIGINAL_SELECTION')
        rows[race_id] = p, row['hit'], tuple(row[key] for key in SHARED_FIELDS)
    require(len(rows) == report['n'] == pin.scored and sum(r[1] for r in rows.values()) == report['hits'],
            'ROLLUP_SOURCE_MARKET_COUNTS')
    return rows


def combine(packets, *, pins=AUDITS):
    """Recompute counts and reliability without returning any rider or race-level information."""
    require(packets.keys() == pins.keys() and len(pins) >= 2, 'ROLLUP_DAYS')
    pooled = {market: [] for market in stored.MARKETS}
    days = []
    for day, pin in sorted(pins.items()):
        packet = packets[day]
        safe = packet['safe_report']
        require((str(safe['reader_run_id']), safe['day_jst'], safe['schema'], safe['model_sha256'],
                 safe['state'], safe['scored_races'], safe['calibration_status']) ==
                (pin.run_id, day, stored.SCHEMA, MODEL_SHA, 'SEALED', pin.scored, 'MEASUREMENT_ONLY') and
                all(packet[key] == value for key, value in safe.items()) and
                0 < pin.scored <= safe['replayed_forecasts'] <= safe['registered_races'], 'ROLLUP_REPORT_IDENTITY')
        rows = {market: _market_rows(packet, day, pin, market) for market in stored.MARKETS}
        require(rows['trifecta'].keys() == rows['exacta'].keys() and
                all(tri[2] == rows['exacta'][rid][2] for rid, tri in rows['trifecta'].items()),
                'ROLLUP_SHARED_RESULT_AND_FORECAST')
        for market, values in rows.items():
            pooled[market].extend((p, hit) for p, hit, _ in values.values())
        days.append(dict(day_jst=day, source_run_id=pin.run_id, registered_races=safe['registered_races'],
                         replayed_forecasts=safe['replayed_forecasts'], scored_races=pin.scored))

    markets = {}
    for market, rows in pooled.items():
        n = len(rows)
        hits = sum(hit for _, hit in rows)
        thresholds = []
        for threshold, _, _ in THRESHOLDS:
            chosen = [hit for p, hit in rows if p >= threshold]
            thresholds.append(dict(at_least=threshold, n=len(chosen), hits=sum(chosen)))
        markets[market] = dict(hits=hits, empirical_rate=round(hits / n, 6),
            mean_raw_probability=round(fsum(p for p, _ in rows) / n, 6),
            binary_brier=round(fsum((p - hit)**2 for p, hit in rows) / n, 6), raw_thresholds=thresholds)
    totals = {key: sum(day[key] for day in days) for key in ('registered_races', 'replayed_forecasts', 'scored_races')}
    return dict(schema=SCHEMA, state='FIXED_ONE_RAW_RELIABILITY_MEASURED', model_sha256=MODEL_SHA,
        calibration_status='RAW_MEASUREMENT_ONLY', days=days, **totals, markets=markets)


def run(*, repo, private_root, owner_public_pem, owner_private_pem, official_payouts=False):
    _, private_root, _, _, revision = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=None,
        clock=continuation.now_utc, mode='study')
    read_evidence = codec.verified_evidence_reader(owner_private_pem)
    source_commits = {day: pin.archive_commit for day, pin in AUDITS.items()}
    packets = {}
    with TemporaryDirectory(prefix='fixed-one-rollup-', dir=private_root) as directory:
        archive._cmd(directory, 'init', '--quiet', '--template=')
        archive._cmd(directory, 'remote', 'add', 'origin', f'https://github.com/{archive.REPO}.git')
        archive._cmd(directory, 'config', '--local', 'remote.origin.promisor', 'true')
        archive._cmd(directory, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        for commit in dict.fromkeys(source_commits.values()):
            archive._cmd(directory, 'fetch', '--quiet', '--no-tags', '--depth=1', '--filter=blob:none', 'origin', commit)
            require(archive._cmd(directory, 'rev-parse', 'FETCH_HEAD')[1] == commit, 'ROLLUP_ARCHIVE_COMMIT')
        for day, pin in AUDITS.items():
            raw = archive.read_blob_bytes(directory, pin.archive_commit, pin.path, max_bytes=codec.MAX_CIPHER_BYTES)
            require(raw is not None and sha256(raw).hexdigest() == pin.cipher_sha256, 'ROLLUP_CIPHER_SHA')
            packets[day] = read_evidence(raw)
        report = combine(packets, pins=AUDITS)
        if official_payouts:
            from scripts import keirin_dt_r1_probability_payout as payout

            measured = payout.measure(packets, repo=directory, owner_private_pem=owner_private_pem,
                                      now=continuation.now_utc, include_exacta=True)
            exacta = measured.pop('official_exacta_payout')
            require(measured['forecast_result_pairs'] == report['scored_races'], 'ROLLUP_PAYOUT_DENOMINATOR')
            require(exacta['forecast_result_pairs'] == report['scored_races'] and
                    exacta['forecast_hits'] == report['markets']['exacta']['hits'], 'ROLLUP_EXACTA_PAYOUT_DENOMINATOR')
            report['official_trifecta_payout'] = measured
            report['official_exacta_payout'] = exacta
    return dict(report, source_archive_commit=ARCHIVE_COMMIT, source_archive_commits=source_commits,
        reader_code_commit=revision,
        reader_run_id=os.environ['GITHUB_RUN_ID'], provider_source_requests=0, state_writes=0,
        new_forecasts=0, training_runs=0, production_promoted=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for path in ('repo', 'private-root', 'owner-public-pem'):
        parser.add_argument('--' + path, type=Path, required=True)
    parser.add_argument('--official-payouts', action='store_true')
    args = parser.parse_args(argv)
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(args), owner_private_pem=private)
    except (ValueError, KeyError, TypeError, RuntimeError, OSError, subprocess.SubprocessError):
        print(json.dumps(dict(schema=SCHEMA, state='HOLD_FIXED_ONE_ROLLUP_UNVERIFIED', production_promoted=False)))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
