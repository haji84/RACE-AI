"""Project extra completed activity from independently verified official history."""

from collections import Counter, defaultdict
from datetime import timedelta
import re

from race_ai.keirin_official_rider_history import NON_NUMERIC, NUMERIC
from research.chatgpt_dt_r1.official_inputs import IDENTITY_NAMESPACE
from research.chatgpt_dt_r1.policy import check_race_day, checked_day, checked_sha, clock, digest

from .official import _chiba_standard_era_unsupported



def _source(row):
    day = checked_day(row['day'])
    race_id = row['race_id']
    if not re.fullmatch(r'20[0-9]{10}', race_id) or race_id[:8] != day.strftime('%Y%m%d'):
        raise ValueError
    check_race_day(row['day'], row['cutoff_at'])
    checked_sha(row['source_attestation_sha256'])
    verified, cutoff = clock(row['source_verified_at']), clock(row['cutoff_at'])
    if (row['source_admission_status'] != 'ADMITTED' or row['pre_cutoff_authenticated'] is not True
            or row['source_available_at_verified'] is not True
            or not clock(row['available_at']) <= verified < cutoff):
        raise ValueError
    return day, verified, cutoff


def _roster(row):
    riders = row['riders']
    if (not isinstance(riders, list) or not 3 <= len(riders) <= 9
            or type(row['field_size']) is not int or row['field_size'] != len(riders)
            or row['identity_scope'] != IDENTITY_NAMESPACE):
        raise ValueError
    roster = {}
    for rider in riders:
        car, registration = rider['car'], rider['official_registration_id']
        if (type(car) is not int or not 1 <= car <= 9 or car in roster
                or not re.fullmatch(r'(?!000000)[0-9]{6}', registration)
                or rider['identity_status'] != 'OFFICIAL_REGISTRATION_SOURCE_BOUND'
                or rider['identity_usable'] is not True
                or rider['identity_key'] != digest({'namespace': IDENTITY_NAMESPACE, 'registration': registration})):
            raise ValueError
        roster[car] = registration
    if len(set(roster.values())) != len(roster):
        raise ValueError
    return roster


def _exceptional_completions(row, roster):
    results = row['result_rows']
    if not isinstance(results, list) or len(results) != len(roster):
        raise ValueError
    seen, finished, places = set(), [], Counter()
    all_normal = True
    for result in results:
        car, status, rank = result['car'], result['status'], result['rank']
        if (type(car) is not int or car in seen or car not in roster
                or result.get('absence', False) is not False or result.get('cancelled', False) is not False):
            raise ValueError
        seen.add(car)
        all_normal = all_normal and status == 'FINISHED'
        if status in NUMERIC and type(rank) is int and 1 <= rank <= len(roster):
            finished.append(car)
            places[rank] += 1
        elif status not in NON_NUMERIC or rank is not None:
            raise ValueError
    expected = 1
    for rank, count in sorted(places.items()):
        if rank != expected:
            raise ValueError
        expected += count
    return () if all_normal and len(places) == len(roster) else finished


def completed_activity_days(target, verified_history, strict_history, at) -> dict[int, tuple[int, ...]]:
    """Return per-target-car ages for extra completed starts, without using rank as a label."""
    at = clock(at.isoformat())
    try:
        target_day, target_verified, target_cutoff = _source(target)
        if not target_verified <= at <= target_cutoff - timedelta(minutes=15):
            return {}
        target_cars = {registration: car for car, registration in _roster(target).items()}
    except (KeyError, TypeError, ValueError):
        return {}

    strict_ids = {row['race_id'] for row in strict_history}
    sources, conflicts = {}, set()
    for row in verified_history:
        race_id = row.get('race_id') if isinstance(row, dict) else None
        if not isinstance(race_id, str) or race_id in strict_ids:
            continue
        if race_id in sources and sources[race_id] != row:
            conflicts.add(race_id)
        else:
            sources[race_id] = row

    activity = defaultdict(list)
    for race_id, row in sources.items():
        if race_id in conflicts:
            continue
        try:
            day, _, cutoff = _source(row)
            age = (target_day - day).days
            if (not 1 <= age < 7 or _chiba_standard_era_unsupported(row)
                    or row['result_admission_status'] != 'ADMITTED'
                    or row['official_result_authenticated'] is not True
                    or not cutoff < clock(row['result_source_observed_at']) <= clock(row['result_at']) < at):
                continue
            for key in ('source_original_evidence_sha256', 'result_source_sha256', 'result_revision_evidence_sha256'):
                checked_sha(row[key])
            roster = _roster(row)
            finished = _exceptional_completions(row, roster)
        except (KeyError, TypeError, ValueError):
            continue
        for past_car in finished:
            target_car = target_cars.get(roster[past_car])
            if target_car is not None:
                activity[target_car].append(age)
    return {car: tuple(sorted(ages)) for car, ages in sorted(activity.items())}
