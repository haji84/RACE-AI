"""Offline, causal intake for independently reviewed replay movement.

The caller supplies a trusted recording-free source decision digest. Numeric
samples and provider result marks alone are never visual movement labels.
"""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from math import isfinite
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from race_ai.keirin_secondary_result_consensus import check_race_url
from . import gorione, official_back_residual
from .policy import checked_day, clock, digest, validate_forecast


JST = ZoneInfo('Asia/Tokyo')
GORIONE_TEST_END = '2026-11-22'
DIGEST = re.compile(r'[a-f0-9]{64}')
RACE = re.compile(r'[0-9]{8}-[0-9]{2}-(?:0[1-9]|1[0-2])')
REGISTRATION = re.compile(r'[0-9]{6}')


def _need(condition, code):
    if not condition:
        raise ValueError('GORIONE_MOVEMENT_' + code)


def _pinned(path, expected):
    _need(not path.is_symlink() and path.is_file() and DIGEST.fullmatch(expected), 'RECEIPT_PATH_OR_PIN')
    raw = path.read_bytes()
    _need(sha256(raw).hexdigest() == expected, 'RECEIPT_SHA')
    return json.loads(raw)


@dataclass(frozen=True, slots=True)
class ReviewedBackToCorner:
    race_id: str
    day: date
    reviewed_at: str
    registration: str
    held_to_corner: bool
    review_sha256: str


def read_review(path, state, *, decision_sha256):
    """Verify the same result, identity and independently reviewed phase witnesses as the earlier study."""
    review = _pinned(path, path.stem)
    race = review['race_id']
    day = checked_day(review['race_date'])
    url = review['winticket_result_page']
    at = clock(review['observed_at'])
    witness = review.get('independent_visual_readback')
    _need(isinstance(witness, str) and bool(witness.strip()) and
          review.get('source_media_retained') is False and
          review.get('availability') == 'retrospective_after_event', 'REVIEW_UNCONFIRMED')
    _need(RACE.fullmatch(race) and day == date.fromisoformat(race[:8]) and
          urlsplit(url).netloc == 'www.winticket.jp' and urlsplit(url).scheme == 'https' and
          review['authorization_receipt_sha256'] == decision_sha256, 'REVIEW_SCOPE')
    key = race.replace('-', '')
    other = urlsplit(review['other_result_page'])
    _need(other.query in ('', 'pageType=result', 'pageType=showResult'), 'REVIEW_OTHER_RESULT')
    check_race_url(provider='Kdreams', url=other._replace(query='').geturl(), race_id=key)
    replay = _pinned(state / 'replay-analysis' / f'{race}.json', review['numeric_replay_sha256'])
    result = _pinned(state / 'observed-results' / f'{race}.json', review['winticket_result_receipt_sha256'])
    _need(replay['schema'] == 'KEIRIN_REPLAY_NUMERIC_REVIEW_V1' and result['schema'] == 'KEIRIN_WINTICKET_SETTLED_RIDERS_V1'
          and replay['status'] == 'NEEDS_INDEPENDENT_REVIEW' and result['status'] == 'RESULT_OBSERVED'
          and replay['source_media_saved'] is False and replay['eligible_for_training'] is False
          and replay['race_id'] == result['race_id'] == race and replay['source_ref'] == result['source_url'] == url
          and replay['decision_sha256'] == result['decision_sha256'] == decision_sha256, 'RESULT_MISMATCH')
    _need(at >= max(clock(replay['observed_at_utc']), clock(result['observed_at'])) and
          day <= at.astimezone(JST).date(), 'REVIEW_CLOCK')
    riders = result['riders']
    n = len(riders)
    _need(3 <= n <= 9 and n == review['field_size'] and all(r['status'] == 'finished' for r in riders)
          and {r['finish_rank'] for r in riders} == set(range(1, n + 1))
          and len({r['car'] for r in riders}) == n and len({r['registration'] for r in riders}) == n, 'RESULT_MISMATCH')
    order = [r['car'] for r in sorted(riders, key=lambda r: r['finish_rank'])]
    back, corner = review['visual_back_car'], review['visual_fourth_corner_car']
    registration = next((r['registration'] for r in riders if r['car'] == back), None)
    _need(order == review['result_order'] and type(back) is int and type(corner) is int and corner in order and
          back == review['published_back_car'] == result['recorded_b'] and isinstance(registration, str) and
          REGISTRATION.fullmatch(registration) and registration != '000000' and
          registration == review['registration_no'], 'RESULT_MISMATCH')
    windows = (*review['back_range_s'], *review['fourth_corner_range_s'])
    _need(len(windows) == 4 and all(type(x) in (int, float) and isfinite(x) for x in windows), 'PHASE_WINDOW')
    start, end, bend_start, bend_end = windows
    _need(0 < start <= end < bend_start <= bend_end < replay['duration_ms'] / 1000, 'PHASE_WINDOW')
    return ReviewedBackToCorner(key, day, review['observed_at'], registration, back == corner, path.stem)


