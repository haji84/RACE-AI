"""Compare fixed recent training windows with the 106-feature order-only model."""

import argparse
from collections import Counter
import json
from pathlib import Path
from time import monotonic

import numpy as np

from research.chatgpt_dt_r1.archive_line_order_only_study import FIT, ROLE, build_history, mask_roles
from research.chatgpt_dt_r1.archive_order_history_extension import (
    BASE_FINGERPRINT, file_sha, train_fingerprint, training_rows,
)
from research.chatgpt_dt_r1.boosted_first_study import week_groups
from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256, load_archives
from research.chatgpt_dt_r1.frozen_followup import blind_target, check
from research.chatgpt_dt_r1.history_mix_study import METRICS, PROPER_METRICS, RANK_METRICS, _score, paired_difference
from research.chatgpt_dt_r1.model import fit_ranker
from research.chatgpt_dt_r1.order_only_future_candidate import MODEL_SHA, load_frozen
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json

NEWER = ('2026-01-01', '2026-04-30')
EVALUATION = ('2026-05-01', '2026-05-31')
BASELINE = 'fixed_106'
CANDIDATES = ('q4_plus_recent', 'recent_only')


def fit_candidates(records, output):
    quarter_scope, recent_scope = Counter(), Counter()
    quarter = training_rows(records, FIT, legacy=False, coverage=quarter_scope)
    check(len(quarter) == 6536 and train_fingerprint(quarter) == BASE_FINGERPRINT,
          'RECENCY_FIXED_Q4_FINGERPRINT')
    recent = training_rows(records, NEWER, legacy=False, coverage=recent_scope)
    print(f'Prepared {len(quarter)} fixed Q4 and {len(recent)} recent labeled rows.', flush=True)
    models, evidence = {}, {}
    for name, inputs in zip(CANDIDATES, (quarter + recent, recent), strict=True):
        started = monotonic()
        model = fit_ranker(inputs, before=EVALUATION[0], ridge=.01, use_pairs=True, max_iter=160)
        check(np.array_equal(model.weights[:, ROLE], np.zeros((4, len(ROLE)))), 'RECENCY_ROLE_WEIGHT')
        file = output / f'{name}.private.json'
        artifact = model.to_dict()
        write_private_json(file, artifact)
        models[name] = model
        evidence[name] = dict(model_sha256=artifact['model_sha256'], model_file_sha256=file_sha(file),
                              duration_seconds=round(monotonic()-started, 3), fit=model.fit_meta)
        print(f'Frozen {name} model {artifact["model_sha256"]}.', flush=True)
    return models, evidence, dict(quarter_scope), dict(recent_scope)


def evaluate(records, models):
    days, coverage = {}, Counter()
    for day, rows, earlier in week_groups(records, *EVALUATION):
        builder = build_history(earlier)
        counts = {name: Counter() for name in models}
        for row in rows:
            coverage['registered'] += 1
            truth = _result_key(row)
            if truth is None:
                coverage['result_held'] += 1
                continue
            card = builder.transform(blind_target(mask_roles(row)))
            if card['feature_status'] != 'READY':
                coverage['input_held'] += 1
                continue
            coverage['common'] += 1
            coverage['with_published_order'] += int(card['lines_known'])
            for name, model in models.items():
                distribution = model.distribution(card)
                joint = {tuple(ticket['cars']): ticket['probability'] for ticket in distribution['trifectas']}
                check(abs(sum(joint.values()) - 1.) < 1e-8, 'RECENCY_NORMALIZED')
                counts[name].update(_score(joint, truth))
                counts[name]['n'] += 1
        if counts[BASELINE]['n']:
            days[day.isoformat()] = counts
    n = coverage['common']
    check(n and n + coverage['result_held'] + coverage['input_held'] == coverage['registered'],
          'RECENCY_FIXED_MAY_DENOMINATOR')
    totals = {name: sum((date[name] for date in days.values()), Counter()) for name in models}
    check(all(values['n'] == n for values in totals.values()), 'RECENCY_MATCHED_COUNTS')
    metrics = {name: dict(n=n, hits={k: total[k] for k in RANK_METRICS},
                          proper={k: total[k] / n for k in PROPER_METRICS})
               for name, total in totals.items()}
    return metrics, dict(coverage), {name: paired_difference(days, name, BASELINE, metrics=METRICS)
                                     for name in CANDIDATES}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('private_output', type=Path)
    args = parser.parse_args()
    started = monotonic()
    frozen = load_frozen(Path.cwd())
    records, audit = load_archives((args.archive,))
    candidates, fit, q4_training, recent_training = fit_candidates(records, args.private_output)
    metrics, coverage, differences = evaluate(records, {BASELINE: frozen, **candidates})
    passed = {}
    for name in CANDIDATES:
        delta = differences[name]
        passed[name] = (candidates[name].fit_meta['optimizer_converged'] and delta['tri1']['delta'] > 0
                        and delta['ex1']['delta'] >= 0 and delta['tri_log_loss']['delta'] <= 0
                        and delta['tri_brier']['delta'] <= 0)
    def ranking(name):
        score = metrics[name]
        return (*(score['hits'][k] for k in ('tri1', 'ex1', 'tri2', 'tri4', 'ex2')),
                -score['proper']['tri_log_loss'])
    selected = max((name for name, eligible in passed.items() if eligible), key=ranking, default=None)
    result = dict(schema='DT_R1_FIXED_106_RECENT_ARCHIVE_V1', code_sha256=file_sha(Path(__file__)),
        fixed_model_sha256=MODEL_SHA, q4_fingerprint=BASE_FINGERPRINT,
        archive_sha256=PINNED_SOURCE_SHA256[args.archive.name], dataset_sha256=audit['dataset_sha256'],
        preregistered_issue_comment=7244060730, q4_period=FIT, recent_period=NEWER,
        history_days=7, evaluation=EVALUATION, training_q4=q4_training, training_recent=recent_training,
        coverage=coverage, metrics=metrics, paired_differences=differences,
        candidates=fit, passed=passed, selected_for_prospective_research=selected,
        cohort='RETROSPECTIVE_DEVELOPMENT_REUSED', pre_cutoff_authenticated=False,
        production_promoted=False, elapsed_seconds=round(monotonic()-started, 3))
    write_private_json(args.private_output / 'aggregate.json', result)
    print(json.dumps({name: values['hits'] for name, values in metrics.items()}), flush=True)
    print(f'Research gate: {passed}, selected: {selected}', flush=True)


if __name__ == '__main__':
    main()
