"""Compare an independently reviewed physical lap to a pinned official replay."""

from hashlib import sha256
from math import isclose
from statistics import mean

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import OfficialHistory, _project_authenticated
from research.chatgpt_dt_r1.official_phase_source_audit import verified_half_lap_measurements
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from .lap_segment_video import match_reviewed_laps, score_interval as _score_interval, summarize_intervals
from .model import SimulationConfig, predict
from .official import T15, _entrants, _half_lap_pairs, _half_lap_report, _source_bundle
from .pace_trial import check_final_lap_times, check_half_lap_times
from .replay import race_metrics, seed_for


SCHEMA = 'GORICAL_APPROVED_KOMATSUSHIMA_VIDEO_REPLAY_V1'
DAY, RACE, BIB = '2026-11-26', '202611267301', '1'
OFFICIAL_INDEX = '32ac91c5040c2828190bec876ebfc4923425864f'
ORIGINAL_SHA = 'c088ac1525b1e8f947a6b3b71e032e62145eae9fe9e019722d3416ff8cf8acb4'
RESULT_SHA = 'c73b18557b97b1491d3dea2dca8e96fb9364af1f9783bc0d07c5cdaabd17389b'
VIDEO_ARCHIVE = 'be5890fcc827e9025fc808348851da9d7b3b591e'
VIDEO_CIPHER_SHA = '942403281a9c5ed0504466fc8ff70841feda3866ea75539e61a8804bc8da7dc9'
VIDEO_PATH = f'state/keirin/research/gorical-video/v1/{DAY}/{VIDEO_CIPHER_SHA}.sealed.json'
FIELD_VIDEO_ARCHIVE = '57f6d703378f00d82f6d318672f88d9fd7356b03'
FIELD_VIDEO_CIPHER_SHA = '03d59404c3cff009c21df18c4fdfd3cfc79ebf55ed1c3d694f48189c62fe1351'
GEOMETRY_SHA = '2db0664a72a54dfade5a4384561440aa68a0e6cf84e9b926d323a95e17226ae4'
VIDEO_SCOPE = 'KOMATSUSHIMA_SAME_RIDER_FINAL_LAP_REVIEW'
FIELD_VIDEO_SCOPE = 'KOMATSUSHIMA_REVIEWED_FIELD_CROSSINGS'
# Successful official-replay readback (47060510612, job 144094555945).
FIELD_REVIEW_VERIFIED_AT = '2026-12-03T07:45:50+00:00'
CLOCK_EPSILON_SECONDS = 1e-9
HOME, GOAL = 'final_home_frames', 'goal_frames'
REFERENCE = dict(
    race_id=RACE, official_archive=OFFICIAL_INDEX, official_original_sha256=ORIGINAL_SHA,
    official_result_sha256=RESULT_SHA, player='ODDSPARK_ORDINARY_REPLAY_PLAYER',
    media_sha256='46cdf9519ae4fc1ae748a00d2e582418852d27595edbc8e8d7a75cb5c6768a8d',
    approval_sha256='af8b7ed4fb3084aea8856ffe826be9b7d456b427a6eafe34da32ff4aa42a808f',
    owner_attestation_sha256='2690778083a05d04340daeca197ba6beaeb1c7f3b77266d05e79960734e98971',
)


def _need(ok, reason):
    if not ok:
        raise ValueError('GORICAL_KOMATSUSHIMA_VIDEO_' + reason)


def _check_clock(observed):
    _need(observed['timeline'] == 'CONTINUOUS_NATIVE_VIDEO_PRESENTATION_TIMESTAMPS'
          and observed['time_base'] == [1, 30000] and observed['pts_step'] == 1001
          and observed['frame_count'] == 2668
          and observed['crossing_kind'] == 'FRONT_WHEEL_AT_SAME_PAINTED_FINISH_BAND'
          and observed['line_reference'] == 'WHITE_EDGED_PINK_TRANSVERSE_BAND_BETWEEN_MATCHING_RED_POSTS_AT_KOMATSUSHIMA',
          'CONTINUOUS_CLOCK_REQUIRED')


