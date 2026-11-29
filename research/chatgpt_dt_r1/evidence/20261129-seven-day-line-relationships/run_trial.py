"""Preregistered seven-day role/relationship DT-R1 research comparison."""

from collections import Counter
from datetime import datetime, timedelta
from importlib import import_module
from pathlib import Path
from subprocess import check_output
import sys
from time import monotonic
from zoneinfo import ZoneInfo

import numpy as np

from research import chatgpt_dt_r1 as dt
from research.chatgpt_dt_r1.archive_line_order_only_study import FIT, ROLE, build_history, mask_roles
from research.chatgpt_dt_r1.archive_order_history_extension import BASE_FINGERPRINT, file_sha, train_fingerprint
from research.chatgpt_dt_r1.boosted_first_study import week_groups
from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256, load_archives
from research.chatgpt_dt_r1.features import FEATURE_NAMES
from research.chatgpt_dt_r1.frozen_followup import blind_target, check
from research.chatgpt_dt_r1.history_mix_study import METRICS, PROPER_METRICS, RANK_METRICS, _score, paired_difference
from research.chatgpt_dt_r1.model import fit_ranker, pair_features
from research.chatgpt_dt_r1.order_only_future_candidate import MODEL_SHA, load_frozen
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json

DRAFT = 'c3b2e80d0a72ad58a6c2371846d8a671ed796e5b'
DRAFT_MODULES = {
    'rider_line_history': 'affa694debdf9800e36c85443fe4188c8c55785416c5e11e7254a22d3156f1d2',
    'netkeirin_archive_lineup': '7da8e6fce79894342a75acb86658f058f38c5c3acf3961e5b31d1259d6476747',
}
EVALUATION = ('2026-05-01', '2026-05-31')
ARMS = ('fixed_106', 'seven_day_113')
JST = ZoneInfo('Asia/Tokyo')
WORK = Path(__file__).resolve().parent


def draft_relationships():
    for name, sha in DRAFT_MODULES.items():
        check(file_sha(WORK / (name + '.py')) == sha, 'TRIAL_DRAFT_CODE_SHA')
    dt.__path__.insert(0, str(WORK))
    try:
        module = import_module(dt.__name__ + '.rider_line_history')
        for name in DRAFT_MODULES:
            check(Path(sys.modules[dt.__name__ + '.' + name].__file__).parent == WORK,
                  'TRIAL_DRAFT_CODE_PATH')
    finally:
        dt.__path__.remove(str(WORK))
    return module


def with_archive_keys(row, scope):
    check(row['cohort'] == 'retrospective' and not row['pre_cutoff_authenticated'],
          'TRIAL_PINNED_ARCHIVE_KEYS_ONLY')
    # SQLite loader already binds normalized name, class term, and prefecture
    # to unresolved hashes. The standings module never receives raw identity.
    riders = [dict(r, line_relationship_identity=r['identity_key'] if r['identity_usable'] else None)
              for r in row['riders']]
    return dict(row, line_relationship_scope=scope, riders=riders)


def features_for_day(prior_days, day, draft):
    builder = build_history(prior_days)
    relationships = draft.LineRelationshipHistory()
    for previous, rows in prior_days:
        check(day - timedelta(days=7) <= previous < day, 'TRIAL_STRICT_PAST_WEEK')
        relationships.update_day(with_archive_keys(row, draft.LINE_RELATIONSHIP_SCOPE) for row in rows)
    return builder, relationships


def augment(base, histories, draft, coverage):
    card = histories.augment(with_archive_keys(base, draft.LINE_RELATIONSHIP_SCOPE))
    values = card['features'][:, len(FEATURE_NAMES):]
    check(tuple(card['feature_names']) == FEATURE_NAMES + draft.LINE_RELATIONSHIP_NAMES
          and np.array_equal(card['features'][:, :len(FEATURE_NAMES)], base['features'])
          and np.array_equal(pair_features(card), pair_features(base)), 'TRIAL_IDENTICAL_SHARED_INPUT')
    check(np.array_equal(values, np.where(np.isfinite(values), values, 0)), 'TRIAL_FINITE_RELATIONSHIPS')
    coverage['rider_rows'] += len(values)
    coverage['with_published_order'] += int(base['lines_known'])
    samples = card['history_evidence']['line_relationship']['per_car_samples']
    coverage['rider_rows_with_applicable_line'] += len(samples)
    for name in ('role', 'teammate', 'adjacent'):
        known = sum(r[name] > 0 for r in samples.values())
        coverage[name + '_rider_rows_with_support'] += known
        coverage[name + '_races_with_support'] += int(known > 0)
        coverage[name + '_rider_row_sample_exposures'] += sum(r[name] for r in samples.values())
    for col, name in enumerate(draft.LINE_RELATIONSHIP_NAMES):
        coverage[name + '_nonzero_rider_rows'] += int(np.count_nonzero(values[:, col]))
        coverage[name + '_varying_races'] += int(np.ptp(values[:, col]) > 0)
    return card


def training(records, draft):
    coverage = Counter()
    base_rows, extended = [], []
    for day, rows, prior_days in week_groups(records, *FIT):
        builder, relationships = features_for_day(prior_days, day, draft)
        for row in rows:
            coverage['registered'] += 1
            truth = _result_key(row)
            if truth is None:
                coverage['result_held'] += 1
                continue
            base = builder.transform(blind_target(mask_roles(row)))
            if base['feature_status'] != 'READY':
                coverage['input_held'] += 1
                continue
            card = augment(base, relationships, draft, coverage)
            label = dict(top3=list(truth), finish=row['finish'])
            base_rows.append(dict(base, **label))
            extended.append(dict(card, **label))
    check(len(base_rows) == 6536 and train_fingerprint(base_rows) == BASE_FINGERPRINT,
          'TRIAL_EXACT_Q4_BASE_FINGERPRINT')
    coverage['labeled'] = len(extended)
    return extended, dict(coverage)


