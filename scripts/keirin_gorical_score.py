"""Score only independently retained GORICAL P1 originals after official results."""

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace

from race_ai.keirin_official_form_history import _aware
from race_ai import keirin_official_nationwide_records as official
from race_ai.keirin_nationwide_cipher_history import GitCipherArchiveError, _cmd
from race_ai.gorical import score_privacy
from race_ai.gorical.evolution import ordered_mc_calibration_study
from race_ai.gorical.pace_archive import (
    append_future_review, next_closed_future_review, plan_retained_pace_replay, public_future_review_report,
)
from race_ai.gorical.pace_prospective import combine_future_pace, summarize_pace_day
from race_ai.gorical.prospective_rollup import matched_comparison_study
from race_ai.gorical.replay import JST
from race_ai.gorical.settlement import OfficialResultClockPending, run_settlement
from race_ai.gorical.shadow_archive import (
    FIRST_HOME_REVIEW_SCOPE,
    _check_matched_evaluation,
    _preview_eligible,
    append_matched_period_review,
    append_ordered_mc_review,
    append_score_revision,
    ordered_mc_review_scope,
    period_review_scope,
    prefetch_day_record_blobs,
    public_ordered_review_evidence,
    public_ordered_review_report,
    read_matched_period_review,
    read_ordered_mc_review,
    verify_day_records,
)
from research.chatgpt_dt_r1.policy import checked_day, clock, digest
from scripts.keirin_gorical_nightly_admission import (
    NIGHTLY_SOURCE, RIDER_AUDIT_JOB, SCORE_RUNTIME, TICKET_REVIEW_JOB, has_admitted_late_rider_result, has_admitted_source,
    has_verified_rider_audit, has_verified_ticket_review, rider_audit_artifact_name, ticket_review_artifact_name,
)

OFFICIAL_NOTICE = 'keirin-official-sp-settled'
EARLY_RESULT_NOTICE = 'keirin-official-sp-result-ready'
MATCHED_REVIEW_CRON = '19 15 * * *'
RESULT_OBSERVER_PATH = '.github/workflows/keirin-result-live.yml'
ACTIONS_BOT = 'github-actions[bot]'
ACTIONS_BOT_ID = 41898282
MAX_PERIOD_DAYS = 14
MATCHED_RESULT_JOB = 'matched-result-review'
NIGHTLY_TICKET_REVIEW_DAYS = 6
NIGHTLY_RIDER_AUDIT_LIMIT = 2
NIGHTLY_FUTURE_PACE_JOB = 'nightly-future-pace-review'
NIGHTLY_FUTURE_PACE_PLAN = 'GORICAL_NIGHTLY_FUTURE_PACE_PLAN'
_TRAJECTORY_COUNTS = frozenset((
    'verified_originals',
    'late_half_lap_forecast_races',
    'independent_final_lap_forecast_races',
    'independent_early_half_lap_forecast_races',
    'official_late_half_lap_scored_races',
    'official_late_half_lap_scored_rider_starts',
))
_RETRY_PACE_RESULT_HOLDS = {
    'origin_or_cipher_held', 'conflicting_verified_slot', 'official_original_mismatch',
    'official_result_archive_or_admission_held', 'official_revision_mismatch', 'forecast_distribution_held',
}
_RETRY_MATCHED_RESULT_HOLDS = {
    'origin_after_comparison_clock', 'origin_or_cipher_held', 'official_result_archive_or_admission_held',
}
GENUINE_RUNTIME = SCORE_RUNTIME | {'GITHUB_JOB': 'official-score'}


def _github_event():
    limit = 256 * 1024
    with Path(os.environ['GITHUB_EVENT_PATH']).open('rb') as event_file:
        raw = event_file.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('GORICAL_SCORE_EVENT_TOO_LARGE')
    notice = json.loads(raw)
    if not isinstance(notice, dict):
        raise ValueError('GORICAL_SCORE_UNTRUSTED_NOTICE')
    return notice


def _verify_event(at):
    event = os.getenv('GITHUB_EVENT_NAME')
    if has_admitted_source(os.environ, now=at) or event in ('workflow_dispatch', 'workflow_run', 'push'):
        return
    if event != 'schedule' and (event != 'repository_dispatch' or os.getenv('GITHUB_ACTOR') != ACTIONS_BOT
                                or os.getenv('GITHUB_ACTOR_ID') != str(ACTIONS_BOT_ID)):
        raise ValueError('GORICAL_SCORE_UNTRUSTED_EVENT')
    # GitHub supplies this file and the runtime ref/actor separately. The
    # announcement wakes the read-only input verification for recent days.
    notice = _github_event()
    if event == 'schedule':
        if notice.get('schedule') != MATCHED_REVIEW_CRON:
            raise ValueError('GORICAL_MATCHED_REVIEW_UNTRUSTED_SCHEDULE')
        return None
    repository, sender = notice['repository'], notice['sender']
    if (notice['action'] not in (OFFICIAL_NOTICE, EARLY_RESULT_NOTICE)
            or repository['id'] != int(GENUINE_RUNTIME['GITHUB_REPOSITORY_ID'])
            or repository['full_name'] != GENUINE_RUNTIME['GITHUB_REPOSITORY']
            or sender['id'] != ACTIONS_BOT_ID or sender['login'] != ACTIONS_BOT or sender['type'] != 'Bot'):
        raise ValueError('GORICAL_SCORE_UNTRUSTED_NOTICE')
    if notice['action'] == OFFICIAL_NOTICE:
        return None

    payload = notice['client_payload']
    today = at.astimezone(JST).date()
    if (type(payload) is not dict
            or set(payload) != {'archive_commit', 'day', 'head_sha', 'result_sha256', 'run_attempt', 'run_id'}
            or checked_day(payload['day']) > today
            or not all(type(payload[key]) is str and re.fullmatch(f'[a-f0-9]{{{size}}}', payload[key])
                       for key, size in (('archive_commit', 40), ('head_sha', 40), ('result_sha256', 64)))
            or type(payload['run_id']) is not int or not 1 <= payload['run_id'] < 10**15
            or type(payload['run_attempt']) is not int or not 1 <= payload['run_attempt'] <= 999):
        raise ValueError('GORICAL_SCORE_UNTRUSTED_RESULT_NOTICE')
    return payload


def _observation_push_days(repo, code_sha, at):
    from race_ai.gorical.first_home_evaluation import OBSERVATION_ROOT, load_observations
    from race_ai.gorical.lap_segment_registration import registered_day
    from race_ai.gorical.lap_video_approvals import APPROVAL_ROOT

    event = _github_event()
    base, repository = event.get('before'), event.get('repository')
    if (type(repository) is not dict or repository.get('id') != int(GENUINE_RUNTIME['GITHUB_REPOSITORY_ID'])
            or repository.get('full_name') != GENUINE_RUNTIME['GITHUB_REPOSITORY']
            or event.get('ref') != 'refs/heads/main' or event.get('after') != code_sha
            or type(base) is not str or not re.fullmatch('[0-9a-f]{40}', base) or base in (code_sha, '0' * 40)
            or any(event.get(field) is not False for field in ('created', 'deleted', 'forced'))):
        raise ValueError('GORICAL_OBSERVATION_UNTRUSTED_PUSH')
    _cmd(repo, 'fetch', '--no-tags', '--depth=1', '--filter=blob:none', 'origin', base)
    _, changed = _cmd(repo, '--no-replace-objects', 'diff', '--name-only', '--no-renames', '--diff-filter=AM',
                      base, code_sha, '--', OBSERVATION_ROOT + '/', APPROVAL_ROOT + '/')
    changed_paths = changed.splitlines()

    def matched_days(root, suffix):
        pattern = re.compile(re.escape(root) + r'/(20[0-9]{2}-[0-9]{2}-[0-9]{2})' + re.escape(suffix))
        return sorted({match[1] for path in changed_paths if (match := pattern.fullmatch(path))})

    days = matched_days(OBSERVATION_ROOT, '.observations.json')
    lap_days = tuple(day for day in matched_days(APPROVAL_ROOT, '.approvals.json')
                     if registered_day(day) and checked_day(day) <= at.astimezone(JST).date())
    if len(days) + len(lap_days) > MAX_PERIOD_DAYS:
        raise ValueError('GORICAL_OBSERVATION_TOO_MANY_REVIEW_DAYS')
    approved = []
    for day in days:
        try:
            if checked_day(day) <= at.astimezone(JST).date():
                _, rows = load_observations(repo, day, as_of=at)
                if rows:
                    approved.append(day)
        except (KeyError, OSError, TypeError, ValueError):
            print(json.dumps(dict(state='GORICAL_FIRST_HOME_OBSERVATION_HELD', day_jst=day)), flush=True)
    return tuple(approved), lap_days


