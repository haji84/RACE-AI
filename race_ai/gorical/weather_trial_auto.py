"""Score independently witnessed weather pairs when authenticated official results arrive."""

import argparse
from collections import Counter
from datetime import timedelta
import json
import os
from pathlib import Path
import re
from subprocess import CalledProcessError
import sys

from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient, GitHubEvidenceError
from race_ai.keirin_github_origin_evidence import COMMIT
from race_ai.keirin_nationwide_cipher_history import GitCipherArchiveError, _cmd
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest
from scripts.keirin_capture_official_form_history import _private_directory

from . import weather_capture as weather
from .replay import JST
from .weather_trial import STUDY, _attest_trial, _save_score
from .weather_trial_archive import read_day_trials
from .weather_trial_inventory import find_candidate_runs
from .weather_trial_receipts import find_retained_score
from .weather_trial_score_archive import read_score
from .weather_trial_scoring import score_trial


SCHEMA = 'GORICAL_WEATHER_AUTOMATIC_SCORE_V1'
PLAN = 'GORICAL_WEATHER_RESULT_PLAN_V1'
_HELD = (GitCipherArchiveError, CalledProcessError, KeyError, OSError, TypeError, ValueError)
_UNREADABLE_ORIGIN = (GitHubEvidenceError, OSError, CalledProcessError)


def _require(ok, code):
    if not ok:
        raise ValueError('GORICAL_WEATHER_AUTO_' + code)


def result_plan(repo, days, index, *, at):
    """Select only result versions already available at this trusted result pulse."""
    _require(type(index) is str and COMMIT.fullmatch(index), 'INDEX_PIN')
    day_list = tuple(days)
    _require(1 <= len(day_list) <= 2 and len(set(day_list)) == len(day_list), 'DAY_COUNT')
    out = []
    for day in sorted(day_list):
        checked_day(day)
        if not STUDY['first_day_jst'] <= day <= STUDY['last_day_jst']:
            continue
        store = records.RecordStore(repo, day, index_commit=index)
        _require(store.head == index, 'INDEX_PIN')
        revisions = {}
        for race, versions in store.index['results'].items():
            if race[8:10] != STUDY['venue_code']:
                continue
            original = store.index['originals'][race]
            if clock(original['cutoff_at']) >= at:
                continue
            visible = [row for row in versions if clock(row['observed_at']) < at]
            if visible:
                revisions[race] = checked_sha(visible[-1]['evidence_sha256'])
        _require(len(revisions) <= 12, 'RACE_COUNT')
        if revisions:
            out.append(dict(day=day, results=revisions))
    return (dict(schema=PLAN, archive_commit=index, as_of=clock(at.isoformat()).isoformat(), days=out) if out else None)


def _select_pairs(repo, day, originals, head, key, client, run_ids, stored, coverage):
    selected = {}
    for run_id in run_ids:
        try:
            if run_id in stored:
                trial, proof = stored[run_id]
            else:
                trial, proof = _attest_trial(repo, run_id, head, key, client=client)
            race = trial['race_id']
            if race not in originals or trial['day_jst'] != day:
                continue
            original = originals[race]
            if (trial['source_record_sha256'] != digest(original)
                    or clock(trial['cutoff_at']) != clock(original['cutoff_at'])):
                coverage['source_binding_held'] += 1
                continue
            order = (clock(proof['readback_completed_at']), int(run_id))
        except _UNREADABLE_ORIGIN:
            # An unavailable bundle can be the earliest eligible case for any
            # race that day. A later readable result cannot establish priority.
            raise
        except _HELD:
            coverage['origin_held'] += 1
            continue
        if race in selected:
            coverage['later_paired_origins_skipped'] += 1
            if selected[race][0] <= order:
                continue
        selected[race] = (order, trial, proof)
    return selected


def _evaluate_pairs(repo, index, key, at, candidates, coverage):
    evaluated = []
    for day, trial, proof, pair in candidates:
        try:
            score = score_trial(repo, trial, index, key, at=at)
            if score['state'] == 'SCORED' and score['result_revision_sha256'] == pair['result_revision_sha256']:
                evaluated.append((day, proof, pair, score))
                continue
        except _HELD:
            pass
        coverage['official_pair_held'] += 1
    return evaluated


def _retained_score(repo, client, expected, head, trial_pin, key):
    return read_score(repo, trial_pin, head, expected, key) or find_retained_score(repo, client, expected, head)


