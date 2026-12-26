"""Local, restartable evaluation of the Site's current models on historical cards."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import date, datetime, timedelta, timezone
import gzip
from hashlib import sha256
from itertools import groupby
import json
import os
from pathlib import Path
import re
import sqlite3
from subprocess import check_output
from time import perf_counter

from race_ai import keirin_nationwide_auto_generator as ab
from race_ai import keirin_long_replay_cards as recovered
from race_ai import keirin_offer_points as offers
from race_ai.gorical import model as gmodel, official as gofficial, replay as greplay, ticket_selection as gselect
from research.chatgpt_dt_r1 import gorione
from research.chatgpt_dt_r1.abilities import augment_abilities
from research.chatgpt_dt_r1.agari import augment_agari
from research.chatgpt_dt_r1.context import augment_features
from research.chatgpt_dt_r1.data import INPUT_FIELDS, input_digest, load_archives
from research.chatgpt_dt_r1.features import FeatureBuilder
from research.chatgpt_dt_r1.historical_replay import digest_file
from research.chatgpt_dt_r1.pipeline import forecast_row, write_private_json
from research.chatgpt_dt_r1.venues import VenueStore


FIRST, LAST = '2023-01-01', '2026-11-30'
POLICY = 'RACE_AI_PUBLIC_MODEL_HISTORICAL_REPLAY_V1'
MODELS = ('a', 'b', 'racecard-a', 'racecard-b', 'dt-r1', 'gorione', 'gorical')
NAMES = dict(zip(MODELS, ('得点・印予想', 'ライン展開予想', '成績重視予想', '仕掛け・差し予想',
                          'DT-R1', 'GORIONE', 'GORICAL')))
METRICS = ('shown', 'top1', 'top4', 'top8', 'exacta')
FAST = tuple(model for model in MODELS if model != 'gorical')
_CARD_KEYS = frozenset(INPUT_FIELDS) | {'input_sha256', 'cohort', 'source_sha256', 'source_available_at',
    'source_available_at_verified', 'pre_cutoff_authenticated', 'identity_scope', 'marks', 'sex'}
PUBLIC_RESULT_PIN = '90af25fa7da65100b97b5adc723cb3bfe5f8cb3a'


def exact_lines(groups, cars):
    if not isinstance(groups, list) or not groups or not all(isinstance(group, list) and group for group in groups):
        return False
    flat = [car for group in groups for car in group]
    return (all(type(car) is int for car in flat) and sorted(flat) == sorted(cars)
            and len(flat) == len(set(flat)))


def exposure(model, day):
    if model == 'dt-r1':
        if '2025-10-01' <= day <= '2026-07-31':
            return 'fit_or_calibration'
        if '2026-08-01' <= day <= '2026-09-30':
            return 'model_selection_period'
        if '2026-01-01' <= day <= '2026-10-31' or '2026-11-23' <= day <= '2026-11-26':
            return 'previous_validation_period'
    if model == 'gorione':
        if '2026-01-01' <= day <= '2026-09-30':
            return 'fit_or_calibration'
        if '2026-10-01' <= day <= '2026-11-22':
            return 'previous_validation_period'
    if model in {'racecard-a', 'racecard-b'} and '2026-10-01' <= day <= '2026-11-22':
        return 'previous_validation_period'
    return 'other_retrospective'


def _four_distinct(offer):
    return len({tuple(order) for order in offer['ranked'][:4]}) == 4


def score(offer, winners, exacts):
    """An official dead heat may pay several orders. A race can hit once."""
    correct, correct_pairs = set(map(tuple, winners)), set(map(tuple, exacts))
    ranked = offer['ranked']

    def hit(choices, winning):
        return bool(winning.intersection(map(tuple, choices))) if choices and winning else None

    return dict(shown=hit(offer['shown'], correct), top1=hit(ranked[:1], correct),
                top4=hit(ranked[:4], correct) if _four_distinct(offer) else None,
                top8=hit(ranked[:8], correct) if len(ranked) >= 8 else None,
                exacta=hit(offer['exactas'], correct_pairs))


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True, allow_nan=False)


def _open_db(path, *, read=False):
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError('PRIVATE_EXISTING_STUDY_DATABASE_REQUIRED')
    db = sqlite3.connect(path.resolve().as_uri() + ('?mode=ro' if read else '?mode=rw'), uri=True, timeout=60)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA trusted_schema=OFF')
    return db


def _line_maps(line_ledger, sqlite_sources):
    sources, lines = {}, {}
    if line_ledger:
        sources['line_ledger_sha256'] = digest_file(line_ledger)
        with gzip.open(line_ledger, 'rt', encoding='utf-8') as stream:
            for raw in stream:
                row = json.loads(raw)
                groups = row.get('published_line_groups')
                roster = sorted(r['car'] for r in row.get('riders', ()) if r.get('started') is True)
                claim = row.get('archived_card_sha256')
                if not claim or not exact_lines(groups, roster):
                    continue
                lines[row['race_id']] = (roster, groups, 'winticket_derived_line_ledger')
    # Reuse the already pinned older dataset for additional validated line groups.
    if sqlite_sources:
        records, audit = load_archives(sqlite_sources)
        sources['line_sqlite_dataset_sha256'] = audit['dataset_sha256']
        for row in records:
            games = row['line_groups']
            roster = sorted(r['car'] for r in row['riders'])
            if row['lines_known'] and exact_lines(games, roster):
                prior = lines.get(row['race_id'])
                if not prior or prior[:2] == (roster, games):
                    lines[row['race_id']] = (roster, games, 'pinned_kdreams_sqlite_lines')
                else:
                    lines[row['race_id']] = ((), (), 'conflicting_sources')
    return lines, sources


def _verified_november_results(coverage):
    from scripts.keirin_publish_shortlist_confidence import _settled_orders

    reports = {}
    for delta in range(7):
        day = (date(2026, 11, 24) + timedelta(days=delta)).isoformat()
        result, roster = (json.loads(check_output(['git', 'show', f'{PUBLIC_RESULT_PIN}:{folder}/{day}.json']))
                          for folder in ('results', 'rosters'))
        reports.update(_settled_orders(day, result, roster, coverage))
    return reports


def prepare(path, archive, tree, line_ledger, sqlite_sources):
    from race_ai.keirin_long_replay_source import iter_archive

    if path.exists() or path.is_symlink() or path.parent.stat().st_mode & 0o077:
        raise ValueError('NEW_PRIVATE_STUDY_DATABASE_REQUIRED')
    lines, lineage = _line_maps(line_ledger, sqlite_sources)
    coverage = Counter()
    public_tail = _verified_november_results(coverage)
    lineage['public_result_tail_commit'] = PUBLIC_RESULT_PIN
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with _open_db(path) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript('''
            CREATE TABLE races (id TEXT PRIMARY KEY, day TEXT NOT NULL, sex TEXT NOT NULL,
                                venue TEXT NOT NULL, slug TEXT NOT NULL, starters INTEGER NOT NULL,
                                result_state TEXT NOT NULL, scorable INTEGER NOT NULL,
                                record TEXT NOT NULL);
            CREATE INDEX races_day ON races(day,id);
            CREATE TABLE forecasts (model TEXT NOT NULL, id TEXT NOT NULL, offer TEXT,
                                    reason TEXT, code_commit TEXT NOT NULL, PRIMARY KEY(model,id));
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        ''')
        conflicts = set()
        for row in iter_archive(archive, tree, coverage):
            if not '2022-12-01' <= row['day'] <= LAST:
                continue
            if row['race_id'] in conflicts:
                coverage['additional_conflicting_canonical_records'] += 1
                continue
            roster = sorted(r['car'] for r in row['riders'])
            field = row['actual_field_size'] if row['actual_field_size'] is not None else len(roster)
            if field != len(roster):
                coverage['archive_roster_changes_detected_at_settlement'] += 1
            claim = lines.get(row['race_id'])
            if claim and claim[0] == roster and row['sex'] != 'female':
                row.update(line_groups=claim[1], published_line_groups=claim[1], lines_known=True,
                           line_status='KNOWN', lines_applicable=True, line_evidence=claim[2])
                coverage[claim[2]] += 1
            elif claim:
                coverage['published_line_roster_or_source_conflict'] += 1
            if (published := public_tail.get(row['race_id'])):
                if published[1] == set(roster):
                    markets = published[3]
                    row.update(winners=[list(markets['3t'])], exacts=[list(markets['2t'])],
                               result_evidence='public_kdreams_netkeirin_agreement')
                    coverage['public_tail_verified_same_roster'] += 1
                else:
                    coverage['public_tail_roster_mismatch'] += 1
            row['input_sha256'] = input_digest(row)
            try:
                db.execute('INSERT INTO races VALUES (?,?,?,?,?,?,?,?,?)', (row['race_id'], row['day'], row['sex'],
                           row['venue_code'], row['venue_slug'], field, row['result_status'],
                           int(bool(row['winners'])), _json(row)))
            except sqlite3.IntegrityError:
                duplicate = db.execute('SELECT record FROM races WHERE id=?', (row['race_id'],)).fetchone()
                if duplicate is None or duplicate['record'] != _json(row):
                    db.execute('DELETE FROM races WHERE id=?', (row['race_id'],))
                    conflicts.add(row['race_id'])
                    coverage['conflicting_canonical_race_removed'] += 1
                else:
                    coverage['identical_canonical_duplicate'] += 1
        report = dict(policy=POLICY, archive_tree_sha256=digest_file(tree), lineage=lineage, coverage=dict(coverage))
        db.execute('INSERT INTO meta VALUES (?,?)', ('prepared', _json(report)))
    return report


def _offer(ranked, shown=None, exactas=()):
    ranked = [list(order) for order in ranked]
    if not ranked:
        return None
    return dict(ranked=ranked[:12], shown=[list(order) for order in (ranked if shown is None else shown)],
                exactas=[list(order) for order in exactas])


def _rule_arms(card):
    riders = []
    for entry in card['riders']:
        row = dict(entry, mark_rank=card['marks'].get(str(entry['car'])))
        row['style'] = {'RYO': 'ALLROUND', 'JIZAI': 'ALLROUND', 'OI': 'MARK'}.get(row['style'], row['style'])
        row['gear'] = row.get('gear_ratio')
        for key in ('win_rate', 'top2_rate', 'top3_rate'):
            if row.get(key) is not None:
                row[key] *= 100
        riders.append(row)
    groups = ([[row['car']] for row in riders] if card['sex'] == 'female' else
              card['line_groups'] if card['lines_known'] else None)
    forecast = ab.generate_evidence_analysis(dict(riders=riders, line_groups=groups))
    return {f'racecard-{arm.lower()}': _offer(forecast[arm]['candidate_tickets']['3t'][:12],
            forecast[arm]['ranked_tickets'][:offers.STANDARD_CAP], forecast[arm]['ranked_2ren_tan'][:2])
            for arm in ('A', 'B') if forecast[arm]['ranked_tickets']}


def _ranks(model, row):
    forecast = forecast_row(model, row)
    if forecast['status'] != 'READY':
        return None
    selected = gorione._market_choices(forecast, None, legacy=False)
    return _offer([choice['cars'] for choice in forecast['trifectas']][:12],
                  selected['tickets'], selected['exacta_top2'])


def _official_arms(original):
    if original is None:
        return {}
    output = ab.generate_A_B(original['snapshot'], generated_at=original['generated_at'])
    return {arm: _offer(output[arm.upper()]['ranked_tickets'],
                        output[arm.upper()]['ranked_tickets'][:offers.STANDARD_CAP]) for arm in ('a', 'b')}


def _gorical_history(row, before, index):
    """Only prior admitted races with at least one target identity affect this recipe."""
    return list({entry['race_id']: entry for rider in row['entrants'] for entry in index[rider['rider_id']]
                 if entry['available_at'] < before}.values())


def _historical_review_at(cutoff):
    return (ab.when(cutoff) - gofficial.T15).astimezone(greplay.JST).isoformat()


def _gorical_card(row, packet=None, venues=None):
    card = greplay.archived_card(dict(row, finish=None, result_rows=[], result_status='MISSING'))[0]
    if card is not None and packet is not None:
        cutoff = packet['published_cutoff_at']
        at = _historical_review_at(cutoff)
        card.update(cutoff_at=cutoff, inputs_as_of=at,
                    scope='RETROSPECTIVE_RECOVERED_ENTRY_FIELDS',
                    context=gofficial._context(row, venues, at))
        published = {rider['car']: rider for rider in row['riders']}
        for entrant in card['entrants']:
            rider = published[entrant['number']]
            entrant.update(pre_rating=rider['competition_points'], age=rider.get('age'), style=rider.get('style'))
        if row['lines_known']:
            card['lines'] = row['line_groups']
    return card


def _read_originals(path):
    if not path:
        return {}
    return {row['snapshot']['race_id']: row for row in map(json.loads, path.read_text().splitlines())}


def _read_retrieval(source):
    if source.is_symlink() or not source.is_file() or source.stat().st_mode & 0o077:
        raise ValueError('PRIVATE_RACECARD_FILE_REQUIRED')
    retrieved = datetime.fromtimestamp(source.stat().st_mtime, timezone.utc).isoformat()
    return source.read_bytes(), retrieved


def prepare_recovered_cards(path, base_db, sources):
    """Start a separate prediction journal on the same prior-results ledger."""
    if path.exists() or path.is_symlink() or path.parent.stat().st_mode & 0o077:
        raise ValueError('NEW_PRIVATE_STUDY_DATABASE_REQUIRED')
    if not sources.is_dir() or sources.is_symlink() or sources.stat().st_mode & 0o077:
        raise ValueError('PRIVATE_RACECARD_SOURCE_DIRECTORY_REQUIRED')
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    coverage, accepted, checked = Counter(), [], []
    with closing(_open_db(base_db, read=True)) as base, closing(_open_db(path)) as db:
        base.backup(db)
        with db:
            db.execute('DELETE FROM forecasts')
            db.execute('CREATE TABLE recovered_cards (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
            for source in sorted(sources.glob('net-*.private.html')):
                rid = source.name.removeprefix('net-').removesuffix('.private.html')
                if not re.fullmatch(r'20[0-9]{10}', rid):
                    continue
                raw, retrieved = _read_retrieval(source)
                checked.append(['netkeirin', rid, sha256(raw).hexdigest()])
                coverage['entry_pages_checked'] += 1
                target = db.execute('SELECT record,starters,result_state,sex FROM races WHERE id=?', (rid,)).fetchone()
                if target is None or target['sex'] not in ('male', 'female'):
                    coverage['held:LEDGER_RACE_OR_SEX_UNVERIFIED'] += 1
                    continue
                row = json.loads(target['record'])
                if not row['field_supported'] or target['result_state'] == 'CANCELLED' or len(row['riders']) != target['starters']:
                    coverage['held:LEDGER_STARTER_MISMATCH'] += 1
                    continue
                source_card = {key: val for key, val in row.items() if key in _CARD_KEYS or key == 'archive_source'}
                witness_path = sources / f'win-{rid}.private.html'
                witness = _read_retrieval(witness_path) if witness_path.exists() else None
                if witness is not None:
                    checked.append(['winticket', rid, sha256(witness[0]).hexdigest()])
                    coverage['home_witness_pages_checked'] += 1
                official_path = sources / f'official-visible-{rid}.private.json'
                official_card = _read_retrieval(official_path)[0] if official_path.exists() else None
                if official_card is not None:
                    checked.append(['keirin.jp-visible', rid, sha256(official_card).hexdigest()])
                    coverage['official_card_transcriptions_checked'] += 1
                try:
                    packet = recovered.read_netkeirin(raw, source_card, retrieved_at=retrieved,
                                                      home_witness=witness, official_card=official_card)
                except ValueError as exc:
                    reason = str(exc)
                    coverage['held:' + (reason if re.fullmatch(r'[A-Z0-9_]+', reason) else 'INVALID_PUBLISHED_FACT')] += 1
                    continue
                payload = _json(packet)
                db.execute('INSERT INTO recovered_cards VALUES (?,?)', (rid, payload))
                accepted.append([rid, sha256(payload.encode()).hexdigest()])
                coverage['entry_pages_admitted'] += 1
                coverage['admitted:' + row['day'][:7]] += 1
                coverage['winticket_h_races_admitted'] += 'home_witness' in packet['evidence']
                coverage['keirin_jp_h_races_admitted'] += 'official_card' in packet['evidence']
            audit = dict(coverage=coverage, date_scope=[FIRST, LAST],
                         checked_page_manifest_sha256=ab.digest(checked),
                         admitted_card_manifest_sha256=ab.digest(accepted),
                         source_scope='RETROSPECTIVE_ENTRY_FIELDS_WITH_CORROBORATED_HOME_COUNTS',
                         gorical_inputs='published_entry_context_with_existing_two_day_history_lag',
                         pre_cutoff_original=False)
            db.execute('INSERT INTO meta VALUES (?,?)', ('recovered_cards', _json(audit)))
    return audit


def _recovery_verified(reader):
    value = reader.execute("SELECT value FROM meta WHERE key='recovered_cards'").fetchone()
    if value is None:
        return False
    expected = json.loads(value[0])['admitted_card_manifest_sha256']
    actual = [[row['id'], sha256(row['payload'].encode()).hexdigest()] for row in reader.execute(
        'SELECT id,payload FROM recovered_cards ORDER BY id')]
    if ab.digest(actual) != expected:
        raise ValueError('RECOVERED_RACECARD_MANIFEST_CHANGED')
    return True


def run(path, family, first, last, weights, official_originals, code_commit):
    if not FIRST <= first <= last <= LAST:
        raise ValueError('STUDY_DATE_SCOPE')
    started = perf_counter()
    stats = Counter()
    if family == 'fast':
        from research.chatgpt_dt_r1 import public_card_replay

        frozen, venues = public_card_replay.load_frozen(Path(__file__).resolve().parents[1])
        trained = {'dt-r1': frozen, 'gorione': gorione.load_model_bytes(weights.read_bytes())}
        builder = FeatureBuilder()
        originals = _read_originals(official_originals)
        current_time = datetime.now(timezone.utc).isoformat()
        requested = FAST
    else:
        history = defaultdict(list)
        venues = VenueStore.load()
        requested = ('gorical',)
    with _open_db(path) as reader, _open_db(path) as writer:
        if reader.execute('SELECT 1 FROM meta WHERE key=?', ('prepared',)).fetchone() is None:
            raise ValueError('STUDY_PREPARATION_UNFINISHED')
        is_recovery = _recovery_verified(reader)
        if is_recovery and official_originals is not None:
            raise ValueError('OFFICIAL_ORIGINALS_AND_RETROSPECTIVE_CARDS_REQUIRE_SEPARATE_JOURNALS')
        # Month/day checkpoints are additive, and code changes need a fresh journal.
        for row in reader.execute('SELECT DISTINCT model,code_commit FROM forecasts'):
            if row['model'] in requested and row['code_commit'] != code_commit:
                raise ValueError('REPLAY_CODE_PIN_CHANGED')
        writer.execute('CREATE INDEX IF NOT EXISTS forecasts_id ON forecasts(id)')
        days = [row['day'] for row in reader.execute('SELECT DISTINCT day FROM races WHERE day<=? ORDER BY day', (last,))]
        for day in days:
            rows = [json.loads(entry['record']) for entry in reader.execute(
                'SELECT record FROM races WHERE day=? ORDER BY id', (day,))]
            done = {(row['model'], row['id']) for row in writer.execute(
                'SELECT f.model,f.id FROM forecasts f JOIN races r ON f.id=r.id WHERE r.day=?', (day,))}
            cards = dict(reader.execute('SELECT c.id,c.payload FROM recovered_cards c JOIN races r ON c.id=r.id WHERE r.day=?',
                                        (day,))) if is_recovery else {}
            pending = [row for row in rows if first <= day and 5 <= len(row['riders']) <= 9 and
                       row['result_status'] != 'CANCELLED' and
                       (not is_recovery or row['race_id'] in cards) and
                       any((model, row['race_id']) not in done for model in requested)]
            # Targets enter each model only as result-free cards. Later-day history is
            # populated after every requested prediction for the current day is frozen.
            offers_for_day = []
            for row in pending:
                rid = row['race_id']
                packet = json.loads(cards[rid]) if is_recovery else None
                card = packet['card'] if packet else {key: value for key, value in row.items() if key in _CARD_KEYS}
                if input_digest(card) != card['input_sha256']:
                    raise ValueError('HISTORICAL_STARTER_INPUT_CHANGED')
                arms, holds = {}, {}
                if not card['field_supported']:
                    holds.update(dict.fromkeys(requested, 'INVALID_STARTERS'))
                elif row['actual_field_size'] not in (None, len(card['riders'])):
                    holds.update(dict.fromkeys(requested, 'ACTUAL_ROSTER_CHANGED_NO_PRE_RACE_PROOF'))
                elif family == 'fast':
                    try:
                        original = originals.get(rid) if not packet else None
                        if packet:
                            arms.update({arm.lower(): _offer(ranked, ranked[:offers.STANDARD_CAP])
                                         for arm, ranked in recovered.rank(packet['rank_input']).items()})
                        elif original is not None and {r['car'] for r in original['snapshot']['riders']} == {
                                r['car'] for r in card['riders']}:
                            arms.update(_official_arms(original))
                    except (TypeError, ValueError):
                        holds.update(dict.fromkeys(('a', 'b'), 'OFFICIAL_INPUT_HELD'))
                    try:
                        arms.update(_rule_arms(card))
                    except (TypeError, ValueError):
                        holds.update(dict.fromkeys(('racecard-a', 'racecard-b'), 'STARTER_FACTS_INSUFFICIENT'))
                    features = builder.transform(card)
                    feature_time = _historical_review_at(packet['published_cutoff_at']) if packet else current_time
                    featured = augment_abilities(augment_agari(augment_features(
                        [features], venue_store=venues, as_of=feature_time)))[0]
                    arms.update({name: _ranks(model, featured) for name, model in trained.items()})
                else:
                    gorical_card = _gorical_card(card, packet, venues)
                    if gorical_card:
                        # Keep the archive history's two-calendar-day lag
                        # even when a target has a wall-clock cutoff.
                        before = greplay._boundary(date.fromisoformat(day))
                        past = _gorical_history(gorical_card, before, history)
                        forecast = gmodel.predict(gorical_card, past, seed=greplay.seed_for(rid), config=gmodel.SimulationConfig())
                        ranked, shown = gselect.ranked_tickets(forecast)[:12], gselect.make_selection(forecast)['tickets']
                        arms['gorical'] = _offer((map(int, order.split('-')) for order in ranked),
                                                (map(int, order.split('-')) for order in shown))
                for model in requested:
                    if (model, rid) in done:
                        continue
                    offer = arms.get(model)
                    fallback = 'OFFICIAL_PRE_RACE_ORIGINAL_MISSING' if model in ('a', 'b') else 'INSUFFICIENT_CARD_FEATURES'
                    reason = None if offer else holds.get(model, fallback)
                    offers_for_day.append((model, rid, _json(offer) if offer else None, reason, code_commit))
                    stats[model] += bool(offer)
                    stats['attempts'] += 1
            if offers_for_day:
                with writer:
                    writer.executemany('INSERT INTO forecasts VALUES (?,?,?,?,?)', offers_for_day)
            if pending:
                print(_json(dict(day=day, family=family, processed=len(pending), counters=dict(stats),
                                 seconds=round(perf_counter()-started, 1))), flush=True)
            if family == 'fast':
                builder.update_day(rows)
            else:
                for row in rows:
                    _, observed = greplay.archived_card(row)
                    if observed:
                        for entry in observed['entrants']:
                            history[entry['rider_id']].append(observed)
    return dict(family=family, totals=dict(stats), seconds=round(perf_counter()-started, 1))


def _race_counts(offer, truth, official_pairs):
    totals = Counter(eligible=1, attempted=offer is not None, predicted=bool(offer and offer['offer']))
    if not totals['predicted']:
        if offer:
            totals[f"hold:{offer['reason']}"] += 1
        return totals
    for label, hit in score(json.loads(offer['offer']), truth, official_pairs).items():
        if hit is not None:
            totals[f'{label}_scored'] += 1
            totals[f'{label}_hits'] += hit
    return totals


def _summary(model, group, values):
    summary = dict(model=model, model_name=NAMES[model], group=group, **values)
    for label in METRICS:
        n = values[f'{label}_scored']
        summary[f'{label}_scored'] = n
        summary[f'{label}_hits'] = values[f'{label}_hits']
        summary[f'{label}_rate'] = values[f'{label}_hits']/n if n else None
    return summary


def report(path, first, last, output):
    groups, coverage, common = defaultdict(Counter), Counter(), defaultdict(Counter)
    venue_names = {record.venue_code: record.name for record in VenueStore.load().records}
    cohorts = {'all_public': MODELS, 'historical_card_models': MODELS[2:]}
    sex_labels = {'male': '男子', 'female': '女子', 'unknown': '区分未確認'}
    with _open_db(path, read=True) as reader:
        lineage = json.loads(reader.execute('SELECT value FROM meta WHERE key=?', ('prepared',)).fetchone()[0])
        supplement = reader.execute('SELECT value FROM meta WHERE key=?', ('result_supplement',)).fetchone()
        if supplement:
            lineage['result_supplement'] = json.loads(supplement[0])
        recovery = reader.execute("SELECT value FROM meta WHERE key='recovered_cards'").fetchone()
        if recovery:
            lineage['retrospective_racecard_recovery'] = json.loads(recovery[0])
        versions = dict(reader.execute('SELECT DISTINCT model,code_commit FROM forecasts'))
        results = reader.execute('''SELECT r.id,r.day,r.sex,r.venue,r.slug,r.starters,r.result_state,r.scorable,
                                           json_extract(r.record,'$.winners') AS winners,
                                           json_extract(r.record,'$.exacts') AS exacts,f.model,f.offer,f.reason
                                    FROM races r LEFT JOIN forecasts f ON f.id=r.id
                                    WHERE r.day BETWEEN ? AND ? ORDER BY r.id,f.model''', (first, last))
        for _, records in groupby(results, key=lambda r: r['id']):
            records = list(records)
            base = records[0]
            coverage['registered'] += 1
            field, sex, venue = base['starters'], base['sex'], base['venue']
            venue_names.setdefault(venue, base['slug'])
            coverage[f'field:{field}'] += 1
            coverage[f'sex:{sex}'] += 1
            coverage[f'month:{base["day"][:7]}'] += 1
            if not 5 <= field <= 9 or base['result_state'] == 'CANCELLED':
                coverage['cancelled_or_outside_requested_field'] += 1
                continue
            coverage['eligible'] += 1
            coverage['winner_verified_in_archive'] += base['scorable']
            truth, exacts = json.loads(base['winners']), json.loads(base['exacts'])
            offered = {rec['model']: rec for rec in records if rec['model']}
            comparison = {model for model, item in offered.items() if item['offer'] and
                          _four_distinct(json.loads(item['offer']))}
            shared = {cohort: arms for cohort, arms in cohorts.items() if truth and set(arms) <= comparison}
            for model in MODELS:
                key = exposure(model, base['day'])
                dimensions = (('all', 'all'), ('sex', sex), ('venue', venue), ('field', str(field)),
                              ('venue_sex', f'{venue}:{sex}'), ('month', base['day'][:7]),
                              ('year', base['day'][:4]), ('evaluation_history', key))
                totals = _race_counts(offered.get(model), truth, exacts)
                for dim in dimensions:
                    groups[(model, *dim)].update(totals)
                for cohort, arms in shared.items():
                    if model in arms:
                        for dim in dimensions[:-1]:
                            common[cohort, model, *dim].update(totals)

    def result_row(model, dimension, label, values):
        venue = venue_names.get(label.split(':')[0]) if dimension in ('venue', 'venue_sex') else None
        sex = sex_labels.get(label.split(':')[-1]) if dimension in ('sex', 'venue_sex') else None
        return _summary(model, label, values) | dict(dimension=dimension, venue_name=venue, sex_label=sex)

    answers = [result_row(model, dimension, label, vals) | dict(cohort='all_eligible')
               for (model, dimension, label), vals in sorted(groups.items())]
    common_rows = [result_row(model, dimension, label, vals) | dict(cohort=cohort)
                   for (cohort, model, dimension, label), vals in sorted(common.items())]
    result = dict(policy=POLICY, first=first, last=last, data_lineage=lineage, prediction_code=versions,
                  coverage=dict(coverage), groups=answers,
                  common_top4=common_rows,
                  common_top4_coverage={cohort: common[(cohort, arms[0], 'all', 'all')]['top4_scored']
                                        for cohort, arms in cohorts.items()})
    output.mkdir(mode=0o700, exist_ok=True)
    write_private_json(output/'results.json', result)
    columns = ['model', 'model_name', 'cohort', 'dimension', 'group', 'venue_name', 'sex_label',
               'eligible', 'attempted', 'predicted'] + [
        f'{metric}_{field}' for metric in METRICS for field in ('scored', 'hits', 'rate')]
    target = output/'hit-rates.csv'
    staging = output/'.hit-rates.csv.tmp'
    with staging.open('w', encoding='utf-8-sig', newline='') as stream:
        table = csv.DictWriter(stream, columns, extrasaction='ignore')
        table.writeheader()
        table.writerows(answers + common_rows)
    staging.replace(target)
    print(_json(dict(coverage=dict(coverage), summary=[item for item in answers if item['dimension']=='all'])))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    operations = parser.add_subparsers(dest='command', required=True)
    ingest = operations.add_parser('prepare')
    ingest.add_argument('--archive', type=Path, required=True)
    ingest.add_argument('--tree', type=Path, required=True)
    ingest.add_argument('--line-ledger', type=Path)
    ingest.add_argument('--line-sqlite', action='append', type=Path, default=[])
    recovery = operations.add_parser('recover-racecards')
    recovery.add_argument('--base-db', type=Path, required=True)
    recovery.add_argument('--netkeirin-card-directory', type=Path, required=True)
    replay = operations.add_parser('run')
    replay.add_argument('--family', choices=('fast', 'gorical'), required=True)
    replay.add_argument('--gorione-weights', type=Path)
    replay.add_argument('--official-originals', type=Path)
    replay.add_argument('--code-commit', required=True)
    summary = operations.add_parser('report')
    summary.add_argument('--out', type=Path, required=True)
    for command in (replay, summary):
        command.add_argument('--first', default=FIRST)
        command.add_argument('--last', default=LAST)
    args = parser.parse_args()
    if args.command == 'prepare':
        print(_json(prepare(args.db, args.archive, args.tree, args.line_ledger, args.line_sqlite)))
    elif args.command == 'recover-racecards':
        print(_json(prepare_recovered_cards(args.db, args.base_db, args.netkeirin_card_directory)))
    elif args.command == 'run':
        if args.family == 'fast' and args.gorione_weights is None:
            parser.error('--gorione-weights is required for the current fast models')
        print(_json(run(args.db, args.family, args.first, args.last, args.gorione_weights,
                        args.official_originals, args.code_commit)))
    else:
        report(args.db, args.first, args.last, args.out)


if __name__ == '__main__':
    main()
