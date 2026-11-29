"""Compare matched seven-day finish form with and without conditioning on published roles."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
from math import fsum
from pathlib import Path
from subprocess import check_output
from time import monotonic
from zoneinfo import ZoneInfo

import numpy as np

from .archive_line_order_only_study import FIT, ROLE, build_history, mask_roles
from .archive_order_history_extension import BASE_FINGERPRINT, file_sha, train_fingerprint
from .boosted_first_study import week_groups
from .data import PINNED_SOURCE_SHA256, load_archives
from .features import FEATURE_NAMES, _bind_feature_input
from .frozen_followup import blind_target, check
from .history_mix_study import METRICS, PROPER_METRICS, RANK_METRICS, _score, paired_difference
from .model import _cars, _verify_feature_binding, fit_ranker, pair_features
from .order_only_future_candidate import MODEL_SHA, load_frozen
from .pipeline import _result_key, write_private_json
from .policy import digest


EVALUATION = ('2026-05-01', '2026-05-31')
ARMS = ('fixed_106', 'pooled_free_107', 'pooled_role_107')
ROLE_FREE_FEATURE = 'pooled_role_free_finish_quality'
ROLE_FEATURE = 'pooled_same_role_finish_quality'
PRIOR_STARTS = 8
JST = ZoneInfo('Asia/Tokyo')


def _published_roles(row):
    if not row['lines_known'] or not row['lines_applicable']:
        return {}
    groups = row['line_groups']
    check(all(groups) and sorted(car for group in groups for car in group) == sorted(_cars(row)),
          'ROLE_FORM_LINE_PARTITION')
    return {car: 'solo' if len(group) == 1 else ('leader', 'second', 'rear')[min(position, 2)]
            for group in groups for position, car in enumerate(group)}


def _usable_identities(row):
    keys = {rider['car']: rider['identity_key'] for rider in row['riders']
            if rider.get('identity_usable') is True and rider.get('identity_key')}
    frequencies = Counter(keys.values())
    return {car: identity for car, identity in keys.items() if frequencies[identity] == 1}


def eligible_starts(row):
    """Yield only unique identities in complete, normally finished prior races."""
    check(row['cohort'] == 'retrospective' and row['pre_cutoff_authenticated'] is False,
          'ROLE_FORM_ARCHIVE_SCOPE')
    if row.get('result_status') != 'COMPLETE' or not row.get('field_supported', True):
        return
    roles = _published_roles(row)
    if not roles:
        return
    results = row['result_rows']
    field = len(roles)
    if (len(results) != field or any(type(item.get('car')) is not int or type(item.get('rank')) is not int or
            any(item.get(flag) for flag in ('absence', 'cancelled', 'incident')) for item in results) or
            {item['car'] for item in results} != roles.keys() or
            {item['rank'] for item in results} != set(range(1, field + 1))):
        return
    identities = _usable_identities(row)
    for item in results:
        car = item['car']
        if car in identities:
            yield identities[car], roles[car], (field - item['rank']) / (field - 1)


def build_role_form(prior_days, target_day):
    """Construct both estimators from the identical eligible past starts."""
    population, subjects = defaultdict(list), defaultdict(list)
    earliest = target_day - timedelta(days=7)
    previous_day = None
    seen = set()
    for day, rows in prior_days:
        check(earliest <= day < target_day and (previous_day is None or previous_day < day),
              'ROLE_FORM_PAST_WINDOW')
        previous_day = day
        for row in rows:
            check(row['day'] == day.isoformat() and row['race_id'] not in seen, 'ROLE_FORM_PRIOR_PARTITION')
            seen.add(row['race_id'])
            for identity, role, quality in eligible_starts(row):
                population[role].append(quality)
                population[None].append(quality)
                subjects[role, identity].append(quality)
                subjects[None, identity].append(quality)
    priors = {role: fsum(values) / len(values) for role, values in population.items()}
    totals = {key: (fsum(values), len(values)) for key, values in subjects.items()}
    return priors, totals


def role_form_features(row, history):
    check(not {'result_status', 'result_rows', 'top3', 'finish'} & row.keys(), 'ROLE_FORM_TARGET_LABELS')
    roles, identities = _published_roles(row), _usable_identities(row)
    priors, starts = history
    free, specific = np.zeros(len(row['riders'])), np.zeros(len(row['riders']))
    supported = 0
    for index, rider in enumerate(row['riders']):
        car = rider['car']
        role, identity = roles.get(car), identities.get(car)
        if role is None or (role, identity) not in starts:
            continue
        total_role, n_role = starts[role, identity]
        total_free, n_free = starts[None, identity]
        specific[index] = (total_role - n_role * priors[role]) / (n_role + PRIOR_STARTS)
        free[index] = (total_free - n_free * priors[None]) / (n_free + PRIOR_STARTS)
        supported += 1
    return free, specific, supported


def augment(base, history):
    check(tuple(base['feature_names']) == FEATURE_NAMES, 'ROLE_FORM_SHARED_SCHEMA')
    _verify_feature_binding(base, required=True)
    free, role, supported = role_form_features(base, history)
    extended = tuple(_bind_feature_input(dict(base, feature_names=FEATURE_NAMES + (name,),
                                              features=np.column_stack((base['features'], column))))
                     for name, column in ((ROLE_FREE_FEATURE, free), (ROLE_FEATURE, role)))
    shared_pair = pair_features(base)
    check(all(np.array_equal(card['features'][:, :-1], base['features']) and
              np.array_equal(pair_features(card), shared_pair) for card in extended), 'ROLE_FORM_SHARED_INPUT')
    free_card, role_card = extended
    return free_card, role_card, supported


def _support(counts, card, n):
    counts.update(published_order_races=int(card['lines_known']), rider_rows=len(card['riders']),
                  same_role_supported_races=int(n > 0), same_role_supported_rider_rows=n)


def training(records):
    base_rows, extended = [], {name: [] for name in ARMS[1:]}
    counts = Counter()
    for day, rows, earlier in week_groups(records, *FIT):
        builder, history = build_history(earlier), build_role_form(earlier, day)
        for raw in rows:
            counts['registered'] += 1
            base = builder.transform(blind_target(mask_roles(raw)))
            if base['feature_status'] != 'READY':
                counts['input_held'] += 1
                continue
            first, second, support = augment(base, history)
            truth = _result_key(raw)
            if truth is None:
                counts['result_held'] += 1
                continue
            labels = dict(top3=list(truth), finish=raw['finish'])
            base_rows.append(dict(base, **labels))
            for name, card in zip(ARMS[1:], (first, second), strict=True):
                extended[name].append(dict(card, **labels))
            _support(counts, base, support)
    check(len(base_rows) == 6536 and train_fingerprint(base_rows) == BASE_FINGERPRINT,
          'ROLE_FORM_EXACT_Q4_BASE_FINGERPRINT')
    counts['labeled'] = len(base_rows)
    return extended, dict(counts)


def _joint(model, card):
    joint = {tuple(ticket['cars']): ticket['probability'] for ticket in model.distribution(card)['trifectas']}
    check(abs(fsum(joint.values()) - 1.0) < 1e-8, 'ROLE_FORM_NORMALIZED_JOINT')
    return joint


def evaluate(records, models):
    days, coverage = {}, Counter()
    original_hashes = {name: sha256() for name in ARMS}
    paired_hits = {name: Counter() for name in ARMS[:-1]}
    for day, rows, earlier in week_groups(records, *EVALUATION):
        builder, history = build_history(earlier), build_role_form(earlier, day)
        predictions = []
        for raw in rows:
            coverage['registered'] += 1
            base = builder.transform(blind_target(mask_roles(raw)))
            if base['feature_status'] != 'READY':
                coverage['input_held'] += 1
                continue
            first, second, support = augment(base, history)
            joints = {name: _joint(models[name], card)
                      for name, card in zip(ARMS, (base, first, second), strict=True)}
            predictions.append((raw, base, support, joints))
            for name, joint in joints.items():
                original_hashes[name].update(bytes.fromhex(digest([raw['race_id'], sorted(joint.items())])))
        # All forecasts for this archived date exist before any labels are read for scoring.
        day_counts = {name: Counter() for name in ARMS}
        for raw, base, support, joints in predictions:
            truth = _result_key(raw)
            if truth is None:
                coverage['result_held'] += 1
                continue
            _support(coverage, base, support)
            scores = {name: _score(joint, truth) for name, joint in joints.items()}
            for name, score in scores.items():
                day_counts[name].update(score)
                day_counts[name]['n'] += 1
            for name, paired in paired_hits.items():
                for metric in ('tri1', 'ex1'):
                    delta = scores[ARMS[-1]][metric] - scores[name][metric]
                    paired.update({metric + '_rescued': int(delta > 0), metric + '_lost': int(delta < 0)})
        if day_counts[ARMS[0]]['n']:
            days[day.isoformat()] = day_counts

    totals = {name: sum((item[name] for item in days.values()), Counter()) for name in ARMS}
    n = totals[ARMS[0]]['n']
    check((n, coverage['registered'], coverage['result_held'], coverage['input_held']) == (2292, 2312, 20, 0) and
          all(total['n'] == n for total in totals.values()), 'ROLE_FORM_EXACT_MAY_DENOMINATOR')
    coverage['common'] = n
    metrics = {name: dict(n=n, hits={key: total[key] for key in RANK_METRICS},
                          proper={key: total[key] / n for key in PROPER_METRICS})
               for name, total in totals.items()}
    check((metrics['fixed_106']['hits']['tri1'], metrics['fixed_106']['hits']['ex1']) == (268, 522),
          'ROLE_FORM_FROZEN_MAY_CONTROL_CHANGED')
    comparisons = {name: paired_difference(days, ARMS[-1], name, metrics=METRICS) for name in ARMS[:-1]}
    return dict(metrics=metrics, evaluation_support=dict(coverage), paired_differences=comparisons,
                paired_one_point_hits={name: dict(counts) for name, counts in paired_hits.items()},
                forecast_sha256={name: fingerprint.hexdigest() for name, fingerprint in original_hashes.items()})


def continuation_gate(comparisons):
    check(comparisons.keys() == set(ARMS[:-1]), 'ROLE_FORM_GATE_COMPARATORS')
    return {name: dict(tri1_strictly_better=diff['tri1']['delta'] > 0,
                       ex1_non_worse=diff['ex1']['delta'] >= 0,
                       tri_log_loss_non_worse=diff['tri_log_loss']['delta'] <= 0)
            for name, diff in comparisons.items()}


def run(archive, destination):
    started_at, started = datetime.now(JST).isoformat(), monotonic()
    check(archive.name == 'keirin.db', 'ROLE_FORM_PINNED_ARCHIVE_NAME')
    baseline = load_frozen(Path.cwd())
    records, audit = load_archives((archive,))
    rows, train_support = training([row for row in records if row['day'] <= FIT[1]])
    models = {ARMS[0]: baseline}
    candidates = {}
    for name, cohort in rows.items():
        trained = fit_ranker(cohort, before='2026-01-01', ridge=.01, use_pairs=True, max_iter=160)
        check(np.array_equal(trained.weights[:, ROLE], np.zeros((4, len(ROLE)))), 'ROLE_FORM_TEXT_ROLE_MASK')
        artifact = trained.to_dict()
        path = destination / f'{name}.private.json'
        write_private_json(path, artifact)
        candidates[name] = dict(model_sha256=artifact['model_sha256'], model_file_sha256=file_sha(path),
                                fit_meta=trained.fit_meta)
        models[name] = trained
    freeze = dict(schema='DT_R1_ARCHIVE_POOLED_ROLE_FORM_FREEZE_V1', before_scoring_at_jst=datetime.now(JST).isoformat(),
                  execution_head=check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),
                  code_sha256=file_sha(Path(__file__)), archive_sha256=PINNED_SOURCE_SHA256[archive.name],
                  dataset_sha256=audit['dataset_sha256'], training_window=FIT, evaluation_window=EVALUATION,
                  base_training_fingerprint=BASE_FINGERPRINT, baseline_model_sha256=MODEL_SHA,
                  candidates=candidates, preregistered_issue_comment=7244060730,
                  preregistered_at='2026-11-29T19:43:46Z')
    write_private_json(destination / 'freeze.json', freeze)
    print('Froze both 107-column research models before evaluating May.', flush=True)
    result = evaluate(records, models)
    gate = continuation_gate(result['paired_differences'])
    passed = all(all(conditions.values()) for conditions in gate.values())
    return dict(schema='DT_R1_ARCHIVE_POOLED_ROLE_FORM_V1', freeze=freeze,
                freeze_sha256=file_sha(destination / 'freeze.json'), training_support=train_support,
                prior_starts=PRIOR_STARTS, history_policy='PREVIOUS_7_JST_DATES_BY_ARCHIVED_EVENT_DAY',
                history_identity='SQLITE_UNRESOLVED_NAME_TERM_PREFECTURE_HASH',
                cohort='RETROSPECTIVE_DEVELOPMENT_REUSED', pre_cutoff_authenticated=False,
                archive_history_time_authenticated=False, production_promoted=False,
                started_at_jst=started_at, finished_at_jst=datetime.now(JST).isoformat(),
                elapsed_seconds=round(monotonic() - started, 3), preregistered_gate=gate, passed=passed,
                disposition='ELIGIBLE_TO_REVIEW_OFFICIAL_RESEARCH' if passed else 'RETAIN_FIXED_106_NO_CONTINUATION',
                **result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('private_output', type=Path)
    args = parser.parse_args()
    report = run(args.archive, args.private_output)
    write_private_json(args.private_output / 'aggregate.json', report)
    print(report['evaluation_support'], report['preregistered_gate'], flush=True)


if __name__ == '__main__':
    main()