def _observer_prior_days(repo, index, at):
    today = at.astimezone(JST).date().isoformat()
    # The observer can put ten prior archive days ahead of today on a backlog tick.
    return tuple(day for day in official.discover_days_at(repo, index)
                 if day < today)[:official.OFFICIAL_RESULT_WATCH_DAY_LIMIT]


def _writer_window(wire=None):
    raw = json.loads(os.environ['GORICAL_RESULT_WRITER_WINDOW'] if wire is None else wire)
    started = _aware(raw['started_at'])
    completed = _aware(raw['completed_at']) if raw['completed_at'] is not None else None
    if completed is not None and completed < started:
        raise ValueError('GORICAL_SCORE_RESULT_NOTICE_WRITER_WINDOW')
    return started, completed


def _matched_review_opens(study):
    closes = checked_day(study['last_day']) + timedelta(days=1)
    return clock(f'{closes}T00:19:00+09:00')


def _verify_matched_observer(at):
    event = _github_event()
    run = event['workflow_run']
    run_id, head = os.getenv('GORICAL_RESULT_COMPLETION_RUN_ID', ''), os.getenv('GORICAL_RESULT_COMPLETION_HEAD_SHA', '')
    if (event['action'] != 'completed' or run['path'] != RESULT_OBSERVER_PATH or run['event'] != 'schedule'
            or run['status'] != 'completed' or run['conclusion'] not in ('success', 'failure', 'cancelled', 'timed_out')
            or run['head_branch'] != 'main' or type(run['run_attempt']) is not int or run['run_attempt'] != 1
            or not re.fullmatch(r'[1-9][0-9]{0,16}', run_id) or type(run['id']) is not int or str(run['id']) != run_id
            or not re.fullmatch(r'[a-f0-9]{40}', head) or run['head_sha'] != head
            or any(run[key]['id'] != int(GENUINE_RUNTIME['GITHUB_REPOSITORY_ID'])
                   or run[key]['full_name'] != GENUINE_RUNTIME['GITHUB_REPOSITORY']
                   for key in ('repository', 'head_repository'))):
        raise ValueError('GORICAL_MATCHED_REVIEW_UNTRUSTED_OBSERVER')
    started, completed = _writer_window()
    # This writer window can only come from the signal's successful named step.
    if (completed is None or not started <= completed <= at
            or completed < _matched_review_opens(matched_comparison_study())):
        raise ValueError('GORICAL_MATCHED_REVIEW_OBSERVER_CLOCK')


def _verify_result_notice(repo, notice, at):
    # The pinned reader proves ancestry against the fetched canonical archive
    # ref. The event may arrive after a newer result revision.
    pin = notice['archive_commit']
    store = official.RecordStore(repo, notice['day'], index_commit=pin)
    matches = [(race, receipt) for race, revisions in store.index['results'].items() for receipt in revisions
               if receipt['evidence_sha256'] == notice['result_sha256']]
    if len(matches) != 1:
        raise ValueError('GORICAL_SCORE_RESULT_NOTICE_ARCHIVE_MISMATCH')
    race, receipt = matches[0]
    if (receipt['producer_run_id'], receipt['producer_commit']) != (str(notice['run_id']), notice['head_sha']):
        raise ValueError('GORICAL_SCORE_RESULT_NOTICE_ARCHIVE_MISMATCH')
    observed = _aware(receipt['observed_at'])
    started, completed = _writer_window()
    # The Actions job API reports whole seconds. An observation can precede
    # completion even when both share the last reported second.
    if not started <= observed <= at or (completed is not None and observed >= completed + timedelta(seconds=1)):
        raise ValueError('GORICAL_SCORE_RESULT_NOTICE_WRITER_WINDOW')
    recent = at.astimezone(JST).date() - timedelta(days=1)
    if checked_day(notice['day']) < recent and (
            observed.astimezone(JST).date() < recent or
            notice['day'] not in _observer_prior_days(repo, pin, observed)):
        raise ValueError('GORICAL_SCORE_LATE_RESULT_OUTSIDE_BACKLOG')
    cipher_path = f"{official.ROOT}/{notice['day']}/{notice['result_sha256']}.sealed.json"
    delta = _cmd(repo, '--no-replace-objects', 'diff-tree', '--no-commit-id', '--name-status', '-r',
                 '--no-renames', pin)[1].splitlines()
    if set(delta) != {f'M\t{store.path}', f'A\t{cipher_path}'}:
        raise ValueError('GORICAL_SCORE_RESULT_NOTICE_NOT_WRITE_COMMIT')
    store.read_cipher(receipt)
    return observed, race


def _late_completed_observer_days(repo, index, at, *, window=None):
    """Recover late dates from an authenticated result writer's completed window."""
    run_id = os.getenv('GORICAL_RESULT_COMPLETION_RUN_ID', '')
    head = os.getenv('GORICAL_RESULT_COMPLETION_HEAD_SHA', '')
    window = window or os.getenv('GORICAL_RESULT_WRITER_WINDOW')
    if (os.getenv('GITHUB_EVENT_NAME') != 'workflow_run' or not window
            or not re.fullmatch(r'[1-9][0-9]{0,16}', run_id) or not re.fullmatch(r'[a-f0-9]{40}', head)):
        return ()
    started, completed = _writer_window(window)
    if completed is None or completed > at:
        raise ValueError('GORICAL_SCORE_OBSERVER_COMPLETION_WINDOW')
    recent = (at.astimezone(JST).date() - timedelta(days=1)).isoformat()
    if completed.astimezone(JST).date().isoformat() < recent:
        return ()
    late = []
    for day in _observer_prior_days(repo, index, completed):
        if day >= recent:
            continue
        store = official.RecordStore(repo, day, index_commit=index)
        for versions in store.index['results'].values():
            found = next((row for row in reversed(versions)
                          if row['producer_run_id'] == run_id and row['producer_commit'] == head
                          and started <= _aware(row['observed_at']) <= at
                          and _aware(row['observed_at']) < completed + timedelta(seconds=1)), None)
            if found is not None:
                store.read_cipher(found)
                late.append(day)
                break
    return tuple(sorted(late))


def _has_partial_settlement_result(repo, index, days, at, window):
    run_id = os.getenv('GORICAL_RESULT_COMPLETION_RUN_ID', '')
    head = os.getenv('GORICAL_RESULT_COMPLETION_HEAD_SHA', '')
    if (os.getenv('GITHUB_EVENT_NAME') != 'workflow_run' or os.getenv('GITHUB_JOB') != 'official-score'
            or not re.fullmatch(r'[1-9][0-9]{0,16}', run_id) or not re.fullmatch(r'[a-f0-9]{40}', head)):
        raise ValueError('GORICAL_SCORE_UNTRUSTED_PARTIAL_SETTLEMENT')
    started, completed = _writer_window(window)
    if completed is None or completed > at:
        raise ValueError('GORICAL_SCORE_PARTIAL_SETTLEMENT_WINDOW')
    for day in days:
        store = official.RecordStore(repo, day, index_commit=index)
        for versions in store.index['results'].values():
            match = next((row for row in versions
                          if row['kind'] == 'result' and row['producer_run_id'] == run_id
                          and row['producer_commit'] == head
                          and started <= _aware(row['observed_at']) <= at
                          and _aware(row['observed_at']) < completed + timedelta(seconds=1)), None)
            if match is not None:
                store.read_cipher(match)
                return True
    return False


def _recent_days(at):
    today = at.astimezone(JST).date()
    return ((today - timedelta(days=1)).isoformat(), today.isoformat())


def _read_days(at):
    target = os.environ.get('GORICAL_SCORE_DAY', '')
    if target:
        day = checked_day(target)
        if os.environ['GITHUB_EVENT_NAME'] != 'workflow_dispatch' or day > at.astimezone(JST).date():
            raise ValueError('GORICAL_SCORE_DAY_NOT_AUTHORIZED')
        return (day.isoformat(),)
    return _recent_days(at)


