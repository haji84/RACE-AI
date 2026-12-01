"""Test ordered line relations for the conditional third place of frozen DT-R1."""

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from math import log
from pathlib import Path
from time import monotonic

import numpy as np

from scripts.keirin_dt_r1_future_shadow import MODEL_FILE_SHA, MODEL_SHA, VENUE_SHA, load_frozen

from .archive_line_order_only_study import build_history
from .back_finish_transition import RIDGE, conditional_winners, fit_transition
from .boosted_first_study import _features, week_groups
from .data import PINNED_SOURCE_SHA256, SOURCE_COMMIT, load_archives
from .features import _supported
from .frozen_followup import check
from .history_mix_study import METRICS, _summary, paired_difference
from .pipeline import _result_key, write_private_json
from .policy import digest


FIT = ('2026-02-01', '2026-04-30')
EVALUATION = {'may': ('2026-05-01', '2026-05-31'), 'june': ('2026-06-01', '2026-06-30')}
ARMS = ('fixed_462', 'symmetric', 'ordered')
COLUMNS = ('same_line_third_behind_both', 'different_lines_third_behind_matching_prefix_rider',
           'same_line_third_behind_both_times_prefix_order_sign',
           'different_lines_third_behind_first_minus_behind_second')
TOLERANCE = 1e-12
EXTRA_HITS = ('tri9', 'tri12')
COUNTS = ('registered', 'input_held', 'result_held', 'result_missing', 'common', 'ready_with_known_line',
          'ready_without_known_line', 'common_with_known_line', 'common_without_known_line')
DIAGNOSTICS = ('native_swap_pairs', 'native_swap_failures', 'symmetric_swap_failures',
               'ordered_distribution_reversals', 'ordered_top_third_reversals',
               'ordered_conditionals_changed_from_frozen', 'ordered_tri1_changed_from_frozen',
               'ordered_tri1_changed_from_symmetric')


def line_membership(row, cars):
    if row.get('lines_known') is not True or row.get('lines_applicable') is not True:
        return {}
    groups = row['line_groups']
    positions = {car: (number, pos) for number, group in enumerate(groups) for pos, car in enumerate(group)}
    complete = (groups and all(groups) and sum(map(len, groups)) == len(cars) == len(positions)
                and set(cars) == positions.keys())
    return positions if complete else {}


def third_basis(first, second, thirds, lines):
    line_a, pos_a = lines[first]
    line_b, pos_b = lines[second]
    line_c, pos_c = np.asarray([lines[car] for car in thirds], dtype=int).T
    behind_a, behind_b = (line_c == line_a) & (pos_c > pos_a), (line_c == line_b) & (pos_c > pos_b)
    same_line = line_a == line_b
    both = same_line & behind_a & behind_b
    return np.column_stack((both, (not same_line) & (behind_a | behind_b),
                            both * (1 if pos_a < pos_b else -1),
                            (not same_line) * (behind_a.astype(int) - behind_b.astype(int))))


@dataclass(frozen=True)
class Forecast:
    exacta_tickets: tuple
    trifecta_tickets: tuple
    exacta: np.ndarray
    joints: dict
    known_line: bool
    diagnostics: dict
    exacta_mass_error: float


