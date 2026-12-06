"""Run GORICAL research and emit only aggregate evidence."""

import argparse
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from subprocess import CalledProcessError, check_output
import sys


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    simulation = argparse.ArgumentParser(add_help=False)
    simulation.add_argument('--trials', default=1000, type=int)
    simulation.add_argument('--max-trials', type=int)
    simulation.add_argument('--tolerance', type=float)
    replay = commands.add_parser('replay', parents=[simulation],
                                 help='Chronological evaluation of the pinned secondary archive.')
    replay.add_argument('--archive', action='append', type=Path, required=True)
    replay.add_argument('--first', required=True, help='First evaluation day (JST, YYYY-MM-DD).')
    replay.add_argument('--last', required=True, help='Last evaluation day (JST, YYYY-MM-DD).')
    evolution = commands.add_parser('screen', parents=[simulation],
        help='Run the fixed retrospective GORICAL parameter screen.')
    evolution.add_argument('--archive', action='append', type=Path, required=True)
    benchmark = commands.add_parser('benchmark', help='Compare identical vectorized shards across runners.')
    benchmark.add_argument('--archive', action='append', type=Path, required=True)
    benchmark.add_argument('--mode', choices=('serial','shard-0','shard-1'), required=True)
    official = commands.add_parser('official-replay', parents=[simulation],
                                   help='Replay a pinned official day using the existing protected owner key.')
    official.add_argument('--repo', type=Path, required=True)
    official.add_argument('--day', required=True)
    official.add_argument('--index-commit', required=True)
    official.add_argument('--count', default=12, type=int)
    official.add_argument('--retained-pace-study-first',
                          help='First JST day of the reviewed pace study for a later research replay.')
    official.add_argument('--compare-cutoff-time-band', action='store_true',
                          help='Compare one fixed official JST cutoff feature during replay.')
    official.add_argument('--verify-half-lap-time', action='store_true',
                          help='Compare integrated last half-lap times with official results.')
    official.add_argument('--verify-line-evidence', action='store_true',
                          help='Count prior confirmed results of the same adjacent line pairs.')
    official.add_argument('--compare-line-role-form', action='store_true',
                          help='Compare pooled form by official lineup role in the authenticated replay.')
    official.add_argument('--compare-meeting-day-form', action='store_true',
                          help='Compare the day in the official meeting schedule in the authenticated replay.')
    official.add_argument('--compare-round-stage-form', action='store_true',
                          help='Compare prior rider form with independently verified official round labels.')
    official.add_argument('--round-history-days', type=int,
                          help='Use the fixed 7- or 14-day authenticated history for both round research arms.')
    official.add_argument('--sealed-round-stage-metrics', '--sealed-late-line-metrics', '--sealed-recent-race-load-metrics',
                          '--sealed-acceleration-crossings-metrics', '--sealed-matchup-metrics',
                          '--sealed-line-joint-metrics', type=Path,
                          dest='sealed_metrics', help='Required owner-encrypted output for the selected research arm.')
    official.add_argument('--compare-line-formation-sensitivity', action='store_true',
                          help='Measure the replay sensitivity to authenticated published line groups.')
    official.add_argument('--compare-late-line-following', action='store_true',
                          help='Compare weaker pursuit commitment after the leader passes the final back.')
    official.add_argument('--compare-historical-back-tactics', action='store_true',
                          help='Measure the replay sensitivity to prior official final-back leader observations.')
    official.add_argument('--compare-programmed-motion', action='store_true',
                          help='Compare full programmed distance using a fixed official replay batch.')
    official.add_argument('--compare-rider-pace', action='store_true',
                          help='Compare rider-specific late speed learned from prior verified official half-laps.')
    official.add_argument('--compare-line-joint', action='store_true',
                          help='Measure same-trial published-line affiliation at official B and finish')
    official.add_argument('--compare-matchup', action='store_true',
                          help='Replay the fixed official same-field rider matchup research cohort.')
    official.add_argument('--matchup-common-opponents', action='store_true',
                          help='Use the separate common-opponent arm with the registered matchup replay.')
    official.add_argument('--matchup-history-days', type=int,
                          help='Use the registered extended history horizon for both common-opponent replay arms.')
    official.add_argument('--compare-recent-race-load', action='store_true',
                          help='Compare the current model with the initial reserve penalty from recent starts omitted.')
    official.add_argument('--include-completed-activity', action='store_true',
                          help='In the recent-load comparison, add independently verified completions outside ranking history.')
    official.add_argument('--compare-acceleration-crossings', action='store_true',
                          help='Compare acceleration-aware checkpoint timing in the fixed official replay cohort.')
    official.add_argument('--compare-ordered-mc-calibration', action='store_true',
                          help='Compare ordered half-count calibration using the same fixed replay trials.')
    official.add_argument('--compare-historical-geometry', action='store_true',
                          help='Compare authenticated historical bank geometry in the official replay.')
    official.add_argument('--compare-profile-finish-form', action='store_true',
                          help='Compare prior form with authenticated individual finishes.')
    profile_home = commands.add_parser('official-profile-home-replay',
                                        help='Run the fixed official H-count research comparison.')
    profile_home.add_argument('--repo', type=Path, required=True)
    profile_home.add_argument('--day', required=True)
    profile_home.add_argument('--index-commit', required=True)
    profile_home.add_argument('--sealed-metrics', type=Path, required=True)
    joint_time = commands.add_parser('official-joint-finish-time',
                                     help='Score the fixed official finish and half-lap coupling study.')
    joint_time.add_argument('--repo', type=Path, required=True)
    joint_time.add_argument('--day', required=True)
    joint_time.add_argument('--index-commit', required=True)
    joint_time.add_argument('--sealed-metrics', type=Path, required=True)
    joint_time.add_argument('--timing-intervals', action='store_true',
                            help='Score the observed exacta and signed time interval on the fixed cohort.')
    line_period = commands.add_parser('official-line-joint-period',
                                      help='Compare published-line affiliation probabilities on four closed official days.')
    line_period.add_argument('--repo', type=Path, required=True)
    line_period.add_argument('--day', required=True)
    line_period.add_argument('--index-commit', required=True)
    line_period.add_argument('--sealed-metrics', type=Path, required=True)
    ability_history = commands.add_parser('official-ability-history-replay',
                                          help='Compare 7 and 14 days of authenticated history in a fixed cohort.')
    ability_history.add_argument('--repo', type=Path, required=True)
    ability_history.add_argument('--day', required=True)
    ability_history.add_argument('--index-commit', required=True)
    ability_history.add_argument('--sealed-metrics', type=Path, required=True)
    line_hold = commands.add_parser('official-line-hold-replay',
                                    help='Replay independently witnessed official starter cards with unconfirmed lines.')
    line_hold.add_argument('--repo', type=Path, required=True)
    line_hold.add_argument('--day', required=True)
    line_hold.add_argument('--index-commit', required=True)
    line_hold.add_argument('--source-run-id', required=True, help='Exact official capture with independent registry readback.')
    line_hold.add_argument('--contest-result-commit',
                           help='Pinned public result revision for an optional retrospective contest comparison.')
    line_hold.add_argument('--sealed-metrics', type=Path, required=True)
    line_outcomes = commands.add_parser('official-line-hold-outcomes',
                                        help='Score witnessed line-hold replays against saved two-provider outcomes.')
    line_outcomes.add_argument('--repo', type=Path, required=True)
    line_outcomes.add_argument('--day', required=True)
    line_outcomes.add_argument('--replay-run-id', required=True)
    line_outcomes.add_argument('--replay-attempt', type=int, default=1)
    line_outcomes.add_argument('--replay-code-sha', required=True)
    line_outcomes.add_argument('--result-commit', required=True)
    line_outcomes.add_argument('--cutoff-policy', choices=('EXACT_MATCH', 'AFTER_BOTH_CUTOFFS'), default='EXACT_MATCH',
                               help='Require matching deadlines or verify retrospective results after both deadlines.')
    line_outcomes.add_argument('--sealed-metrics', type=Path, required=True)
    separation = commands.add_parser('previous-venue-audit',
                                     help='Count verified previous official race venues by the T-15 input clock.')
    separation.add_argument('--repo', type=Path, required=True)
    separation.add_argument('--day', required=True)
    separation.add_argument('--index-commit', required=True)
    separation.add_argument('--count', type=int, default=96)
    weather = commands.add_parser('weather-audit', help='Audit retained official pre-race source fields.')
    weather.add_argument('--repo', type=Path, required=True)
    weather.add_argument('--day', required=True)
    weather.add_argument('--index-commit', required=True)
    weather.add_argument('--include-race-distance', action='store_true',
                         help='Count official scheduled distance and lap fields verified by T−15.')
    rider_admission = commands.add_parser('rider-training-admission',
                                          help='Verify the pinned official rider training input cohort.')
    rider_admission.add_argument('--repo', type=Path, required=True)
    rider_admission.add_argument('--day', required=True)
    rider_admission.add_argument('--index-commit', required=True)
    certified_learning = commands.add_parser('certified-rider-learning',
                                              help='Score the registered certified rider history replay.')
    certified_learning.add_argument('--repo', type=Path, required=True)
    certified_learning.add_argument('--index-commit', required=True)
    certified_learning.add_argument('--sealed-metrics', type=Path, required=True)
    certified_calibration = commands.add_parser('certified-rider-calibration',
                                               help='Fit and check the registered ordered calibration replay.')
    certified_calibration.add_argument('--repo', type=Path, required=True)
    certified_calibration.add_argument('--index-commit', required=True)
    rider_uncertainty = commands.add_parser('rider-uncertainty-replay',
                                           help='Fit and score the registered rider-history uncertainty replay.')
    rider_uncertainty.add_argument('--repo', type=Path, required=True)
    rider_uncertainty.add_argument('--index-commit', required=True)
    rider_uncertainty.add_argument('--sealed-metrics', type=Path, required=True)
    certified_capture = commands.add_parser('certified-history-capture',
                                            help='Seal the registered pre-cutoff older-history forecasts.')
    certified_capture.add_argument('--repo', type=Path, required=True)
    certified_capture.add_argument('--index-commit', required=True)
    certified_capture.add_argument('--sealed-metrics', type=Path, required=True)
    certified_readback = commands.add_parser('certified-history-readback',
                                             help='Independently check the sealed older-history forecasts.')
    certified_readback.add_argument('--repo', type=Path, required=True)
    certified_readback.add_argument('--index-commit', required=True)
    certified_readback.add_argument('--sealed-metrics', type=Path, required=True)
    certified_readback.add_argument('--report', type=Path, required=True)
    certified_score = commands.add_parser('certified-history-score',
                                          help='Grade only the witnessed older-history forecasts against official results.')
    certified_score.add_argument('--repo', type=Path, required=True)
    certified_score.add_argument('--index-commit', required=True)
    certified_score.add_argument('--capture-run', required=True)
    certified_score.add_argument('--capture-code-sha', required=True)
    certified_score.add_argument('--capture-target-archive', help='Exact original archive SHA for a second registered cohort.')
    for name, description in (
        ('official-grade-round-form', 'Compare registered grade and round combinations on official cards.'),
        ('official-venue-affinity', 'Compare cutoff-verified geographic rider affinity on official cards.'),
        ('official-venue-transition', 'Compare fixed previous-venue transition hypotheses on official cards.'),
    ):
        registered = commands.add_parser(name, help=description)
        registered.add_argument('--repo', type=Path, required=True)
        registered.add_argument('--index-commit', required=True)
        registered.add_argument('--day', required=True)
        registered.add_argument('--sealed-metrics', type=Path, required=True)
        if name == 'official-venue-affinity':
            registered.add_argument('--retained-shard', type=int,
                                    help='Select a zero-based shard of the fixed chronological venue cohort.')
        if name == 'official-venue-transition':
            registered.add_argument('--qualification', action='store_true',
                                    help='Replay one day of the separately registered qualification cohort.')
    venue_pool = commands.add_parser('official-venue-affinity-pool',
                                     help='Independently read and aggregate the ten fixed venue-affinity shards.')
    venue_pool.add_argument('--repo', type=Path, required=True)
    venue_pool.add_argument('--runs', required=True, help='Comma-separated first-attempt GitHub run IDs.')
    venue_qualification = commands.add_parser('official-venue-transition-qualification',
                                              help='Read back all four sealed qualification results.')
    venue_qualification.add_argument('--repo', type=Path, required=True)
    venue_qualification.add_argument('--packets', type=Path, required=True)
    venue_qualification.add_argument('--sealed-metrics', type=Path, required=True)
    editorial = commands.add_parser('editorial-phase-audit', help='Score the registered final-home editorial pair.')
    editorial.add_argument('--repo', type=Path, required=True)
    editorial.add_argument('--day', required=True)
    editorial.add_argument('--index-commit', required=True)
    winner = commands.add_parser('editorial-winner-audit', help='Score a pre-registered editorial winner claim.')
    winner.add_argument('--repo', type=Path, required=True)
    winner.add_argument('--day', required=True)
    winner.add_argument('--index-commit', required=True)
    winner.add_argument('--race-id', help='Race ID of a committed editorial winner registration.')
    winner.add_argument('--sealed-metrics', type=Path, required=True)
    retained_phase = commands.add_parser('retained-phase-audit',
                                         help='Audit the fixed archived Kokura phase-leader observations.')
    retained_phase.add_argument('--repo', type=Path, required=True)
    retained_phase.add_argument('--observations', type=Path, required=True)
    for venue in ('Takeo', 'Komatsushima'):
        video = commands.add_parser(f'{venue.lower()}-video-audit',
                                    help=f'Verify the approved {venue} video against a fixed official historical input.')
        video.add_argument('--repo', type=Path, required=True)
        video.add_argument('--day', required=True)
        video.add_argument('--index-commit', required=True)
        video.add_argument('--sealed-metrics', type=Path, required=True)
    checkpoints = commands.add_parser('prospective-checkpoint-audit',
                                      help='Audit the registered Beppu forecasts against frozen evidence.')
    checkpoints.add_argument('--repo', type=Path, required=True)
    checkpoints.add_argument('--day', required=True)
    checkpoints.add_argument('--index-commit', required=True)
    checkpoints.add_argument('--as-of', help='The authenticated scorer request clock.')
    checkpoints.add_argument('--result-set-sha256', help='The fixed result-set SHA-256 for an automatic audit.')
    checkpoints.add_argument('--sealed-metrics', type=Path, help='Write the owner-encrypted exact scores to this file.')
    checkpoints.add_argument('--checkpoint-receipt', type=Path, help='Write the protected automatic audit receipt.')
    lap_segments = commands.add_parser('prospective-lap-segment-audit',
                                       help='Score a retained independent lap study against official measurements.')
    lap_segments.add_argument('--repo', type=Path, required=True)
    lap_segments.add_argument('--day', required=True)
    lap_segments.add_argument('--index-commit', required=True)
    lap_segments.add_argument('--study-ref', required=True, help='Retained study run ID and attempt, RUN:ATTEMPT.')
    lap_segments.add_argument('--as-of', help='Fixed request clock used by the protected official scorer.')
    lap_segments.add_argument('--result-set-sha256', help='Exact closed official result set from the scorer.')
    lap_segments.add_argument('--sealed-metrics', type=Path, required=True)
    lap_segments.add_argument('--lap-receipt', type=Path, help='Write the protected automatic audit receipt.')
    fit = commands.add_parser('pace-fit', help='Fit one bounded pace candidate on earlier official results.')
    fit.add_argument('--repo', type=Path, required=True)
    fit.add_argument('--day', required=True)
    fit.add_argument('--last-day', help='Last evaluation day for a shorter diagnostic study.')
    fit.add_argument('--index-commit', required=True)
    rolling = commands.add_parser('pace-fit-rolling', help='Fit the latest closed rolling official study window.')
    rolling.add_argument('--repo', type=Path, required=True)
    rolling.add_argument('--index-commit', help='Use the selected dates with this existing official archive snapshot.')
    evaluate = commands.add_parser('pace-evaluate', help='Evaluate the frozen candidate on an enrolled day.')
    evaluate.add_argument('--repo', type=Path, required=True)
    evaluate.add_argument('--day', required=True)
    evaluate.add_argument('--profile', type=Path, required=True)
    aggregate = commands.add_parser('pace-aggregate', help='Read only aggregate results for the frozen candidate.')
    aggregate.add_argument('--profile', type=Path, required=True)
    aggregate.add_argument('--reports', type=Path, nargs='*', default=[])
    return parser