def split_plan(train_start, calibration_start, evaluation_start):
    """Keep the original GORIONE holdout out of any movement candidate's fit."""
    first, tune, test = map(checked_day, (train_start, calibration_start, evaluation_start))
    _need(checked_day(GORIONE_TEST_END) < first < tune < test, 'WINDOW_OVERLAP')
    return first.isoformat(), tune.isoformat(), test.isoformat()


def prior_rider_form(labels, as_of, registrations):
    """Only expose reviewed prior-day evidence available before an input clock."""
    at = clock(as_of)
    day = at.astimezone(JST).date()
    counts = defaultdict(Counter)
    wanted = set(registrations)
    seen = set()
    for label in labels:
        _need(label.race_id not in seen, 'DUPLICATE_RACE')
        seen.add(label.race_id)
        if label.registration in wanted and label.day < day and clock(label.reviewed_at) < at:
            counts[label.registration].update(starts=1, retained=int(label.held_to_corner))
    return {registration: (values['starts'], values['retained']) for registration, values in counts.items()}



def movement_features(forecast, registrations, labels):
    """Bind observed registration history to the frozen model's current car numbers."""
    frozen = validate_forecast(forecast)
    _need(frozen['model_id'] == gorione.MODEL and frozen['model_sha256'] == gorione.MODEL_SHA and
          frozen['cohort'] == 'prospective', 'FROZEN_GORIONE_REQUIRED')
    at = clock(frozen['inputs_as_of'])
    _need(at <= clock(frozen['prediction_at']) and
          set(registrations) == set(frozen['starters']) and
          len(set(registrations.values())) == len(registrations) and
          all(type(value) is str and REGISTRATION.fullmatch(value) and value != '000000'
              for value in registrations.values()), 'FROZEN_ROSTER')
    prior = prior_rider_form(labels, frozen['inputs_as_of'], registrations.values())
    features = {}
    for car, registration in registrations.items():
        starts, retained = prior.get(registration, (0, 0))
        features[car] = (retained - starts / 2) / (starts + 3)
    return frozen, features