def forecast(model, row, coefficients):
    cars, base, pairs = model._prepared(row)
    check(tuple(cars) == tuple(sorted(cars)), 'ORDERED_THIRD_ARCHIVE_CAR_SEQUENCE')
    lines = line_membership(row, cars)
    first, pfirst = model._choice(base, pairs, 0)
    exacta_tickets, trifecta_tickets, exacta, offsets, features = [], [], [], [], []
    native = {}
    diagnostics = empty_diagnostics()
    for a, pa in zip(first, pfirst, strict=True):
        second, psecond = model._choice(base, pairs, 1 << a)
        for b, pb in zip(second, psecond, strict=True):
            third, probabilities = model._choice(base, pairs, (1 << a) | (1 << b))
            a_car, b_car = cars[a], cars[b]
            possible_thirds = tuple(cars[c] for c in third)
            exacta_tickets.append((a_car, b_car))
            trifecta_tickets.extend((a_car, b_car, c) for c in possible_thirds)
            exacta.append(pa * pb)
            offsets.append(probabilities)
            if lines:
                features.append(third_basis(a_car, b_car, possible_thirds, lines))
            if (b, a) in native:
                earlier_thirds, earlier_probabilities = native[b, a]
                check(third == earlier_thirds, 'ORDERED_THIRD_NATIVE_SUPPORT_SWAP')
                diagnostics['native_swap_pairs'] += 1
                diagnostics['native_swap_failures'] += int(not np.array_equal(probabilities, earlier_probabilities))
            native[a, b] = (third, probabilities)
    check(diagnostics['native_swap_failures'] == 0, 'ORDERED_THIRD_NATIVE_MASK_SWAP')
    exacta, offsets = np.asarray(exacta), np.asarray(offsets)
    check(np.all(exacta > 0) and np.all(offsets > 0) and abs(exacta.sum() - 1.) < TOLERANCE,
          'ORDERED_THIRD_NATIVE_MASS')
    baseline = exacta[:, None] * offsets
    laws = dict.fromkeys(ARMS, baseline)
    if lines:
        features = np.asarray(features)
        diagnostics.update(dict(zip(COLUMNS, np.count_nonzero(features, axis=(0, 1)).tolist(), strict=True)))
        conditional = {}
        for arm in ARMS[1:]:
            coef = coefficients[arm]
            deltas = features[..., :len(coef)] @ coef
            changed = np.any(deltas != deltas[:, :1], axis=1)
            conditional[arm] = np.where(changed[:, None], conditional_winners(offsets, features, coef), offsets)
            laws[arm] = exacta[:, None] * conditional[arm]
        indices = {ticket: i for i, ticket in enumerate(exacta_tickets)}
        for a, b in exacta_tickets:
            if a < b:
                i, j = indices[a, b], indices[b, a]
                diagnostics['symmetric_swap_failures'] += int(
                    not np.array_equal(conditional['symmetric'][i], conditional['symmetric'][j]))
                diagnostics['ordered_distribution_reversals'] += int(
                    np.max(np.abs(conditional['ordered'][i] - conditional['ordered'][j])) > TOLERANCE)
                diagnostics['ordered_top_third_reversals'] += int(
                    np.argmax(conditional['ordered'][i]) != np.argmax(conditional['ordered'][j]))
        check(diagnostics['symmetric_swap_failures'] == 0, 'ORDERED_THIRD_SYMMETRIC_CONTROL_SWAP')
        diagnostics['ordered_conditionals_changed_from_frozen'] = int(np.count_nonzero(
            np.max(np.abs(conditional['ordered'] - offsets), axis=1) > TOLERANCE))
        ordered_top = np.argmax(laws['ordered'])
        diagnostics['ordered_tri1_changed_from_frozen'] = int(ordered_top != np.argmax(baseline))
        diagnostics['ordered_tri1_changed_from_symmetric'] = int(ordered_top != np.argmax(laws['symmetric']))
    mass_error = max(float(np.max(np.abs(law.sum(axis=1) - exacta))) for law in laws.values())
    check(mass_error < TOLERANCE, 'ORDERED_THIRD_EXACTA_MARGINAL')
    exacta.setflags(write=False)
    return Forecast(tuple(exacta_tickets), tuple(trifecta_tickets), exacta, laws, bool(lines),
                    diagnostics, mass_error)


def score(prediction, truth):
    exacta, tickets = prediction.exacta, prediction.exacta_tickets
    actual_pair = tickets.index(truth[:2])
    actual_triple = prediction.trifecta_tickets.index(truth)
    pairs = np.argsort(-exacta, kind='stable')
    ex_mass = exacta[actual_pair]
    fixed = dict(ex1=int(actual_pair == pairs[0]), ex2=int(actual_pair in pairs[:2]),
                 ex_log_loss=-log(ex_mass), ex_brier=float(1. - 2. * ex_mass + exacta @ exacta))
    result = {}
    for arm, law in prediction.joints.items():
        mass = law.ravel()
        ranking = np.argsort(-mass, kind='stable')
        true_mass = mass[actual_triple]
        result[arm] = dict(fixed, tri1=int(actual_triple == ranking[0]), tri2=int(actual_triple in ranking[:2]),
                           tri4=int(actual_triple in ranking[:4]), tri9=int(actual_triple in ranking[:9]),
                           tri12=int(actual_triple in ranking[:12]), tri_log_loss=-log(true_mass),
                           tri_brier=float(1. - 2. * true_mass + mass @ mass))
    return result


