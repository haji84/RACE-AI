"""Measure missing lineup effects and train against Site-style inputs."""
from argparse import ArgumentParser
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from itertools import groupby
import json
from math import fsum
from pathlib import Path
import re
import subprocess
from time import monotonic

from scripts.keirin_dt_r1_future_shadow import load_frozen

from .abilities import augment_abilities
from .agari import augment_agari
from .context import augment_features
from .data import PINNED_SOURCE_SHA256, SOURCE_COMMIT, input_digest, load_archives
from .features import FEATURE_NAMES, FeatureBuilder
from .frozen_followup import blind_target, check
from .history_mix_study import PROPER_METRICS, RANK_METRICS, _score, paired_difference
from .model import RankModel, fit_ranker
from .pipeline import _result_key, write_private_json


TRAIN = ('2026-01-01', '2026-03-31')
EVALUATE = ('2026-11-01', '2026-11-22')
TRAIN_FILE = 'keirin.db'
EVAL_FILE = 'keirin_2026q4.db'
FIT_FILE = 'fitted-models.json'
REPORT_FILE = 'aggregate.json'
SCHEMA = 'DT_R1_SITE_MISSING_LINE_STUDY_V1'
GEOMETRY_AS_OF = '2026-11-30T15:00:00+00:00'
FITTED_ARMS = ('train_with_lines', 'train_without_lines')
MISSING_ARMS = ('frozen_without_lines', *FITTED_ARMS)
WITH_LINES_ARM = 'frozen_with_lines'
FIT_SETTINGS = dict(ridge=.01, use_pairs=True, max_iter=100)
ENTRY_FIELDS = ('car', 'rider_class', 'style', 'competition_points', 'win_rate',
                'top2_rate', 'top3_rate', 'age', 'gear_ratio', 'b_count')


def site_card(record, *, keep_lines):
    row = blind_target(record)
    riders = []
    for source in row['riders']:
        rider = {key: source.get(key) for key in ENTRY_FIELDS}
        rider.update(identity_key=None, identity_usable=False, official_registration_id=None,
                     identity_status='UNRESOLVED_RACE_SCOPED', identity_collision=False,
                     identity_collision_risk=True)
        rider['missing_fields'] = [key for key in ENTRY_FIELDS[3:] if rider[key] is None]
        riders.append(rider)
    groups = [list(line) for line in row['line_groups']] if keep_lines and row['lines_known'] else []
    line_status = 'KNOWN' if groups else 'MISSING'
    row.update(riders=riders, published_line_groups=groups, line_groups=groups,
               line_status=line_status, lines_known=bool(groups))
    row['input_sha256'] = input_digest(row)
    return row


def _eligible_line_context(record):
    return record['lines_applicable'] and record['line_status'] != 'CONTESTED'


def _records(archive, expected_name, window):
    check(archive.name == expected_name, 'SITE_LINE_WRONG_ARCHIVE')
    rows, provenance = load_archives((archive,))
    rows = [row for row in rows if window[0] <= row['day'] <= window[1]]
    check(rows and rows[0]['day'] == window[0] and rows[-1]['day'] == window[1],
          'SITE_LINE_WINDOW_NOT_COVERED')
    return rows, provenance['dataset_sha256']


def _contract(repo):
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
    return dict(schema=SCHEMA, code_commit=revision, source_commit=SOURCE_COMMIT,
                archive_sha256=PINNED_SOURCE_SHA256, fit_dates=list(TRAIN),
                evaluation_dates=list(EVALUATE), parameters=FIT_SETTINGS)