def _combine_windows(windows, frame_count, endpoints):
    _need(type(windows) is list and len(windows) == 2
          and all(type(window) is list and len(window) == 2 and all(type(frame) is int for frame in window)
                  and 0 <= window[0] < window[1] < frame_count for window in windows), 'FRAME_RANGE')
    starts, ends = zip(*windows, strict=True)
    _need(max(starts) <= min(ends), 'REVIEW_DISAGREEMENT')
    endpoints.update(str(frame) for window in windows for frame in window)
    return [min(starts), max(ends)]


def _check_continuity(observed, endpoints, first_frame, last_frame):
    continuity = observed['continuity']
    _need(continuity['frames'] == [first_frame, last_frame]
          and continuity['composition_cuts'] == continuity['duplicate_frames'] == 0
          and observed['endpoint_frame_sha256'].keys() == endpoints, 'FRAME_EVIDENCE_BINDING')
    checked_sha(continuity['frames_sha256'])
    for value in observed['endpoint_frame_sha256'].values():
        checked_sha(value)


def _duration_from_brackets(home, goal):
    _need(home[1] < goal[0], 'CROSSING_ORDER')
    return tuple(delta * 1001 / 30000 for delta in (goal[0] - home[1], goal[1] - home[0]))


def _lap_interval(observed):
    """Use the union of independent brackets and the original MP4 frame clock."""
    _check_clock(observed)
    reviews = observed['reviewers']
    _need(len(reviews) == 2 and {row['reviewer'] for row in reviews} == {'lead', 'independent'}
          and all(row['bib'] == BIB for row in reviews), 'INDEPENDENT_SAME_RIDER_REQUIRED')
    endpoints = set()
    combined = {point: _combine_windows([row[point] for row in reviews], observed['frame_count'], endpoints)
                for point in (HOME, GOAL)}
    home, goal = combined[HOME], combined[GOAL]
    _need(observed['brackets'] == combined, 'FRAME_EVIDENCE_BINDING')
    _check_continuity(observed, endpoints, home[0], goal[1])
    return _duration_from_brackets(home, goal)


def _field_crossings(observed, primary_home, primary_goal, roster):
    _check_clock(observed)
    reviewers, crossings = observed['reviewers'], observed['crossings']
    _need(reviewers == ['motion', 'independent'] and type(crossings) is dict and crossings
          and BIB in roster and BIB not in crossings and crossings.keys() <= roster, 'FIELD_REVIEW_BINDING')
    endpoints = set()
    brackets = {BIB: {HOME: primary_home, GOAL: primary_goal}}
    for bib, rider in crossings.items():
        _need(type(rider) is dict and HOME in rider and rider.keys() <= {HOME, GOAL}, 'FIELD_CROSSING_PHASES')
        bands = {phase: _combine_windows(windows, observed['frame_count'], endpoints) for phase, windows in rider.items()}
        if GOAL in bands:
            _need(bands[HOME][1] < bands[GOAL][0], 'CROSSING_ORDER')
        brackets[bib] = bands
    first_frame = min(bands[HOME][0] for bands in brackets.values())
    last_frame = max(bands[GOAL][1] for bands in brackets.values() if GOAL in bands)
    _check_continuity(observed, endpoints, first_frame, last_frame)
    return brackets


def _home_leader(brackets, roster):
    if brackets.keys() != roster:
        return None
    bib = min(brackets, key=lambda car: brackets[car][HOME][0])
    if all(brackets[bib][HOME][1] < bands[HOME][0] for car, bands in brackets.items() if car != bib):
        return bib
    return None