def _comparison_days(at):
    first = os.environ.get('GORICAL_COMPARISON_FROM', '')
    last = os.environ.get('GORICAL_COMPARISON_TO', '')
    if not first and not last:
        return ()
    if (os.environ['GITHUB_EVENT_NAME'] != 'workflow_dispatch' or not first or not last
            or os.environ.get('GORICAL_SCORE_DAY')):
        raise ValueError('GORICAL_COMPARISON_PERIOD_NOT_AUTHORIZED')
    start, end = checked_day(first), checked_day(last)
    span = (end - start).days + 1
    if not 1 <= span <= MAX_PERIOD_DAYS or end > at.astimezone(JST).date():
        raise ValueError('GORICAL_COMPARISON_PERIOD_OUT_OF_RANGE')
    return tuple((start + timedelta(days=offset)).isoformat() for offset in range(span))


def _nightly_ticket_review_days(at):
    today = at.astimezone(JST).date()
    if today <= checked_day(matched_comparison_study()['last_day']):
        return ()
    return tuple((today - timedelta(days=offset)).isoformat()
                 for offset in range(NIGHTLY_TICKET_REVIEW_DAYS, 0, -1))


def _evaluate_period(repo, index, code_sha, private, days, at, *, strict_result_clock=False):
    from race_ai.gorical.prospective_rollup import summarize_common_matched_days, summarize_matched_days

    matched, common, daily = {}, {}, []
    for day in days:
        origin_holds = Counter()
        retained = verify_day_records(repo, index, day, holds=origin_holds)
        result = run_settlement(repo, day, index, private, retained, now=lambda: at,
                                matched_days=matched, common_matched_days=common,
                                strict_result_clock=strict_result_clock)
        comparison = result['comparison']
        daily.append(dict(day_jst=day, records_read=result['counts']['records_read'],
                          verified_unmatched_skipped=result['counts']['verified_unmatched_skipped'],
                          prepared_races=comparison.get('prepared_races', 0),
                          eligible_matches=comparison['eligible_matches'],
                          prepared_by_arm=comparison.get('prepared_by_arm', {}),
                          status=comparison.get('status'),
                          origin_holds=dict(origin_holds), settlement_holds=result['coverage'],
                          comparison_holds=comparison.get('coverage', {}),
                          input_evaluation_sha256=result['evaluation_sha256']))
    if common.keys() != set(days):
        raise ValueError('GORICAL_MATCHED_COMMON_COHORT_INCOMPLETE')
    groups = summarize_matched_days(matched)
    report = dict(schema='GORICAL_MATCHED_OFFICIAL_PERIOD_V1',
                  scope='REPLAY_OF_OFFICIAL_RESULTS_FOR_INDEPENDENT_PRE_CUTOFF_MATCHED_INPUTS',
                  first_day=days[0], last_day=days[-1], days=daily,
                  prepared_races=sum(row['prepared_races'] for row in daily),
                  eligible_matches=sum(row['eligible_matches'] for row in daily),
                  paired_jst_days=sum(row['eligible_matches'] > 0 for row in daily),
                  status='MATCHED_RESULTS_SCORED' if groups else 'HELD_NO_MATCHED_OFFICIAL_RESULTS',
                  confidence_interval_method='PAIRED_JST_DAY_BOOTSTRAP', model_comparisons=groups,
                  common_cohort=summarize_common_matched_days(common))
    proof = dict(report=report, code_sha=code_sha, official_index_commit=index)
    evaluation = dict(proof, observed_at=at.isoformat(), evaluation_sha256=digest(proof))
    _check_matched_evaluation(evaluation, dict(first_day=days[0], last_day=days[-1]),
                              closed=strict_result_clock)
    return evaluation


def _review_matched_period(repo, index, code, private, at):
    study = matched_comparison_study()
    first, last = (checked_day(study[key]) for key in ('first_day', 'last_day'))
    if at < _matched_review_opens(study):
        return dict(state='HELD_MATCHED_COMPARISON_WINDOW_OPEN', first_day=study['first_day'], last_day=study['last_day'])
    scope = period_review_scope(repo, index, study)
    source = dict(official_index_commit=index, input_tree_sha256=scope)
    existing = read_matched_period_review(repo, index, study, scope)
    if existing is not None:
        return dict(state='MATCHED_COMPARISON_PERIOD_ALREADY_REVIEWED', **source,
                    retained_evidence_sha256=existing['evidence_sha256'])

    final_day = official.RecordStore(repo, last.isoformat(), index_commit=index).index
    if not any(final_day['results'].values()):
        return dict(state='HELD_MATCHED_COMPARISON_FINAL_DAY_RESULTS', **source)

    days = tuple((first + timedelta(days=offset)).isoformat() for offset in range((last - first).days + 1))
    try:
        evaluation = _evaluate_period(repo, index, code, private, days, at, strict_result_clock=True)
    except OfficialResultClockPending:
        return dict(state='HELD_MATCHED_COMPARISON_RESULT_CLOCK', **source)
    report = evaluation['report']
    retry = [row['day_jst'] for row in report['days']
             if row['origin_holds'] or _RETRY_MATCHED_RESULT_HOLDS.intersection(row['settlement_holds'])]
    public = score_privacy.public_matched_evaluation(evaluation)
    _check_matched_evaluation(public, study)
    evidence = dict(report=public['report'], evaluation_sha256=public['evaluation_sha256'], **source)
    if retry:
        return dict(state='HELD_MATCHED_COMPARISON_READBACK', readback_held_days=retry, **evidence)
    sealed = score_privacy.seal_score_metrics(repo, last.isoformat(), report_ref=public['evaluation_sha256'],
                                               scope=score_privacy.PERIOD_METRICS_SCOPE,
                                               observed_at=public['observed_at'], metrics=evaluation)
    saved = append_matched_period_review(repo, index, study, scope, public, encrypted_metrics=sealed)
    return dict(state='MATCHED_COMPARISON_PERIOD_EVALUATED', saved=saved, **evidence)


def _matched_result_review_due(result_notice, study, at):
    if result_notice is None:
        return False
    first, last = (checked_day(study[key]) for key in ('first_day', 'last_day'))
    return first <= checked_day(result_notice['day']) <= last and at >= _matched_review_opens(study)


def _plan_matched_observer_review(repo, index, at, *, result_notice=None):
    event = os.getenv('GITHUB_EVENT_NAME')
    study = matched_comparison_study()
    from_observer = (event == 'workflow_run' and os.getenv('GORICAL_MATCHED_OBSERVER_SIGNAL') == 'true'
                     and at >= _matched_review_opens(study))
    from_result = event == 'repository_dispatch' and _matched_result_review_due(result_notice, study, at)
    if not (from_observer or from_result):
        return
    try:
        if from_observer:
            _verify_matched_observer(at)
        scope = period_review_scope(repo, index, study)
        ready = False
        if read_matched_period_review(repo, index, study, scope) is None:
            last = official.RecordStore(repo, study['last_day'], index_commit=index).index
            ready = any(last['results'].values())
        with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
            print(f'matched_observer_review={str(ready).lower()}', file=output)
    except (GitCipherArchiveError, KeyError, OSError, TypeError, ValueError) as error:
        print(json.dumps(dict(state='HELD_MATCHED_OBSERVER_REVIEW_PLAN', error_type=type(error).__name__)), flush=True)


def _has_official_revision(counts):
    return counts['verified_originals'] > 0 and counts['result_revisions_in_index'] > 0


def _future_pace_plan(index, target):
    registration, scope = target
    return dict(official_index_commit=index, registration_sha256=registration['evidence_sha256'],
                input_tree_sha256=scope)


def _read_nightly_future_pace_plan(raw):
    if type(raw) is not str or not 0 < len(raw) <= 512:
        raise ValueError('GORICAL_NIGHTLY_FUTURE_PACE_PLAN')
    plan = json.loads(raw)
    lengths = {'official_index_commit': 40, 'registration_sha256': 64, 'input_tree_sha256': 64}
    if (type(plan) is not dict or plan.keys() != lengths.keys()
            or any(type(plan[key]) is not str or not re.fullmatch(f'[a-f0-9]{{{size}}}', plan[key])
                   for key, size in lengths.items())):
        raise ValueError('GORICAL_NIGHTLY_FUTURE_PACE_PLAN')
    return plan


def _future_pace_plan_worker(output, repo, index, at):
    with output:
        try:
            target = next_closed_future_review(repo, index, at)
            output.send(_future_pace_plan(index, target) if target is not None else None)
        except (GitCipherArchiveError, KeyError, OSError, TypeError, ValueError):
            return