def _pace_report(args):
    from race_ai.gorical import pace_calibration as study

    if args.command == 'pace-aggregate':
        profile = json.loads(args.profile.read_bytes())
        return study.combine_reports(profile, [json.loads(path.read_bytes()) for path in args.reports])
    from race_ai.keirin_official_nationwide_records import fetch_partial_head

    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    if not private:
        raise ValueError('GORICAL_PACE_OFFICIAL_KEY_REQUIRED')
    head = check_output(['git', 'rev-parse', 'HEAD'], cwd=args.repo, text=True).strip()
    if os.environ.get('GITHUB_SHA', head) != head:
        raise ValueError('GORICAL_PACE_CHECKOUT_CHANGED')
    if args.command == 'pace-fit':
        plan = study.study_plan(args.day, args.index_commit, head, last_day=args.last_day)
        fetch_partial_head(args.repo, with_ancestry=True)
        return study.run_fit(args.repo, plan, private)
    if args.command == 'pace-fit-rolling':
        now = datetime.now(timezone.utc)
        current = fetch_partial_head(args.repo, with_ancestry=True)
        preflight = study.rolling_study_plan(args.repo, args.index_commit or current, head, now=now)
        profile = (study.run_fit(args.repo, preflight['plan'], private)
                   if preflight['state'] == 'READY_FOR_AUTHENTICATED_FIT' else None)
        return dict(preflight=preflight, profile=profile)
    profile = json.loads(args.profile.read_bytes())
    fetch_partial_head(args.repo, with_ancestry=True)
    return study.run_evaluation(args.repo, profile, args.day, private, code_sha=head)


