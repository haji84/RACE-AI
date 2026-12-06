"""Read-only official scoring of independently authenticated GORICAL P1 originals."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from functools import lru_cache
from itertools import permutations
import re
from statistics import mean

from race_ai import keirin_nationwide_auto_generator as baseline_model
from race_ai.keirin_form_fall_blind_pdca import _tickets
from race_ai.keirin_official_public_source import _winning_orders
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from .error_hypotheses import forecast_groups, summarize_error_hypotheses
from .first_home_evaluation import evaluate_trial, load_observations
from .freeze import (
    _git_pin, _slot, _utc, checked_baseline_early_half_lap_times, checked_baseline_final_lap_times,
    checked_baseline_half_lap_times, codec, validate_shadow_cipher,
)
from .official import T15, _admitted_result_at, _half_lap_report, _match_half_lap_times, official_history_record
from .origin import checked_row
from .pace_archive import read_compatible_future_registration
from .pace_trial import checked_pace_trial
from .pairing import ARMS
from .replay import _scores, _summarize, race_metrics


SCHEMA = 'GORICAL_OFFICIAL_SHADOW_SCORE_V1'
SCOPE = 'INDEPENDENT_PRE_CUTOFF_ORIGINALS_WITH_AUTHENTICATED_OFFICIAL_RESULTS'
_TICKET_COUNTS = (1, 4)
_OFFICIAL_ARMS = {'A': baseline_model.MODEL_A, 'B': baseline_model.MODEL_B}
_MATCHED_ARMS = frozenset(ARMS)


class OfficialResultClockPending(ValueError):
    """The pinned index contains a result revision too recent for a closed review."""


def _now():
    return datetime.now(timezone.utc)


def _verified_payload(row, raw, proof, day, private_pem):
    row = checked_row(row)
    claimed = {key: value for key, value in proof.items() if key != 'evidence_sha256'}
    if (proof['schema'] != 'GORICAL_PRE_CUTOFF_ORIGIN_V1'
            or digest(claimed) != proof['evidence_sha256']
            or any(proof[key] != value for key, value in row.items())
            or not re.fullmatch(r'[1-9][0-9]{0,16}', proof['run_id'])):
        raise ValueError('GORICAL_SETTLEMENT_ORIGIN_BINDING')
    _git_pin(proof['archive_revision'])
    checked = validate_shadow_cipher(raw, private_pem=private_pem,
        expected_cipher_sha256=row['cipher_sha256'], expected_slot=row['slot_sha256'],
        expected_archive_commit=row['archive_commit'], independent_at=proof['latest_server_evidence_at'])
    if (checked['day_jst'] != day or checked['code_commit'] != proof['code_sha']
            or checked['cutoff_at'] != row['cutoff_at']
            or not re.fullmatch(r'gorical-[a-z0-9-]{1,60}', checked['model_version'])):
        raise ValueError('GORICAL_SETTLEMENT_FORECAST_BINDING')
    return row, codec.decrypt_evidence(raw, private_pem)


def _paired_tickets(payload, original, official_result, finish, baseline_lookup):
    """Compare fixed-size ranking lists authenticated for the same official original."""
    if baseline_lookup is None:
        return None, {}, {'official_comparator_reader_unavailable': 1}
    if (official_result.get('pre_cutoff_authenticated') is not True
            or official_result.get('source_available_at_verified') is not True):
        return None, {}, {'official_comparator_origin_held': 1}
    try:
        saved = baseline_lookup(original)
        baseline, snapshot = saved['baseline'], saved['snapshot']
        cutoff = clock(payload['cutoff_at'])
        prediction_sha = checked_sha(baseline['prediction_sha256'])
        origin_sha = checked_sha(official_result['source_attestation_sha256'])
        origin_at = clock(official_result['source_verified_at'])
        field = {row['car'] for row in snapshot['riders']}
        if (saved['day_jst'] != payload['day_jst']
                or not saved['race_id'] == baseline['race_id'] == snapshot['race_id'] == payload['race_id']
                or not clock(baseline['published_cutoff_at']) == clock(snapshot['published_cutoff_at']) == cutoff
                or saved['baseline_cipher_sha256'] != original['baseline_cipher_sha256']
                or baseline['schema'] != baseline_model.PREDICTION
                or baseline['source_facts_sha256'] != baseline_model.digest(snapshot)
                or prediction_sha != baseline_model.digest(
                    {key: value for key, value in baseline.items() if key != 'prediction_sha256'})
                or len(field) != len(snapshot['riders']) or field != set(finish)):
            return None, {}, {'official_comparator_source_mismatch': 1}
        if not (clock(snapshot['as_of']) == clock(baseline['source_as_of'])
                <= clock(baseline['generated_at']) <= clock(saved['baseline_sealed_at'])
                <= origin_at <= cutoff - T15 and origin_at <= clock(payload['input_at'])):
            return None, {}, {'official_comparator_timing_held': 1}
    except (KeyError, OSError, TypeError, ValueError):
        return None, {}, {'official_comparator_archive_or_admission_held': 1}

    forecast = payload['forecast']['trifecta']
    if set(forecast) != {'-'.join(map(str, order)) for order in permutations(field, 3)}:
        return None, {}, {'gorical_comparator_forecast_field_mismatch': 1}
    ranked = sorted(forecast, key=lambda ticket: (-forecast[ticket], ticket))
    winner = '-'.join(map(str, finish[:3]))
    pairs, holds = {}, {}
    for arm, model in _OFFICIAL_ARMS.items():
        try:
            if baseline[arm]['model'] != model:
                raise ValueError('GORICAL_UNRECOGNIZED_OFFICIAL_COMPARATOR_MODEL')
            official = _tickets(baseline[arm], field)
        except (KeyError, TypeError, ValueError):
            holds[f'{arm}_official_ranked_tickets_held'] = 1
            continue
        official = ['-'.join(map(str, ticket)) for ticket in official]
        for count in _TICKET_COUNTS:
            if min(len(ranked), len(official)) < count:
                holds[f'{arm}_top{count}_insufficient_ranked_tickets'] = 1
                continue
            pairs[arm, f'top{count}'] = int(winner in ranked[:count]), int(winner in official[:count])
    proof = digest(dict(original=original['evidence_sha256'], baseline=prediction_sha, server_origin=origin_sha))
    return proof, pairs, holds


def _matched_scores(payload, official_result, finish, gorical_scores):
    comparison = payload.get('matched_inputs')
    if comparison is None:
        return {}, None
    proof = comparison['information']
    if (proof['official_origin_sha256'] != official_result.get('source_attestation_sha256')
            or official_result.get('pre_cutoff_authenticated') is not True
            or official_result.get('source_available_at_verified') is not True
            or {str(car) for car in finish} != set(payload['forecast']['marginals'])):
        return {}, 'official_input_proof_mismatch'
    try:
        if clock(official_result['source_verified_at']) > clock(proof['input_at']):
            return {}, 'official_input_proof_mismatch'
    except (KeyError, TypeError, ValueError):
        return {}, 'official_input_proof_mismatch'
    paired = {}
    for arm, model in comparison['models'].items():
        key = (arm, model['model_id'], model['model_sha256'], model['model_file_sha256'])
        paired[key] = {
            'trifecta': (gorical_scores['trifecta'], race_metrics(model['trifecta'], finish[:3])),
            'exacta': (gorical_scores['exacta'], race_metrics(model['exacta'], finish[:2], top_k=2)),
        }
    return paired, None


def _matched_summary(paired):
    groups = []
    for (version, arm, model_id, model_sha, model_file_sha), markets in sorted(paired.items()):
        scores = {}
        for market, pairs in markets.items():
            gorical, existing = map(_summarize, zip(*pairs, strict=True))
            scores[market] = dict(gorical=gorical, existing=existing,
                gorical_minus_existing_log_loss=gorical['log_loss'] - existing['log_loss'])
        groups.append(dict(gorical_model_version=version, arm=arm, model_id=model_id, model_sha256=model_sha,
                           model_file_sha256=model_file_sha, paired_races=scores['trifecta']['gorical']['races'],
                           information_clock_shared=True, previous_results_replayed_for_existing=arm in ('dt_r1', 'gorione'),
                           scores=scores))
    return groups


def _official_finish(payload, lookup, at, *, keep_nonnormal=False):
    race_id = payload['race_id']
    try:
        original, result, revisions = lookup(race_id)
        indexed = list(map(checked_sha, revisions))
    except (OSError, TypeError, ValueError, KeyError):
        return 'official_result_archive_or_admission_held', [], None, None
    if (not original or original.get('race_id') != race_id
            or digest(original) != payload['source_record_sha256']):
        return 'official_original_mismatch', indexed, None, None
    if callable(result):
        try:
            result = result()
        except (OSError, TypeError, ValueError, KeyError):
            return 'official_result_archive_or_admission_held', indexed, None, None
    if result is None:
        return 'official_result_unavailable', indexed, None, None
    try:
        revision = checked_sha(result['result_revision_evidence_sha256'])
        checked_sha(result['result_source_sha256'])
        if not indexed or indexed[-1] != revision or len(set(indexed)) != len(indexed):
            return 'official_revision_mismatch', indexed, None, None
        if (result['race_id'] != race_id or result['day'] != payload['day_jst']
                or result['source_original_evidence_sha256'] != original['evidence_sha256']
                or clock(result['cutoff_at']) != clock(payload['cutoff_at'])):
            return 'official_original_mismatch', indexed, None, None
        truth = official_history_record(result, at.isoformat())
    except (KeyError, TypeError, ValueError):
        return 'official_result_archive_or_admission_held', indexed, None, None
    if truth is None:
        return 'normal_official_result_unavailable', indexed, revision, (
            (None, result, original) if keep_nonnormal else None)
    return 'scored', indexed, revision, (truth, result, original)


def _exceptional_podium_score(forecast, result, at):
    """Use a unique top three from the verified FINAL_NORMAL/NONE SP projection."""
    try:
        if _admitted_result_at(result, at.isoformat()) is None:
            return None
        cars = {rider['car'] for rider in result['riders']}
        rows = result['result_rows']
        marginals = forecast['marginals']
        if (len(cars) != len(result['riders']) or len(rows) != len(cars)
                or {row['car'] for row in rows} != cars or type(marginals) is not dict
                or set(marginals) != set(map(str, cars))):
            return None
        groups = defaultdict(list)
        for row in rows:
            status, rank = row['status'], row['rank']
            if status == 'DISQUALIFIED' and rank is None:
                continue
            if status != 'FINISHED' or type(rank) is not int or not 1 <= rank <= len(cars):
                return None
            groups[rank].append(row['car'])
        # The official SP parser has already checked these same rank groups
        # against the source's winning combinations.
        winners = _winning_orders(groups)
        if winners is None or len(winners) != 1:
            return None
        trifecta = forecast['trifecta']
        if (type(trifecta) is not dict
                or set(trifecta) != {'-'.join(order) for order in permutations(map(str, cars), 3)}):
            return None
        return race_metrics(trifecta, next(iter(winners)))
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return None


def _bound_timing_result(payload, result, truth, at, timing_lookup):
    if timing_lookup is None:
        return None, 'official_timing_reader_held'
    _, _, revision, admitted = _official_finish(payload, timing_lookup, at)
    if admitted is None:
        return None, 'official_timing_result_held'
    timed_truth, timed, _ = admitted
    if (revision != result['result_revision_evidence_sha256'] or timed_truth != truth
            or timed['result_source_sha256'] != result['result_source_sha256']):
        return None, 'official_timing_binding_held'
    return timed, None


def _baseline_timing_score(predicted, result, timed_result):
    timed, hold = timed_result()
    if hold:
        return None, hold
    try:
        pairs = _match_half_lap_times(predicted, result, timed)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        pairs = None
    return pairs, 'official_timing_measurements_held' if pairs is None else None


def _forecast_lap_readbacks(payload, proof):
    if proof.get('baseline_final_lap_verified') is not True:
        return False, False
    try:
        final_lap = checked_baseline_final_lap_times(payload)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return False, False
    if final_lap is None:
        return False, False
    if proof.get('baseline_early_half_lap_verified') is not True:
        return True, False
    try:
        return True, checked_baseline_early_half_lap_times(payload) is not None
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return True, False


def _official_pace_sample(payload, truth, independent_trial_sha, registration_lookup, timed_result):
    from .pace_prospective import score_pace_trial

    if independent_trial_sha is None:
        return None, None, 'pace_independent_readback_held'
    try:
        registration = registration_lookup(payload['archive_commit'], payload['day_jst'], payload['code_commit'])
        if registration is None:
            return None, None, 'pace_registration_held'
        trial = checked_pace_trial(payload, registration)
    except (KeyError, OSError, TypeError, ValueError):
        return None, None, 'pace_registration_held'
    if trial['trial_sha256'] != independent_trial_sha:
        return None, None, 'pace_independent_readback_held'
    timed, hold = timed_result()
    if hold:
        return registration, None, hold
    try:
        return registration, score_pace_trial(payload['forecast'], trial, timed, truth), None
    except (KeyError, TypeError, ValueError):
        return registration, None, 'official_timing_measurements_held'


def _ordered_trial_inputs(payload, proof, at):
    from .evolution import checked_ordered_mc_calibration_trial

    try:
        trial = checked_ordered_mc_calibration_trial(payload)
        if trial is None:
            return None, 'ordered_mc_trial_held'
        trial_sha, score_inputs = trial
        if (checked_sha(trial_sha) != proof.get('ordered_mc_calibration_sha256')
                or clock(proof['latest_server_evidence_at']) > at):
            return None, 'ordered_mc_independent_readback_held'
    except (KeyError, TypeError, ValueError):
        return None, 'ordered_mc_trial_held'
    return score_inputs, None


def _ordered_trial_score(payload, trial, truth, baseline_scores):
    try:
        scores = _scores(trial, truth['finish'], truth['back_leader'])
        if set(scores) != set(baseline_scores) or scores.get('back_leader') != baseline_scores.get('back_leader'):
            return None
        ticket = '-'.join(map(str, truth['finish'][:3]))
        return scores, (payload['forecast']['trifecta'][ticket] == 0, trial['trifecta'][ticket] == 0)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None


def _official_score(payload, finish, at, baseline_lookup, independent_trial_sha, pace_registration_lookup,
                    timing_lookup, baseline_times, ordered_trial, *, ordered_mc_only=False):
    reason, indexed, revision, admitted = finish
    if reason != 'scored':
        return reason, indexed, revision, None
    truth, result, original = admitted
    try:
        scores = _scores(payload['forecast'], truth['finish'], truth['back_leader'])
    except (KeyError, TypeError, ValueError):
        return 'forecast_distribution_held', indexed, revision, None
    tickets, matched = (None, {}, {}), ({}, None)
    if not ordered_mc_only:
        tickets = _paired_tickets(payload, original, result, truth['finish'], baseline_lookup)
        matched = _matched_scores(payload, result, truth['finish'], scores)
    @lru_cache(maxsize=1)
    def timed_result():
        return _bound_timing_result(payload, result, truth, at, timing_lookup)

    pace = (_official_pace_sample(payload, truth, independent_trial_sha, pace_registration_lookup, timed_result)
            if 'pace_trial' in payload and pace_registration_lookup is not None else None)
    half_lap = _baseline_timing_score(baseline_times, result, timed_result) if baseline_times else None
    ordered = _ordered_trial_score(payload, ordered_trial, truth, scores) if ordered_trial is not None else None
    if ordered_mc_only and ordered is None:
        return 'ordered_mc_candidate_scoring_held', indexed, revision, None
    return 'scored', indexed, revision, (scores, tickets, matched, pace, half_lap, ordered)


def score_verified(day, verified_records, official_lookup, *, private_pem, at, official_baseline_lookup=None,
                   matched_days=None, common_matched_days=None, pace_registration_lookup=None,
                   official_timing_lookup=None, official_paired_lookup=None, pace_only=False, ordered_mc_only=False,
                   error_hypotheses=None, preservation_evidence=None, publication_binding=None,
                   trajectory_coverage=None, exceptional_pending=(), first_home_observations=None):
    """Return reproducible aggregate evidence, never private rows or predictions.

    The iterator must come from the durable archive's platform-origin verifier.
    The official lookup supplies the original metadata, a result row or its
    read-only loader, and eligible revisions in chronological order.
    Period evaluation supplies matched_days to retain verified pairs in memory
    and skip result lookups for originals without a paired forecast.
    The optional common_matched_days sink keeps only races with all comparator arms.
    An optional daily error_hypotheses output binds separate diagnostics to
    the normal score digest. Exceptional podium diagnostics withhold cases
    whose pinned official index already contains a revision at or after at.
    The daily trajectory output counts pre-cutoff clock readbacks and scored
    official timing observations using the same admitted slots.
    An optional empty publication_binding['v2_settlement_proofs'] collects
    private official revision to proof digest bindings after conflict removal.
    An owner display may also request proof for one named official revision,
    including a verified legacy original or an authenticated result held by
    the normal-finish scoring rules.
    The optional first-home input contains the pinned observation packet SHA
    and reviewed rows. A held packet is represented by a missing row sequence.
    """
    day = checked_day(day).isoformat()
    at = _utc(at)
    if not private_pem:
        raise ValueError('GORICAL_SETTLEMENT_EXISTING_OWNER_KEY_REQUIRED')
    if ordered_mc_only and (pace_only or matched_days is not None):
        raise ValueError('GORICAL_SETTLEMENT_MODES_EXCLUSIVE')
    if common_matched_days is not None:
        if matched_days is None or common_matched_days is matched_days or pace_only:
            raise ValueError('GORICAL_SETTLEMENT_COMMON_COHORT_REQUIRES_PERIOD')
        if day in common_matched_days:
            raise ValueError('GORICAL_SETTLEMENT_DUPLICATE_PERIOD_DAY')
    if matched_days is not None and day in matched_days:
        raise ValueError('GORICAL_SETTLEMENT_DUPLICATE_PERIOD_DAY')
    if not ordered_mc_only and pace_registration_lookup is not None and official_timing_lookup is None:
        raise ValueError('GORICAL_SETTLEMENT_INCOMPLETE_PACE_READERS')
    if matched_days is not None or ordered_mc_only:
        pace_registration_lookup = None
    counts = Counter(dict(records_read=0, verified_originals=0, scored=0,
                          result_revisions_in_index=0, revised_result_slots=0,
                          duplicate_records_ignored=0))
    coverage = Counter()
    seen, decisions, conflicts = {}, {}, set()
    ordinary_daily = matched_days is None and not pace_only
    if not ordinary_daily or ordered_mc_only:
        if error_hypotheses is not None:
            raise ValueError('GORICAL_ERROR_HYPOTHESES_REQUIRE_DAILY_SCORE')
        if preservation_evidence is not None:
            raise ValueError('GORICAL_PRESERVATION_REQUIRES_DAILY_SCORE')
        if publication_binding is not None:
            raise ValueError('GORICAL_PUBLICATION_BINDING_REQUIRES_DAILY_SCORE')
        if trajectory_coverage is not None:
            raise ValueError('GORICAL_TRAJECTORY_COVERAGE_REQUIRES_DAILY_SCORE')
        if first_home_observations is not None:
            raise ValueError('GORICAL_FIRST_HOME_REQUIRES_DAILY_SCORE')
    diagnostic_groups = {} if error_hypotheses is not None else None
    exceptional_scores = {}
    selection_outcomes = {}
    selection_proofs, owner_result_revision = None, None
    owner_result_matches = []
    owner_held_slots = set()
    if publication_binding is not None:
        selection_proofs = publication_binding.get('v2_settlement_proofs')
        if 'owner_display_result_revision' in publication_binding:
            owner_result_revision = checked_sha(publication_binding['owner_display_result_revision'])
            publication_binding.pop('owner_display_result_proof_sha256', None)
            publication_binding.pop('owner_display_held_result_proof_sha256', None)
    lap_readbacks = {} if trajectory_coverage is not None else None
    first_home_trials = {}
    if first_home_observations is not None:
        packet_sha, reviewed_rows = first_home_observations
        first_home_by_race = {row['race_id']: row for row in (reviewed_rows or ())}
    for item in verified_records:
        counts['records_read'] += 1
        try:
            expected, raw, proof = item
            row, payload = _verified_payload(expected, raw, proof, day, private_pem)
            if matched_days is not None and clock(proof['latest_server_evidence_at']) > at:
                coverage['origin_after_comparison_clock'] += 1
                continue
        except (KeyError, TypeError, ValueError, OSError):
            coverage['origin_or_cipher_held'] += 1
            continue
        slot = row['slot_sha256']
        identity = (row['cipher_sha256'], proof['evidence_sha256'])
        if slot in seen:
            if seen[slot] == identity:
                counts['duplicate_records_ignored'] += 1
            else:
                conflicts.add(slot)
            continue
        seen[slot] = identity
        if preservation_evidence is not None:
            preservation_evidence[slot] = (payload['race_id'], row['cutoff_at'], payload['source_record_sha256'],
                                           proof['latest_server_evidence_at'])
        prepared = () if ordered_mc_only else tuple(payload.get('matched_inputs', {}).get('models', ()))
        if matched_days is not None and not prepared:
            continue
        if pace_only and 'pace_trial' not in payload:
            continue
        baseline_times, baseline_hold = None, False
        if ordinary_daily and not ordered_mc_only and 'baseline_half_lap_times' in payload:
            try:
                baseline_times = checked_baseline_half_lap_times(payload)
            except ValueError:
                baseline_hold = True
        if lap_readbacks is not None and baseline_times and clock(proof['latest_server_evidence_at']) <= at:
            lap_readbacks[slot] = _forecast_lap_readbacks(payload, proof)
        trial, trial_sha = payload.get('pace_trial'), proof.get('pace_trial_sha256')
        timed_trial = (pace_registration_lookup is not None and trial_sha is not None
                       and isinstance(trial, dict) and trial.get('trial_sha256') == trial_sha)
        use_paired = official_paired_lookup is not None and (baseline_times or timed_trial)
        primary_lookup = official_paired_lookup if use_paired else official_lookup
        ordered_trial, ordered_hold = None, None
        has_ordered_trial = 'ordered_mc_calibration_trial' in payload
        has_ordered_proof = 'ordered_mc_calibration_sha256' in proof
        if ordered_mc_only and not (has_ordered_trial or has_ordered_proof):
            continue
        if ordinary_daily and (has_ordered_trial or has_ordered_proof):
            if ordered_mc_only and not has_ordered_proof:
                ordered_hold = 'ordered_mc_independent_readback_held'
            else:
                ordered_trial, ordered_hold = _ordered_trial_inputs(payload, proof, at)
        if ordered_mc_only and ordered_hold:
            reason, revisions, selected, metrics = ordered_hold, [], None, None
        else:
            result_clock_clear = payload['race_id'] not in exceptional_pending
            diagnose_exception = diagnostic_groups is not None and result_clock_clear
            check_owner_hold = owner_result_revision is not None and result_clock_clear
            finish = _official_finish(payload, primary_lookup, at,
                                      keep_nonnormal=diagnose_exception or check_owner_hold)
            outcome, _, result_revision, admitted = finish
            if outcome == 'normal_official_result_unavailable' and admitted is not None:
                _, result, _ = admitted
                if diagnose_exception:
                    exceptional = _exceptional_podium_score(payload['forecast'], result, at)
                    if exceptional is not None:
                        exceptional_scores[slot] = exceptional
                if check_owner_hold and result_revision == owner_result_revision and _admitted_result_at(result, at.isoformat()):
                    owner_held_slots.add(slot)
            reason, revisions, selected, metrics = _official_score(
                payload, finish, at, official_baseline_lookup, trial_sha,
                pace_registration_lookup, official_timing_lookup, baseline_times, ordered_trial,
                ordered_mc_only=ordered_mc_only)
            selection = payload.get('ticket_selection')
            if ordinary_daily and not ordered_mc_only and reason == 'scored' and selection is not None:
                winner = '-'.join(map(str, admitted[0]['finish'][:3]))
                picks, confidence = selection['tickets'], selection['confidence']
                selection_outcomes[slot] = (selection['policy'], dict(
                    main_hit=int(winner == picks[0]), selected_hit=int(winner in picks),
                    top4_hit=metrics[0]['trifecta']['hit4'], ticket_count=len(picks),
                    main_probability=confidence['main_probability'],
                    selected_probability=confidence['selected_probability'],
                ))
            if first_home_observations is not None and (
                    'first_home_trial' in payload or 'first_home_trial_sha256' in proof):
                first_home_trials[slot] = evaluate_trial(
                    payload, proof, admitted if reason == 'scored' else None,
                    first_home_by_race.get(payload['race_id']), at=at,
                )
        baseline_starts = len(baseline_times) if baseline_times is not None else 0
        decisions[slot] = (reason, revisions, selected, payload['forecast']['model_version'], metrics, prepared,
                           baseline_starts, baseline_hold, ordered_trial is not None, ordered_hold)
        if diagnostic_groups is not None and metrics is not None:
            diagnostic_groups[slot] = forecast_groups(payload['forecast'])
    for slot in conflicts:
        decisions.pop(slot, None)
        exceptional_scores.pop(slot, None)
        if preservation_evidence is not None:
            preservation_evidence[slot] = None
    if conflicts:
        coverage['conflicting_verified_slot'] = len(conflicts)
    all_scores = defaultdict(list)
    model_scores = defaultdict(lambda: defaultdict(list))
    selection_scores = defaultdict(lambda: defaultdict(list))
    ticket_pairs = defaultdict(lambda: defaultdict(Counter))
    ticket_holds = Counter()
    ticket_matched_races = 0
    matched_laws = defaultdict(lambda: defaultdict(list))
    matched_holds, prepared_arms = Counter(), Counter()
    pace_trials, pace_holds = {}, Counter()
    timing_coverage, time_pairs = Counter(), []
    ordered_coverage = Counter(dict(encountered=0, admitted=0, pending=0, held=0, scored=0))
    ordered_holds = Counter()
    ordered_arms = {arm: defaultdict(list) for arm in ('current', 'candidate')}
    ordered_zeros = dict(current=0, candidate=0)
    matched_races = prepared_races = common_prepared_races = 0
    common_pairs = []
    fingerprint = []
    diagnostic_rows = []
    for slot, decision in sorted(decisions.items()):
        (reason, revisions, selected, version, metrics, prepared,
         baseline_starts, baseline_hold, ordered_admitted, ordered_hold) = decision
        if ordered_hold or ordered_admitted:
            ordered_coverage['encountered'] += 1
        if ordered_hold:
            ordered_coverage['held'] += 1
            ordered_holds[ordered_hold] += 1
        if ordered_admitted:
            ordered_coverage['admitted'] += 1
            if metrics is None:
                if reason == 'official_result_unavailable':
                    ordered_coverage['pending'] += 1
                else:
                    ordered_coverage['held'] += 1
                    ordered_holds[reason] += 1
        if baseline_hold:
            timing_coverage['baseline_timing_evidence_held'] += 1
        if baseline_starts:
            timing_coverage.update(predicted_races=1, predicted_rider_starts=baseline_starts)
            if metrics is None:
                timing_coverage['forecast_distribution_held' if reason == 'forecast_distribution_held'
                                else 'official_result_unavailable'] += 1
        counts['verified_originals'] += 1
        counts['result_revisions_in_index'] += len(revisions)
        counts['revised_result_slots'] += len(revisions) > 1
        fingerprint.append([slot, *seen[slot], reason, revisions, selected])
        prepared_races += bool(prepared)
        prepared_arms.update(prepared)
        common_prepared = common_matched_days is not None and set(prepared) == _MATCHED_ARMS
        common_prepared_races += common_prepared
        record_v2 = slot in selection_outcomes and selection_proofs is not None
        record_owner_result = metrics is not None and owner_result_revision is not None and selected == owner_result_revision
        record_owner_hold = slot in owner_held_slots
        if record_v2 or record_owner_result or record_owner_hold:
            result_binding = dict(slot_sha256=slot, origin_evidence_sha256=seen[slot][1],
                                  official_result_revision_sha256=selected)
            if record_owner_hold:
                owner_result_matches.append(('owner_display_held_result_proof_sha256',
                                             digest(dict(result_binding, result_status='HELD'))))
            else:
                result_proof = digest(result_binding)
                if record_v2:
                    selection_proofs[selected] = None if selected in selection_proofs else result_proof
                if record_owner_result:
                    owner_result_matches.append(('owner_display_result_proof_sha256', result_proof))
        if metrics is None:
            coverage[reason] += 1
            if prepared:
                matched_holds[reason] += 1
            continue
        counts['scored'] += 1
        if slot in selection_outcomes:
            policy, outcome = selection_outcomes[slot]
            selection_scores[policy][version].append(outcome)
        scores, (comparator_proof, paired, holds), (matched, matched_hold), pace, half_lap, ordered = metrics
        if diagnostic_groups is not None:
            timing_diagnosis = (None, 'baseline_timing_evidence_held') if baseline_hold else half_lap
            diagnostic_rows.append((diagnostic_groups[slot], scores, timing_diagnosis))
        if ordered_admitted:
            if ordered is None:
                ordered_coverage['held'] += 1
                ordered_holds['ordered_mc_candidate_scoring_held'] += 1
            else:
                candidate_scores, zeros = ordered
                ordered_coverage['scored'] += 1
                for arm, metrics_by_market, zero in zip(ordered_arms, (scores, candidate_scores), zeros, strict=True):
                    ordered_zeros[arm] += zero
                    for market, score in metrics_by_market.items():
                        ordered_arms[arm][market].append(score)
        if half_lap is not None:
            pairs, hold = half_lap
            if hold:
                timing_coverage[hold] += 1
            else:
                timing_coverage['matched_races'] += bool(pairs)
                timing_coverage['missing_official_rider_times'] += baseline_starts - len(pairs)
                time_pairs.extend(pairs)
        if pace is not None:
            registration, sample, hold = pace
            if hold:
                pace_holds[hold] += 1
            if registration is not None:
                _, samples = pace_trials.setdefault(registration['evidence_sha256'], (registration, []))
                samples.append(sample)
        fingerprint[-1].append(comparator_proof)
        ticket_holds.update(holds)
        ticket_matched_races += bool(paired)
        for (arm, label), (gorical, official) in paired.items():
            tally = ticket_pairs[arm][label]
            tally.update(dict(paired_races=1, gorical_hits=gorical, official_hits=official,
                              gorical_only=int(gorical > official), official_only=int(official > gorical)))
        for outcome, score in scores.items():
            all_scores[outcome].append(score)
            model_scores[version][outcome].append(score)
        matched_races += bool(matched)
        if common_prepared and {key[0] for key in matched} == _MATCHED_ARMS:
            common_pairs.append((version, matched))
        if matched_hold:
            matched_holds[matched_hold] += 1
        for key, pairs in matched.items():
            for market, values in pairs.items():
                matched_laws[(version, *key)][market].append(values)
    counts['back_leader_scored'] = len(all_scores.get('back_leader', ()))
    counts['held_verified_originals'] = counts['verified_originals'] - counts['scored']
    if matched_days is not None:
        counts['verified_unmatched_skipped'] = len(seen) - len(conflicts) - len(decisions)
        matched_days[day] = matched_laws
    if common_matched_days is not None:
        common_matched_days[day] = dict(prepared_races=common_prepared_races, pairs=common_pairs)
    comparison = dict(
        eligible_matches=0, status='HELD_MATCHED_INPUT_AND_CUTOFF_ORIGINALS_REQUIRED',
        required_proof='INDEPENDENT_ORIGINALS_AT_THE_SAME_INFORMATION_CLOCK_AND_INPUT_COHORT',
    )
    if prepared_races:
        status = ('MATCHED_PROSPECTIVE_MODELS_SCORED' if matched_races else
                  'HELD_OFFICIAL_RESULTS_FOR_MATCHED_ORIGINALS')
        if not matched_races and matched_holds['official_input_proof_mismatch']:
            status = 'HELD_MATCHED_OFFICIAL_INPUT_VERIFICATION'
        comparison.update(eligible_matches=matched_races, status=status,
            prepared_races=prepared_races, prepared_by_arm=dict(prepared_arms),
            coverage=dict(matched_holds), model_comparisons=_matched_summary(matched_laws))
    report = dict(
        schema=SCHEMA, scope=SCOPE, day_jst=day, counts=dict(counts), coverage=dict(coverage),
        scores={outcome: _summarize(rows) for outcome, rows in all_scores.items()},
        scores_by_model={version: {outcome: _summarize(rows) for outcome, rows in metrics.items()}
                         for version, metrics in model_scores.items()},
        comparison=comparison,
        paired_official_ab_tickets=dict(
            scope='SHARED_AUTHENTICATED_OFFICIAL_ORIGINAL_AND_DEADLINE',
            same_information_clock_verified=False, minimum_margin_minutes=15,
            candidate_counts=list(_TICKET_COUNTS), matched_races=ticket_matched_races,
            coverage=dict(ticket_holds),
            metrics={arm: {label: dict(tally) for label, tally in labels.items()}
                     for arm, labels in ticket_pairs.items()},
        ),
    )
    if timing_coverage:
        report['official_half_lap_verification'] = _half_lap_report(timing_coverage, time_pairs)
    if selection_scores:
        report['pre_cutoff_ticket_selection'] = {
            policy: {
                version: dict(
                    races=len(rows), hit1=sum(row['main_hit'] for row in rows),
                    hit_selected=sum(row['selected_hit'] for row in rows),
                    hit4_reference=sum(row['top4_hit'] for row in rows),
                    mean_tickets=mean(row['ticket_count'] for row in rows),
                    minimum_tickets=min(row['ticket_count'] for row in rows),
                    maximum_tickets=max(row['ticket_count'] for row in rows),
                    brier_main=mean((row['main_probability'] - row['main_hit']) ** 2 for row in rows),
                    brier_selected=mean((row['selected_probability'] - row['selected_hit']) ** 2 for row in rows),
                ) for version, rows in versions.items()
            } for policy, versions in selection_scores.items()
        }
    accepted_trials = [first_home_trials[slot] for slot in sorted(decisions.keys() & first_home_trials.keys())]
    if accepted_trials:
        states = Counter(state for state, _ in accepted_trials)
        pairs = [pair for _, pair in accepted_trials if pair is not None]
        scores = None
        if pairs:
            model, uniform = zip(*pairs, strict=True)
            scores = dict(model=_summarize(model), uniform=_summarize(uniform))
        report['first_home_crossing'] = dict(
            coverage=dict(states, trial_records=len(accepted_trials)),
            observation_packet_sha256=packet_sha, observation_packet_held=reviewed_rows is None, scores=scores,
        )
    if pace_trials or pace_holds:
        from .pace_prospective import summarize_pace_day

        cohorts = []
        for _, (registration, samples) in sorted(pace_trials.items()):
            try:
                cohorts.append(summarize_pace_day(registration, day, samples))
            except (KeyError, OverflowError, TypeError, ValueError):
                pace_holds['pace_day_aggregation_held'] += 1
        report['pace_prospective'] = dict(holds=dict(pace_holds), cohorts=cohorts)
    if ordered_coverage['encountered']:
        from .evolution import ordered_mc_calibration_study
        from .pace_calibration import _outcome_totals

        report['ordered_mc_calibration_prospective'] = dict(
            study=ordered_mc_calibration_study(), coverage=dict(ordered_coverage), holds=dict(ordered_holds),
            true_trifecta_zero_counts_before_scoring_floor=ordered_zeros,
            outcome_totals={arm: {market: _outcome_totals(rows) for market, rows in outcomes.items()}
                            for arm, outcomes in ordered_arms.items()},
        )
    if publication_binding is not None:
        # Only the verified slot/cipher/origin and official revision decision.
        # The optional comparator proof and score arithmetic are private.
        publication_binding['input_binding_sha256'] = digest(dict(
            day_jst=day, verified_inputs=[entry[:6] for entry in fingerprint]))
        if len(owner_result_matches) == 1:
            field, proof = owner_result_matches[0]
            publication_binding[field] = proof
    if trajectory_coverage is not None:
        accepted_readbacks = [lap_readbacks[slot] for slot in decisions.keys() & lap_readbacks.keys()]
        trajectory_coverage.update(
            verified_originals=counts['verified_originals'],
            late_half_lap_forecast_races=len(accepted_readbacks),
            independent_final_lap_forecast_races=sum(final for final, _ in accepted_readbacks),
            independent_early_half_lap_forecast_races=sum(early for _, early in accepted_readbacks),
            official_late_half_lap_scored_races=timing_coverage['matched_races'],
            official_late_half_lap_scored_rider_starts=len(time_pairs),
        )
    evidence_sha = digest(dict(report=report, verified_record_bindings=fingerprint))
    if error_hypotheses is not None:
        error_hypotheses.update(summarize_error_hypotheses(
            day, evidence_sha, counts, coverage, diagnostic_rows, timing_coverage=timing_coverage,
            exceptional_podium=_summarize([exceptional_scores[slot] for slot in sorted(exceptional_scores)])
            if exceptional_scores else None))
    return dict(report, evaluation_sha256=evidence_sha, settlement_sha256=evidence_sha)


def _official_lookups(store, private_pem, at, *, prefetch_slots=()):
    from research.chatgpt_dt_r1.official_history import OfficialHistory

    reader = OfficialHistory(store, private_pem, include_back=True)

    def result_revisions(race_id):
        return [item for item in store.index['results'].get(race_id, ()) if clock(item['observed_at']) < at]

    if prefetch_slots:
        priors = [(store, original, result_revisions(race_id))
                  for race_id, original in store.index['originals'].items()
                  if race_id in store.index['results'] and _slot(store.day, race_id) in prefetch_slots]
        reader._prefetch(priors, at)

    def lookup(race_id, *, projection=None):
        original = store.index['originals'].get(race_id)
        if original is None:
            return None, None, []
        eligible = result_revisions(race_id)
        revisions = [item['evidence_sha256'] for item in eligible]
        def verified_result():
            selected_reader = reader if projection is None else paired_readers()[projection]
            return selected_reader._latest(store, original, eligible, at)

        return original, verified_result if eligible else None, revisions

    @lru_cache(maxsize=1)
    def paired_readers():
        # The timing-enabled reader and its ordinary projection authenticate
        # each revision once. Keep slots without eligible timing evidence
        # on the untouched ordinary reader.
        primary = OfficialHistory(store, private_pem, include_back=True)
        return primary, primary.with_half_lap(store)

    def timing_lookup(race_id):
        return lookup(race_id, projection=1)

    def paired_lookup(race_id):
        return lookup(race_id, projection=0)

    return lookup, timing_lookup, paired_lookup


def run_settlement(repo, day, pin, private_pem, verified_records, *, now=_now, matched_days=None,
                   common_matched_days=None, pace_only=False, ordered_mc_only=False, error_hypotheses=None,
                   strict_result_clock=False, preservation_coverage=None, publication_binding=None,
                   trajectory_coverage=None, prefetch_slots=()):
    """Settle against the fixed official index after authenticating result history."""
    from race_ai import keirin_official_nationwide_records as official

    if ordered_mc_only and (pace_only or matched_days is not None):
        raise ValueError('GORICAL_SETTLEMENT_MODES_EXCLUSIVE')
    day = checked_day(day).isoformat()
    at = _utc(now())
    if not private_pem:
        raise ValueError('GORICAL_SETTLEMENT_EXISTING_OWNER_KEY_REQUIRED')
    store = official.RecordStore(repo, day, index_commit=_git_pin(pin), reuse_owner_key=True)
    if store.head != pin:
        raise ValueError('GORICAL_SETTLEMENT_OFFICIAL_INDEX_BINDING')
    if (pace_only or ordered_mc_only or strict_result_clock) and any(
            clock(item['observed_at']) >= at for versions in store.index['results'].values() for item in versions):
        raise OfficialResultClockPending('GORICAL_FUTURE_RESULT_CLOCK_PENDING')
    lookup, timing_lookup, paired_lookup = _official_lookups(store, private_pem, at, prefetch_slots=prefetch_slots)

    # The result reader already replayed the same metadata-bound A/B
    # original and its saved GitHub witnesses. Read only the exact indexed
    # original envelope again to retrieve the authenticated ticket order.
    def baseline_lookup(original):
        return store.read(original, private_pem)

    @lru_cache(maxsize=12)
    def registration_lookup(input_pin, day, code_commit):
        return read_compatible_future_registration(repo, input_pin, day, code_commit)

    first_home_observations = None
    if matched_days is None and not (pace_only or ordered_mc_only):
        try:
            first_home_observations = load_observations(repo, day, as_of=at)
        except (KeyError, OSError, TypeError, ValueError):
            first_home_observations = (None, None)
    pace = dict(pace_registration_lookup=registration_lookup, official_timing_lookup=timing_lookup,
                official_paired_lookup=paired_lookup)
    preservation_evidence = {} if preservation_coverage is not None else None
    exceptional_pending = set()
    if error_hypotheses is not None or 'owner_display_result_revision' in (publication_binding or {}):
        exceptional_pending = {race_id for race_id, versions in store.index['results'].items()
                               if any(clock(item['observed_at']) >= at for item in versions)}
    report = score_verified(day, verified_records, lookup, private_pem=private_pem, at=at,
                          official_baseline_lookup=(baseline_lookup
                              if matched_days is None and not (pace_only or ordered_mc_only) else None),
                          matched_days=matched_days, common_matched_days=common_matched_days,
                          pace_only=pace_only, ordered_mc_only=ordered_mc_only,
                          error_hypotheses=error_hypotheses, preservation_evidence=preservation_evidence,
                          publication_binding=publication_binding, trajectory_coverage=trajectory_coverage,
                          exceptional_pending=exceptional_pending, first_home_observations=first_home_observations,
                          **(pace if matched_days is None and not ordered_mc_only else {}))
    if preservation_coverage is not None:
        from .preservation import summarize_preservation

        preservation_coverage.update(summarize_preservation(store, private_pem, preservation_evidence, at=at,
                                                           evaluation_sha256=report['evaluation_sha256']))
    return report
