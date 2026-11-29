"""One retrospective comparison of the fixed DT-R1 models and their equal mixture."""
import argparse
from collections import Counter
from pathlib import Path
from time import monotonic

import numpy as np

from research.chatgpt_dt_r1 import order_only_future_candidate as candidate
from research.chatgpt_dt_r1.archive_line_order_only_study import EVAL, build_history, mask_roles
from research.chatgpt_dt_r1.boosted_first_study import _joint, week_groups
from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256, SOURCE_COMMIT, load_archives
from research.chatgpt_dt_r1.frozen_followup import (
    augment_abilities, augment_agari, augment_features, blind_target, check,
)
from research.chatgpt_dt_r1.historical_replay import digest_file
from research.chatgpt_dt_r1.history_mix_study import (
    METRICS, PROPER_METRICS, RANK_METRICS, _score, mix_joint, paired_difference,
)
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json
from scripts import keirin_dt_r1_future_shadow as frozen


ARMS = ('frozen_462', 'order_only_106', 'equal_mixture')
WEIGHT = 0.5


def run(repo, archive):
    started = monotonic()
    frozen_model, venues = frozen.load_frozen(repo)
    order_model = candidate.load_frozen(repo)
    records, audit = load_archives((archive,))
    coverage = Counter(registered=0, result_held=0, input_held_both=0, common=0,
                       with_published_order=0, without_published_order=0)
    subgroup = {key: {arm: Counter() for arm in ARMS} for key in ('with_order', 'without_order')}
    days = {}
    for day, records_for_day, prior in week_groups(records, *EVAL):
        builder = build_history(prior)
        eligible = []
        for record in records_for_day:
            coverage['registered'] += 1
            truth = _result_key(record)
            if truth is None:
                coverage['result_held'] += 1
                continue
            row = builder.transform(blind_target(mask_roles(record)))
            if row['feature_status'] != 'READY':
                coverage['input_held_both'] += 1
                continue
            eligible.append((row, truth))
        if not eligible:
            continue
        base, truths = zip(*eligible, strict=True)
        context = augment_features(base, venue_store=venues,
            as_of=frozen_model.fit_meta['context']['analysis_at'], allow_current_geometry_assumption=True)
        expanded = augment_abilities(augment_agari(context))
        counts = {arm: Counter() for arm in ARMS}
        for original, extended, truth in zip(base, expanded, truths, strict=True):
            check(tuple(original['feature_names']) == order_model.feature_names and
                  tuple(extended['feature_names']) == frozen_model.feature_names and
                  extended['input_sha256'] == original['input_sha256'] and
                  np.array_equal(extended['features'][:, :106], original['features']),
                  'FIXED_COMPARISON_SHARED_FEATURES')
            outcome_fields = {'top3', 'finish', 'result_rows', 'result_status'}
            check(not outcome_fields.intersection(original) and not outcome_fields.intersection(extended),
                  'FIXED_COMPARISON_BLINDED')
            frozen_joint = _joint(frozen_model, extended)
            order_joint = _joint(order_model, original)
            joints = dict(frozen_462=frozen_joint, order_only_106=order_joint,
                          equal_mixture=mix_joint(frozen_joint, order_joint, WEIGHT))
            coverage['common'] += 1
            has_order = bool(original['lines_known'])
            coverage['with_published_order' if has_order else 'without_published_order'] += 1
            subset = subgroup['with_order' if has_order else 'without_order']
            for arm, joint in joints.items():
                score = _score(joint, truth)
                counts[arm].update(n=1, **score)
                subset[arm].update(n=1, **{key: score[key] for key in ('tri1', 'ex1')})
        days[day.isoformat()] = counts

    n = coverage['common']
    check(coverage['registered'] == 2341 and n == 2323 and
          n + coverage['result_held'] + coverage['input_held_both'] == coverage['registered'],
          'FIXED_COMPARISON_PREREGISTERED_COHORT')
    metrics = {}
    for arm in ARMS:
        totals = sum((item[arm] for item in days.values()), Counter())
        check(totals['n'] == n, 'FIXED_COMPARISON_MATCHED_COUNTS')
        metrics[arm] = dict(n=n, hits={key: totals[key] for key in RANK_METRICS},
                            proper={key: totals[key] / n for key in PROPER_METRICS})

    order_vs_frozen = paired_difference(days, 'order_only_106', 'frozen_462', metrics=METRICS)
    mix_vs_frozen = paired_difference(days, 'equal_mixture', 'frozen_462', metrics=METRICS)
    mix_vs_order = paired_difference(days, 'equal_mixture', 'order_only_106', metrics=METRICS)
    guard = dict(
        trifecta_one_point_above_both=all(d['tri1']['delta'] > 0 for d in (mix_vs_frozen, mix_vs_order)),
        exacta_one_point_at_least_both=all(d['ex1']['delta'] >= 0 for d in (mix_vs_frozen, mix_vs_order)),
        proper_scores_at_least_frozen=all(mix_vs_frozen[key]['delta'] <= 0 for key in PROPER_METRICS),
    )
    return dict(schema='DT_R1_FIXED_ORDER_FROZEN_COMPARISON_V1', code_sha256=digest_file(Path(__file__)),
        source_commit=SOURCE_COMMIT, archive_sha256=PINNED_SOURCE_SHA256[archive.name],
        dataset_sha256=audit['dataset_sha256'], preregistered_issue_comment=7244060730,
        evaluation=EVAL, day_count=len(days), coverage=dict(coverage),
        history_days=7, roles='all_missing', identity='archived_composite',
        geometry='frozen_fit_assumption', frozen_in_sample=True, fit_or_weight_selection_performed=False,
        pre_cutoff_authenticated=False, production_promoted=False, holdout=False,
        models=dict(frozen_462=dict(sha256=frozen.MODEL_SHA, file_sha256=frozen.MODEL_FILE_SHA,
                                    venue_file_sha256=frozen.VENUE_SHA),
                    order_only_106=dict(sha256=candidate.MODEL_SHA, file_sha256=candidate.MODEL_FILE_SHA)),
        mixture_order_only_weight=WEIGHT, metrics=metrics, subgroup_one_point=subgroup,
        paired_differences=dict(order_vs_frozen=order_vs_frozen, mixture_vs_frozen=mix_vs_frozen,
                                mixture_vs_order=mix_vs_order),
        mixture_guard=guard, pursue_mixture_in_prospective_research=all(guard.values()),
        elapsed_seconds=round(monotonic() - started, 6))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('aggregate', type=Path)
    args = parser.parse_args()
    summary = run(Path.cwd(), args.archive)
    write_private_json(args.aggregate, summary)
    print(summary['coverage'], summary['mixture_guard'], flush=True)


if __name__ == '__main__':
    main()
