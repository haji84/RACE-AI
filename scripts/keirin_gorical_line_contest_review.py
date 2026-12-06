"""Review the completed registered contest study from pinned forecasts and outcomes."""

from argparse import ArgumentParser
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai import keirin_official_run_history as codec
from race_ai.gorical import line_contest_study as study, line_hold_archive as keeper
from race_ai.gorical import line_hold_outcomes as outcomes, score_privacy
from race_ai.gorical.line_contest_qualification import evaluate_contest_pairs
from research.chatgpt_dt_r1 import line_hold_public_score as public_results
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, checked_sha, digest
from scripts import keirin_gorical_line_hold_reconcile as recovery
from scripts.keirin_gorical import _require_protected_replay, _seal_metrics_report
from scripts.keirin_gorical_line_hold_prospective_outcomes import _PUBLIC_FIELDS, _owner_key
from scripts.keirin_gorical_line_hold_result_plan import reconciliation_candidates


WORKFLOW = '.github/workflows/keirin-gorical-score.yml'
JOB = 'contest-study-review'
SCHEMA = 'GORICAL_PROSPECTIVE_CONTEST_PERIOD_REVIEW_V1'
ERROR = 'GORICAL_CONTEST_PERIOD'


def _need(condition, reason):
    if not condition:
        raise ValueError(f'{ERROR}_{reason}')


def review_opens_at():
    last = checked_day(study.REGISTRATION['last_day'])
    return datetime.combine(last + timedelta(days=1), time.min, RACE_TIMEZONE)


def _projection(state, **evidence):
    return dict(schema=SCHEMA, state=state, study_sha256=study.STUDY_SHA256,
                first_day_jst=study.REGISTRATION['first_day'], last_day_jst=study.REGISTRATION['last_day'],
                opens_at=review_opens_at().isoformat(), automatic_promotion=False,
                provider_source_requests=0, new_forecasts=0, state_writes=0, **evidence)


def _read_current_score(repo, pin, result_pin, day, origin, entry, private):
    recovery._ancestor(repo, entry['result_commit'], result_pin, 'RESULT_HISTORY_REGRESSION')
    report_path, cipher_path = recovery._paths(day, origin, entry['result_commit'])
    raw = archive.read_blob_bytes(repo, pin, report_path, max_bytes=32_768)
    cipher = archive.read_blob_bytes(repo, pin, cipher_path, max_bytes=codec.MAX_CIPHER_BYTES)
    evidence = recovery._checked_metrics(day, origin, entry, raw, cipher)
    report = json.loads(raw)
    _need(report.keys() == _PUBLIC_FIELDS | {'evidence_sha256', 'metrics_cipher_sha256'}
          and (report['schema'], report['scope']) == (outcomes.PROSPECTIVE_SCORE_SCHEMA, outcomes.PROSPECTIVE_SCOPE)
          and type(report['origin_code_sha']) is str and archive.COMMIT.fullmatch(report['origin_code_sha']),
          'PROSPECTIVE_SCOPE')
    packet = score_privacy.open_score_metrics(cipher, private, day, report_ref=evidence,
                                             scope=score_privacy.OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE)
    _need(_PUBLIC_FIELDS <= packet.keys() and all(packet[key] == report[key] for key in _PUBLIC_FIELDS),
          'PRIVATE_BINDING')
    return report, packet


def _paired_rows(packet, comparison, day, seen):
    _need(type(comparison) is dict and comparison.get('contest_study_sha256') == study.STUDY_SHA256,
          'STUDY_BINDING')
    base_cases, cases = packet['cases'], comparison['cases']
    _need(type(base_cases) is list and type(cases) is list and len(base_cases) == packet['cohort_forecasts']
          and type(comparison['cohort_forecasts']) is int and 0 < len(cases) == comparison['cohort_forecasts'], 'COHORT')
    controls = {row['race_id']: row for row in base_cases}
    _need(len(controls) == len(base_cases), 'CONTROL_COHORT')
    pairs = []
    for case in cases:
        race, state = case['race_id'], case['state']
        _need(public_results._race_id(race, day) and race not in seen, 'DUPLICATE_RACE_OR_DATE')
        seen.add(race)
        _need(state in public_results._RESULT_STATES and race in controls
              and {key: value for key, value in case.items() if key != 'challenger_scores'} == controls[race],
              'CONTROL_BINDING')
        if state != 'matched':
            _need('scores' not in case and 'challenger_scores' not in case, 'HELD_SCORE')
            continue
        _need('exclusion' not in case, 'MATCHED_EXCLUSION')
        pairs.append((case['scores']['trifecta'], case['challenger_scores']['trifecta']))
    _need(type(comparison['scored_races']) is int and len(pairs) == comparison['scored_races'] <= packet['scored_races'],
          'PAIR_COUNT')
    return pairs


