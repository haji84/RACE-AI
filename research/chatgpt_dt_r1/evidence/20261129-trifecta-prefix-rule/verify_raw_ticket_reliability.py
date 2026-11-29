import collections
from datetime import date, timedelta
from hashlib import sha256
from itertools import permutations
import json
import math
from pathlib import Path
import sys
import subprocess
import time

import numpy as np
from research.chatgpt_dt_r1.data import INPUT_FIELDS, input_digest, load_archives
from research.chatgpt_dt_r1.features import FEATURE_NAMES, FeatureBuilder
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.order_only_future_candidate import MODEL_FILE, MODEL_FILE_SHA, MODEL_SHA

START = date(2026, 6, 1)
STOP = date(2026, 7, 1)


def value_sha(path):
    return sha256(path.read_bytes()).hexdigest()

def actual_order(raw):
    top = raw['top3']
    if (raw['result_status'].lower() in ('cancelled', 'pending', 'missing')
        or not isinstance(top, list) or len(top) != 3 or len(set(top)) != 3
        or any(type(car) is not int or not 1 <= car <= 9 for car in top)
        or not set(top) <= {rider['car'] for rider in raw['riders']}):
        return None
    return tuple(top)

def without_target_results(raw):
    assert input_digest(raw) == raw['input_sha256']
    inputs = {field: raw[field] for field in INPUT_FIELDS}
    inputs['riders'] = [{**rider, 'published_line_role': None} for rider in raw['riders']]
    inputs['cohort'] = 'retrospective'
    inputs['input_sha256'] = input_digest(inputs)
    return inputs

def distribution_map(entries):
    result = {tuple(item['cars']): item['probability'] for item in entries}
    assert len(result) == len(entries)
    assert all(0.0 <= mass <= 1.0 for mass in result.values())
    assert math.isclose(math.fsum(result.values()), 1.0, rel_tol=0.0, abs_tol=1e-12)
    return result

def greatest_by_probability(distribution):
    return min(distribution, key=lambda row: (-distribution[row], row))

BASE = 'joint_top_triple'
TRIAL = 'best_exacta_then_conditional_third'
THRESHOLDS = (0.6, 0.8, 0.9)

def selected_mass(model, card):
    output = model.distribution(card)
    joint = distribution_map(output['trifectas'])
    pair_from_model = distribution_map(output['exactas'])
    cars = tuple(rider['car'] for rider in card['riders'])
    assert joint.keys() == set(permutations(cars, 3))
    groups = collections.defaultdict(list)
    for order, p in joint.items():
        groups[order[:2]].append((order,p))
    marginal = {head:math.fsum(p for _,p in tickets) for head,tickets in groups.items()}
    assert marginal.keys() == pair_from_model.keys() == set(permutations(cars, 2))
    assert all(abs(marginal[key] - value) <= 1e-12 for key, value in pair_from_model.items())
    head = greatest_by_probability(marginal)
    assert head == greatest_by_probability(pair_from_model)
    conventional = greatest_by_probability(joint)
    conditional = {order: weight/marginal[head] for order,weight in groups[head]}
    proposed = greatest_by_probability(conditional)
    assert joint[proposed] <= joint[conventional]
    return conventional, proposed, joint[conventional], joint[proposed]

def summarize(sample):
    n = len(sample)
    success = sum(hit for hit,_ in sample)
    return {'n':n, 'hits':success, 'mean_probability':math.fsum(p for _,p in sample)/n,
        'hit_rate':success/n, 'observed_minus_expected':math.fsum(hit-p for hit,p in sample)/n,
        'single_ticket_brier':math.fsum((hit-p)**2 for hit,p in sample)/n,
        'raw_probability_counts_at_least':{str(t):sum(p>=t for _,p in sample) for t in THRESHOLDS}}

def difference(arm_values):
    delta = {key:arm_values[TRIAL][key]-arm_values[BASE][key]
             for key in ('hits', 'hit_rate','mean_probability','observed_minus_expected','single_ticket_brier')}
    return delta

def largest_error(values, reference):
    max_error = 0.0
    assert values.keys() == reference.keys()
    for key,value in values.items():
        if isinstance(value,dict):
            max_error = max(max_error, largest_error(value, reference[key]))
        elif isinstance(value, int):
            assert value == reference[key]
        else:
            assert math.isclose(value, reference[key], abs_tol=1e-12, rel_tol=0)
            max_error = max(max_error, abs(value-reference[key]))
    return max_error