def fit(repo, archive, output):
    start = monotonic()
    records, dataset = _records(archive, TRAIN_FILE, TRAIN)
    builder = FeatureBuilder()
    samples = {arm: [] for arm in FITTED_ARMS}
    counts = Counter(registered=len(records))
    for record in records:
        if not _eligible_line_context(record):
            counts['not_applicable_or_contested'] += 1
            continue
        truth = _result_key(record)
        if truth is None:
            counts['result_held'] += 1
            continue
        observed = builder.transform(site_card(record, keep_lines=True))
        missing = builder.transform(site_card(record, keep_lines=False))
        if observed['feature_status'] != 'READY' or missing['feature_status'] != 'READY':
            counts['input_held'] += 1
            continue
        for arm, row in zip(FITTED_ARMS, (observed, missing), strict=True):
            samples[arm].append(dict(row, top3=list(truth), finish=record['finish']))
        counts['common'] += 1
        counts['with_lines_before_mask'] += int(observed['lines_known'])
    check(counts['common'] == len(samples[FITTED_ARMS[0]]) == len(samples[FITTED_ARMS[1]]) and
          counts['with_lines_before_mask'] > 0, 'SITE_LINE_TRAIN_PARTITION')
    models = {arm: fit_ranker(samples.pop(arm), before='2026-04-01', **FIT_SETTINGS).to_dict()
              for arm in FITTED_ARMS}
    result = dict(_contract(repo), models=models, fit_dataset_sha256=dataset,
                  training_counts=dict(counts), fit_seconds=round(monotonic() - start, 3),
                  frozen_at=datetime.now(timezone.utc).isoformat())
    path = output / FIT_FILE
    write_private_json(path, result)
    return dict(counts=counts, fit_sha256=sha256(path.read_bytes()).hexdigest(),
                fit_seconds=result['fit_seconds'], model_sha={arm: v['model_sha256'] for arm, v in models.items()})


def _joint(model, card):
    candidates = model.distribution(card)['trifectas']
    mass = {tuple(item['cars']): item['probability'] for item in candidates}
    check(len(mass) == len(candidates) and abs(fsum(mass.values()) - 1) < 1e-9,
          'SITE_LINE_JOINT_DISTRIBUTION')
    return mass


def _wider(card, geometry):
    with_context = augment_features([card], venue_store=geometry, as_of=GEOMETRY_AS_OF,
                                   allow_current_geometry_assumption=False)
    return augment_abilities(augment_agari(with_context))[0]


def _summarize(by_day, arms):
    aggregates = {}
    for arm in arms:
        totals = sum((scores[arm] for scores in by_day.values()), Counter())
        n = totals['n']
        aggregates[arm] = dict(n=n, hits={key: totals[key] for key in RANK_METRICS},
                               proper={key: totals[key] / n for key in PROPER_METRICS} if n else None)
    check(len({record['n'] for record in aggregates.values()}) == 1, 'SITE_LINE_MATCHED_DENOMINATOR')
    return aggregates


