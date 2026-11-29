"""Reconcile the private archive with pinned tactical reports and settled result receipts."""

import argparse
from collections import Counter
from datetime import date, datetime
import fcntl
import gzip
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from unicodedata import normalize
from zoneinfo import ZoneInfo

from race_ai.keirin_note_view import _create, _private_root
from scripts.keirin_video_replay_analysis import _approved_replay
from scripts.keirin_video_sources import load_source_approval
from scripts.keirin_winticket_archive import _calendar
from scripts.keirin_winticket_result import SCHEMA


JST = ZoneInfo('Asia/Tokyo')
PIN_TYPES = ('base', 'reports', 'supplement', 'calendar')


def _read_pinned(path, expected):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != expected:
        raise ValueError('archive input fingerprint changed')
    return json.loads(raw)


def _name(value):
    return ''.join(normalize('NFKC', value or '').split())


def _load_results(folder, approval):
    for path in sorted(folder.glob('*.json')):
        if path.name == 'source-stop.json':
            continue
        if path.is_symlink():
            raise ValueError('result receipt cannot be a symbolic link')
        row = json.loads(path.read_bytes())
        race = row['race_id']
        if (path.stem != race or row['schema'] != SCHEMA
                or row['decision_sha256'] != approval.decision_sha256):
            raise ValueError('result receipt did not match the date and approval')
        if row['status'] != 'RESULT_OBSERVED':
            continue
        _approved_replay(approval, race, row['source_url'])
        if not re.fullmatch(r'[0-9a-f]{64}', row['source_sha256']):
            raise ValueError('result receipt is missing its source fingerprint')
        yield race.replace('-', ''), row


def _match_results(archived, published):
    prior = {r['car']: r for r in archived}
    new = {r['car']: r for r in published}
    if set(prior) != set(new):
        return False
    for car, rider in prior.items():
        result = new[car]
        if (_name(rider['name']) != _name(result['name']) or rider['finish_rank'] != result['finish_rank']
                or rider['registration'] not in (None, result['registration'])
                or (rider['started'] is False) != (result['status'] == 'absent')):
            return False
    return True


def _source_observation(row, observed, count):
    """Preserve new source facts and attest only the independently matched portion."""
    riders = observed['riders']
    podium = [[r['car'] for r in riders if r['finish_rank'] == place] for place in (1, 2, 3)]
    comparable = (row['result_state'] == 'ended_cross_source'
                  and set(row['published_car_numbers']) == {r['car'] for r in riders}
                  and all(len(place) == 1 for place in podium))
    matched = comparable and [car[0] for car in podium] == row['published_podium']
    state = 'two_source_podium_matched' if matched else 'single_source_observation'
    if comparable and not matched:
        state = 'podium_disagreement'
    row['winticket_result_observation'] = dict(
        state=state, source_url=observed['source_url'], source_sha256=observed['source_sha256'],
        riders=riders, recorded_b=observed['recorded_b'], recorded_s=observed['recorded_s'],
        winning_method=observed['winning_method'], grade=observed['race_grade'], stage=observed['race_stage'],
        eligible_for_training=False,
    )
    count['winticket_'+state] += 1


def enrich_record(row, report, observed):
    riders = row.get('riders') or []
    count = Counter()
    if report:
        active = {rider['car'] for rider in riders if rider['started'] is True}
        events = report['events']
        if (report['day'] == row['race_date'] and report['race_number'] == int(row['race_id'][-2:])
                and report['matching_full_names'] >= 1 and active
                and all(event['car'] in active for event in events)):
            row['report_actions'] = events
            row['report_source'] = dict(url=report['source_url'], sha256=report['source_sha256'])
            count['jka_races'] += 1
            count['jka_actions'] += len(events)
            count['jka_actions_with_phase'] += sum(event['phase'] is not None for event in events)
        else:
            count['jka_held'] += 1
    if observed:
        if _match_results(riders, observed['riders']):
            identity = {r['car']: r['registration'] for r in observed['riders']}
            for rider in riders:
                rider['registration'] = identity[rider['car']]
            win_method = observed['winning_method']
            if row['deciding_method'] not in (None, win_method) and win_method is not None:
                count['winticket_method_disagreement'] += 1
            elif win_method is not None:
                row['deciding_method'] = win_method
            checkpoint = row['checkpoints']['FINAL_BACK']
            lead = observed['recorded_b']
            if lead is not None and checkpoint['state'] == 'unobserved':
                row['checkpoints']['FINAL_BACK'] = dict(state='observed', cars=[lead], source='winticket_result_B')
            elif lead is not None and checkpoint['state'] == 'observed' and checkpoint['cars'][0] != lead:
                count['winticket_B_disagreement'] += 1
            row['winticket_result_source'] = dict(url=observed['source_url'], sha256=observed['source_sha256'])
            row['winticket_race_grade'] = observed['race_grade']
            row['winticket_race_stage'] = observed['race_stage']
            count.update(winticket_matched_races=1, winticket_registered_slots=len(riders))
        elif row['result_state'] != 'cancelled':
            _source_observation(row, observed, count)
            if riders:
                count['winticket_held'] += 1
        else:
            count['winticket_held'] += 1
    return count


