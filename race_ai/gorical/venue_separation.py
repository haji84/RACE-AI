"""Count official, cutoff-safe previous race venues for the GORICAL rider study."""

from collections import Counter
from datetime import datetime, timezone
from math import asin, cos, radians, sin, sqrt
import re
from zoneinfo import ZoneInfo

from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import EXTENDED_RESEARCH_LOOKBACK_DAYS, LOOKBACK_DAYS, OfficialHistory
from research.chatgpt_dt_r1.policy import checked_day, clock, digest

from .official import T15, _source_bundle


JST = ZoneInfo('Asia/Tokyo')
HORIZONS = (LOOKBACK_DAYS, EXTENDED_RESEARCH_LOOKBACK_DAYS)
# Facility reference points are sourced in the GORICAL acceptance record.
VENUE_POINTS = {
    '12': (40.79726096774097, 140.66454038349093),
    '22': (36.397313, 139.057946),
    '23': (35.90169267925518, 140.0558003783226),
    '25': (35.91912, 139.63389),
    '26': (35.76967443857253, 139.4470502436161),
    '28': (35.70216897258056, 139.4229999032091),
    '31': (35.804247894481726, 139.9113017320633),
    '34': (35.52909145, 139.7103695),
    '35': (35.325511820109284, 139.36336398124695),
    '36': (35.2512211599127, 139.1490876674652),
    '38': (34.969443, 138.420707),
    '46': (36.75762926369899, 137.2351974248886),
    '47': (34.564274200317314, 136.5334564447403),
    '48': (34.98466251082386, 136.64636135101318),
    '51': (36.06070584253551, 136.19921769757056),
    '53': (34.70284404138161, 135.7793989777565),
    '55': (34.240525, 135.1709),
    '61': (34.497655, 133.961545),
    '73': (34.005273, 134.593912),
    '74': (33.553121858199574, 133.53272549898065),
    '75': (33.808283082342314, 132.74237662553787),
    '81': (33.87204, 130.887741),
    '83': (33.30058525182785, 130.54359287023544),
    '85': (33.15490525736724, 129.73084464669228),
    '86': (33.32235, 131.497791),
}
SCHEMA = 'GORICAL_OFFICIAL_VENUE_SEPARATION_COVERAGE_V1'
MISSING_PREVIOUS_POINT = 'missing_previous_venue_point_'


def _separation_band(start, end):
    lat1, lon1 = map(radians, VENUE_POINTS[start])
    lat2, lon2 = map(radians, VENUE_POINTS[end])
    angle = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    distance = 2 * 6371.0088 * asin(sqrt(min(1.0, angle)))
    if distance < 150:
        return 'under_150_km'
    if distance < 400:
        return '150_to_under_400_km'
    return '400_km_or_more'


def _latest_previous_venues(wanted, target_day, observations):
    latest = {}
    for prior_day, prior_venue, rider_ids in observations:
        age = (target_day - prior_day).days
        if not 1 <= age <= HORIZONS[-1]:
            continue
        if type(prior_venue) is not str or not re.fullmatch(r'[0-9]{2}', prior_venue):
            prior_venue = None
        for rider in wanted.intersection(rider_ids):
            previous = latest.get(rider)
            if previous is None or age < previous[0]:
                latest[rider] = (age, {prior_venue})
            elif age == previous[0]:
                previous[1].add(prior_venue)
    return latest