def _checkpoint_report(args):
    from race_ai.gorical.prospective_checkpoints import run_checkpoint_audit, seal_checkpoint_audit

    if os.getenv('GITHUB_ACTIONS') == 'true' and args.sealed_metrics is None:
        raise ValueError('GORICAL_CHECKPOINT_METRICS_OUTPUT_REQUIRED')
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    scope, runtime = None, {}
    if args.checkpoint_receipt is not None:
        from race_ai import keirin_nationwide_cipher_history as archive
        from race_ai.gorical.checkpoint_receipts import find_retained_checkpoint
        from race_ai.gorical.prospective_checkpoints import checkpoint_input_scope
        from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
        from scripts.keirin_gorical_score import GENUINE_RUNTIME

        expected = GENUINE_RUNTIME | {'GITHUB_JOB': 'checkpoint-audit'}
        runtime = {key: os.environ.get('GITHUB_' + env, '') for key, env in (
            ('code_sha', 'SHA'), ('run_id', 'RUN_ID'), ('run_attempt', 'RUN_ATTEMPT'))}
        if (not all(os.getenv(key) == value for key, value in expected.items())
                or os.getenv('GITHUB_EVENT_NAME') not in ('repository_dispatch', 'workflow_run')
                or not (args.sealed_metrics and args.as_of and args.result_set_sha256)
                or not archive.RUN.fullmatch(runtime['run_id']) or not archive.RUN.fullmatch(runtime['run_attempt'])
                or archive._cmd(args.repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1] != runtime['code_sha']):
            raise ValueError('GORICAL_CHECKPOINT_RECEIPT_RUNTIME')
        scope = checkpoint_input_scope(args.repo, args.day, args.index_commit, as_of=args.as_of,
                                       expected_result_set=args.result_set_sha256, code_sha=runtime['code_sha'])
        previous = find_retained_checkpoint(GitHubEvidenceClient(), scope, day=args.day, code_sha=runtime['code_sha'],
                                            as_of=args.as_of, result_set_sha256=args.result_set_sha256)
        if previous is not None:
            retained = previous['receipt']
            lineage, _ = archive._cmd(args.repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                                      retained['archive_commit'], args.index_commit, okay=True)
            if lineage == 0:
                return dict(schema='GORICAL_PROSPECTIVE_CHECKPOINT_REUSED_V1', day=args.day,
                            archive_commit=args.index_commit, result_set_sha256=args.result_set_sha256,
                            checkpoint_scope_sha256=scope, retained_artifact_id=previous['artifact_id'],
                            retained_archive_commit=retained['archive_commit'], retained_run_id=retained['run_id'],
                            retained_evidence_sha256=retained['evidence_sha256'],
                            retained_artifact_zip_sha256=previous['artifact_zip_sha256'], **runtime)

    report = run_checkpoint_audit(args.repo, args.day, args.index_commit, private, as_of=args.as_of,
                                  expected_result_set_sha256=args.result_set_sha256)
    if args.sealed_metrics is not None:
        report, sealed = seal_checkpoint_audit(args.repo, report, private, checkpoint_scope=scope)
        with args.sealed_metrics.open('xb') as output:
            output.write(sealed)
    if args.checkpoint_receipt is not None:
        report.update(runtime)
        with args.checkpoint_receipt.open('x', encoding='utf-8') as output:
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False), file=output)
    return report