def _publish_nightly_future_pace_plan(repo, index, at):
    from race_ai.gorical.comparators import _bounded_worker

    try:
        result = _bounded_worker(_future_pace_plan_worker, (repo, index, at), 8)
        if result is None:
            return
        payload = json.dumps(result, separators=(',', ':'), allow_nan=False)
        plan = _read_nightly_future_pace_plan(payload)
        if plan['official_index_commit'] != index:
            raise ValueError('GORICAL_NIGHTLY_FUTURE_PACE_PLAN_INDEX')
        with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
            print('nightly_future_pace_plan=' + payload, file=output)
    except (GitCipherArchiveError, KeyError, OSError, TypeError, ValueError) as error:
        print(json.dumps(dict(state='HELD_NIGHTLY_FUTURE_PACE_PLAN', error_type=type(error).__name__)),
              file=sys.stderr, flush=True)


def _run_nightly_future_pace_review(repo, current, code, private, at, plan):
    planned = plan['official_index_commit']
    if planned != current and _cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                                   planned, current, okay=True)[0] != 0:
        raise ValueError('GORICAL_NIGHTLY_FUTURE_PACE_PLAN_LINEAGE')
    target = next_closed_future_review(repo, planned, at)
    if target is None or _future_pace_plan(planned, target) != plan:
        raise ValueError('GORICAL_NIGHTLY_FUTURE_PACE_PLAN_BINDING')
    if planned != current and next_closed_future_review(repo, current, at) != target:
        return dict(state='NIGHTLY_FUTURE_PACE_PLAN_STALE')
    return _review_future_pace(repo, planned, code, private, at, target=target)


def _review_future_pace(repo, index, code, private, at, *, target=None):
    if target is None:
        target = next_closed_future_review(repo, index, at)
    if target is None:
        return dict(state='NO_NEW_CLOSED_PACE_WINDOW', official_index_commit=index)
    registration, scope = target
    days, readbacks = [], []
    first, last = (checked_day(registration[key]) for key in ('first_day', 'last_day'))
    for offset in range((last - first).days + 1):
        day = (first + timedelta(days=offset)).isoformat()
        holds = Counter()
        retained = verify_day_records(repo, index, day, holds=holds)
        try:
            scored = run_settlement(repo, day, index, private, retained, now=lambda: at, pace_only=True)
        except (KeyError, OSError, TypeError, ValueError):
            readbacks.append(dict(day=day, state='HELD_OFFICIAL_REPLAY'))
            continue
        result = scored.get('pace_prospective', {})
        found = result.get('cohorts', ())
        if len(found) > 1 or (found and found[0]['registration_sha256'] != registration['evidence_sha256']):
            raise ValueError('GORICAL_FUTURE_REVIEW_WRONG_REGISTRATION')
        pace_holds = result.get('holds', {})
        result_holds = {reason: count for reason, count in scored.get('coverage', {}).items()
                        if reason in _RETRY_PACE_RESULT_HOLDS}
        if not holds and not result_holds and not (pace_holds.keys() - {'pace_independent_readback_held'}):
            days.append(found[0] if found else summarize_pace_day(registration, day, []))
        readbacks.append(dict(day=day, origin_holds=dict(holds), result_holds=result_holds, pace_holds=pace_holds))
    report = combine_future_pace(registration, days, observed_at=at)
    saved = (append_future_review(repo, index, code, registration, scope, report, private_pem=private)
             if not report['missing_days']
             else dict(written=False))
    return dict(report=public_future_review_report(report), saved=saved, official_index_commit=index,
                input_tree_sha256=scope, daily_readbacks=readbacks)


def _review_ordered_mc_period(repo, index, code, private, at):
    from race_ai.gorical.ordered_mc_prospective import combine_ordered_mc_period

    study = ordered_mc_calibration_study()
    first, last = (checked_day(study[key]) for key in ('first_day', 'last_day'))
    if at.astimezone(JST).date() <= last:
        return dict(state='HELD_FUTURE_WINDOW_OPEN')
    scope = ordered_mc_review_scope(repo, index, study)
    existing = read_ordered_mc_review(repo, index, study, scope, private_pem=private)
    if existing is not None:
        return dict(state='ORDERED_MC_PERIOD_ALREADY_REVIEWED', official_index_commit=index, input_tree_sha256=scope,
                    public_review_sha256=public_ordered_review_evidence(existing))

    days, readbacks = {}, []
    for offset in range((last - first).days + 1):
        day = (first + timedelta(days=offset)).isoformat()
        origin_holds = Counter()
        try:
            retained = verify_day_records(repo, index, day, holds=origin_holds)
            scored = run_settlement(repo, day, index, private, retained, now=lambda: at, ordered_mc_only=True)
        except (GitCipherArchiveError, KeyError, OSError, TypeError, ValueError):
            readbacks.append(dict(day=day, state='HELD_OFFICIAL_REPLAY'))
            continue
        result_holds = {reason: count for reason, count in scored.get('coverage', {}).items()
                        if reason in _RETRY_PACE_RESULT_HOLDS}
        daily = scored.get('ordered_mc_calibration_prospective')
        coverage = daily['coverage'] if daily is not None else {}
        if not origin_holds and not result_holds and not coverage.get('pending', 0):
            days[day] = daily
        readbacks.append(dict(day=day, origin_holds=dict(origin_holds), result_holds=result_holds, coverage=coverage))

    report = combine_ordered_mc_period(days, observed_at=at)
    saved = (append_ordered_mc_review(repo, index, code, study, scope, report, private_pem=private)
             if not report['missing_days'] else dict(written=False))
    return dict(report=public_ordered_review_report(report), saved=saved, official_index_commit=index,
                input_tree_sha256=scope, daily_readbacks=readbacks)


def _log_ordered_mc_review(repo, index, code, private, at):
    try:
        ordered = _review_ordered_mc_period(repo, index, code, private, at)
    except (GitCipherArchiveError, KeyError, OSError, TypeError, ValueError) as error:
        ordered = dict(state='HELD_ORDERED_MC_PERIOD_REVIEW', error_type=type(error).__name__)
    print(json.dumps(dict(ordered_mc_calibration_review=ordered), sort_keys=True, allow_nan=False), flush=True)


def _ordered_result_review_due(notice, at, *, scheduled=False):
    if notice is None and not scheduled:
        return False
    study = ordered_mc_calibration_study()
    last = checked_day(study['last_day'])
    return last < at.astimezone(JST).date() and (
        scheduled or checked_day(study['first_day']) <= checked_day(notice['day']) <= last)


def _publish_ordered_result_review(repo, index, private, notice, at, *, scheduled=False):
    due = _ordered_result_review_due(notice, at, scheduled=scheduled)
    if not due and not scheduled:
        return
    try:
        pending = False
        if due:
            study = ordered_mc_calibration_study()
            scope = ordered_mc_review_scope(repo, index, study)
            pending = read_ordered_mc_review(repo, index, study, scope, private_pem=private) is None
        if pending or scheduled:
            # The scheduled job retries a missing plan and skips a definitive hold.
            with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                print('ordered_result_review=' + ('true' if pending else 'false'), file=output)
    except (GitCipherArchiveError, KeyError, OSError, TypeError, ValueError) as error:
        print(json.dumps(dict(state='HELD_ORDERED_RESULT_REVIEW_PLAN', error_type=type(error).__name__)), flush=True)


def _verify_future_review_trigger(repo):
    from scripts.keirin_gorical_retain_pace import _runtime

    _runtime(SimpleNamespace(repo=str(repo), upstream_run=os.environ['UPSTREAM_PACE_RUN_ID'],
                             upstream_attempt=os.environ['UPSTREAM_PACE_RUN_ATTEMPT'],
                             upstream_sha=os.environ['UPSTREAM_PACE_HEAD_SHA']))


def _publish_retained_pace_replay(repo, index, code, private, at):
    try:
        plan = plan_retained_pace_replay(repo, index, code, at=at, private_pem=private)
        if plan is not None:
            with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                print('retained_pace_replay=' + json.dumps(plan, separators=(',', ':'), allow_nan=False), file=output)
    except (GitCipherArchiveError, KeyError, OSError, TypeError, ValueError) as error:
        print(json.dumps(dict(state='HELD_RETAINED_PACE_REPLAY_PLAN', error_type=type(error).__name__)), flush=True)


