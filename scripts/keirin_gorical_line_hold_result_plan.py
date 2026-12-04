"""Plan keyless line-hold scoring from a verified public Site result push."""

from argparse import ArgumentParser
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from subprocess import SubprocessError
from time import sleep
from typing import NamedTuple

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical import line_hold_archive as keeper, line_hold_replay
from research.chatgpt_dt_r1 import line_hold_public_score as public_scores
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest
from scripts import keirin_gorical_site_result_recovery as site
from scripts.keirin_dt_r1_line_hold_settle import _published_results_at


WORKFLOW = '.github/workflows/keirin-gorical-line-hold-prospective-outcomes.yml'
JOB = 'official-line-hold-prospective-outcomes'
SCHEMA = 'GORICAL_LINE_HOLD_RESULT_PLAN_V1'
SITE_RESULTS_NOTICE = 'keirin-gorical-line-hold-results-ready'
_PLAN_FIELDS = {'schema', 'day_jst', 'code_sha', 'site_run_id', 'archive_commit', 'previous_result_commit',
                'result_commit', 'published_at', 'origin_runs', 'evidence_sha256'}


class RetainedResultRevision(NamedTuple):
    state_sha256: str
    matched: bool
    cutoff_passed: bool


def _need(condition, code):
    if not condition:
        raise ValueError('GORICAL_LINE_HOLD_AUTO_' + code)


def _dispatched_publication(payload):
    sender = payload.get('sender')
    request = payload.get('client_payload')
    repository = payload.get('repository', {})
    _need(payload.get('action') == SITE_RESULTS_NOTICE
          and type(repository) is dict
          and repository.get('id') == site.github.REPO_ID and repository.get('full_name') == site.github.REPO
          and os.getenv('GITHUB_ACTOR') == 'github-actions[bot]' and os.getenv('GITHUB_ACTOR_ID') == '41898282'
          and site._publication_event(dict(event='repository_dispatch', actor=sender), allow_bot_dispatch=True)
          and type(request) is dict and request.keys() == {'run_id', 'run_attempt', 'head_sha'}
          and type(request['run_attempt']) is int and request['run_attempt'] == 1
          and site.github.positive_id(request['run_id']) and site.github.sha(request['head_sha']), 'NOTICE')
    endpoint = f"{site.API}/actions/runs/{request['run_id']}/attempts/1"
    # The publisher dispatches just before Actions records its final job status.
    for remaining in range(12, -1, -1):
        run = site.github.metadata(site.github.call_gh, endpoint)
        _need(site._repo_run(run, site.SITE_WORKFLOW) and run['run_attempt'] == 1
              and run['id'] == request['run_id'] and run['head_sha'] == request['head_sha']
              and run.get('event') == 'repository_dispatch'
              and site._publication_event(run, allow_bot_dispatch=True), 'PUBLISHER_IDENTITY')
        if run.get('status') == 'completed':
            _need(site._completed(run), 'PUBLISHER_CONCLUSION')
            return dict(action='completed', workflow_run=run)
        _need(remaining and run.get('status') in site.github.ACTIVE, 'PUBLISHER_PENDING')
        sleep(5)


def auto_runtime(repo):
    expected = dict(GITHUB_ACTIONS='true', RUNNER_ENVIRONMENT='github-hosted', GITHUB_SERVER_URL='https://github.com',
                    GITHUB_REPOSITORY='haji84/RACE-AI', GITHUB_REPOSITORY_ID='1416489937', GITHUB_REF='refs/heads/main',
                    GITHUB_REF_PROTECTED='true', GITHUB_RUN_ATTEMPT='1',
                    GITHUB_JOB=JOB, GITHUB_WORKFLOW_REF=f'haji84/RACE-AI/{WORKFLOW}@refs/heads/main',
                    RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED='true')
    head = os.environ.get('GITHUB_SHA', '')
    event = os.environ.get('GITHUB_EVENT_NAME')
    _need(all(os.environ.get(key) == value for key, value in expected.items()) and archive.COMMIT.fullmatch(head)
          and archive.RUN.fullmatch(os.environ.get('GITHUB_RUN_ID', ''))
          and event in ('workflow_run', 'repository_dispatch'), 'RUNTIME')
    repo = archive._remote(repo, synthetic_local=False)
    _need(archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1] == head, 'CHECKOUT')
    with Path(os.environ['GITHUB_EVENT_PATH']).open('rb') as stream:
        payload = site.github.decode(stream.read(262_145), 262_144, 'HOLD_INVALID_GITHUB_METADATA')
    if event == 'repository_dispatch':
        return repo, head, _dispatched_publication(payload)
    run = payload.get('workflow_run')
    repository = payload.get('repository', {})
    _need(payload.get('action') == 'completed' and site._repo_run(run, site.SITE_WORKFLOW)
          and site._completed(run) and run['run_attempt'] == 1 and run.get('event') == 'schedule'
          and repository.get('id') == 1416489937 and repository.get('full_name') == 'haji84/RACE-AI', 'EVENT')
    return repo, head, payload


