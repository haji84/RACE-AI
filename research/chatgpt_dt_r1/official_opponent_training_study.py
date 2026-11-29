"""Evaluate official opponent-adjusted form against the same plain-form support."""

from collections import Counter

from scripts import keirin_dt_r1_future_settle as settlement

from .history_mix_study import METRICS, RANK_METRICS, _score
from .official_back_residual import BETA_BOUNDS, MIN_CASES, RIDGE, adjust_numeric_joint, fit_numeric_coefficient
from .official_back_training_study import DEVELOPMENT_DAY, SOURCE_PIN, TRAIN_DAY, TRAIN_LABEL_CUTOFF, replay_with_form
from .official_holdout_study import _need
from .official_opponent_form import POINT_SCALE, SHRINK_STARTS, opponent_form
from .policy import digest


SCOPE = 'REUSED_OFFICIAL_DEVELOPMENT_T15_REPLAY'
SCORED = 'DT_R1_OFFICIAL_OPPONENT_FORM_STUDY_SCORED'
TRAINING_HOLD = 'HOLD_DT_R1_OFFICIAL_OPPONENT_TRAINING_SUPPORT'
EVALUATION_HOLD = 'HOLD_DT_R1_OFFICIAL_OPPONENT_EVALUATION_SUPPORT'
CORRECTIONS = ('plain', 'adjusted')
ARMS = ('frozen', *CORRECTIONS)


def _informative(cases, names, arm):
    return sum(len(set(cases[rid]['opponent_form'][arm].values())) > 1 for rid in names)


def _coverage(cases, source_holds, registered):
    _need(len(cases) + sum(source_holds.values()) == registered, 'OPPONENT_INPUT_COHORT_PARTITION')
    stats = [case['opponent_form'] for case in cases.values()]
    return dict(registered_races=registered, matched_t15_inputs=len(cases), source_holds=dict(source_holds),
        paired_races=sum(bool(row['pair_exposures']) for row in stats),
        paired_rider_rows=sum(sum(n > 0 for n in row['starts'].values()) for row in stats),
        eligible_start_exposures=sum(sum(row['starts'].values()) for row in stats),
        pair_exposures=sum(row['pair_exposures'] for row in stats),
        **{arm + '_informative_races': _informative(cases, cases, arm) for arm in CORRECTIONS})


def _result_coverage(cases, outcomes, holds):
    _need(set(outcomes) <= set(cases) and len(outcomes) + sum(holds.values()) == len(cases),
          'OPPONENT_RESULT_COHORT_PARTITION')
    return dict(used_races=len(outcomes), result_holds=dict(holds))


def _paired_score(predictions, outcomes):
    n = len(outcomes)
    scores = {arm: Counter() for arm in ARMS}
    comparisons = {(arm, key): Counter() for arm in ('frozen', 'plain') for key in ('tri1', 'ex1')}
    for rid, truth in outcomes.items():
        paired = {arm: _score(predictions[rid][arm], truth) for arm in ARMS}
        for arm, score in paired.items():
            scores[arm].update(score)
        for (arm, key), counts in comparisons.items():
            difference = paired['adjusted'][key] - paired[arm][key]
            counts.update(gained=int(difference == 1), lost=int(difference == -1))
    metrics = {arm: {key: scores[arm][key] if key in RANK_METRICS else scores[arm][key] / n for key in METRICS}
               for arm in ARMS}
    differences = {}
    for (arm, key), counts in comparisons.items():
        gains, losses = counts['gained'], counts['lost']
        differences.setdefault(arm, {})[key] = dict(gained=gains, lost=losses,
            difference=(gains - losses) / n, interval95=settlement._difference_ci(gains, losses, n))
    return dict(common_scored_races=n, one_point_difference=differences, **metrics)


