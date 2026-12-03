"""Replay one approved video observation with its independently verified official records."""
from datetime import timedelta
from hashlib import sha256
from math import isfinite

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import OfficialHistory, _HistoryHold
from research.chatgpt_dt_r1.policy import clock, digest

from .model import SimulationConfig, predict
from .official import T15, _half_lap_report, _match_half_lap_times, _source_bundle, official_history_record
from .replay import _scores, seed_for

SCHEMA = 'GORICAL_APPROVED_TAKEO_VIDEO_REPLAY_V1'
DAY = '2026-11-25'
RACE = '202611258401'
OFFICIAL_INDEX = 'e5773c75c9454b92bef7d75c93b83d44c0373865'
ORIGINAL_SHA = '97a38912b7f62753a50d545b2d6a3d31d3e7d98c9e597064a9f09f431c5542d4'
RESULT_SHA = '8373ba5a08b23589d3e5e1627243043a53d8747646be2b59845234367e49685a'
VIDEO_ARCHIVE = '0649764f0178505bc9a00cf23d7a1195fc5d686d'
VIDEO_CIPHER_SHA = '57ec25582370c7f1bfc5e6d003823f5906be420c152c50e95c6e111ffddc0f7e'
_VIDEO_PATH = f'state/keirin/research/gorical-video/v1/{DAY}/{VIDEO_CIPHER_SHA}.sealed.json'
_REPLAY_GEOMETRY = {
    'source': 'https://keirin.jp/pc/dfw/portal/guest/news/2026khn/05/pdf/20260521_02.pdf',
    'source_sha256': '69f82526dac1eb0b8d3a74130e4d3afa82488e5d2bf77ae764779422e2dbe0e4',
    'source_page': 2,
    'published_day': '2026-05-21',
    'retrieved_at': '2026-12-03T05:53:13.612251+00:00',
    'lap_m': 400.0,
    'straight_m': 64.4,
    'bank_angle_deg': 32 + 19 / 3600,
}


def _video_observation(repo, private_pem):
    records._check_archive_commit(repo, VIDEO_ARCHIVE)
    sealed = archive.read_blob_bytes(repo, VIDEO_ARCHIVE, _VIDEO_PATH, max_bytes=codec.MAX_CIPHER_BYTES)
    if sealed is None or sha256(sealed).hexdigest() != VIDEO_CIPHER_SHA:
        raise ValueError('GORICAL_TAKEO_VIDEO_CIPHER_CHANGED')
    payload = codec.decrypt_evidence(sealed, private_pem)
    summary, reference, observations = (payload[key] for key in ('safe_report', 'reference', 'observations'))
    if (summary['schema'] != 'GORICAL_APPROVED_VIDEO_CLOCK_V1' or summary['day_jst'] != DAY
            or summary['scope'] != 'CLIP_RELATIVE_GOAL_OBSERVATION_AND_BROADCAST_GRAPHICS'
            or summary['reference_sha256'] != digest(reference)
            or summary['observations_sha256'] != digest(observations)
            or summary['independent_reviews'] != 2 or summary['physical_crossing_observations'] != 1
            or (reference['race_id'], reference['official_archive'], reference['official_original_sha256'],
                reference['official_result_sha256']) != (RACE, OFFICIAL_INDEX, ORIGINAL_SHA, RESULT_SHA)
            or observations['timeline'] != 'RETAINED_CLIP_PRESENTATION_TIMESTAMPS_FROM_ZERO'):
        raise ValueError('GORICAL_TAKEO_VIDEO_OBSERVATION_BINDING')
    goal = observations['goal']
    start, end = goal['interval_ms']
    if (goal['physical_observation'] != 'FIRST_VISIBLE_TRANSVERSE_LINE_CROSSING_IN_FINISH_SHOT'
            or type(start) is not int or type(end) is not int or not 0 <= start < end < 79_520
            or start % 40 or end % 40 or end - start > 1000 or goal['bib'] not in tuple(map(str, range(1, 10)))):
        raise ValueError('GORICAL_TAKEO_VIDEO_FINISH_INTERVAL')
    return goal


def _result_truth(reader, store, original, versions):
    boundary = clock(versions[0]['observed_at']) + timedelta(microseconds=1)
    row = reader._latest(store, original, versions, boundary)
    if not row or row['result_revision_evidence_sha256'] != RESULT_SHA:
        raise ValueError('GORICAL_TAKEO_OFFICIAL_RESULT_BINDING')
    truth = official_history_record(row, boundary.isoformat())
    if truth is None:
        raise ValueError('GORICAL_TAKEO_OFFICIAL_RESULT_NOT_STRICT')
    try:
        timing = reader.with_half_lap(store)._latest(store, original, versions, boundary)
    except _HistoryHold:
        timing = None
    return truth, row, timing