def _score_lap_segments(intervals, finishers, official, early, late):
    """Compare same-rider intervals and keep the inferred clock identifiable."""
    paired, held = {}, {}
    for bib, (full_lo, full_hi) in intervals.items():
        if bib not in finishers:
            held[bib] = 'NON_FINISHED'
            continue
        if bib not in official:
            held[bib] = 'OFFICIAL_AGARI_UNAVAILABLE'
            continue
        seconds, display_step = official[bib]
        # The rounding direction is unspecified. Allow one displayed unit on each side.
        late_interval = seconds - display_step, seconds + display_step
        early_interval = full_lo - late_interval[1], full_hi - late_interval[0]
        if min(late_interval[0], early_interval[0]) <= 0:
            held[bib] = 'INCONSISTENT_CLOCKS'
            continue
        early_score = _score_interval(early_interval, early[bib])
        late_score = _score_interval(late_interval, late[bib])
        early_error = early_score['absolute_mean_error_bounds_seconds']
        late_error = late_score['absolute_mean_error_bounds_seconds']
        larger = 'UNRESOLVED'
        if early_error[0] - late_error[1] > CLOCK_EPSILON_SECONDS:
            larger = 'FINAL_HOME_TO_BACK'
        elif late_error[0] - early_error[1] > CLOCK_EPSILON_SECONDS:
            larger = 'FINAL_BACK_TO_GOAL'
        paired[bib] = dict(final_home_to_back=early_score, final_back_to_goal=late_score,
                           agari_display_step_seconds=display_step, larger_absolute_mean_error=larger)
    mae = {}
    for segment in ('final_home_to_back', 'final_back_to_goal'):
        bounds = [pair[segment]['absolute_mean_error_bounds_seconds'] for pair in paired.values()]
        mae[segment] = list(map(mean, zip(*bounds, strict=True))) if bounds else None
    return dict(inference='VIDEO_LAP_MINUS_OFFICIAL_AGARI', rounding_allowance='PLUS_MINUS_ONE_DISPLAY_UNIT',
                paired=paired, held=held, mae_bounds_seconds=mae)


def _verified_observations(repo, private_pem):
    records._check_archive_commit(repo, VIDEO_ARCHIVE)
    sealed = archive.read_blob_bytes(repo, VIDEO_ARCHIVE, VIDEO_PATH, max_bytes=codec.MAX_CIPHER_BYTES)
    _need(sealed is not None and sha256(sealed).hexdigest() == VIDEO_CIPHER_SHA, 'CIPHERTEXT_CHANGED')
    payload = codec.decrypt_evidence(sealed, private_pem)
    reference, observed = payload['reference'], payload['observations']
    expected = dict(schema='GORICAL_APPROVED_VIDEO_FINAL_LAP_OBSERVATION_V1', day_jst=DAY, scope=VIDEO_SCOPE,
                    independent_reviews=2, physical_crossing_observations=2, observed_final_laps=1,
                    reference_sha256=digest(reference), observations_sha256=digest(observed))
    _need(reference == REFERENCE and payload['safe_report'] == expected, 'OBSERVATION_BINDING')
    return _lap_interval(observed), observed['brackets']


def _verified_field_observations(repo, private_pem, primary, roster):
    records._check_archive_commit(repo, FIELD_VIDEO_ARCHIVE)
    path = f'state/keirin/research/gorical-video/v1/{DAY}/{FIELD_VIDEO_CIPHER_SHA}.sealed.json'
    sealed = archive.read_blob_bytes(repo, FIELD_VIDEO_ARCHIVE, path, max_bytes=codec.MAX_CIPHER_BYTES)
    _need(sealed is not None and sha256(sealed).hexdigest() == FIELD_VIDEO_CIPHER_SHA, 'FIELD_CIPHERTEXT_CHANGED')
    payload = codec.decrypt_evidence(sealed, private_pem)
    reference, observed = payload['reference'], payload['observations']
    expected = dict(schema='GORICAL_APPROVED_VIDEO_FIELD_CROSSINGS_V1', day_jst=DAY, scope=FIELD_VIDEO_SCOPE,
                    reference_sha256=digest(reference), observations_sha256=digest(observed))
    _need(reference == dict(REFERENCE, primary_video_cipher_sha256=VIDEO_CIPHER_SHA)
          and payload['safe_report'] == expected, 'FIELD_OBSERVATION_BINDING')
    return _field_crossings(observed, primary[HOME], primary[GOAL], roster)


def _reviewed_final_laps(result, intervals):
    registrations = {str(entry['car']): entry['official_registration_id'] for entry in result['riders']}
    return dict(race_id=RACE, day_jst=DAY, cutoff_at=result['cutoff_at'],
                original_evidence_sha256=ORIGINAL_SHA, result_revision_sha256=RESULT_SHA,
                available_at=FIELD_REVIEW_VERIFIED_AT,
                video_evidence_sha256=digest([VIDEO_CIPHER_SHA, FIELD_VIDEO_CIPHER_SHA]),
                intervals={'final': {car: (registrations[car], elapsed) for car, elapsed in intervals.items()}})