def fit_candidate(cases, labels, *, train_start, calibration_start, evaluation_start):
    """Fit one private challenger coefficient using a frozen GORIONE control.

    Cases and outcomes arrive from independent official readback. This method
    never reads evaluation outcomes, promotes weights or substitutes a forecast.
    """
    first, tune, test = split_plan(train_start, calibration_start, evaluation_start)
    labels = tuple(labels)
    training, pins = [], []
    for forecast, registrations, outcome in cases:
        _need(first <= forecast['day'] < tune, 'FIT_DAY')
        row, features = movement_features(forecast, registrations, labels)
        evidence = outcome['probability_evidence']
        outcome_at = clock(evidence['result_at'])
        _need(outcome['race_id'] == row['race_id'] and outcome['day'] == row['day'] and
              outcome['result_status'] == 'VERIFIED_NORMAL' and DIGEST.fullmatch(evidence['cipher_sha256']) and
              clock(row['cutoff_at']) < outcome_at and outcome_at.astimezone(JST).date() < checked_day(tune),
              'FIT_OUTCOME')
        training.append(dict(day=row['day'], race_id=row['race_id'], winner=outcome['top3'][0],
                             joint={tuple(item['cars']): item['probability'] for item in row['trifectas']},
                             features=features))
        pins.append((row['race_id'], digest(row), evidence['cipher_sha256'], evidence['result_at']))
    coefficient = official_back_residual.fit_numeric_coefficient(training, before=tune)
    return dict(schema='GORIONE_REVIEWED_MOVEMENT_RESIDUAL_V1',
                base_model_sha256=gorione.MODEL_SHA, coefficient=coefficient,
                training_start=first, calibration_start=tune, evaluation_start=test,
                training_rows=len(training), input_sha256=digest(dict(frozen_case_pins=sorted(pins),
                    movement_review_pins=sorted(label.review_sha256 for label in labels),
                    cases=sorted((row['race_id'], row['winner'], sorted(row['features'].items())) for row in training))),
                production_promoted=False)


def project_candidate(forecast, registrations, labels, candidate):
    """Produce the independent challenger law without accessing a target outcome."""
    _need(candidate['schema'] == 'GORIONE_REVIEWED_MOVEMENT_RESIDUAL_V1' and
          candidate['base_model_sha256'] == gorione.MODEL_SHA and
          candidate['calibration_start'] <= forecast['day'], 'CANDIDATE_SCOPE')
    row, features = movement_features(forecast, registrations, labels)
    joint = {tuple(item['cars']): item['probability'] for item in row['trifectas']}
    return official_back_residual.adjust_numeric_joint(joint, features, candidate['coefficient'])


def audit(state, review_dir, decision_sha256, train_start, calibration_start, evaluation_start):
    """Measure eligible labels; raw numeric observations are counted but never ingested."""
    windows = split_plan(train_start, calibration_start, evaluation_start)
    first, tune, test = map(checked_day, windows)
    statuses = Counter()
    for path in (state / 'replay-analysis').glob('*.json'):
        if RACE.fullmatch(path.stem) and first <= date.fromisoformat(path.stem[:8]) < tune:
            statuses[json.loads(path.read_bytes())['status']] += 1
    eligible = set()
    out_of_window = 0
    for path in sorted(review_dir.glob('*.json')):
        review = _pinned(path, path.stem)
        if not first <= checked_day(review['race_date']) < tune:
            out_of_window += 1
            continue
        label = read_review(path, state, decision_sha256=decision_sha256)
        _need(label.race_id not in eligible, 'DUPLICATE_RACE')
        if clock(label.reviewed_at).astimezone(JST).date() >= test:
            continue
        eligible.add(label.race_id)
    return dict(status='VERIFIED_MOVEMENT_AVAILABLE' if eligible else 'HOLD_NO_VERIFIED_MOVEMENT',
                training_start=windows[0], calibration_start=windows[1], evaluation_start=windows[2],
                replay_statuses=dict(statuses), admitted_labels=len(eligible),
                out_of_window_reviews=out_of_window, fit_started=False, production_promoted=False)


def main():
    parser = ArgumentParser(description=__doc__)
    for name in ('state', 'review-dir'):
        parser.add_argument('--' + name, type=Path, required=True)
    for name in ('decision-sha256', 'train-start', 'calibration-start', 'evaluation-start'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    _need(DIGEST.fullmatch(args.decision_sha256), 'RECEIPT_PATH_OR_PIN')
    print(json.dumps(audit(args.state, args.review_dir, args.decision_sha256, args.train_start,
                           args.calibration_start, args.evaluation_start), sort_keys=True))


if __name__ == '__main__':
    main()