def build_ledger(base, reports, observed, supplemental, calendar, target):
    reports = {row['race_id'].replace('-', ''): row for row in reports if row['events']}
    supplementation = {row['race_id']: row for row in supplemental}
    counts = Counter()
    seen = set()
    with gzip.open(base, 'rt', encoding='utf-8') as source, gzip.open(target, 'wt', encoding='utf-8',
                                                                    compresslevel=3) as dest:
        def write(row):
            dest.write(json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n')
            counts['rows'] += 1
            counts['result_' + row['result_state']] += 1

        for line in source:
            row = json.loads(line)
            key = row['race_id']
            if key in seen or key not in calendar:
                raise ValueError('archive repeats a race')
            seen.add(key)
            if calendar[key]:
                if row.get('winners'):
                    raise ValueError('archive shows winners for a cancelled race')
                row['result_state'] = 'cancelled'
            counts.update(enrich_record(row, reports.get(key), observed.get(key)))
            write(row)
        for key, row in sorted(supplementation.items()):
            if key in seen or key not in calendar:
                raise ValueError('public result supplement outside the unfilled calendar')
            supplemental_account = dict(race_id=key, race_date=row['race_date'], result_state=row['state'],
                                        published_car_numbers=row['field_numbers'], published_podium=row['winning_3t'])
            counts.update(enrich_record(supplemental_account, None, observed.get(key)))
            write(supplemental_account)
    return dict(counts)


def reconcile_files(opts):
    _private_root(opts.output.parent)
    if opts.output.exists() or opts.output.is_symlink():
        raise FileExistsError(opts.output)
    with opts.base.open('rb') as base:
        if file_digest(base, sha256).hexdigest() != opts.base_sha256:
            raise ValueError('baseline private ledger changed')
    tactical = _read_pinned(opts.reports, opts.reports_sha256)
    supplemental = _read_pinned(opts.supplement, opts.supplement_sha256)
    raw_calendar = opts.calendar.read_bytes()
    if sha256(raw_calendar).hexdigest() != opts.calendar_sha256:
        raise ValueError('race calendar changed')
    days = _calendar(raw_calendar, date(2024, 1, 1), date(2026, 11, 28))
    calendar = {key.replace('-', ''): cancelled for entries in days.values() for key, cancelled in entries.items()}
    approval = load_source_approval(opts.source_approval, continuous=False, analysis_only=True)
    observed = dict(_load_results(opts.observed_results, approval))
    with NamedTemporaryFile(dir=opts.output.parent, prefix='race-ledger-', delete=False) as staging:
        path = Path(staging.name)
    try:
        stats = build_ledger(opts.base, tactical, observed, supplemental['entries'], calendar, path)
        if stats['rows'] != len(calendar):
            raise ValueError('archive ledger does not cover the exact calendar')
        with gzip.open(path, 'rt', encoding='utf-8') as check:
            if sum(1 for _ in check) != stats['rows']:
                raise ValueError('private ledger readback count differs')
        os.link(path, opts.output)
    finally:
        path.unlink(missing_ok=True)
    with opts.output.open('rb') as completed:
        return dict(stats=stats, sha256=file_digest(completed, sha256).hexdigest(),
                    supplemental_git_commit=supplemental['source_commit'])


def refresh_daily(config, approval_path, observed, state, *, now=None):
    """Write one verified, timestamped private history snapshot per JST day."""
    state = _private_root(Path(state))
    config = Path(config)
    if config.is_symlink():
        raise ValueError('daily history configuration cannot be a symbolic link')
    config_data = config.read_bytes()
    config_sha = sha256(config_data).hexdigest()
    inputs = json.loads(config_data)
    if set(inputs) != set(PIN_TYPES):
        raise ValueError('daily history must pin its four source files')
    options = dict(observed_results=Path(observed), source_approval=Path(approval_path))
    for key in PIN_TYPES:
        path = Path(inputs[key]['path'])
        if not path.is_absolute() or path.is_symlink():
            raise ValueError('daily history source must be an absolute nonsymbolic path')
        options[key], options[key+'_sha256'] = path, inputs[key]['sha256']
    now = datetime.now(JST) if now is None else now.astimezone(JST)
    day = now.date().isoformat()
    receipt = state / f'{day}.json'
    output = state / f'{day}.private.jsonl.gz'
    lock_fd = os.open(state / '.daily-history.lock', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if receipt.exists() or receipt.is_symlink():
            if receipt.is_symlink() or output.is_symlink():
                raise ValueError('daily history output must be a private regular file')
            previous = json.loads(receipt.read_bytes())
            with output.open('rb') as ledger:
                if (file_digest(ledger, sha256).hexdigest() != previous['sha256'] or previous['date'] != day
                        or previous.get('config_sha256') != config_sha):
                    raise ValueError('daily history did not match its receipt')
            return dict(status='REUSED_DAILY_LEDGER', **previous)
        if output.is_symlink():
            raise ValueError('daily history output may not be a symbolic link')
        if output.exists():
            with output.open('rb') as ledger:
                digest = file_digest(ledger, sha256).hexdigest()
            uncommitted = state / f'{day}.{digest}.uncommitted.private.jsonl.gz'
            if not uncommitted.exists():
                os.link(output, uncommitted, follow_symlinks=False)
            elif uncommitted.is_symlink() or not uncommitted.samefile(output):
                raise ValueError('uncommitted history snapshot differs')
            output.unlink()
        report = dict(date=day, at=now.isoformat(), config_sha256=config_sha,
                      **reconcile_files(SimpleNamespace(output=output, **options)))
        _create(receipt, (json.dumps(report, sort_keys=True) + '\n').encode())
        return dict(status='UPDATED_DAILY_LEDGER', **report)


def main():
    args = argparse.ArgumentParser(description=__doc__)
    for key in PIN_TYPES:
        args.add_argument('--'+key, type=Path, required=True)
        args.add_argument('--'+key+'-sha256', required=True)
    args.add_argument('--observed-results', type=Path, required=True)
    args.add_argument('--source-approval', type=Path, required=True)
    args.add_argument('--output', type=Path, required=True)
    os.umask(0o077)
    print(json.dumps(reconcile_files(args.parse_args()), sort_keys=True))


if __name__ == '__main__':
    main()
