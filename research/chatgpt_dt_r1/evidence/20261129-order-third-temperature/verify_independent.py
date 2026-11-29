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

MAY = (date(2026, 5, 1), date(2026, 6, 1))
JUNE = (date(2026, 6, 1), date(2026, 7, 1))
LO, HI = 0.5, 1.5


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

def day_predictions(calendar, model, begin, end, counts):
    for offset in range((end-begin).days):
        today = begin+timedelta(days=offset)
        earliest = today-timedelta(days=7)
        builder = FeatureBuilder()
        for prior_day in (earliest+timedelta(days=j) for j in range(7)):
            earlier = calendar.get(prior_day, ())
            assert all(row['day'] == prior_day.isoformat() for row in earlier)
            builder.update_day(earlier)
        assert all(earliest <= item['date'] < today for events in builder.history.values() for item in events)
        frozen_day = []
        for raw in calendar[today]:
            counts['registered'] += 1
            card = builder.transform(without_target_results(raw))
            assert not {'top3','finish','result_rows','result_status','archived_weather'} & card.keys()
            assert all(rider['published_line_role'] is None for rider in card['riders'])
            assert all(earliest.isoformat() <= ev['latest_day'] < today.isoformat()
                       for ev in card['history_evidence']['rider_evidence'].values() if ev['latest_day'])
            if card['feature_status'] == 'READY':
                outputs = model.distribution(card)
            else:
                outputs = None
            frozen_day.append((raw,outputs))
        # Read today's finish labels after all forecasts for the day are fixed.
        for raw,outputs in frozen_day:
            truth = actual_order(raw)
            if truth is None or outputs is None:
                counts['result_held' if truth is None else 'input_held'] += 1
                continue
            counts['common'] += 1
            yield outputs, truth

def prefix_table(outputs):
    joint = distribution_map(outputs['trifectas'])
    pairs = distribution_map(outputs['exactas'])
    grouped = collections.defaultdict(dict)
    for ticket,mass in joint.items():
        grouped[ticket[:2]][ticket[2]] = mass
    assert pairs.keys()==grouped.keys() and all(
        math.isclose(math.fsum(grouped[key].values()), p, abs_tol=1e-12, rel_tol=0)
        for key,p in pairs.items())
    assert all(min(thirds.values())>0 for thirds in grouped.values())
    return joint,pairs,grouped

def fit_score_equation(calendar, model, coverage):
    conditioned_groups = collections.defaultdict(list)
    actual_groups = collections.defaultdict(list)
    for outputs,truth in day_predictions(calendar,model,*MAY,coverage):
        _,pair_probability,all_choices = prefix_table(outputs)
        pair = truth[:2]
        third_choices = all_choices[pair]
        logs = tuple(math.log(joint/pair_probability[pair]) for joint in third_choices.values())
        actual_groups[len(logs)].append(math.log(third_choices[truth[2]]/pair_probability[pair]))
        conditioned_groups[len(logs)].append(logs)
    shapes = [(np.asarray(entries),np.asarray(actual_groups[width])) for width,entries in conditioned_groups.items()]
    n = coverage['common']
    def terms(beta):
        losses,derivatives = [], []
        for x, y in shapes:
            beta_x = beta*x
            shift = beta_x.max(axis=1)
            relative = np.exp(beta_x-shift[:,None])
            normalizer = relative.sum(axis=1)
            expected = (x*relative).sum(axis=1)/normalizer
            losses.extend((np.log(normalizer)+shift-beta*y).tolist())
            derivatives.extend((expected-y).tolist())
        return math.fsum(losses)/n,math.fsum(derivatives)/n
    lower, upper = LO, HI
    low_score, high_score = terms(lower)[1], terms(upper)[1]
    assert low_score < 0 < high_score
    while upper-lower > 1e-13:
        middle = (lower+upper)/2
        if terms(middle)[1] < 0:
            lower = middle
        else:
            upper = middle
    beta = (lower+upper)/2
    fitted_loss, residual = terms(beta)
    return {'inverse_temperature':beta,'training_races':n,'score_residual':residual,
            'score_at_bounds':[low_score,high_score],
            'training_conditional_log_loss_before':terms(1.0)[0],
            'training_conditional_log_loss_after':fitted_loss}

def rank(distribution):
    return sorted(distribution, key=lambda ticket:(-distribution[ticket],ticket))

