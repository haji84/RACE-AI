"""Reconcile archived finish evidence after cards have been frozen for replay."""

import argparse
from collections import Counter
from datetime import date, datetime
import gzip
import json
import os
from pathlib import Path
import re
from subprocess import check_output

from race_ai import keirin_secondary_result_consensus as consensus
from scripts import keirin_long_public_replay as replay
from scripts.keirin_public_site_results import _validate_dead_heat, validate_roster


def overall_finish(row):
    starters = [rider for rider in row.get('riders', ()) if rider.get('started') is True]
    cars = [rider.get('car') for rider in starters]
    if len(set(cars)) != len(cars) or any(type(car) is not int or not 1 <= car <= 9 for car in cars):
        return [], []
    cars.sort()
    proof = row.get('recorded_result_source_sha256')
    if row.get('result_state') != 'resolved' or not isinstance(proof, str) or not re.fullmatch('[a-f0-9]{64}', proof):
        return cars, []
    ranks = {place: [rider['car'] for rider in starters if type(rider.get('finish_rank')) is int and
                    rider['finish_rank'] == place] for place in (1, 2, 3)}
    return cars, [ranks[place][0] for place in (1, 2, 3)] if all(len(group) == 1 for group in ranks.values()) else []


def _same_date(race):
    rid, day = race.get('race_id'), race.get('race_date')
    return (isinstance(rid, str) and re.fullmatch(r'[0-9]{12}', rid) is not None and
            isinstance(day, str) and replay.FIRST <= day <= replay.LAST and
            date.fromisoformat(day).isoformat() == day and day.replace('-', '') == rid[:8])


def _result_only(race, cars, top):
    rid, day = race['race_id'], race['race_date']
    raw_stage = (race.get('race_type') or '') + ' ' + (race.get('winticket_race_stage') or '')
    sex = 'female' if 'ガールズ' in raw_stage else 'unknown'
    state = 'CANCELLED' if race.get('result_state') == 'cancelled' else 'PARTIAL_VALID_TOP3' if top else 'MISSING'
    return (rid, day, sex, rid[8:10], '', len(cars), state, bool(top), replay._json(dict(
        race_id=rid, day=day, riders=[], field_supported=False, result_rows=[], finish=None,
        result_status=state, winners=[top] if top else [], exacts=[top[:2]] if top else [],
        result_evidence='retained_finish_archive_without_starter_card')))


def _dead_heats(coverage):
    pin = replay.PUBLIC_RESULT_PIN
    paths = check_output(['git', 'ls-tree', '-r', '--name-only', pin, '--', 'results/dead-heats'], text=True)
    for path in paths.splitlines():
        if not re.fullmatch(r'results/dead-heats/2026-11-(?:2[4-9]|30)\.json', path):
            continue
        day = Path(path).stem
        raw = lambda file: json.loads(check_output(['git', 'show', f'{pin}:{file}']))
        sidecar, roster = raw(path), raw(f'rosters/{day}.json')
        validate_roster(roster, consensus)
        if sidecar['date'] != day or roster['date'] != day:
            raise ValueError('PUBLIC_DEAD_HEAT_DAY_MISMATCH')
        starters = {race['race_id']: race for race in roster['races']}
        for row in sidecar['races']:
            try:
                _validate_dead_heat(row, starters[row['race_id']], datetime.fromisoformat(sidecar['checked_at']), consensus)
            except (ValueError, KeyError, TypeError):
                coverage['public_dead_heat_held'] += 1
                continue
            yield row['race_id'], row['starter_cars'], [item['cars'] for item in row['winning_trifectas']], [row['winning_2t']]


def reconcile(db_path, ledger_path):
    counts = Counter()
    ledger_sha = replay.digest_file(ledger_path)
    with replay._open_db(db_path) as db:
        prepared = json.loads(db.execute('SELECT value FROM meta WHERE key=?', ('prepared',)).fetchone()[0])
        if prepared['lineage'].get('line_ledger_sha256') != ledger_sha:
            raise ValueError('RESULT_SUPPLEMENT_ARCHIVE_PIN_MISMATCH')
        existing = db.execute('SELECT value FROM meta WHERE key=?', ('result_supplement',)).fetchone()
        if existing:
            return json.loads(existing[0])
        for rid, cars, triples, exactas in _dead_heats(counts):
            present = db.execute('SELECT record FROM races WHERE id=?', (rid,)).fetchone()
            if present is None:
                counts['public_dead_heat_not_in_card_archive'] += 1
                continue
            data = json.loads(present['record'])
            if cars != sorted(rider['car'] for rider in data['riders']):
                counts['public_dead_heat_roster_mismatch'] += 1
                continue
            data.update(winners=triples, exacts=exactas, result_evidence='public_kdreams_netkeirin_dead_heat')
            db.execute('UPDATE races SET record=?,scorable=1 WHERE id=?', (replay._json(data),rid))
            counts['public_dead_heats_admitted'] += 1
        with gzip.open(ledger_path, 'rt', encoding='utf-8') as stream:
            for raw in stream:
                race = json.loads(raw)
                if not _same_date(race):
                    counts['archive_identity_held'] += 1
                    continue
                rid = race['race_id']
                current = db.execute('SELECT record,scorable FROM races WHERE id=?', (rid,)).fetchone()
                if current is not None and current['scorable']:
                    continue
                cars, top = overall_finish(race)
                if current is None:
                    db.execute('INSERT INTO races VALUES (?,?,?,?,?,?,?,?,?)', _result_only(race, cars, top))
                    counts['result_only_races_added_to_denominator'] += 1
                    counts['result_only_races_with_known_field'] += bool(cars)
                    counts['result_only_races_with_top3'] += bool(top)
                    continue
                if not top:
                    continue
                data = json.loads(current['record'])
                if (cars != sorted(rider['car'] for rider in data['riders']) or
                        data['top3'] and top != data['top3']):
                    counts['finishes_held_roster_or_order_disagreed'] += 1
                    continue
                data.update(winners=[top], exacts=[top[:2]], result_evidence='retained_finish_ledger_same_card')
                db.execute('UPDATE races SET record=?,scorable=1 WHERE id=?', (replay._json(data),rid))
                counts['archived_finishes_admitted'] += 1
        evidence = dict(line_ledger_sha256=ledger_sha, public_result_tail_commit=replay.PUBLIC_RESULT_PIN,
                        coverage=dict(sorted(counts.items())))
        db.execute('INSERT INTO meta VALUES (?,?)', ('result_supplement', replay._json(evidence)))
        return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--ledger', type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    print(replay._json(reconcile(args.db, args.ledger)))


if __name__ == '__main__':
    main()
