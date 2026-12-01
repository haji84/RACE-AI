"""Refit paired DT-R1 models and replay the effect of recovered training lineups."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
from hashlib import file_digest
from itertools import groupby, permutations
import json
from math import fsum, log
import os
from pathlib import Path
import subprocess
from time import monotonic


REPLAY_REVISION = 'ce970cbfc678fab6c7e14d17daea0c2b5e1b62d2'
RECOVERED_SHA = '7d24761b1dce587a597cabbf29e6cac3ae1a7eb232e425def074bd919d5ee807'
OUTCOME_SHA = '0b490270271d1ea8314d8dec5642d18eaaab86c91fe2ba2d05b3adce2ddc1dbc'
FIT_START, CALIBRATION_START = '2026-01-01', '2026-09-21'
SCORE_START, SCORE_END = '2026-10-01', '2026-11-22'
ARMS = ('official_frozen', 'refit_control', 'refit_recovered')
POINTS = {'3t': (1, 2, 4, 9, 12), '2t': (1, 2)}
LINE_FIELDS = frozenset({
    'line_groups', 'line_status', 'lines_known', 'published_line_groups',
    'line_archive_sha256', 'pre_cutoff_authenticated', 'input_sha256',
})


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(path):
    with path.open('rb') as source:
        return file_digest(source, 'sha256').hexdigest()


def records(path, opener=open):
    with opener(path, 'rt', encoding='utf-8') as stream:
        yield from map(json.loads, stream)


def only_line_changed(base, replacement):
    keep = lambda row: {key: value for key, value in row.items() if key not in LINE_FIELDS and key != 'riders'}
    riders = lambda row: [{key: value for key, value in rider.items() if key != 'published_line_role'}
                          for rider in row['riders']]
    return keep(base) == keep(replacement) and riders(base) == riders(replacement)


def market_scores(law, paid, points, cars):
    probabilities = {tuple(order): probability for order, probability in law}
    require(len(law) == len(probabilities) and probabilities.keys() == set(permutations(cars, len(next(iter(paid))))),
            'Incomplete ordered forecast distribution')
    require(all(0. < p <= 1. for p in probabilities.values()) and abs(fsum(probabilities.values()) - 1.) < 1e-9,
            'Invalid probability mass')
    require(paid <= probabilities.keys(), 'Winning payout outside forecast support')
    ordered = sorted(probabilities, key=lambda order: (-probabilities[order], order))
    mass = fsum(probabilities[order] for order in paid)
    scores = {f'hit{k}': int(any(order in paid for order in ordered[:k])) for k in points}
    scores.update(n=1, log_loss=-log(mass), brier_n=int(len(paid) == 1),
                  brier_sum=1. - 2. * mass + fsum(p*p for p in probabilities.values()) if len(paid) == 1 else 0.)
    if len(points) > 2:
        wins = Counter()
        for order, probability in probabilities.items():
            wins[order[0]] += probability
        winners = {order[0] for order in paid}
        scores['winner_hit'] = int(min(wins, key=lambda car: (-wins[car], car)) in winners)
        scores['winner_log_loss'] = -log(fsum(wins[car] for car in winners))
    return scores


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def source_features(rows, venues, at):
    from research.chatgpt_dt_r1.frozen_followup import augment_abilities, augment_agari, augment_features

    return augment_abilities(augment_agari(augment_features(
        rows, venue_store=venues, as_of=at, allow_current_geometry_assumption=True)))


def build_training(archive, replacements, venues, at):
    from research.chatgpt_dt_r1.frozen_followup import FeatureBuilder, blind_target
    from research.chatgpt_dt_r1.pipeline import _available_features, _result_key

    builder = FeatureBuilder()
    training, calibration, amended = [], [], {}
    recovered_without_labels = 0
    admitted = set()
    for day, group in groupby(archive, key=lambda row: row['day']):
        if day >= SCORE_START:
            break
        originals = list(group)
        if day >= FIT_START:
            cards = [blind_target(row) for row in originals]
            changed = []
            for card in cards:
                replacement = replacements.get(card['race_id'])
                if replacement is not None:
                    require(day < CALIBRATION_START and card['line_status'] == 'MISSING'
                            and replacement['lines_known'] and replacement['line_status'] == 'KNOWN'
                            and replacement['pre_cutoff_authenticated'] is False
                            and only_line_changed(card, replacement), 'Invalid archived line-only replacement')
                    changed.append(blind_target(replacement))
                    admitted.add(card['race_id'])
            featured = source_features([builder.transform(card) for card in cards + changed], venues, at)
            targets = training if day < CALIBRATION_START else calibration
            n = len(cards)
            labels = {row['race_id']: _result_key(row) for row in originals}
            by_id = {row['race_id']: row for row in originals}
            for row in featured[:n]:
                truth = labels[row['race_id']]
                original = by_id[row['race_id']]
                if _available_features(row) and truth is not None:
                    targets.append({**row, 'top3': list(truth), 'finish': original['finish']})
            for row in featured[n:]:
                truth = labels[row['race_id']]
                if truth is None:
                    recovered_without_labels += 1
                else:
                    require(_available_features(row), 'Recovered card lost feature support')
                    amended[row['race_id']] = {**row, 'top3': list(truth), 'finish': by_id[row['race_id']]['finish']}
        # The live history builder stores previous observed results, independent of published lineup.
        builder.update_day(originals)
    require(admitted == replacements.keys() and len(amended) + recovered_without_labels == len(replacements)
            and amended.keys() <= {row['race_id'] for row in training}, 'Recovered training coverage mismatch')
    return training, calibration, amended, builder, recovered_without_labels


def fit_models(private, training, calibration, amended, official):
    from research.chatgpt_dt_r1.model import fit_ranker, fit_temperature
    from research.chatgpt_dt_r1.pipeline import write_private_json

    models, receipts = {'official_frozen': official}, {}
    for arm in ARMS[1:]:
        started = monotonic()
        rows = training if arm == 'refit_control' else [amended.get(row['race_id'], row) for row in training]
        fitted = fit_ranker(rows, before=CALIBRATION_START, ridge=official.fit_meta['ridge'],
                            use_pairs=official.fit_meta['use_pairs'], max_iter=160,
                            feature_mask=official.fit_meta['feature_mask'])
        model = fit_temperature(fitted, calibration, start_day=CALIBRATION_START, end_day='2026-09-30')
        meta = model.fit_meta
        require(meta['training_races'] == len(training) and tuple(model.feature_names) == tuple(official.feature_names),
                'Paired training cohort or official feature schema changed')
        path = private / f'{arm}.model.private.json'
        write_private_json(path, model.to_dict())
        receipts[arm] = {
            'file_sha256': sha(path), 'model_sha256': model.to_dict()['model_sha256'], 'model_temperature': model.temperature,
            **{key: meta[key] for key in ('training_fingerprint', 'training_races', 'training_first_day', 'training_last_day',
                                         'iterations', 'optimizer_converged', 'optimizer_message', 'objective',
                                         'temperature_calibration')},
            'runtime_seconds': round(monotonic() - started, 3),
        }
        models[arm] = model
        print(f'FIT {arm} races={len(training)} iterations={meta["iterations"]} seconds={receipts[arm]["runtime_seconds"]}',
              flush=True)
    require(receipts['refit_control']['training_fingerprint'] != receipts['refit_recovered']['training_fingerprint'],
            'Recovery had no effect on fitting input')
    return models, receipts


def freeze_forecasts(path, archive, builder, models, venues, at):
    from research.chatgpt_dt_r1.frozen_followup import blind_target

    n = 0
    with path.open('xb') as raw:
        with gzip.GzipFile(fileobj=raw, mode='wb', compresslevel=1, mtime=0) as stream:
            target = (row for row in archive if SCORE_START <= row['day'] <= SCORE_END)
            for _, group in groupby(target, key=lambda row: row['day']):
                originals = list(group)
                featured = source_features([builder.transform(blind_target(r)) for r in originals], venues, at)
                for row in featured:
                    require(row['feature_status'] == 'READY', 'Unsupported scoring card')
                    forecasts = {}
                    for name, model in models.items():
                        law = model.distribution(row)
                        forecasts[name] = {market: [[t['cars'], t['probability']] for t in law[key]]
                                           for market, key in [('3t', 'trifectas'), ('2t', 'exactas')]}
                    record = {'race_id': row['race_id'], 'day': row['day'], 'cars': [r['car'] for r in row['riders']],
                              'feature_sha256': row['feature_input_sha256'], 'forecasts': forecasts}
                    stream.write(json.dumps(record, separators=(',', ':'), allow_nan=False).encode() + b'\n')
                    n += 1
                builder.update_day(originals)
        raw.flush()
        os.fsync(raw.fileno())
    require(n == 3508, 'Scoring archive coverage changed')
    return n


def settle(forecasts, outcome_path, forecast_pin):
    from research.chatgpt_dt_r1.history_mix_study import paired_difference

    require(sha(outcome_path) == OUTCOME_SHA and sha(forecasts) == forecast_pin, 'Frozen forecast or result SHA mismatch')
    results = {row['race_id']: row for row in records(outcome_path)}
    days = {market: defaultdict(lambda: {arm: Counter() for arm in ARMS}) for market in POINTS}
    held = {market: Counter() for market in POINTS}
    multiple = Counter()
    seen = set()
    for row in records(forecasts, gzip.open):
        rid, day, cars = row['race_id'], row['day'], row['cars']
        require(rid not in seen and rid in results, 'Duplicate or missing result')
        seen.add(rid)
        outcome = results[rid]
        require(day == outcome['date'] and set(cars) == set(map(int, outcome['placements'])), 'Result card changed')
        for market, points in POINTS.items():
            state = outcome['market_status'][market]
            if state != 'VALID':
                held[market][state] += 1
                continue
            paid = {tuple(map(int, ticket.split('-'))) for ticket in outcome['payouts'][market]}
            require(paid and all(len(order) == len(set(order)) == int(market[0]) and
                                 not set(order).intersection(outcome['refund_cars']) for order in paid),
                    'Invalid official payout combination')
            multiple[market] += int(len(paid) > 1)
            for arm in ARMS:
                days[market][day][arm].update(market_scores(row['forecasts'][arm][market], paid, points, cars))
    require(seen == results.keys() and len(seen) == 3508, 'Frozen result intersection changed')
    score = {}
    for market, points in POINTS.items():
        counts = days[market]
        total = {arm: sum((day[arm] for day in counts.values()), Counter()) for arm in ARMS}
        require(all(t['n'] == 3503 for t in total.values()), 'Missing scored denominator')
        metrics = tuple(f'hit{k}' for k in points) + ('log_loss',)
        if market == '3t':
            metrics += ('winner_hit', 'winner_log_loss')
        score[market] = {
            'paid_orders_multiple': multiple[market], 'holds': held[market],
            'arms': {arm: {**{k: v for k, v in t.items() if k != 'brier_sum' and not k.endswith('log_loss')},
                           **{k: v / t['n'] for k, v in t.items() if k.endswith('log_loss')},
                           'brier_unique_paid_order': t['brier_sum'] / t['brier_n']}
                     for arm, t in total.items()},
            'versus_refit_control': paired_difference(counts, 'refit_recovered', 'refit_control', metrics=metrics),
            'versus_official_frozen': paired_difference(counts, 'refit_recovered', 'official_frozen', metrics=metrics),
        }
    return score


def run(private, recovery, results, archives):
    from research.chatgpt_dt_r1.data import load_archives
    from research.chatgpt_dt_r1.frozen_followup import GEOMETRY, MODELS, OLD_DATASET, ROOT, VenueStore
    from research.chatgpt_dt_r1.historical_replay import MODEL_FILE_SHA
    from research.chatgpt_dt_r1.model import RankModel
    from research.chatgpt_dt_r1.pipeline import write_private_json

    started, at = monotonic(), timestamp()
    require(subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip() == REPLAY_REVISION,
            'Run from pinned official DT-R1 code checkout')
    reference_path, reference_sha = MODELS['five_abilities']
    require(sha(ROOT / reference_path) == MODEL_FILE_SHA and sha(recovery) == RECOVERED_SHA, 'Pinned study input changed')
    official = RankModel.from_dict(json.loads((ROOT / reference_path).read_text()))
    require(official.to_dict()['model_sha256'] == reference_sha, 'Official model hash changed')
    geometry = ROOT / 'fixtures' / 'venue_geometry.json'
    require(sha(geometry) == GEOMETRY, 'Pinned venue geometry changed')
    contract = {
        'schema': 'DT_R1_RECOVERED_LINE_REFIT_CONTRACT_V1', 'registered_at': at, 'replay_revision': REPLAY_REVISION,
        'study_code_sha256': sha(Path(__file__)), 'candidate_count': 1, 'official_reference_sha256': reference_sha,
        'geometry_sha256': GEOMETRY, 'input_archive_sha256': OLD_DATASET, 'recovered_cards_sha256': RECOVERED_SHA,
        'result_file_sha256': OUTCOME_SHA, 'fit': [FIT_START, '2026-09-20'],
        'calibration': [CALIBRATION_START, '2026-09-30'], 'evaluation': [SCORE_START, SCORE_END],
        'primary': 'trifecta hit@1', 'scope': 'retrospective_previously_evaluated_dates',
        'comparison': 'same training races and settings, same calibration and evaluation cards, training line inputs alone change',
        'gate': 'Hit@1 95% paired day-bootstrap lower bound above zero, Hit@4 and exacta Hit@2 no decrease, trifecta log loss no increase',
        'odds_used': False, 'pre_cutoff_source_authenticated': False, 'timing_estimate_seconds': [180, 480],
    }
    write_private_json(private / 'contract.json', contract)
    venues = VenueStore.from_records(json.loads(geometry.read_text()))
    archive, audit = load_archives(archives)
    require(audit['dataset_sha256'] == OLD_DATASET and len(archive) == 30713, 'Archive SHA or coverage changed')
    recovered = list(records(recovery))
    replacements = {row['race_id']: row for row in recovered}
    require(len(recovered) == len(replacements) == 1345, 'Recovery denominator changed')
    training, calibration, amended, builder, without = build_training(archive, replacements, venues, at)
    print(f'PREPARED fit={len(training)} recovered={len(amended)} calibration={len(calibration)}', flush=True)
    models, receipts = fit_models(private, training, calibration, amended, official)
    training_info = {'races': len(training), 'calibration_races': len(calibration),
                     'recovered_admitted': len(amended), 'recovered_without_usable_finish': without}
    del training, calibration, amended, recovered, replacements
    projections = private / 'forecasts.private.jsonl.gz'
    n = freeze_forecasts(projections, archive, builder, models, venues, at)
    projection_sha = sha(projections)
    freeze = {'rows': n, 'sha256': projection_sha, 'frozen_at': timestamp(),
              'models': {arm: model.to_dict()['model_sha256'] for arm, model in models.items()}}
    write_private_json(private / 'forecast-freeze.json', freeze)
    print(f'FROZEN {n} {projection_sha}', flush=True)
    score = settle(projections, results, projection_sha)
    tri, ex = (score[market]['versus_refit_control'] for market in ('3t', '2t'))
    passed = (tri['hit1']['ci95'][0] > 0. and tri['hit4']['delta'] >= 0.
              and ex['hit2']['delta'] >= 0. and tri['log_loss']['delta'] <= 0.)
    write_private_json(private / 'aggregate.json', {
        'schema': 'DT_R1_RECOVERED_LINE_REFIT_V1', 'contract': contract, 'contract_sha256': sha(private / 'contract.json'),
        'training': training_info, 'fits': receipts, 'forecast_freeze': freeze, 'score': score,
        'eligible_for_prospective_validation': passed, 'production_promoted': False,
        'runtime_seconds': round(monotonic() - started, 3),
    })
    print(f'SCORED 3503 gate={passed}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('private', type=Path)
    parser.add_argument('recovery', type=Path)
    parser.add_argument('results', type=Path)
    parser.add_argument('archives', type=Path, nargs=2)
    args = parser.parse_args()
    private = args.private.resolve()
    os.umask(0o077)
    require(private.is_dir() and not any(private.iterdir()) and not private.stat().st_mode & 0o077 and
            not any((parent / '.git').exists() for parent in (private, *private.parents)), 'Unsafe private runner path')
    run(private, args.recovery, args.results, args.archives)


if __name__ == '__main__':
    main()
