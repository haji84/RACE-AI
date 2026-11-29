"""Audit reliability of the two fixed single-ticket selections in the June development cohort."""

import argparse
from collections import Counter, defaultdict
from pathlib import Path
from time import monotonic

import numpy as np

from research.chatgpt_dt_r1.archive_line_order_only_study import build_history, mask_roles
from research.chatgpt_dt_r1.archive_order_history_extension import file_sha
from research.chatgpt_dt_r1.archive_order_prefix_rule_study import DIRECT, EVALUATION, TWO_FIRST, rules
from research.chatgpt_dt_r1.boosted_first_study import week_groups
from research.chatgpt_dt_r1.data import load_archives
from research.chatgpt_dt_r1.frozen_followup import blind_target, check
from research.chatgpt_dt_r1.order_only_future_candidate import MODEL_SHA, load_frozen
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json


def metrics(values):
    if not values:
        return {'n': 0}
    probability = np.asarray([value[0] for value in values])
    hit = np.asarray([value[1] for value in values])
    return {
        'n': len(values),
        'hits': int(hit.sum()),
        'mean_probability': float(probability.mean()),
        'hit_rate': float(hit.mean()),
        'observed_minus_expected': float((hit - probability).mean()),
        'single_ticket_brier': float(np.square(hit - probability).mean()),
        'raw_probability_counts_at_least': {str(x): int((probability >= x).sum()) for x in (.6, .8, .9)},
    }


def evaluate(records, model):
    coverage = Counter()
    groups = {group: defaultdict(list) for group in ('all_common', 'same_selection', 'changed_selection')}
    days = []
    for day, rows, past in week_groups(records, *EVALUATION):
        builder = build_history(past)
        day_sample = []
        for row in rows:
            coverage['registered'] += 1
            card = builder.transform(blind_target(mask_roles(row)))
            result = _result_key(row)
            if result is None or card['feature_status'] != 'READY':
                coverage['result_held' if result is None else 'input_held'] += 1
                continue
            coverage['common'] += 1
            distribution = model.distribution(card)
            joint, selected, _ = rules(distribution)
            probabilities = {tuple(ticket['cars']): ticket['probability'] for ticket in distribution['trifectas']}
            base, rival = (probabilities[joint], joint == result), (probabilities[selected], selected == result)
            check(rival[0] <= base[0], 'PREFIX_RELIABILITY_PROBABILITY_ORDER')
            group = 'same_selection' if joint == selected else 'changed_selection'
            for name, value in ((DIRECT, base), (TWO_FIRST, rival)):
                groups['all_common'][name].append(value)
                groups[group][name].append(value)
            day_sample.append((int(rival[1]) - int(base[1]), rival[0] - base[0]))
        if day_sample:
            days.append([len(day_sample), *np.asarray(day_sample).sum(axis=0)])
    by_arm = {group: {arm: metrics(values) for arm, values in arms.items()} for group, arms in groups.items()}
    all_cells = by_arm['all_common']
    check(coverage == {'registered': 2274, 'result_held': 30, 'common': 2244}
          and all_cells[DIRECT]['hits'] == 216 and all_cells[TWO_FIRST]['hits'] == 224
          and by_arm['changed_selection'][DIRECT]['n'] == by_arm['changed_selection'][TWO_FIRST]['n'] == 180,
          'PREFIX_RELIABILITY_FIXED_COHORT')
    stats = np.asarray(days)
    rng = np.random.default_rng(20261129)
    resamples = stats[rng.integers(0, len(stats), size=(5000, len(stats)))].sum(axis=1)
    deltas = (resamples[:, 1:] / resamples[:, :1])
    low, high = np.quantile(deltas[:, 0] - deltas[:, 1], [.025, .975])
    return {
        'coverage': dict(coverage),
        'existing_choices': by_arm,
        'available_days': len(days),
        'paired_observed_gain_minus_expected_gain': float(
          all_cells[TWO_FIRST]['observed_minus_expected'] - all_cells[DIRECT]['observed_minus_expected']),
        'paired_jst_day_bootstrap_exploratory_ci95': [float(low), float(high)],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    start = monotonic()
    model = load_frozen(Path.cwd())
    records, audit = load_archives((args.archive,))
    report = dict(
        schema='DT_R1_PREFIX_TRIAL_RAW_TICKET_RELIABILITY_V1',
        scope='RETROSPECTIVE_DEVELOPMENT_REUSED_NO_CALIBRATION_OR_FIT',
        source_archive_sha256=file_sha(args.archive),
        dataset_sha256=audit['dataset_sha256'],
        code_sha256=file_sha(Path(__file__)),
        model_sha256=MODEL_SHA,
        evaluation=EVALUATION,
        **evaluate(records, model),
        production_promoted=False,
        raw_thresholds_are_calibrated_grades=False,
    )
    report['elapsed_seconds'] = round(monotonic() - start, 3)
    write_private_json(args.output, report)
    print(report['existing_choices']['all_common'], report['paired_jst_day_bootstrap_exploratory_ci95'])


if __name__ == '__main__':
    main()
