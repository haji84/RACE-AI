"""Fit one conditional third-place inverse temperature with exacta fixed."""

import argparse
from collections import Counter, defaultdict
from pathlib import Path
from time import monotonic

import numpy as np
from scipy.optimize import minimize_scalar
from scipy.special import logsumexp

from research.chatgpt_dt_r1.archive_line_order_only_study import build_history, mask_roles
from research.chatgpt_dt_r1.archive_order_history_extension import file_sha
from research.chatgpt_dt_r1.archive_order_prefix_rule_study import EVALUATION
from research.chatgpt_dt_r1.boosted_first_study import week_groups
from research.chatgpt_dt_r1.data import load_archives
from research.chatgpt_dt_r1.frozen_followup import blind_target, check
from research.chatgpt_dt_r1.order_only_future_candidate import MODEL_SHA, load_frozen
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json


FIT = ('2026-05-01', '2026-05-31')
BOUNDS = (.5, 1.5)


def conditional_log_weights(exacta, trifecta):
    check(np.all(trifecta > 0) and np.all(exacta > 0) and
          np.allclose(trifecta.sum(axis=1), exacta, atol=1e-12, rtol=0), 'THIRD_TEMP_BASE_MARGINAL')
    return np.log(trifecta / exacta[:, None])


def rescale(exacta, log_conditional, inverse_temperature):
    scaled = inverse_temperature * log_conditional
    conditioned = np.exp(scaled - logsumexp(scaled, axis=1, keepdims=True))
    return exacta[:, None] * conditioned