def read_approved_lap_review(repo, pin, private_pem, original, result, at):
    if result['race_id'] != RACE or at < clock(FIELD_REVIEW_VERIFIED_AT):
        return None
    _need(original['evidence_sha256'] == ORIGINAL_SHA
          and result['result_revision_evidence_sha256'] == RESULT_SHA, 'OFFICIAL_REVISION_CHANGED')
    if archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                    FIELD_VIDEO_ARCHIVE, pin, okay=True)[0] != 0:
        return None
    _, primary = _verified_observations(repo, private_pem)
    roster = {str(row['car']) for row in result['riders']}
    brackets = _verified_field_observations(repo, private_pem, primary, roster)
    finishers = {str(row['car']) for row in result['result_rows'] if row['status'] == 'FINISHED'}
    intervals = {car: _duration_from_brackets(bands[HOME], bands[GOAL])
                 for car, bands in brackets.items() if GOAL in bands and car in finishers}
    return _reviewed_final_laps(result, intervals), primary, brackets


def _retrospective_geometry():
    store = VenueStore.load()
    row, = [row for row in store.records if row.venue_code == RACE[8:10] and row.source_sha256 == GEOMETRY_SHA]
    geometry = store.features(row.venue_code, DAY, row.retrieved_at, allow_current_geometry_assumption=True)
    _need(geometry['retrospective_current_geometry_assumption'] == 1, 'GEOMETRY_ASSUMPTION_NOT_RECORDED')
    return dict(lap_m=geometry['venue_circumference_m'], straight_m=geometry['venue_straight_m'],
                bank_angle_deg=geometry['venue_cant_deg']), dict(source=row.source_url,
                                                                source_sha256=row.source_sha256,
                                                                retrieved_at=row.retrieved_at)