def _snapshot(repo, day, pin, at, *, strict_roster=False):
    loaded, snapshots = _published_results_at(repo, day, pin)
    _need(loaded == pin, 'RESULT_PIN')
    rows, checked_at = public_scores._index_results(snapshots['results'][1], day, at)
    roster = snapshots['rosters'][1]
    if strict_roster and roster is not None:
        public_scores.validate_roster(roster, public_scores.consensus)
        _need(roster['date'] == day and (checked_at is None or clock(roster['generated_at']) <= checked_at), 'ROSTER_PIN')
    return rows, public_scores._index_roster(roster, day, checked_at), checked_at


def _order(row, roster, checked_at, official_cutoff):
    if row is None or roster is None:
        return None
    starters = sorted(rider['number'] for rider in roster['observed_riders'])
    _, order = public_scores._result(row, dict(cutoff_at=official_cutoff, starter_cars=starters),
                                     checked_at, roster, allow_distinct_cutoffs=True)
    if order is None:
        return None
    return tuple(order), tuple(starters), clock(roster['published_cutoff_at'])


def _slot_receipt(repo, pin, path, day, slot):
    value = json.loads(archive.read_blob_bytes(repo, pin, path, max_bytes=4096))
    _need(type(value) is dict and value.keys() == {'schema', 'day_jst', 'run_id', 'slot_sha256',
                                                  'cutoff_at', 'evidence_sha256'}
          and value['schema'] == keeper.SCHEMA and value['day_jst'] == day and value['slot_sha256'] == slot
          and type(value['run_id']) is str and archive.RUN.fullmatch(value['run_id'])
          and clock(value['cutoff_at']).astimezone(site.github.JST).date().isoformat() == day, 'SLOT')
    checked_sha(value['evidence_sha256'])
    return value


def reconciliation_candidates(repo, archive_commit, result_commit, day, *, now) -> dict[str, RetainedResultRevision]:
    """Return semantic public result revisions for every retained origin at two pinned commits."""
    day_iso = checked_day(day)
    _need(isinstance(now, datetime) and now.utcoffset() is not None
          and day_iso <= now.astimezone(site.github.JST).date()
          and all(type(pin) is str and archive.COMMIT.fullmatch(pin) for pin in (archive_commit, result_commit)),
          'RECONCILIATION_PIN')
    slots = keeper.retained_slots(repo, archive_commit, day)
    if not slots:
        return {}
    results, rosters, checked_at = _snapshot(repo, day, result_commit, now, strict_roster=True)
    races = {line_hold_replay.forecast_slot(day, race): race for race in results.keys() | rosters.keys()}
    prefix = f'{keeper.PREFIX}/{day}/'
    by_run = {}
    closed = set()
    for slot in sorted(slots):
        retained = _slot_receipt(repo, archive_commit, f'{prefix}{slot}.origin.json', day, slot)
        race = races.get(slot)
        roster = rosters.get(race)
        order = _order(results.get(race), roster, checked_at, retained['cutoff_at'])
        official_cutoff = clock(retained['cutoff_at'])
        public_cutoff = clock(roster['published_cutoff_at']) if roster else None
        entry = dict(slot_sha256=slot, origin_evidence_sha256=retained['evidence_sha256'],
                     official_cutoff=official_cutoff.isoformat(),
                     public_cutoff=public_cutoff.isoformat() if public_cutoff else None,
                     starter_cars=sorted(rider['number'] for rider in roster['observed_riders']) if roster else None,
                     finish=order[0] if order is not None else None)
        run = retained['run_id']
        by_run.setdefault(run, []).append(entry)
        if now > max(official_cutoff, public_cutoff or official_cutoff):
            closed.add(run)
    return {
        run: RetainedResultRevision(
            digest(dict(schema='GORICAL_LINE_HOLD_RESULT_SEMANTICS_V1', day_jst=day, origin_run_id=run, slots=entries)),
            any(entry['finish'] is not None for entry in entries),
            run in closed,
        )
        for run, entries in sorted(by_run.items(), key=lambda pair: int(pair[0]))
    }