def score_plan(repo, plan, head, key, output, *, now, trial_index=None):
    _require(type(plan) is dict and plan.get('schema') == PLAN and len(plan['days']) in (1, 2), 'PLAN')
    at = clock(plan['as_of'])
    planned_day = at.astimezone(JST).date()
    live_day = now.astimezone(JST).date()
    allowed = {planned_day, planned_day - timedelta(days=1)}
    days = tuple(row['day'] for row in plan['days'])
    _require(at <= now and live_day - planned_day <= timedelta(days=1)
             and all(checked_day(day) in allowed for day in days), 'PLAN_CLOCK')
    index = plan['archive_commit']
    trial_pin = trial_index if trial_index is not None else index
    _require(result_plan(repo, days, index, at=at) == plan, 'PLAN_RESULT_BINDING')
    coverage = Counter(result_candidates=0, scored_races=0, later_paired_origins_skipped=0)
    candidates = []
    client = GitHubEvidenceClient()
    for entry in plan['days']:
        day, slots = entry['day'], entry['results']
        store = records.RecordStore(repo, day, index_commit=index)
        originals = {race: store.index['originals'][race] for race in slots}
        coverage['result_candidates'] += len(slots)
        try:
            stored = read_day_trials(repo, trial_pin, day, head, key)
            run_ids = sorted(set(find_candidate_runs(client, day=day)) | stored.keys(), key=int)
        except _HELD:
            coverage['inventory_held'] += 1
            continue
        try:
            selected = _select_pairs(repo, day, originals, head, key, client, run_ids, stored, coverage)
        except _UNREADABLE_ORIGIN:
            coverage['origin_availability_held'] += 1
            continue
        for race, (_, trial, proof) in sorted(selected.items()):
            pair = dict(race_id=race, trial_sha256=proof['trial_sha256'], result_revision_sha256=slots[race])
            candidates.append((day, trial, proof, pair))

    report = dict(schema=SCHEMA, archive_commit=index, scope_sha256=digest([]),
                  state='HELD_NO_MATCHED_WEATHER_PAIRS', coverage=coverage, races=[])
    expected = [pair for _, _, _, pair in candidates]
    if not expected:
        return report
    pairs = expected
    try:
        retained = _retained_score(repo, client, pairs, head, trial_pin, key)
        if retained is None:
            evaluated = _evaluate_pairs(repo, index, key, at, candidates, coverage)
            pairs = [pair for _, _, pair, _ in evaluated]
            if not pairs:
                return report
            if pairs != expected:
                retained = _retained_score(repo, client, pairs, head, trial_pin, key)
    except _UNREADABLE_ORIGIN + (ValueError,):
        coverage['retained_score_lookup_held'] += 1
        return report | dict(state='HELD_WEATHER_SCORE_SCOPE_UNAVAILABLE', scope_sha256=digest(pairs))

    scope = digest(pairs)
    if retained is not None:
        coverage['reused_races'] = len(pairs)
        return report | dict(state='REUSED_PUBLISHED_WEATHER_SCOPE', scope_sha256=scope, retained_score=retained)
    # Only complete, newly scored archives should reach the upload step.
    matched = []
    for day, proof, pair, score in evaluated:
        evaluation = _save_score(repo, output / pair['race_id'], day, score, proof)
        matched.append(dict(origin=proof, evaluation=evaluation))
    coverage['scored_races'] = len(matched)
    return report | dict(state='SCORED', scope_sha256=scope, races=matched)


def main(argv=None):
    from scripts.keirin_gorical_score import GENUINE_RUNTIME, _verify_event

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        required = GENUINE_RUNTIME | {'GITHUB_JOB': 'weather-result-score'}
        head = os.environ.get('GITHUB_SHA', '')
        now = weather._now()
        _require(all(os.environ.get(name) == value for name, value in required.items())
                 and os.environ.get('GITHUB_EVENT_NAME') in ('workflow_run', 'repository_dispatch')
                 and COMMIT.fullmatch(head)
                 and re.fullmatch(r'[1-9][0-9]{0,16}', os.environ.get('GITHUB_RUN_ID', ''))
                 and _cmd(args.repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1] == head, 'RUNTIME')
        _verify_event(now)
        key = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        raw = os.environ['GORICAL_WEATHER_RESULT_PLAN']
        _require(key and 0 < len(raw) <= 8192, 'PLAN_OR_KEY')
        plan = json.loads(raw)
        trial_pin = records.fetch_partial_head(args.repo, with_ancestry=True)
        output = _private_directory(args.output)
        report = score_plan(args.repo, plan, head, key, output, now=now, trial_index=trial_pin)
        print(json.dumps(dict(scope='GORICAL_WEATHER_SCORE_INPUT_PINS', trial_archive_commit=trial_pin,
                              result_archive_commit=plan['archive_commit']), sort_keys=True))
        report.update(code_sha=head, run_id=os.environ['GITHUB_RUN_ID'])
        if report['state'] == 'SCORED':
            weather._write(output, 'evidence.json', weather._json_bytes(report))
            with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as stream:
                print('scope=' + report['scope_sha256'], file=stream)
    except _HELD as error:
        print(json.dumps(dict(state='WEATHER_AUTO_HELD', error_type=type(error).__name__)), file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
