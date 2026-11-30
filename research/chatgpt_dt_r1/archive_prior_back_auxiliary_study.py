"""Measure the effect of prior final-back history on the existing auxiliary ranker."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from math import log
from pathlib import Path
from time import monotonic

import numpy as np

from .archive_back_leader_auxiliary_study import _card, EVALUATION, FIT, WEIGHT
from .back_phase_study import back_label
from .boosted_first_study import _joint, week_groups
from .data import PINNED_SOURCE_SHA256, load_archives
from .features import FeatureBuilder, _bind_feature_input, _history_key
from .history_mix_study import METRICS, PROPER_METRICS, _score, paired_difference
from .model import RankModel, digest, fit_ranker
from .pipeline import _result_key, write_private_json


BASE_SHA = '342baa5a36e19694194729a50b7f556d4f109c790cae42267b2886ad1e2656ea'
ARMS = ('eight_card_columns', 'with_prior_back')
EXTRA = ('prior_back_observed_count_fraction', 'prior_back_shrunk_relative_rate')
FIT_OPTIONS = dict(before='2026-01-01', ridge=.01, use_pairs=False, max_iter=160)
B_METRICS = ('back1', 'back_log_loss')


def prior_counts(earlier):
    observations = defaultdict(list)
    for _, races in earlier:
        for race in races:
            leader, _ = back_label(race)
            if leader is None:
                continue
            results = {item['car']: item for item in race['result_rows']}
            for rider in race['riders']:
                key, car = _history_key(rider), rider['car']
                if key is not None and (car == leader or results[car]['rank'] is not None):
                    observations[key].append(car == leader)
    return {key: (len(values[-30:]), sum(values[-30:])) for key, values in observations.items()}


def add_prior(card, counts):
    features = []
    for rider in card['riders']:
        starts, leads = counts.get(_history_key(rider), (0, 0))
        features.append((starts / 30., (leads - starts / len(card['riders'])) / (starts + 3.)))
    extended = dict(card, features=np.column_stack((card['features'], features)),
                    feature_names=tuple(card['feature_names']) + EXTRA,
                    feature_version=card['feature_version'] + '+prior-back-7d')
    return _bind_feature_input(extended)


def cards(records, period):
    builder = FeatureBuilder()
    for day, rows, earlier in week_groups(records, *period):
        counts = prior_counts(earlier)
        for original in rows:
            base = _card(builder, original)
            extended = add_prior(base, counts) if base['feature_status'] == 'READY' else None
            yield day.isoformat(), original, base, extended


def _coverage(extended):
    count = int(np.count_nonzero(extended['features'][:, -2]))
    return dict(races_with_prior=int(count > 0), riders_with_prior=count,
                riders=len(extended['riders']))


def training(records, baseline):
    rows, labels, coverage, bindings = [], {}, Counter(), []
    for _, original, base, extended in cards(records, FIT):
        coverage.update(registered=1)
        truth, (leader, _) = _result_key(original), back_label(original)
        if extended is None or truth is None or leader is None:
            coverage.update(held=1)
            continue
        row = dict(extended, top3=list(truth), finish=original.get('finish'))
        rows.append(row)
        labels[row['race_id']] = leader
        bindings.append(dict(race_id=row['race_id'], input=base['input_sha256'], features=base['feature_input_sha256'],
                             finish=row['finish'], top3=row['top3']))
        coverage.update(_coverage(extended))
    if (baseline.fit_meta['training_fingerprint'] != digest(bindings) or
            baseline.fit_meta['back_leader_auxiliary']['training_label_fingerprint'] != digest(list(labels.items()))):
        raise ValueError('BASELINE_TRAINING_OR_BACK_LABEL_COHORT_CHANGED')
    return rows, labels, dict(coverage, matched=len(rows))


def score(records, models):
    days = defaultdict(lambda: {name: Counter() for name in ARMS})
    back_days = defaultdict(lambda: {name: Counter() for name in ARMS})
    coverage = Counter()
    for day, original, base, extended in cards(records, EVALUATION):
        coverage.update(registered=1)
        if extended is None:
            coverage.update(input_hold=1)
            continue
        inputs = dict(zip(ARMS, (base, extended), strict=True))
        joints = {name: _joint(model, inputs[name]) for name, model in models.items()}
        back = {name: model.back_leader_probabilities(inputs[name]) for name, model in models.items()}
        truth, (leader, _) = _result_key(original), back_label(original)
        if truth is None:
            coverage.update(result_hold=1)
            continue
        coverage.update(_coverage(extended))
        for name in ARMS:
            days[day][name].update(n=1, **_score(joints[name], truth))
            if leader is not None:
                distribution = back[name]
                hit = min(distribution, key=lambda car: (-distribution[car], car)) == leader
                back_days[day][name].update(n=1, back1=int(hit), back_log_loss=-log(distribution[leader]))
        coverage.update(back_labeled=int(leader is not None))
    arms = {}
    for name in ARMS:
        counts = sum((arms[name] for arms in days.values()), Counter())
        back_counts = sum((arms[name] for arms in back_days.values()), Counter())
        arms[name] = dict(n=counts['n'], back_n=back_counts['n'],
                          **{key: counts[key] / counts['n'] if key in PROPER_METRICS else counts[key] for key in METRICS},
                          back1=back_counts['back1'], back_log_loss=back_counts['back_log_loss'] / back_counts['n'])
    if (arms[ARMS[0]]['n'] + coverage['input_hold'] + coverage['result_hold'] != coverage['registered'] or
            arms[ARMS[0]]['back_n'] != coverage['back_labeled']):
        raise ValueError('PRIOR_BACK_EVAL_COHORT_CHANGED')
    return dict(coverage=coverage, arms=arms, paired=paired_difference(days, ARMS[1], ARMS[0]),
                back_paired=paired_difference(back_days, ARMS[1], ARMS[0], metrics=B_METRICS))


def run(archive, base_path, output):
    start = monotonic()
    records, audit = load_archives([archive])
    baseline_data = json.loads(base_path.read_text())
    baseline = RankModel.from_dict(baseline_data)
    if baseline_data['model_sha256'] != BASE_SHA or baseline.fit_meta['back_leader_auxiliary']['weight'] != WEIGHT:
        raise ValueError('PRIOR_BACK_AUXILIARY_BASELINE_PIN_CHANGED')
    preregistration = dict(archive_sha256=PINNED_SOURCE_SHA256['keirin.db'], dataset_sha256=audit['dataset_sha256'],
                           training=FIT, evaluation=EVALUATION, baseline_sha256=BASE_SHA,
                           new_columns=EXTRA, past_days=7, back_auxiliary_weight=WEIGHT, fit=FIT_OPTIONS,
                           study_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                           scope='REUSED_DEVELOPMENT_WITH_ARCHIVE_COMPOSITE_IDS_AND_UNATTESTED_AVAILABILITY')
    write_private_json(output / 'contract.json', preregistration)
    rows, labels, coverage = training(records, baseline)
    candidate = fit_ranker(rows, back_leader_labels=labels, back_leader_weight=WEIGHT, **FIT_OPTIONS)
    artifact = candidate.to_dict()
    path = write_private_json(output / 'candidate.json', artifact)
    print('FITTED', coverage['matched'], candidate.fit_meta['optimizer_converged'], flush=True)
    candidate = RankModel.from_dict(json.loads(path.read_text()))
    development = score(records, dict(zip(ARMS, (baseline, candidate), strict=True)))
    reference, actual = [development['arms'][name] for name in ARMS]
    if tuple(reference[key] for key in ('n', 'tri1', 'ex1', 'back1')) != (2292, 208, 470, 1300):
        raise ValueError('PINNED_MAY_BASELINE_COUNTS_CHANGED')
    checks = dict(tri1=actual['tri1'] > reference['tri1'], ex1=actual['ex1'] >= reference['ex1'],
                  tri_log_loss=actual['tri_log_loss'] <= reference['tri_log_loss'],
                  back_log_loss=actual['back_log_loss'] <= reference['back_log_loss'])
    report = dict(contract=preregistration, train=coverage, development=development, gate=checks,
                  continuation_condition_passed=all(checks.values()), model_sha256=artifact['model_sha256'],
                  candidate_file_sha256=sha256(path.read_bytes()).hexdigest(),
                  optimizer_converged=candidate.fit_meta['optimizer_converged'],
                  optimizer_iterations=candidate.fit_meta['iterations'], elapsed_seconds=round(monotonic() - start, 2))
    write_private_json(output / 'aggregate.json', report)
    print('SCORED', reference['n'], report['continuation_condition_passed'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('archive', 'baseline', 'output'):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    run(args.archive, args.baseline, args.output)
