"""Learn an empirical race flow and finish law from similar earlier races."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import sha256
from itertools import combinations
import json
from math import fsum, sqrt
from pathlib import Path
from subprocess import check_output
from time import monotonic
from typing import NamedTuple

import numpy as np

from scripts import keirin_dt_r1_future_shadow as frozen_source

from .back_phase_study import back_label
from .data import PINNED_SOURCE_SHA256, SOURCE_COMMIT
from .frozen_followup import check
from .history_mix_study import PROPER_METRICS, RANK_METRICS, _score, paired_difference
from .joint_trifecta_tree_study import PERIODS, _control_law, _days, _development_archive, _eligible
from .model import MODEL_ID, _cars
from .order_only_future_candidate import MODEL_SHA, load_frozen
from .pipeline import _result_key, write_private_json
from .stage_mixture_study import _shared_predictions
from .start_back_study import _start_label_row


PREREGISTRATION = 7287746920
FIT_PERIOD, EVAL_PERIOD = PERIODS['fit'], PERIODS['calibrate']
FIT_SOURCE, EVAL_SOURCE = ('2026-02-22', FIT_PERIOD[1]), ('2026-04-24', EVAL_PERIOD[1])
K, LINE_SCALE, MIX = 128, .25, .25
ARMS = ('frozen_462', 'fixed_106', 'all_same_field', 'probability_neighbors', 'line_neighbors')
RANKS = (*RANK_METRICS, 'tri9', 'tri12')
FIT_FILE, REPORT_FILE = 'fitted-model.json', 'aggregate.json'


class Donors(NamedTuple):
    strength: np.ndarray
    line: np.ndarray
    observed: list
    all_counts: Counter


def describe(row, law):
    """Use the baseline winner order to align different racers across records."""
    check(not row.get('result_rows') and row.get('top3') is None and row.get('finish') is None
          and row.get('result_status') in (None, 'PENDING'), 'RACE_ANALOG_BLIND_CARD')
    cars = _cars(row)
    winner = {car: [] for car in cars}
    for (first, _, _), mass in law.items():
        winner[first].append(mass)
    first = {car: fsum(masses) for car, masses in winner.items()}
    ordered = tuple(sorted(cars, key=lambda car: (-first[car], car)))
    strength = np.asarray([sqrt(first[car]) for car in ordered])
    if not (row.get('lines_known') and row.get('lines_applicable')):
        return ordered, strength, None

    positions = {car: (group, position) for group, line in enumerate(row['line_groups'])
                 for position, car in enumerate(line)}
    check(set(positions) == set(cars) and len(positions) == sum(map(len, row['line_groups'])),
          'RACE_ANALOG_PUBLISHED_ORDER')
    pairs = list(combinations(ordered, 2))
    relations = [(1 if positions[a][1] < positions[b][1] else -1)
                 if positions[a][0] == positions[b][0] else 0 for a, b in pairs]
    return ordered, strength, LINE_SCALE * np.asarray(relations) / sqrt(len(pairs))


def neighbors(strength, lines, target_strength, target_lines, *, include_lines):
    distance = np.square(strength - target_strength).sum(axis=1)
    if include_lines:
        distance += np.square(lines - target_lines).sum(axis=1)
    return np.argsort(distance, kind='stable')[:K]


def mix(baseline, cars, counts):
    """Map complete donor tuples, keeping each independently missing mark."""
    if not counts:
        return {(None, None, ticket): mass for ticket, mass in baseline.items()}, baseline, {None: 1.}, {None: 1.}

    shared = {ticket: (1. - MIX) * mass for ticket, mass in baseline.items()}
    scenario = {(None, None, ticket): mass for ticket, mass in shared.items()}
    start_mass, back_mass = Counter({None: 1. - MIX}), Counter({None: 1. - MIX})
    weight = MIX / sum(counts.values())
    for (start_index, back_index, order), count in counts.items():
        start = None if start_index == -1 else cars[start_index]
        back = None if back_index == -1 else cars[back_index]
        ticket = tuple(cars[i] for i in order)
        mass = count * weight
        atom = (start, back, ticket)
        scenario[atom] = scenario.get(atom, 0.) + mass
        shared[ticket] += mass
        start_mass[start] += mass
        back_mass[back] += mass
    return scenario, shared, dict(start_mass), dict(back_mass)


def _marks(raw):
    start, _ = back_label(_start_label_row(raw))
    back, _ = back_label(raw)
    return start, back


def _learn(records, smaller):
    model_bank = {}
    coverage = Counter()
    for _, originals, _, cards, _ in _days(records, 'fit'):
        coverage['registered'] += len(originals)
        day = {}
        for i, card in enumerate(cards):
            if _eligible(card):
                day[i] = describe(card, _control_law(smaller, card))
        for i, raw in enumerate(originals):
            truth = _result_key(raw)
            if i not in day or truth is None:
                coverage['held'] += 1
                continue
            coverage['common'] += 1
            cars, strengths, lines = day[i]
            if lines is None:
                coverage['unknown_order'] += 1
                continue
            index = {car: position for position, car in enumerate(cars)}
            start, back = _marks(raw)
            coverage.update(donors=1, donors_with_start=int(start is not None),
                            donors_with_back=int(back is not None),
                            donors_with_both=int(start is not None and back is not None))
            group = model_bank.setdefault(str(len(cars)), dict(strength=[], line=[], observed=[]))
            group['strength'].append(strengths.tolist())
            group['line'].append(lines.tolist())
            group['observed'].append([index.get(start, -1), index.get(back, -1), [index[car] for car in truth]])
    check(coverage['common'] == 4565 and coverage['common'] + coverage['held'] == coverage['registered']
          and coverage['donors'] + coverage['unknown_order'] == coverage['common'], 'RACE_ANALOG_FIT_DENOMINATOR')
    return model_bank, dict(coverage)


def _compile_bank(raw, expected_donors):
    groups = {}
    for size, group in raw.items():
        n = int(size)
        atoms = [(s, b, tuple(t)) for s, b, t in group['observed']]
        strength, line = np.asarray(group['strength']), np.asarray(group['line'])
        check(3 <= n <= 9 and atoms and strength.shape == (len(atoms), n)
              and line.shape == (len(atoms), n * (n - 1) // 2) and np.isfinite(strength).all()
              and np.isfinite(line).all() and np.all((strength > 0) & (strength <= 1.))
              and np.all(np.abs(np.square(strength).sum(axis=1) - 1.) < 1e-12)
              and np.all(np.abs(line) <= LINE_SCALE), 'RACE_ANALOG_FIT_INPUT_SHAPE')
        check(all(type(s) is int and type(b) is int and -1 <= s < n and -1 <= b < n
                  and len(t) == len(set(t)) == 3 and all(type(p) is int and 0 <= p < n for p in t)
                  for s, b, t in atoms), 'RACE_ANALOG_FIT_OUTCOME_SHAPE')
        groups[n] = Donors(strength, line, atoms, Counter(atoms))
    check(sum(len(bank.observed) for bank in groups.values()) == expected_donors,
          'RACE_ANALOG_FIT_BANK_COUNT')
    return groups


def _laws(base, card, banks):
    cars, strength, line = describe(card, base)
    bank = banks.get(len(cars))
    if bank is None or line is None:
        return [mix(base, cars, Counter())] * 3
    selected = [neighbors(bank.strength, bank.line, strength, line, include_lines=including)
                for including in (False, True)]
    counts = (bank.all_counts, *(Counter(bank.observed[i] for i in choice) for choice in selected))
    return [mix(base, cars, group) for group in counts]


def _leading_car(masses):
    known = [car for car in masses if car is not None]
    return min(known, key=lambda car: (-masses[car], car)) if known else None


def _evaluate(records, smaller, wider, venues, at, banks):
    coverage, days = Counter(), {}
    phase = {key: Counter() for key in ('S', 'B')}
    unknown = {key: [] for key in ('S', 'B')}
    max_marginal_error = 0.
    for day, originals, cards, shared in _shared_predictions(records, 'calibrate', wider, smaller, venues, at):
        coverage.update(registered=len(originals), input_held=len(originals) - len(shared))
        all_predictions = {}
        for i, (base, wide) in shared.items():
            check(base.keys() == wide.keys(), 'RACE_ANALOG_COMPARABLE_SUPPORT')
            mixtures = _laws(base, cards[i], banks)
            for scenario, law, start, back in mixtures:
                check(law.keys() == base.keys(), 'RACE_ANALOG_MIXED_OUTCOME_SUPPORT')
                max_marginal_error = max(max_marginal_error, *(abs(fsum(values.values()) - 1.)
                                        for values in (scenario, law, start, back)))
            all_predictions[i] = ((wide, base, *(mix[1] for mix in mixtures)), mixtures[-2:])

        daily = {arm: Counter() for arm in ARMS}
        for i, (laws, nearest) in all_predictions.items():
            raw = originals[i]
            truth = _result_key(raw)
            if truth is None:
                coverage['result_held'] += 1
                continue
            coverage.update(common=1, known_order=int(cards[i]['lines_known']))
            for key, actual, prior, candidate in zip(('S','B'), _marks(raw), nearest[0][2:], nearest[1][2:], strict=True):
                unknown[key].append(candidate.get(None, 0.))
                prior_car, modeled_car = _leading_car(prior), _leading_car(candidate)
                phase[key]['archive_observed'] += int(actual is not None)
                if actual is not None and prior_car is not None and modeled_car is not None:
                    phase[key].update(common=1, probability_neighbors_top1=int(actual == prior_car),
                                      line_neighbors_top1=int(actual == modeled_car))
            for arm, law in zip(ARMS, laws, strict=True):
                scores = _score(law, truth)
                ordered = sorted(law, key=lambda ticket: (-law[ticket], ticket))
                daily[arm].update(scores, n=1, tri9=int(truth in ordered[:9]), tri12=int(truth in ordered[:12]))
        if daily['fixed_106']['n']:
            days[day.isoformat()] = daily

    n = coverage['common']
    totals = {arm: sum((day[arm] for day in days.values()), Counter()) for arm in ARMS}
    check((n, coverage['registered'], coverage['result_held'], coverage['input_held'], coverage['known_order']) ==
          (2292, 2312, 20, 0, 2051) and all(row['n'] == n for row in totals.values()), 'RACE_ANALOG_MAY_DENOMINATOR')
    check(tuple(totals[arm][item] for arm in ARMS[:2] for item in ('tri1','ex1')) == (260, 530, 268, 522)
          and max_marginal_error < 1e-12, 'RACE_ANALOG_CONTROL_AND_MASS')
    metrics = {arm: dict(hits={k: row[k] for k in RANKS}, proper={k: row[k] / n for k in PROPER_METRICS})
               for arm, row in totals.items()}
    trial = metrics[ARMS[-1]]
    gates = dict(trifecta_one=trial['hits']['tri1'] > max(metrics[arm]['hits']['tri1'] for arm in ARMS[:-1]),
                 exacta_one=trial['hits']['ex1'] >= max(metrics[arm]['hits']['ex1'] for arm in ARMS[:-1]),
                 proper=all(trial['proper'][k] <= metrics['fixed_106']['proper'][k] for k in PROPER_METRICS))
    return dict(coverage=dict(coverage), arms=metrics, gates=gates, advance=all(gates.values()),
                phase={key: dict(row, line_neighbors_mean_unmodeled_mass=fsum(unknown[key]) / n)
                       for key, row in phase.items()},
                maximum_mass_error=max_marginal_error,
                paired={arm: paired_difference(days, ARMS[-1], arm, metrics=(*RANKS, *PROPER_METRICS))
                        for arm in ARMS[:-1]})


def _contract():
    return dict(schema='DT_R1_RACE_ANALOG_FIT_V1', model_id=MODEL_ID, preregistration=PREREGISTRATION,
                source_commit=SOURCE_COMMIT, archive_sha256=PINNED_SOURCE_SHA256['keirin.db'],
                fixed_106_sha256=MODEL_SHA, frozen_462_sha256=frozen_source.MODEL_SHA, history_jst_days=7,
                donor_neighbors=K, lineup_relation_scale=LINE_SCALE, donor_mixture_weight=MIX,
                fit_period=list(FIT_PERIOD), fit_query=list(FIT_SOURCE))


def _commit(repo):
    return check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()


def fit_run(repo, archive, output):
    start = monotonic()
    check(not output.exists(), 'RACE_ANALOG_OUTPUT_EXISTS')
    smaller = load_frozen(repo)
    records, source = _development_archive(archive, day_range=FIT_SOURCE)
    donors, coverage = _learn(records, smaller)
    return write_private_json(output / FIT_FILE, dict(_contract(), code_commit=_commit(repo),
        frozen_at=datetime.now(timezone.utc).isoformat(), fit_seconds=round(monotonic() - start, 6),
        dataset=source, training=coverage, donor_bank=donors))


def evaluate_run(repo, archive, output, fit_sha):
    start = monotonic()
    path, report = output / FIT_FILE, output / REPORT_FILE
    check(path.is_file() and not path.is_symlink() and not report.exists(), 'RACE_ANALOG_FROZEN_FILE')
    raw = path.read_bytes()
    check(sha256(raw).hexdigest() == fit_sha, 'RACE_ANALOG_FIT_SHA')
    fitted = json.loads(raw)
    check(all(fitted.get(key) == value for key, value in _contract().items())
          and fitted['code_commit'] == _commit(repo) and fitted['training']['common'] == 4565, 'RACE_ANALOG_FIT_CONTRACT')
    donors = _compile_bank(fitted['donor_bank'], fitted['training']['donors'])
    smaller = load_frozen(repo)
    wider, venues = frozen_source.load_frozen(repo)
    records, source = _development_archive(archive, day_range=EVAL_SOURCE)
    score = _evaluate(records, smaller, wider, venues, fitted['frozen_at'], donors)
    return write_private_json(report, dict(schema='DT_R1_RACE_ANALOG_DEVELOPMENT_V1',
        study=_contract(), scope='REUSED_DEVELOPMENT_ARCHIVE', code_commit=fitted['code_commit'],
        frozen_fit_sha256=fit_sha, frozen_at=fitted['frozen_at'], fit_seconds=fitted['fit_seconds'],
        training=fitted['training'], fit_dataset=fitted['dataset'],
        evaluation_query=list(EVAL_SOURCE), evaluation_period=list(EVAL_PERIOD),
        evaluation_dataset=source, evaluation=score, evaluation_seconds=round(monotonic() - start, 6),
        production_promoted=False, official_registration_and_precutoff_verified=False,
        complete_six_phase_labels_used=0, independent_future_races=0))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--score-fit-sha')
    args = parser.parse_args()
    repo, output = Path(__file__).resolve().parents[2], args.output.resolve()
    check(repo not in output.parents and output != repo and args.archive.name == 'keirin.db',
          'RACE_ANALOG_PRIVATE_OUTPUT_AND_PINNED_ARCHIVE')
    if args.score_fit_sha:
        result = evaluate_run(repo, args.archive, output, args.score_fit_sha)
    else:
        result = fit_run(repo, args.archive, output)
    print(json.dumps(dict(file=result.name, sha256=sha256(result.read_bytes()).hexdigest())), flush=True)


if __name__ == '__main__':
    main()
