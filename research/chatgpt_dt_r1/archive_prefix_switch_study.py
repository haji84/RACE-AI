"""Discover one conditional top-one rule while preserving the frozen DT-R1 top two."""

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
from math import fsum, log
from pathlib import Path
from time import monotonic
from typing import NamedTuple

import numpy as np

from research.chatgpt_dt_r1.archive_line_order_only_study import build_history, mask_roles
from research.chatgpt_dt_r1.archive_order_history_extension import file_sha
from research.chatgpt_dt_r1.archive_order_prefix_rule_study import rules
from research.chatgpt_dt_r1.boosted_first_study import week_groups
from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256, load_archives
from research.chatgpt_dt_r1.frozen_followup import blind_target, check
from research.chatgpt_dt_r1.history_mix_study import paired_difference
from research.chatgpt_dt_r1.order_only_future_candidate import MODEL_SHA, load_frozen
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json


PERIODS = {'discovery': ('2026-02-01', '2026-03-31'), 'selection': ('2026-04-01', '2026-04-30'),
           'evaluation': ('2026-05-01', '2026-05-31')}
QUANTILES = (.125, .25, .375, .5, .625, .75, .875)
SIGNALS = ('pair_advantage', 'joint_ratio', 'pair_concentration', 'normalized_pair_entropy',
           'alternate_conditional_third', 'direct_conditional_third', 'alternate_conditional_gap',
           'field_size')
MIN_DISCOVERY_SWITCHES = 25
MIN_HELD_SWITCHES = 10
SHORTLIST_SIZE = 2
DIRECT = 'joint_top_one'
EXACTA_FIRST = 'exacta_first_top_one'
CANDIDATE = 'conditional_switch'


@dataclass(frozen=True)
class SwitchRule:
    feature: str
    threshold: float
    switch_above: bool

    def applies(self, value):
        return value >= self.threshold if self.switch_above else value < self.threshold


class Choice(NamedTuple):
    top_two: tuple[tuple[int, ...], tuple[int, ...]]
    alternate: tuple[int, ...]
    exacta: tuple[int, ...]
    probabilities: tuple[float, float]
    signals: dict[str, float]

    @property
    def eligible(self):
        return self.top_two[1] == self.alternate

    def first(self, rule=None):
        if rule is not None and self.eligible and rule.applies(self.signals[rule.feature]):
            return self.alternate
        return self.top_two[0]


class ScoredChoice(NamedTuple):
    choice: Choice
    truth: tuple[int, ...]

    @property
    def gain_from_switch(self):
        return int(self.choice.alternate == self.truth) - int(self.choice.first() == self.truth)


def prediction_choice(distribution):
    direct, alternate, exacta = rules(distribution)
    triples = {tuple(ticket['cars']): ticket['probability'] for ticket in distribution['trifectas']}
    pairs = {tuple(ticket['cars']): ticket['probability'] for ticket in distribution['exactas']}
    second = min((ticket for ticket in triples if ticket != direct), key=lambda t: (-triples[t], t))
    direct_mass, alternate_mass = triples[direct], triples[alternate]
    pair_direct, pair_alternate = pairs[direct[:2]], pairs[alternate[:2]]
    backup_mass = max((mass for ticket, mass in triples.items()
                       if ticket[:2] == exacta and ticket != alternate), default=0.)
    check(min(direct_mass, pair_direct, pair_alternate) > 0., 'PREFIX_SWITCH_POSITIVE_MASS')
    signals = dict(pair_advantage=pair_alternate - pair_direct, joint_ratio=alternate_mass / direct_mass,
                   pair_concentration=pair_alternate + pair_direct,
                   normalized_pair_entropy=fsum(-p * log(p) for p in pairs.values() if p) / log(len(pairs)),
                   alternate_conditional_third=alternate_mass / pair_alternate,
                   direct_conditional_third=direct_mass / pair_direct,
                   alternate_conditional_gap=(alternate_mass - backup_mass) / pair_alternate,
                   field_size=float(len({car for order in pairs for car in order})))
    return Choice((direct, second), alternate, exacta, (direct_mass, alternate_mass), signals)