def _seal_metrics_report(args, report, metrics, scope):
    from race_ai.gorical.score_privacy import seal_score_metrics
    from research.chatgpt_dt_r1.policy import digest

    evidence = digest(report)
    sealed = seal_score_metrics(args.repo, args.day, report_ref=evidence, scope=scope,
                                observed_at=datetime.now(timezone.utc).isoformat(), metrics=metrics)
    with args.sealed_metrics.open('xb') as output:
        output.write(sealed)
    return dict(report, evidence_sha256=evidence, metrics_cipher_sha256=sha256(sealed).hexdigest())


def _require_protected_replay(repo, job, workflow, error_prefix, *, events=('workflow_dispatch',)):
    runtime = {
        'GITHUB_ACTIONS': 'true',
        'GITHUB_REPOSITORY': 'haji84/RACE-AI',
        'GITHUB_REPOSITORY_ID': '1416489937',
        'GITHUB_REF': 'refs/heads/main',
        'GITHUB_REF_PROTECTED': 'true',
        'GITHUB_JOB': job,
        'GITHUB_WORKFLOW_REF': f'haji84/RACE-AI/{workflow}@refs/heads/main',
    }
    if os.getenv('GITHUB_EVENT_NAME') not in events or any(os.getenv(key) != value for key, value in runtime.items()):
        raise ValueError(f'{error_prefix}_UNTRUSTED_RUNTIME')
    head = check_output(['git', 'rev-parse', '--verify', 'HEAD'], cwd=repo, text=True).strip()
    if re.fullmatch(r'[a-f0-9]{40}', head) is None or os.getenv('GITHUB_SHA') != head:
        raise ValueError(f'{error_prefix}_CHECKOUT_MISMATCH')


def _require_line_hold_runtime(repo, task):
    workflow = f'.github/workflows/keirin-gorical-{task.removeprefix("official-")}.yml'
    _require_protected_replay(repo, task, workflow, 'GORICAL_LINE_HOLD')


def _profile_home_report(args):
    from race_ai.gorical.profile_home_trial import run_profile_home_replay
    from race_ai.gorical.score_privacy import PROFILE_HOME_METRICS_SCOPE
    from research.chatgpt_dt_r1.policy import checked_sha

    _require_protected_replay(args.repo, 'official-replay', '.github/workflows/keirin-gorical-research.yml',
                              'GORICAL_PROFILE_HOME')
    key = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
    if os.getenv('GITHUB_RUN_ATTEMPT') != '1' or not os.getenv(key):
        raise ValueError('GORICAL_PROFILE_HOME_FIRST_PROTECTED_ATTEMPT_REQUIRED')
    private = os.environ.pop(key).encode()
    projection, metrics = run_profile_home_replay(args.repo, args.day, index_commit=args.index_commit,
                                                   private_pem=private)
    projection = projection.copy()
    projection['study_evidence_sha256'] = checked_sha(projection.pop('evidence_sha256'))
    return _seal_metrics_report(args, projection, metrics, PROFILE_HOME_METRICS_SCOPE)


def _joint_finish_time_report(args):
    from race_ai.gorical.joint_finish_time import run_joint_finish_time
    from race_ai.gorical.score_privacy import JOINT_FINISH_TIME_METRICS_SCOPE

    _require_protected_replay(args.repo, 'official-replay', '.github/workflows/keirin-gorical-research.yml',
                              'GORICAL_JOINT_FINISH_TIME')
    key = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
    if os.getenv('GITHUB_RUN_ATTEMPT') != '1' or not os.getenv(key):
        raise ValueError('GORICAL_JOINT_FINISH_TIME_FIRST_PROTECTED_ATTEMPT_REQUIRED')
    projection, metrics = run_joint_finish_time(args.repo, args.day, index_commit=args.index_commit,
                                                 private_pem=os.environ.pop(key).encode(),
                                                 timing_intervals=args.timing_intervals)
    return _seal_metrics_report(args, projection, metrics, JOINT_FINISH_TIME_METRICS_SCOPE)


def _line_joint_period_report(args):
    from race_ai.gorical.line_joint_period import run_line_joint_period
    from race_ai.gorical.score_privacy import LINE_JOINT_METRICS_SCOPE

    _require_protected_replay(args.repo, 'official-replay', '.github/workflows/keirin-gorical-research.yml',
                              'GORICAL_LINE_JOINT_PERIOD')
    key = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
    if os.getenv('GITHUB_RUN_ATTEMPT') != '1' or not os.getenv(key):
        raise ValueError('GORICAL_LINE_JOINT_PERIOD_FIRST_PROTECTED_ATTEMPT_REQUIRED')
    projection, metrics = run_line_joint_period(args.repo, args.day, index_commit=args.index_commit,
                                                private_pem=os.environ.pop(key).encode())
    return _seal_metrics_report(args, projection, metrics, LINE_JOINT_METRICS_SCOPE)


def _ability_history_report(args):
    from race_ai.gorical.official import run_ability_history_replay
    from race_ai.gorical.score_privacy import ABILITY_HISTORY_METRICS_SCOPE

    _require_protected_replay(args.repo, 'official-replay', '.github/workflows/keirin-gorical-research.yml',
                              'GORICAL_ABILITY_HISTORY')
    key = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
    if os.getenv('GITHUB_RUN_ATTEMPT') != '1' or not os.getenv(key):
        raise ValueError('GORICAL_ABILITY_HISTORY_FIRST_PROTECTED_ATTEMPT_REQUIRED')
    projection, metrics = run_ability_history_replay(args.repo, args.day, index_commit=args.index_commit,
                                                      private_pem=os.environ.pop(key).encode())
    return _seal_metrics_report(args, projection, metrics, ABILITY_HISTORY_METRICS_SCOPE)


