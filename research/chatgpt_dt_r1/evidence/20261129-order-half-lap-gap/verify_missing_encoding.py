"""Recheck the matched June results by setting the six missing encodings directly."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys
from time import monotonic

import numpy as np

from research.chatgpt_dt_r1.archive_line_order_only_study import build_history, mask_roles
from research.chatgpt_dt_r1.archive_order_prefix_rule_study import EVALUATION, rules
from research.chatgpt_dt_r1.boosted_first_study import week_groups
from research.chatgpt_dt_r1.data import load_archives
from research.chatgpt_dt_r1.features import FEATURE_NAMES, _bind_feature_input
from research.chatgpt_dt_r1.frozen_followup import blind_target
from research.chatgpt_dt_r1.order_only_future_candidate import MODEL_SHA, load_frozen
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json


def main():
    source, reference, output = map(Path,sys.argv[1:])
    initial = monotonic()
    expected = json.loads(reference.read_bytes())
    assert expected['fixed_model_sha256'] == MODEL_SHA
    model = load_frozen(Path.cwd())
    data,audit = load_archives((source,))
    assert audit['dataset_sha256'] == expected['dataset_sha256']
    fields = {
        i:1. if name.endswith('_missing') else 0. for i,name in enumerate(FEATURE_NAMES) if 'half_lap' in name
    }
    assert len(fields)==6
    counts = {arm:Counter() for arm in ('archive_half_lap','half_lap_missing')}
    split = Counter()
    for _, rows, history in week_groups(data,*EVALUATION):
        builder = build_history(history)
        day = []
        for row in rows:
            card = builder.transform(blind_target(mask_roles(row)))
            if card['feature_status'] != 'READY':
                continue
            raw = card['features'].copy()
            for i, missing in fields.items():
                raw[:,i] = missing
            sealed = _bind_feature_input(dict(card,features=raw))
            a,b = (rules(model.distribution(item)) for item in (card,sealed))
            day.append((row,a,b,bool(np.any(card['features'] != raw))))
        for row,a,b,changed in day:
            outcome = _result_key(row)
            if outcome is None:
                continue
            split.update(timing_changed_feature_races=changed,joint_trifecta_top_changed=a[0]!=b[0],
                         exacta_prefix_rule_selection_changed=a[1]!=b[1],marginal_exacta_top_changed=a[2]!=b[2])
            for arm,choices in zip(counts,(a,b)):
                counts[arm].update(n=1,tri1=choices[0]==outcome,
                                  prefix_rule_tri1=choices[1]==outcome,ex1=choices[2]==outcome[:2])
    assert split == expected['differences']
    for arm in counts:
        assert all(val == expected['performance'][arm][key] for key,val in counts[arm].items())
    summary=dict(schema='DT_R1_HALF_LAP_GAP_MISSING_ENCODING_RECHECK_V1',status='PASS',
                 report_sha256=sha256(reference.read_bytes()).hexdigest(), script_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                 frozen_model_sha256=MODEL_SHA,evaluation=EVALUATION,verified_scores=counts,decision_changes=split,
                 official_forecasts_or_results_in_input=False,elapsed_seconds=round(monotonic()-initial,3))
    write_private_json(output,summary)
    print('pass',counts,split,summary['elapsed_seconds'])


if __name__=='__main__':
    main()