def previous_venue_counts(card, history):
    cutoff, at = clock(card['cutoff_at']), clock(card['inputs_as_of'])
    race, venue = card['race_id'], card['context']['venue']
    target_day = cutoff.astimezone(JST).date()
    if at != cutoff - T15 or not re.fullmatch(r'[0-9]{2}', venue):
        raise ValueError('GORICAL_PREVIOUS_VENUE_TARGET')
    wanted = {row['rider_id'] for row in card['entrants']}
    if (len(wanted) != len(card['entrants']) or not wanted
            or any(not re.fullmatch(r'official:(?!000000)[0-9]{6}', rider) for rider in wanted)):
        raise ValueError('GORICAL_PREVIOUS_VENUE_OFFICIAL_RIDER')

    def available_observations():
        for row in history:
            if row['race_id'] == race or clock(row['available_at']) >= at:
                continue
            prior_day = checked_day(row['activity_day'])
            if 1 <= (target_day - prior_day).days <= HORIZONS[-1]:
                yield prior_day, row['context'].get('venue'), [entry['rider_id'] for entry in row['entrants']]

    latest = _latest_previous_venues(wanted, target_day, available_observations())

    counted = Counter(target_starts=len(wanted), missing_previous_starts=len(wanted) - len(latest),
                      ambiguous_previous_starts=0)
    for days in HORIZONS:
        for kind in ('same_venue', 'different_venue', 'geocoded_different_venue'):
            counted[f'{kind}_within_{days}_days'] = 0
    for age, options in latest.values():
        if len(options) != 1 or None in options:
            counted['ambiguous_previous_starts'] += 1
            continue
        prior_venue, = options
        same_venue = venue == prior_venue
        target_has_point = venue in VENUE_POINTS
        prior_has_point = prior_venue in VENUE_POINTS
        band = _separation_band(prior_venue, venue) if not same_venue and target_has_point and prior_has_point else None
        if not same_venue and target_has_point and not prior_has_point:
            period = '1_to_7' if age <= LOOKBACK_DAYS else '8_to_14'
            counted[f'{MISSING_PREVIOUS_POINT}{prior_venue}_days_{period}'] += 1
        for days in HORIZONS:
            if age > days:
                continue
            if same_venue:
                counted[f'same_venue_within_{days}_days'] += 1
            else:
                counted[f'different_venue_within_{days}_days'] += 1
                if band is not None:
                    counted[f'geocoded_different_venue_within_{days}_days'] += 1
                    counted[f'separation_{band}_within_{days}_days'] += 1
    return counted


def _public_counts(coverage, target_races):
    """Group small previous-venue cells in each disjoint history period."""
    counts = Counter()
    for key, starts in coverage.items():
        if key.startswith(MISSING_PREVIOUS_POINT) and (starts < 3 or target_races[key] < 2):
            _, _, period = key.partition('_days_')
            key = f'{MISSING_PREVIOUS_POINT}other_days_{period}'
        counts[key] += starts
    return dict(sorted(counts.items()))


def run_venue_separation_audit(repo, day, index_commit, private_pem, *, count):
    """Authenticate the original and previous completed fields through the existing T-15 reader."""
    if type(count) is not int or not 1 <= count <= 96 or not private_pem:
        raise ValueError('GORICAL_PREVIOUS_VENUE_REQUIRES_KEY_AND_BOUNDED_SAMPLE')
    checked = checked_day(day)
    observed_at = datetime.now(timezone.utc)
    if checked > observed_at.astimezone(JST).date():
        raise ValueError('GORICAL_PREVIOUS_VENUE_DAY_NOT_STARTED')
    day = checked.isoformat()
    store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
    if store.head != index_commit:
        raise ValueError('GORICAL_PREVIOUS_VENUE_INDEX')
    reader = OfficialHistory(store, private_pem, preselect_by_verified_roster=True)
    client, cache = GitHubEvidenceClient(), {}
    selected = sorted(store.index['originals'])[:count]
    records.prefetch_original_sources(store, selected)
    coverage, target_races, bindings = Counter(), Counter(), []
    for race in selected:
        try:
            cutoff = clock(store.index['originals'][race]['cutoff_at'])
            at = cutoff - T15
            if at >= observed_at:
                coverage['cutoff_clock_pending'] += 1
                continue
            inputs = _source_bundle(store, race, private_pem=private_pem, client=client, cache=cache,
                                    reader=reader, venues=None, at=at.isoformat(),
                                    history_lookback_days=EXTENDED_RESEARCH_LOOKBACK_DAYS)
            counts = previous_venue_counts(inputs.card, inputs.history)
        except (KeyError, OSError, TypeError, ValueError):
            coverage['original_or_history_held'] += 1
            continue
        bindings.append(inputs.comparison_proof)
        coverage.update(counts)
        target_races.update(key for key in counts if key.startswith(MISSING_PREVIOUS_POINT))

    report = dict(schema=SCHEMA, day_jst=day, official_index_commit=store.head, original_candidates=len(selected),
                  verified_races=len(bindings), covered_venue_codes=sorted(VENUE_POINTS),
                  venue_points_sha256=digest(VENUE_POINTS), input_set_sha256=digest(bindings),
                  counts=_public_counts(coverage, target_races))
    return dict(report, evidence_sha256=digest(report))
