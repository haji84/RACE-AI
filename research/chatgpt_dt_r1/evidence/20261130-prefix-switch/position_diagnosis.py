"""Diagnose where frozen top-one choices fail in the reused April development set."""

import argparse
import json
from pathlib import Path

from research.chatgpt_dt_r1.archive_prefix_switch_study import PERIODS, archive_period
from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256, load_archives
from research.chatgpt_dt_r1.order_only_future_candidate import MODEL_SHA, load_frozen


def prefix_counts(pairs, total):
    first = first_two = full = 0
    for chosen, actual in pairs:
        first += chosen[:1] == actual[:1]
        first_two += chosen[:2] == actual[:2]
        full += chosen == actual
    return dict(first_correct=first, first_two_correct=first_two, all_correct=full,
                first_incorrect_position=dict(first=total-first,
                    second_after_correct_first=first-first_two, third_after_correct_first_two=first_two-full,
                    all_correct=full))


def diagnose(archive, repo):
    records, metadata = load_archives((archive,))
    days, coverage = archive_period(records, load_frozen(repo), 'selection')
    rows = [row for races in days.values() for row in races]
    if len(rows) != coverage['common']:
        raise ValueError('ARCHIVE_PREFIX_COHORT')
    joint = prefix_counts(((row.choice.first(), row.truth) for row in rows), len(rows))
    exacta = prefix_counts(((row.choice.alternate, row.truth) for row in rows), len(rows))
    exacta_first = sum(row.choice.exacta == row.truth[:2] for row in rows)
    if exacta_first != exacta['first_two_correct']:
        raise ValueError('ARCHIVE_PREFIX_EXACTA')
    return dict(schema='DT_R1_ARCHIVE_TOP_TRIFECTA_FIRST_ERROR_V1', scope='RETROSPECTIVE_DEVELOPMENT_REUSED',
                period=PERIODS['selection'], registered_races=coverage['registered'], scored_races=len(rows),
                result_holds=coverage.get('result_held', 0), input_holds=coverage.get('input_held', 0),
                frozen_model_sha256=MODEL_SHA, archive_sha256=PINNED_SOURCE_SHA256[archive.name],
                dataset_sha256=metadata['dataset_sha256'], pre_cutoff_authenticated=False,
                joint_top_one=joint, exacta_first_top_one=exacta, candidates_selected=0, training_runs=0)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--repo', type=Path, default=Path.cwd())
    args = parser.parse_args()
    print(json.dumps(diagnose(args.archive, args.repo), indent=2, sort_keys=True))