def audit_approved_komatsushima_video(repo, index_commit, private_pem):
    """Return a public retrospective receipt and owner-only exact metrics."""
    _need(index_commit == OFFICIAL_INDEX and private_pem, 'PINNED_ARCHIVE_REQUIRED')
    store = records.RecordStore(repo, DAY, index_commit=OFFICIAL_INDEX, reuse_owner_key=True)
    original = store.index['originals'][RACE]
    result, = store.index['results'][RACE]
    _need(store.head == OFFICIAL_INDEX and original['evidence_sha256'] == ORIGINAL_SHA
          and result['evidence_sha256'] == RESULT_SHA, 'OFFICIAL_REVISION_CHANGED')
    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    projection, capture, official = _project_authenticated(store, original, result, private_pem, include_back=True)
    row, _, _ = projection
    sealed_at = clock(result['observed_at'])
    _need(clock(row['result_at']) == sealed_at and clock(row['source_verified_at']) <= sealed_at
          and row['result_revision_evidence_sha256'] == RESULT_SHA and row['official_result_authenticated'] is True
          and row['source_original_evidence_sha256'] == ORIGINAL_SHA, 'OFFICIAL_RESULT_AUTHENTICATION')
    raw = capture.get('raw_result') if isinstance(capture, dict) else None
    native_clocks = {str(car): measured for car, measured in verified_half_lap_measurements(raw, official).items()}
    winners = [str(rider['car']) for rider in row['result_rows'] if rider['rank'] == 1 and rider['status'] == 'FINISHED']
    _need(winners == [BIB], 'VIDEO_OFFICIAL_WINNER_MISMATCH')

    records.prefetch_original_sources(store, (RACE,))
    at = (clock(original['cutoff_at']) - T15).isoformat()
    inputs = _source_bundle(store, RACE, private_pem=private_pem, client=GitHubEvidenceClient(),
                            cache={}, reader=reader, venues=None, at=at)
    roster = {entry['number']: entry['rider_id'] for entry in inputs.card['entrants']}
    _need(roster == {entry['number']: entry['rider_id'] for entry in _entrants(row)}, 'REPLAY_ROSTER_MISMATCH')
    cars = {str(car) for car in roster}
    reviewed_at = clock(FIELD_REVIEW_VERIFIED_AT)
    direct, brackets, field_brackets = read_approved_lap_review(
        repo, FIELD_VIDEO_ARCHIVE, private_pem, original, row, reviewed_at)
    interval = direct['intervals']['final'][BIB][1]
    geometry, geometry_source = _retrospective_geometry()
    card = dict(inputs.card, context=dict(inputs.card['context'], **geometry))
    replay = predict(card, inputs.history, config=SimulationConfig(), seed=seed_for(RACE),
                     include_half_lap_times=True, include_final_lap_times=True, include_early_half_lap_times=True)
    half_laps, final_laps, early_laps = (replay[key] for key in
                                        ('half_lap_times', 'final_lap_times', 'early_half_lap_times'))
    check_half_lap_times(half_laps, cars)
    check_final_lap_times(final_laps, half_laps)
    check_half_lap_times(early_laps, cars)
    _need(all(isclose(early_laps[bib]['mean_seconds'] + half_laps[bib]['mean_seconds'],
                      final_laps[bib]['mean_seconds'], rel_tol=0, abs_tol=CLOCK_EPSILON_SECONDS) for bib in cars),
          'SIMULATED_SEGMENT_CLOCKS')
    half_lap_pairs = _half_lap_pairs(half_laps, {bib: measured[0] for bib, measured in native_clocks.items()})
    finishers = {str(rider['car']) for rider in row['result_rows'] if rider['status'] == 'FINISHED'}
    intervals = {bib: _duration_from_brackets(bands[HOME], bands[GOAL])
                 for bib, bands in field_brackets.items() if GOAL in bands}
    direct_sha, direct_scores = match_reviewed_laps(direct, original, row, {'final': final_laps}, reviewed_at)
    segment_scores = _score_lap_segments(intervals, finishers, native_clocks, early_laps, half_laps)
    additional = {bib: _score_interval(times, final_laps[bib])
                  for bib, times in intervals.items() if bib != BIB and bib in finishers}
    home_leader = _home_leader(field_brackets, cars)
    report = dict(schema=SCHEMA, day=DAY, state='SCORED_RETROSPECTIVE', official_archive=OFFICIAL_INDEX,
                  video_archive=VIDEO_ARCHIVE, video_cipher_sha256=VIDEO_CIPHER_SHA,
                  field_video_archive=FIELD_VIDEO_ARCHIVE, field_video_cipher_sha256=FIELD_VIDEO_CIPHER_SHA,
                  geometry_reference=geometry_source, retrospective_geometry=True, geometry_authenticated_at_t15=False,
                  official_originals_authenticated=1, official_results_authenticated=1, video_finish_matches_official=1,
                  independent_video_reviews=2, physical_video_crossings=sum(map(len, field_brackets.values())),
                  video_race_clock_pairs=1, video_final_home_observed_starts=len(field_brackets),
                  video_final_home_leader_pairs=int(home_leader is not None), video_lap_candidate_starts=len(intervals),
                  video_lap_scored_starts=1 + len(additional), video_lap_result_holds=len(intervals.keys() - finishers),
                  video_lap_goal_unobserved_starts=len(field_brackets) - len(intervals),
                  simulated_final_lap_starts=len(final_laps), official_half_lap_starts=len(half_lap_pairs),
                  video_lap_segment_scored_starts=len(segment_scores['paired']),
                  video_lap_segment_holds=len(segment_scores['held']),
                  direct_video_review_sha256=direct_sha,
                  video_direct_early_rider_starts=0, video_direct_final_lap_rider_starts=len(direct_scores['final']),
                  genuine_pre_cutoff_gorical_forecasts=0, independent_future_races=0)
    primary_score = _score_interval(interval, final_laps[BIB])
    errors = [score['absolute_mean_error_bounds_seconds'] for score in (primary_score, *additional.values())]
    metrics = dict(video_clock_frame_brackets=brackets, video_final_lap=primary_score,
                   video_field_frame_brackets=field_brackets, additional_video_final_laps=additional,
                   video_lap_mae_bounds_seconds=list(map(mean, zip(*errors, strict=True))),
                   video_lap_segment_diagnostic=segment_scores,
                   direct_video_final_lap=summarize_intervals(direct_scores['final']),
                   official_half_lap=_half_lap_report({}, half_lap_pairs))
    if home_leader is not None:
        metrics['video_final_home_leader'] = dict(observed_bib=home_leader, **race_metrics(
            replay['phases']['FINAL_HOME']['leader'], [home_leader]))
    return report, metrics