def _line_hold_replay_report(args, config):
    from race_ai.gorical.line_hold_replay import run_line_hold_replay
    from race_ai.gorical.score_privacy import OFFICIAL_LINE_CONTEST_METRICS_SCOPE, OFFICIAL_LINE_HOLD_REPLAY_METRICS_SCOPE

    _require_line_hold_runtime(args.repo, 'official-line-hold-replay')
    contest_commit = args.contest_result_commit
    if contest_commit is not None and (os.getenv('GITHUB_RUN_ATTEMPT') != '1'
                                       or not re.fullmatch(r'[a-f0-9]{40}', contest_commit)):
        raise ValueError('GORICAL_LINE_CONTEST_FIRST_PROTECTED_ATTEMPT_REQUIRED')
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    if not private:
        raise ValueError('GORICAL_LINE_HOLD_OWNER_KEY_REQUIRED')
    report, details = run_line_hold_replay(args.repo, args.day, index_commit=args.index_commit,
                                         source_run_id=args.source_run_id, private_pem=private, config=config,
                                         contest_result_commit=contest_commit)
    if report['replayed_races'] or (contest_commit is not None and report['source_cards_verified']):
        scope = OFFICIAL_LINE_HOLD_REPLAY_METRICS_SCOPE if contest_commit is None else OFFICIAL_LINE_CONTEST_METRICS_SCOPE
        report = _seal_metrics_report(args, report, details, scope)
    return report


def _line_hold_outcomes_report(args):
    from race_ai.gorical.line_hold_outcomes import SCORE_SCHEMA, SCOPE, evaluate
    from race_ai.gorical.score_privacy import OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE
    from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock

    _require_line_hold_runtime(args.repo, 'official-line-hold-outcomes')
    checked_day(args.day)
    if (not re.fullmatch(r'[1-9][0-9]{0,16}', args.replay_run_id)
            or not 1 <= args.replay_attempt <= 999
            or any(not re.fullmatch(r'[a-f0-9]{40}', pin) for pin in (args.replay_code_sha, args.result_commit))):
        raise ValueError('GORICAL_LINE_HOLD_OUTCOMES_SCOPE')
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    if not private:
        raise ValueError('GORICAL_LINE_HOLD_OWNER_KEY_REQUIRED')
    binding = dict(day_jst=args.day, replay_run_id=args.replay_run_id, replay_attempt=args.replay_attempt,
                   replay_code_sha=args.replay_code_sha, result_commit=args.result_commit)
    report, details = evaluate(args.repo, args.day, private_pem=private, cutoff_policy=args.cutoff_policy,
                               **{key: value for key, value in binding.items() if key != 'day_jst'})
    required = dict(schema=SCORE_SCHEMA, scope=SCOPE, cutoff_policy=args.cutoff_policy, **binding)
    zeros = ('prospective_forecasts', 'official_originals', 'provider_source_requests', 'state_writes')
    counts = ('cohort_forecasts', 'scored_races', 'distinct_cutoff_scored', 'replay_artifact_id', *zeros)
    replay_hashes = ('replay_zip_sha256', 'replay_evidence_sha256')
    source_hashes = ('result_sha256', 'roster_sha256')
    public = {key: report[key] for key in (*required, *counts, *replay_hashes, *source_hashes,
                                           'result_states', 'evaluated_at', 'result_checked_at')}
    states = public['result_states']
    evaluated_at = clock(public['evaluated_at'])
    result_at = public['result_checked_at']
    if (any(public[key] != value or type(public[key]) is not type(value) for key, value in required.items())
            or any(type(public[key]) is not int or public[key] < 0 for key in counts)
            or any(public[key] for key in zeros)
            or not public['cohort_forecasts'] or not public['replay_artifact_id']
            or type(states) is not dict or set(states) != {'held', 'malformed', 'matched', 'missing', 'pending',
                                                          'roster_unverified'}
            or any(type(count) is not int or count < 0 for count in states.values())
            or public['scored_races'] != states['matched'] or public['cohort_forecasts'] != sum(states.values())
            or public['distinct_cutoff_scored'] > public['scored_races']
            or (args.cutoff_policy == 'EXACT_MATCH' and public['distinct_cutoff_scored'] != 0)
            or result_at is not None and clock(result_at) > evaluated_at):
        raise ValueError('GORICAL_LINE_HOLD_OUTCOMES_REPORT')
    for key in replay_hashes:
        checked_sha(public[key])
    for key in source_hashes:
        if public[key] is not None:
            checked_sha(public[key])
    return _seal_metrics_report(args, public, details, OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE)


def _lap_segment_report(args):
    from race_ai.gorical.lap_segment_audit import run_lap_segment_audit
    from race_ai.gorical.score_privacy import LAP_SEGMENT_METRICS_SCOPE

    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    runtime = {}
    if args.lap_receipt is not None:
        from race_ai import keirin_nationwide_cipher_history as archive
        from race_ai.gorical.lap_segment_receipts import (
            EVENTS, REUSED_SCHEMA, VIDEO_HELD_SCHEMA, find_retained_lap_score, lap_scope,
        )
        from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
        from scripts.keirin_gorical_score import GENUINE_RUNTIME

        runtime = {key: os.environ.get('GITHUB_' + env, '') for key, env in (
            ('code_sha', 'SHA'), ('run_id', 'RUN_ID'), ('run_attempt', 'RUN_ATTEMPT'))}
        if (not all(os.getenv(key) == value for key, value in GENUINE_RUNTIME.items() if key != 'GITHUB_JOB')
                or os.getenv('GITHUB_EVENT_NAME') not in EVENTS
                or not (args.as_of and args.result_set_sha256)
                or not archive.RUN.fullmatch(runtime['run_id']) or not archive.RUN.fullmatch(runtime['run_attempt'])
                or archive._cmd(args.repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1] != runtime['code_sha']):
            raise ValueError('GORICAL_LAP_SEGMENT_RECEIPT_RUNTIME')

    report, metrics = run_lap_segment_audit(args.repo, args.day, args.index_commit, args.study_ref, private,
                                            as_of=args.as_of, expected_result_set_sha256=args.result_set_sha256)
    if runtime:
        scope = lap_scope(report, runtime['code_sha'])
        report['lap_scope_sha256'] = scope
        if os.getenv('GITHUB_EVENT_NAME') == 'push' and 'video_review_set_sha256' not in report:
            return dict(schema=VIDEO_HELD_SCHEMA, day=args.day, archive_commit=args.index_commit,
                        result_set_sha256=args.result_set_sha256, lap_scope_sha256=scope, **runtime)
        previous = find_retained_lap_score(GitHubEvidenceClient(), report, runtime['code_sha'])
        if previous is not None:
            ancestor, _ = archive._cmd(args.repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                                       previous['archive_commit'], args.index_commit, okay=True)
            if ancestor == 0:
                return dict(schema=REUSED_SCHEMA, day=args.day, archive_commit=args.index_commit,
                            result_set_sha256=args.result_set_sha256, lap_scope_sha256=scope,
                            **{'retained_' + key: value for key, value in previous.items()}, **runtime)
    report = _seal_metrics_report(args, report, metrics, LAP_SEGMENT_METRICS_SCOPE)
    if runtime:
        report.update(runtime)
        with args.lap_receipt.open('x', encoding='utf-8') as output:
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False), file=output)
    return report


