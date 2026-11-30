"""Protect probability measurements from authenticated first DT-R1 originals."""

from hashlib import sha256
from math import fsum
import os
from secrets import token_hex

from race_ai import keirin_official_run_history as codec
from .calibration import THRESHOLDS, wilson_interval
from .comparison import _calibration_bins, _market_score
from .policy import checked_cars, checked_sha, clock, fixed_selection, require


SCHEMA = 'DT_R1_FIXED_ONE_PROBABILITY_AUDIT_V1'
MARKETS = {'trifecta': 3, 'exacta': 2}


def _observe(forecast, outcome, original_sha):
    evidence = outcome['probability_evidence']
    result_at = evidence['result_at']
    officially_observed = evidence['official_result_observed_at']
    require(clock(forecast['cutoff_at']) < clock(officially_observed) <= clock(result_at),
            'AUDIT_RESULT_CLOCK')
    result_sha = checked_sha(evidence['cipher_sha256'])
    known_top = checked_cars(outcome['top3'], 3)
    observations, markets = {}, {}
    for market, length in MARKETS.items():
        selection = fixed_selection(forecast, 1, market)
        ticket, = selection['selected_tickets']
        hit = int(tuple(ticket['cars']) == known_top[:length])
        observations[market] = dict(selection, hit=hit, result_at=result_at,
                                    official_result_observed_at=officially_observed,
                                    forecast_cipher_sha256=original_sha, result_cipher_sha256=result_sha)
        scores = _market_score(forecast, outcome, market)
        scores['points']['1'].update(hit=hit, raw_probability=selection['raw_coverage'])
        markets[market] = scores
    return dict(observations=observations, markets=markets)


def _summarize(scored, market):
    rows = [case['observations'][market] for case in scored]
    scores = [case['markets'][market] for case in scored]
    total = len(rows)
    hits = sum(row['hit'] for row in rows)
    thresholds = []
    for threshold, label, _ in THRESHOLDS:
        observed = [row for row in rows if row['raw_coverage'] >= threshold]
        threshold_hits = sum(row['hit'] for row in observed)
        thresholds.append(dict(threshold=threshold, label=label, n=len(observed), hits=threshold_hits,
                               empirical_ci95=wilson_interval(threshold_hits, len(observed))))
    return dict(n=total, hits=hits, mean_probability=fsum(row['raw_coverage'] for row in rows) / total,
                empirical_rate=hits / total, empirical_ci95=wilson_interval(hits, total),
                binary_brier=fsum((row['raw_coverage'] - row['hit']) ** 2 for row in rows) / total,
                market_log_loss=fsum(score['nll'] for score in scores) / total,
                market_brier=fsum(score['brier'] for score in scores) / total,
                bins=_calibration_bins(scored, market, 1), raw_thresholds=thresholds, observations=rows)


def seal(forecasts, outcomes, original_cipher_shas, *, context, cipher_output, owner_public, owner_private, now):
    """Seal the bounded audit; the caller has already verified originals and outcomes."""
    day, model = context['day_jst'], context['model_sha256']
    require(set(forecasts) == set(original_cipher_shas), 'AUDIT_FORECAST_CIPHERS')
    results = {row['race_id']: row for row in outcomes}
    require(len(results) == len(outcomes) and all(row['day'] == day for row in outcomes) and
            set(forecasts) <= results.keys(), 'AUDIT_POPULATION')
    scored = []
    for race_id, forecast in sorted(forecasts.items()):
        outcome = results[race_id]
        if outcome['result_status'] != 'VERIFIED_NORMAL':
            continue
        require((forecast['race_id'], forecast['day'], forecast['model_id'], forecast['model_sha256'],
                 forecast['cohort'], forecast['input_sha256']) ==
                (race_id, day, 'chatgpt-dt-r1', model, 'prospective', outcome['input_sha256']), 'AUDIT_FORECAST_IDENTITY')
        scored.append(_observe(forecast, outcome, checked_sha(original_cipher_shas[race_id])))
    safe = dict(context, schema=SCHEMA, registered_races=len(outcomes), replayed_forecasts=len(forecasts),
                scored_races=len(scored), calibration_status='MEASUREMENT_ONLY',
                state='SEALED' if scored else 'HOLD_NO_AUTHENTICATED_COMMON_OUTCOME')
    if not scored:
        return safe
    at = now().isoformat()
    # Blind the public plaintext hash against enumeration of small samples.
    packet = dict(safe, safe_report=safe, observed_at=at, plaintext_blinding=token_hex(32),
                  markets={market: _summarize(scored, market) for market in MARKETS})
    cipher = codec.seal_evidence(packet, owner_public, day, at)
    require(codec.decrypt_evidence(cipher, owner_private) == packet, 'AUDIT_OWNER_ROUNDTRIP')
    with cipher_output.open('xb') as file:
        file.write(cipher)
        file.flush()
        os.fsync(file.fileno())
    return dict(safe, cipher_sha256=sha256(cipher).hexdigest(), owner_roundtrip_verified=True)
