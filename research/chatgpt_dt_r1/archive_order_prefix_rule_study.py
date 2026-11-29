"""Compare one fixed top-two-first choice rule on the same DT-R1 probabilities."""

import argparse
from collections import Counter, defaultdict
from math import fsum, isclose
from pathlib import Path
from time import monotonic

from research.chatgpt_dt_r1.archive_line_order_only_study import build_history, mask_roles
from research.chatgpt_dt_r1.archive_order_history_extension import file_sha
from research.chatgpt_dt_r1.boosted_first_study import week_groups
from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256, load_archives
from research.chatgpt_dt_r1.frozen_followup import blind_target, check
from research.chatgpt_dt_r1.history_mix_study import paired_difference
from research.chatgpt_dt_r1.order_only_future_candidate import MODEL_SHA, load_frozen
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json

EVALUATION = ('2026-06-01', '2026-06-30')
DIRECT = 'joint_top_triple'
TWO_FIRST = 'best_exacta_then_conditional_third'


def rules(distribution):
    triples = {tuple(ticket['cars']): ticket['probability'] for ticket in distribution['trifectas']}
    pairs = {tuple(ticket['cars']): ticket['probability'] for ticket in distribution['exactas']}
    by_prefix = defaultdict(list)
    for cars, value in triples.items():
        by_prefix[cars[:2]].append(value)
    check(by_prefix.keys() == pairs.keys() and
          all(isclose(fsum(v), pairs[k], rel_tol=0, abs_tol=1e-12) for k, v in by_prefix.items()) and
          isclose(fsum(triples.values()), 1.0, rel_tol=0, abs_tol=1e-10), 'PREFIX_RULE_SAME_DISTRIBUTION')
    exacta = min(pairs, key=lambda order: (-pairs[order], order))
    key = lambda order: (-triples[order], order)
    joint = min(triples, key=key)
    chosen = min((order for order in triples if order[:2] == exacta), key=key)
    return joint, chosen, exacta


def evaluate(records, model):
    coverage, differences, outcomes, days = Counter(), Counter(), Counter(), {}
    for day, rows, past in week_groups(records, *EVALUATION):
        builder = build_history(past)
        counts = {name: Counter() for name in (DIRECT, TWO_FIRST)}
        for row in rows:
            coverage['registered'] += 1
            card = builder.transform(blind_target(mask_roles(row)))
            result = _result_key(row)
            if result is None or card['feature_status'] != 'READY':
                coverage['result_held' if result is None else 'input_held'] += 1
                continue
            coverage['common'] += 1
            coverage['with_published_order'] += int(card['lines_known'])
            a, b, ex = rules(model.distribution(card))
            exacta_hit = int(ex == result[:2])
            fixed_hit, changed_hit = int(a == result), int(b == result)
            for name, hit in ((DIRECT, fixed_hit), (TWO_FIRST, changed_hit)):
                counts[name].update(n=1, tri1=hit, ex1=exacta_hit)
            differences['selected_different_triple'] += int(a != b)
            outcomes['gained_hit'] += int(changed_hit > fixed_hit)
            outcomes['lost_hit'] += int(changed_hit < fixed_hit)
        if counts[DIRECT]['n']:
            days[day.isoformat()] = counts
    n = coverage['common']
    check(n and coverage['registered'] == n + coverage['result_held'] + coverage['input_held'],
          'PREFIX_RULE_MATCHED_DENOMINATOR')
    total = {name: sum((counts[name] for counts in days.values()), Counter()) for name in (DIRECT,TWO_FIRST)}
    check(total[DIRECT]['n'] == total[TWO_FIRST]['n'] == n and total[DIRECT]['ex1'] == total[TWO_FIRST]['ex1'],
          'PREFIX_RULE_FIXED_POINT_BUDGET')
    check(total[TWO_FIRST]['tri1']-total[DIRECT]['tri1'] == outcomes['gained_hit']-outcomes['lost_hit'],
          'PREFIX_RULE_PAIRED_COUNTS')
    return dict(coverage=dict(coverage), scores=total, differences=dict(differences), paired_hit_changes=dict(outcomes),
        paired_difference=paired_difference(days, TWO_FIRST, DIRECT, metrics=('tri1',)),
        gate_passed=total[TWO_FIRST]['tri1']>total[DIRECT]['tri1'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('private_output', type=Path)
    args = parser.parse_args()
    started = monotonic()
    model = load_frozen(Path.cwd())
    records, audit = load_archives((args.archive,))
    summary = evaluate(records, model)
    out = dict(schema='DT_R1_FIXED_106_TRIFECTA_PREFIX_RULE_V1',
        code_sha256=file_sha(Path(__file__)), fixed_model_sha256=MODEL_SHA,
        archive_sha256=PINNED_SOURCE_SHA256[args.archive.name], dataset_sha256=audit['dataset_sha256'],
        evaluation=EVALUATION, history_days=7, cohort='RETROSPECTIVE_DEVELOPMENT_REUSED',
        probabilities_identical=True, exacta_selection_identical=True, pre_cutoff_authenticated=False,
        production_promoted=False, preregistered_issue_comment=7244060730,
        elapsed_seconds=round(monotonic()-started, 3), **summary)
    write_private_json(args.private_output / 'aggregate.json', out)
    print(out['coverage'], out['scores'], out['gate_passed'], flush=True)


if __name__ == '__main__':
    main()
