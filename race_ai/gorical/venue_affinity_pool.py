"""Pool the fixed retained venue-affinity study from authenticated private shards."""

from collections import Counter, defaultdict
from math import fsum, isfinite
import re

from research.chatgpt_dt_r1.policy import checked_sha, digest

from .replay import _summarize, day_total_interval
from .venue_affinity import _MODES, _RETAINED_PAIRS_SCHEMA, _RETAINED_SHARD_SIZE
from .venue_affinity import MODEL_VERSION, SCHEMA as PRODUCER_SCHEMA, SimulationConfig
from .venue_affinity_split import (
    ARCHIVE_PIN, EVAL_DAYS, EVALUATION_MANIFEST_SHA256, PRELIMINARY_STUDY_SHA256, SCOPE,
    TRAIN_DAYS, TRAINING_MANIFEST_SHA256,
)


SCHEMA = 'GORICAL_RETAINED_VENUE_AFFINITY_POOL_V1'
_DAY_FRAMES = dict(zip(EVAL_DAYS, (41, 69, 34, 53), strict=True))
RETAINED_SHARDS = {(day, index) for day, frame in _DAY_FRAMES.items()
                   for index in range((frame + _RETAINED_SHARD_SIZE - 1) // _RETAINED_SHARD_SIZE)}
_COUNT_FIELDS = {'frame', 'selected', 'source_held', 'geographic_provenance_held', 'result_held', 'scored', 'simulations'}
_GEOGRAPHIC_MODES = tuple(mode for mode in _MODES if mode not in ('current', 'nationwide'))
_HITS = ('hit1', 'hit2', 'hit4', 'hit9', 'hit12')
_RANKS = ('first', 'second', 'third', 'top3_captured')
_BINS = {str(index) for index in range(10)}


def _need(condition, reason):
    if not condition:
        raise ValueError('GORICAL_VENUE_AFFINITY_POOL_' + reason)


def _number(value, low, high):
    return type(value) in (int, float) and isfinite(value) and low <= value <= high


def _score_rows(case):
    modes = case['modes']
    _need(modes.keys() == set(_MODES), 'PAIRED_ARMS')
    starts = set()
    for score in modes.values():
        _need(score.keys() == {'trifecta', 'finish_counts', 'top3_calibration_bins'}, 'SCORE_FIELDS')
        trifecta, ranks, bins = (score[key] for key in ('trifecta', 'finish_counts', 'top3_calibration_bins'))
        _need(trifecta.keys() == {*_HITS, 'log_loss', 'brier', 'confidence'} and ranks.keys() == set(_RANKS), 'SCORE_FIELDS')
        hits = [trifecta[key] for key in _HITS]
        _need(all(type(hit) is int and hit in (0, 1) for hit in hits) and hits == sorted(hits)
              and _number(trifecta['log_loss'], 0, float('inf')) and _number(trifecta['brier'], -1e-12, 2.)
              and _number(trifecta['confidence'], 0., 1.)
              and all(type(ranks[key]) is int and 0 <= ranks[key] <= cap
                      for key, cap in zip(_RANKS, (1, 1, 1, 3), strict=True)), 'RACE_METRICS')
        _need(bins and bins.keys() <= _BINS, 'CALIBRATION_BINS')
        count = 0
        for bucket in bins.values():
            _need(bucket.keys() == {'count', 'residual_sum', 'squared_error_sum'}, 'CALIBRATION_BINS')
            size, residual, squared = (bucket[key] for key in ('count', 'residual_sum', 'squared_error_sum'))
            _need(type(size) is int and 1 <= size <= 9 and _number(residual, -size, size)
                  and _number(squared, 0., size) and residual ** 2 <= size * squared + 1e-12, 'CALIBRATION_BINS')
            count += size
        _need(3 <= count <= 9, 'CALIBRATION_STARTS')
        starts.add(count)
    _need(len(starts) == 1, 'PAIRED_STARTS')
    return modes


def _packet_counts(report, day, frame):
    counts = report['counts']
    shard = report['retained_shard']
    index = shard['index']
    shards = (frame + _RETAINED_SHARD_SIZE - 1) // _RETAINED_SHARD_SIZE
    _need(shard.keys() == {'index', 'size', 'total_shards', 'selected_originals_sha256'}
          and type(index) is int and 0 <= index < shards and type(shard['size']) is int
          and shard['size'] == _RETAINED_SHARD_SIZE and type(shard['total_shards']) is int
          and shard['total_shards'] == shards, 'SHARD')
    selected = min(_RETAINED_SHARD_SIZE, frame - index * _RETAINED_SHARD_SIZE)
    _need(counts.keys() == _COUNT_FIELDS and all(type(value) is int and value >= 0 for value in counts.values())
          and counts['frame'] == frame and counts['selected'] == selected, 'COUNTS')
    predicted = counts['scored'] + counts['result_held']
    _need(predicted + counts['source_held'] + counts['geographic_provenance_held'] == selected
          and predicted <= counts['simulations'] <= len(_MODES) * predicted, 'COUNTS')
    return (day, index), counts


def _check_packet(packet, pins):
    report, paired = packet['report'], packet['retained_paired_scores']
    day = report['day']
    _need(day in _DAY_FRAMES and report['schema'] == PRODUCER_SCHEMA and report['archive_commit'] == ARCHIVE_PIN
          and report['scope'] == SCOPE and report['sample_registration_sha256'] == digest(pins)
          and report['modes'] == list(_MODES) and report['model_version'] == MODEL_VERSION
          and report['trials'] == SimulationConfig().trials and report['history_days'] == 14
          and report['history_policy'] == 'FIXED_PRE_EVALUATION_OFFICIAL_RESULTS_BY_ORIGINAL_T15'
          and report['production_model_changed'] is False, 'REPORT_SCOPE')
    sample = report['retained_sample']
    _need(sample == dict(pins, day=day, fit_first_day=TRAIN_DAYS[0], fit_last_day=TRAIN_DAYS[-1],
                         fit_result_revisions_strictly_before='2026-12-02T00:00:00+09:00',
                         training_index_candidates=277, evaluation_original_candidates=_DAY_FRAMES,
                         selected_originals_sha256=checked_sha(sample['selected_originals_sha256']),
                         independent_future_races=0), 'SAMPLE_SCOPE')
    checked_sha(report['frozen_forecasts_sha256'])
    key, counts = _packet_counts(report, day, _DAY_FRAMES[day])
    fallback = report['nationwide_fallback_races']
    _need(fallback.keys() == set(_GEOGRAPHIC_MODES)
          and all(type(value) is int and 0 <= value <= counts['scored'] for value in fallback.values()), 'FALLBACK_COUNTS')
    _need(paired.keys() == {'schema', 'day', 'selected_originals', 'cases'}
          and paired['schema'] == _RETAINED_PAIRS_SCHEMA and paired['day'] == day, 'PRIVATE_SCOPE')
    selected, cases = paired['selected_originals'], paired['cases']
    _need(type(selected) is list and len(selected) == counts['selected'] and type(cases) is list
          and len(cases) == counts['scored'], 'PRIVATE_COUNTS')
    _need(all(type(row) is list and len(row) == 2 and type(row[0]) is str
              and re.fullmatch(day.replace('-', '') + r'[0-9]{2}(?:0[1-9]|1[0-2])', row[0])
              and checked_sha(row[1]) == row[1] for row in selected), 'SELECTION')
    originals = [row[0] for row in selected]
    _need(originals == sorted(set(originals)) and digest(selected) == report['retained_shard']['selected_originals_sha256'],
          'SELECTION_HASH')
    scored, outcomes = [], []
    for case in cases:
        _need(case.keys() == {'race_id', 'result_revision_sha256', 'modes'}, 'CASE_FIELDS')
        outcomes.append([case['race_id'], checked_sha(case['result_revision_sha256'])])
        scored.append(_score_rows(case))
    ids = [row[0] for row in outcomes]
    scored_ids = set(ids)
    _need(ids == [race_id for race_id in originals if race_id in scored_ids]
          and digest(outcomes) == report['official_outcomes_sha256'], 'OUTCOME_HASH')
    if counts['scored'] >= 5:
        expected = {mode: _summarize([row[mode]['trifecta'] for row in scored]) for mode in _MODES}
        _need(report.get('trifecta') == expected, 'REPORTED_TRIFECTA')
    else:
        _need('trifecta' not in report, 'REPORTED_TRIFECTA')
    return key, selected, scored, counts, fallback, sample['selected_originals_sha256'], digest(report)


def _pooled_scores(rows):
    bins = defaultdict(list)
    for row in rows:
        for bin_id, bucket in row['top3_calibration_bins'].items():
            bins[bin_id].append(bucket)
    starts = sum(bucket['count'] for group in bins.values() for bucket in group)
    return dict(trifecta=_summarize([row['trifecta'] for row in rows]),
                finish_counts={key: sum(row['finish_counts'][key] for row in rows) for key in _RANKS},
                top3_rider_starts=starts,
                top3_brier=fsum(bucket['squared_error_sum'] for group in bins.values() for bucket in group) / starts,
                top3_ece_10_equal_width=fsum(abs(fsum(bucket['residual_sum'] for bucket in group))
                                            for group in bins.values()) / starts)


def _paired_hit1(days_by_mode, reference, challengers):
    by_arm = {}
    for mode in challengers:
        differences = {day: [row[mode]['trifecta']['hit1'] - row[reference]['trifecta']['hit1'] for row in rows]
                       for day, rows in days_by_mode.items() if rows}
        by_day = {day: (sum(values), len(values)) for day, values in differences.items()}
        gains = sum(values.count(1) for values in differences.values())
        losses = sum(values.count(-1) for values in differences.values())
        by_arm[mode] = dict(gains=gains, losses=losses, delta_ci95_by_jst_day=day_total_interval(by_day))
    return by_arm


def pool_retained_venue_affinity(packets):
    """Accept only complete same-release packets authenticated by the protected caller."""
    pins = dict(scope=SCOPE, archive_commit=ARCHIVE_PIN, training_manifest_sha256=TRAINING_MANIFEST_SHA256,
                evaluation_manifest_sha256=EVALUATION_MANIFEST_SHA256, preliminary_study_sha256=PRELIMINARY_STUDY_SHA256)
    shards = {}
    try:
        for packet in packets:
            key, *checked = _check_packet(packet, pins)
            _need(key in RETAINED_SHARDS and key not in shards, 'DUPLICATE_SHARD')
            shards[key] = checked
    except (AttributeError, IndexError, KeyError, OverflowError, TypeError):
        raise ValueError('GORICAL_VENUE_AFFINITY_POOL_PACKET_SHAPE') from None
    _need(shards.keys() == RETAINED_SHARDS, 'INCOMPLETE_SHARDS')

    days = {day: Counter(frame=_DAY_FRAMES[day]) for day in EVAL_DAYS}
    originals, day_hashes = defaultdict(list), defaultdict(set)
    mode_rows, day_rows, report_hashes, fallback = defaultdict(list), defaultdict(list), [], Counter()
    for key in sorted(shards):
        day, _ = key
        selected, rows, counts, fallback_counts, day_hash, report_hash = shards[key]
        originals[day].extend(selected)
        day_hashes[day].add(day_hash)
        days[day].update({field: value for field, value in counts.items() if field != 'frame'})
        fallback.update(fallback_counts)
        day_rows[day].extend(rows)
        for row in rows:
            for mode in _MODES:
                mode_rows[mode].append(row[mode])
        report_hashes.append(report_hash)
    for day, rows in originals.items():
        ids = [row[0] for row in rows]
        _need(ids == sorted(set(ids)) and day_hashes[day] == {digest(rows)}, 'DAY_ORIGINALS')
    _need(digest(originals) == EVALUATION_MANIFEST_SHA256, 'EVALUATION_MANIFEST')
    counts = {field: sum(day_counts[field] for day_counts in days.values()) for field in _COUNT_FIELDS}
    report = dict(schema=SCHEMA, **pins, sample_registration_sha256=digest(pins),
                  packet_reports_sha256=digest(report_hashes), counts=counts,
                  by_day={day: dict(counts) for day, counts in days.items()},
                  paired_days=sum(counts['scored'] > 0 for counts in days.values()),
                  nationwide_fallback_races=dict(fallback),
                  independent_future_races=0, production_model_changed=False)
    if counts['scored'] >= 5:
        report['metrics'] = {mode: _pooled_scores(mode_rows[mode]) for mode in _MODES}
        report['hit1_vs_current'] = _paired_hit1(day_rows, 'current', ('nationwide', *_GEOGRAPHIC_MODES))
        report['hit1_vs_nationwide'] = _paired_hit1(day_rows, 'nationwide', _GEOGRAPHIC_MODES)
    return dict(report, evidence_sha256=digest(report))