def discover(observations):
    eligible = [row for row in observations if row.choice.eligible]
    if len(eligible) < MIN_DISCOVERY_SWITCHES:
        return [], 0
    candidates = []
    tested = 0
    for feature in SIGNALS:
        values = [row.choice.signals[feature] for row in eligible]
        for threshold in sorted(set(np.quantile(values, QUANTILES))):
            for greater in (True, False):
                rule = SwitchRule(feature, float(threshold), greater)
                changed = [row for row, value in zip(eligible, values, strict=True) if rule.applies(value)]
                gain = sum(row.gain_from_switch for row in changed)
                tested += 1
                if len(changed) >= MIN_DISCOVERY_SWITCHES and gain > 0:
                    candidates.append((rule, gain, len(changed)))
    candidates.sort(key=lambda item: (-item[1], item[2], SIGNALS.index(item[0].feature),
                                      item[0].threshold, not item[0].switch_above))
    best_by_feature = {}
    for item in candidates:
        best_by_feature.setdefault(item[0].feature, item)
    return list(best_by_feature.values())[:SHORTLIST_SIZE], tested


def _score_day(samples, rule):
    hits = {name: [] for name in (DIRECT, EXACTA_FIRST, CANDIDATE)}
    brier = {name: [] for name in hits}
    switched = 0
    for sample in samples:
        choice, truth = sample
        first = choice.first(rule)
        switched += first != choice.first()
        for name, ticket, probability in (
            (DIRECT, choice.first(), choice.probabilities[0]),
            (EXACTA_FIRST, choice.alternate, choice.probabilities[1]),
            (CANDIDATE, first, choice.probabilities[int(first != choice.first())]),
        ):
            hit = int(ticket == truth)
            hits[name].append(hit)
            brier[name].append((probability - hit) ** 2)
    scores = {name: Counter(n=len(samples), tri1=sum(hits[name]), ticket_brier=fsum(brier[name]))
              for name in hits}
    return scores, switched


def compare(days, coverage, rule):
    daily = {}
    switched = 0
    samples = [row for observations in days.values() for row in observations]
    for day, observations in days.items():
        daily[day], count = _score_day(observations, rule)
        switched += count
    totals = {name: sum((row[name] for row in daily.values()), Counter())
              for name in (DIRECT, EXACTA_FIRST, CANDIDATE)}
    n = coverage['common']
    check(n > 0 and all(row['n'] == n for row in totals.values()), 'PREFIX_SWITCH_COMMON_DENOMINATOR')
    scores = {name: dict(trifecta1=counts['tri1'], selected_ticket_brier=counts['ticket_brier'] / n)
              for name, counts in totals.items()}
    beats_controls = all(scores[CANDIDATE]['trifecta1'] > scores[name]['trifecta1'] and
                         scores[CANDIDATE]['selected_ticket_brier'] <= scores[name]['selected_ticket_brier']
                         for name in (DIRECT, EXACTA_FIRST))
    return dict(coverage=coverage, scores=scores, switched=switched,
                eligible_switches=sum(row.choice.eligible for row in samples),
                fixed_trifecta2=sum(row.truth in row.choice.top_two for row in samples),
                fixed_exacta1=sum(row.truth[:2] == row.choice.exacta for row in samples),
                paired=dict(vs_direct=paired_difference(daily, CANDIDATE, DIRECT, metrics=('tri1',)),
                            vs_exacta_first=paired_difference(daily, CANDIDATE, EXACTA_FIRST, metrics=('tri1',))),
                gate_passed=switched >= MIN_HELD_SWITCHES and beats_controls)


