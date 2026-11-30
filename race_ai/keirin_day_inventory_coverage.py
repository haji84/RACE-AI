"""Compare the saved official day roster with the saved public reference census."""

from collections import Counter

from . import keirin_official_form_history as form
from . import keirin_official_nationwide_records as records
from . import keirin_official_schedule as calendar
from . import keirin_public_forecasts as public_forecasts


SCHEMA = 'RACE_AI_KEIRIN_SAVED_DAY_INVENTORY_COVERAGE_V1'


def _by_missing_venue(registry_payload, official, missing_registered, missing_observed):
    source = registry_payload['inventory']['calendar_receipt']
    parsed = calendar.parse_calendar(source['raw_bytes'], source_url=calendar.OFFICIAL_DOCUMENT,
        body_sha256=source['expected_sha256'], received_at=form._aware(source['observed_at']),
        now=form._aware(registry_payload['observed_at']), http_status=200)
    published_venues = {f'{code:02d}' for code in parsed['venue_codes']}
    date_venues = {f'{code:02d}' for code in official['expected_venues']}
    unregistered = Counter(race_id[8:10] for race_id in missing_registered)
    unobserved = Counter(race_id[8:10] for race_id in missing_observed)
    return [
        dict(venue_code=code, reference_missing_from_registered_races=unregistered[code],
             reference_missing_from_observed_races=unobserved[code],
             official_calendar_state=('MATCHING_DATE' if code in date_venues else
                                      'NO_MATCHING_DATE' if code in published_venues else 'NO_VENUE'))
        for code in sorted(unobserved)
    ]


def compare_saved_inventory(registry_payload, public_reference):
    """Return aggregate schedule evidence from an already decrypted official registry.

    The caller authenticates both archive revisions and verifies availability at
    the comparison time. A public reference only demonstrates races it observed.
    """
    official = records.replay_registry(registry_payload)
    day = official['event_day']
    registered = set(official['registered_race_ids'])
    observed = {row['race_id'] for row in official['races']}
    reference = set()
    if public_reference is not None:
        reference_packet = public_forecasts.checked_reference(public_reference)
        if reference_packet['day'] != day:
            raise ValueError('KEIRIN_DAY_INVENTORY_REFERENCE_DAY')
        reference = {row['race_id'] for row in reference_packet['races']}

    report = dict(schema=SCHEMA, day_jst=day, state='REFERENCE_UNAVAILABLE',
        official_registered_races=len(registered), official_observed_races=len(observed),
        official_only_registered_races=None, reference_races=None,
        reference_missing_from_registered_races=None, reference_missing_from_observed_races=None,
        reference_missing_venues=[], official_inventory_complete=official['day_inventory_complete'],
        national_universe_verified=False)
    if not reference:
        return report

    missing_registered = reference - registered
    missing_observed = reference - observed
    report.update(state='REFERENCE_GAP_DETECTED' if missing_observed else 'NO_REFERENCE_GAP_DETECTED',
        official_only_registered_races=len(registered - reference), reference_races=len(reference),
        reference_missing_from_registered_races=len(missing_registered),
        reference_missing_from_observed_races=len(missing_observed))
    if missing_observed:
        report['reference_missing_venues'] = _by_missing_venue(
            registry_payload, official, missing_registered, missing_observed)
    return report
