"""Compare one support-adaptive seven-day pool with fixed cold and history arms."""
import argparse
from collections import Counter
from datetime import datetime, timezone
from math import fsum, log
from pathlib import Path
import subprocess
from time import monotonic

from research.chatgpt_dt_r1 import boosted_first_study as base
from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256, SOURCE_COMMIT, load_archives
from research.chatgpt_dt_r1.frozen_followup import FeatureBuilder, OLD_DATASET, ROOT, check
from research.chatgpt_dt_r1.historical_replay import digest_file
from research.chatgpt_dt_r1.history_mix_study import (
    BOOTSTRAP_N, BOOTSTRAP_SEED, GRID, METRICS, PROPER_METRICS, RANK_METRICS, _score, mix_joint, paired_difference,
)
from research.chatgpt_dt_r1.pipeline import _result_key, write_private_json
from research.chatgpt_dt_r1.policy import digest
from scripts.keirin_dt_r1_future_shadow import MODEL_FILE_SHA, MODEL_SHA, load_frozen


PREREG_BASE = '324b834517dc604b356367fade154083613c7269'
PERIODS = dict(fit=('2026-03-01', '2026-05-31'), june=base.SPLITS['june'], july=base.SPLITS['july'])
EXPECTED = dict(fit=6857, june=2244, july=2393)
ARMS = ('cold', 'seven', 'constant', 'adaptive')


def _support(row):
    starters = {str(rider['car']) for rider in row['riders']}
    evidence = row['history_evidence']['rider_evidence']
    check(starters and starters == evidence.keys(), 'HISTORY_SUPPORT_ROSTER')
    counts = tuple(entry['numeric_finishes'] for entry in evidence.values())
    check(all(type(count) is int and count >= 0 for count in counts), 'HISTORY_SUPPORT_NUMERIC_COUNTS')
    return sum(count >= 2 for count in counts), len(starters)


def _alpha(support, endpoints):
    low, high = endpoints
    return low + support * (high - low)


def _select(rows):
    check(rows, 'HISTORY_SUPPORT_TRAIN_REQUIRED')
    scored = []
    for low in GRID:
        for high in GRID:
            if high < low:
                continue
            loss = fsum(-log(max(cold + _alpha(s, (low, high)) * (seven - cold), 1e-300))
                        for s, cold, seven in rows) / len(rows)
            scored.append((loss, low, high))
    return min(scored), min(cell for cell in scored if cell[1] == cell[2])


def _paired_races(records, phase, frozen, venues, at):
    for day, rows, prior_days in base.week_groups(records, *PERIODS[phase]):
        eligible = [(row, truth) for row in rows if (truth := _result_key(row)) is not None]
        if not eligible:
            continue
        targets, truths = zip(*eligible, strict=True)
        recent = FeatureBuilder()
        for _, prior in prior_days:
            recent.update_day(prior)
        cold_rows = base._features(targets, FeatureBuilder(), frozen, venues, at)
        seven_rows = base._features(targets, recent, frozen, venues, at)
        for cold, seven, truth in zip(cold_rows, seven_rows, truths, strict=True):
            yield day.isoformat(), _support(seven), base._joint(frozen, cold), base._joint(frozen, seven), truth


def _coverage(counts, eligible, starters):
    counts['races'] += 1
    counts['starters'] += starters
    counts['starters_with_support'] += eligible
    bucket = 'zero' if eligible == 0 else 'all' if eligible == starters else 'partial'
    counts[f'races_with_{bucket}_support'] += 1


def _evaluate(records, phase, frozen, venues, at, adaptive, constant):
    days, coverage = {}, Counter()
    for day, (eligible, starters), cold, seven, truth in _paired_races(records, phase, frozen, venues, at):
        _coverage(coverage, eligible, starters)
        counts = days.setdefault(day, {arm: Counter(n=0) for arm in ARMS})
        for arm, law in (('cold', cold), ('seven', seven),
                         ('constant', mix_joint(cold, seven, constant)),
                         ('adaptive', mix_joint(cold, seven, _alpha(eligible / starters, adaptive)))):
            counts[arm].update(n=1)
            counts[arm].update(_score(law, truth))
    totals = {arm: sum((day[arm] for day in days.values()), Counter()) for arm in ARMS}
    n = EXPECTED[phase]
    check(all(counts['n'] == n for counts in totals.values()), 'HISTORY_SUPPORT_COMMON_EVALUATION')
    check((totals['seven']['tri1'], totals['seven']['ex1']) == ((223, 516) if phase == 'june' else (252, 522)),
          'HISTORY_SUPPORT_FROZEN_COUNTS')
    metrics = {arm: dict(n=n, hits={key: int(counts[key]) for key in RANK_METRICS},
                        proper={key: counts[key] / n for key in PROPER_METRICS}) for arm, counts in totals.items()}
    differences = {other: paired_difference(days, 'adaptive', other, metrics=METRICS)
                   for other in ('cold', 'seven', 'constant')}
    seven = differences['seven']
    passed = (seven['tri1']['delta'] > 0 and differences['constant']['tri1']['delta'] > 0 and
              seven['ex1']['delta'] >= 0 and seven['tri_log_loss']['delta'] <= 0 and seven['tri_brier']['delta'] <= 0)
    return dict(metrics=metrics, adaptive_differences=differences, gate_passed=passed, coverage=dict(coverage))


