"""Research-only rider matchup residual from authenticated prior official finishes."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from math import fsum, tanh

from research.chatgpt_dt_r1.official_inputs import _history
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from .official import T15, official_history_record, official_race
from .replay import JST


MATCHUP_VERSION = 'gorical-official-matchup-v1'
MATCHUP_SCHEMA = 'RACE_AI_GORICAL_MATCHUP_DISTRIBUTION_V1'
_MIN_PAIR_DAYS = 2
_HALF_LIFE_DAYS = 14
_PRIOR_DAYS = 6
_MAX_ADJUSTMENT = .12


@dataclass(frozen=True)
class _Evidence:
    card_sha256: str
    history_sha256: str
    official_sha256: str
    # (active car A, active car B, weighted signed finishes, weights, day count)
    pairs: tuple[tuple[int, int, float, float, int], ...]


def _projected_digest(history):
    return digest(sorted(history, key=lambda row: row['race_id']))


def _evidence(inputs):
    card, arguments, proof = inputs.card, inputs.comparison_args, inputs.comparison_proof
    at = clock(card['inputs_as_of'])
    if type(arguments) is not dict or type(proof) is not dict:
        raise ValueError('GORICAL_MATCHUP_OFFICIAL_INPUTS_REQUIRED')
    target = arguments['target']
    target_day = checked_day(target['day'])
    cutoff = clock(target['cutoff_at'])
    target_projection = official_race(target, at.isoformat())
    if (at != cutoff - T15 or target_day != cutoff.astimezone(JST).date()
            or clock(card['cutoff_at']) != cutoff or card['race_id'] != target['race_id']
            or card['entrants'] != target_projection['entrants']
            or card.get('lines') != target_projection.get('lines')
            or card.get('scratches') or card.get('line_hypotheses') is not None
            or checked_sha(proof['normalized_card_sha256']) != target['input_sha256']
            or checked_sha(proof['official_origin_sha256']) != target['source_proof']['origin_receipt_sha256']
            or checked_sha(proof['source_attestation_sha256']) != target['source_attestation_sha256']):
        raise ValueError('GORICAL_MATCHUP_TARGET_BINDING')

    support = arguments['history_args']
    rows, verified = _history(support['history_records'], target, at.isoformat(), support['history_verifier'])
    projected = []
    for row in rows:
        checked_sha(row['source_original_evidence_sha256'])
        checked_sha(row['result_revision_evidence_sha256'])
        if (row.get('pre_cutoff_authenticated') is not True
                or clock(row['source_verified_at']) > clock(row['cutoff_at']) - T15):
            raise ValueError('GORICAL_MATCHUP_HISTORY_SOURCE')
        past = official_history_record(row, at.isoformat())
        if past is not None:
            projected.append(past)
    history_sha = _projected_digest(projected)
    if (verified['history_snapshot_sha256'] != proof['history_snapshot_sha256']
            or verified['verification_receipt_sha256'] != proof['history_receipt_sha256']
            or history_sha != _projected_digest(inputs.history)):
        raise ValueError('GORICAL_MATCHUP_HISTORY_BINDING')

    target_cars = {row['rider_id']: row['number'] for row in card['entrants']}
    past_by_pair = defaultdict(lambda: defaultdict(list))
    for past in projected:
        day = checked_day(past['activity_day'])
        ranks = {car: index for index, car in enumerate(past['finish'])}
        roster = sorted((target_cars[row['rider_id']], ranks[row['number']]) for row in past['entrants']
                        if row['rider_id'] in target_cars)
        for (car, rank), (opponent, other_rank) in combinations(roster, 2):
            past_by_pair[car, opponent][day].append(1 if rank < other_rank else -1)

    pairs = []
    for (car, opponent), observations in sorted(past_by_pair.items()):
        if len(observations) < _MIN_PAIR_DAYS:
            continue
        daily = [(.5 ** ((target_day - day).days / _HALF_LIFE_DAYS), sum(votes) / len(votes))
                 for day, votes in sorted(observations.items())]
        pairs.append((car, opponent, fsum(weight * vote for weight, vote in daily),
                      fsum(weight for weight, _ in daily), len(daily)))
    if not pairs:
        return None
    # The existing official receipt commits to the original and all actual
    # result revision identities, even when a correction preserves the order.
    official_sha = digest(dict(rule=MATCHUP_VERSION, source=proof['official_origin_sha256'],
                               snapshot=verified['history_snapshot_sha256'],
                               history_receipt=verified['verification_receipt_sha256'], pairs=pairs))
    return _Evidence(digest(card), history_sha, official_sha, tuple(pairs))


def _matchup_adjustments(evidence, race, history, states):
    if (not isinstance(evidence, _Evidence) or digest(race) != evidence.card_sha256
            or _projected_digest(history) != evidence.history_sha256):
        raise ValueError('GORICAL_MATCHUP_MODEL_BINDING')
    contributions = defaultdict(list)
    for left, right, votes, days_weight, _ in evidence.pairs:
        # Compare the direct pair evidence to the same Champion's pre-race
        # relative ability, with a fixed, symmetric expectation on [-1, 1].
        expected = tanh((states[left]['baseline'] - states[right]['baseline']) / 2)
        residual = (votes - days_weight * expected) / (_PRIOR_DAYS + days_weight)
        adjustment = _MAX_ADJUSTMENT * residual / (2 * (len(states) - 1))
        contributions[left].append(adjustment)
        contributions[right].append(-adjustment)
    return {car: delta for car, values in contributions.items() if (delta := fsum(values)) != 0.}


def predict_matchup_challenger(inputs, *, seed, config=None):
    """Simulate the isolated matchup arm or return the ordinary weak-support law."""
    from .model import predict

    evidence = _evidence(inputs)
    return predict(inputs.card, inputs.history, seed=seed, config=config, _matchup_evidence=evidence)