def _publish_checkpoint_audit(repo, index, days, at, result_notice):
    try:
        from race_ai.gorical.prospective_checkpoints import CHECKPOINT_DAY, plan_checkpoint_audit

        if CHECKPOINT_DAY not in days:
            return
        event = os.environ['GITHUB_EVENT_NAME']
        completion = None
        if event == 'workflow_run':
            run_id = os.environ.get('GORICAL_RESULT_COMPLETION_RUN_ID', '')
            head_sha = os.environ.get('GORICAL_RESULT_COMPLETION_HEAD_SHA', '')
            if not re.fullmatch(r'[1-9][0-9]{0,16}', run_id) or not re.fullmatch(r'[a-f0-9]{40}', head_sha):
                return
            completion = dict(run_id=run_id, head_sha=head_sha)
        elif event != 'repository_dispatch':
            return
        # The authenticated settled notice has no result payload. It wakes the
        # pinned archive check without supplying the day or any revision.
        plan = plan_checkpoint_audit(repo, CHECKPOINT_DAY, index, at=at, result_notice=result_notice,
                                     completion=completion,
                                     settlement_wakeup=event == 'repository_dispatch' and result_notice is None)
        if plan is not None:
            with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                print('checkpoint_audit=' + json.dumps(plan, separators=(',', ':'), allow_nan=False), file=output)
    except (GitCipherArchiveError, ImportError, KeyError, OSError, TypeError, ValueError) as error:
        print(json.dumps(dict(state='HELD_CHECKPOINT_AUDIT_PLAN', error_type=type(error).__name__)), flush=True)


def _publish_lap_segment_audit(repo, index, days, private, at):
    event = os.environ['GITHUB_EVENT_NAME']
    if event == 'workflow_run' and not (
        re.fullmatch(r'[1-9][0-9]{0,16}', os.environ.get('GORICAL_RESULT_COMPLETION_RUN_ID', ''))
        and re.fullmatch(r'[a-f0-9]{40}', os.environ.get('GORICAL_RESULT_COMPLETION_HEAD_SHA', ''))
    ):
        return
    if event not in ('repository_dispatch', 'workflow_run', 'schedule', 'push'):
        return
    try:
        from race_ai.gorical.lap_segment_registration import plan_lap_segment_audit

        plans = []
        for day in dict.fromkeys(days):
            try:
                plan = plan_lap_segment_audit(repo, day, index, at=at, private_pem=private,
                                             approved_video_only=event == 'push')
            except (ImportError, KeyError, OSError, TypeError, ValueError) as error:
                print(json.dumps(dict(state='HELD_LAP_SEGMENT_AUDIT_PLAN', day_jst=day,
                                      error_type=type(error).__name__)), flush=True)
                continue
            if plan is not None:
                plans.append(plan)
        if plans:
            with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                print('lap_segment_audits=' + json.dumps(plans, separators=(',', ':'), allow_nan=False), file=output)
    except (ImportError, KeyError, OSError) as error:
        print(json.dumps(dict(state='HELD_LAP_SEGMENT_AUDIT_PLAN', error_type=type(error).__name__)), flush=True)


def _publish_joint_finish_score(repo, index, days, at, result_notice=None):
    if os.environ.get('GITHUB_JOB') != 'official-score':
        return
    try:
        from race_ai.gorical.joint_finish_auto import DAY, EVENTS, plan_joint_finish_score

        event = os.environ['GITHUB_EVENT_NAME']
        if DAY not in days or event not in EVENTS or os.getenv(NIGHTLY_SOURCE):
            return
        completion = None
        if event == 'workflow_run':
            run_id = os.environ.get('GORICAL_RESULT_COMPLETION_RUN_ID', '')
            head_sha = os.environ.get('GORICAL_RESULT_COMPLETION_HEAD_SHA', '')
            if not re.fullmatch(r'[1-9][0-9]{0,16}', run_id) or not re.fullmatch(r'[a-f0-9]{40}', head_sha):
                return
            completion = dict(run_id=run_id, head_sha=head_sha)
        plan = plan_joint_finish_score(repo, index, at=at, notice=result_notice, completion=completion)
        if plan is not None:
            with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                print('joint_finish_request=' + json.dumps(plan, separators=(',', ':'), allow_nan=False), file=output)
    except (GitCipherArchiveError, ImportError, KeyError, OSError, TypeError, ValueError) as error:
        print(json.dumps(dict(state='HELD_JOINT_FINISH_SCORE_PLAN', error_type=type(error).__name__)), flush=True)


def _publish_weather_result_plan(repo, index, days, at):
    if os.environ['GITHUB_EVENT_NAME'] not in ('repository_dispatch', 'workflow_run'):
        return
    recent = _recent_days(at)
    days = tuple(day for day in days if day in recent)
    if not days:
        return
    try:
        from race_ai.gorical.weather_trial_auto import result_plan

        plan = result_plan(repo, days, index, at=at)
        if plan is not None:
            with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                print('weather_result_plan=' + json.dumps(plan, separators=(',', ':'), allow_nan=False), file=output)
    except (GitCipherArchiveError, ImportError, KeyError, OSError, TypeError, ValueError) as error:
        print(json.dumps(dict(state='HELD_WEATHER_RESULT_PLAN', error_type=type(error).__name__)), flush=True)


def _publish_registered_history_score(repo, index, days, at, private):
    if os.getenv('GITHUB_JOB') != 'official-score':
        return
    try:
        from race_ai.gorical import certified_history_auto as auto
        from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
    except ImportError as error:
        print(json.dumps(dict(state='HELD_REGISTERED_HISTORY_PLAN', error_type=type(error).__name__)), flush=True)
        return

    if os.getenv('GITHUB_EVENT_NAME') not in auto.EVENTS:
        return
    for day, output_name, enrollment_for in (
            (auto.DAY, 'registered_history_request', lambda _repo: auto.LEGACY_CAPTURE),
            (auto.DATED_DAY, 'dated_venue_history_request', auto.read_dated_capture_pin)):
        if day not in days:
            continue
        try:
            enrollment = enrollment_for(repo)
            if enrollment is None:
                continue
            plan = auto.plan_registered_history_score(repo, index, at=at, enrollment=enrollment)
            if plan is None:
                continue
            retained = auto.find_retained_history_score(GitHubEvidenceClient(), plan, private, enrollment=enrollment)
            if retained is not None and auto.archive_ancestor(repo, retained['retained_result_archive_commit'], index):
                print(json.dumps(dict(state='REGISTERED_OLDER_HISTORY_ALREADY_SCORED', **retained)), flush=True)
                continue
            with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                print(output_name + '=' + json.dumps(plan, separators=(',', ':')), file=output)
        except (ImportError, OSError, KeyError, TypeError, ValueError) as error:
            print(json.dumps(dict(state='HELD_REGISTERED_HISTORY_PLAN', error_type=type(error).__name__)), flush=True)


def _publish_editorial_results_plan(repo, index, days, *, result_race=None):
    if os.getenv('GITHUB_JOB') != 'official-score':
        return
    try:
        from race_ai.gorical import editorial_winner as winner

        ids = {path.stem for path in (repo / winner._REGISTRATION_DIRECTORY).glob('*.json')
               if re.fullmatch(r'20[0-9]{10}', path.stem)} | {winner.RACE_ID}
        if result_race is not None:
            ids.intersection_update({result_race})
        compiled_days = {f'{race[:4]}-{race[4:6]}-{race[6:8]}' for race in ids}
        selected = [day for day in days if day in compiled_days]
        if not selected:
            return
        plan = dict(official_index_commit=index, days=selected)
        with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
            print('editorial_result_plan=' + json.dumps(plan, separators=(',', ':')), file=output)
    except (ImportError, OSError, KeyError, TypeError, ValueError) as error:
        print(json.dumps(dict(state='HELD_REGISTERED_EDITORIAL_PLAN', error_type=type(error).__name__)), flush=True)


def _trajectory_evidence(day, index, code_sha, public_report, counts):
    """Bind safe trajectory denominators to the daily public score revision."""
    if type(counts) is not dict or counts.keys() != _TRAJECTORY_COUNTS or any(
        type(value) is not int or value < 0 for value in counts.values()
    ):
        return None
    verified = counts['verified_originals']
    late = counts['late_half_lap_forecast_races']
    final = counts['independent_final_lap_forecast_races']
    early = counts['independent_early_half_lap_forecast_races']
    timing_scored = counts['official_late_half_lap_scored_races']
    rider_starts = counts['official_late_half_lap_scored_rider_starts']
    denominators = public_report['counts']
    scored = denominators.get('scored')
    evaluation = public_report['evaluation_sha256']
    inputs = public_report['input_binding_sha256']
    if (public_report['day_jst'] != day or verified != denominators.get('verified_originals')
            or type(scored) is not int or not 0 <= scored <= verified
            or not early <= final <= late <= verified
            or timing_scored > min(late, scored) or not timing_scored <= rider_starts <= 9 * timing_scored
            or any(not re.fullmatch(r'[a-f0-9]{40}', commit) for commit in (index, code_sha))
            or any(not re.fullmatch(r'[a-f0-9]{64}', value) for value in (evaluation, inputs))):
        return None
    body = dict(schema='GORICAL_DAILY_TRAJECTORY_COVERAGE_V1', day_jst=day,
                official_index_commit=index, scoring_code_commit=code_sha,
                scoring_evaluation_sha256=evaluation, input_binding_sha256=inputs, counts=dict(counts))
    return dict(body, evidence_sha256=digest(body))