def evaluate(records, models, draft):
    days, coverage = {}, Counter()
    for day, rows, past in week_groups(records, *EVALUATION):
        builder, relationships = features_for_day(past, day, draft)
        counts = {name: Counter() for name in models}
        for row in rows:
            coverage['registered'] += 1
            base = builder.transform(blind_target(mask_roles(row)))
            if base['feature_status'] != 'READY':
                coverage['input_held'] += 1
                continue
            # Construct both probabilities from target-blind features before reading its label.
            samples = Counter()
            cards = (base, augment(base, relationships, draft, samples))
            distributions = [model.distribution(card) for model, card in zip(models.values(), cards, strict=True)]
            truth = _result_key(row)
            if truth is None:
                coverage['result_held'] += 1
                continue
            # Count relationships only on the common scoring cohort.
            coverage.update(samples)
            coverage['common'] += 1
            for name, distribution in zip(models, distributions, strict=True):
                joint = {tuple(t['cars']): t['probability'] for t in distribution['trifectas']}
                check(abs(sum(joint.values()) - 1) < 1e-8, 'TRIAL_NORMALIZED')
                counts[name].update(_score(joint, truth))
                counts[name]['n'] += 1
        if counts[ARMS[0]]['n']:
            days[day.isoformat()] = counts
    n = coverage['common']
    check((n, coverage['registered'], coverage['result_held'], coverage['input_held']) ==
          (2292, 2312, 20, 0), 'TRIAL_EXACT_MAY_DENOMINATOR')
    totals = {name: sum((values[name] for values in days.values()), Counter()) for name in models}
    check(all(values['n'] == n for values in totals.values()), 'TRIAL_MATCHED_N')
    metrics = {name: dict(n=n, hits={k: total[k] for k in RANK_METRICS},
                          proper={k: total[k] / n for k in PROPER_METRICS})
               for name, total in totals.items()}
    return metrics, dict(coverage), paired_difference(days, ARMS[1], ARMS[0], metrics=METRICS)


def main(archive):
    started_at = datetime.now(JST).isoformat()
    started = monotonic()
    head = check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    draft = draft_relationships()
    baseline = load_frozen(Path.cwd())
    records, audit = load_archives((archive,))
    rows, train_support = training(records, draft)
    print('Confirmed exact frozen base fingerprint and 6,536 labeled Q4 races.', flush=True)
    fit_start = monotonic()
    candidate = fit_ranker(rows, before='2026-01-01', ridge=.01, use_pairs=True, max_iter=160)
    duration_fit = monotonic() - fit_start
    check(np.array_equal(candidate.weights[:, ROLE], np.zeros((4, len(ROLE)))), 'TRIAL_TEXT_ROLE_ZERO_WEIGHTS')
    artifact = candidate.to_dict()
    private_file = WORK / 'seven_day_113.private.json'
    write_private_json(private_file, artifact)
    print('Froze candidate ' + artifact['model_sha256'] + ' before May scoring.', flush=True)
    metrics, may_support, comparisons = evaluate(records, dict(zip(ARMS, (baseline, candidate))), draft)
    gate = dict(tri1_strictly_better=comparisons['tri1']['delta'] > 0,
                ex1_non_worse=comparisons['ex1']['delta'] >= 0,
                tri_log_loss_non_worse=comparisons['tri_log_loss']['delta'] <= 0)
    # The study remains developmental even when all preregistered gates pass.
    passed = all(gate.values())
    result = dict(schema='DT_R1_ARCHIVE_SEVEN_DAY_ROLE_RELATIONSHIPS_V1',
        preregistered_issue_comment=7244060730, execution_head=head, draft_head=DRAFT,
        draft_code_sha256=DRAFT_MODULES, code_sha256=file_sha(Path(__file__)),
        archive_sha256=PINNED_SOURCE_SHA256[archive.name], dataset_sha256=audit['dataset_sha256'],
        started_at_jst=started_at, finished_at_jst=datetime.now(JST).isoformat(),
        elapsed_seconds=round(monotonic()-started, 3), duration_fit_seconds=round(duration_fit, 3),
        baseline_model_sha256=MODEL_SHA, candidate_model_sha256=artifact['model_sha256'],
        candidate_file_sha256=file_sha(private_file), fit_meta=candidate.fit_meta,
        history_policy='PREVIOUS_7_JST_DATES_BY_ARCHIVED_EVENT_DAY',
        history_identity='SQLITE_UNRESOLVED_NAME_TERM_PREFECTURE_HASH',
        training_window=FIT, base_training_fingerprint=BASE_FINGERPRINT,
        training_support=train_support, evaluation_window=EVALUATION, evaluation_support=may_support,
        cohort='RETROSPECTIVE_DEVELOPMENT_REUSED', pre_cutoff_authenticated=False,
        archive_history_time_authenticated=False, production_promoted=False,
        published_text_roles='MASKED', published_line_order='RETAINED',
        history_half_lap='BASE_106_ARCHIVED_AVAILABILITY_UNCHANGED', metrics=metrics,
        paired_differences=comparisons, preregistered_gate=gate, passed=passed,
        miss_reasons=[name for name, value in gate.items() if not value],
        disposition='ELIGIBLE_TO_REVIEW_OFFICIAL_RESEARCH' if passed else 'RETAIN_FIXED_106_NO_CONTINUATION')
    write_private_json(WORK / 'aggregate.json', result)
    print(f'Completed n={may_support["common"]}; preregistered gate {gate}.', flush=True)


if __name__ == '__main__':
    main(Path(sys.argv[1]))
