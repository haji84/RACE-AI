"""Screen fixed previous-venue candidates for a separate prospective trial."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from research.chatgpt_dt_r1.official_history import EXTENDED_RESEARCH_LOOKBACK_DAYS
from research.chatgpt_dt_r1.policy import checked_sha, digest

from .evolution import MIN_TUNE_DAYS, MIN_TUNE_RACES
from .model import MODEL_VERSION, SimulationConfig
from .replay import paired_day_interval
from .score_privacy import VENUE_TRANSITION_METRICS_SCOPE, open_score_metrics
from .venue_affinity import _summary
from .venue_transition import RULE_SHA256
from .venue_transition_replay import ARMS, SCHEMA as REPLAY_SCHEMA, _ARCHIVE, _DAY


SCHEMA = 'GORICAL_VENUE_TRANSITION_RETROSPECTIVE_QUALIFICATION_V1'
DAY_SCOPE = 'FIXED_RETROSPECTIVE_QUALIFICATION_DAY'
_REGISTRATION = Path('docs/evidence/gorical-611/official-venue-transition-qualification-20261206.json')
_DAYS = ('2026-11-28', '2026-11-29', '2026-11-30', '2026-12-01')
_DAY_FIELDS = {'schema', 'day', 'archive_commit', 'sample_registration_sha256', 'venue_transition_rule_sha256',
               'baseline_model_version', 'trials', 'history_days', 'arms', 'counts', 'frozen_forecasts_sha256',
               'official_outcomes_sha256', 'scope', 'independent_future_races', 'production_model_changed',
               'qualification_run_id', 'qualification_code_sha'}
_COUNT_FIELDS = {'registered', 'original_clock_held', 'source_held', 'discipline_held', 'predicted',
                 'result_held', 'scored', 'eligible_rider_starts', 'eligible_races', 'eligible_races_scored',
                 'distance_elapsed_changed_distributions_scored'}
_GUARDS = (
    ('trifecta_hit2', 'TOP2_REGRESSION', ('trifecta', 'hit2'), False),
    ('trifecta_hit4', 'TOP4_REGRESSION', ('trifecta', 'hit4'), False),
    ('trifecta_log_loss', 'TRIFECTA_LOG_LOSS_REGRESSION', ('trifecta', 'log_loss'), True),
    ('trifecta_brier', 'TRIFECTA_BRIER_REGRESSION', ('trifecta', 'brier'), True),
    ('trifecta_ece', 'TRIFECTA_CALIBRATION_REGRESSION', ('trifecta', 'ece_10_equal_width'), True),
    ('top3_brier', 'TOP3_BRIER_REGRESSION', ('top3_brier',), True),
    ('top3_ece', 'TOP3_CALIBRATION_REGRESSION', ('top3_ece_10_equal_width',), True),
)
_DECISION = dict(primary='TRIFECTA_HIT1_PAIRED_JST_DAY_CI95', strictly_positive_lower_bound=True,
                 minimum_paired_days=MIN_TUNE_DAYS, minimum_paired_races=MIN_TUNE_RACES,
                 no_regression=[guard[0] for guard in _GUARDS])


def read_registration(repo):
    plan = json.loads((repo / _REGISTRATION).read_bytes())
    binding = {key: value for key, value in plan.items() if key != 'registration_sha256'}
    if (digest(binding) != checked_sha(plan['registration_sha256'])
            or plan['schema'] != SCHEMA or plan['archive_commit'] != _ARCHIVE
            or plan['excluded_pilot_day'] != _DAY or tuple(plan['days']) != _DAYS
            or tuple(plan['arms']) != ARMS or plan['rule_sha256'] != RULE_SHA256
            or plan['decision'] != _DECISION or plan['trials'] != SimulationConfig().trials
            or plan['history_days'] != EXTENDED_RESEARCH_LOOKBACK_DAYS):
        raise ValueError('GORICAL_VENUE_TRANSITION_REGISTRATION')
    for day in plan['days'].values():
        if type(day['original_count']) is not int or not 1 <= day['original_count'] <= 96:
            raise ValueError('GORICAL_VENUE_TRANSITION_REGISTRATION')
        checked_sha(day['original_scope_sha256'])
        checked_sha(day['index_sha256'])
    return plan


def check_packet(day, registration, public, raw, private_pem):
    report = {key: value for key, value in public.items()
              if key not in {'evidence_sha256', 'metrics_cipher_sha256'}}
    evidence = checked_sha(public['evidence_sha256'])
    counts = report['counts']
    expected_count = registration['days'][day]['original_count']
    if (report.keys() != _DAY_FIELDS or digest(report) != evidence
            or sha256(raw).hexdigest() != public['metrics_cipher_sha256']
            or report['schema'] != REPLAY_SCHEMA or report['scope'] != DAY_SCOPE or report['day'] != day
            or report['archive_commit'] != registration['archive_commit']
            or report['sample_registration_sha256'] != registration['registration_sha256']
            or report['venue_transition_rule_sha256'] != registration['rule_sha256']
            or report['trials'] != registration['trials'] or report['history_days'] != registration['history_days']
            or tuple(report['arms']) != ARMS or report['baseline_model_version'] != MODEL_VERSION
            or report['independent_future_races'] != 0 or report['production_model_changed'] is not False
            or counts.keys() != _COUNT_FIELDS or any(type(n) is not int or n < 0 for n in counts.values())
            or counts['registered'] != expected_count or not _counts_balance(counts)):
        raise ValueError('GORICAL_VENUE_TRANSITION_QUALIFICATION_PACKET')
    checked_sha(report['frozen_forecasts_sha256'])
    checked_sha(report['official_outcomes_sha256'])
    metrics = open_score_metrics(raw, private_pem, day, report_ref=evidence, scope=VENUE_TRANSITION_METRICS_SCOPE)
    scores = metrics['private_paired_scores']
    if (metrics['report'] != report or set(scores) != set(ARMS)
            or any(type(rows) is not list or len(rows) != counts['scored'] for rows in scores.values())):
        raise ValueError('GORICAL_VENUE_TRANSITION_QUALIFICATION_PAIRS')
    return scores, evidence


def _counts_balance(counts):
    return (counts['registered'] == sum(counts[key] for key in (
                'original_clock_held', 'source_held', 'discipline_held', 'predicted'))
            and counts['predicted'] == counts['scored'] + counts['result_held']
            and counts['eligible_races'] <= counts['predicted']
            and counts['eligible_races'] <= counts['eligible_rider_starts'] <= 9 * counts['eligible_races']
            and counts['eligible_races_scored'] <= min(counts['eligible_races'], counts['scored'])
            and counts['distance_elapsed_changed_distributions_scored'] <= counts['eligible_races_scored'])


def _over_guard(candidate, baseline, fields, minimize):
    for field in fields:
        candidate, baseline = candidate[field], baseline[field]
    return candidate > baseline if minimize else candidate < baseline


def _intervals(by_day, candidate, baseline):
    return {field: paired_day_interval({
        day: [(new[0][field], old[0][field]) for new, old in zip(rows[candidate], rows[baseline], strict=True)]
        for day, rows in by_day.items()
    }) for field in ('hit1', 'log_loss')}


def evaluate(by_day):
    combined = {arm: [score for daily in by_day.values() for score in daily[arm]] for arm in ARMS}
    summaries = {arm: _summary(rows) if rows else None for arm, rows in combined.items()}
    paired_races = len(combined['current'])
    paired_days = sum(bool(daily['current']) for daily in by_day.values())
    decisions, comparisons = {}, {}
    for arm in ARMS[1:]:
        comparisons[arm] = _intervals(by_day, arm, 'current')
        interval = comparisons[arm]['hit1']
        if paired_days < MIN_TUNE_DAYS or paired_races < MIN_TUNE_RACES:
            state, reasons = 'HOLD_INSUFFICIENT_PAIRED_HISTORY', ['INSUFFICIENT_PAIRED_HISTORY']
        elif interval[1] < 0:
            state, reasons = 'RETROSPECTIVE_REJECTED', ['MAIN_TRIFECTA_HIT1_REGRESSION']
        elif interval[0] <= 0:
            state, reasons = 'HOLD_UNCERTAIN_HIT1', ['MAIN_TRIFECTA_HIT1_GAIN_UNCERTAIN']
        else:
            reasons = [reason for _, reason, fields, minimize in _GUARDS
                       if _over_guard(summaries[arm], summaries['current'], fields, minimize)]
            state = 'RETROSPECTIVE_REJECTED' if reasons else 'FUTURE_VALIDATION_REQUIRED'
        decisions[arm] = dict(state=state, reasons=reasons)
    comparisons['distance_elapsed_vs_elapsed'] = _intervals(by_day, 'distance_elapsed', 'elapsed')
    private = dict(summaries=summaries, paired_jst_day_intervals=comparisons, decisions=decisions)
    return {arm: decision['state'] for arm, decision in decisions.items()}, private


def qualify(repo, packets, private_pem, *, run_id, attempt, code_sha):
    registration = read_registration(repo)
    if not private_pem or not run_id.isascii() or not run_id.isdigit() or attempt != '1':
        raise ValueError('GORICAL_VENUE_TRANSITION_QUALIFICATION_RUN')
    names = {day: f'gorical-venue-transition-qualification-{day}-{run_id}-{attempt}' for day in _DAYS}
    if {packet.name for packet in packets.iterdir()} != set(names.values()):
        raise ValueError('GORICAL_VENUE_TRANSITION_QUALIFICATION_PACKET_SET')
    by_day, public_days = {}, {}
    counts = Counter()
    for day, name in names.items():
        folder = packets / name
        safe_path, sealed_path = folder / 'summary.json', folder / 'metrics.sealed.json'
        if ({entry.name for entry in folder.iterdir()} != {safe_path.name, sealed_path.name}
                or safe_path.stat().st_size > 32_768 or sealed_path.stat().st_size > 1_000_000):
            raise ValueError('GORICAL_VENUE_TRANSITION_QUALIFICATION_PACKET_SET')
        report = json.loads(safe_path.read_bytes())
        if report['qualification_run_id'] != run_id or report['qualification_code_sha'] != code_sha:
            raise ValueError('GORICAL_VENUE_TRANSITION_QUALIFICATION_RUN')
        by_day[day], evidence = check_packet(day, registration, report, sealed_path.read_bytes(), private_pem)
        counts.update(report['counts'])
        public_days[day] = dict(evidence_sha256=evidence, counts=report['counts'],
                                frozen_forecasts_sha256=report['frozen_forecasts_sha256'],
                                official_outcomes_sha256=report['official_outcomes_sha256'])
    decisions, private = evaluate(by_day)
    report = dict(schema=SCHEMA, day=_DAYS[-1], scope='RETROSPECTIVE_SCREEN_FOR_FUTURE_TRIAL_ONLY',
                  qualification_run_id=run_id, qualification_code_sha=code_sha, archive_commit=_ARCHIVE,
                  registration_sha256=registration['registration_sha256'], rule_sha256=RULE_SHA256,
                  days=public_days, counts=dict(counts), paired_days=sum(bool(rows['current']) for rows in by_day.values()),
                  decisions=decisions, independent_future_races=0, production_model_changed=False)
    return report, dict(report=report, **private)