def main():
    try:
        job = os.getenv('GITHUB_JOB')
        if (job not in ('official-score', 'comparison-period', 'ordered-result-review', MATCHED_RESULT_JOB,
                       RIDER_AUDIT_JOB, NIGHTLY_FUTURE_PACE_JOB)
                or any(os.getenv(key) != value for key, value in GENUINE_RUNTIME.items() if key != 'GITHUB_JOB')):
            raise ValueError('GORICAL_SCORE_UNTRUSTED_RUNTIME')
        at = datetime.now(timezone.utc)
        result_notice = _verify_event(at)
        event = os.environ['GITHUB_EVENT_NAME']
        scheduled = event == 'schedule' or bool(os.getenv(NIGHTLY_SOURCE))
        observation_push = event == 'push'
        lap_push_days = ()
        review_matched_result = job == MATCHED_RESULT_JOB
        review_ordered_result = job == 'ordered-result-review'
        comparison_days = _comparison_days(at)
        ticket_policy_replay = os.getenv('GORICAL_TICKET_POLICY_REPLAY') == 'true'
        rider_state_audit = os.getenv('GORICAL_RIDER_STATE_AUDIT') == 'true'
        rider_revision_screen = os.getenv('GORICAL_RIDER_STATE_REVISION_SCREEN') == 'true'
        nightly_rider_audit = job == RIDER_AUDIT_JOB
        nightly_rider_result = has_admitted_late_rider_result(os.environ, result_notice, now=at)
        if nightly_rider_result and not nightly_rider_audit:
            raise ValueError('GORICAL_NIGHTLY_RIDER_RESULT_WRONG_JOB')
        if nightly_rider_audit:
            if not (scheduled or nightly_rider_result) or not rider_state_audit or os.getenv('GORICAL_SCORE_DAY'):
                raise ValueError('GORICAL_NIGHTLY_RIDER_AUDIT_UNTRUSTED_SCOPE')
            comparison_days = _recent_days(at)[:1]
        audit_slots = None
        audit_scope = ''
        audit_result_revision = ''
        if event == 'workflow_dispatch' and os.getenv('GITHUB_EVENT_PATH'):
            inputs = _github_event().get('inputs')
            if inputs is not None:
                if type(inputs) is not dict or type(inputs.get('rider_state_audit_slots', '')) is not str:
                    raise ValueError('GORICAL_RIDER_STATE_AUDIT_SLOTS')
                audit_scope = inputs.get('rider_state_audit_slots', '')
                audit_result_revision = inputs.get('rider_state_audit_result_revision', '')
                if type(audit_result_revision) is not str:
                    raise ValueError('GORICAL_RIDER_STATE_AUDIT_RESULT_REVISION')
        if audit_scope:
            from race_ai.gorical.rider_state_audit import AUDIT_LIMIT

            if not rider_state_audit or event != 'workflow_dispatch' or len(audit_scope) > AUDIT_LIMIT * 65 - 1:
                raise ValueError('GORICAL_RIDER_STATE_AUDIT_SLOTS_REQUIRE_MANUAL_SINGLE_DAY')
            audit_slots = tuple(audit_scope.split(','))
        if audit_result_revision and (not audit_slots or not re.fullmatch(r'[a-f0-9]{64}', audit_result_revision)):
            raise ValueError('GORICAL_RIDER_STATE_AUDIT_RESULT_REVISION_REQUIRES_MANUAL_SLOTS')
        comparison_metrics = os.getenv('GORICAL_COMPARISON_METRICS')
        champion_revision = os.getenv('GORICAL_CHAMPION_SCORE_REVISION')
        if champion_revision and (
                event != 'workflow_dispatch' or job != 'comparison-period' or len(comparison_days) != 1
                or not re.fullmatch(r'[a-f0-9]{64}', champion_revision) or not comparison_metrics
                or rider_state_audit or rider_revision_screen or ticket_policy_replay):
            raise ValueError('GORICAL_CHAMPION_MONITOR_REQUIRES_ONE_DATE_AND_ONE_SAVED_SCORE')
        if rider_state_audit:
            manual_audit = event == 'workflow_dispatch' and job == 'comparison-period'
            if (not (nightly_rider_audit or manual_audit) or len(comparison_days) != 1
                    or ticket_policy_replay or not comparison_metrics):
                raise ValueError('GORICAL_RIDER_STATE_AUDIT_REQUIRES_ONE_DAY_AND_ENCRYPTED_OUTPUT')
        if rider_revision_screen and (event != 'workflow_dispatch' or job != 'comparison-period'
                                      or len(comparison_days) != 1 or rider_state_audit or ticket_policy_replay
                                      or not comparison_metrics):
            raise ValueError('GORICAL_RIDER_REVISION_SCREEN_REQUIRES_MANUAL_ONE_DAY_AND_ENCRYPTED_OUTPUT')
        nightly_ticket = scheduled and job == TICKET_REVIEW_JOB and ticket_policy_replay
        if nightly_ticket:
            if os.getenv('GORICAL_SCORE_DAY'):
                raise ValueError('GORICAL_TICKET_POLICY_NIGHTLY_MANUAL_DAY')
            comparison_days = _nightly_ticket_review_days(at)
            if not comparison_days:
                print(json.dumps(dict(state='HELD_REGISTERED_COMPARISON_OPEN')), flush=True)
                return 0
        if bool(comparison_days) != (job in ('comparison-period', RIDER_AUDIT_JOB)):
            raise ValueError('GORICAL_SCORE_WRONG_JOB_FOR_SCOPE')
        if ticket_policy_replay:
            if not comparison_days or checked_day(comparison_days[-1]) >= at.astimezone(JST).date():
                raise ValueError('GORICAL_TICKET_POLICY_REPLAY_REQUIRES_CLOSED_DAYS')
            if not comparison_metrics:
                raise ValueError('GORICAL_TICKET_POLICY_REPLAY_REQUIRES_ENCRYPTED_OUTPUT')
        days = comparison_days or _read_days(at)
        if result_notice is not None:
            days = (result_notice['day'],)
        code_sha = os.getenv('GITHUB_SHA', '')
        repo = Path(os.environ['GITHUB_WORKSPACE']).resolve()
        review_future = os.getenv('GORICAL_PACE_CLOSED_CHECK') == 'true'
        future_pace_plan = None
        if job == NIGHTLY_FUTURE_PACE_JOB:
            if (not scheduled or result_notice is not None or review_future or comparison_days
                    or ticket_policy_replay or rider_state_audit or rider_revision_screen or champion_revision
                    or comparison_metrics or os.getenv('GORICAL_SCORE_DAY')
                    or os.getenv('GORICAL_PARTIAL_SETTLEMENT_WINDOW')):
                raise ValueError('GORICAL_NIGHTLY_FUTURE_PACE_WRONG_SCOPE')
            future_pace_plan = _read_nightly_future_pace_plan(os.getenv(NIGHTLY_FUTURE_PACE_PLAN))
        elif NIGHTLY_FUTURE_PACE_PLAN in os.environ:
            raise ValueError('GORICAL_NIGHTLY_FUTURE_PACE_WRONG_JOB')
        if review_matched_result:
            if scheduled or review_future or os.getenv('GORICAL_SCORE_DAY') or os.getenv('GORICAL_PARTIAL_SETTLEMENT_WINDOW'):
                raise ValueError('GORICAL_MATCHED_REVIEW_WRONG_OBSERVER_SCOPE')
            study = matched_comparison_study()
            if event == 'workflow_run':
                if at < _matched_review_opens(study):
                    return 0
                _verify_matched_observer(at)
            elif event != 'repository_dispatch' or not _matched_result_review_due(result_notice, study, at):
                raise ValueError('GORICAL_MATCHED_REVIEW_WRONG_OBSERVER_SCOPE')
        nightly_comparison = nightly_ticket or nightly_rider_audit
        if scheduled and not nightly_comparison and (job not in ('official-score', 'ordered-result-review',
                                                                 NIGHTLY_FUTURE_PACE_JOB)
                                                     or os.environ.get('GORICAL_SCORE_DAY') or review_future):
            raise ValueError('GORICAL_SCORE_WRONG_JOB_FOR_MATCHED_REVIEW')
        if review_ordered_result and not _ordered_result_review_due(result_notice, at, scheduled=scheduled):
            if scheduled:
                print(json.dumps(dict(ordered_mc_calibration_review=dict(state='HELD_FUTURE_WINDOW_OPEN'))),
                      flush=True)
                return 0
            raise ValueError('GORICAL_SCORE_WRONG_JOB_FOR_ORDERED_RESULT_REVIEW')
        if review_future:
            if job != 'official-score' or result_notice is not None or os.environ.get('GORICAL_SCORE_DAY'):
                raise ValueError('GORICAL_SCORE_WRONG_JOB_FOR_FUTURE_PACE')
            _verify_future_review_trigger(repo)
        if not re.fullmatch(r'[a-f0-9]{40}', code_sha) or _cmd(repo, 'rev-parse', '--verify', 'HEAD')[1] != code_sha:
            raise ValueError('GORICAL_SCORE_CHECKOUT_MISMATCH')
        if nightly_rider_audit:
            try:
                retained = has_verified_rider_audit(days[0], code_sha)
            except (OSError, TypeError, KeyError, ValueError) as error:
                print(json.dumps(dict(state='HELD_NIGHTLY_RIDER_RETENTION_LOOKUP',
                                      error_type=type(error).__name__)), flush=True)
                return 0
            if retained:
                print(json.dumps(dict(state='NIGHTLY_RIDER_AUDIT_ALREADY_VERIFIED', day_jst=days[0])), flush=True)
                return 0
        if nightly_ticket:
            try:
                retained = has_verified_ticket_review(days[-1], code_sha)
            except (OSError, TypeError, KeyError, ValueError) as error:
                print(json.dumps(dict(state='HELD_NIGHTLY_TICKET_RETENTION_LOOKUP',
                                      error_type=type(error).__name__)), flush=True)
                return 0
            if retained:
                print(json.dumps(dict(state='NIGHTLY_TICKET_REVIEW_ALREADY_VERIFIED', day_jst=days[-1])), flush=True)
                return 0
        private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        if not private:
            raise ValueError('GORICAL_SCORE_OWNER_KEY_REQUIRED')
        if observation_push:
            if job != 'official-score' or scheduled or review_future:
                raise ValueError('GORICAL_OBSERVATION_WRONG_JOB_FOR_PUSH')
            days, lap_push_days = _observation_push_days(repo, code_sha, at)
            if not (days or lap_push_days):
                return 0
        index = official.fetch_partial_head(repo, with_ancestry=True)
        if future_pace_plan is not None:
            future = _run_nightly_future_pace_review(repo, index, code_sha, private, datetime.now(timezone.utc),
                                                     future_pace_plan)
            print(json.dumps(dict(future_pace_review=future), sort_keys=True, allow_nan=False), flush=True)
            return 0
        if champion_revision:
            from race_ai.gorical.champion_monitor import read_champion_monitor

            observed, ciphertext = read_champion_monitor(repo, index, days[0], champion_revision, private)
            with Path(comparison_metrics).open('xb') as stream:
                stream.write(ciphertext)
            print(json.dumps(dict(champion_monitor=observed), sort_keys=True, allow_nan=False), flush=True)
            return 0
        if nightly_ticket:
            latest = official.RecordStore(repo, days[-1], index_commit=index, reuse_owner_key=True)
            if latest.head != index:
                raise ValueError('GORICAL_TICKET_POLICY_NIGHTLY_ARCHIVE_PIN')
            if not any(clock(row['observed_at']) < at for versions in latest.index['results'].values()
                       for row in versions):
                print(json.dumps(dict(state='HELD_NO_NEW_COMPLETED_DAY_RESULTS', day_jst=days[-1])), flush=True)
                return 0
        if review_matched_result:
            if result_notice is not None:
                _verify_result_notice(repo, result_notice, at)
                print(json.dumps(dict(early_result_source=result_notice), sort_keys=True), flush=True)
            matched = _review_matched_period(repo, index, code_sha, private, datetime.now(timezone.utc))
            print(json.dumps(dict(matched_comparison_review=matched), sort_keys=True, allow_nan=False), flush=True)
            return 0
        if job == 'official-score' and event == 'workflow_run':
            _plan_matched_observer_review(repo, index, at)
        if lap_push_days:
            _publish_lap_segment_audit(repo, index, lap_push_days, private, at)
        if observation_push and not days:
            return 0
        partial_window = os.getenv('GORICAL_PARTIAL_SETTLEMENT_WINDOW')
        if partial_window and not _has_partial_settlement_result(repo, index, days, at, partial_window):
            late_partial_days = _late_completed_observer_days(repo, index, at, window=partial_window)
            if not late_partial_days:
                print(json.dumps(dict(state='HELD_PARTIAL_SETTLEMENT_NO_RESULT')), flush=True)
                return 0
            days += late_partial_days
        if review_ordered_result:
            if result_notice is not None:
                _verify_result_notice(repo, result_notice, at)
            _log_ordered_mc_review(repo, index, code_sha, private, at)
            return 0
        if scheduled and not nightly_comparison:
            _publish_ordered_result_review(repo, index, private, None, at, scheduled=True)
            matched = _review_matched_period(repo, index, code_sha, private, datetime.now(timezone.utc))
            print(json.dumps(dict(matched_comparison_review=matched), sort_keys=True, allow_nan=False), flush=True)
            _publish_lap_segment_audit(repo, index, days, private, datetime.now(timezone.utc))
            _publish_joint_finish_score(repo, index, days, datetime.now(timezone.utc))
            _publish_registered_history_score(repo, index, days, datetime.now(timezone.utc), private)
            _publish_nightly_future_pace_plan(repo, index, datetime.now(timezone.utc))
            _publish_editorial_results_plan(repo, index, days)
            return 0
        if review_future:
            review_at = datetime.now(timezone.utc)
            try:
                result = _review_future_pace(repo, index, code_sha, private, review_at)
                print(json.dumps(result, sort_keys=True, allow_nan=False), flush=True)
            finally:
                if review_at.astimezone(JST).date() > checked_day(ordered_mc_calibration_study()['last_day']):
                    _log_ordered_mc_review(repo, index, code_sha, private, review_at)
                try:
                    matched = _review_matched_period(repo, index, code_sha, private, review_at)
                except (GitCipherArchiveError, KeyError, OSError, TypeError, ValueError) as error:
                    matched = dict(state='HELD_MATCHED_COMPARISON_PERIOD_REVIEW', error_type=type(error).__name__)
                print(json.dumps(dict(matched_comparison_review=matched), sort_keys=True, allow_nan=False),
                      flush=True)
            _publish_retained_pace_replay(repo, index, code_sha, private, review_at)
            return 0
        result_race = None
        if result_notice is not None:
            result_observed, result_race = _verify_result_notice(repo, result_notice, at)
            if nightly_rider_result and result_observed.astimezone(JST).date() != at.astimezone(JST).date():
                raise ValueError('GORICAL_NIGHTLY_RIDER_RESULT_BEFORE_DAY_BOUNDARY')
            print(json.dumps(dict(early_result_source=result_notice), sort_keys=True), flush=True)
            if job == 'official-score':
                _plan_matched_observer_review(repo, index, at, result_notice=result_notice)
        if comparison_days:
            observed = datetime.now(timezone.utc)
            if ticket_policy_replay or rider_state_audit or rider_revision_screen:
                if rider_revision_screen:
                    from race_ai.gorical.rider_state_revision_screen import screen_rider_state_revisions

                    receipt, details = screen_rider_state_revisions(repo, days[0], index, private, at=observed)
                    scope = score_privacy.RIDER_STATE_AUDIT_METRICS_SCOPE
                elif rider_state_audit:
                    from race_ai.gorical.rider_state_audit import audit_rider_states

                    options = dict(limit=NIGHTLY_RIDER_AUDIT_LIMIT) if nightly_rider_audit else {}
                    if audit_slots is not None:
                        options['slots'] = audit_slots
                    if audit_result_revision:
                        options['result_revision_sha256'] = audit_result_revision
                    receipt, details = audit_rider_states(repo, days[0], index, private, at=observed, **options)
                    scope = score_privacy.RIDER_STATE_AUDIT_METRICS_SCOPE
                else:
                    from race_ai.gorical.ticket_policy_review import run_ticket_policy_review

                    receipt, details = run_ticket_policy_review(repo, days, index, private, at=observed)
                    scope = score_privacy.TICKET_POLICY_METRICS_SCOPE
                proof = dict(report=receipt, code_sha=code_sha, official_index_commit=index,
                             observed_at=observed.isoformat())
                public = dict(proof, evaluation_sha256=digest(proof))
                evaluation = dict(public, metrics=details)
            else:
                evaluation = _evaluate_period(repo, index, code_sha, private, days, observed)
                public = score_privacy.public_matched_evaluation(evaluation)
                _check_matched_evaluation(public, dict(first_day=days[0], last_day=days[-1]), closed=False)
                scope = score_privacy.PERIOD_METRICS_SCOPE
            if comparison_metrics:
                sealed = score_privacy.seal_score_metrics(repo, days[-1], report_ref=public['evaluation_sha256'],
                                                          scope=scope,
                                                          observed_at=public['observed_at'], metrics=evaluation)
                with Path(comparison_metrics).open('xb') as stream:
                    stream.write(sealed)
                if nightly_rider_audit and receipt.get('state') == 'OFFICIAL_RESULT_STATE_EFFECT_VERIFIED':
                    with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                        print('verified_artifact=' + rider_audit_artifact_name(days[0]), file=output)
                if nightly_ticket and receipt.get('state') == 'REPLAYED_RESEARCH_ONLY':
                    with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                        print('verified_artifact=' + ticket_review_artifact_name(days[-1]), file=output)
            print(json.dumps(public, sort_keys=True, allow_nan=False), flush=True)
            return 0
        preview_days = _recent_days(at)
        if result_notice is None and not observation_push:
            try:
                late = _late_completed_observer_days(repo, index, at)
                if late:
                    print(json.dumps(dict(official_observer_late_days=late), sort_keys=True), flush=True)
                    days += late
            except (GitCipherArchiveError, KeyError, OSError, TypeError, ValueError) as error:
                print(json.dumps(dict(state='HELD_LATE_OBSERVER_DAYS', error_type=type(error).__name__)), flush=True)
        from race_ai.gorical.preservation import _COUNTS as preservation_counts
        from race_ai.gorical.score_privacy import DAY_METRICS_SCOPE, seal_score_metrics
        from race_ai.gorical.shadow_archive import public_score_report

        previews = []
        owner_display_day = None
        for day in days:
            prefetch_slots = prefetch_day_record_blobs(repo, index, day)
            holds = Counter()
            eligible = verify_day_records(repo, index, day, holds=holds)
            scored_at = datetime.now(timezone.utc)
            error_hypotheses, preservation_coverage, publication_binding, trajectory_coverage = {}, {}, {}, {}
            if result_notice is not None and result_notice['day'] == day:
                publication_binding.update(v2_settlement_proofs={},
                                           owner_display_result_revision=result_notice['result_sha256'])
            report = run_settlement(repo, day, index, private, eligible, now=lambda: scored_at,
                                    error_hypotheses=error_hypotheses, preservation_coverage=preservation_coverage,
                                    publication_binding=publication_binding, trajectory_coverage=trajectory_coverage,
                                    prefetch_slots=prefetch_slots)
            projection = dict(report)
            if observation_push:
                if report.get('first_home_crossing', {}).get('observation_packet_sha256') is None:
                    print(json.dumps(dict(state='GORICAL_FIRST_HOME_NO_TRIALS_TO_REVIEW', day_jst=day)), flush=True)
                    continue
                projection['scope'] = FIRST_HOME_REVIEW_SCOPE
            if podium := error_hypotheses.get('exceptional_podium'):
                projection['exceptional_podium_races'] = podium['trifecta']['races']
            public_report = public_score_report(day, projection, publication_binding)
            revision = public_report['evaluation_sha256']
            refresh = ({'refresh': dict(run_id=os.environ['GITHUB_RUN_ID'], observed_at=scored_at.isoformat())}
                       if day in preview_days and event in ('repository_dispatch', 'workflow_run')
                       and _preview_eligible(public_report) else {})
            saved = dict(written=False, revision=None)
            if _has_official_revision(public_report['counts']):
                encrypted = seal_score_metrics(
                    repo, day, report_ref=revision, scope=DAY_METRICS_SCOPE, observed_at=scored_at.isoformat(),
                    metrics=dict(report=report, error_hypotheses=error_hypotheses, origin_holds=dict(holds),
                                 preservation_coverage=preservation_coverage, official_index_commit=index,
                                 scoring_code_commit=code_sha))
                saved = append_score_revision(repo, day, public_report, official_index_commit=index,
                                              code_commit=code_sha, encrypted_metrics=encrypted, **refresh)
            preview_ready = bool(refresh and saved.pop('preview', False))
            if preview_ready:
                previews.append(dict(day=day, evaluation_sha256=revision, score_commit=saved['revision']))
            public_preservation = {key: preservation_coverage[key] for key in (
                'schema', 'day_jst', 'official_index_commit', 'observed_at', 'state', 'scope', 'registry_complete')
                if key in preservation_coverage}
            if public_preservation:
                public_preservation.update(
                    scoring_evaluation_sha256=revision,
                    counts={key: count for key, count in preservation_coverage.get('counts', {}).items()
                            if key in preservation_counts and type(count) is int and count >= 0})
            logged = dict(report=public_report, origin_holds=dict(holds), preservation_coverage=public_preservation,
                          saved=saved, code_sha=code_sha, official_index_commit=index)
            if saved.get('written') is True and not observation_push:
                from race_ai.gorical.champion_monitor import champion_daily_monitor

                try:
                    logged['champion_monitor'] = champion_daily_monitor(
                        report, public_report, official_index_commit=index, scoring_code_commit=code_sha)
                except (KeyError, TypeError, ValueError):
                    logged['champion_monitor'] = dict(state='HELD_CHAMPION_MONITOR_INPUT',
                                                     day_jst=day, daily_evaluation_sha256=revision)
            if (result_notice is not None and result_notice['day'] == day and
                    re.fullmatch(r'[0-9a-f]{40}', saved.get('revision') or '')):
                scored = public_report['counts'].get('scored', 0)
                selection_proof = publication_binding['v2_settlement_proofs'].get(result_notice['result_sha256'])
                if scored and type(selection_proof) is str and re.fullmatch(r'[0-9a-f]{64}', selection_proof):
                    logged['v2_settlement_proof_sha256'] = selection_proof
                owner_fields = (
                    ('owner_display_result_proof_sha256', scored),
                    ('owner_display_held_result_proof_sha256',
                     public_report['coverage'].get('normal_official_result_unavailable', 0)),
                )
                owner_proofs = [(field, proof) for field, eligible in owner_fields
                                if eligible and type(proof := publication_binding.get(field)) is str
                                and re.fullmatch(r'[0-9a-f]{64}', proof)]
                if len(owner_proofs) == 1:
                    field, proof = owner_proofs[0]
                    if proof != selection_proof:
                        logged[field] = proof
                    if preview_ready and saved['written'] is True:
                        owner_display_day = day
            trajectory = _trajectory_evidence(day, index, code_sha, public_report, trajectory_coverage)
            if trajectory is not None:
                logged['trajectory_coverage'] = trajectory
            print(json.dumps(logged, sort_keys=True, allow_nan=False), flush=True)
        if observation_push:
            return 0
        if previews:
            with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as output:
                print('pages_refresh=' + json.dumps(previews, separators=(',', ':')), file=output)
                if owner_display_day is not None:
                    print(f'score_owner_display_day={owner_display_day}', file=output)
        followup_at = datetime.now(timezone.utc)
        _publish_checkpoint_audit(repo, index, days, followup_at, result_notice)
        _publish_lap_segment_audit(repo, index, days, private, followup_at)
        _publish_joint_finish_score(repo, index, days, followup_at, result_notice)
        _publish_registered_history_score(repo, index, days, followup_at, private)
        _publish_weather_result_plan(repo, index, days, followup_at)
        _publish_ordered_result_review(repo, index, private, result_notice, followup_at)
        if event != 'workflow_dispatch' or os.getenv('GORICAL_SCORE_DAY'):
            _publish_editorial_results_plan(repo, index, days, result_race=result_race)
    except (OSError, TypeError, KeyError, ValueError) as error:
        print(json.dumps(dict(state='GORICAL_SCORE_HELD', error_type=type(error).__name__)), file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
