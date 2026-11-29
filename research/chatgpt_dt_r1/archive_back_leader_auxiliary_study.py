"""Test whether auxiliary final-back supervision improves a direct finish ranker."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
from math import fsum
from pathlib import Path
from subprocess import check_output
from time import monotonic

import numpy as np

from .archive_line_order_only_study import FIT
from .archive_order_recency_study import EVALUATION
from .back_phase_study import back_label
from .boosted_first_study import _joint
from .data import PINNED_SOURCE_SHA256, load_archives
from .features import FEATURE_INDEX, FeatureBuilder, _bind_feature_input
from .frozen_followup import blind_target
from .history_mix_study import METRICS, RANK_METRICS, _score, paired_difference
from .model import fit_ranker
from .official_tactics_input_audit import CARD_COLUMNS
from .pipeline import _result_key, write_private_json


WEIGHT = .25
ARMS = ('direct', 'back_auxiliary')
INPUT_TYPE = 'SAME_EIGHT_CARD_COLUMNS_FOR_BOTH_ARMS'


def _card(builder, original):
    row = builder.transform(blind_target(original))
    if row['feature_status'] != 'READY':
        return row
    x = row['features']
    gap = np.zeros(len(row['riders']))
    if row['lines_known'] and len(row['line_groups']) > 1:
        by_car = {rider['car']: index for index, rider in enumerate(row['riders'])}
        fronts = [by_car[group[0]] for group in row['line_groups']]
        if all(x[index, FEATURE_INDEX['points_missing']] == 0 for index in fronts):
            points = x[:, FEATURE_INDEX['points_relative']]
            for group, front in zip(row['line_groups'], fronts, strict=True):
                rival = max(points[index] for index in fronts if index != front)
                gap[[by_car[car] for car in group]] = rival - points[front]
    base = x[:, [FEATURE_INDEX[name] for name in CARD_COLUMNS[:-1]]]
    row.update(features=np.column_stack((base, gap)), feature_names=CARD_COLUMNS)
    return _bind_feature_input(row)


def _training(records, builder):
    rows, labels, holds = [], {}, Counter()
    registered = 0
    for original in records:
        if not FIT[0] <= original['day'] <= FIT[1]:
            continue
        registered += 1
        truth = _result_key(original)
        if truth is None:
            holds['NONSCORABLE_FINISH'] += 1
            continue
        row = _card(builder, original)
        if row['feature_status'] != 'READY':
            holds[row['feature_status']] += 1
            continue
        row.update(top3=list(truth), finish=original.get('finish'))
        rows.append(row)
        leader, reason = back_label(original)
        if leader is None:
            holds[reason] += 1
        else:
            labels[row['race_id']] = leader
    return rows, labels, dict(registered=registered, finish_training=len(rows), back_labeled=len(labels),
                              hold_counts=dict(holds))


def _first_choice(law):
    cars = sorted({ticket[0] for ticket in law})
    return min(cars, key=lambda car: (-fsum(p for ticket, p in law.items() if ticket[0] == car), car))


def _score_development(records, builder, models):
    days = defaultdict(lambda: {arm: Counter() for arm in ARMS})
    registered, holds, back = 0, Counter(), Counter()
    for original in records:
        day = original['day']
        if not EVALUATION[0] <= day <= EVALUATION[1]:
            continue
        registered += 1
        row = _card(builder, original)
        if row['feature_status'] != 'READY':
            holds[row['feature_status']] += 1
            continue
        # The already-fitted objectives receive only the same blinded card.
        laws = {name: _joint(model, row) for name, model in models.items()}
        truth = _result_key(original)
        if truth is None:
            holds['NONSCORABLE_FINISH'] += 1
            continue
        for name, law in laws.items():
            days[day][name].update(n=1, **_score(law, truth))
        leader, _ = back_label(original)
        if leader is not None:
            predicted = models['back_auxiliary'].back_leader_probabilities(row)
            choice = min(predicted, key=lambda car: (-predicted[car], car))
            back.update(labeled=1, auxiliary_top1_hits=int(choice == leader),
                        direct_winner_as_back_top1_hits=int(_first_choice(laws['direct']) == leader))

    totals = {name: sum((scores[name] for scores in days.values()), Counter()) for name in ARMS}
    common = totals['direct']['n']
    if common != totals['back_auxiliary']['n'] or common + sum(holds.values()) != registered:
        raise ValueError('BACK_AUXILIARY_DEVELOPMENT_PARTITION')
    arms = {name: dict(hits={key: totals[name][key] for key in RANK_METRICS},
                      scores={key: totals[name][key] / common for key in METRICS if key not in RANK_METRICS})
            for name in ARMS}
    return dict(registered=registered, common=common, hold_counts=dict(holds), days=len(days), arms=arms,
                paired_difference=paired_difference(days, 'back_auxiliary', 'direct'), back_diagnostic=dict(back))


def run(archive, output):
    start = monotonic()
    records, audit = load_archives([archive])
    builder = FeatureBuilder()
    rows, labels, coverage = _training(records, builder)
    if not labels:
        raise ValueError('BACK_AUXILIARY_NO_TRAINING_LABELS')
    fixed = dict(before='2026-01-01', ridge=.01, use_pairs=False, max_iter=160)
    print(f"Validated archive, training races {len(rows)}, roster-matched archived B marks {len(labels)}.", flush=True)
    fit_at = monotonic()
    models = {'direct': fit_ranker(rows, **fixed),
              'back_auxiliary': fit_ranker(rows, back_leader_labels=labels, back_leader_weight=WEIGHT, **fixed)}
    fit_seconds = monotonic() - fit_at
    for name, fitted in models.items():
        write_private_json(output / f'{name}-model.json', fitted.to_dict())
    scored = _score_development(records, builder, models)
    arms = scored['arms']
    control, candidate = arms['direct'], arms['back_auxiliary']
    passes = (candidate['hits']['tri1'] > control['hits']['tri1'] and
              candidate['hits']['ex1'] >= control['hits']['ex1'] and
              candidate['scores']['tri_log_loss'] <= control['scores']['tri_log_loss'])
    report = dict(schema='DT_R1_ARCHIVED_BACK_LEADER_AUXILIARY_TRIAL_V1', scope='REUSED_DEVELOPMENT_ONLY',
        archive_sha256=PINNED_SOURCE_SHA256['keirin.db'], dataset_sha256=audit['dataset_sha256'],
        training_window=list(FIT), development_window=list(EVALUATION), input_policy=INPUT_TYPE,
        feature_names=list(CARD_COLUMNS), back_auxiliary_weight=WEIGHT, fitting_parameters=fixed,
        code_commit=check_output(['git','rev-parse','HEAD'], text=True).strip(),
        study_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
        model_source_sha256=sha256(Path(__file__).with_name('model.py').read_bytes()).hexdigest(),
        model_shas={name: model.to_dict()['model_sha256'] for name, model in models.items()},
        training=coverage, development=scored, fit_seconds=round(fit_seconds, 3),
        elapsed_seconds=round(monotonic() - start, 3), continuation_condition_passed=passes,
        independent_future_races=0, production_promoted=False)
    write_private_json(output / 'aggregate.json', report)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    execute = run(args.archive, args.output)
    print(f"Development races {execute['development']['common']}; continuation condition "
          f"{'passed' if execute['continuation_condition_passed'] else 'not met'}.")
