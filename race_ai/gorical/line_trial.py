"""Learn a following preference for official directed pairs from reviewed video."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise

from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from . import checkpoint_annotations
from .model import JST, _admit_history, _bounded, _card, _history_digest, _sha
from .official import T15, _entrants, _timely_line_membership, official_model_history_record


SCHEMA = 'GORICAL_REVIEWED_LATE_LINE_FOLLOW_V1'
_REVIEWED_PACKET_DIGESTS = frozenset()
_FIELDS = {'schema', 'reviewed_at', 'observations', 'evidence_sha256'}
_ROW_FIELDS = {'race_id', 'source_original_sha256', 'result_revision_sha256', 'front_car', 'rear_car',
               'observed_at', 'source_sha256', 'observable', 'gap_m', 'nearest_ahead_m', 'choice'}
_DECISIONS = {'STAYED_IN_FOLLOW': 1, 'LEFT_FOLLOW': -1}
MAX_LINE_FOLLOW_SHIFT = .2


@dataclass(frozen=True)
class ObservedFollowingFit:
    card_sha256: str
    history_sha256: str
    evidence_sha256: str
    adjustments: tuple[tuple[int, float], ...]
    opportunities: int


def _target(inputs):
    card, at = _card(inputs.card)
    target = inputs.comparison_args['target']
    proof = inputs.comparison_proof
    lineup = _timely_line_membership(target)
    day, cutoff = checked_day(target['day']), clock(target['cutoff_at'])
    if (lineup is None or card['line_source'] != 'supplied_lines'
            or target['race_id'] != card['race_id'] or cutoff != clock(card['cutoff_at'])
            or not clock(target['source_verified_at']) <= at <= cutoff - T15
            or at.astimezone(JST).date() != day
            or target['line_groups'] != inputs.card['lines'] or _entrants(target) != inputs.card['entrants']
            or checked_sha(proof['normalized_card_sha256']) != target['input_sha256']
            or checked_sha(proof['source_attestation_sha256']) != target['source_attestation_sha256']):
        raise ValueError('GORICAL_LINE_FOLLOW_TARGET_LINKAGE')
    rear_cars = {}
    for group in card['line_hypotheses'][0][0]:
        for front, rear in pairwise(group):
            pair = tuple(card['cars'][car]['rider_id'].removeprefix('official:') for car in (front, rear))
            if pair in lineup[0]:
                rear_cars[pair] = rear
    return card, at, day, rear_cars


def _observation(row, prior, projected, reviewed, at):
    if (type(row) is not dict or row.keys() != _ROW_FIELDS or row['observable'] is not True
            or type(row['choice']) is not str or row['choice'] not in _DECISIONS
            or checked_sha(row['source_sha256']) not in checkpoint_annotations._APPROVED_VIDEO_DERIVATIVES
            or _bounded(row['gap_m'], 7, 11) in (None, 11)
            or _bounded(row['nearest_ahead_m'], 7, row['gap_m']) is None):
        return None
    lineup = _timely_line_membership(prior)
    if lineup is None or not projected or official_model_history_record(prior, at.isoformat()) != projected:
        return None
    pairs, _ = lineup
    ids = {rider['car']: rider['official_registration_id'] for rider in prior['riders']}
    if any(type(row[key]) is not int for key in ('front_car', 'rear_car')):
        return None
    pair = tuple(ids[row[key]] for key in ('front_car', 'rear_car'))
    observed, result = clock(row['observed_at']), clock(prior['result_at'])
    day = checked_day(prior['day'])
    if (pair not in pairs or observed.astimezone(JST).date() != day
            or not clock(prior['cutoff_at']) < observed < result <= reviewed
            or checked_sha(row['source_original_sha256']) != prior['source_original_evidence_sha256']
            or checked_sha(row['result_revision_sha256']) != prior['result_revision_evidence_sha256']):
        return None
    return pair, day, _DECISIONS[row['choice']]


def fit_observed_following(inputs, packet):
    """Use only an independent review of the first non-contested follow opportunity
    between FINAL_BACK and FOURTH_CORNER, linked to the latest admitted result.
    """
    if (type(packet) is not dict or packet.keys() != _FIELDS or packet['schema'] != SCHEMA
            or type(packet['evidence_sha256']) is not str or packet['evidence_sha256'] not in _REVIEWED_PACKET_DIGESTS
            or type(packet['observations']) is not list or len(packet['observations']) > 4096
            or digest({key: value for key, value in packet.items() if key != 'evidence_sha256'})
            != packet['evidence_sha256']):
        return None
    try:
        card, at, target_day, rear_cars = _target(inputs)
        reviewed = clock(packet['reviewed_at'])
        priors = inputs.comparison_args['history_args']['history_records']
        prior_by_race = {row['race_id']: row for row in priors}
        projected = {row['race_id']: row for row in inputs.history}
        history_sha = checked_sha(inputs.comparison_proof['history_snapshot_sha256'])
        if reviewed >= at or len(prior_by_race) != len(priors) or len(projected) != len(inputs.history):
            return None
    except (AttributeError, KeyError, TypeError, ValueError):
        return None

    admitted, conflicts = {}, set()
    for row in packet['observations']:
        try:
            race_id = row['race_id']
            if race_id == card['race_id']:
                continue
            fact = _observation(row, prior_by_race[race_id], projected.get(race_id), reviewed, at)
        except (KeyError, TypeError, ValueError):
            continue
        if fact is not None and fact[0] in rear_cars and fact[1] < target_day:
            key = (race_id, fact[0])
            if admitted.setdefault(key, (row, fact))[0] != row:
                conflicts.add(key)

    by_pair = defaultdict(list)
    for key, (row, (pair, day, decision)) in sorted(admitted.items()):
        if key not in conflicts:
            by_pair[pair].append((day, decision, row))
    adjustments, evidence = {}, []
    for pair, observations in sorted(by_pair.items()):
        if len({day for day, _, _ in observations}) < 3:
            continue
        raw_shift = .35 * sum(choice for _, choice, _ in observations) / (5 + len(observations))
        if raw_shift:
            adjustments[rear_cars[pair]] = max(-MAX_LINE_FOLLOW_SHIFT, min(MAX_LINE_FOLLOW_SHIFT, raw_shift))
            evidence.extend(row for _, _, row in observations)
    if not adjustments:
        return None
    binding = digest(dict(reviewed_packet_sha256=packet['evidence_sha256'], history_snapshot_sha256=history_sha,
                          target_source_sha256=inputs.comparison_proof['source_attestation_sha256'],
                          training=evidence))
    admissions, _ = _admit_history(inputs.history, card['race_id'], at)
    return ObservedFollowingFit(
        _sha(card), _history_digest(admissions), binding, tuple(sorted(adjustments.items())), len(evidence))
