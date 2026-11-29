"""Compare one fixed model with and without the official projection's missing half-lap input."""

import argparse
from collections import Counter
from pathlib import Path
from time import monotonic

import numpy as np

from research.chatgpt_dt_r1.archive_line_order_only_study import FIT, build_history, mask_roles
from research.chatgpt_dt_r1.archive_order_history_extension import file_sha
from research.chatgpt_dt_r1.archive_order_prefix_rule_study import EVALUATION, rules
from research.chatgpt_dt_r1.boosted_first_study import week_groups
from research.chatgpt_dt_r1.data import load_archives
from research.chatgpt_dt_r1.features import FEATURE_INDEX, FEATURE_NAMES
from research.chatgpt_dt_r1.frozen_followup import blind_target, check
from research.chatgpt_dt_r1.history_mix_study import _score, paired_difference
from research.chatgpt_dt_r1.model import pair_features
from research.chatgpt_dt_r1.order_only_future_candidate import MODEL_SHA, load_frozen
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json


TIMING = tuple(idx for idx,name in enumerate(FEATURE_NAMES) if 'half_lap' in name)
OTHER = tuple(idx for idx in range(len(FEATURE_NAMES)) if idx not in TIMING)
ALL, NONE = 'archive_half_lap', 'half_lap_missing'
KEEP = ('tri1','tri2','tri4','ex1','ex2','tri_log_loss','ex_log_loss')
GROUPS = ('archive_half_lap_present_rider_rows','archive_same_venue_half_lap_present_rider_rows')


def mask_half_lap(rows):
    return [dict(row,result_rows=[dict(r,half_lap_seconds=None) for r in row['result_rows']]) for row in rows]


def support(card):
    x = card['features']
    return dict(zip(GROUPS,[int((x[:,FEATURE_INDEX[name]] == 0).sum()) for name in
        ('history_half_lap_missing','history_venue_half_lap_missing')]))


def training_support(records):
    counts = Counter()
    for _, rows, prior in week_groups(records,*FIT):
        builder = build_history(prior)
        for row in rows:
            counts['registered'] += 1
            if _result_key(row) is None:
                counts['result_held'] += 1
                continue
            card = builder.transform(mask_roles(row))
            if card['feature_status'] != 'READY':
                counts['input_held'] += 1
                continue
            counts.update(eligible=1,rider_rows=len(card['riders']),**support(card))
    check(counts['eligible'] == 6536,'HALF_LAP_GAP_REFERENCE_FIT_SUPPORT')
    return dict(counts)


def evaluate(records, model):
    counts, distinctions, days = Counter(), Counter(), {}
    changed_columns = np.zeros(len(FEATURE_NAMES),dtype=int)
    for day, rows, prior in week_groups(records,*EVALUATION):
        old = build_history(prior)
        unavailable = build_history([(prior_day,mask_half_lap(history_rows)) for prior_day,history_rows in prior])
        cells = {arm:Counter() for arm in (ALL,NONE)}
        evaluated = []
        for row in rows:
            counts['registered'] += 1
            blinded = blind_target(mask_roles(row))
            current,missing = old.transform(blinded),unavailable.transform(blinded)
            check(current['feature_status'] == missing['feature_status'],'HALF_LAP_GAP_INPUT_ADMISSION')
            if current['feature_status'] != 'READY':
                counts['input_held'] += 1
                continue
            check(not any(support(missing).values()),'HALF_LAP_GAP_MASKED_SUPPORT')
            live,hold = current['features'],missing['features']
            changes = np.any(live != hold,axis=0)
            check(not changes[list(OTHER)].any() and np.array_equal(pair_features(current),pair_features(missing)),
                  'HALF_LAP_GAP_NON_TIMING_INPUTS_CHANGED')
            changed_columns += changes
            before,after = model.distribution(current),model.distribution(missing)
            evaluated.append((row,current,before,after,bool(changes.any())))
        for row,current,before,after,did_change in evaluated:
            result = _result_key(row)
            if result is None:
                counts['result_held'] += 1
                continue
            counts.update(common=1,rider_rows=len(current['riders']),**support(current))
            distinctions['timing_changed_feature_races'] += did_change
            a,b = (rules(x) for x in (before,after))
            distinctions['joint_trifecta_top_changed'] += a[0] != b[0]
            distinctions['exacta_prefix_rule_selection_changed'] += a[1] != b[1]
            distinctions['marginal_exacta_top_changed'] += a[2] != b[2]
            for arm,distribution,choice in ((ALL,before,a),(NONE,after,b)):
                joint = {tuple(r['cars']):r['probability'] for r in distribution['trifectas']}
                values = _score(joint,result)
                cells[arm].update(n=1,prefix_rule_tri1=int(choice[1] == result),**{k:values[k] for k in KEEP})
        if cells[ALL]['n']:
            days[day.isoformat()] = cells
    check(counts['registered']==counts['common']+counts['input_held']+counts['result_held'],'HALF_LAP_GAP_DENOMINATOR')
    totals={a:sum((x[a] for x in days.values()),Counter()) for a in (ALL,NONE)}
    reference=totals[ALL]
    check(reference['n']==totals[NONE]['n']==2244 and reference['tri1']==216 and reference['prefix_rule_tri1']==224
          and reference['ex1']==511,'HALF_LAP_GAP_REFERENCE_SCORE')
    delta = paired_difference(days,NONE,ALL,metrics=('tri1','prefix_rule_tri1','ex1','tri_log_loss','ex_log_loss'))
    for arm in (ALL,NONE):
        for key in ('tri_log_loss','ex_log_loss'):
            totals[arm][key] /= totals[arm]['n']
    return dict(evaluation_coverage=dict(counts),differences=dict(distinctions),
        marked_feature_race_counts={FEATURE_NAMES[i]:int(changed_columns[i]) for i in TIMING},
        performance=totals, paired_difference_when_half_lap_missing=delta)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive',type=Path)
    parser.add_argument('output',type=Path)
    args=parser.parse_args()
    started=monotonic()
    check(len(TIMING)==6,'HALF_LAP_GAP_FEATURE_COUNT')
    model=load_frozen(Path.cwd())
    records,audit=load_archives((args.archive,))
    report=dict(schema='DT_R1_FIXED_106_ARCHIVE_OFFICIAL_HALF_LAP_GAP_V1',
        scope='RETROSPECTIVE_DEVELOPMENT_REUSED_ONE_INPUT_ONLY_NO_OFFICIAL_PERFORMANCE_CLAIM',
        archive_sha256=file_sha(args.archive),dataset_sha256=audit['dataset_sha256'],code_sha256=file_sha(Path(__file__)),
        fixed_model_sha256=MODEL_SHA,training_window=FIT,evaluation=EVALUATION,
        training_input_coverage=training_support(records),history_days=7,
        official_default_half_lap='MISSING',promotion_performed=False,
        **evaluate(records,model),elapsed_seconds=round(monotonic()-started,3))
    write_private_json(args.output,report)
    print(report['training_input_coverage'],report['evaluation_coverage'],report['performance'],report['differences'])


if __name__=='__main__':
    main()