def _retained_contest(repo, pin, day, origin):
    retained = keeper._read_at(repo, pin, origin)
    _need(retained is not None and retained['day_jst'] == day, 'MISSING_ORIGIN')
    return retained if retained['proof'].get('contest_study_sha256') == study.STUDY_SHA256 else None


def _bind_witness(repo, pin, day, origin, report, private, now):
    retained = _retained_contest(repo, pin, day, origin)
    _need(retained is not None, 'MISSING_STUDY_WITNESS')
    binding, _, contenders, study_sha = outcomes._checked_prospective(repo, retained, day, pin, origin, private, now)
    _need(study_sha == study.STUDY_SHA256
          and all(report[key] == value for key, value in binding.items() if key != 'archive_commit'), 'WITNESS_BINDING')
    recovery._ancestor(repo, report['archive_commit'], pin, 'ORIGIN_HISTORY_REGRESSION')
    return contenders


def _identity(comparison, code):
    if 'model_version' not in comparison and 'configuration_sha256' not in comparison:
        return ('registered_origin_code', code)
    model, config = comparison['model_version'], comparison['configuration_sha256']
    _need(type(model) is str and model.startswith('gorical-') and 8 < len(model) <= 64, 'MODEL_IDENTITY')
    return (model, checked_sha(config))


def _prefetch(repo, pin, result_pin, days):
    day_prefixes = tuple(f'{keeper.PREFIX}/{day}/' for day in days)
    day_files = {f'{recovery.PREFIX}/{day}/index.json' for day in days}
    _, slots = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', pin, '--', *day_prefixes)
    archive.prefetch_pinned_blobs(repo, pin, day_files | set(slots.splitlines()), (*day_prefixes, f'{recovery.PREFIX}/'))
    snapshots = {f'{kind}/{day}.json' for day in days for kind in ('results', 'rosters')}
    archive.prefetch_pinned_blobs(repo, result_pin, snapshots, ('results/', 'rosters/'))
    indexes = {day: recovery._index_at(repo, pin, day)['origins'] for day in days}
    parts = {path for day, entries in indexes.items() for origin, entry in entries.items()
             for path in recovery._paths(day, origin, entry['result_commit'])}
    archive.prefetch_pinned_blobs(repo, pin, parts, (f'{recovery.PREFIX}/',))
    return indexes