def compare(inputs, results, *, frozen_model_sha, source_pin):
    """Check support, fit on older labels, and finish all development predictions first."""
    fit_rows, fit_holds, fit_registered = inputs(TRAIN_DAY)
    training = _coverage(fit_rows, fit_holds, fit_registered)
    contract = dict(base_model_sha256=frozen_model_sha, source_archive_commit=source_pin,
                    training_day=TRAIN_DAY, training_label_cutoff=TRAIN_LABEL_CUTOFF,
                    development_day=DEVELOPMENT_DAY, temperature=1., ridge=RIDGE, beta_bounds=list(BETA_BOUNDS),
                    opponent_points_logit_scale=POINT_SCALE, shrink_starts=SHRINK_STARTS,
                    minimum_informative_training_races=MIN_CASES)
    receipt = dict(schema='DT_R1_OFFICIAL_OPPONENT_FORM_STUDY_V1', scope=SCOPE, state=TRAINING_HOLD,
                   training=training, contract=contract, target_input_clock='OFFICIAL_CUTOFF_MINUS_15_MINUTES',
                   prospectively_sealed=False, independent_future_verified=False, continuation_condition=False,
                   provider_source_requests=0, state_writes=0, production_promoted=False)
    if any(training[arm + '_informative_races'] < MIN_CASES for arm in CORRECTIONS):
        return dict(receipt, reason='INSUFFICIENT_INFORMATIVE_PRERACE_INPUTS')
    fit_truth, fit_result_holds = results(TRAIN_DAY, tuple(fit_rows))
    training.update(_result_coverage(fit_rows, fit_truth, fit_result_holds))
    informative = {arm: _informative(fit_rows, fit_truth, arm) for arm in CORRECTIONS}
    training['informative_races_with_result'] = informative
    if min(informative.values()) < MIN_CASES:
        return dict(receipt, reason='INSUFFICIENT_INFORMATIVE_OFFICIAL_TRAINING_RESULTS')
    coefficients = {}
    for arm in CORRECTIONS:
        fit_cases = [dict(day=case['day'], race_id=rid, joint=case['joint'], winner=fit_truth[rid][0],
                          features=case['opponent_form'][arm])
                     for rid, case in fit_rows.items() if rid in fit_truth]
        coefficients[arm] = fit_numeric_coefficient(fit_cases, before=DEVELOPMENT_DAY)
    candidate = dict(schema='DT_R1_OFFICIAL_OPPONENT_FORM_PARAMETERS_V1', contract=contract, coefficients=coefficients)
    trained = dict(receipt, state=EVALUATION_HOLD, candidate=candidate, candidate_sha256=digest(candidate))
    dev_rows, dev_holds, dev_registered = inputs(DEVELOPMENT_DAY)
    development = _coverage(dev_rows, dev_holds, dev_registered)
    predictions = {}
    for rid, case in dev_rows.items():
        joint = case['joint']
        predictions[rid] = dict(frozen=joint, **{arm: adjust_numeric_joint(joint, case['opponent_form'][arm],
                                coefficients[arm]) for arm in CORRECTIONS})
    dev_truth, dev_result_holds = results(DEVELOPMENT_DAY, tuple(predictions))
    development.update(_result_coverage(dev_rows, dev_truth, dev_result_holds))
    if not dev_truth:
        return dict(trained, development=development, reason='NO_SCORABLE_DEVELOPMENT_PAIR')
    development.update(_paired_score(predictions, dev_truth))
    adjusted = development['adjusted']
    continuation = all(adjusted['tri1'] > development[arm]['tri1'] and
                       adjusted['ex1'] >= development[arm]['ex1'] and
                       adjusted['tri_log_loss'] <= development[arm]['tri_log_loss'] for arm in ('frozen', 'plain'))
    return dict(trained, state=SCORED, development=development, continuation_condition=continuation)


def _projection(row, history_records):
    return dict(opponent_form=opponent_form(row, history_records))


def replay_official(work, *, private, trained, client, now, progress=None):
    return replay_with_form(work, private=private, trained=trained, client=client, now=now,
                            progress=progress, form=_projection, measure=compare, include_back=False)
