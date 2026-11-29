"""Test a fixed addition of older cards to the pinned 106-feature DT-R1 fit."""

import argparse
from collections import Counter
from hashlib import file_digest
from importlib import import_module, util
from itertools import groupby
import json
from pathlib import Path
from time import monotonic

import numpy as np

from research import chatgpt_dt_r1 as dt
from research.chatgpt_dt_r1.archive_line_order_only_study import (
    EVAL, FIT, ROLE, build_history, mask_roles,
)
from research.chatgpt_dt_r1.boosted_first_study import week_groups
from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256, load_archives
from research.chatgpt_dt_r1.features import FEATURE_NAMES
from research.chatgpt_dt_r1.frozen_followup import blind_target, check
from research.chatgpt_dt_r1.history_mix_study import METRICS, PROPER_METRICS, RANK_METRICS, _score, paired_difference
from research.chatgpt_dt_r1.model import fit_ranker
from research.chatgpt_dt_r1.order_only_future_candidate import MODEL_SHA, load_frozen
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json
from research.chatgpt_dt_r1.policy import digest

OLD_FIT = ('2024-01-01', '2025-09-30')
OLD_PADDING = '2023-12-25'
LEGACY = {
    'cards-2023.jsonl': '4d5319352aaac08596d7ee83520ba3ce7543b52a4f963bee586ebaf98153e8b4',
    'cards-2024.jsonl': '3f545063a75c91a1bc94ddbfd34c6b85a4ed90c214daf6ffd1fb5748c2a65bbe',
    'cards-2025.jsonl': '992f7265ee6a25cac290f81ef6644cb8951bccc474254b3509303005670bcf16',
    'history-2023.jsonl': 'fd29b875a8ec2a5e09d3e385eef94604b2e652630ac76d5bd50f002abbc017b6',
    'history-2024.jsonl': 'f6a3e5f6e48cb96a017d9943d3d3eeea8d3339f7013ee898ad430cdbc789cb6a',
    'history-2025.jsonl': 'd9b2fb3d49508679e96f1fbc38bd79d1b8658be7b7a0cc0eb9c0a7487fd0895a',
    'replay.py': 'b139a53004f21f35f62cfa2788dabd50190a3499c6f8477d814943a9cbdf974f',
}
LINEUP_CODE = {
    'archive_line_training': '5423dd77a69ece0af19ef308373db93edaf31a17c8a65c2c53c383aa8aabbb5e',
    'netkeirin_archive_lineup': '7da8e6fce79894342a75acb86658f058f38c5c3acf3961e5b31d1259d6476747',
}
LINEUP_REVISION = '4f85f64cb95f2f1f5825fd33e2ed88f5bbc1051b'
LINEUP_SHA = '188a04241809a41ae9f7bfac3861225666361c6d3cb81e3387ddf4815e6b14e0'
BASE_FINGERPRINT = '76449c97a4c378d15434d2e36c23d505c77466110df654d75cce9e952c3c8078'
BASE_EVIDENCE = 'research/chatgpt_dt_r1/evidence/20261128-engine-history-followup/line-order-only-aggregate.json'
ARMS = ('fixed_106', 'older_extension')


def file_sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def input_readers(legacy, lineup_checkout):
    for name, pin in LEGACY.items():
        check(file_sha(legacy / name) == pin, f'EXTENSION_LEGACY_SHA:{name}')
    for name, pin in LINEUP_CODE.items():
        check(file_sha(lineup_checkout / (name + '.py')) == pin, f'EXTENSION_LOADER_SHA:{name}')
    module = util.spec_from_file_location('verified_legacy_dt_r1', legacy / 'replay.py')
    replay = util.module_from_spec(module)
    module.loader.exec_module(replay)
    dt.__path__.append(str(lineup_checkout))
    try:
        lines = import_module(f'{dt.__name__}.netkeirin_archive_lineup')
        archive = import_module(f'{dt.__name__}.archive_line_training')
    finally:
        dt.__path__.remove(str(lineup_checkout))
    for name, loaded in zip(('netkeirin_archive_lineup', 'archive_line_training'), (lines, archive), strict=True):
        check(file_sha(Path(loaded.__file__)) == LINEUP_CODE[name], 'EXTENSION_IMPORTED_LOADER_SHA')
    check(lines.RELEASE_SHA256 == LINEUP_SHA, 'EXTENSION_RELEASE_PIN')
    return replay, lines, archive