def audit_approved_takeo_video(repo, index_commit, private_pem):
    """Return public counts and private retrospective metrics for the single bound race."""
    if index_commit != OFFICIAL_INDEX or not private_pem:
        raise ValueError('GORICAL_TAKEO_REPLAY_REQUIRES_PINNED_ARCHIVE_AND_OWNER_KEY')
    goal = _video_observation(repo, private_pem)
    store = records.RecordStore(repo, DAY, index_commit=OFFICIAL_INDEX, reuse_owner_key=True)
    original = store.index['originals'][RACE]
    result, = versions = store.index['results'][RACE]
    if (store.head != OFFICIAL_INDEX or original['evidence_sha256'] != ORIGINAL_SHA
            or result['evidence_sha256'] != RESULT_SHA):
        raise ValueError('GORICAL_TAKEO_REPLAY_OFFICIAL_PIN')

    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    report = dict(schema=SCHEMA, day=DAY, official_archive=OFFICIAL_INDEX, video_archive=VIDEO_ARCHIVE,
                  video_cipher_sha256=VIDEO_CIPHER_SHA, geometry_reference=dict(_REPLAY_GEOMETRY),
                  retrospective_geometry=True, geometry_authenticated_at_t15=False,
                  archived_video_observations=1, video_finish_matches_official=0, replayed_inputs=0,
                  official_half_lap_starts=0, simulated_final_lap_starts=0, video_race_clock_pairs=0,
                  genuine_pre_cutoff_gorical_forecasts=0,
                  independent_future_races=0)
    metrics = {'goal_video_interval_ms': goal['interval_ms']}
    inputs = prediction = None
    try:
        records.prefetch_original_sources(store, (RACE,))
        at = (clock(original['cutoff_at']) - T15).isoformat()
        inputs = _source_bundle(store, RACE, private_pem=private_pem, client=GitHubEvidenceClient(),
                                cache={}, reader=reader, venues=None, at=at)
    except (KeyError, OSError, TypeError, ValueError):
        pass
    if inputs is not None:
        geometry = {key: _REPLAY_GEOMETRY[key] for key in ('lap_m', 'straight_m', 'bank_angle_deg')}
        card = dict(inputs.card, context=dict(inputs.card['context'], **geometry))
        try:
            prediction = predict(card, inputs.history, seed=seed_for(RACE),
                                 config=SimulationConfig(), include_half_lap_times=True,
                                 include_final_lap_times=True)
        except (KeyError, TypeError, ValueError, ArithmeticError):
            pass
    report['official_inputs_authenticated'] = int(inputs is not None)
    report['replayed_inputs'] = int(prediction is not None)

    try:
        truth, row, timing = _result_truth(reader, store, original, versions)
    except (KeyError, OSError, TypeError, ValueError):
        return dict(report, state='HELD_OFFICIAL_RESULT_AUTHENTICATION'), metrics
    if goal['bib'] != str(truth['finish'][0]):
        return dict(report, state='HELD_VIDEO_OFFICIAL_FINISH_DISAGREEMENT'), metrics
    report['video_finish_matches_official'] = 1
    if prediction is None:
        state = 'HELD_OFFICIAL_REPLAY_INPUT' if inputs is None else 'HELD_RETROSPECTIVE_SIMULATION'
        return dict(report, state=state), metrics
    roster = {entry['number']: entry['rider_id'] for entry in inputs.card['entrants']}
    if roster != {entry['number']: entry['rider_id'] for entry in truth['entrants']}:
        return dict(report, state='HELD_OFFICIAL_REPLAY_ROSTER'), metrics
    pairs = _match_half_lap_times(prediction['half_lap_times'], row, timing) if timing is not None else None
    pairs = pairs or []
    report['official_half_lap_starts'] = len(pairs)
    metrics.update(goal_probability=prediction['phases']['GOAL']['leader'][goal['bib']],
                   official_outcomes=_scores(prediction, truth['finish'], truth['back_leader']),
                   official_half_lap=_half_lap_report({}, pairs))

    final_laps = prediction['final_lap_times']
    half_laps = prediction['half_lap_times']
    expected_cars = {str(car) for car in roster}
    if (final_laps.keys() != expected_cars or half_laps.keys() != expected_cars
            or any(not isfinite(final_laps[car][summary]) or not final_laps[car][summary] > half_laps[car][summary]
                   for car in expected_cars for summary in ('mean_seconds', 'p10_seconds', 'p90_seconds'))):
        return dict(report, state='HELD_FINAL_LAP_TIMING_INCONSISTENT'), metrics
    report['simulated_final_lap_starts'] = len(final_laps)
    metrics['simulated_final_lap_times'] = final_laps
    return dict(report, state='SCORED_RETROSPECTIVE'), metrics
