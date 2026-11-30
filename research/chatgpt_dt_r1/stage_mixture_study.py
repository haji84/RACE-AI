"""Compare separate exacta-prefix and conditional-third mixtures within DT-R1."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from math import fsum, isfinite
from pathlib import Path
import signal
from time import monotonic

import numpy as np
from scipy.optimize import brentq

from scripts import keirin_dt_r1_future_shadow as frozen_source

from . import order_only_future_candidate
from .boosted_first_study import _features
from .data import PINNED_SOURCE_SHA256, SOURCE_COMMIT
from .frozen_followup import check
from .historical_replay import digest_file
from .history_mix_study import METRICS, PROPER_METRICS, RANK_METRICS, _score, exacta_marginal, mix_joint, paired_difference
from .joint_trifecta_tree_study import EXPECTED_COMMON, MAX_SECONDS, PERIODS, _control_law, _days, _development_archive, _eligible, _favorite
from .model import MODEL_ID
from .pipeline import _result_key, write_private_json
from .policy import digest


PREREGISTRATION = 7287746920
ARCHIVE_RANGE = ('2026-04-24', '2026-07-31')
ARMS = ('frozen_462', 'frozen_106', 'equal_known', 'stage_mixture')


def fit_weight(smaller, wider):
    """Fit one convex probability mixture by proper score on the fit period."""
    left, right = map(lambda v: np.asarray(v, dtype=float), (smaller, wider))
    check(left.ndim == 1 and left.shape == right.shape and left.size > 0 and
          all(np.isfinite(x).all() and np.all((x > 0.) & (x <= 1.)) for x in (left, right)),
          'STAGE_FIT_SUPPORT')
    difference = right - left

    def gradient(weight):
        return -float(np.mean(difference / (left + weight * difference)))

    if gradient(0.) >= 0.:
        return 0.
    if gradient(1.) <= 0.:
        return 1.
    return float(brentq(gradient, 0., 1.))


def mix_stages(smaller, wider, prefix_weight, third_weight):
    check(smaller and smaller.keys() == wider.keys() and
          all(len(ticket) == 3 and len(set(ticket)) == 3 for ticket in smaller) and
          all(isfinite(p) and p > 0. for law in (smaller, wider) for p in law.values()) and
          all(abs(fsum(law.values()) - 1.) < 1e-12 for law in (smaller, wider)) and
          0. <= prefix_weight <= 1. and 0. <= third_weight <= 1.,
          'STAGE_MIXTURE_SUPPORT')
    if prefix_weight == third_weight == 0.:
        return smaller.copy()
    if prefix_weight == third_weight == 1.:
        return wider.copy()
    small_prefix, wide_prefix = map(exacta_marginal, (smaller, wider))
    prefixes = {key: (1. - prefix_weight) * mass + prefix_weight * wide_prefix[key]
                for key, mass in small_prefix.items()}
    joint = {}
    for ticket, p_small in smaller.items():
        prefix = ticket[:2]
        third = (1. - third_weight) * p_small / small_prefix[prefix]
        third += third_weight * wider[ticket] / wide_prefix[prefix]
        joint[ticket] = prefixes[prefix] * third
    observed_prefix = exacta_marginal(joint)
    check(abs(fsum(joint.values()) - 1.) < 1e-12 and
          all(abs(observed_prefix[key] - mass) < 1e-12 for key, mass in prefixes.items()),
          'STAGE_EXACTA_MARGINAL_CHANGED')
    return joint


def trial_laws(smaller, wider, *, known_order, prefix_weight, third_weight):
    check(smaller.keys() == wider.keys(), 'STAGE_COMMON_TICKET_SUPPORT')
    return dict(frozen_462=wider, frozen_106=smaller,
                equal_known=mix_joint(smaller, wider, .5) if known_order else smaller,
                stage_mixture=mix_stages(smaller, wider, prefix_weight, third_weight) if known_order else smaller)


def _ordered(card):
    return bool(card['lines_known'] and card['lines_applicable'] and card['line_groups'])


def _shared_predictions(records, split, frozen, smaller, venues, as_of):
    for day, rows, masked, cards, history in _days(records, split):
        indices = [i for i, card in enumerate(cards) if _eligible(card)]
        wide = _features([masked[i] for i in indices], history, frozen, venues, as_of)
        distributions = {i: (_control_law(smaller, cards[i]), _control_law(frozen, extended))
                         for i, extended in zip(indices, wide, strict=True)}
        yield day, rows, cards, distributions


def _learn(records, frozen, smaller, venues, as_of):
    counts = Counter()
    prefix, third = [], []
    for _, rows, cards, distributions in _shared_predictions(records, 'calibrate', frozen, smaller, venues, as_of):
        counts.update(registered=len(rows), input_ready=len(distributions))
        for i, row in enumerate(rows):
            truth = _result_key(row)
            if truth is None or i not in distributions:
                continue
            counts['common'] += 1
            if not _ordered(cards[i]):
                continue
            small_law, wide_law = distributions[i]
            small_prefix = exacta_marginal(small_law)[truth[:2]]
            wide_prefix = exacta_marginal(wide_law)[truth[:2]]
            prefix.append((small_prefix, wide_prefix))
            third.append((small_law[truth] / small_prefix, wide_law[truth] / wide_prefix))
    check(counts['common'] == EXPECTED_COMMON['calibrate'] and len(prefix) >= 30, 'STAGE_FIT_DENOMINATOR')
    counts['published_order_fit'] = len(prefix)
    result = {}
    for name, pairs in (('prefix', prefix), ('third', third)):
        left, right = np.asarray(pairs).T
        weight = fit_weight(left, right)
        result[name] = dict(frozen_462_weight=weight, log_loss_106=-float(np.log(left).mean()),
                            log_loss_fit=-float(np.log((1. - weight) * left + weight * right).mean()))
    return dict(coverage=dict(counts), components=result)


def _first_error(selection, truth):
    for position, (predicted, official) in enumerate(zip(selection, truth, strict=True), start=1):
        if predicted != official:
            return f'wrong_place_{position}'
    return 'hit'


def _evaluate(records, period, frozen, smaller, venues, as_of, weights):
    totals = Counter()
    days = {}
    groups = defaultdict(lambda: {arm: Counter() for arm in ARMS})
    exacta_rule_hits = 0
    for day, rows, cards, shared in _shared_predictions(records, period, frozen, smaller, venues, as_of):
        predictions = {i: trial_laws(*pair, known_order=_ordered(cards[i]), **weights)
                       for i, pair in shared.items()}
        totals.update(registered=len(rows), common_input_ready=len(shared))
        daily = {arm: Counter() for arm in ARMS}
        for i, row in enumerate(rows):
            truth = _result_key(row)
            if truth is None:
                totals['result_held'] += 1
                continue
            if i not in predictions:
                totals['input_held'] += 1
                continue
            group = 'published_order' if _ordered(cards[i]) else 'order_unavailable'
            totals['common'] += 1
            race_laws = predictions[i]
            for arm, law in race_laws.items():
                scores = _score(law, truth)
                daily[arm].update(scores)
                daily[arm]['n'] += 1
                groups[group][arm].update(n=1, tri1=scores['tri1'], ex1=scores['ex1'])
                groups[group][arm][_first_error(_favorite(law), truth)] += 1
            points = race_laws['frozen_106']
            prefix = _favorite(exacta_marginal(points))
            exacta_rule_hits += _favorite({t: p for t, p in points.items() if t[:2] == prefix}) == truth
        if daily['stage_mixture']['n']:
            days[day.isoformat()] = daily
    n = totals['common']
    check(n == EXPECTED_COMMON[period] and n + totals['result_held'] + totals['input_held'] == totals['registered'],
          'STAGE_COMMON_DENOMINATOR')
    metrics = {}
    for arm in ARMS:
        score = sum((day[arm] for day in days.values()), Counter())
        check(score['n'] == n and all(group[arm]['n'] == sum(group[arm][key] for key in
              ('hit', 'wrong_place_1', 'wrong_place_2', 'wrong_place_3')) for group in groups.values()),
              'STAGE_PARTITION')
        metrics[arm] = dict(hits={key: score[key] for key in RANK_METRICS},
                            proper={key: score[key] / n for key in PROPER_METRICS})
    trial = metrics['stage_mixture']
    gates = dict(trifecta_one=trial['hits']['tri1'] > max(exacta_rule_hits, *(metrics[arm]['hits']['tri1']
                                                        for arm in ARMS[:-1])),
                 exacta_one=trial['hits']['ex1'] >= max(metrics[arm]['hits']['ex1'] for arm in ARMS[:2]),
                 proper=all(trial['proper'][key] <= metrics['frozen_106']['proper'][key] + 1e-12
                            for key in PROPER_METRICS))
    return dict(coverage=dict(totals), by_published_order=dict(groups), metrics=metrics,
                frozen_106_exacta_first_trifecta_one=exacta_rule_hits,
                paired_differences={arm: paired_difference(days, 'stage_mixture', arm, metrics=METRICS)
                                    for arm in ARMS[:-1]},
                gates=gates, gate_passed=all(gates.values()))


def run(repo, archive, output):
    started = monotonic()
    check(archive.name == 'keirin.db', 'STAGE_ARCHIVE_PATH')
    frozen, venues = frozen_source.load_frozen(repo)
    smaller = order_only_future_candidate.load_frozen(repo)
    records, audit = _development_archive(archive, day_range=ARCHIVE_RANGE)
    as_of = datetime.now(timezone.utc).isoformat()
    fit = _learn(records, frozen, smaller, venues, as_of)
    weights = {name + '_weight': item['frozen_462_weight'] for name, item in fit['components'].items()}
    artifact = dict(schema='dt-r1-exacta-and-third-mixture-research-v1', model_id=MODEL_ID, weights=weights,
                    dataset_sha256=audit['dataset_sha256'], known_order_only=True, archive_range=ARCHIVE_RANGE,
                    parents=dict(frozen_462=frozen_source.MODEL_SHA, frozen_106=order_only_future_candidate.MODEL_SHA),
                    fit_period=PERIODS['calibrate'], history_jst_days=7, preregistration=PREREGISTRATION)
    model_hash = digest(artifact)
    frozen_at = datetime.now(timezone.utc).isoformat()
    saved = write_private_json(output / 'fitted-model.json',
                               dict(artifact, model_sha256=model_hash, frozen_at=frozen_at))
    print(f'Frozen two mixture weights with {fit["coverage"]["published_order_fit"]} May races.', flush=True)
    development = {period: _evaluate(records, period, frozen, smaller, venues, as_of, weights)
                   for period in ('june', 'july')}
    return dict(schema='DT_R1_STAGE_MIXTURE_DEVELOPMENT_V1', source_commit=SOURCE_COMMIT,
                archive_sha256=PINNED_SOURCE_SHA256[archive.name], archive_query_rows=audit['query_rows'],
                code_sha256=digest_file(Path(__file__)), study=artifact, model_sha256=model_hash,
                frozen_file_sha256=digest_file(saved), frozen_at=frozen_at, fit=fit, development=development,
                continued=all(period['gate_passed'] for period in development.values()),
                official_registration_and_precutoff_verified=False, production_promoted=False,
                elapsed_seconds=round(monotonic() - started, 6))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('private_output', type=Path)
    args = parser.parse_args()
    signal.alarm(MAX_SECONDS)
    try:
        result = run(Path.cwd(), args.archive, args.private_output)
        write_private_json(args.private_output / 'aggregate.json', result)
    finally:
        signal.alarm(0)
    print({period: row['coverage'] for period, row in result['development'].items()}, flush=True)


if __name__ == '__main__':
    main()
