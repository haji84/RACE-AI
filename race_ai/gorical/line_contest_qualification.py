"""Evaluate the registered contest challenger on paired, authenticated outcomes."""

from sys import float_info

from research.chatgpt_dt_r1.policy import checked_day

from .line_contest_study import REGISTRATION
from .replay import _summarize, paired_day_interval


_INVALID = 'GORICAL_LINE_CONTEST_INVALID_PAIRED_RESULTS'
_HITS = ('hit1', 'hit4')
_METRICS = {'log_loss': float_info.max, 'brier': 2, 'confidence': 1}
_FIELDS = set(_HITS) | _METRICS.keys()


def _score(row):
    if not isinstance(row, dict) or not _FIELDS <= row.keys():
        raise ValueError(_INVALID)
    if (any(type(row[key]) is not int or row[key] not in (0, 1) for key in _HITS)
            or row['hit1'] > row['hit4']
            or any(type(row[key]) not in (float, int) or not 0 <= row[key] <= maximum
                   for key, maximum in _METRICS.items())):
        raise ValueError(_INVALID)
    return {key: row[key] for key in (*_HITS, *_METRICS)}


def _qualified(report):
    reasons = []
    if report['paired_races'] < REGISTRATION['minimum_paired_races']:
        reasons.append('INSUFFICIENT_PAIRED_RACES')
    if report['paired_days'] < REGISTRATION['minimum_paired_days']:
        reasons.append('INSUFFICIENT_PAIRED_JST_DAYS')
    if reasons:
        return 'HOLD_INSUFFICIENT_PAIRED_RESULTS', reasons

    low, high = report['candidate_minus_control_hit1_ci95']
    if high < 0:
        return 'REJECTED_HIT1', ['HIT1_INTERVAL_BELOW_ZERO']
    if low <= 0:
        return 'HOLD_UNCERTAIN_HIT1', ['HIT1_INTERVAL_INCLUDES_ZERO']

    baseline, challenger = report['baseline'], report['challenger']
    for regressed, reason in (
        (challenger['hit4'] < baseline['hit4'], 'TOP4_REGRESSION'),
        (challenger['log_loss'] > baseline['log_loss'], 'LOG_LOSS_REGRESSION'),
        (challenger['brier'] > baseline['brier'], 'BRIER_REGRESSION'),
        (challenger['ece_10_equal_width'] > baseline['ece_10_equal_width'], 'CALIBRATION_REGRESSION'),
    ):
        if regressed:
            reasons.append(reason)
    return ('REJECTED_GUARDRAIL' if reasons else 'ELIGIBLE_FOR_REVIEW'), reasons


def evaluate_contest_pairs(by_day):
    """Evaluate baseline/challenger trifecta score pairs on their common JST days."""
    if not isinstance(by_day, dict):
        raise ValueError(_INVALID)
    matched = {}
    for day, pairs in by_day.items():
        checked_day(day)
        if type(pairs) not in (list, tuple):
            raise ValueError(_INVALID)
        rows = []
        for pair in pairs:
            if type(pair) not in (tuple, list) or len(pair) != 2:
                raise ValueError(_INVALID)
            rows.append((_score(pair[0]), _score(pair[1])))
        if rows:
            matched[day] = rows

    pairs = [pair for rows in matched.values() for pair in rows]
    report = dict(
        paired_races=len(pairs),
        paired_days=len(matched),
        baseline=_summarize([baseline for baseline, _ in pairs]) if pairs else {},
        challenger=_summarize([challenger for _, challenger in pairs]) if pairs else {},
        candidate_minus_control_hit1_ci95=paired_day_interval({
            day: [(challenger['hit1'], baseline['hit1']) for baseline, challenger in rows]
            for day, rows in matched.items()
        }),
    )
    report['state'], report['reasons'] = _qualified(report)
    return report
