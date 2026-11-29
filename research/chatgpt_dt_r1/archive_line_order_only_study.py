"""Test the effect of training with the same absent line roles as official inputs."""
import argparse
from collections import Counter
from hashlib import sha256
from pathlib import Path
from time import monotonic

import numpy as np

from research.chatgpt_dt_r1.boosted_first_study import week_groups
from research.chatgpt_dt_r1.data import SOURCE_COMMIT, PINNED_SOURCE_SHA256, input_digest, load_archives
from research.chatgpt_dt_r1.features import FEATURE_NAMES, FeatureBuilder
from research.chatgpt_dt_r1.frozen_followup import blind_target, check
from research.chatgpt_dt_r1.history_mix_study import METRICS, PROPER_METRICS, RANK_METRICS, _score, paired_difference
from research.chatgpt_dt_r1.model import fit_ranker, pair_features
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json


FIT = ('2025-10-01', '2025-12-31')
EVAL = ('2026-04-01', '2026-04-30')
ARMS = ('published_roles', 'order_only')
ROLE = tuple(i for i, name in enumerate(FEATURE_NAMES) if name.startswith('line_role_'))
OTHER = tuple(i for i in range(len(FEATURE_NAMES)) if i not in ROLE)


def mask_roles(row):
    masked = dict(row, riders=[dict(rider, published_line_role=None) for rider in row['riders']])
    masked['input_sha256'] = input_digest(masked)
    return masked


def build_history(prior_days):
    builder = FeatureBuilder()
    for _, rows in prior_days:
        builder.update_day(rows)
    return builder


def run(archive, destination):
    started = monotonic()
    check(archive.name == 'keirin.db', 'ORDER_ONLY_ARCHIVE_NAME')
    records, audit = load_archives((archive,))
    records = [row for row in records if row['day'] <= EVAL[1]]
    check(len(ROLE) == 4 and len(OTHER) == 102, 'ORDER_ONLY_FEATURE_SCHEMA')
    train = {arm: [] for arm in ARMS}
    training_roles = training_registered = 0
    for _, rows, prior_days in week_groups(records, *FIT):
        builder = build_history(prior_days)
        training_registered += len(rows)
        for row in rows:
            labeled = _result_key(row)
            if labeled is None:
                continue
            control = builder.transform(row)
            masked = builder.transform(mask_roles(row))
            check(control['feature_status'] == masked['feature_status'], 'ORDER_ONLY_EQUAL_SUPPORT')
            if control['feature_status'] != 'READY':
                continue
            check(tuple(control['top3']) == labeled == tuple(masked['top3']), 'ORDER_ONLY_EQUAL_LABEL')
            check(np.array_equal(control['features'][:, OTHER], masked['features'][:, OTHER]), 'ORDER_ONLY_OTHER_FEATURES')
            changed = not np.array_equal(control['features'][:, ROLE], masked['features'][:, ROLE])
            if changed:
                check(np.array_equal(pair_features(control), pair_features(masked)), 'ORDER_ONLY_PAIR_FEATURES')
            training_roles += int(changed)
            train['published_roles'].append(control)
            train['order_only'].append(masked)
    check(len(train['published_roles']) == len(train['order_only']) > 0 and training_roles > 0,
          'ORDER_ONLY_TRAINING_COHORT')

    models, training = {}, {}
    for arm in ARMS:
        fitting = monotonic()
        model = fit_ranker(train.pop(arm), before='2026-01-01', ridge=.01, use_pairs=True, max_iter=160)
        artifact = model.to_dict()
        write_private_json(destination / f'{arm}-model.json', artifact)
        training[arm] = dict(model_sha256=artifact['model_sha256'], fit=model.fit_meta,
                             seconds=round(monotonic() - fitting, 6))
        models[arm] = model
    check(np.array_equal(models['order_only'].weights[:, ROLE], np.zeros((4, len(ROLE)))),
          'ORDER_ONLY_TRAINED_ROLE_WEIGHT')
    print('Both same-cohort models fitted before the April evaluation.', flush=True)

    days, coverage = {}, Counter()
    for day, rows, prior_days in week_groups(records, *EVAL):
        builder = build_history(prior_days)
        accumulators = {arm: Counter() for arm in ARMS}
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
            for arm, counts in accumulators.items():
                dist = models[arm].distribution(card)
                joint = {tuple(ticket['cars']): ticket['probability'] for ticket in dist['trifectas']}
                check(abs(sum(joint.values()) - 1.) < 1e-8, 'ORDER_ONLY_NORMALIZED')
                counts.update(_score(joint, truth))
                counts['n'] += 1
        if accumulators['order_only']['n']:
            days[day.isoformat()] = accumulators

    n = coverage['common']
    check(n > 0 and n + coverage['result_held'] + coverage['input_held_both'] == coverage['registered'],
          'ORDER_ONLY_EVALUATION_COHORT')
    metrics = {}
    for arm in ARMS:
        totals = sum((item[arm] for item in days.values()), Counter())
        check(totals['n'] == n, 'ORDER_ONLY_MATCHED_COUNTS')
        metrics[arm] = dict(n=n, hits={key: totals[key] for key in RANK_METRICS},
                            proper={key: totals[key] / n for key in PROPER_METRICS})
    diff = paired_difference(days, 'order_only', 'published_roles', metrics=METRICS)
    passed = (diff['tri1']['delta'] > 0 and diff['ex1']['delta'] >= 0 and
              diff['tri_log_loss']['delta'] <= 0 and diff['tri_brier']['delta'] <= 0)
    return dict(schema='DT_R1_ARCHIVE_LINE_ORDER_ONLY_V1', source_commit=SOURCE_COMMIT,
                archive_sha256=PINNED_SOURCE_SHA256[archive.name], dataset_sha256=audit['dataset_sha256'],
                code_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                preregistered_issue_comment=7244060730, train=FIT, evaluation=EVAL, history_days=7,
                training_registered=training_registered, training_with_role_change=training_roles,
                training=training, coverage=dict(coverage), metrics=metrics, paired_difference=diff,
                candidate_gate_passed=passed, pre_cutoff_authenticated=False, production_promoted=False,
                elapsed_seconds=round(monotonic() - started, 6))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('private_output', type=Path)
    args = parser.parse_args()
    summary = run(args.archive, args.private_output)
    write_private_json(args.private_output / 'aggregate.json', summary)
    print(summary['coverage'], summary['candidate_gate_passed'], flush=True)


if __name__ == '__main__':
    main()
