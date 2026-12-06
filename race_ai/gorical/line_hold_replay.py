"""Use independently witnessed official starter cards with unresolved lines."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from subprocess import SubprocessError

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1 import official_inputs
from research.chatgpt_dt_r1 import official_line_hold_inputs as line_hold_inputs
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from . import line_contest_study as contest_study
from .freeze import _check_card, _utc
from .model import MODEL_VERSION, SimulationConfig, predict
from .official import T15, official_model_history_record, official_race
from .replay import _summarize, seed_for


SCHEMA = 'GORICAL_OFFICIAL_LINE_HOLD_REPLAY_V1'
SCOPE = 'RETROSPECTIVE_OFFICIAL_LINE_HOLD_INPUTS'
CONTEST_SCOPE = 'RETROSPECTIVE_OFFICIAL_CONTEST_HYPOTHESES'
PROSPECTIVE_SCOPE = 'LIVE_OFFICIAL_LINE_HOLD_FORECASTS'
PREPARED_SCHEMA = 'GORICAL_OFFICIAL_LINE_HOLD_FORECASTS_V1'
READBACK_RESERVE = timedelta(minutes=5)
CONTEST_COMPUTE_RESERVE = timedelta(seconds=15)
_LINE_STATUSES = ('MISSING', 'CONTESTED')
_SOURCE_PROOF_FIELDS = ('capture_run_id', 'store_sha', 'readback_at', 'producer_zip_sha256', 'readback_zip_sha256',
                        'registry_cipher_sha256', 'receipt_sha256')


def forecast_slot(day, race_id):
    return digest(dict(scope=PROSPECTIVE_SCOPE, day=day, race_id=race_id))


def _attach_contest(case, contestant, *, prospective_layout=None):
    forecast = case['forecast']
    if (contestant['coverage']['line_source'] != 'supplied_hypotheses'
            or contestant['marginals'].keys() != forecast['marginals'].keys()
            or any(contestant[key] != forecast[key] for key in (
                'race_id', 'cutoff_at', 'inputs_as_of', 'seed', 'training_sha256', 'model_version', 'config'))
            or contestant['simulation']['trials'] != forecast['simulation']['trials']
            or len(contestant['simulation']['line_hypothesis_trials']) != 2
            or not all(contestant['simulation']['line_hypothesis_trials'])):
        raise ValueError('GORICAL_LINE_CONTEST_FORECAST_BINDING')
    contestant['simulation'].pop('elapsed_seconds', None)
    fields = dict(contest_forecast=contestant, contest_forecast_sha256=digest(contestant))
    if prospective_layout is not None:
        fields.update(contest_study_sha256=contest_study.STUDY_SHA256, contest_layout_sha256=digest(prospective_layout))
    case.update(fields)


def _forecast_case(race_id, card, proof, reader, venues, config, input_clock, source_run_id, *, cohort,
                   compare_contest=False, contest_inputs=None):
    cutoff = clock(card['official_cutoff_at'])
    input_at = input_clock.isoformat()
    if proof['capture_run_id'] != source_run_id:
        raise ValueError('GORICAL_LINE_HOLD_REPLAY_CLOCK_OR_RUN')
    target = line_hold_inputs._target(card, proof, prediction_at=input_at)
    if (target['race_id'] != race_id or target['line_status'] != card['line_status']
            or target['lines_known'] is not False or target['line_groups'] or target['published_line_groups']):
        raise ValueError('GORICAL_LINE_HOLD_REPLAY_TARGET')
    target['cohort'] = cohort
    inputs = official_race(target, input_at, venues=venues)
    if 'lines' in inputs or 'line_hypotheses' in inputs:
        raise ValueError('GORICAL_LINE_HOLD_REPLAY_UNRESOLVED_LINES')
    support = reader._arguments_for_target(target, input_at)
    history, history_proof = official_inputs._history(
        support['history_records'], target, input_at, support['history_verifier'])
    strict_history = [prior for row in history if (prior := official_model_history_record(row, input_at)) is not None]
    _check_card(inputs, strict_history, race_id, target['day'], input_clock, cutoff)
    seed = seed_for(race_id)
    forecast = predict(inputs, strict_history, seed=seed, config=config)
    if (forecast['race_id'] != race_id or clock(forecast['cutoff_at']) != cutoff
            or clock(forecast['inputs_as_of']) != input_clock or forecast['seed'] != seed
            or forecast['model_version'] != MODEL_VERSION
            or forecast['coverage']['line_source'] != 'unknown_no_assumed_team'):
        raise ValueError('GORICAL_LINE_HOLD_REPLAY_FORECAST_BINDING')
    forecast['simulation'].pop('elapsed_seconds', None)
    case = dict(
        race_id=race_id, cutoff_at=cutoff.isoformat(), inputs_as_of=input_at, line_status=target['line_status'],
        source_sha256=checked_sha(card['source_sha256']),
        source_proof={key: proof[key] for key in _SOURCE_PROOF_FIELDS},
        target_input_sha256=checked_sha(target['input_sha256']),
        forecast_input_sha256=checked_sha(forecast['input_sha256']),
        training_sha256=checked_sha(forecast['training_sha256']),
        prior_history=dict(history_proof, strict_races=len(strict_history)),
        forecast=forecast,
    )
    if contest_inputs is not None:
        contest_inputs.update(race_inputs=inputs, history=strict_history)
    if compare_contest:
        hypotheses = contest_study.contest_hypotheses(card['contest_layout'])
        contestant = predict(dict(inputs, line_hypotheses=hypotheses), strict_history, seed=seed, config=config)
        _attach_contest(case, contestant, prospective_layout=card['contest_layout'] if cohort == 'prospective' else None)
    return case


def _restore_cards(store, source_run_id, private_pem, at, *, fresh_source_commit=None,
                   include_contest_layout=False):
    try:
        cards, source_held = line_hold_inputs.restore_cards(
            store, source_run_id, private_pem, client=GitHubEvidenceClient(), now=at,
            include_contest_layout=include_contest_layout,
            **({'fresh_source_commit': fresh_source_commit} if fresh_source_commit is not None else {}))
    except (KeyError, OSError, TypeError, ValueError):
        return {}, 0, 1
    return cards, source_held, 0


def _contest_scores(repo, day, result_commit, cases, source_run_id, at):
    from .line_hold_outcomes import AFTER_BOTH_CUTOFFS, _score_cases, _validated_case

    controls = [_validated_case(case, day, source_run_id, at) for case in cases]
    challengers = {case['race_id']: case['contest_forecast'] for case in cases}
    evidence, rows, baseline = _score_cases(repo, day, result_commit, controls, at, AFTER_BOTH_CUTOFFS,
                                           paired_forecasts=challengers)
    metrics = defaultdict(list)
    for row in rows:
        for market, score in row.get('challenger_scores', {}).items():
            metrics[market].append(score)
    public = dict(result_commit=result_commit, result_binding_sha256=digest(evidence),
                  paired_races=len(cases), scored_races=evidence['scored_races'],
                  changed_rank_law_races=sum(case['forecast']['trifecta'] != case['contest_forecast']['trifecta']
                                             for case in cases))
    return public, dict(outcome_evidence=evidence, rows=rows, baseline=baseline,
                        challenger={market: _summarize(scores) for market, scores in metrics.items()})


def run_line_hold_replay(repo, day, *, index_commit, source_run_id, private_pem, config, now=None,
                         contest_result_commit=None):
    """Replay witnessed inputs, optionally scoring a retrospective contest study."""
    day_iso = checked_day(day)
    at = datetime.now(timezone.utc) if now is None else now
    if (type(index_commit) is not str or not archive.COMMIT.fullmatch(index_commit)
            or type(source_run_id) is not str or not archive.RUN.fullmatch(source_run_id)
            or type(private_pem) is not bytes or not private_pem
            or (contest_result_commit is not None and (type(contest_result_commit) is not str
                or not archive.COMMIT.fullmatch(contest_result_commit)))
            or type(config) is not SimulationConfig or config != SimulationConfig()
            or not isinstance(at, datetime) or at.utcoffset() is None
            or day_iso > at.astimezone(RACE_TIMEZONE).date()):
        raise ValueError('GORICAL_LINE_HOLD_REPLAY_SCOPE')
    store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
    if store.head != index_commit or store.day != day:
        raise ValueError('GORICAL_LINE_HOLD_REPLAY_ARCHIVE')
    cards, source_held, source_registry_held = _restore_cards(
        store, source_run_id, private_pem, at, include_contest_layout=contest_result_commit is not None)
    source_counts = dict.fromkeys(_LINE_STATUSES, 0)
    replay_counts = dict.fromkeys(_LINE_STATUSES, 0)
    historical_fragmented_holds = projected_contests = 0
    compare_contests = contest_result_commit is not None
    contest_layout_holds = Counter()
    cases = []
    if cards:
        reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
        venues = VenueStore.load()
        for race_id, (card, proof) in sorted(cards.items()):
            status = card.get('line_status')
            if status not in _LINE_STATUSES or race_id in store.index['originals']:
                continue
            source_counts[status] += 1
            historical_fragmented_holds += card.get('historical_fragmented_label_hold') is True
            if compare_contests:
                if status != 'CONTESTED':
                    continue
                if not card.get('contest_layout'):
                    contest_layout_holds[card.get('contest_layout_hold', 'NO_VERIFIED_LAYOUT')] += 1
                    continue
                projected_contests += 1
            try:
                input_clock = clock(card['official_cutoff_at']) - T15
                if input_clock > at:
                    continue
                case = _forecast_case(race_id, card, proof, reader, venues, config, input_clock,
                                      source_run_id, cohort='retrospective',
                                      compare_contest=compare_contests)
            except (ArithmeticError, KeyError, OSError, TypeError, ValueError):
                continue
            cases.append(case)
            replay_counts[status] += 1
    source_verified = sum(source_counts.values())
    history_counts = [case['prior_history']['strict_races'] for case in cases]
    input_binding = dict(day_jst=day, index_commit=index_commit, source_run_id=source_run_id, model_version=MODEL_VERSION,
                         cases=[{key: value for key, value in case.items() if key not in ('forecast', 'contest_forecast')}
                                for case in cases])
    public = dict(
        schema=SCHEMA, scope=SCOPE, day_jst=day, index_commit=index_commit, source_run_id=source_run_id,
        state='REPLAYED_OFFICIAL_LINE_HOLD_INPUTS' if cases else 'HELD_NO_VERIFIED_LINE_HOLD_REPLAY',
        source_cards_verified=source_verified, source_cards_held=source_held + len(cards) - source_verified,
        source_registry_held=source_registry_held, replayed_races=len(cases), forecast_holds=source_verified - len(cases),
        source_cards_by_line_status=source_counts, replayed_by_line_status=replay_counts,
        historical_fragmented_label_hold_cards=historical_fragmented_holds,
        prior_history_races=sum(history_counts), replayed_races_with_prior_history=sum(bool(count) for count in history_counts),
        target_result_reads=0, provider_source_requests=0, prospective_forecasts=0,
        input_binding_sha256=digest(input_binding),
    )
    details = {'cases': cases}
    if compare_contests:
        if cases:
            comparison, details['contest_scores'] = _contest_scores(repo, day, contest_result_commit, cases,
                                                                    source_run_id, at)
        else:
            comparison = dict(result_commit=contest_result_commit, result_binding_sha256=None,
                              paired_races=0, scored_races=0, changed_rank_law_races=0)
        comparison.update(projected_layouts=projected_contests,
                          layout_holds=sum(contest_layout_holds.values()),
                          layout_hold_reasons=dict(sorted(contest_layout_holds.items())))
        public.update(scope=CONTEST_SCOPE, target_result_reads=int(bool(cases)), contest_comparison=comparison,
                      forecast_holds=projected_contests - len(cases),
                      state='COMPARED_OFFICIAL_CONTEST_LAYOUTS' if cases else 'HELD_NO_CONTEST_PAIR')
    return public, {**public, **details}


def _now():
    return datetime.now(timezone.utc)


def prepare_line_hold_forecasts(repo, day, *, index_commit, source_run_id, private_pem,
                                fresh_source_commit=None, retained_slots=(), now=_now):
    """Prepare predictions at the real input clock, leaving time for independent readback."""
    started = _utc(now())
    if (checked_day(day) != started.astimezone(RACE_TIMEZONE).date() or
            type(index_commit) is not str or not archive.COMMIT.fullmatch(index_commit) or
            type(source_run_id) is not str or not archive.RUN.fullmatch(source_run_id) or
            type(private_pem) is not bytes or not private_pem):
        raise ValueError('GORICAL_LINE_HOLD_PROSPECTIVE_SCOPE')
    store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
    if store.head != index_commit or store.day != day:
        raise ValueError('GORICAL_LINE_HOLD_PROSPECTIVE_ARCHIVE')
    enrollment_open = contest_study.study_active(day)
    cards, source_held, source_registry_held = _restore_cards(
        store, source_run_id, private_pem, started, fresh_source_commit=fresh_source_commit,
        include_contest_layout=enrollment_open)
    candidates = {race_id: (card, proof) for race_id, (card, proof) in cards.items()
                  if (card['line_status'] in _LINE_STATUSES and race_id not in store.index['originals']
                      and forecast_slot(day, race_id) not in retained_slots)}
    cases = []
    contest_work = []
    if candidates:
        reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
        venues = VenueStore.load()
        config = SimulationConfig()
        for race_id, (card, proof) in sorted(candidates.items(), key=lambda item: item[1][0]['official_cutoff_at']):
            cutoff = clock(card['official_cutoff_at'])
            input_at = _utc(now())
            if not started <= input_at <= cutoff - T15 - READBACK_RESERVE:
                continue
            enroll = (enrollment_open and card['line_status'] == 'CONTESTED' and bool(card.get('contest_layout'))
                      and len(contest_work) < contest_study.MAX_TRIAL_PAIRS_PER_RUN)
            trial_inputs = {} if enroll else None
            try:
                case = _forecast_case(race_id, card, proof, reader, venues, config, input_at,
                                      source_run_id, cohort='prospective', contest_inputs=trial_inputs)
            except (ArithmeticError, KeyError, OSError, TypeError, ValueError):
                continue
            if input_at <= _utc(now()) <= cutoff - T15 - READBACK_RESERVE:
                cases.append(case)
                if trial_inputs is not None:
                    contest_work.append((case, card['contest_layout'], trial_inputs))
    if contest_work:
        # Finish the usual controls first, then reserve sealing time for the earliest one.
        seal_deadline = min(clock(case['cutoff_at']) for case in cases) - T15 - READBACK_RESERVE
        for case, layout, trial_inputs in contest_work:
            if _utc(now()) + CONTEST_COMPUTE_RESERVE > seal_deadline:
                break
            try:
                contender = contest_study.run_bounded_contest(
                    dict(trial_inputs['race_inputs'], line_hypotheses=contest_study.contest_hypotheses(layout)),
                    trial_inputs['history'], case['forecast']['seed'])
                if _utc(now()) <= seal_deadline:
                    _attach_contest(case, contender, prospective_layout=layout)
            except (ArithmeticError, AttributeError, KeyError, OSError, SubprocessError, TypeError, ValueError):
                continue
    report = dict(schema=PREPARED_SCHEMA, scope=PROSPECTIVE_SCOPE, day_jst=day, index_commit=index_commit,
                  source_run_id=source_run_id, model_version=MODEL_VERSION, prepared_races=len(cases),
                  source_cards_verified=len(candidates), source_registry_held=source_registry_held,
                  source_cards_held=source_held + len(cards) - len(candidates),
                  forecast_holds=len(candidates) - len(cases), provider_source_requests=0, target_result_reads=0)
    return report, dict(report, cases=cases)