def older_inputs(root, replay, lines, archive, release, coverage):
    supplemental = lines.read_lineup_release(release)
    for year in (2023, 2024, 2025):
        cards = (row for row in replay.lines(root / f'cards-{year}.jsonl')
                 if OLD_PADDING <= row['date'] <= OLD_FIT[1])
        history = (row for row in replay.lines(root / f'history-{year}.jsonl')
                   if OLD_PADDING <= row['date'] <= OLD_FIT[1])
        for day, raw_group in groupby(cards, key=lambda row: row['date']):
            ready = []
            for raw in raw_group:
                check(raw['source'] == 'pinned_monthly_csv', 'EXTENSION_LEGACY_SOURCE')
                card = replay.normalize_card(raw)
                if OLD_FIT[0] <= day and card['lines_applicable']:
                    state, projection = lines.match_archived_lineup(raw, supplemental.get(raw['race_id'], ()))
                    if state == 'matched':
                        card = archive.attach_archive_lineup(card, projection, source_sha256=LINEUP_SHA)
                        check(card['lines_known'], 'EXTENSION_LINE_MATCH')
                    coverage[state] += 1
                ready.append(mask_roles(card))
            yield from replay.daily_truth(ready, history)
        check(next(history, None) is None, 'EXTENSION_LEGACY_HISTORY_UNMATCHED')


def training_rows(records, window, *, legacy, coverage):
    rows = []
    for day, group, earlier in week_groups(records, *window):
        builder = build_history(earlier)
        for row in group:
            coverage['registered'] += 1
            truth = tuple(row.get('top3') or ()) if legacy else _result_key(row)
            if not truth:
                continue
            # The existing Q4 constructor defines the frozen candidate's exact input.
            if legacy:
                featured = builder.transform(blind_target(row))
                featured.update(top3=list(truth), finish=row['finish'])
            else:
                featured = builder.transform(mask_roles(row))
            if featured['feature_status'] != 'READY':
                continue
            check(tuple(featured['top3']) == tuple(truth) and
                  tuple(featured['feature_names']) == FEATURE_NAMES, 'EXTENSION_TRAINING_LABEL')
            latest = featured['history_evidence']['latest_history_day']
            check(latest is None or latest < day.isoformat(), 'EXTENSION_TRAINING_CLOCK')
            coverage['labeled'] += 1
            coverage['with_published_order'] += int(featured['lines_known'])
            rows.append(featured)
    return rows


def train_fingerprint(rows):
    return digest([
        {'race_id': row['race_id'], 'input': row['input_sha256'],
         'features': row['feature_input_sha256'], 'finish': row.get('finish'), 'top3': row['top3']}
        for row in rows
    ])


