"""Reproduce the contest release candidate on the archived entry slate."""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from math import fsum
from pathlib import Path
from time import monotonic
import json
import sqlite3
import subprocess
import sys

parser = ArgumentParser(description='Reproduce the DT-R1 contest mix without reading outcomes.')
parser.add_argument('--repo', type=Path, required=True)
parser.add_argument('--legacy-repo', type=Path, required=True)
parser.add_argument('--archive', type=Path, required=True)
args = parser.parse_args()
repo = args.repo.resolve()
legacy_revision = 'c341fa7897d6b58b45be0644a4c8c8d676592c30'
assert subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=args.legacy_repo, text=True).strip() == legacy_revision
sys.path.insert(0, str(repo))

import research.chatgpt_dt_r1 as namespace
namespace.__path__.append(str(args.legacy_repo.resolve()/'research/chatgpt_dt_r1'))
from research.chatgpt_dt_r1.contest_line_study import _distributions, blend, contest_hypotheses, SCORE_DATES
from research.chatgpt_dt_r1.contest_site_shadow import _scenarios, _uniform_forecast
from research.chatgpt_dt_r1.data import _normalize, _key, _verify_file, PINNED_SOURCE_SHA256
from research.chatgpt_dt_r1.features import FeatureBuilder
from research.chatgpt_dt_r1.policy import digest
from research.chatgpt_dt_r1.public_shortlists import MODEL
from scripts.keirin_dt_r1_future_shadow import load_frozen, MODEL_SHA

start = monotonic()
path, source_sha, _ = _verify_file(args.archive, PINNED_SOURCE_SHA256)
forbidden_attempts = []
sql_dates = tuple(day.replace("-", "") for day in SCORE_DATES)

def authorize(action, table, *_):
    if action == sqlite3.SQLITE_READ and table not in ('races','entries','line_predictions'):
        forbidden_attempts.append(table)
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK

def exactas(law):
    by_prefix = defaultdict(list)
    for cars, probability in law.items():
        by_prefix[cars[:2]].append(probability)
    return {cars: fsum(values) for cars, values in by_prefix.items()}

def distribution(law):
    return [dict(cars=list(cars),probability=probability) for cars,probability in sorted(law.items())]

with sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1', uri=True) as con:
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA query_only=ON')
    con.execute('PRAGMA trusted_schema=OFF')
    con.set_authorizer(authorize)
    groups = {}
    for table in ('entries', 'line_predictions'):
        grouped = defaultdict(list)
        for row in con.execute(f'SELECT * FROM {table} WHERE race_date BETWEEN ? AND ?', sql_dates):
            grouped[_key(row)].append(dict(row))
        groups[table] = grouped
    races = [dict(row) for row in con.execute('SELECT * FROM races WHERE race_date BETWEEN ? AND ? ORDER BY race_date,venue_code,rno', sql_dates)]

def first(law):
    return min(law, key=lambda cars: (-law[cars], cars))

model, geo = load_frozen(repo)
builder = FeatureBuilder()
counts = Counter(registered=len(races))
maxima = dict(trifecta=0.0, exacta=0.0)
classes = {'A12':'A1_A2', 'A3':'CHALLENGE', 'S':'S'}
for race in races:
    key = _key(race)
    record = _normalize(race, groups['entries'][key], groups['line_predictions'][key], [], source_sha)
    assert record['result_rows'] == []
    if record['line_status'] != 'CONTESTED':
        counts['no_contest_marker'] += 1
        continue
    shapes = contest_hypotheses(record)
    if shapes is None:
        counts['contested_unsupported'] += 1
        continue
    rivals, layouts = shapes
    competition = classes.get(record['race_class'])
    if competition is not None:
        flat = list(map(list, record['published_line_groups']))
        candidates = [group for group in flat if group[1:3] == list(rivals)]
        assert len(candidates) == 1
        candidates[0][1:3] = [list(rivals)]
        projected = _scenarios(dict(riders=record['riders'], source_sha256=source_sha, line_status='CONTESTED'),
                               dict(source_sha256=source_sha, competition=competition, slot=list(rivals), groups=flat))
        assert tuple(row[2] for row in projected) == layouts
        counts['layout_parity'] += 1
    _, laws = _distributions(builder, model, geo, record, shapes)
    arms = []
    for arm, law in enumerate(laws):
        seed = digest([record['input_sha256'], arm])
        arms.append(dict(race_id=record['race_id'], day=record['day'], model_id=MODEL, model_sha256=MODEL_SHA,
                         cohort='retrospective', status='READY', field_size=record['field_size'],
                         starters=sorted(rider['car'] for rider in record['riders']),
                         input_sha256=seed, feature_input_sha256=digest([seed, 'ARCHIVED_PARITY']),
                         trifectas=distribution(law), exactas=distribution(exactas(law))))
    candidate = _uniform_forecast(*arms)
    expected_tri = blend(*laws[1:], .5)
    for kind, reference in (('trifecta', expected_tri), ('exacta', exactas(expected_tri))):
        actual = {tuple(row['cars']): row['probability'] for row in candidate[kind+'s']}
        assert actual.keys() == reference.keys() and first(actual) == first(reference)
        maxima[kind] = max(maxima[kind], max(abs(actual[cars]-reference[cars]) for cars in actual))
        counts[kind+'_tickets'] += len(actual)
    counts['law_parity'] += 1

assert not forbidden_attempts and counts['law_parity'] == counts['layout_parity'] == 42
assert counts['registered'] == counts['no_contest_marker'] + counts['contested_unsupported'] + counts['law_parity']
assert max(maxima.values()) <= 1e-15
print(json.dumps(dict(schema='DT_R1_CONTEST_ARCHIVED_ENTRY_PARITY_V1', counts=dict(counts),
                      model_sha256=MODEL_SHA, archive_sha256=source_sha, window=SCORE_DATES,
                      old_code=legacy_revision,
                      code_commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=repo,text=True).strip(),
                      max_probability_difference=maxima, same_first_ticket_both_markets=counts['law_parity'],
                      result_table_reads=0, model_fit_runs=0, independent_future_pairs=0,
                      runtime_seconds=round(monotonic()-start,3)), sort_keys=True))