def review_closed_study(repo, pin, result_pin, private, *, now):
    """Return a public coverage summary and the private matched statistics."""
    _need(isinstance(now, datetime) and now.utcoffset() is not None, 'CLOCK')
    if now < review_opens_at():
        return _projection('HOLD_STUDY_OPEN'), None
    _need(all(type(sha) is str and archive.COMMIT.fullmatch(sha) for sha in (pin, result_pin))
          and type(private) is bytes and bool(private), 'PIN_OR_KEY')
    first = checked_day(study.REGISTRATION['first_day'])
    last = checked_day(study.REGISTRATION['last_day'])
    days = [(first + timedelta(days=offset)).isoformat() for offset in range((last - first).days + 1)]
    indexes = _prefetch(repo, pin, result_pin, days)
    by_model, code_by_model = defaultdict(lambda: defaultdict(list)), defaultdict(set)
    seen, evidence = set(), []
    coverage = dict(study_forecast_races=0, held_result_races=0, unresolved_result_races=0, pending_study_origins=0,
                    missing_study_scores=0, stale_study_origins=0, held_study_proofs=0)
    all_paired_days = set()
    for day, index in indexes.items():
        revisions = reconciliation_candidates(repo, pin, result_pin, day, now=now)
        _need(index.keys() <= revisions.keys(), 'MISSING_ORIGIN')
        for origin, revision in revisions.items():
            entry = index.get(origin)
            if entry is None or entry['state_sha256'] != revision.state_sha256:
                if _retained_contest(repo, pin, day, origin):
                    if entry is not None:
                        coverage['stale_study_origins'] += 1
                    else:
                        key = 'missing_study_scores' if revision.matched else 'pending_study_origins'
                        coverage[key] += 1
                    evidence.append([day, origin, revision.state_sha256, entry])
                continue
            report, packet = _read_current_score(repo, pin, result_pin, day, origin, entry, private)
            if 'contest_proof_held' in packet:
                _need(packet['contest_proof_held'] == study.STUDY_SHA256 and 'contest_comparison' not in packet,
                      'STUDY_BINDING')
                coverage['held_study_proofs'] += 1
                evidence.append([day, origin, revision.state_sha256, entry])
            if 'contest_comparison' not in packet:
                continue
            comparison = packet['contest_comparison']
            pairs = _paired_rows(packet, comparison, day, seen)
            contenders = _bind_witness(repo, pin, day, origin, report, private, now)
            _need(contenders.keys() == {row['race_id'] for row in comparison['cases']}, 'WITNESSED_COHORT')
            evidence.append([day, origin, revision.state_sha256, entry])
            coverage['study_forecast_races'] += comparison['cohort_forecasts']
            coverage['held_result_races'] += comparison['cohort_forecasts'] - len(pairs)
            coverage['unresolved_result_races'] += sum(
                row['state'] != 'matched'
                and (row['state'], row.get('exclusion')) != ('held', outcomes.PUBLIC_T15_HOLD)
                for row in comparison['cases'])
            cohort = _identity(comparison, report['origin_code_sha'])
            models = {(forecast['model_version'], digest(forecast['config'])) for forecast in contenders.values()}
            _need(models == {cohort} or cohort[0] == 'registered_origin_code', 'WITNESSED_MODEL')
            by_model[cohort][day].extend(pairs)
            code_by_model[cohort].add(report['origin_code_sha'])
            if pairs:
                all_paired_days.add(day)

    cohorts = [dict(evaluate_contest_pairs(by_model[cohort]), model_binding=cohort,
                    origin_code_shas=sorted(code_by_model[cohort])) for cohort in sorted(by_model)]
    graded = [row for row in cohorts if row['paired_races']]
    if any(coverage[key] for key in ('missing_study_scores', 'stale_study_origins', 'held_study_proofs')):
        state = 'HOLD_OUTCOME_RECONCILIATION'
    elif len(graded) > 1:
        state = 'HOLD_MULTIPLE_MODEL_COHORTS'
    else:
        state = graded[0]['state'] if graded else 'HOLD_INSUFFICIENT_PAIRED_RESULTS'
        if state == 'ELIGIBLE_FOR_REVIEW' and (coverage['pending_study_origins'] or coverage['unresolved_result_races']):
            state = 'HOLD_UNRESOLVED_RESULTS'
    projection = _projection(state, archive_commit=pin, result_commit=result_pin, days_checked=len(days),
                             paired_races=sum(row['paired_races'] for row in cohorts), paired_days=len(all_paired_days),
                             coverage=coverage, reviewed_inputs_sha256=digest([study.STUDY_SHA256, evidence]))
    return projection, dict(projection, cohorts=cohorts)


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--preflight', action='store_true')
    mode.add_argument('--sealed-metrics', type=Path)
    args = parser.parse_args(argv)
    try:
        _require_protected_replay(args.repo, JOB, WORKFLOW, ERROR, events=('workflow_dispatch', 'schedule'))
        _need(os.getenv('GITHUB_RUN_ATTEMPT') == '1' and os.getenv('RUNNER_ENVIRONMENT') == 'github-hosted'
              and args.repo.resolve() == Path(os.environ['GITHUB_WORKSPACE']).resolve(), 'RUNTIME')
        now = datetime.now(timezone.utc)
        if now < review_opens_at():
            report = _projection('HOLD_STUDY_OPEN')
        elif args.preflight:
            report = _projection('READY_FOR_CLOSED_REVIEW')
        else:
            private = _owner_key()
            pin = official.fetch_partial_head(args.repo, with_ancestry=True)
            result_pin = recovery._fetch_results(args.repo)
            report, metrics = review_closed_study(args.repo, pin, result_pin, private, now=now)
            args.day = study.REGISTRATION['last_day']
            report['evaluation_code_sha'] = metrics['evaluation_code_sha'] = os.environ['GITHUB_SHA']
            report = _seal_metrics_report(args, report, metrics, score_privacy.PROSPECTIVE_CONTEST_PERIOD_SCOPE)
        print(json.dumps(report, sort_keys=True, allow_nan=False))
        return 0
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        reason = str(error)
        label = reason if re.fullmatch(r'GORICAL_[A-Z0-9_]{1,120}', reason) else type(error).__name__
        print(json.dumps(dict(state=f'{ERROR}_HELD', error=label)))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