def evaluate(records, models):
    days, coverage = {}, Counter()
    for day, rows, prior in week_groups(records, *EVAL):
        builder = build_history(prior)
        counts = {name: Counter() for name in ARMS}
        for row in rows:
            coverage['registered'] += 1
            truth = _result_key(row)
            if truth is None:
                coverage['result_held'] += 1
                continue
            card = builder.transform(blind_target(mask_roles(row)))
            if card['feature_status'] != 'READY':
                coverage['input_held_both'] += 1
                continue
            coverage['common'] += 1
            coverage['with_published_order'] += int(card['lines_known'])
            for name, model in models.items():
                distribution = model.distribution(card)
                joint = {tuple(ticket['cars']): ticket['probability'] for ticket in distribution['trifectas']}
                check(abs(sum(joint.values()) - 1.) < 1e-8, 'EXTENSION_NORMALIZED')
                counts[name].update(_score(joint, truth))
                counts[name]['n'] += 1
        if counts[ARMS[0]]['n']:
            days[day.isoformat()] = counts
    check(coverage == dict(registered=2341, common=2323, result_held=18, with_published_order=2114),
          'EXTENSION_APRIL_DENOMINATOR')
    n = coverage['common']
    metrics = {}
    for name in ARMS:
        totals = sum((count[name] for count in days.values()), Counter())
        check(totals['n'] == n, 'EXTENSION_MATCHED_COUNTS')
        metrics[name] = dict(n=n, hits={k: totals[k] for k in RANK_METRICS},
                             proper={k: totals[k] / n for k in PROPER_METRICS})
    return metrics, dict(coverage), paired_difference(days, ARMS[1], ARMS[0], metrics=METRICS)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for path_arg in ('legacy', 'lineup_checkout', 'lineup_release', 'archive', 'private_output'):
        parser.add_argument(path_arg, type=Path)
    args = parser.parse_args()
    started = monotonic()
    baseline = load_frozen(Path.cwd())
    records, audit = load_archives((args.archive,))
    q4_scope = Counter()
    q4 = training_rows(records, FIT, legacy=False, coverage=q4_scope)
    fingerprint = train_fingerprint(q4)
    check(len(q4) == 6536 and fingerprint == BASE_FINGERPRINT ==
          baseline.fit_meta['training_fingerprint'], 'EXTENSION_FIXED_Q4_FINGERPRINT')
    print('Verified the frozen 6,536 Q4 inputs and labels.', flush=True)
    replay, lines, archive = input_readers(args.legacy, args.lineup_checkout)
    old_scope = Counter()
    historical = older_inputs(args.legacy, replay, lines, archive, args.lineup_release, old_scope)
    old = training_rows(historical, OLD_FIT, legacy=True, coverage=old_scope)
    check(old_scope['registered'] == 48475 and len(old) == 47998, 'EXTENSION_LEGACY_DENOMINATOR')
    print(f'Prepared {len(old)} additional labeled rows.', flush=True)
    prepared = monotonic()
    candidate = fit_ranker(old + q4, before='2026-01-01', ridge=.01, use_pairs=True, max_iter=160)
    frozen_at = monotonic()
    check(np.array_equal(candidate.weights[:, ROLE], np.zeros((4, len(ROLE)))), 'EXTENSION_ROLE_WEIGHT')
    artifact = candidate.to_dict()
    weight_path = args.private_output / 'older-extension-model.private.json'
    write_private_json(weight_path, artifact)
    del old, q4
    print(f'Frozen extended model {artifact["model_sha256"]}.', flush=True)
    metrics, coverage, differences = evaluate(records, dict(zip(ARMS, (baseline, candidate), strict=True)))
    prior = json.loads(Path(BASE_EVIDENCE).read_bytes())['metrics']['order_only']
    check(prior['hits'] == metrics[ARMS[0]]['hits'] and
          all(abs(prior['proper'][m] - metrics[ARMS[0]]['proper'][m]) < 1e-12 for m in PROPER_METRICS),
          'EXTENSION_BASELINE_SCORE_REPLAY')
    passed = (candidate.fit_meta['optimizer_converged'] and differences['tri1']['delta'] > 0 and
              differences['ex1']['delta'] >= 0 and differences['tri_log_loss']['delta'] <= 0 and
              differences['tri_brier']['delta'] <= 0)
    report = dict(schema='DT_R1_FIXED_106_OLDER_ARCHIVE_EXTENSION_V1', code_sha256=file_sha(Path(__file__)),
        legacy_file_sha256=LEGACY, lineup_loader_revision=LINEUP_REVISION, lineup_loader_sha256=LINEUP_CODE,
        lineup_release_sha256=LINEUP_SHA, q4_archive_sha256=PINNED_SOURCE_SHA256[args.archive.name],
        dataset_sha256=audit['dataset_sha256'], history_days=7, older_period=OLD_FIT, q4_period=FIT,
        evaluation=EVAL, cohort='RETROSPECTIVE_DEVELOPMENT_REUSED', preregistered_issue_comment=7244060730,
        legacy_official_id_authenticated=False, pre_cutoff_authenticated=False,
        training_q4=dict(q4_scope), training_older=dict(old_scope), q4_fingerprint=fingerprint,
        fixed_model_sha256=MODEL_SHA, longer_model_sha256=artifact['model_sha256'],
        longer_model_file_sha256=file_sha(weight_path), longer_fit=candidate.fit_meta,
        coverage=coverage, metrics=metrics, paired_difference=differences, gate_passed=passed,
        preparation_seconds=round(prepared-started, 3), fitting_seconds=round(frozen_at-prepared, 3),
        elapsed_seconds=round(monotonic()-started, 3), production_promoted=False)
    write_private_json(args.private_output / 'aggregate.json', report)
    print(json.dumps({name: values['hits'] for name, values in metrics.items()}), flush=True)
    print(f'Candidate gate passed: {passed}', flush=True)


if __name__ == '__main__':
    main()
