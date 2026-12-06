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
from .line_contest_study import STUDY_SHA256
from .official import T15
from .replay import _scores, _summarize, race_metrics, seed_for
from .score_privacy import (
    OFFICIAL_LINE_HOLD_FORECAST_SCOPE, OFFICIAL_LINE_HOLD_REPLAY_METRICS_SCOPE, check_score_metrics, open_score_metrics,
)


SCORE_SCHEMA = 'GORICAL_OFFICIAL_LINE_HOLD_OUTCOMES_V1'
SCOPE = 'RETROSPECTIVE_PUBLIC_TWO_PROVIDER_LINE_HOLD_OUTCOMES'
PROSPECTIVE_SCORE_SCHEMA = 'GORICAL_OFFICIAL_LINE_HOLD_PROSPECTIVE_OUTCOMES_V1'
PROSPECTIVE_SCOPE = 'PROSPECTIVE_PUBLIC_TWO_PROVIDER_LINE_HOLD_OUTCOMES'
EXACT_MATCH, AFTER_BOTH_CUTOFFS = 'EXACT_MATCH', 'AFTER_BOTH_CUTOFFS'
PUBLIC_T15_HOLD = 'PUBLIC_CUTOFF_T15_MARGIN'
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
    historical_fragmented_holds = report.get('historical_fragmented_label_hold_cards', 0)
    _need(set(by_source) == set(replay._LINE_STATUSES)
          and report['replayed_by_line_status'] == {key: coverage[key] for key in replay._LINE_STATUSES}
          and all(type(by_source[key]) is int and by_source[key] >= coverage[key] for key in replay._LINE_STATUSES)
          and type(historical_fragmented_holds) is int and 0 <= historical_fragmented_holds <= by_source['MISSING']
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


def _score_cases(repo, day, result_commit, cases, at, cutoff_policy, *, readback_at=None, paired_forecasts=None,
                 allow_paired_subset=False):
    if paired_forecasts is not None:
        race_ids = {race_id for race_id, _, _ in cases}
        _need(len(race_ids) == len(cases) and paired_forecasts.keys() <= race_ids
              and (allow_paired_subset or paired_forecasts.keys() == race_ids), 'PAIRED_FORECAST_SUPPORT')
    _known_ancestor(repo, result_commit, _RESULT_REF, 'RESULT_ANCESTRY')
    pin, snapshots = _published_results_at(repo, day, result_commit)
    _need(pin == result_commit, 'RESULT_PIN')
    result_sha, published = snapshots['results']
    roster_sha, roster = snapshots['rosters']
    outcomes, checked_at = public_scores._index_results(published, day, at)
    rosters = public_scores._index_roster(roster, day, checked_at)
    rows, markets = [], {}
    distinct_cutoff_scored = public_cutoff_margin_held = 0
    for race_id, selection, forecast in cases:
        roster_row = rosters.get(race_id)
        public_cutoff = roster_row.get('published_cutoff_at') if roster_row else None
        if (readback_at is not None and public_cutoff is not None
                and readback_at > min(clock(public_cutoff), clock(selection['cutoff_at'])) - T15):
            public_cutoff_margin_held += 1
            rows.append(dict(race_id=race_id, state='held', exclusion=PUBLIC_T15_HOLD))
            continue
        status, finish = public_scores._result(outcomes.get(race_id), selection, checked_at, roster_row,
                                               allow_distinct_cutoffs=cutoff_policy == AFTER_BOTH_CUTOFFS)
        row = dict(race_id=race_id, state=status)
        if finish is not None:
            distinct_cutoff_scored += clock(roster_row['published_cutoff_at']) != clock(selection['cutoff_at'])
            row['scores'] = _scores(forecast, finish, None)
            if paired_forecasts is not None and race_id in paired_forecasts:
                row['challenger_scores'] = _scores(paired_forecasts[race_id], finish, None)
            for market, values in row['scores'].items():
                markets.setdefault(market, []).append(values)
        rows.append(row)
    counts = Counter(row['state'] for row in rows)
    evidence = dict(result_commit=pin, result_sha256=result_sha, roster_sha256=roster_sha,
                    cutoff_policy=cutoff_policy, evaluated_at=at.isoformat(),
                    distinct_cutoff_scored=distinct_cutoff_scored,
                    result_checked_at=checked_at.isoformat() if checked_at is not None else None,
                    cohort_forecasts=len(cases), scored_races=counts['matched'],
                    result_states={key: counts[key] for key in public_scores._RESULT_STATES})
    if readback_at is not None:
        evidence['public_cutoff_margin_held'] = public_cutoff_margin_held
    return evidence, rows, {market: _summarize(values) for market, values in markets.items()}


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
    evidence, rows, scores = _score_cases(repo, day, result_commit, cases, at, cutoff_policy)
    report = dict(
        schema=SCORE_SCHEMA, scope=SCOPE, day_jst=day, replay_run_id=replay_run_id, replay_attempt=replay_attempt,
        replay_code_sha=replay_code_sha, replay_artifact_id=verified['artifact_id'],
        replay_zip_sha256=verified['archive_sha256'], replay_evidence_sha256=verified['report']['evidence_sha256'],
        **evidence,
        prospective_forecasts=0, official_originals=0, provider_source_requests=0, state_writes=0,
    )
    return report, dict(report, cases=rows, scores=scores)


def _read_prospective(repo, day, archive_commit, origin_run_id, private_pem, at):
    from .line_hold_archive import read_prospective_origin

    retained = read_prospective_origin(repo, archive_commit, origin_run_id)
    return _checked_prospective(repo, retained, day, archive_commit, origin_run_id, private_pem, at)


def _checked_prospective(repo, retained, day, archive_commit, origin_run_id, private_pem, at):
    from scripts import keirin_gorical_line_hold_shadow as native

    _need(type(retained) is dict and retained['run_id'] == origin_run_id and retained['day_jst'] == day
          and retained['archive_commit'] == archive_commit, 'PROSPECTIVE_RETAINED_ORIGIN')
    proof, raw, slots = (retained[key] for key in ('proof', 'forecast_cipher', 'verified_slots'))
    code = proof['code_commit']
    _need(type(code) is str and archive.COMMIT.fullmatch(code) and proof['run_id'] == origin_run_id
          and proof['schema'] == native.ORIGIN_SCHEMA and proof['day_jst'] == day, 'PROSPECTIVE_ORIGIN')
    _known_ancestor(repo, code, 'HEAD', 'PROSPECTIVE_CODE_ANCESTRY')
    verified = native._slots(slots)
    readback_at = clock(proof['readback_completed_at'])
    _need(verified and type(proof['verified_pre_cutoff_forecasts']) is int
          and len(verified) == proof['verified_pre_cutoff_forecasts']
          and checked_sha(proof['verified_slot_set_sha256']) == digest(slots)
          and readback_at <= at and all(readback_at <= clock(row['cutoff_at']) - T15 for row in slots),
          'PROSPECTIVE_SLOT_CLOCKS')
    forecast_sha = checked_sha(proof['metrics_cipher_sha256'])
    report_sha = checked_sha(proof['producer_evidence_sha256'])
    keeper_sha = checked_sha(retained['evidence_sha256'])
    _need(type(raw) is bytes and sha256(raw).hexdigest() == forecast_sha, 'PROSPECTIVE_CIPHER')
    check_score_metrics(raw, day, report_ref=report_sha, scope=OFFICIAL_LINE_HOLD_FORECAST_SCOPE)
    sealed_at = clock(codec._checked_cipher(raw)['observed_at'])
    _need(sealed_at <= readback_at, 'PROSPECTIVE_SEAL_CLOCK')
    private = open_score_metrics(raw, private_pem, day, report_ref=report_sha, scope=OFFICIAL_LINE_HOLD_FORECAST_SCOPE)
    _need(type(private) is dict and private.keys() == {'report', 'cases'}, 'PROSPECTIVE_PRIVATE_FIELDS')
    prepared, cases = private['report'], private['cases']
    _need(type(prepared) is dict and digest(prepared) == report_sha
          and prepared['schema'] == replay.PREPARED_SCHEMA and prepared['scope'] == replay.PROSPECTIVE_SCOPE
          and prepared['day_jst'] == day and prepared['source_run_id'] == proof['source_run_id']
          and prepared['code_commit'] == code and prepared['index_commit'] == proof['index_commit']
          and prepared['producer_run_id'] == origin_run_id and type(cases) is list
          and type(proof['prepared_races']) is int and len(cases) == proof['prepared_races'] == prepared['prepared_races'],
          'PROSPECTIVE_PREPARED_REPORT')
    rows = native._slots(prepared['slots'])
    _need(native._rows(cases, day) == prepared['slots'] and len(rows) == len(cases)
          and all(rows.get(slot) == row for slot, row in verified.items()), 'PROSPECTIVE_CASE_SLOT_BINDING')
    admitted, witnessed_cases = [], []
    for case in cases:
        if native._rows([case], day)[0]['slot_sha256'] in verified:
            validated = _validated_case(case, day, proof['source_run_id'], sealed_at, prospective=True)
            _need(validated[2]['model_version'] == prepared['model_version'], 'PROSPECTIVE_MODEL_VERSION')
            admitted.append(validated)
            witnessed_cases.append(case)
    _need(len(admitted) == len(verified), 'PROSPECTIVE_COHORT')
    study_sha = proof.get('contest_study_sha256')
    contenders = _prospective_contenders(witnessed_cases, day, study_sha)
    public = dict(archive_commit=archive_commit, origin_run_id=origin_run_id, origin_code_sha=code,
                  origin_evidence_sha256=keeper_sha, origin_proof_sha256=digest(proof),
                  producer_evidence_sha256=report_sha, forecast_cipher_sha256=forecast_sha,
                  verified_slot_set_sha256=proof['verified_slot_set_sha256'],
                  readback_completed_at=readback_at.isoformat(), prepared_forecasts=len(cases),
                  unverified_forecasts_held=len(cases) - len(admitted))
    return public, admitted, contenders, study_sha


def _prospective_contenders(cases, day, study_sha):
    from . import line_contest_study

    if study_sha != line_contest_study.STUDY_SHA256:
        return {}
    contenders = {}
    try:
        for case in cases:
            forecast = line_contest_study.checked_prospective_contest(case, day)
            if forecast is not None:
                _need(case['contest_study_sha256'] == study_sha, 'PROSPECTIVE_CONTEST_COHORT')
                contenders[case['race_id']] = forecast
        versions = {(forecast['model_version'], digest(forecast['config'])) for forecast in contenders.values()}
        _need(len(versions) <= 1, 'PROSPECTIVE_CONTEST_MODEL_COHORT')
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        # A malformed candidate with a valid control must not change the baseline cohort.
        return {}
    return contenders


def _private_contest_comparison(rows, contenders, study_sha):
    paired = []
    matched = 0
    baseline, challenger = {}, {}
    for row in rows:
        if row['race_id'] not in contenders:
            continue
        paired.append(dict(row))
        if 'challenger_scores' not in row:
            continue
        matched += 1
        for market, score in row['scores'].items():
            baseline.setdefault(market, []).append(score)
        for market, score in row.pop('challenger_scores').items():
            challenger.setdefault(market, []).append(score)
    forecast = next(iter(contenders.values()))
    return dict(contest_study_sha256=study_sha, model_version=forecast['model_version'],
                configuration_sha256=digest(forecast['config']), cohort_forecasts=len(contenders), scored_races=matched,
                cases=paired, baseline={market: _summarize(scores) for market, scores in baseline.items()},
                challenger={market: _summarize(scores) for market, scores in challenger.items()})


def evaluate_prospective(repo, day, *, archive_commit, origin_run_id, result_commit, private_pem,
                         cutoff_policy=AFTER_BOTH_CUTOFFS, now=None):
    """Score the independently verified subset of a previously retained native forecast."""
    day_date = checked_day(day)
    at = datetime.now(timezone.utc) if now is None else now
    _need(isinstance(at, datetime) and at.utcoffset() is not None and day_date <= at.astimezone(RACE_TIMEZONE).date()
          and type(origin_run_id) is str and archive.RUN.fullmatch(origin_run_id)
          and all(type(pin) is str and archive.COMMIT.fullmatch(pin) for pin in (archive_commit, result_commit))
          and cutoff_policy in (EXACT_MATCH, AFTER_BOTH_CUTOFFS)
          and type(private_pem) is bytes and bool(private_pem), 'PROSPECTIVE_SCOPE')
    try:
        binding, cases, contenders, study_sha = _read_prospective(repo, day, archive_commit, origin_run_id,
                                                                  private_pem, at)
    except (KeyError, TypeError, ArithmeticError, AttributeError):
        raise ValueError('GORICAL_LINE_HOLD_OUTCOMES_MALFORMED_PROSPECTIVE') from None
    evidence, rows, scores = _score_cases(repo, day, result_commit, cases, at, cutoff_policy,
                                          readback_at=clock(binding['readback_completed_at']),
                                          paired_forecasts=contenders or None, allow_paired_subset=True)
    report = dict(schema=PROSPECTIVE_SCORE_SCHEMA, scope=PROSPECTIVE_SCOPE, day_jst=day, **binding, **evidence,
                  prospective_forecasts=len(cases), official_originals=0, provider_source_requests=0, state_writes=0)
    details = dict(report, cases=rows, scores=scores)
    if contenders:
        details['contest_comparison'] = _private_contest_comparison(rows, contenders, study_sha)
    elif study_sha == STUDY_SHA256:
        details['contest_proof_held'] = study_sha
    return report, details