def score_june(calendar, model, beta, counts):
    hits = {name:collections.Counter() for name in ('joint_top_triple','temperature')}
    proper = {name:collections.defaultdict(list) for name in hits}
    exacta_hits, prefix_rule, changed = collections.Counter(), 0, 0
    maximum_marginal_error = 0.0
    maximum_identity_error = 0.0
    for output,truth in day_predictions(calendar,model,*JUNE,counts):
        raw,pairs,all_choices = prefix_table(output)
        scaled, observed_marginal = {},{}
        for prefix,thirds in all_choices.items():
            pair_mass = pairs[prefix]
            # Using joint masses in the power transform avoids a division
            # before exponentiation. The common factor p(prefix)^beta cancels.
            powered = {third:weight**beta for third,weight in thirds.items()}
            denom = math.fsum(powered.values())
            mapped = {third:pair_mass*weight/denom for third,weight in powered.items()}
            observed_marginal[prefix] = math.fsum(mapped.values())
            maximum_marginal_error = max(maximum_marginal_error, abs(pair_mass-observed_marginal[prefix]))
            at_one = math.fsum(thirds.values())
            maximum_identity_error = max(maximum_identity_error,
                *(abs(weight-pair_mass*weight/at_one) for weight in thirds.values()))
            for third,weight in mapped.items():
                scaled[(*prefix,third)] = weight
        fixed_exacta, derived_exacta = rank(pairs),rank(observed_marginal)
        assert fixed_exacta[:2] == derived_exacta[:2]
        for cutoff in (1,2):
            exacta_hits[f'ex{cutoff}'] += truth[:2] in fixed_exacta[:cutoff]
        prefix = fixed_exacta[0]
        tail = greatest_by_probability(all_choices[prefix])
        prefix_rule += (*prefix,tail) == truth
        changed += greatest_by_probability(raw) != greatest_by_probability(scaled)
        for name,distribution in (('joint_top_triple',raw),('temperature',scaled)):
            ordering = rank(distribution)
            for cutoff in (1,2,4):
                hits[name][f'tri{cutoff}'] += truth in ordering[:cutoff]
            proper[name]['log_loss'].append(-math.log(distribution[truth]))
            proper[name]['brier'].append(math.fsum((p-(ticket==truth))**2 for ticket,p in distribution.items()))
    n = counts['common']
    totals = {name:{'n':n, **hit_counts, **{k:math.fsum(v)/n for k,v in proper[name].items()}}
              for name,hit_counts in hits.items()}
    totals.update(fixed_exacta_first={'n':n,'tri1':prefix_rule}, identical_exacta={'n':n, **exacta_hits})
    assert maximum_marginal_error < 1e-13 and maximum_identity_error < 1e-13
    return totals,maximum_marginal_error,maximum_identity_error,changed

def main():
    began = time.monotonic()
    repo,archive,reference_path,output_path = map(Path,sys.argv[1:])
    expected = json.loads(reference_path.read_bytes())
    revision = subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True).strip()
    assert revision == 'e3e603043a4b2293334f7435ae90799cedc5f3b5'
    assert [MAY[0].isoformat(),(MAY[1]-timedelta(days=1)).isoformat()] == expected['training']
    assert [JUNE[0].isoformat(),(JUNE[1]-timedelta(days=1)).isoformat()] == expected['evaluation']
    assert [LO,HI] == expected['fit_bounds']
    model_path = repo/MODEL_FILE
    assert value_sha(model_path) == MODEL_FILE_SHA
    raw_model = json.loads(model_path.read_bytes())
    assert raw_model['model_sha256'] == MODEL_SHA == expected['fixed_model_sha256']
    model = RankModel.from_dict(raw_model)
    assert model.feature_names == FEATURE_NAMES and model.fit_meta['training_last_day'] < MAY[0].isoformat()
    assert value_sha(archive) == expected['source_archive_sha256']
    rows,audit = load_archives((archive,))
    assert audit['dataset_sha256'] == expected['dataset_sha256']
    calendar = collections.defaultdict(list)
    for row in rows:
        stamp = date.fromisoformat(row['day'])
        if MAY[0]-timedelta(days=7) <= stamp < JUNE[1]:
            calendar[stamp].append(row)
    may,june=collections.Counter(),collections.Counter()
    fit = fit_score_equation(calendar, model, may)
    assert abs(fit['score_residual']) < 1e-13
    beta = fit['inverse_temperature']
    scores, marginal_error, identity_error, changed = score_june(calendar, model, beta, june)
    assert dict(may)==expected['training_coverage'] and dict(june)==expected['evaluation_coverage']
    assert abs(beta-expected['fit']['inverse_temperature']) < 1e-6
    assert abs(fit['training_conditional_log_loss_after']-expected['fit']['training_conditional_log_loss_after']) < 1e-12
    assert abs(fit['training_conditional_log_loss_before']-expected['fit']['training_conditional_log_loss_before']) < 1e-12
    largest_error = 0.0
    for name, values in expected['scores'].items():
        for key, value in values.items():
            matched = scores[name][key]
            if isinstance(value,int):
                assert matched == value
            else:
                largest_error = max(largest_error,abs(matched-value))
    assert largest_error < 1e-7
    fixed,calibrated = scores['joint_top_triple'],scores['temperature']
    gate = (calibrated['tri1'] > max(fixed['tri1'],scores['fixed_exacta_first']['tri1']) and
            calibrated['log_loss'] <= fixed['log_loss']+1e-12 and calibrated['brier'] <= fixed['brier']+1e-12)
    assert gate==expected['fit_gate_passed']
    receipt = dict(schema='DT_R1_THIRD_TEMPERATURE_SCORE_EQUATION_INDEPENDENT_V1',status='PASS',
        script_sha256=value_sha(Path(__file__)),source_code_revision=revision,
        source_archive_sha256=expected['source_archive_sha256'],dataset_sha256=audit['dataset_sha256'],
        reference_aggregate_sha256=value_sha(reference_path),model_sha256=MODEL_SHA,
        fit_bounds=[LO,HI],training=expected['training'],evaluation=expected['evaluation'],
        training_coverage=dict(may),evaluation_coverage=dict(june),fit=fit,scores=scores,
        evaluation_started_after_beta_fixed=True,history_days=7,nonprior_history_rows=0,
        target_day_label_excluded_from_inference=True,pre_cutoff_clock_attested=False,
        exacta_top_two_identical_all_common=True,maximum_exacta_mass_difference=marginal_error,
        maximum_identity_at_beta_one_difference=identity_error,tri1_pick_changes=changed,
        fit_gate_passed=gate,largest_absolute_reference_score_difference=largest_error,
        elapsed_seconds=round(time.monotonic()-began,6))
    with output_path.open('x') as stream:
        json.dump(receipt,stream,indent=2,sort_keys=True)
        stream.write('\n')
    print(json.dumps(receipt,sort_keys=True))

if __name__=='__main__':
    main()
