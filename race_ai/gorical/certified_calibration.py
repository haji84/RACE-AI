"""Fit ordered finish probabilities on earlier authenticated GORICAL replays."""

from collections import Counter, defaultdict
from datetime import timedelta
import json
from math import fsum
from statistics import mean

from race_ai import keirin_nationwide_cipher_history as archive
from research.chatgpt_dt_r1.official_history import _HistoryHold
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .certified_rider_learning import (_attach_truth, _certified_history, _freeze_forecasts,
                                      _registered_learning_study)
from .evolution import ordered_half_count_score_inputs
from .model import MODEL_VERSION, SimulationConfig
from .official import T15
from .replay import JST, _scores, _summarize, race_metrics


SCHEMA = 'GORICAL_CERTIFIED_RIDER_CALIBRATION_V1'
_REGISTRATION = 'docs/evidence/gorical-611/certified-rider-calibration-registration-20261206.json'
_WEIGHTS = (0., .25, .5, .75, 1.)
_ARMS = ('uncalibrated', 'fixed_half_count', 'fitted')
_HISTORY_ARM = 'with_certified'


def _fit_revisions_before(versions, freeze):
    return [revision for revision in versions if clock(revision['observed_at']) < freeze]


def _mix_trifecta(raw, half, weight):
    return {ticket: (1 - weight) * probability + weight * half[ticket] for ticket, probability in raw.items()}


def _mix_ordered_law(raw, half, weight):
    trifecta = _mix_trifecta(raw, half, weight)
    prefixes = defaultdict(list)
    ranks = defaultdict(lambda: [[], [], []])
    for ticket, probability in trifecta.items():
        first, second, third = ticket.split('-')
        prefixes[f'{first}-{second}'].append(probability)
        for rank, car in enumerate((first, second, third)):
            ranks[car][rank].append(probability)
    positions = {car: [fsum(place) for place in values] for car, values in ranks.items()}
    return dict(trifecta=trifecta, exacta={key: fsum(values) for key, values in prefixes.items()},
                phases={'GOAL': dict(leader={car: values[0] for car, values in positions.items()},
                                     positions=positions)})


def _registered_calibration(repo, archive_commit, rider_study_ref):
    study = json.loads((repo / _REGISTRATION).read_bytes())
    registration = checked_sha(study.pop('registration_sha256'))
    fit, holdout = study['fit'], study['holdout']
    freeze = clock(study['fit_freeze_at'])
    if (study['schema'] != SCHEMA or study['archive_commit'] != archive_commit
            or study['certified_learning_registration_sha256'] != rider_study_ref
            or digest(study) != registration or tuple(study['mixture_weights']) != _WEIGHTS
            or study['trials'] != SimulationConfig().trials
            or len(fit) != 3 or len(holdout) != 1 or max(fit) >= min(holdout)
            or study['model_history_label_limit_before'] != min(fit)
            or study['minimum_fit_pairs'] < 60 or study['minimum_holdout_pairs'] < 20
            or freeze.astimezone(JST).date().isoformat() != min(holdout)
            or clock(study['holdout_results_as_of']) <= freeze):
        raise ValueError('GORICAL_CERTIFIED_CALIBRATION_REGISTRATION')
    return study, registration


def _result_cases(store, reader, cases, counts, ending, *, freeze=None):
    originals, results = store.index['originals'], store.index['results']
    by_race = {rid: (results[rid] if freeze is None else _fit_revisions_before(results[rid], freeze))
               for rid, _, _, _, _ in cases}
    reader._prefetch([(store, originals[rid], revisions) for rid, revisions in by_race.items() if revisions], ending)
    for rid, card, laws, used, added in cases:
        revisions = by_race[rid]
        if not revisions:
            counts['fit_clock_held'] += 1
            continue
        try:
            finish, revision = _attach_truth(store, reader, rid, card, ending, revisions=revisions)
        except archive.GitCipherArchiveError:
            raise
        except (_HistoryHold, KeyError, TypeError, ValueError):
            counts['result_held'] += 1
            continue
        counts['paired'] += 1
        counts['paired_with_certified'] += bool(used)
        counts['paired_with_added_history'] += bool(added)
        yield rid, laws, finish, revision


def _order(probabilities):
    return sorted(probabilities, key=lambda ticket: (-probabilities[ticket], ticket))


def _summarize_holdout(scores):
    return {arm: {market: dict(_summarize(rows), confidence_minus_frequency=mean(
        row['confidence'] - row['hit1'] for row in rows)) for market, rows in markets.items()}
            for arm, markets in scores.items()}