def collect(records, model, period):
    counts, collected = Counter(), defaultdict(list)
    for day, rows, past in week_groups(records, *period):
        builder = build_history(past)
        predictions = []
        for row in rows:
            counts['registered'] += 1
            card = builder.transform(blind_target(mask_roles(row)))
            if card.get('feature_status') != 'READY':
                counts['input_held'] += 1
                continue
            predictions.append((row, model.distribution(card)))
        for row, distribution in predictions:
            result = _result_key(row)
            if result is None:
                counts['result_held'] += 1
                continue
            counts['common'] += 1
            triples = sorted((tuple(t['cars']), t['probability']) for t in distribution['trifectas'])
            pairs = sorted((tuple(t['cars']), t['probability']) for t in distribution['exactas'])
            check(len(triples) % len(pairs) == 0, 'THIRD_TEMP_FULL_SUPPORT')
            tail_count = len(triples) // len(pairs)
            check(all(triple[:2] == pairs[j // tail_count][0] for j, (triple, _) in enumerate(triples)),
                  'THIRD_TEMP_PREFIX_ALIGNMENT')
            actual = next(j for j, item in enumerate(triples) if item[0] == result)
            exacta = np.asarray([p for _, p in pairs])
            trifecta = np.asarray([p for _, p in triples]).reshape(-1,tail_count)
            log_conditional = conditional_log_weights(exacta,trifecta)
            collected[day.isoformat()].append((exacta,trifecta,log_conditional,actual))
    check(counts['registered'] == counts['common'] + counts['input_held'] + counts['result_held'],
          'THIRD_TEMP_MATCHED_DENOMINATOR')
    return collected, dict(counts)


def fit_inverse_temperature(days):
    by_field = defaultdict(list)
    positions = defaultdict(list)
    for rows in days.values():
        for _, _, conditional, actual in rows:
            possible_thirds = conditional.shape[1]
            prefix, third = divmod(actual, possible_thirds)
            by_field[possible_thirds].append(conditional[prefix])
            positions[possible_thirds].append(third)
    groups = [(np.stack(values), np.asarray(positions[width])) for width, values in by_field.items()]
    total = sum(len(x) for x, _ in groups)

    def objective(value):
        log_loss = 0.0
        for features, chosen in groups:
            scaled = value * features
            log_loss += float((logsumexp(scaled,axis=1) - scaled[np.arange(len(scaled)),chosen]).sum())
        return log_loss / total

    result = minimize_scalar(objective, bounds=BOUNDS, method='bounded', options={'xatol':1e-10})
    check(result.success and BOUNDS[0] <= result.x <= BOUNDS[1], 'THIRD_TEMP_FIT_NOT_CONVERGED')
    baseline_loss = objective(1.)
    check(result.fun <= baseline_loss + 1e-12, 'THIRD_TEMP_OBJECTIVE_WORSE')
    return dict(inverse_temperature=float(result.x), training_conditional_log_loss_before=baseline_loss,
                training_conditional_log_loss_after=float(result.fun), objective_evaluations=result.nfev,
                training_races=total)


def evaluate(days, value):
    totals = defaultdict(Counter)
    paired = []
    maximum_marginal_difference = 0.
    for rows in days.values():
        delta = 0
        for exacta, original, log_conditional, actual in rows:
            rebuilt = rescale(exacta,log_conditional,1.)
            check(np.allclose(rebuilt,original,atol=1e-13,rtol=0), 'THIRD_TEMP_IDENTITY')
            proposed = rescale(exacta,log_conditional,value)
            error = float(np.max(np.abs(proposed.sum(axis=1)-exacta)))
            maximum_marginal_difference=max(maximum_marginal_difference,error)
            base, changed = original.reshape(-1), proposed.reshape(-1)
            tails = original.shape[1]
            pair = int(np.argmax(exacta))
            pick_with_exacta = pair*tails + int(np.argmax(original[pair]))
            totals['fixed_exacta_first'].update(n=1,tri1=int(pick_with_exacta == actual))
            totals['identical_exacta'].update(n=1,ex1=int(pair == actual//tails))
            for name, probabilities in (('joint_top_triple',base), ('temperature',changed)):
                ranking = np.argsort(-probabilities, kind='stable')
                true_p = probabilities[actual]
                totals[name].update(n=1,tri1=int(ranking[0]==actual),tri2=int(actual in ranking[:2]),
                    tri4=int(actual in ranking[:4]),log_loss=float(-np.log(true_p)),
                    brier=float(1.-2.*true_p + probabilities@probabilities))
            delta += int(np.argmax(changed)==actual)-int(np.argmax(base)==actual)
        paired.append((len(rows),delta))
    base = totals['joint_top_triple']
    calibrated = totals['temperature']
    prefix = totals['fixed_exacta_first']
    check(base['n'] == calibrated['n'] == prefix['n'] == totals['identical_exacta']['n'] == 2244
          and base['tri1'] == 216 and prefix['tri1'] == 224, 'THIRD_TEMP_MATCHED_REFERENCE')
    check(maximum_marginal_difference < 1e-13, 'THIRD_TEMP_EXACTA_DELTA')
    rng = np.random.default_rng(20261129)
    pairs = np.asarray(paired)
    draws = pairs[rng.integers(0,len(pairs),size=(5000,len(pairs)))].sum(axis=1)
    bound = np.quantile(draws[:,1]/draws[:,0],[.025,.975])
    for key in ('joint_top_triple','temperature'):
        for name in ('log_loss','brier'):
            totals[key][name] /= totals[key]['n']
    gate = (calibrated['tri1'] > max(base['tri1'],prefix['tri1'])
            and calibrated['log_loss'] <= base['log_loss'] + 1e-12
            and calibrated['brier'] <= base['brier'] + 1e-12)
    return dict(scores=totals, maximum_exacta_mass_difference=maximum_marginal_difference,
                paired_dev_tri1_delta_ci95=[float(v) for v in bound], fit_gate_passed=gate)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive',type=Path)
    parser.add_argument('output',type=Path)
    args = parser.parse_args()
    started = monotonic()
    model = load_frozen(Path.cwd())
    records,audit=load_archives((args.archive,))
    training, train_coverage = collect(records,model,FIT)
    check(train_coverage == {'registered':2312,'result_held':20,'common':2292},'THIRD_TEMP_TRAIN_COHORT')
    fit = fit_inverse_temperature(training)
    check(fit['training_races'] == train_coverage['common'], 'THIRD_TEMP_TRAIN_COUNT')
    june, test_coverage = collect(records,model,EVALUATION)
    check(test_coverage == {'registered':2274,'result_held':30,'common':2244},'THIRD_TEMP_TEST_COHORT')
    result = evaluate(june,fit['inverse_temperature'])
    report = dict(schema='DT_R1_FIXED_106_THIRD_CONDITIONAL_TEMPERATURE_V1',
        code_sha256=file_sha(Path(__file__)), source_archive_sha256=file_sha(args.archive),
        dataset_sha256=audit['dataset_sha256'], fixed_model_sha256=MODEL_SHA, preregistered_issue_comment=7244060730,
        training=FIT, evaluation=EVALUATION, training_coverage=train_coverage, evaluation_coverage=test_coverage,
        fit_bounds=BOUNDS, fit=fit, history_days=7, evaluation_scope='DEVELOPMENT_REUSED_NOT_FINAL_HOLDOUT',
        production_promoted=False, **result, elapsed_seconds=round(monotonic()-started,3))
    write_private_json(args.output,report)
    print(report['fit'],report['scores'],report['fit_gate_passed'])


if __name__=='__main__':
    main()
