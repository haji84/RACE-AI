"""Fit and validate exact-point public shortlist confidence on earlier dates."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from statistics import NormalDist
import re

from . import keirin_calibrated_selection as calibration
from .keirin_nationwide_auto_generator import VENUE, when
from .keirin_nationwide_forecast_view import JST
from .keirin_offer_points import STANDARD_CAP, UPSET_CAP
from .keirin_paired_measurement import _wilson


SCHEMA = 'RACE_AI_KEIRIN_PUBLIC_SHORTLIST_CONFIDENCE_V1'
MODEL_SCHEMA = 'RACE_AI_KEIRIN_PUBLIC_MODEL_CONFIDENCE_V1'
LANES = ('official', 'reference', 'racecard')
ARMS = ('A', 'B')
MODEL_LANES = ('official', 'official-market', 'reference', 'racecard',
               'racecard-forecasts', 'dt-r1-public-ranked-mass-v1',
               'gorione-public-ranked-mass-v1', 'gorione-public-odds-capped-v2')
MODEL_ARMS = ('a', 'b', 'dt-r1', 'gorione')
MIN_FIT_RACES, MIN_FIT_DAYS = 20, 3
Z95 = NormalDist().inv_cdf(.975)


@dataclass(frozen=True)
class ShortlistObservation:
    """A genuine frozen shortlist and its separately admitted settled hit."""

    lane: str
    arm: str
    race_id: str
    points: int
    forecast_at: str
    cutoff_at: str
    result_at: str
    hit: bool


def _summary(rows):
    return dict(n=len(rows), hits=sum(row.hit for row in rows),
                days=len({row.race_id[:8] for row in rows}))


def _evaluate(series, fit, validation, *, fit_end, assessment):
    row = dict(fit=_summary(fit), validation=_summary(validation),
               state='HOLD_CALIBRATION_FIT_INSUFFICIENT', probability=None, grade=None,
               ci95=_wilson(sum(item.hit for item in validation), len(validation), Z95))
    if row['fit']['n'] < MIN_FIT_RACES or row['fit']['days'] < MIN_FIT_DAYS:
        return row
    # A single constant per model lane, arm and point count. Fit frequencies
    # are unsmoothed and published only after the separate validation gate.
    frequency = row['fit']['hits'] / row['fit']['n']
    evidence = calibration.calibration_evidence(
        (calibration.CalibrationObservation(item.race_id, item.forecast_at, item.result_at,
                                            frequency, item.hit, cutoff_at=item.cutoff_at)
         for item in validation), series=series, trained_through=fit_end.isoformat())
    outcome = calibration.grade_confidence(frequency, series=series, at=assessment, evidence=evidence)
    row.update(state=outcome['status'], grade=outcome['grade'],
               probability=frequency if outcome['status'] == 'GRADED' else None)
    return row


def _window(day, assessed_at):
    target = date.fromisoformat(day)
    assessment = when(assessed_at)
    if day != target.isoformat() or assessment.astimezone(JST).date() < target:
        raise ValueError('PUBLIC_CONFIDENCE_TARGET_DAY')
    fit_start, fit_last, validation_start, validation_last = (
        target - timedelta(days=offset) for offset in (10, 4, 3, 1))
    fit_end = datetime.combine(validation_start, time.min, JST)
    validation_end = min(assessment, datetime.combine(target, time.min, JST))
    return fit_start, fit_last, validation_start, validation_last, fit_end, validation_end


def _collect(pairs, groups, *, window):
    fit_start, fit_last, validation_start, validation_last, fit_end, validation_end = window
    fitting, verifying = defaultdict(list), defaultdict(list)
    seen = set()
    for key, item in pairs:
        if (not isinstance(item, ShortlistObservation) or type(item.hit) is not bool or
                type(item.race_id) is not str or not VENUE.fullmatch(item.race_id) or
                not 1 <= int(item.race_id[-2:]) <= 12):
            raise ValueError('PUBLIC_CONFIDENCE_OBSERVATION')
        forecast, cutoff, result = map(when, (item.forecast_at, item.cutoff_at, item.result_at))
        race_day = cutoff.astimezone(JST).date()
        if race_day.strftime('%Y%m%d') != item.race_id[:8]:
            raise ValueError('PUBLIC_CONFIDENCE_RACE_DAY')
        identity = key, item.race_id
        if identity in seen:
            raise ValueError('PUBLIC_CONFIDENCE_DUPLICATE')
        seen.add(identity)
        if not fit_start <= race_day <= validation_last:
            continue
        groups.add(key)
        if not forecast < cutoff < result:
            continue
        if race_day <= fit_last and result < min(fit_end, validation_end):
            fitting[key].append(item)
        elif race_day >= validation_start and fit_end < forecast and result < validation_end:
            verifying[key].append(item)
    return fitting, verifying


def _legacy_key(item):
    if (not isinstance(item, ShortlistObservation) or item.lane not in LANES or item.arm not in ARMS or
            type(item.points) is not int or not 1 <= item.points <= STANDARD_CAP):
        raise ValueError('PUBLIC_CONFIDENCE_OBSERVATION')
    return item.lane, item.arm, item.points


def _valid_model_series(series):
    lane, arm, market, points, revision = series
    return (lane in MODEL_LANES and arm in MODEL_ARMS and market in ('3t', '2t') and
            type(points) is int and 1 <= points <= (12 if market == '3t' else 2) and
            type(revision) is str and (not revision or re.fullmatch(r'[0-9a-f]{64}', revision)))


def build_models(observations, *, day, assessed_at, target_groups):
    """Use the published model version, selection policy, market and exact point count."""
    window = _window(day, assessed_at)
    targets = set(target_groups)
    if not all(_valid_model_series(series) for series in targets):
        raise ValueError('MODEL_CONFIDENCE_SERIES')
    pairs = [(series, item) for series, item in observations if series in targets]
    if any(not isinstance(item, ShortlistObservation) or item.points != series[3] or
           item.lane != series[0] or item.arm.lower() != series[1] for series, item in pairs):
        raise ValueError('MODEL_CONFIDENCE_OBSERVATION_SERIES')
    fitting, verifying = _collect(pairs, set(targets), window=window)
    rows = []
    for series in sorted(targets):
        grade = _evaluate('/'.join(map(str, series)), fitting[series], verifying[series],
                          fit_end=window[4], assessment=assessed_at)
        if not series[4]:
            grade.update(state='HOLD_CALIBRATION_MODEL_PROVENANCE', probability=None, grade=None)
        rows.append(dict(series=list(series), **grade))
    return dict(schema=MODEL_SCHEMA, day=day, assessed_at=assessed_at,
                training_window=[value.isoformat() for value in window[:2]],
                validation_window=[value.isoformat() for value in window[2:4]], rows=rows)


def build(observations, *, day, assessed_at, archive_commit, target_groups=()):
    """Group admitted hit observations without importing outcomes or forecasts.

    The fitting dates are target minus 10 through minus 4 in JST. Fitting
    results precede validation midnight. Validation uses only forecasts after
    that boundary and outcomes available strictly before the target day and
    assessment. Race grouping follows the official or reference cutoff date,
    including a shortlist captured the previous evening. A target group with
    no eligible observations still receives an explicit hold. The official
    display can offer more points than the historical replay admits. Those
    groups remain visible as holds without borrowing narrower observations.
    """
    if not re.fullmatch(r'[0-9a-f]{40}', archive_commit):
        raise ValueError('PUBLIC_CONFIDENCE_TARGET_OR_ARCHIVE_PIN')
    window = _window(day, assessed_at)
    fit_start, fit_last, validation_start, validation_last, fit_end, _ = window
    groups = set(target_groups)
    if any(lane not in LANES or arm not in ARMS or type(points) is not int
           or not 1 <= points <= (UPSET_CAP if lane == 'official' else STANDARD_CAP)
           for lane, arm, points in groups):
        raise ValueError('PUBLIC_CONFIDENCE_TARGET_GROUP')
    fitting, verifying = _collect(((_legacy_key(item), item) for item in observations), groups, window=window)
    return dict(schema=SCHEMA, day=day, assessed_at=assessed_at, archive_commit=archive_commit,
                training_window=[fit_start.isoformat(), fit_last.isoformat()],
                validation_window=[validation_start.isoformat(), validation_last.isoformat()],
                rows=[dict(lane=lane, arm=arm, points=points, **_evaluate(f'{lane}/{arm}/trifecta/{points}',
                          fitting[lane, arm, points], verifying[lane, arm, points], fit_end=fit_end,
                          assessment=assessed_at)) for lane, arm, points in sorted(groups)])