def cards_by_day(records, period, ranker, venues, as_of):
    for day, rows, prior_days in week_groups(records, *period):
        usable = [row for row in rows if _supported(row)]
        rank_cards = _features(usable, build_history(prior_days), ranker, venues, as_of) if usable else []
        by_id = {row['race_id']: row for row in rank_cards}
        yield day.isoformat(), [(row, by_id.get(row['race_id'])) for row in rows]


def training_examples(batches, ranker):
    examples, counts = [], Counter(dict.fromkeys(COUNTS, 0))
    for _, rows in batches:
        for original, card in rows:
            counts['registered'] += 1
            if card is None:
                counts['input_held'] += 1
                continue
            cars = tuple(rider['car'] for rider in card['riders'])
            lines = line_membership(card, cars)
            counts['ready_with_known_line' if lines else 'ready_without_known_line'] += 1
            truth = _result_key(original)
            if truth is None:
                counts['result_held'] += 1
                counts['result_missing'] += int(original.get('result_status') == 'MISSING')
                continue
            counts['common'] += 1
            counts['common_with_known_line' if lines else 'common_without_known_line'] += 1
            if lines:
                a, b, c = (cars.index(car) for car in truth)
                prepared_cars, base, pair_features = ranker._prepared(card)
                check(tuple(prepared_cars) == cars, 'ORDERED_THIRD_TRAIN_CAR_SEQUENCE')
                remaining, probabilities = ranker._choice(base, pair_features, (1 << a) | (1 << b))
                features = third_basis(truth[0], truth[1], tuple(cars[j] for j in remaining), lines)
                examples.append((probabilities, features, remaining.index(c)))
    check_coverage(counts)
    check(len(examples) == counts['common_with_known_line'] > 0, 'ORDERED_THIRD_FIT_LINE_SUPPORT')
    return examples, counts


def check_coverage(counts):
    check(counts['registered'] == counts['input_held'] + counts['result_held'] + counts['common']
          and counts['registered'] == counts['input_held'] + counts['ready_with_known_line'] +
          counts['ready_without_known_line']
          and counts['common'] == counts['common_with_known_line'] + counts['common_without_known_line']
          and counts['result_missing'] <= counts['result_held'],
          'ORDERED_THIRD_COHORT')


def empty_diagnostics():
    return Counter(dict.fromkeys((*DIAGNOSTICS, *COLUMNS), 0))