def build_plan(repo, gh, payload, checkout, *, now):
    publication = site._verify_publication(gh, payload, checkout, now, allow_bot_dispatch=True)
    if publication is None:
        return None
    day, run_id, abbreviated_before, abbreviated_after, published_at = publication
    before, after = site._site_revisions(repo, abbreviated_before, abbreviated_after)
    previous, older_rosters, before_at = _snapshot(repo, day, before, published_at)
    current, rosters, after_at = _snapshot(repo, day, after, published_at)
    candidates = [race for race in current.keys() | previous.keys()
                  if (current.get(race, {}).get('state') == 'matched'
                      or previous.get(race, {}).get('state') == 'matched')
                  and (current.get(race) != previous.get(race) or rosters.get(race) != older_rosters.get(race))]
    if not candidates:
        return None
    pin = official.fetch_partial_head(repo, with_ancestry=True)
    prefix = f'{keeper.PREFIX}/{day}/'
    known = keeper.retained_slots(repo, pin, day)
    runs = set()
    for race in sorted(candidates):
        slot = line_hold_replay.forecast_slot(day, race)
        if slot not in known:
            continue
        try:
            retained = _slot_receipt(repo, pin, f'{prefix}{slot}.origin.json', day, slot)
            cutoff = retained['cutoff_at']
            order = _order(current.get(race), rosters.get(race), after_at, cutoff)
            if order != _order(previous.get(race), older_rosters.get(race), before_at, cutoff):
                runs.add(retained['run_id'])
        except (KeyError, OSError, TypeError, ValueError):
            continue
    if not runs:
        return None
    body = dict(schema=SCHEMA, day_jst=day, code_sha=checkout, site_run_id=str(run_id), archive_commit=pin,
                previous_result_commit=before, result_commit=after, published_at=published_at.isoformat(),
                origin_runs=sorted(runs, key=int))
    return dict(body, evidence_sha256=digest(body))


def checked_plan(value, *, checkout, site_run_id):
    _need(type(value) is dict and value.keys() == _PLAN_FIELDS and value['schema'] == SCHEMA
          and value['code_sha'] == checkout and value['site_run_id'] == str(site_run_id)
          and all(type(value[key]) is str and archive.COMMIT.fullmatch(value[key])
                  for key in ('archive_commit', 'result_commit', 'previous_result_commit'))
          and value['result_commit'] != value['previous_result_commit'], 'PLAN_BINDING')
    day = checked_day(value['day_jst'])
    runs = value['origin_runs']
    _need(clock(value['published_at']).astimezone(site.github.JST).date() == day
          and type(runs) is list and 1 <= len(runs) <= official.MAX_RACES
          and all(type(run) is str and archive.RUN.fullmatch(run) for run in runs)
          and runs == sorted(set(runs), key=int)
          and checked_sha(value['evidence_sha256']) == digest({
              key: field for key, field in value.items() if key != 'evidence_sha256'
          }), 'PLAN_CONTENT')
    return value


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--write-plan', required=True, type=Path)
    args = parser.parse_args()
    try:
        repo, checkout, payload = auto_runtime(args.repo)
        _need(bool(os.environ.get('GH_TOKEN')), 'TOKEN')
        value = build_plan(repo, site.github.call_gh, payload, checkout, now=datetime.now(timezone.utc))
        if value is None:
            print('GORICAL_LINE_HOLD_AUTO_NO_ELIGIBLE_RESULT_CHANGES')
            return 0
        checked_plan(value, checkout=checkout, site_run_id=payload['workflow_run']['id'])
        with args.write_plan.open('x', encoding='utf-8') as file:
            json.dump(value, file, sort_keys=True, allow_nan=False)
        print(json.dumps(dict(schema=SCHEMA, origin_runs=len(value['origin_runs']),
                              site_run_id=value['site_run_id'], result_commit=value['result_commit'])))
        return 0
    except (AttributeError, KeyError, OSError, SubprocessError, TypeError, ValueError):
        print('GORICAL_LINE_HOLD_AUTO_PLAN_HELD')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
