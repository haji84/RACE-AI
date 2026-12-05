"""Create and independently inspect owner-encrypted P1 shadow records."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from math import isfinite
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1.policy import checked_day, check_race_day, checked_sha, clock, digest
from scripts.keirin_capture_official_form_history import _private_directory

from .dynamic_trial import DYNAMIC_VERSION
from .evolution import checked_ordered_mc_calibration_trial, make_ordered_mc_calibration_trial
from .first_home_trial import checked_first_home_trial, make_first_home_trial_with_budget, verify_first_home_source
from .matchup_trial import COMMON_OPPONENT_VERSION, MATCHUP_VERSION
from .model import (ACCELERATION_CROSSINGS_VERSION, COMPLETED_ACTIVITY_VERSION, LATE_LINE_FOLLOWING_VERSION,
                    LINE_FOLLOW_VERSION,
                    PROGRAMMED_MOTION_VERSION, RECENT_RACE_LOAD_ABLATION_VERSION,
                    RIDER_PACE_VERSION, START_VERSION, TACTICAL_VERSION, SimulationConfig, _bounded)
from .official import OfficialInputs, T15, _official_programmed_distance, _source_bundle
from .pace_archive import read_future_registration_with_budget
from .pace_trial import (check_early_half_lap_times, check_final_lap_times, check_half_lap_times, checked_pace_trial,
                         make_pace_trial_with_budget)
from .pairing import checked_matched_models, make_matched_inputs
from .profile_home_trial import PROFILE_HOME_VERSION
from .replay import JST, seed_for
from .ticket_selection import make_selection, validate_selection_metadata


LEGACY_SCHEMA = 'GORICAL_P1_SHADOW_V1'
SCHEMA = 'GORICAL_P1_SHADOW_V2'
SHADOW = 'P1_SHADOW_PENDING_INDEPENDENT_PRE_CUTOFF_PROOF'
STAGE = 'P1'
ADAPTIVE_P1_CONFIG = SimulationConfig(max_trials=16_000, tolerance=.01)
_ADAPTIVE_MODEL_SUFFIX = '-adaptive-p1-v1'
_SHA40 = re.compile(r'[0-9a-f]{40}')
_COMPARISON_RESERVE = timedelta(seconds=60)
_AUTOMATIC_COMPARISON_RESERVE = timedelta(minutes=4)
_PACE_TRIAL_RESERVE = timedelta(seconds=75)
_FINAL_LAP_DEADLINE_RESERVE = timedelta(seconds=30)
_FIRST_HOME_DEADLINE_RESERVE = timedelta(seconds=90)


def _need(ok, code):
    if not ok:
        raise ValueError('GORICAL_SHADOW_' + code)


def _utc_now():
    return datetime.now(timezone.utc)


def _utc(value):
    return clock(value.isoformat() if isinstance(value, datetime) else value)


def _git_pin(value):
    _need(type(value) is str and _SHA40.fullmatch(value), 'INVALID_GIT_PIN')
    return value


def _slot(day, race_id):
    checked_day(day)
    _need(type(race_id) is str and re.fullmatch(r'20[0-9]{10}', race_id)
          and race_id[:8] == day.replace('-', ''), 'INVALID_RACE_DAY_IDENTITY')
    return digest(dict(scope='GORICAL', stage=STAGE, day_jst=day, race_id=race_id))


def _timely(at, prior, cutoff, day):
    return prior <= at <= cutoff - T15 and at.astimezone(JST).date() == checked_day(day)


def _safe_report(day):
    return dict(day_jst=day, scope=SHADOW, stage=STAGE, saved_ciphertexts=1,
                independently_admitted_pre_cutoff_originals=0)


def _check_card(card, rows, race_id, day, at, cutoff):
    _need(card['race_id'] == race_id and clock(card['cutoff_at']) == cutoff
          and clock(card['inputs_as_of']) == at, 'SOURCE_CLOCK_OR_IDENTITY')
    check_race_day(day, card['cutoff_at'])
    _need(all(row['race_id'] != race_id and checked_day(row['activity_day']) < checked_day(day)
              and clock(row['available_at']) < at for row in rows), 'NON_PRIOR_HISTORY')


def _check_forecast(forecast, *, race_id, cutoff, at):
    _need(forecast['schema'] == 'RACE_AI_GORICAL_DISTRIBUTION_V1' and forecast['race_id'] == race_id
          and clock(forecast['cutoff_at']) == cutoff and clock(forecast['inputs_as_of']) == at
          and type(forecast['seed']) is int and forecast['seed'] == seed_for(race_id)
          and type(forecast['model_version']) is str and forecast['model_version']
          and type(forecast.get('config')) is dict and bool(forecast['config']), 'FORECAST_IDENTITY')
    _need('form_estimator' not in forecast['config'], 'RESEARCH_FORM_NOT_ADMITTED_FOR_P1')
    _need('line_role_form' not in forecast['config'], 'RESEARCH_LINE_ROLE_NOT_ADMITTED_FOR_P1')
    _need('profile_finish_evidence' not in forecast['config'], 'RESEARCH_PROFILE_FINISH_NOT_ADMITTED_FOR_P1')
    _need('ability_uncertainty_scale' not in forecast['config'], 'RESEARCH_ABILITY_UNCERTAINTY_NOT_ADMITTED_FOR_P1')
    _need('ability_trend' not in forecast['config'], 'RESEARCH_ABILITY_TREND_NOT_ADMITTED_FOR_P1')
    _need('final_pace_scale' not in forecast['config'], 'RESEARCH_PACE_NOT_ADMITTED_FOR_P1')
    _need('programmed_distance' not in forecast['config'] and forecast['model_version'] != PROGRAMMED_MOTION_VERSION,
          'RESEARCH_PROGRAMMED_MOTION_NOT_ADMITTED_FOR_P1')
    _need('rider_final_speed_mps_sha256' not in forecast['config'] and forecast['model_version'] != RIDER_PACE_VERSION,
          'RESEARCH_RIDER_PACE_NOT_ADMITTED_FOR_P1')
    _need('late_line_following_scale' not in forecast['config'] and forecast['model_version'] != LATE_LINE_FOLLOWING_VERSION,
          'RESEARCH_LATE_LINE_FOLLOWING_NOT_ADMITTED_FOR_P1')
    _need('recent_race_load_scale' not in forecast['config']
          and forecast['model_version'] != RECENT_RACE_LOAD_ABLATION_VERSION,
          'RESEARCH_RECENT_RACE_LOAD_NOT_ADMITTED_FOR_P1')
    _need('additional_completed_activity_sha256' not in forecast['config']
          and forecast['model_version'] != COMPLETED_ACTIVITY_VERSION,
          'RESEARCH_COMPLETED_ACTIVITY_NOT_ADMITTED_FOR_P1')
    _need('acceleration_aware_crossings' not in forecast['config']
          and forecast['model_version'] != ACCELERATION_CROSSINGS_VERSION,
          'RESEARCH_ACCELERATION_CROSSINGS_NOT_ADMITTED_FOR_P1')
    _need('reviewed_start_orders_sha256' not in forecast['config'] and forecast['model_version'] != START_VERSION,
          'RESEARCH_REVIEWED_START_NOT_ADMITTED_FOR_P1')
    _need('tactical_review_packet_sha256' not in forecast['config'] and forecast['model_version'] != TACTICAL_VERSION,
          'RESEARCH_TACTICAL_NOT_ADMITTED_FOR_P1')
    _need('profile_home_evidence_sha256' not in forecast['config']
          and forecast['model_version'] != PROFILE_HOME_VERSION, 'RESEARCH_PROFILE_HOME_NOT_ADMITTED_FOR_P1')
    _need('reviewed_line_follow_sha256' not in forecast['config'] and forecast['model_version'] != LINE_FOLLOW_VERSION,
          'RESEARCH_LINE_FOLLOW_NOT_ADMITTED_FOR_P1')
    _need('matchup_evidence_sha256' not in forecast['config']
          and forecast['model_version'] not in (MATCHUP_VERSION, COMMON_OPPONENT_VERSION),
          'RESEARCH_MATCHUP_NOT_ADMITTED_FOR_P1')
    _need('dynamic_review_sha256' not in forecast['config'] and forecast['model_version'] != DYNAMIC_VERSION,
          'RESEARCH_DYNAMIC_NOT_ADMITTED_FOR_P1')
    checked_sha(forecast['input_sha256'])
    checked_sha(forecast['training_sha256'])


def checked_baseline_half_lap_times(payload):
    """Read optional timings from the same ciphertext as the unchanged forecast."""
    if 'baseline_half_lap_times' not in payload:
        return None
    times = payload['baseline_half_lap_times']
    check_half_lap_times(times, payload['forecast']['marginals'].keys())
    return times


def checked_baseline_final_lap_times(payload):
    """Read the optional full lap from the independently frozen forecast ciphertext."""
    if 'baseline_final_lap_times' not in payload:
        return None
    times = payload['baseline_final_lap_times']
    check_final_lap_times(times, checked_baseline_half_lap_times(payload))
    return times


def checked_baseline_early_half_lap_times(payload):
    """Read the optional HOME-to-BACK clock from the frozen forecast ciphertext."""
    if 'baseline_early_half_lap_times' not in payload:
        return None
    times = payload['baseline_early_half_lap_times']
    check_early_half_lap_times(times, payload.get('baseline_final_lap_times'),
                              checked_baseline_half_lap_times(payload))
    return times


def _adaptive_monte_carlo(forecast):
    config = ADAPTIVE_P1_CONFIG
    _need(forecast['config'] == config.forecast_config(), 'ADAPTIVE_MONTE_CARLO_CONFIG')
    simulation = forecast['simulation']
    trials, met = simulation['trials'], simulation['precision_target_met']
    width = simulation['observed_max_95pct_monte_carlo_half_width']
    seconds = simulation['elapsed_seconds']
    probes = simulation['convergence']
    _need(type(trials) is int and config.trials <= trials <= config.max_trials
          and type(probes) is list and probes and probes[-1]['trials'] == trials
          and probes[-1]['observed_half_width'] == width
          and type(met) is bool and type(width) is float and 0 < width < 1
          and type(seconds) is float and isfinite(seconds) and seconds >= 0
          and (width <= config.tolerance if met else trials == config.max_trials),
          'ADAPTIVE_MONTE_CARLO_RESULT')
    return dict(trials=trials, precision_target_met=met, simulation_seconds=seconds)


def _frozen_selection(forecast, *, adaptive):
    if not adaptive:
        settings = forecast['config']
        trials = settings.get('trials')
        _need(type(trials) is int and settings.get('tolerance') is None
              and forecast['simulation']['trials'] == trials, 'TICKET_SELECTION_TRIAL_COUNT')
    return make_selection(forecast)


def _commit_cipher(path, raw, *, before_commit):
    """Write and sync ciphertext privately before an atomic create-only link."""
    with NamedTemporaryFile(mode='wb', dir=path.parent, prefix='.pending-', suffix='.cipher') as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
        if not before_commit():
            return 'outside_margin_before_create'
        try:
            os.link(stream.name, path, follow_symlinks=False)
        except FileExistsError:
            return 'existing_slot_preserved'
    return None


def _check_source_ready_comparison(source_ready_comparison, automatic_comparison):
    _need(type(source_ready_comparison) is bool and (not source_ready_comparison or automatic_comparison is True),
          'SOURCE_READY_COMPARISON_REQUIRES_AUTOMATIC')


def _freeze_day(*, store, code_commit, output_dir, load_source, private_pem, owner_public_pem,
                count, predict, config, now, existing_slots=(), compare=None,
                automatic_comparison=False, source_ready_comparison=False, prepare_comparators=None,
                pace_registration=None, load_pace_registration=None, eligible_slots=None,
                readback_reserve=timedelta(0), collect_first_home_trial=False):
    _check_source_ready_comparison(source_ready_comparison, automatic_comparison)
    _need(type(count) is int and 1 <= count <= 96 and private_pem and owner_public_pem, 'BOUNDED_AUTHORIZED_RUN')
    archive_commit, code_commit = _git_pin(store.head), _git_pin(code_commit)
    day = store.day
    started = _utc(now())
    _need(started.astimezone(JST).date() == checked_day(day), 'NOT_CURRENT_JST_DAY')
    latest_clock = started

    def observe(cutoff):
        nonlocal latest_clock
        at = _utc(now())
        timely = _timely(at, latest_clock, cutoff, day)
        latest_clock = max(latest_clock, at)
        return at, timely

    folder = _private_directory(output_dir)
    originals = store.index['originals']
    candidates = sorted((clock(meta['cutoff_at']), race_id, meta) for race_id, meta in originals.items())
    coverage = Counter()
    automatic_attempted = False
    first_home_attempted = False
    reserve = _COMPARISON_RESERVE
    if automatic_comparison:
        existing_slots = tuple(existing_slots)
        if (existing_slots and not source_ready_comparison) or any(folder.glob('*.sealed.json')):
            compare = None
            coverage['automatic_comparison_existing_slots_held'] += 1
        reserve = _AUTOMATIC_COMPARISON_RESERVE
    attempted = 0
    for cutoff, race_id, meta in candidates:
        at, timely = observe(cutoff)
        if not timely:
            coverage['outside_margin_before_source'] += 1
            continue
        slot = _slot(day, race_id)
        if eligible_slots is not None:
            if slot not in eligible_slots:
                continue
            if cutoff - T15 - at < readback_reserve:
                coverage['supplement_readback_reserve_held'] += 1
                continue
        path = folder / (slot + '.sealed.json')
        if slot in existing_slots or os.path.lexists(path):
            coverage['existing_slot_preserved'] += 1
            continue
        if attempted >= count:
            break
        attempted += 1
        try:
            source: OfficialInputs = load_source(race_id, at.isoformat())
            _check_card(source.card, source.history, race_id, day, at, cutoff)
        except (KeyError, OSError, ValueError):
            coverage['official_source_held'] += 1
            continue
        source_read_at, timely = observe(cutoff)
        if not timely:
            coverage['outside_margin_after_source'] += 1
            continue
        predict_args = dict(seed=seed_for(race_id), config=config)
        has_lap = _bounded((source.card.get('context') or {}).get('lap_m'), 200, 600) is not None
        measure_final_lap = has_lap and cutoff - T15 - source_read_at >= _FINAL_LAP_DEADLINE_RESERVE
        lap_options = (dict(include_final_lap_times=True, allow_missing_final_lap_times=True,
                            include_early_half_lap_times=True, allow_missing_early_half_lap_times=True)
                       if measure_final_lap else {})
        if has_lap and not measure_final_lap:
            coverage['baseline_final_lap_deadline_reserve'] += 1
        try:
            forecast = predict(source.card, source.history, include_half_lap_times=has_lap,
                               **predict_args, **lap_options)
        except ValueError as exc:
            if not has_lap or str(exc) != 'GORICAL_HALF_LAP_CROSSING_UNAVAILABLE':
                raise
            coverage['baseline_half_lap_held'] += 1
            forecast = predict(source.card, source.history, **predict_args)
            has_lap = False
        telemetry = forecast.pop('half_lap_times', None)
        final_telemetry = forecast.pop('final_lap_times', None)
        early_telemetry = forecast.pop('early_half_lap_times', None)
        half_lap, final_lap, early_half_lap = None, None, None
        if has_lap:
            try:
                check_half_lap_times(telemetry, forecast['marginals'].keys())
            except ValueError:
                coverage['baseline_half_lap_held'] += 1
            else:
                half_lap = telemetry
        if measure_final_lap:
            try:
                check_final_lap_times(final_telemetry, half_lap)
            except ValueError:
                coverage['baseline_final_lap_held'] += 1
            else:
                final_lap = final_telemetry
            try:
                check_early_half_lap_times(early_telemetry, final_lap, half_lap)
            except ValueError:
                coverage['baseline_early_half_lap_held'] += 1
            else:
                early_half_lap = early_telemetry
        seal_at, timely = observe(cutoff)
        if not timely:
            coverage['outside_margin_after_prediction'] += 1
            continue
        _check_forecast(forecast, race_id=race_id, cutoff=cutoff, at=at)
        if config == ADAPTIVE_P1_CONFIG:
            forecast['model_version'] += _ADAPTIVE_MODEL_SUFFIX
            _adaptive_monte_carlo(forecast)
        try:
            selection = _frozen_selection(forecast, adaptive=config == ADAPTIVE_P1_CONFIG)
        except (KeyError, OverflowError, TypeError, ValueError):
            coverage['ticket_selection_held'] += 1
            continue
        models, comparison_started_at = {}, seal_at
        if compare is not None and not automatic_attempted:
            if cutoff - T15 - seal_at < reserve:
                reason = ('automatic_comparison_outside_compute_reserve' if automatic_comparison
                          else 'matched_models_outside_compute_reserve')
                coverage[reason] += 1
            else:
                prepared = True
                if automatic_comparison:
                    automatic_attempted = True
                    coverage['automatic_comparison_attempted'] += 1
                    if prepare_comparators is not None:
                        try:
                            prepare_comparators()
                        except Exception:
                            prepared = False
                            coverage['automatic_comparison_preparation_held'] += 1
                        seal_at, timely = observe(cutoff)
                        if not timely:
                            coverage['outside_margin_after_comparator_preparation'] += 1
                            continue
                        comparison_started_at = seal_at
                        if prepared and cutoff - T15 - seal_at < _COMPARISON_RESERVE:
                            prepared = False
                            coverage['automatic_comparison_outside_compute_reserve'] += 1
                if prepared:
                    try:
                        models = compare(source, forecast, at.isoformat(), comparison_started_at.isoformat())
                    except TimeoutError:
                        coverage['matched_model_compute_budget_held'] += 1
                    except (KeyError, OSError, TypeError, ValueError):
                        coverage['matched_model_inference_held'] += 1
                    except Exception:
                        if not automatic_comparison:
                            raise
                        coverage['matched_model_inference_held'] += 1
                    seal_at, timely = observe(cutoff)
                    if not timely:
                        coverage['outside_margin_after_matched_prediction'] += 1
                        continue
        trial = None
        if ((pace_registration is not None or load_pace_registration is not None)
                and config == SimulationConfig() and 'lap_m' in source.card['context']):
            if cutoff - T15 - seal_at < _PACE_TRIAL_RESERVE:
                coverage['pace_trial_outside_compute_reserve'] += 1
            else:
                if load_pace_registration is not None:
                    try:
                        pace_registration = load_pace_registration()
                    except (KeyError, OSError, TypeError, ValueError):
                        coverage['pace_registration_held'] += 1
                    load_pace_registration = None
                    seal_at, timely = observe(cutoff)
                    if not timely:
                        coverage['outside_margin_after_pace_registration'] += 1
                        continue
                if pace_registration is not None:
                    try:
                        trial = make_pace_trial_with_budget(pace_registration, source, forecast,
                                                           prediction_at=seal_at, predict=predict)
                    except Exception:
                        coverage['pace_trial_held'] += 1
                seal_at, timely = observe(cutoff)
                if not timely:
                    coverage['outside_margin_after_pace_trial'] += 1
                    continue
        first_home = None
        if collect_first_home_trial and not first_home_attempted and config == SimulationConfig():
            if cutoff - T15 - seal_at < _FIRST_HOME_DEADLINE_RESERVE:
                coverage['first_home_trial_outside_compute_reserve'] += 1
            else:
                try:
                    schedule = _official_programmed_distance(source)
                except (AttributeError, KeyError, OSError, TypeError, ValueError):
                    coverage['first_home_trial_distance_held'] += 1
                else:
                    first_home_attempted = True
                    try:
                        first_home = make_first_home_trial_with_budget(source, forecast, schedule,
                                                                      prediction_at=seal_at, predict=predict)
                    except (ArithmeticError, AttributeError, KeyError, OSError, TypeError, ValueError):
                        coverage['first_home_trial_held'] += 1
                    seal_at, timely = observe(cutoff)
                    if not timely:
                        coverage['outside_margin_after_first_home_trial'] += 1
                        continue
        payload = dict(
            schema=SCHEMA, scope=SHADOW, stage=STAGE, day_jst=day, race_id=race_id,
            slot_sha256=_slot(day, race_id), archive_commit=archive_commit, code_commit=code_commit,
            source_record_sha256=digest(meta), cutoff_at=cutoff.isoformat(), input_at=at.isoformat(),
            source_read_at=source_read_at.isoformat(), seal_started_at=seal_at.isoformat(),
            forecast_sha256=digest(forecast), forecast=forecast, ticket_selection=selection, safe_report=_safe_report(day),
        )
        if half_lap is not None:
            payload['baseline_half_lap_times'] = half_lap
        if final_lap is not None:
            payload['baseline_final_lap_times'] = final_lap
        if early_half_lap is not None:
            payload['baseline_early_half_lap_times'] = early_half_lap
        if first_home is not None:
            payload['first_home_trial'] = first_home
            try:
                checked_first_home_trial(payload)
            except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
                payload.pop('first_home_trial')
                coverage['first_home_trial_held'] += 1
        if models:
            try:
                payload['matched_inputs'] = make_matched_inputs(
                    payload, source.comparison_proof, models, comparison_started_at.isoformat())
            except (KeyError, TypeError, ValueError):
                coverage['matched_input_binding_held'] += 1
        if trial is not None:
            payload['pace_trial'] = trial
            try:
                checked_pace_trial(payload, pace_registration)
            except ValueError:
                payload.pop('pace_trial')
                coverage['pace_trial_held'] += 1
        try:
            ordered_trial = make_ordered_mc_calibration_trial(payload)
            if ordered_trial is not None:
                payload['ordered_mc_calibration_trial'] = ordered_trial
        except (KeyError, TypeError, ValueError):
            coverage['ordered_mc_calibration_held'] += 1
        raw = codec.seal_evidence(payload, owner_public_pem, day, seal_at.isoformat())
        _, timely = observe(cutoff)
        if not timely:
            coverage['outside_margin_after_seal'] += 1
            continue

        def before_commit():
            return observe(cutoff)[1]

        reason = _commit_cipher(path, raw, before_commit=before_commit)
        if reason:
            coverage[reason] += 1
            continue
        coverage['new_ciphertexts'] += 1
        coverage['ticket_selection_saved'] += 1
        if half_lap is not None:
            coverage['baseline_half_lap_saved'] += 1
        if final_lap is not None:
            coverage['baseline_final_lap_saved'] += 1
        if early_half_lap is not None:
            coverage['baseline_early_half_lap_saved'] += 1
        if 'first_home_trial' in payload:
            coverage['first_home_trial_saved'] += 1
        if 'pace_trial' in payload:
            coverage['pace_trial_saved'] += 1
        if 'ordered_mc_calibration_trial' in payload:
            coverage['ordered_mc_calibration_saved'] += 1
        for arm in payload.get('matched_inputs', {}).get('models', ()):
            coverage[f'matched_{arm}_saved'] += 1
        if path.read_bytes() != raw:
            raise ValueError('GORICAL_SHADOW_LOCAL_CIPHER_READBACK')
        if observe(cutoff)[1]:
            coverage['local_create_within_margin'] += 1
        else:
            # The immutable first ciphertext stays pending. The independent
            # transport must demonstrate its receipt arrived within the margin.
            coverage['local_create_clock_held'] += 1
    return dict(
        schema='GORICAL_P1_SHADOW_PRODUCER_REPORT_V1', scope=SHADOW, stage=STAGE, day_jst=day,
        archive_commit=archive_commit, code_commit=code_commit, official_source_candidates=len(originals),
        attempted=attempted, new_ciphertexts=coverage['new_ciphertexts'], coverage=dict(coverage),
        genuine_gorical_pre_cutoff_originals=0,
    )


def freeze_official_day(*, repo, day, index_commit, private_pem, owner_public_pem,
                        output_dir, count, predict, config, now=_utc_now, existing_slots=(),
                        compare_existing=False, automatic_comparison=False, source_ready_comparison=False,
                        prepare_comparators=None, eligible_slots=None, readback_reserve=timedelta(0)):
    """Read prior-day official history and seal new, still-timely P1 candidates.

    Same-day official results are never requested. Files created here require
    protected platform readback before they are admitted as genuine originals.
    Automatic matched comparison may prepare the pinned optional models once
    per eligible batch with sufficient time for the primary seal. Later batches
    require the caller to have verified a fresh official source-ready event.
    """
    from race_ai import keirin_official_nationwide_records as records
    from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
    from race_ai.keirin_nationwide_cipher_history import _cmd
    from research.chatgpt_dt_r1.official_history import OfficialHistory
    from research.chatgpt_dt_r1.venues import VenueStore

    _need(type(count) is int and 1 <= count <= 96 and private_pem and owner_public_pem, 'BOUNDED_AUTHORIZED_RUN')
    _need(_utc(now()).astimezone(JST).date() == checked_day(day), 'NOT_CURRENT_JST_DAY')
    _need(not (compare_existing and automatic_comparison), 'COMPARISON_MODES_EXCLUSIVE')
    _check_source_ready_comparison(source_ready_comparison, automatic_comparison)
    store = records.RecordStore(Path(repo), day, index_commit=_git_pin(index_commit), reuse_owner_key=True)
    _need(store.head == index_commit, 'ARCHIVE_COMMIT_MISMATCH')
    code_commit = _cmd(repo, 'rev-parse', '--verify', 'HEAD')[1]
    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    client, cache, venues = GitHubEvidenceClient(), {}, VenueStore.load()

    def load_source(race_id, at):
        return _source_bundle(store, race_id, private_pem=private_pem, client=client,
                              cache=cache, reader=reader, venues=venues, at=at)

    available, compare = set(), None
    if compare_existing or automatic_comparison:
        def compare(source, _forecast, input_at, prediction_at):
            from .comparators import compare_with_budget

            loaded, predictions = compare_with_budget(repo, private_pem, day, source.comparison_args,
                                                       input_at, prediction_at)
            available.update(loaded)
            return predictions

    def load_pace_registration():
        return read_future_registration_with_budget(repo, index_commit, day, code_commit)

    report = _freeze_day(store=store, code_commit=code_commit, output_dir=output_dir, load_source=load_source,
                         private_pem=private_pem, owner_public_pem=owner_public_pem, count=count,
                         predict=predict, config=config, now=now, existing_slots=existing_slots, compare=compare,
                         automatic_comparison=automatic_comparison, source_ready_comparison=source_ready_comparison,
                         prepare_comparators=prepare_comparators,
                         load_pace_registration=load_pace_registration if config == SimulationConfig() else None,
                         eligible_slots=eligible_slots, readback_reserve=readback_reserve,
                         collect_first_home_trial=eligible_slots is None)
    if compare_existing or automatic_comparison:
        report['matched_models_available'] = sorted(available)
    return report


def validate_shadow_cipher(raw, *, private_pem, expected_cipher_sha256, expected_slot=None,
                           expected_archive_commit=None, independent_at=None, load_pace_registration=None,
                           verify_ordered_mc_calibration=False, load_first_home_source=None):
    """Validate ciphertext from a separately authenticated origin.

    The caller must authenticate transport digest and the independent receipt's
    server clock. The timestamp check here cannot establish platform origin.
    """
    checked_sha(expected_cipher_sha256)
    _need(type(raw) is bytes and 0 < len(raw) <= codec.MAX_CIPHER_BYTES
          and sha256(raw).hexdigest() == expected_cipher_sha256, 'CIPHER_HASH')
    payload = codec.decrypt_evidence(raw, private_pem)
    day, race_id = payload['day_jst'], payload['race_id']
    archive_commit = _git_pin(payload['archive_commit'])
    code_commit = _git_pin(payload['code_commit'])
    checked_sha(payload['source_record_sha256'])
    slot = _slot(day, race_id)
    _need(payload['schema'] in (SCHEMA, LEGACY_SCHEMA) and payload['scope'] == SHADOW and payload['stage'] == STAGE
          and payload['safe_report'] == _safe_report(day) and payload['slot_sha256'] == slot
          and (expected_slot is None or expected_slot == slot)
          and (expected_archive_commit is None or expected_archive_commit == archive_commit), 'SLOT_BINDING')
    cutoff, at, source_read, seal_at = (clock(payload[key]) for key in
                                       ('cutoff_at', 'input_at', 'source_read_at', 'seal_started_at'))
    check_race_day(day, payload['cutoff_at'])
    envelope = codec._checked_cipher(raw)
    _need(envelope['day_jst'] == day and clock(envelope['observed_at']) == seal_at
          and _timely(at, at, cutoff, day) and _timely(source_read, at, cutoff, day)
          and _timely(seal_at, source_read, cutoff, day), 'PRODUCER_CLOCK')
    forecast = payload['forecast']
    _need(digest(forecast) == payload['forecast_sha256'], 'FORECAST_BINDING')
    _check_forecast(forecast, race_id=race_id, cutoff=cutoff, at=at)
    adaptive = _adaptive_monte_carlo(forecast) if forecast['model_version'].endswith(_ADAPTIVE_MODEL_SUFFIX) else None
    selection_present = payload['schema'] == SCHEMA
    if selection_present:
        try:
            expected_selection = _frozen_selection(forecast, adaptive=adaptive is not None)
        except (KeyError, OverflowError, TypeError):
            raise ValueError('GORICAL_SHADOW_TICKET_SELECTION_DISTRIBUTION') from None
        selection = payload.get('ticket_selection')
        _need(selection == expected_selection, 'TICKET_SELECTION_BINDING')
        validate_selection_metadata({key: selection[key] for key in ('policy', 'confidence')})
    else:
        _need('ticket_selection' not in payload, 'TICKET_SELECTION_SCHEMA')
    matched = checked_matched_models(payload)
    if independent_at is not None:
        _need(_timely(_utc(independent_at), seal_at, cutoff, day), 'INDEPENDENT_CLOCK')
    result = dict(
        schema='GORICAL_P1_SHADOW_READBACK_V1', scope=SHADOW, stage=STAGE, day_jst=day,
        slot_sha256=slot, cipher_sha256=expected_cipher_sha256, cutoff_at=cutoff.isoformat(),
        archive_commit=archive_commit, code_commit=code_commit,
        model_version=forecast['model_version'], clock_check_supplied=independent_at is not None,
        matched_models=sorted(matched),
    )
    if selection_present and independent_at is not None:
        result['ticket_selection_read'] = True
    if adaptive is not None:
        result['adaptive_monte_carlo'] = adaptive
    if independent_at is not None and 'baseline_half_lap_times' in payload:
        try:
            checked_baseline_half_lap_times(payload)
            result['baseline_half_lap_read'] = True
        except (KeyError, TypeError, ValueError):
            result['baseline_half_lap_held'] = True
    if independent_at is not None and 'baseline_final_lap_times' in payload:
        try:
            checked_baseline_final_lap_times(payload)
            result['baseline_final_lap_read'] = True
        except (KeyError, TypeError, ValueError):
            result['baseline_final_lap_held'] = True
    if independent_at is not None and 'baseline_early_half_lap_times' in payload:
        try:
            checked_baseline_early_half_lap_times(payload)
            result['baseline_early_half_lap_read'] = True
        except (KeyError, TypeError, ValueError):
            result['baseline_early_half_lap_held'] = True
    if independent_at is not None and 'first_home_trial' in payload:
        try:
            first_home = checked_first_home_trial(payload)
            if load_first_home_source is None:
                result['first_home_trial_pending'] = True
            else:
                source_binding = load_first_home_source(archive_commit, race_id, at.isoformat(),
                                                        forecast['training_sha256'])
                verify_first_home_source(first_home, forecast, source_binding)
                result['first_home_trial_sha256'] = first_home['trial_sha256']
        except (ArithmeticError, AttributeError, KeyError, OSError, TypeError, ValueError):
            result['first_home_trial_held'] = True
    if verify_ordered_mc_calibration and independent_at is not None and 'ordered_mc_calibration_trial' in payload:
        try:
            calibration_sha, _ = checked_ordered_mc_calibration_trial(payload)
            result['ordered_mc_calibration_sha256'] = calibration_sha
        except ValueError:
            result['ordered_mc_calibration_held'] = True
    if 'pace_trial' in payload and independent_at is not None and load_pace_registration is not None:
        try:
            registration = load_pace_registration(archive_commit, day, code_commit)
            _need(registration is not None, 'PACE_REGISTRATION_UNAVAILABLE')
            result['pace_trial_sha256'] = checked_pace_trial(payload, registration)['trial_sha256']
        except (KeyError, OSError, TypeError, ValueError):
            result['pace_trial_held'] = True
    return result