def evaluate(batches, ranker, coefficients):
    counts = Counter(dict.fromkeys(COUNTS, 0))
    diagnostics = empty_diagnostics()
    predictions, scores = {}, {}
    mass_error = 0.
    for day, rows in batches:
        counts['registered'] += len(rows)
        predictions[day] = [(original, forecast(ranker, card, coefficients))
                            for original, card in rows if card is not None]
        counts['input_held'] += len(rows) - len(predictions[day])
    for day, rows in predictions.items():
        day_scores = {arm: Counter() for arm in ARMS}
        for original, prediction in rows:
            diagnostics.update(prediction.diagnostics)
            mass_error = max(mass_error, prediction.exacta_mass_error)
            known = prediction.known_line
            counts['ready_with_known_line' if known else 'ready_without_known_line'] += 1
            truth = _result_key(original)
            if truth is None:
                counts['result_held'] += 1
                counts['result_missing'] += int(original.get('result_status') == 'MISSING')
                continue
            counts['common'] += 1
            counts['common_with_known_line' if known else 'common_without_known_line'] += 1
            for arm, details in score(prediction, truth).items():
                day_scores[arm].update(n=1, **details)
        if day_scores[ARMS[0]]['n']:
            scores[day] = day_scores
    check_coverage(counts)
    arms = _summary(scores)
    for arm, summary in arms.items():
        for metric in EXTRA_HITS:
            hits = sum(day[arm][metric] for day in scores.values())
            summary['hits'][metric], summary['rates'][metric] = hits, hits / summary['n']
        check(summary['n'] == counts['common'] and all(
            summary[section][metric] == arms[ARMS[0]][section][metric]
            for section, metrics in (('hits', ('ex1', 'ex2')), ('proper', ('ex_log_loss', 'ex_brier')))
            for metric in metrics), 'ORDERED_THIRD_EQUIVALENT_EXACTA_AND_DENOMINATOR')
    comparisons = {arm: paired_difference(scores, 'ordered', arm, metrics=(*METRICS, *EXTRA_HITS))
                   for arm in ARMS[:2]}
    passed = all(arms['ordered']['hits']['tri1'] > arms[arm]['hits']['tri1'] and all(
        arms['ordered']['proper'][metric] <= arms[arm]['proper'][metric] + TOLERANCE
        for metric in ('tri_log_loss', 'tri_brier')) for arm in ARMS[:2])
    return dict(coverage=dict(counts), arms=arms, paired_differences=comparisons, passed=passed,
                maximum_exacta_mass_difference=mass_error, diagnostics=dict(diagnostics))


def run(archive, output):
    started = monotonic()
    as_of = datetime.now(timezone.utc).isoformat()
    check(archive.name == 'keirin.db', 'ORDERED_THIRD_REGISTERED_ARCHIVE_REQUIRED')
    ranker, venues = load_frozen(Path(__file__).resolve().parents[2])
    records, source = load_archives((archive,))
    examples, coverage = training_examples(cards_by_day(records, FIT, ranker, venues, as_of), ranker)
    fits = {}
    for arm, columns in zip(ARMS[1:], (2, 4), strict=True):
        fit = fit_transition(examples, columns=columns)
        fits[arm] = dict(fit, input_columns=list(COLUMNS[:columns]))
    coefficients = {arm: np.asarray(fit['coefficients']) for arm, fit in fits.items()}
    for values in coefficients.values():
        values.setflags(write=False)
    feature_support = sum((np.count_nonzero(features, axis=0) for _, features, _ in examples), np.zeros(4, int))
    frozen_fit = dict(period=FIT, ridge=RIDGE, coverage=dict(coverage), arms=fits,
                      basis_nonzero_candidates=dict(zip(COLUMNS, feature_support.tolist(), strict=True)),
                      training_races=len(examples), history_days=7, fixed_model_sha256=MODEL_SHA)
    fit_sha = digest(frozen_fit)
    result = {month: evaluate(cards_by_day(records, period, ranker, venues, as_of), ranker, coefficients)
              for month, period in EVALUATION.items()}
    check(digest(frozen_fit) == fit_sha, 'ORDERED_THIRD_FIT_CHANGED')
    report = dict(schema='DT_R1_ARCHIVE_ORDERED_THIRD_LINE_V1',
                  scope='RETROSPECTIVE_REUSED_ARCHIVE_DEVELOPMENTAL',
                  state='ADVANCE_TO_INDEPENDENT_VALIDATION' if all(x['passed'] for x in result.values())
                  else 'STOP_HYPOTHESIS',
                  archive_sha256=PINNED_SOURCE_SHA256[archive.name], source_commit=SOURCE_COMMIT,
                  dataset_sha256=source['dataset_sha256'], code_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                  fixed_model_file_sha256=MODEL_FILE_SHA, venue_geometry_sha256=VENUE_SHA,
                  fit=frozen_fit, fit_sha256=fit_sha, evaluation_periods=EVALUATION, evaluation=result,
                  pre_cutoff_authenticated=False, official_identity_authenticated=False,
                  production_promoted=False, elapsed_seconds=round(monotonic() - started, 3))
    write_private_json(output, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    run(args.archive, args.output)
    print('DT_R1_ARCHIVE_ORDERED_THIRD_LINE_COMPLETE', flush=True)


if __name__ == '__main__':
    main()