def run(paths, private):
    started = monotonic()
    at = datetime.now(timezone.utc).isoformat()
    spec = dict(preregistered_main=PREREG_BASE, periods=PERIODS, common_races=EXPECTED, grid=GRID,
        history_days=7, support_min_numeric_finishes=2,
        pool='alpha = (1-s)*low + s*high; exacta is trifecta marginal',
        fit='March–May: minimize mean joint trifecta log loss; lexicographic low, high ties; low <= high',
        constant_fit='same fit rows and objective with low == high',
        gate='in each evaluation month, improve trifecta top1 versus seven and fitted constant; '
             'do not worsen exacta top1 or trifecta Log Loss and Brier versus seven',
        bootstrap=dict(unit='paired_jst_day', samples=BOOTSTRAP_N, seed=BOOTSTRAP_SEED),
        official_identity_authenticated=False, pre_cutoff_time_verified=False, august_onward_used=False)
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    code_sha = digest_file(Path(__file__))
    write_private_json(private / 'contract.json', dict(specification=spec, specification_sha256=digest(spec),
        code_sha256=code_sha, checkout_commit=revision, started_at=at))
    records, audit = load_archives(paths)
    check({path.name for path in paths} == PINNED_SOURCE_SHA256.keys() and
          audit['dataset_sha256'] == OLD_DATASET, 'HISTORY_SUPPORT_PINNED_ARCHIVE')
    records = [record for record in records if record['day'] <= PERIODS['july'][1]]
    frozen, venues = load_frozen(ROOT.parents[1])
    check(frozen is not None, 'HISTORY_SUPPORT_FROZEN_MODEL')
    train_rows, coverage = [], Counter()
    for _, (eligible, starters), cold, seven, truth in _paired_races(records, 'fit', frozen, venues, at):
        _coverage(coverage, eligible, starters)
        check(cold.keys() == seven.keys() and cold[truth] > 0 and seven[truth] > 0, 'HISTORY_SUPPORT_JOINT_FIT')
        train_rows.append((eligible / starters, cold[truth], seven[truth]))
    check(len(train_rows) == EXPECTED['fit'], 'HISTORY_SUPPORT_COMMON_FIT')
    adaptive, constant = _select(train_rows)
    selection = dict(adaptive=dict(loss=adaptive[0], endpoints=adaptive[1:]),
        constant=dict(loss=constant[0], endpoints=constant[1:]), selected_at=datetime.now(timezone.utc).isoformat())
    write_private_json(private / 'frozen_selection.json', selection)
    print('FROZEN_HISTORY_SUPPORT_MIX', len(train_rows), adaptive[1:], constant[1:], flush=True)
    reports = {phase: _evaluate(records, phase, frozen, venues, at, adaptive[1:], constant[1])
               for phase in ('june', 'july')}
    distinct_endpoints = adaptive[1] != adaptive[2]
    return dict(schema='DT_R1_HISTORY_SUPPORT_MIX_STUDY_V1', scope='ARCHIVED_DEVELOPMENTAL', specification=spec,
        specification_sha256=digest(spec), code_sha256=code_sha, checkout_commit=revision,
        source=dict(commit=SOURCE_COMMIT, files=PINNED_SOURCE_SHA256, dataset_sha256=OLD_DATASET),
        model_sha256=MODEL_SHA, model_file_sha256=MODEL_FILE_SHA, selection_sha256=digest(selection),
        selection=selection, fit_coverage=dict(coverage), distinct_adaptive_endpoints=distinct_endpoints,
        gate_passed=distinct_endpoints and all(row['gate_passed'] for row in reports.values()), periods=reports,
        elapsed_seconds=round(monotonic() - started, 3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('private', type=Path)
    parser.add_argument('archives', type=Path, nargs=2)
    args = parser.parse_args()
    private = args.private.resolve()
    check(private.is_dir() and not any(private.iterdir()) and not private.stat().st_mode & 0o077 and
          not any((path / '.git').exists() for path in (private, *private.parents)), 'PRIVATE_WORKSPACE_REQUIRED')
    write_private_json(private / 'aggregate.json', run(args.archives, private))


if __name__ == '__main__':
    main()
