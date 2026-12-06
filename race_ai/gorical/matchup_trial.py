"""Research-only rider matchup residual from authenticated prior official finishes."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from math import fsum, tanh

from research.chatgpt_dt_r1.official_inputs import _history
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from .official import T15, official_model_history_record, official_race
from .replay import JST


MATCHUP_VERSION = 'gorical-official-matchup-v1'
COMMON_OPPONENT_VERSION = 'gorical-official-common-opponent-matchup-v1'
MATCHUP_SCHEMA = 'RACE_AI_GORICAL_MATCHUP_DISTRIBUTION_V1'
PROSPECTIVE_SCHEMA = 'GORICAL_MATCHUP_SHADOW_TRIAL_V1'
_PROSPECTIVE_INVALID = 'GORICAL_PROSPECTIVE_MATCHUP_INVALID'
_MIN_PAIR_DAYS = 2
_HALF_LIFE_DAYS = 14
_PRIOR_DAYS = 6
_MAX_ADJUSTMENT = .12
_MAX_INDIRECT_ADJUSTMENT = .06


@dataclass(frozen=True)
class _Evidence:
    card_sha256: str
    history_sha256: str
    official_sha256: str
    # (active car A, active car B, weighted signed finishes, weights, day count)
    pairs: tuple[tuple[int, int, float, float, int], ...]
    common_opponent_links: int = 0

    @property
    def model_version(self):
        return COMMON_OPPONENT_VERSION if self.common_opponent_links else MATCHUP_VERSION


def _projected_digest(history):
    return digest(sorted(history, key=lambda row: row['race_id']))


def _weighted_outcomes(observations, target_day):
    daily = [(.5 ** ((target_day - day).days / _HALF_LIFE_DAYS), sum(votes) / len(votes))
             for day, votes in sorted(observations.items())]
    return (fsum(weight * vote for weight, vote in daily),
            fsum(weight for weight, _ in daily), len(daily))


def _common_opponent_pairs(projected, target_cars, target_day):
    observations = defaultdict(lambda: defaultdict(list))
    direct_days = defaultdict(set)
    for past in projected:
        day = checked_day(past['activity_day'])
        ranks = {car: index for index, car in enumerate(past['finish'])}
        known = [(row['rider_id'], ranks[row['number']]) for row in past['entrants']]
        active = sorted((target_cars[rider], rank) for rider, rank in known if rider in target_cars)
        others = [(rider, rank) for rider, rank in known if rider not in target_cars]
        for (car, _), (opponent, _) in combinations(active, 2):
            direct_days[car, opponent].add(day)
        for car, rank in active:
            for opponent, other_rank in others:
                observations[car, opponent][day].append(1 if rank < other_rank else -1)

    by_car = defaultdict(dict)
    for (car, opponent), outcomes in observations.items():
        if len(outcomes) >= _MIN_PAIR_DAYS:
            by_car[car][opponent] = _weighted_outcomes(outcomes, target_day)

    pairs, link_count = [], 0
    for left, right in combinations(sorted(by_car), 2):
        if len(direct_days[left, right]) >= _MIN_PAIR_DAYS:
            continue
        common = sorted(by_car[left].keys() & by_car[right].keys())
        if not common:
            continue
        contrasts = []
        for opponent in common:
            left_wins, left_weight, left_days = by_car[left][opponent]
            right_wins, right_weight, right_days = by_car[right][opponent]
            if not left_weight or not right_weight:
                continue
            difference = (left_wins / left_weight - right_wins / right_weight) / 2
            contrasts.append((difference, min(left_weight, right_weight), min(left_days, right_days)))
        if not contrasts:
            continue
        link_count += len(contrasts)
        # The same races can support several common opponents. Their mean
        # weight avoids treating those correlated comparisons as extra days.
        pairs.append((left, right,
                      fsum(value * weight for value, weight, _ in contrasts) / len(contrasts),
                      fsum(weight for _, weight, _ in contrasts) / len(contrasts),
                      max(days for _, _, days in contrasts)))
    return pairs, link_count


def _evidence(inputs, *, exact_t15=True, common_opponents=False):
    if type(common_opponents) is not bool:
        raise ValueError('GORICAL_MATCHUP_COMMON_OPPONENT_FLAG')
    card, arguments, proof = inputs.card, inputs.comparison_args, inputs.comparison_proof
    at = clock(card['inputs_as_of'])
    if type(arguments) is not dict or type(proof) is not dict:
        raise ValueError('GORICAL_MATCHUP_OFFICIAL_INPUTS_REQUIRED')
    target = arguments['target']
    target_day = checked_day(target['day'])
    cutoff = clock(target['cutoff_at'])
    target_projection = official_race(target, at.isoformat())
    if (at > cutoff - T15 or (exact_t15 and at != cutoff - T15)
            or target_day != cutoff.astimezone(JST).date()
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
        past = official_model_history_record(row, at.isoformat())
        if past is not None:
            projected.append(past)
    history_sha = _projected_digest(projected)
    if (verified['history_snapshot_sha256'] != proof['history_snapshot_sha256']
            or verified['verification_receipt_sha256'] != proof['history_receipt_sha256']
            or history_sha != _projected_digest(inputs.history)):
        raise ValueError('GORICAL_MATCHUP_HISTORY_BINDING')

    target_cars = {row['rider_id']: row['number'] for row in card['entrants']}
    if common_opponents:
        pairs, links = _common_opponent_pairs(projected, target_cars, target_day)
        if not pairs:
            return None
        official_sha = digest(dict(rule=COMMON_OPPONENT_VERSION, source=proof['official_origin_sha256'],
                                   snapshot=verified['history_snapshot_sha256'],
                                   history_receipt=verified['verification_receipt_sha256'], pairs=pairs,
                                   common_opponent_links=links))
        return _Evidence(digest(card), history_sha, official_sha, tuple(pairs), links)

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
        pairs.append((car, opponent, *_weighted_outcomes(observations, target_day)))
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
    adjustment_limit = _MAX_INDIRECT_ADJUSTMENT if evidence.common_opponent_links else _MAX_ADJUSTMENT
    for left, right, votes, days_weight, _ in evidence.pairs:
        # Compare the pair evidence to the same Champion's pre-race
        # relative ability, with a fixed, symmetric expectation on [-1, 1].
        expected = tanh((states[left]['baseline'] - states[right]['baseline']) / 2)
        residual = (votes - days_weight * expected) / (_PRIOR_DAYS + days_weight)
        adjustment = adjustment_limit * residual / (2 * (len(states) - 1))
        contributions[left].append(adjustment)
        contributions[right].append(-adjustment)
    return {car: delta for car, values in contributions.items() if (delta := fsum(values)) != 0.}


def predict_matchup_challenger(inputs, *, seed, config=None, common_opponents=False):
    """Simulate the isolated matchup arm or return the ordinary weak-support law."""
    from .model import predict

    evidence = _evidence(inputs, common_opponents=common_opponents)
    return predict(inputs.card, inputs.history, seed=seed, config=config, _matchup_evidence=evidence)


def _need_prospective(ok):
    if not ok:
        raise ValueError(_PROSPECTIVE_INVALID)


def build_prospective_matchup_trial(payload, inputs, *, source_archive_commit, prediction_at):
    """Build a private comparison from an authenticated P1 and its pinned official inputs.

    The caller supplies an already independently authenticated Champion and
    reloads OfficialInputs from source_archive_commit at its exact frozen
    input clock. A readback runner repeats this function with the recorded
    producer clock and checks trial_sha256 against the sealed private record.
    Server timing and experimental enrollment remain the caller's responsibility.
    """
    from . import freeze, model
    from .pace_trial import _laws, _primary
    from .ticket_selection import validate_selection_metadata

    try:
        _need_prospective(type(payload) is dict and payload['schema'] in (freeze.SCHEMA, freeze.LEGACY_SCHEMA)
                          and payload['scope'] == freeze.SHADOW and payload['stage'] == freeze.STAGE)
        day, race = payload['day_jst'], payload['race_id']
        cutoff, at, source_read, seal = (clock(payload[field]) for field in
                                        ('cutoff_at', 'input_at', 'source_read_at', 'seal_started_at'))
        start = freeze._utc(prediction_at)
        archive_commit = freeze._git_pin(source_archive_commit)
        champion_code = freeze._git_pin(payload['code_commit'])
        meta = inputs.comparison_args['original_meta']
        _need_prospective(
            archive_commit == payload['archive_commit'] and meta['race_id'] == race
            and clock(meta['cutoff_at']) == cutoff and checked_sha(meta['evidence_sha256'])
            and digest(meta) == payload['source_record_sha256']
            and payload['slot_sha256'] == freeze._slot(day, race) and payload['safe_report'] == freeze._safe_report(day)
            and freeze._timely(at, at, cutoff, day) and freeze._timely(source_read, at, cutoff, day)
            and freeze._timely(seal, source_read, cutoff, day) and freeze._timely(start, seal, cutoff, day)
        )
        freeze._check_card(inputs.card, inputs.history, race, day, at, cutoff)
        forecast = payload['forecast']
        _need_prospective(checked_sha(payload['forecast_sha256']) == digest(forecast))
        freeze._check_forecast(forecast, race_id=race, cutoff=cutoff, at=at)
        cars = _primary(forecast, race, cutoff, at)
        _laws(forecast, cars)
        if payload['schema'] == freeze.SCHEMA:
            selection = payload['ticket_selection']
            _need_prospective(selection == freeze._frozen_selection(forecast, adaptive=False))
            validate_selection_metadata({key: selection[key] for key in ('policy', 'confidence')})
        else:
            _need_prospective('ticket_selection' not in payload)

        card, _ = model._card(inputs.card)
        admitted, _ = model._admit_history(inputs.history, race, at)
        training_sha = model._history_digest(admitted)
        base_input = dict(card=card, history_sha256=training_sha)
        _need_prospective(forecast['training_sha256'] == training_sha
                          and forecast['input_sha256'] == model._sha(base_input)
                          and forecast['scratch_cars'] == card['scratches']
                          and cars == {str(car) for car in card['cars']}
                          and type(forecast['simulation']['trials']) is int)
        evidence = _evidence(inputs, exact_t15=False)
        if evidence is None:
            return None
        _need_prospective(cars == set(forecast['rider_state']))
        states = {int(car): state for car, state in forecast['rider_state'].items()}
        if not _matchup_adjustments(evidence, inputs.card, inputs.history, states):
            return None

        candidate = model.predict(inputs.card, inputs.history, seed=forecast['seed'],
                                  config=model.SimulationConfig(), _matchup_evidence=evidence)
        binding = dict(matchup_evidence_sha256=evidence.official_sha256)
        _need_prospective(
            candidate['schema'] == MATCHUP_SCHEMA and candidate['model_version'] == MATCHUP_VERSION
            and candidate['config'] == dict(forecast['config'], **binding)
            and candidate['input_sha256'] == model._sha(base_input | binding)
            and all(candidate[key] == forecast[key] for key in (
                'race_id', 'seed', 'cutoff_at', 'inputs_as_of', 'training_sha256', 'scratch_cars'))
            and candidate['simulation']['trials'] == forecast['simulation']['trials']
        )
        _laws(candidate, cars)
        score_law = dict(trifecta=candidate['trifecta'], exacta=candidate['exacta'],
                         phases={phase: {'leader': candidate['phases'][phase]['leader']}
                                 for phase in ('GOAL', 'FINAL_BACK')})
        trial = dict(schema=PROSPECTIVE_SCHEMA, model_version=MATCHUP_VERSION, day_jst=day,
                     slot_sha256=payload['slot_sha256'], source_archive_commit=archive_commit,
                     source_record_sha256=payload['source_record_sha256'], champion_code_sha=champion_code,
                     champion_forecast_sha256=payload['forecast_sha256'], champion_input_sha256=forecast['input_sha256'],
                     training_sha256=training_sha, candidate_input_sha256=candidate['input_sha256'],
                     input_at=at.isoformat(), prediction_at=start.isoformat(), cutoff_at=cutoff.isoformat(),
                     seed=forecast['seed'], trials=forecast['simulation']['trials'], candidate=score_law, **binding)
        return dict(trial, trial_sha256=digest(trial))
    except (AttributeError, ArithmeticError, KeyError, TypeError, ValueError):
        raise ValueError(_PROSPECTIVE_INVALID) from None