def run_certified_calibration(repo, archive_commit, private_pem):
    rider_study, rider_study_ref = _registered_learning_study(repo, archive_commit)
    study, registration = _registered_calibration(repo, archive_commit, rider_study_ref)
    certified = _certified_history(repo, archive_commit, private_pem, rider_study)
    fit, holdout = study['fit'], study['holdout']
    stores, reader, all_counts, forecasts = _freeze_forecasts(repo, archive_commit, private_pem, certified,
                                                             fit | holdout, arm_names=(_HISTORY_ARM,))
    freeze = clock(study['fit_freeze_at'])
    hold_day = next(iter(holdout))
    hold_store = stores[hold_day]
    hold_originals = hold_store.index['originals']
    if min(clock(hold_originals[rid]['cutoff_at']) - T15 for rid in hold_store.index['results']) != freeze:
        raise ValueError('GORICAL_CERTIFIED_CALIBRATION_FIT_CLOCK')

    counts = {day: Counter({key: values[key] for key in ('registered', 'source_held', 'forecast_held',
                                                        'result_held', 'paired', 'paired_with_certified',
                                                        'paired_with_added_history')})
              for day, values in all_counts.items()}
    forecast_ref = digest([[day, rid, output[_HISTORY_ARM]['input_sha256'], digest(output[_HISTORY_ARM]['trifecta'])]
                           for day, cases in forecasts.items() for rid, _, output, _, _ in cases])
    fit_scores = {weight: [] for weight in _WEIGHTS}
    fit_bindings = []
    ending = freeze - timedelta(microseconds=1)
    for day in fit:
        counts[day]['fit_clock_held'] = 0
        for rid, output, finish, revision in _result_cases(stores[day], reader, forecasts[day], counts[day],
                                                          ending, freeze=freeze):
            raw = output[_HISTORY_ARM]
            half = ordered_half_count_score_inputs(raw)['trifecta']
            for weight in _WEIGHTS:
                mixed = _mix_trifecta(raw['trifecta'], half, weight)
                fit_scores[weight].append(race_metrics(mixed, finish[:3])['log_loss'])
            fit_bindings.append([day, rid, raw['input_sha256'], revision])
    if len(fit_bindings) < study['minimum_fit_pairs'] or any(not counts[day]['paired'] for day in fit):
        raise ValueError('GORICAL_CERTIFIED_CALIBRATION_INSUFFICIENT_FIT')
    training_loss = {weight: mean(values) for weight, values in fit_scores.items()}
    weight = min(_WEIGHTS, key=lambda choice: (training_loss[choice], choice))
    fit_ref = digest(dict(weight=weight, fitting_inputs_and_results=fit_bindings, training_loss=training_loss))

    held_forecasts, held_bindings = [], []
    for rid, card, output, used, added in forecasts[hold_day]:
        raw = output[_HISTORY_ARM]
        half = ordered_half_count_score_inputs(raw)['trifecta']
        laws = {arm: _mix_ordered_law(raw['trifecta'], half, mixture) for arm, mixture in
                zip(_ARMS, (0., 1., weight))}
        order = _order(raw['trifecta'])
        if any(_order(law['trifecta']) != order for law in laws.values()):
            raise ValueError('GORICAL_CERTIFIED_CALIBRATION_ORDER_CHANGED')
        held_bindings.append([rid, [digest(laws[arm]) for arm in _ARMS]])
        held_forecasts.append((rid, card, laws, used, added))
    # Neither selection nor a holdout law can now depend on a holdout result.
    hold_ref = digest(dict(fit_sha256=fit_ref, forecast_scope_sha256=forecast_ref, holdout_laws=held_bindings))

    scores = {arm: defaultdict(list) for arm in _ARMS}
    result_bindings = []
    for rid, laws, finish, revision in _result_cases(hold_store, reader, held_forecasts, counts[hold_day],
                                                     clock(study['holdout_results_as_of'])):
        truth = '-'.join(map(str, finish[:3]))
        for arm, law in laws.items():
            by_market = _scores(law, finish, None)
            place = _order(law['trifecta']).index(truth) + 1
            by_market['trifecta'].update({f'hit{k}': int(place <= k) for k in (2, 9, 12)})
            for market, metrics in by_market.items():
                scores[arm][market].append(metrics)
        result_bindings.append([rid, revision])
    if len(result_bindings) < study['minimum_holdout_pairs']:
        raise ValueError('GORICAL_CERTIFIED_CALIBRATION_INSUFFICIENT_HOLDOUT')
    return dict(schema=SCHEMA, registration_sha256=registration, archive_commit=archive_commit,
                model_version=MODEL_VERSION, trials=study['trials'], fit_freeze_at=study['fit_freeze_at'],
                holdout_day=hold_day, evaluation_kind='ONE_DAY_RETROSPECTIVE',
                certified_races=len(certified), selected_weight=weight,
                fit_trifecta_log_loss={str(key): value for key, value in training_loss.items()},
                counts_by_day={day: dict(value) for day, value in counts.items()},
                forecast_scope_sha256=forecast_ref, fit_receipt_sha256=fit_ref,
                frozen_holdout_sha256=hold_ref, holdout_results_sha256=digest(result_bindings),
                holdout_scores=_summarize_holdout(scores), all_trifecta_orders_preserved=True,
                production_promotion_eligible=False)