def main():
    started = time.monotonic()
    repo, archive, reference_path, output_path = map(Path, sys.argv[1:])
    baseline = json.loads(reference_path.read_bytes())
    assert baseline['evaluation'] == [START.isoformat(), (STOP-timedelta(days=1)).isoformat()]
    assert baseline['raw_thresholds_are_calibrated_grades'] is False
    assert baseline['production_promoted'] is False
    source_revision = subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True).strip()
    assert source_revision == 'e3e603043a4b2293334f7435ae90799cedc5f3b5'
    model_path = repo / MODEL_FILE
    assert value_sha(model_path) == MODEL_FILE_SHA
    source = json.loads(model_path.read_bytes())
    assert source['model_sha256'] == MODEL_SHA == baseline['model_sha256']
    model = RankModel.from_dict(source)
    assert model.feature_names == FEATURE_NAMES
    assert model.fit_meta['training_last_day'] < START.isoformat()
    assert value_sha(archive) == baseline['source_archive_sha256']
    records, audit = load_archives((archive,))
    assert audit['dataset_sha256'] == baseline['dataset_sha256']
    calendar = collections.defaultdict(list)
    for row in records:
        stamp = date.fromisoformat(row['day'])
        if START-timedelta(days=7) <= stamp < STOP:
            calendar[stamp].append(row)
    groups = {group:{arm:[] for arm in (BASE,TRIAL)}
              for group in ('all_common','changed_selection','same_selection')}
    daily = []
    coverage = collections.Counter()
    prior_updates = 0
    for i in range((STOP-START).days):
        today = START+timedelta(days=i)
        oldest = today-timedelta(days=7)
        builder = FeatureBuilder()
        for shift in range(7):
            stamp = oldest+timedelta(days=shift)
            earlier_rows = calendar.get(stamp, ())
            assert all(row['day'] == stamp.isoformat() for row in earlier_rows)
            builder.update_day(earlier_rows)
            prior_updates += len(earlier_rows)
        assert all(oldest <= event['date'] < today for history in builder.history.values() for event in history)
        frozen_day = []
        for raw in calendar[today]:
            coverage['registered'] += 1
            card = builder.transform(without_target_results(raw))
            assert not {'top3','finish','result_rows','result_status','archived_weather'} & card.keys()
            assert all(rider['published_line_role'] is None for rider in card['riders'])
            assert all(oldest.isoformat() <= ev['latest_day'] < today.isoformat()
                       for ev in card['history_evidence']['rider_evidence'].values() if ev['latest_day'])
            if card['feature_status'] == 'READY':
                frozen_day.append((raw,selected_mass(model,card)))
            else:
                frozen_day.append((raw,None))
        # No target-day label is read until every prediction for that day is fixed.
        daily_delta = []
        for row, predicted in frozen_day:
            truth = actual_order(row)
            if truth is None or predicted is None:
                coverage['result_held' if truth is None else 'input_held'] += 1
                continue
            coverage['common'] += 1
            old_ticket, new_ticket, old_mass, new_mass = predicted
            selected_group = 'same_selection' if old_ticket == new_ticket else 'changed_selection'
            old_hit,new_hit = int(old_ticket==truth),int(new_ticket==truth)
            for name in ('all_common', selected_group):
                groups[name][BASE].append((old_hit,old_mass))
                groups[name][TRIAL].append((new_hit,new_mass))
            daily_delta.append((new_hit-old_hit)-(new_mass-old_mass))
        if daily_delta:
            daily.append((len(daily_delta), math.fsum(daily_delta)))
    assert dict(coverage) == baseline['coverage']
    outcomes = {name:{arm:summarize(sample) for arm,sample in arms.items()} for name,arms in groups.items()}
    errors = largest_error(outcomes, baseline['existing_choices'])
    pair = math.fsum(delta for _,delta in daily)/sum(n for n,_ in daily)
    assert math.isclose(pair, baseline['paired_observed_gain_minus_expected_gain'], abs_tol=1e-12, rel_tol=0)
    assert len(daily) == baseline['available_days']
    generator = np.random.default_rng(20261129)
    ratios = []
    for sample in generator.integers(0, len(daily), size=(5000,len(daily))):
        ratios.append(math.fsum(daily[i][1] for i in sample)/sum(daily[i][0] for i in sample))
    bounds = [float(q) for q in np.quantile(ratios,(.025,.975))]
    assert all(abs(real-ref)<=1e-12 for real,ref in zip(bounds,baseline['paired_jst_day_bootstrap_exploratory_ci95'],strict=True))
    output = dict(
        schema='DT_R1_PREFIX_TRIAL_JUNE_RELIABILITY_INDEPENDENT_REPLAY_V1', status='PASS',
        script_sha256=value_sha(Path(__file__)), source_code_revision=source_revision,
        source_archive_sha256=baseline['source_archive_sha256'], model_sha256=MODEL_SHA,
        fixed_model_file_sha256=MODEL_FILE_SHA, reference_aggregate_sha256=value_sha(reference_path),
        dataset_sha256=audit['dataset_sha256'], evaluation=baseline['evaluation'],
        coverage=dict(coverage), available_days=len(daily), target_cards_blinded=coverage['registered'],
        prior_updates_including_reuse=prior_updates, nonprior_history_rows=0,
        existing_choices=outcomes, trial_minus_base={name:difference(arms) for name,arms in outcomes.items()},
        paired_observed_gain_minus_expected_gain=pair,
        paired_jst_day_bootstrap_exploratory_ci95=bounds,
        largest_absolute_metric_difference=errors,
        only_one_fixed_distribution_per_race=True, raw_thresholds_are_calibrated_grades=False,
        existing_confidence_series_graded=False, pre_cutoff_publication_clock_attested=False,
        model_training_performed=False, production_promoted=False,
        elapsed_seconds=round(time.monotonic()-started,6),
    )
    with output_path.open('x') as stream:
        json.dump(output,stream,indent=2,sort_keys=True)
        stream.write('\n')
    print(json.dumps(output,sort_keys=True))

if __name__ == '__main__':
    main()
