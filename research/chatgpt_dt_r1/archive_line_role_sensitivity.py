"""Reproduce the fixed archived-line candidate's sensitivity to missing role inputs."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic

import numpy as np

from research.chatgpt_dt_r1.boosted_first_study import week_groups
from research.chatgpt_dt_r1.data import load_archives
from research.chatgpt_dt_r1.features import FEATURE_NAMES, FeatureBuilder
from research.chatgpt_dt_r1.frozen_followup import OLD_DATASET, blind_target, check
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json


MODEL_FILE_SHA = 'bed03bc1101b0cc4c7085ef4d9fcc6cb96fa7a7728dc8938decd42698e9f6a9a'
DRAFT_COMMIT = '163775147defa63883836dc1f5c743f1d3f9cc5e'
DAY = '2026-06-01'
ROLE_COLUMNS = tuple(i for i, name in enumerate(FEATURE_NAMES) if name.startswith('line_role_'))
OTHER_COLUMNS = tuple(i for i in range(len(FEATURE_NAMES)) if i not in ROLE_COLUMNS)


def evaluate(model_path, archive_paths):
    started = monotonic()
    model_bytes = model_path.read_bytes()
    check(sha256(model_bytes).hexdigest() == MODEL_FILE_SHA, 'ARCHIVE_LINE_CANDIDATE_FILE_PIN')
    published = json.loads(model_bytes)
    candidate = RankModel.from_dict(published)
    check(candidate.feature_names == FEATURE_NAMES and len(ROLE_COLUMNS) == 4 and len(OTHER_COLUMNS) == 102,
          'ARCHIVE_LINE_CANDIDATE_FEATURES')
    records, audit = load_archives(archive_paths)
    check(audit['dataset_sha256'] == OLD_DATASET, 'ARCHIVE_DATASET_PIN')
    day, rows, prior_days = next(week_groups(records, DAY, DAY))
    builder = FeatureBuilder()
    for _, prior in prior_days:
        builder.update_day(prior)
    targets = [blind_target(row) for row in rows if _result_key(row) is not None]
    check(day.isoformat() == DAY and len(targets) == 92, 'ARCHIVE_LINE_ROLE_COHORT')

    markets = ('trifectas', 'exactas')
    max_change = dict.fromkeys(markets, 0.)
    counts = Counter(races=len(targets), races_with_projected_role=0, records_with_projected_role=0)
    for target in targets:
        original = builder.transform(target)
        masked = builder.transform(dict(target, riders=[dict(rider, published_line_role=None)
                                                         for rider in target['riders']]))
        source, absent = original['features'], masked['features']
        check(np.array_equal(source[:, OTHER_COLUMNS], absent[:, OTHER_COLUMNS]), 'OTHER_FEATURES_CHANGED')
        changed = np.any(source[:, ROLE_COLUMNS] != absent[:, ROLE_COLUMNS], axis=1)
        counts.update(races_with_projected_role=int(changed.any()), records_with_projected_role=int(changed.sum()))
        before = candidate.distribution(original)
        after = candidate.distribution(masked)
        for key in markets:
            left = {tuple(item['cars']): item['probability'] for item in before[key]}
            right = {tuple(item['cars']): item['probability'] for item in after[key]}
            check(left.keys() == right.keys(), 'MARKET_SUPPORT_CHANGED')
            counts[f'{key}_values_changed'] += left != right
            counts[f'{key}_first_pick_changed'] += next(iter(left)) != next(iter(right))
            max_change[key] = max(max_change[key], max(abs(left[ticket] - right[ticket]) for ticket in left))

    return dict(schema='DT_R1_ARCHIVE_LINE_ROLE_SENSITIVITY_V1', draft_commit=DRAFT_COMMIT,
                model_sha256=published['model_sha256'], model_file_sha256=MODEL_FILE_SHA,
                dataset_sha256=OLD_DATASET, retrospective_day=DAY, prior_history_scope='seven_preceding_JST_days',
                treatment='set archived published_line_role to null; all other 102 features fixed',
                original_result_used_only_for_common_cohort=True, official_prerace_authentication=False,
                model_fit_or_candidate_selection=False, counts=dict(counts), max_absolute_probability_change=max_change,
                elapsed_seconds=round(monotonic() - started, 3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('candidate', type=Path)
    parser.add_argument('private_output', type=Path)
    parser.add_argument('archives', type=Path, nargs=2)
    args = parser.parse_args()
    output = args.private_output.resolve()
    check(output.parent.is_dir() and not output.exists() and not output.parent.stat().st_mode & 0o077 and
          not any((parent / '.git').exists() for parent in output.parents), 'PRIVATE_WORKSPACE_REQUIRED')
    write_private_json(output, evaluate(args.candidate, args.archives))


if __name__ == '__main__':
    main()