def main(argv=None):
    args = _parser().parse_args(argv)
    from race_ai.gorical.model import SimulationConfig, predict

    try:
        if args.command in ('takeo-video-audit', 'komatsushima-video-audit'):
            from race_ai.gorical.score_privacy import (
                KOMATSUSHIMA_VIDEO_REVIEW_SCOPE, TAKEO_VIDEO_REVIEW_SCOPE,
            )

            if args.command == 'takeo-video-audit':
                from race_ai.gorical.takeo_video import DAY, audit_approved_takeo_video as audit_video

                scope, venue = TAKEO_VIDEO_REVIEW_SCOPE, 'TAKEO'
            else:
                from race_ai.gorical.komatsushima_video import DAY, audit_approved_komatsushima_video as audit_video

                scope, venue = KOMATSUSHIMA_VIDEO_REVIEW_SCOPE, 'KOMATSUSHIMA'
            if args.day != DAY:
                raise ValueError(f'GORICAL_{venue}_REPLAY_WRONG_DAY')
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            report, metrics = audit_video(args.repo, args.index_commit, private)
            report = _seal_metrics_report(args, report, metrics, scope)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'prospective-lap-segment-audit':
            report = _lap_segment_report(args)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'prospective-checkpoint-audit':
            report = _checkpoint_report(args)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'editorial-winner-audit':
            from race_ai.gorical.editorial_winner import audit_registered_winner
            from race_ai.gorical.score_privacy import EDITORIAL_WINNER_METRICS_SCOPE, open_score_metrics
            from race_ai.keirin_github_evidence_client import GitHubEvidenceError

            _require_protected_replay(args.repo, 'official-replay', '.github/workflows/keirin-gorical-research.yml',
                                      'GORICAL_EDITORIAL_WINNER')
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            try:
                report, metrics = audit_registered_winner(args.repo, args.index_commit, private,
                                                          day=args.day, race_id=args.race_id)
            except GitHubEvidenceError as error:
                reason = str(error)
                if not re.fullmatch(r'GITHUB_(?:EVIDENCE|API)_[A-Z0-9_]{1,80}', reason):
                    reason = 'GITHUB_EVIDENCE_UNAVAILABLE'
                print(json.dumps(dict(state='GORICAL_EDITORIAL_WINNER_GITHUB_HELD', reason=reason)), file=sys.stderr)
                return 2
            scope = EDITORIAL_WINNER_METRICS_SCOPE
            evidence = _seal_metrics_report(args, report, metrics, scope)
            if open_score_metrics(args.sealed_metrics.read_bytes(), private, args.day,
                                  report_ref=evidence['evidence_sha256'], scope=scope) != metrics:
                raise ValueError('GORICAL_EDITORIAL_WINNER_METRICS_READBACK')
            print(json.dumps(evidence, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'editorial-phase-audit':
            from race_ai.gorical.editorial_phase import run_editorial_phase_audit

            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            report = run_editorial_phase_audit(args.repo, args.day, args.index_commit, private)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0 if report['scores'] is not None else 2
        if args.command == 'retained-phase-audit':
            from race_ai.gorical.retained_phase_audit import INDEX, run_retained_phase_audit

            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            report = run_retained_phase_audit(args.repo, INDEX, private, args.observations)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0 if report['state'] == 'SCORED' else 2
        if args.command == 'official-line-hold-replay':
            report = _line_hold_replay_report(args, SimulationConfig())
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0 if report['replayed_races'] or (args.contest_result_commit and report['source_cards_verified']) else 2
        if args.command == 'official-line-hold-outcomes':
            report = _line_hold_outcomes_report(args)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'official-joint-finish-time':
            report = _joint_finish_time_report(args)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'official-line-joint-period':
            report = _line_joint_period_report(args)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'official-ability-history-replay':
            report = _ability_history_report(args)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'official-profile-home-replay':
            report = _profile_home_report(args)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'previous-venue-audit':
            from race_ai.gorical.venue_separation import run_venue_separation_audit

            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            report = run_venue_separation_audit(args.repo, args.day, args.index_commit, private, count=args.count)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0 if report['verified_races'] else 2
        if args.command == 'rider-training-admission':
            from race_ai.gorical.rider_training_admission import run_rider_training_admission

            _require_protected_replay(args.repo, 'rider-training-admission',
                                      '.github/workflows/keirin-gorical-rider-training-admission.yml',
                                      'GORICAL_RIDER_ADMISSION')
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            report = run_rider_training_admission(args.repo, args.day, args.index_commit, private)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0 if report['counts']['admitted'] else 2
        if args.command == 'certified-rider-learning':
            from race_ai.gorical.certified_rider_learning import run_certified_rider_learning
            from race_ai.gorical.score_privacy import CERTIFIED_RIDER_LEARNING_SCOPE, open_score_metrics

            _require_protected_replay(args.repo, 'certified-rider-learning',
                                      '.github/workflows/keirin-gorical-rider-training-admission.yml',
                                      'GORICAL_CERTIFIED_LEARNING')
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            report, metrics = run_certified_rider_learning(args.repo, args.index_commit, private)
            args.day = min(report['count_by_day'])
            result = _seal_metrics_report(args, report, metrics, CERTIFIED_RIDER_LEARNING_SCOPE)
            saved = open_score_metrics(args.sealed_metrics.read_bytes(), private, args.day,
                                       report_ref=result['evidence_sha256'], scope=CERTIFIED_RIDER_LEARNING_SCOPE)
            if saved != metrics:
                raise ValueError('GORICAL_CERTIFIED_LEARNING_METRICS_READBACK')
            print(json.dumps(result, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'certified-rider-calibration':
            from race_ai.gorical.certified_calibration import run_certified_calibration
            from research.chatgpt_dt_r1.policy import digest

            _require_protected_replay(args.repo, 'certified-rider-learning',
                                      '.github/workflows/keirin-gorical-rider-training-admission.yml',
                                      'GORICAL_CERTIFIED_CALIBRATION')
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            report = run_certified_calibration(args.repo, args.index_commit, private)
            print(json.dumps(dict(report, evidence_sha256=digest(report)), sort_keys=True, ensure_ascii=True,
                             allow_nan=False))
            return 0
        if args.command == 'rider-uncertainty-replay':
            from race_ai.gorical.rider_uncertainty_replay import run_rider_uncertainty_replay
            from race_ai.gorical.score_privacy import RIDER_UNCERTAINTY_SCOPE, open_score_metrics

            _require_protected_replay(args.repo, 'certified-rider-learning',
                                      '.github/workflows/keirin-gorical-rider-training-admission.yml',
                                      'GORICAL_RIDER_UNCERTAINTY')
            if os.environ.get('GITHUB_RUN_ATTEMPT') != '1':
                raise ValueError('GORICAL_RIDER_UNCERTAINTY_RUN_ATTEMPT')
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            report, metrics = run_rider_uncertainty_replay(args.repo, args.index_commit, private)
            args.day = report['day']
            result = _seal_metrics_report(args, report, metrics, RIDER_UNCERTAINTY_SCOPE)
            if open_score_metrics(args.sealed_metrics.read_bytes(), private, args.day,
                                  report_ref=result['evidence_sha256'], scope=RIDER_UNCERTAINTY_SCOPE) != metrics:
                raise ValueError('GORICAL_RIDER_UNCERTAINTY_METRICS_READBACK')
            print(json.dumps(result, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command in ('certified-history-capture', 'certified-history-readback'):
            from race_ai.gorical.certified_history_future import capture_older_history, readback_older_history

            capture = args.command == 'certified-history-capture'
            job = 'certified-rider-learning' if capture else 'certified-history-independent-readback'
            _require_protected_replay(args.repo, job, '.github/workflows/keirin-gorical-rider-training-admission.yml',
                                      'GORICAL_CERTIFIED_CAPTURE')
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            if capture:
                result = capture_older_history(args.repo, args.index_commit, private, args.sealed_metrics)
            else:
                result = readback_older_history(args.repo, args.index_commit, private,
                                               json.loads(args.report.read_bytes()), args.sealed_metrics.read_bytes())
            print(json.dumps(result, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'certified-history-score':
            from race_ai.gorical.certified_history_attestation import verify_completed_capture
            from race_ai.gorical.certified_history_outcomes import score_captured_history
            from race_ai.keirin_github_evidence_client import GitHubEvidenceClient

            _require_protected_replay(args.repo, 'certified-rider-learning',
                                      '.github/workflows/keirin-gorical-rider-training-admission.yml',
                                      'GORICAL_CERTIFIED_CAPTURE_SCORE')
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            proof, capture_report, sealed = verify_completed_capture(
                args.repo, GitHubEvidenceClient(), args.capture_run, args.capture_code_sha,
                target_commit=args.capture_target_archive)
            result = score_captured_history(args.repo, args.index_commit, private, proof, capture_report, sealed)
            print(json.dumps(result, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'official-venue-transition-qualification':
            from race_ai.gorical.score_privacy import VENUE_TRANSITION_QUALIFICATION_SCOPE, open_score_metrics
            from race_ai.gorical.venue_transition_qualification import qualify

            _require_protected_replay(args.repo, 'qualification',
                                      '.github/workflows/keirin-gorical-venue-transition-qualification.yml',
                                      'GORICAL_VENUE_TRANSITION_QUALIFICATION')
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            report, metrics = qualify(args.repo, args.packets, private, run_id=os.getenv('GITHUB_RUN_ID', ''),
                                      attempt=os.getenv('GITHUB_RUN_ATTEMPT', ''), code_sha=os.environ['GITHUB_SHA'])
            args.day = report['day']
            scope = VENUE_TRANSITION_QUALIFICATION_SCOPE
            evidence = _seal_metrics_report(args, report, metrics, scope)
            if open_score_metrics(args.sealed_metrics.read_bytes(), private, args.day,
                                  report_ref=evidence['evidence_sha256'], scope=scope) != metrics:
                raise ValueError('GORICAL_VENUE_TRANSITION_QUALIFICATION_METRICS_READBACK')
            print(json.dumps(evidence, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'official-venue-affinity-pool':
            from race_ai.gorical.venue_affinity_receipts import WORKFLOW, score_venue_affinity_runs
            from race_ai.keirin_github_evidence_client import GitHubEvidenceClient

            _require_protected_replay(args.repo, 'venue-affinity-pool', WORKFLOW, 'GORICAL_VENUE_AFFINITY_POOL')
            if (os.getenv('GITHUB_RUN_ATTEMPT') != '1'
                    or not re.fullmatch(r'[1-9][0-9]{0,17}(?:,[1-9][0-9]{0,17}){9}', args.runs)):
                raise ValueError('GORICAL_VENUE_AFFINITY_POOL_FIRST_ATTEMPT_AND_EXACT_RUN_COUNT')
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            result = score_venue_affinity_runs(GitHubEvidenceClient(), tuple(map(int, args.runs.split(','))), private)
            print(json.dumps(result, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command in ('official-grade-round-form', 'official-venue-affinity', 'official-venue-transition'):
            from race_ai.gorical.grade_round_form import run_grade_round_form
            from race_ai.gorical.score_privacy import (
                GRADE_ROUND_METRICS_SCOPE, VENUE_AFFINITY_METRICS_SCOPE, VENUE_TRANSITION_METRICS_SCOPE,
                open_score_metrics,
            )
            from race_ai.gorical.venue_affinity import run_venue_affinity
            from race_ai.gorical.venue_transition_replay import run_venue_transition

            runner, scope, error_prefix = {
                'official-grade-round-form': (run_grade_round_form, GRADE_ROUND_METRICS_SCOPE, 'GORICAL_GRADE_ROUND'),
                'official-venue-affinity': (run_venue_affinity, VENUE_AFFINITY_METRICS_SCOPE, 'GORICAL_VENUE_AFFINITY'),
                'official-venue-transition': (
                    run_venue_transition, VENUE_TRANSITION_METRICS_SCOPE, 'GORICAL_VENUE_TRANSITION'),
            }[args.command]
            qualification = args.command == 'official-venue-transition' and args.qualification
            workflow = ('.github/workflows/keirin-gorical-venue-transition-qualification.yml' if qualification
                        else '.github/workflows/keirin-gorical-round-form.yml')
            _require_protected_replay(args.repo, 'replay', workflow, error_prefix)
            if os.environ.get('GITHUB_RUN_ATTEMPT') != '1':
                raise ValueError(f'{error_prefix}_RUN_ATTEMPT')
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            options = {}
            if args.command == 'official-venue-affinity' and args.retained_shard is not None:
                options['retained_shard'] = args.retained_shard
            if qualification:
                run_id = os.getenv('GITHUB_RUN_ID', '')
                if not run_id.isascii() or not run_id.isdigit():
                    raise ValueError('GORICAL_VENUE_TRANSITION_QUALIFICATION_RUN')
                options['qualification'] = True
            report, metrics = runner(args.repo, args.index_commit, args.day, private, **options)
            if qualification:
                report.update(qualification_run_id=run_id, qualification_code_sha=os.environ['GITHUB_SHA'])
            evidence = _seal_metrics_report(args, report, metrics, scope)
            if open_score_metrics(args.sealed_metrics.read_bytes(), private, args.day,
                                  report_ref=evidence['evidence_sha256'], scope=scope) != metrics:
                raise ValueError(f'{error_prefix}_METRICS_READBACK')
            print(json.dumps(evidence, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'weather-audit':
            from race_ai.gorical.weather_audit import run_weather_audit

            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            report = run_weather_audit(args.repo, args.day, args.index_commit, private,
                                       include_race_distance=args.include_race_distance)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0 if report['coverage']['audited_races'] else 2
        if args.command.startswith('pace-'):
            report = _pace_report(args)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        if args.command == 'benchmark':
            from race_ai.gorical.benchmark import run_benchmark

            report = run_benchmark(args.archive, mode=args.mode)
            print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
            return 0
        config = SimulationConfig(trials=args.trials,
            max_trials=args.trials if args.max_trials is None else args.max_trials, tolerance=args.tolerance)
        if args.command == 'official-replay':
            from race_ai.gorical.official import run_official_replay

            if args.include_completed_activity and not args.compare_recent_race_load:
                raise ValueError('GORICAL_COMPLETED_ACTIVITY_REQUIRES_LOAD_COMPARISON')
            if args.matchup_common_opponents and not args.compare_matchup:
                raise ValueError('GORICAL_COMMON_OPPONENTS_REQUIRES_MATCHUP_REPLAY')
            if args.matchup_history_days is not None and not args.matchup_common_opponents:
                raise ValueError('GORICAL_MATCHUP_HISTORY_LOOKBACK')
            needs_sealed_output = (
                args.compare_round_stage_form or args.compare_late_line_following or args.compare_recent_race_load
                or args.compare_acceleration_crossings or args.compare_matchup or args.compare_line_joint
            )
            if needs_sealed_output != (args.sealed_metrics is not None):
                raise ValueError('GORICAL_RESEARCH_REPLAY_REQUIRES_SEALED_OUTPUT')
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            comparisons = {key: getattr(args, key) for key in (
                'compare_cutoff_time_band', 'compare_line_role_form', 'compare_meeting_day_form', 'compare_round_stage_form',
                'compare_profile_finish_form', 'compare_historical_geometry', 'compare_ordered_mc_calibration',
                'compare_line_formation_sensitivity', 'compare_historical_back_tactics', 'compare_programmed_motion',
                'compare_rider_pace', 'compare_late_line_following', 'compare_recent_race_load',
                'compare_acceleration_crossings', 'compare_matchup', 'compare_line_joint',
            )}
            selection = None
            if args.retained_pace_study_first is not None:
                from race_ai.gorical.pace_archive import read_research_pace_selection

                if (not private or (config.trials, config.max_trials, config.tolerance) != (1000, 1000, None)
                        or any(comparisons.values())):
                    raise ValueError('GORICAL_RETAINED_PACE_REPLAY_REQUIRES_FIXED_SINGLE_ARM')
                head = check_output(['git', 'rev-parse', '--verify', 'HEAD'], cwd=args.repo, text=True).strip()
                if os.environ.get('GITHUB_SHA', head) != head:
                    raise ValueError('GORICAL_PACE_CHECKOUT_CHANGED')
                selection = read_research_pace_selection(args.repo, args.index_commit, args.retained_pace_study_first,
                                                        args.day, head, private_pem=private)
                predict = partial(predict, final_pace_scale=selection['final_pace_scale'])
            report = run_official_replay(repo=args.repo, day=args.day, index_commit=args.index_commit,
                private_pem=private, count=args.count, predict=predict, config=config,
                verify_half_lap_time=args.verify_half_lap_time, verify_line_evidence=args.verify_line_evidence,
                **({} if args.round_history_days is None else dict(round_history_lookback_days=args.round_history_days)),
                **({'include_completed_activity': True} if args.include_completed_activity else {}),
                **({'matchup_common_opponents': True} if args.matchup_common_opponents else {}),
                **({} if args.matchup_history_days is None else
                   dict(matchup_history_lookback_days=args.matchup_history_days)),
                **comparisons)
            if args.compare_round_stage_form:
                from race_ai.gorical.score_privacy import ROUND_STAGE_METRICS_SCOPE, public_round_stage_comparison

                evidence = _seal_metrics_report(args, public_round_stage_comparison(report), report,
                                                ROUND_STAGE_METRICS_SCOPE)
                print(json.dumps(evidence, sort_keys=True, ensure_ascii=True, allow_nan=False))
                return 0
            if args.compare_late_line_following:
                from race_ai.gorical.score_privacy import (
                    LATE_LINE_FOLLOWING_METRICS_SCOPE, public_late_line_following_replay,
                )

                evidence = _seal_metrics_report(args, public_late_line_following_replay(report), report,
                                                LATE_LINE_FOLLOWING_METRICS_SCOPE)
                print(json.dumps(evidence, sort_keys=True, ensure_ascii=True, allow_nan=False))
                return 0
            if args.compare_recent_race_load:
                from race_ai.gorical.score_privacy import RECENT_RACE_LOAD_METRICS_SCOPE, public_recent_race_load_replay

                evidence = _seal_metrics_report(args, public_recent_race_load_replay(report), report,
                                                RECENT_RACE_LOAD_METRICS_SCOPE)
                print(json.dumps(evidence, sort_keys=True, ensure_ascii=True, allow_nan=False))
                return 0
            if args.compare_line_joint:
                from race_ai.gorical.official import public_line_joint_replay
                from race_ai.gorical.score_privacy import LINE_JOINT_METRICS_SCOPE

                evidence = _seal_metrics_report(args, public_line_joint_replay(report), report, LINE_JOINT_METRICS_SCOPE)
                print(json.dumps(evidence, sort_keys=True, ensure_ascii=True, allow_nan=False))
                return 0
            if args.compare_matchup:
                from race_ai.gorical.official import public_matchup_replay
                from race_ai.gorical.score_privacy import MATCHUP_METRICS_SCOPE

                evidence = _seal_metrics_report(args, public_matchup_replay(report), report, MATCHUP_METRICS_SCOPE)
                print(json.dumps(evidence, sort_keys=True, ensure_ascii=True, allow_nan=False))
                return 0
            if args.compare_acceleration_crossings:
                from race_ai.gorical.score_privacy import (
                    ACCELERATION_CROSSINGS_METRICS_SCOPE, public_acceleration_crossings_replay,
                )

                evidence = _seal_metrics_report(args, public_acceleration_crossings_replay(report), report,
                                                ACCELERATION_CROSSINGS_METRICS_SCOPE)
                print(json.dumps(evidence, sort_keys=True, ensure_ascii=True, allow_nan=False))
                return 0
            if selection is not None:
                report['research_pace_selection'] = selection
        else:
            from race_ai.gorical.replay import run_replay

            if args.command == 'screen':
                from race_ai.gorical.evolution import TUNE_FIRST, TUNE_LAST, choose_research_candidate, research_candidates

                report = run_replay(args.archive, first=TUNE_FIRST, last=TUNE_LAST, predict=predict,
                                    config=config, alternatives=research_candidates(config))
                report['candidate_screening'] = choose_research_candidate(report, prioritize_hit1=True)
            else:
                report = run_replay(args.archive, first=args.first, last=args.last, predict=predict, config=config)
    except (CalledProcessError, ImportError, KeyError, OSError, TypeError, ValueError, OverflowError) as error:
        # Exceptions from the archive or model must not expose per-race material.
        print(json.dumps(dict(state='GORICAL_RUN_HELD', error_type=type(error).__name__)), file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
    return 0 if report['scores'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