def study(load_period):
    train, coverage = load_period('discovery')
    shortlist, searched = discover(row for rows in train.values() for row in rows)
    report = dict(state='STOP_DISCOVERY_GATE', selected_for_independent_validation=False,
                  discovery=coverage, thresholds_tested=searched,
                  shortlist=[dict(rule=asdict(rule), gain=gain, switches=count) for rule, gain, count in shortlist])
    if not shortlist:
        return report

    selection, coverage = load_period('selection')
    compared = [(rule, compare(selection, coverage, rule)) for rule, _, _ in shortlist]
    report.update(state='STOP_SELECTION_GATE',
                  selection=[dict(rule=asdict(rule), **result) for rule, result in compared])
    passing = [(rule, result) for rule, result in compared if result['gate_passed']]
    if not passing:
        return report

    rule, _ = max(passing, key=lambda item: (item[1]['scores'][CANDIDATE]['trifecta1'],
                                             -item[1]['scores'][CANDIDATE]['selected_ticket_brier'],
                                             -item[1]['switched']))
    days, coverage = load_period('evaluation')
    evaluation = compare(days, coverage, rule)
    report.update(state='READY_FOR_INDEPENDENT_VALIDATION' if evaluation['gate_passed'] else 'STOP_EVALUATION_GATE',
                  selected_rule=asdict(rule), evaluation=evaluation,
                  selected_for_independent_validation=evaluation['gate_passed'])
    return report


def archive_period(records, model, phase):
    days, coverage = {}, Counter()
    for day, raw_rows, past in week_groups(records, *PERIODS[phase]):
        builder = build_history(past)
        predicted = []
        for raw in raw_rows:
            card = builder.transform(blind_target(mask_roles(raw)))
            choice = prediction_choice(model.distribution(card)) if card['feature_status'] == 'READY' else None
            predicted.append(choice)
        scored = []
        for raw, choice in zip(raw_rows, predicted, strict=True):
            coverage['registered'] += 1
            truth = _result_key(raw)
            if truth is None or choice is None:
                coverage['result_held' if truth is None else 'input_held'] += 1
                continue
            coverage['common'] += 1
            scored.append(ScoredChoice(choice, truth))
        if scored:
            days[day.isoformat()] = scored
    check(coverage['registered'] == coverage['common'] + coverage['result_held'] + coverage['input_held'],
          'PREFIX_SWITCH_MATCHED_REGISTRY')
    return days, dict(coverage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('private_output', type=Path)
    args = parser.parse_args()
    started = monotonic()
    output = args.private_output.resolve()
    check(output.is_dir() and not any(output.iterdir()) and not output.stat().st_mode & 0o077 and
          not any((path / '.git').exists() for path in (output, *output.parents)), 'PRIVATE_WORKSPACE_REQUIRED')
    records, audit = load_archives((args.archive,))
    model = load_frozen(Path.cwd())
    report = study(lambda phase: archive_period(records, model, phase))
    result = dict(schema='DT_R1_ARCHIVE_PREFIX_SWITCH_STUDY_V1', code_sha256=file_sha(Path(__file__)),
                  frozen_model_sha256=MODEL_SHA, archive_sha256=PINNED_SOURCE_SHA256[args.archive.name],
                  dataset_sha256=audit['dataset_sha256'], preregistered_issue_comment=7263956122,
                  scope='RETROSPECTIVE_DEVELOPMENT_REUSED', periods=PERIODS, history_days=7,
                  quantiles=QUANTILES, signals=SIGNALS, min_discovery_switches=MIN_DISCOVERY_SWITCHES,
                  min_held_switches=MIN_HELD_SWITCHES, pre_cutoff_authenticated=False,
                  probabilities_identical=True, top_two_and_larger_candidate_sets_identical=True,
                  production_promoted=False, elapsed_seconds=round(monotonic()-started, 3), **report)
    write_private_json(output / 'aggregate.json', result)
    print(result['state'], result['thresholds_tested'], result['discovery'], flush=True)


if __name__ == '__main__':
    main()