def evaluate(repo, archive, output, expected_fit_sha):
    start = monotonic()
    raw = (output / FIT_FILE).read_bytes()
    check(sha256(raw).hexdigest() == expected_fit_sha, 'SITE_LINE_FITTED_PIN')
    fitted = json.loads(raw)
    contract = _contract(repo)
    fit_revision = fitted['code_commit']
    check(type(fit_revision) is str and re.fullmatch(r'[0-9a-f]{40}', fit_revision) is not None and
          subprocess.run(['git', 'merge-base', '--is-ancestor', fit_revision, contract['code_commit']],
                         cwd=repo, check=False).returncode == 0, 'SITE_LINE_FIT_REVISION')
    check(all(fitted[key] == value for key, value in contract.items() if key != 'code_commit') and
          set(fitted['models']) == set(FITTED_ARMS), 'SITE_LINE_FITTED_CONTRACT')
    fresh = {arm: RankModel.from_dict(fitted['models'][arm]) for arm in FITTED_ARMS}
    check(all(model.feature_names == FEATURE_NAMES for model in fresh.values()), 'SITE_LINE_FITTED_FEATURES')
    current, geometry = load_frozen(repo)
    records, dataset = _records(archive, EVAL_FILE, EVALUATE)
    builder = FeatureBuilder()
    counts = Counter(registered=len(records))
    by_group = {'hidden_known_lines': {}, 'naturally_missing_lines': {}}
    for day, group in groupby(records, key=lambda item: item['day']):
        prepared = []
        for record in group:
            if not _eligible_line_context(record):
                counts['not_applicable_or_contested'] += 1
                continue
            hidden = builder.transform(site_card(record, keep_lines=False))
            if hidden['feature_status'] != 'READY':
                counts['input_held'] += 1
                continue
            laws = dict(frozen_without_lines=_joint(current, _wider(hidden, geometry)))
            laws.update({arm: _joint(model, hidden) for arm, model in fresh.items()})
            key = 'naturally_missing_lines'
            if record['lines_known']:
                observed = builder.transform(site_card(record, keep_lines=True))
                check(observed['feature_status'] == 'READY' and observed['lines_known'], 'SITE_LINE_KNOWN_INPUT')
                laws[WITH_LINES_ARM] = _joint(current, _wider(observed, geometry))
                key = 'hidden_known_lines'
            check(all(law.keys() == laws[MISSING_ARMS[0]].keys() for law in laws.values()),
                  'SITE_LINE_TICKET_SUPPORT_CHANGED')
            prepared.append((key, laws, record))
        for key, laws, record in prepared:
            truth = _result_key(record)
            if truth is None:
                counts['result_held'] += 1
                continue
            bucket = by_group[key].setdefault(day, {arm: Counter() for arm in laws})
            counts[key] += 1
            for arm, law in laws.items():
                bucket[arm].update(_score(law, truth))
                bucket[arm]['n'] += 1

    primary = by_group['hidden_known_lines']
    check(primary and sum(counts[key] for key in (*by_group, 'not_applicable_or_contested',
                                                 'input_held', 'result_held')) == counts['registered'],
          'SITE_LINE_EVALUATION_PARTITION')
    metrics = {'hidden_known_lines': _summarize(primary, (*MISSING_ARMS, WITH_LINES_ARM)),
               'naturally_missing_lines': _summarize(by_group['naturally_missing_lines'], MISSING_ARMS)}
    candidate = FITTED_ARMS[1]
    controls = (MISSING_ARMS[0], FITTED_ARMS[0])
    diff = {control: paired_difference(primary, candidate, control) for control in controls}
    masking_drop = paired_difference(primary, MISSING_ARMS[0], WITH_LINES_ARM)
    gate = dict(trifecta_one=all(d['tri1']['delta'] > 0 for d in diff.values()),
                exacta_one=all(d['ex1']['delta'] >= 0 for d in diff.values()),
                proper_scores=all(d[key]['delta'] <= 0 for d in diff.values() for key in PROPER_METRICS))
    result = dict(contract, scope='ARCHIVED_RACES_WITH_SIMULATED_MISSING_LINEUP',
                  frozen_fit_sha256=expected_fit_sha, fit_code_commit=fit_revision, fit_action=fitted['frozen_at'],
                  fit_dataset_sha256=fitted['fit_dataset_sha256'], evaluation_dataset_sha256=dataset,
                  training_counts=fitted['training_counts'], evaluation_counts=dict(counts),
                  model_sha={arm: value['model_sha256'] for arm, value in fitted['models'].items()},
                  deployed_model_sha=current.to_dict()['model_sha256'], metrics=metrics,
                  candidate_vs_controls=diff, effect_of_hiding_known_lines=masking_drop,
                  gate=gate, advance_to_prospective=all(gate.values()), production_promoted=False,
                  freeze_before_results_verified=False, fit_seconds=fitted['fit_seconds'],
                  evaluation_seconds=round(monotonic() - start, 3))
    write_private_json(output / REPORT_FILE, result)
    return {key: result[key] for key in ('evaluation_counts', 'metrics', 'gate', 'evaluation_seconds')}


def main():
    args = ArgumentParser(description=__doc__)
    args.add_argument('--archive', type=Path, required=True)
    args.add_argument('--output', type=Path, required=True)
    args.add_argument('--score-fit-sha')
    options = args.parse_args()
    repo = Path(__file__).resolve().parents[2]
    output = options.output.resolve()
    check(repo not in (output, *output.parents) and output.is_dir() and output.stat().st_mode & 0o077 == 0,
          'SITE_LINE_PRIVATE_OUTPUT_REQUIRED')
    if options.score_fit_sha is None:
        receipt = fit(repo, options.archive, output)
    else:
        receipt = evaluate(repo, options.archive, output, options.score_fit_sha)
    print(json.dumps(receipt, sort_keys=True, allow_nan=False))


if __name__ == '__main__':
    main()
