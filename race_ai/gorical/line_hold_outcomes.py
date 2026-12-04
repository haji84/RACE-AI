"""Score already frozen GORICAL line-hold replays against corroborated public results."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from itertools import permutations
import re

from race_ai import keirin_github_origin_evidence as origin
from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1 import line_hold_public_score as public_scores
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, checked_sha, clock, digest
from scripts.keirin_dt_r1_line_hold_settle import RESULT_REF, _published_results_at

from . import line_hold_replay as replay
from .official import T15
from .replay import _scores, _summarize, race_metrics, seed_for
from .score_privacy import OFFICIAL_LINE_HOLD_REPLAY_METRICS_SCOPE, check_score_metrics, open_score_metrics


SCORE_SCHEMA = 'GORICAL_OFFICIAL_LINE_HOLD_OUTCOMES_V1'
SCOPE = 'RETROSPECTIVE_PUBLIC_TWO_PROVIDER_LINE_HOLD_OUTCOMES'
EXACT_MATCH, AFTER_BOTH_CUTOFFS = 'EXACT_MATCH', 'AFTER_BOTH_CUTOFFS'
_REPLAY_WORKFLOW = '.github/workflows/keirin-gorical-line-hold-replay.yml'
_RESULT_REF = 'refs/remotes/origin/' + RESULT_REF.removeprefix('refs/heads/')
_METRICS_MEMBER = 'metrics.sealed.json'
_ZERO_EVIDENCE = ('provider_source_requests', 'target_result_reads', 'prospective_forecasts')


def _need(condition, reason):
    if not condition:
        raise ValueError('GORICAL_LINE_HOLD_OUTCOMES_' + reason)


def _known_ancestor(repo, pin, ref, reason):
    status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, ref, okay=True)
    _need(status == 0, reason)


def _validated_case(case, day, source_run, frozen_at, *, prospective=False):
    forecast = case['forecast']
    race_id, cutoff, inputs = case['race_id'], clock(case['cutoff_at']), clock(case['inputs_as_of'])
    proof = case['source_proof']
    valid_input_clock = inputs <= cutoff - T15 if prospective else inputs == cutoff - T15
    _need(public_scores._race_id(race_id, day) and cutoff.astimezone(RACE_TIMEZONE).date().isoformat() == day
          and forecast['race_id'] == race_id and clock(forecast['cutoff_at']) == cutoff
          and inputs == clock(forecast['inputs_as_of']) and valid_input_clock
          and case['line_status'] in replay._LINE_STATUSES and proof['capture_run_id'] == source_run
          and archive.COMMIT.fullmatch(proof['store_sha']) and clock(proof['readback_at']) <= inputs <= frozen_at
          and forecast['seed'] == seed_for(race_id) and forecast['simulation']['trials'] == 1000
          and forecast['coverage']['line_source'] == 'unknown_no_assumed_team', 'FORECAST_BINDING')
    _need(checked_sha(case['forecast_input_sha256']) == forecast['input_sha256']
          and checked_sha(case['training_sha256']) == forecast['training_sha256'], 'FORECAST_HASH')
    for field in ('source_sha256', 'target_input_sha256'):
        checked_sha(case[field])
    for field in replay._SOURCE_PROOF_FIELDS:
        if field.endswith('sha256'):
            checked_sha(proof[field])
    field = forecast['marginals']
    _need(type(field) is dict and 3 <= len(field) <= 9 and set(field) <= set('123456789'), 'FORECAST_FIELD')
    cars = sorted(field)
    for distribution, size in ((forecast['trifecta'], 3), (forecast['exacta'], 2),
                               (forecast['phases']['GOAL']['leader'], 1)):
        _need(type(distribution) is dict
              and distribution.keys() == {'-'.join(order) for order in permutations(cars, size)}, 'FORECAST_SUPPORT')
        race_metrics(distribution, cars[:size])
    return race_id, {'cutoff_at': case['cutoff_at'], 'starter_cars': sorted(map(int, cars))}, forecast


def _replay_cases(report, private, day, frozen_at):
    if type(private) is not dict or set(private) != set(report) | {'cases'}:
        raise ValueError('GORICAL_LINE_HOLD_OUTCOMES_SEALED_REPORT_FIELDS')
    cases = private['cases']
    _need(type(cases) is list and len(cases) == report['replayed_races']
          and {key: private[key] for key in report} == report, 'SEALED_REPORT_BINDING')
    validated = [_validated_case(case, day, report['source_run_id'], frozen_at) for case in cases]
    versions = {item[2]['model_version'] for item in validated}
    _need(len({item[0] for item in validated}) == len(cases)
          and len(versions) == 1 and all(re.fullmatch(r'gorical-[a-z0-9-]{1,60}', version) for version in versions),
          'FORECAST_COHORT')
    coverage = Counter(case['line_status'] for case in cases)
    history = [case['prior_history']['strict_races'] for case in cases]
    by_source = report['source_cards_by_line_status']
    _need(set(by_source) == set(replay._LINE_STATUSES)
          and report['replayed_by_line_status'] == {key: coverage[key] for key in replay._LINE_STATUSES}
          and all(type(by_source[key]) is int and by_source[key] >= coverage[key] for key in replay._LINE_STATUSES)
          and sum(by_source.values()) == report['source_cards_verified'] == len(cases) + report['forecast_holds']
          and all(type(n) is int and n >= 0 for n in history)
          and sum(history) == report['prior_history_races']
          and sum(bool(n) for n in history) == report['replayed_races_with_prior_history'], 'FORECAST_COVERAGE')
    binding = dict(day_jst=day, index_commit=report['index_commit'], source_run_id=report['source_run_id'],
                   model_version=next(iter(versions)),
                   cases=[{key: value for key, value in case.items() if key != 'forecast'} for case in cases])
    _need(checked_sha(report['input_binding_sha256']) == digest(binding), 'INPUT_BINDING')
    return validated


def _read_replay(client, day, run_id, attempt, code_sha, private_pem, at):
    policy = origin.OriginPolicy(allowed_events=('workflow_dispatch',), producer_workflow_path=_REPLAY_WORKFLOW,
        readback_workflow_path=_REPLAY_WORKFLOW, producer_job_name='official-line-hold-replay',
        producer_artifact_name='gorical-official-line-hold-replay-{run_id}-' + str(attempt),
        producer_archive_members=('summary.json', _METRICS_MEMBER))
    packet = client.read_run_bundle(run_id, policy=policy, attempt=attempt, producer_only=True)['producer']
    run = packet['run']
    _need(run['status'] == 'completed' and run['conclusion'] == 'success' and run['head_sha'] == code_sha,
          'REPLAY_RUN')
    verified = origin._bundle(packet, role='producer', policy=policy)
    _need(verified['run_id'] == int(run_id) and verified['commit'] == code_sha and verified['completed_at'] <= at,
          'REPLAY_ORIGIN')
    retained = verified['report']
    report = {key: value for key, value in retained.items() if key not in ('evidence_sha256', 'metrics_cipher_sha256')}
    sealed = verified['members'][_METRICS_MEMBER]
    ref = checked_sha(retained['evidence_sha256'])
    _need(ref == digest(report) and retained['metrics_cipher_sha256'] == sha256(sealed).hexdigest()
          and report['schema'] == replay.SCHEMA and report['scope'] == replay.SCOPE and report['day_jst'] == day
          and report['state'] == 'REPLAYED_OFFICIAL_LINE_HOLD_INPUTS'
          and type(report['replayed_races']) is int and 0 < report['replayed_races'] <= 600
          and type(report['index_commit']) is str and archive.COMMIT.fullmatch(report['index_commit'])
          and type(report['source_run_id']) is str and archive.RUN.fullmatch(report['source_run_id'])
          and all(type(report[key]) is int and report[key] == 0 for key in _ZERO_EVIDENCE),
          'REPLAY_REPORT')
    observed_at = clock(codec._checked_cipher(sealed)['observed_at'])
    # GitHub timestamps the upload to whole seconds while the seal records microseconds.
    uploaded_at = clock(packet['artifact']['created_at'])
    _need(verified['started_at'] <= observed_at < uploaded_at + timedelta(seconds=1), 'REPLAY_SEAL_CLOCK')
    check_score_metrics(sealed, day, report_ref=ref, scope=OFFICIAL_LINE_HOLD_REPLAY_METRICS_SCOPE)
    private = open_score_metrics(sealed, private_pem, day, report_ref=ref, scope=OFFICIAL_LINE_HOLD_REPLAY_METRICS_SCOPE)
    return verified, _replay_cases(report, private, day, observed_at)


def evaluate(repo, day, *, replay_run_id, replay_attempt, replay_code_sha, result_commit, private_pem,
             cutoff_policy=EXACT_MATCH, client=None, now=None):
    """Authenticate a successful protected replay before opening either public result blob."""
    day_date = checked_day(day)
    at = now or datetime.now(timezone.utc)
    _need(isinstance(at, datetime) and at.utcoffset() is not None and day_date <= at.astimezone(RACE_TIMEZONE).date()
          and isinstance(replay_run_id, str) and archive.RUN.fullmatch(replay_run_id)
          and type(replay_attempt) is int and 1 <= replay_attempt < 10**9
          and all(isinstance(pin, str) and archive.COMMIT.fullmatch(pin) for pin in (replay_code_sha, result_commit))
          and cutoff_policy in (EXACT_MATCH, AFTER_BOTH_CUTOFFS)
          and type(private_pem) is bytes and bool(private_pem), 'SCOPE')
    _known_ancestor(repo, replay_code_sha, 'HEAD', 'REPLAY_CODE_ANCESTRY')
    try:
        verified, cases = _read_replay(client if client is not None else GitHubEvidenceClient(), day,
                                      replay_run_id, replay_attempt, replay_code_sha, private_pem, at)
    except (KeyError, TypeError, ArithmeticError, AttributeError):
        raise ValueError('GORICAL_LINE_HOLD_OUTCOMES_MALFORMED_REPLAY') from None
    _known_ancestor(repo, result_commit, _RESULT_REF, 'RESULT_ANCESTRY')
    pin, snapshots = _published_results_at(repo, day, result_commit)
    _need(pin == result_commit, 'RESULT_PIN')
    result_sha, published = snapshots['results']
    roster_sha, roster = snapshots['rosters']
    outcomes, checked_at = public_scores._index_results(published, day, at)
    rosters = public_scores._index_roster(roster, day, checked_at)
    rows, markets = [], {}
    distinct_cutoff_scored = 0
    for race_id, selection, forecast in cases:
        roster_row = rosters.get(race_id)
        status, finish = public_scores._result(outcomes.get(race_id), selection, checked_at, roster_row,
                                               allow_distinct_cutoffs=cutoff_policy == AFTER_BOTH_CUTOFFS)
        row = dict(race_id=race_id, state=status)
        if finish is not None:
            distinct_cutoff_scored += clock(roster_row['published_cutoff_at']) != clock(selection['cutoff_at'])
            row['scores'] = _scores(forecast, finish, None)
            for market, values in row['scores'].items():
                markets.setdefault(market, []).append(values)
        rows.append(row)
    counts = Counter(row['state'] for row in rows)
    report = dict(
        schema=SCORE_SCHEMA, scope=SCOPE, day_jst=day, replay_run_id=replay_run_id, replay_attempt=replay_attempt,
        replay_code_sha=replay_code_sha, replay_artifact_id=verified['artifact_id'],
        replay_zip_sha256=verified['archive_sha256'], replay_evidence_sha256=verified['report']['evidence_sha256'],
        result_commit=pin, result_sha256=result_sha, roster_sha256=roster_sha,
        cutoff_policy=cutoff_policy, evaluated_at=at.isoformat(), distinct_cutoff_scored=distinct_cutoff_scored,
        result_checked_at=checked_at.isoformat() if checked_at is not None else None, cohort_forecasts=len(cases),
        scored_races=counts['matched'], result_states={key: counts[key] for key in public_scores._RESULT_STATES},
        prospective_forecasts=0, official_originals=0, provider_source_requests=0, state_writes=0,
    )
    return report, dict(report, cases=rows, scores={market: _summarize(values) for market, values in markets.items()})
