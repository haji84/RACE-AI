"""Replay one frozen third-place candidate and audit changes to the top trifecta."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import subprocess
from time import monotonic

import numpy as np

from research.chatgpt_dt_r1 import boosted_first_study as base
from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256, SOURCE_COMMIT, load_archives
from research.chatgpt_dt_r1.features import retired_timing_feature
from research.chatgpt_dt_r1.frozen_followup import OLD_DATASET, ROOT, check
from research.chatgpt_dt_r1.historical_replay import digest_file
from research.chatgpt_dt_r1.model import PAIR_NAMES
from research.chatgpt_dt_r1.pipeline import write_private_json
from research.chatgpt_dt_r1.policy import digest
from research.chatgpt_dt_r1.third_residual_study import EXACTA_METRICS, EXACTA_TOLERANCE, _correct_joint, _third_groups
from scripts.keirin_dt_r1_future_shadow import MODEL_FILE_SHA, MODEL_SHA, load_frozen


CANDIDATE_DIGEST = 'a3bc3644d4c42dd913f7b2e8fec6594ec9e1cfd6b37e0de74e3545eaa4f8448d'
PRIOR_AGGREGATE_SHA = '73c4476eccab728d56a77ffdceb5758b3ae83622403e9ffdbe4ed71b223c9327'
PERIOD_COUNTS = dict(june=(2244, 223, 220), july=(2393, 252, 256))
CHANGES = ('first_two_changed', 'third_only_changed', 'unchanged')
OUTCOMES = ('gain', 'loss', 'both_hit', 'both_miss')


def _classify(old, new, truth):
    if old == new:
        change = 'unchanged'
    elif old[:2] == new[:2]:
        change = 'third_only_changed'
    else:
        change = 'first_two_changed'
    outcome = {(False, True): 'gain', (True, False): 'loss',
               (True, True): 'both_hit', (False, False): 'both_miss'}[old == truth, new == truth]
    return change, outcome


def _audit_period(records, period, frozen, venues, at, booster, keep):
    from research.chatgpt_dt_r1.winner_residual_study import TREE, _frames

    groups_by_change = defaultdict(Counter)
    by_field = defaultdict(Counter)
    max_mass_error, max_score_error = 0., 0.
    for _, rows, truths in _frames(records, period, frozen, venues, at):
        groups = [_third_groups(frozen, row, keep) for row in rows]
        sizes = [sum(len(group.thirds) for group in race) for race in groups]
        scores = booster.predict(np.concatenate([group.features for race in groups for group in race]),
                                 raw_score=True, num_threads=TREE['num_threads'])
        check(scores.shape == (sum(sizes),) and np.isfinite(scores).all(), 'AUDIT_FINITE_THIRD_BATCH')
        for row, truth, race, correction in zip(rows, truths, groups,
                                                np.split(scores, np.cumsum(sizes)[:-1]), strict=True):
            joint = base._joint(frozen, row)
            adjusted, mass_error = _correct_joint(joint, race, correction)
            baseline = dict(zip(base.METRICS, base._score(joint, truth), strict=True))
            candidate = dict(zip(base.METRICS, base._score(adjusted, truth), strict=True))
            score_error = max(abs(candidate[key] - baseline[key]) for key in EXACTA_METRICS)
            check(score_error <= EXACTA_TOLERANCE, 'AUDIT_FROZEN_EXACTA_SCORE_CHANGED')
            max_mass_error = max(max_mass_error, mass_error)
            max_score_error = max(max_score_error, score_error)
            old = min(joint, key=lambda order: (-joint[order], order))
            new = min(adjusted, key=lambda order: (-adjusted[order], order))
            change, outcome = _classify(old, new, truth)
            field_size = len(row['riders'])
            field = f'field_{field_size}' if field_size in (7, 9) else 'other_field_size'
            groups_by_change[change][outcome] += 1
            by_field[change, field][outcome] += 1

    def totals(counts):
        return {'n': sum(counts.values()), **{key: counts[key] for key in OUTCOMES}}

    combined = sum(groups_by_change.values(), Counter())
    n, old_hits, new_hits = PERIOD_COUNTS[period]
    check((sum(combined.values()), combined['both_hit'] + combined['loss'],
           combined['both_hit'] + combined['gain']) == (n, old_hits, new_hits), 'AUDIT_ORIGINAL_COUNTS')
    return dict(combined=totals(combined), changed_n=n - sum(groups_by_change['unchanged'].values()),
        frozen_top1_hits=old_hits, candidate_top1_hits=new_hits,
        max_exacta_probability_error=max_mass_error, max_exacta_score_error=max_score_error,
        by_change={change: {**totals(groups_by_change[change]),
            'fields': {field: totals(by_field[change, field])
                       for field in ('field_7', 'field_9', 'other_field_size')}} for change in CHANGES})


def run(previous, archives):
    import lightgbm
    from research.chatgpt_dt_r1.winner_residual_study import PERIODS, ROUNDS

    started = monotonic()
    receipt = previous / 'aggregate.json'
    check(digest_file(receipt) == PRIOR_AGGREGATE_SHA, 'AUDIT_ORIGINAL_AGGREGATE_PIN')
    prior = json.loads(receipt.read_text(encoding='utf-8'))
    saved = json.loads((previous / 'candidate.private.json').read_text(encoding='utf-8'))
    check(digest(saved['weights']) == saved['sha256'] == prior['learned_weights_sha256'] == CANDIDATE_DIGEST,
          'AUDIT_ORIGINAL_WEIGHT_PIN')
    check(lightgbm.__version__ == base.LGB_VERSION and prior['model_sha256'] == MODEL_SHA and
          prior['model_file_sha256'] == MODEL_FILE_SHA, 'AUDIT_RUNTIME_AND_FROZEN_MODEL_PIN')
    records, source_audit = load_archives(archives)
    check({path.name for path in archives} == PINNED_SOURCE_SHA256.keys() and
          source_audit['dataset_sha256'] == OLD_DATASET, 'AUDIT_PINNED_ARCHIVE_MISMATCH')
    records = [record for record in records if record['day'] <= PERIODS['july'][1]]
    frozen, venues = load_frozen(ROOT.parents[1])
    check(frozen is not None, 'AUDIT_FROZEN_MODEL_UNAVAILABLE')
    keep = [index for index, name in enumerate(frozen.feature_names) if not retired_timing_feature(name)]
    names = [frozen.feature_names[index] for index in keep]
    names.extend(f'selected_{p}_pair_{name}' for p in ('first', 'second') for name in PAIR_NAMES)
    booster = lightgbm.Booster(model_str=saved['weights'])
    check(booster.num_trees() == ROUNDS == 40 and booster.feature_name() == names, 'AUDIT_TRAINED_RECIPE_PIN')
    reports = {period: _audit_period(records, period, frozen, venues, prior['started_at'], booster, keep)
               for period in PERIOD_COUNTS}
    return dict(schema='DT_R1_THIRD_RESIDUAL_POSTMORTEM_V1', scope='JUNE_JULY_DEVELOPMENTAL',
        code_sha256=digest_file(Path(__file__)),
        base_commit=subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),
        archive=dict(commit=SOURCE_COMMIT, files=PINNED_SOURCE_SHA256, dataset_sha256=OLD_DATASET),
        frozen_model_digest=MODEL_SHA, frozen_model_file_sha256=MODEL_FILE_SHA,
        prior_aggregate_sha256=PRIOR_AGGREGATE_SHA, loaded_weights_digest=CANDIDATE_DIGEST,
        fitted_or_tuned=False, exacta_absolute_tolerance=EXACTA_TOLERANCE, periods=reports,
        elapsed_seconds=round(monotonic() - started, 3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('previous', type=Path)
    parser.add_argument('private_output', type=Path)
    parser.add_argument('archives', type=Path, nargs=2)
    args = parser.parse_args()
    output = args.private_output.resolve()
    check(output.parent.is_dir() and not output.exists() and not output.parent.stat().st_mode & 0o077 and
          not any((path / '.git').exists() for path in output.parents), 'AUDIT_PRIVATE_WORKSPACE_REQUIRED')
    write_private_json(output, run(args.previous, args.archives))


if __name__ == '__main__':
    main()
