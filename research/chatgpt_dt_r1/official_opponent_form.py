"""Race-local opponent correction from already admitted, earlier official cards."""

from datetime import timedelta
from math import exp, fsum, isfinite
import re

from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.model import _cars, _verify_feature_binding
from research.chatgpt_dt_r1.official_history import LOOKBACK_DAYS
from research.chatgpt_dt_r1.official_inputs import IDENTITY_NAMESPACE
from research.chatgpt_dt_r1.pipeline import validate_prediction_inputs
from research.chatgpt_dt_r1.policy import check_race_day, checked_day, checked_sha, clock, digest


SHRINK_STARTS = 3
POINT_SCALE = 10.


def _need(ok):
    if not ok:
        raise ValueError('DT_R1_OFFICIAL_OPPONENT_FORM_UNVERIFIED')


def _roster(row):
    cars = _cars(row)
    _need(row['identity_scope'] == IDENTITY_NAMESPACE and row['field_size'] == len(cars))
    registrations = {}
    for rider in row['riders']:
        registration = rider['official_registration_id']
        _need(type(registration) is str and re.fullmatch(r'(?!000000)[0-9]{6}', registration) is not None and
              rider['identity_status'] == 'OFFICIAL_REGISTRATION_SOURCE_BOUND' and rider['identity_usable'] is True and
              rider['identity_key'] == digest(dict(namespace=IDENTITY_NAMESPACE, registration=registration)))
        registrations[rider['car']] = registration
    _need(len(set(registrations.values())) == len(cars))
    return registrations


def _source(row):
    _need(row['cohort'] == 'prospective' and row['source_admission_status'] == 'ADMITTED' and
          row['pre_cutoff_authenticated'] is True and row['source_available_at_verified'] is True and
          row['input_sha256'] == input_digest(row))
    checked_sha(row['source_attestation_sha256'])
    return clock(row['available_at']), clock(row['source_verified_at'])


def _finishers(row, registrations):
    outcomes = {result['car']: result for result in row['result_rows']}
    _need(len(outcomes) == len(row['result_rows']) and outcomes.keys() == registrations.keys())
    eligible = []
    for rider in row['riders']:
        car = rider['car']
        result = outcomes[car]
        if result['status'] != 'FINISHED' or any(result.get(flag) for flag in ('incident', 'absence', 'cancelled')):
            continue
        rank = result['rank']
        _need(type(rank) is int and 1 <= rank <= len(registrations))
        points = rider['competition_points']
        if type(points) in (int, float) and isfinite(points) and 0 < points <= 150:
            eligible.append((registrations[car], points, rank))
    return eligible


def opponent_form(target, history_records):
    """Return per-car residuals and their otherwise identical historical support.

    The trusted caller independently admits the target and OfficialHistory
    packet. This computation verifies the exact packet binding and as-of date
    again. It does not grant source authentication on its own.
    """
    try:
        return _opponent_form(target, history_records)
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        raise ValueError('DT_R1_OFFICIAL_OPPONENT_FORM_UNVERIFIED') from None


def _opponent_form(target, history_records):
    _need(isinstance(history_records, (list, tuple)) and
          target.get('result_status') == 'PENDING' and not target.get('result_rows') and
          target.get('top3') is None and target.get('finish') is None and
          target.get('official_result_authenticated') is False)
    _verify_feature_binding(target, required=True)
    target_at = target['context_as_of']
    validate_prediction_inputs(target, prediction_at=target_at)
    at, day = clock(target_at), checked_day(target['day'])
    available, verified = _source(target)
    _need(available <= verified <= at)
    registrations = _roster(target)
    by_registration = {registration: car for car, registration in registrations.items()}
    history = sorted(history_records, key=lambda row: (row['day'], row['race_id']))
    support = target['history_evidence']['official_support']
    _need(type(support['history_races']) is int and support['history_races'] == len(history) and
          support['history_snapshot_sha256'] == digest(history))
    if history:
        _need(support['status'] == 'INDEPENDENTLY_VERIFIED')
        checked_sha(support['verification_receipt_sha256'])
    else:
        _need(support['status'] == 'MISSING_HISTORY' and support['verification_receipt_sha256'] is None)

    adjusted, plain = ({car: [] for car in registrations} for _ in range(2))
    pair_exposures = 0
    seen = {target['race_id']}
    for race in history:
        prior_day, rid = checked_day(race['day']), race['race_id']
        _need(day - timedelta(days=LOOKBACK_DAYS) <= prior_day < day and rid not in seen and
              type(rid) is str and re.fullmatch(f'{prior_day:%Y%m%d}[0-9]{{4}}', rid) is not None)
        seen.add(rid)
        available, verified = _source(race)
        sealed = clock(race['result_at'])
        check_race_day(race['day'], race['cutoff_at'])
        _need(race['result_admission_status'] == 'ADMITTED' and race['official_result_authenticated'] is True and
              available <= verified <= sealed and
              clock(race['cutoff_at']) < clock(race['result_source_observed_at']) <= sealed <= at)
        checked_sha(race['result_source_sha256'])
        checked_sha(race['result_revision_evidence_sha256'])
        prior_roster = _roster(race)
        _need(not set(prior_roster.values()).isdisjoint(by_registration))
        finishers = _finishers(race, prior_roster)
        for registration, points, rank in finishers:
            if registration not in by_registration:
                continue
            opponents = [(other_points, float(rank < other_rank)) for _, other_points, other_rank in finishers
                         if other_rank != rank]
            if not opponents:
                continue
            car = by_registration[registration]
            observed = fsum(win for _, win in opponents) / len(opponents)
            expected = fsum(1 / (1 + exp((other_points - points) / POINT_SCALE))
                            for other_points, _ in opponents) / len(opponents)
            adjusted[car].append(observed - expected)
            plain[car].append(observed - .5)
            pair_exposures += len(opponents)
    starts = {car: len(values) for car, values in adjusted.items()}
    return dict(adjusted={car: fsum(values) / (starts[car] + SHRINK_STARTS) for car, values in adjusted.items()},
                plain={car: fsum(values) / (starts[car] + SHRINK_STARTS) for car, values in plain.items()},
                starts=starts, pair_exposures=pair_exposures)
