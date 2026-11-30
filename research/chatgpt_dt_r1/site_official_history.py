"""Private DT-R1 history comparison for one independently read back Site original."""

from datetime import timedelta
import re

from . import official_inputs, public_shortlists
from .abilities import augment_abilities
from .agari import augment_agari
from .context import augment_features
from .data import input_digest
from .pipeline import forecast_row
from .policy import RACE_TIMEZONE, checked_sha, clock, digest, validate_forecast
from .public_card_replay import _project, starter_name_sha256


SCOPE = 'SITE_CARD_OFFICIAL_HISTORY_PROSPECTIVE_RESEARCH'
MARGIN = timedelta(minutes=15)
ARMS = ('saved_site', 'verified_identity', 'verified_history')


def _need(ok, reason):
    if not ok:
        raise ValueError('SITE_OFFICIAL_HISTORY_' + reason)


def comparison_deadline(site_cutoff, official_cutoff):
    return min(clock(site_cutoff), clock(official_cutoff)) - MARGIN


def _target(original, official_card, official_proof, site_verified_at, prediction_at):
    """Bind identities while retaining every factual Site input and its missing values."""
    saved = original['forecast']
    evidence = original['evidence']
    starter_input = original['starter_input']
    card = starter_input['card']
    target = _project(card, evidence['calculated_at'])
    rid, site_cutoff, predicted = target['race_id'], card['published_cutoff_at'], clock(prediction_at)
    official_cutoff = official_card['official_cutoff_at']
    site_available, official_available = (clock(value) for value in
        (site_verified_at, official_proof['latest_server_evidence_at']))
    _need(target['input_sha256'] == saved['input_sha256'] and
          target['race_id'] == saved['race_id'] and
          sorted(r['car'] for r in target['riders']) == saved['starters'] and
          not any(r['identity_usable'] for r in target['riders']) and
          card['source_sha256'] == evidence['source_sha256'] and
          card['source_url'] == evidence['source_url'] and
          clock(card['observed_at']) == clock(evidence['observed_at']) and
          clock(site_cutoff) == clock(evidence['published_cutoff_at']), 'SITE_PROJECTION')
    _need(rid == official_card['race_id'] == official_proof['race_id'] and
          official_proof['state'] == 'GITHUB_PRE_CUTOFF_ORIGIN_VERIFIED' and
          clock(official_cutoff) == clock(official_proof['official_cutoff_at']) and
          clock(official_cutoff).astimezone(RACE_TIMEZONE).date().isoformat() == target['day'],
          'OFFICIAL_RACE_OR_CUTOFF')
    available = max(site_available, official_available)
    _need(clock(evidence['calculated_at']) <= site_available and
          clock(official_card['source_observed_at']) <= official_available and
          available <= predicted <= comparison_deadline(site_cutoff, official_cutoff) and
          predicted.astimezone(RACE_TIMEZONE).date().isoformat() == target['day'], 'AS_OF_CLOCK')

    official_riders = official_card['riders']
    _need(all(type(r['car']) is int for r in official_riders), 'OFFICIAL_CARS')
    by_car = {r['car']: r for r in official_riders}
    _need(sorted(by_car) == saved['starters'] and len(by_car) == len(official_riders), 'OFFICIAL_CARS')
    registrations = [r['registration_id'] for r in official_riders]
    _need(all(type(value) is str and value != '000000' and re.fullmatch(r'[0-9]{6}', value)
              for value in registrations) and len(set(registrations)) == len(registrations), 'OFFICIAL_REGISTRATION')
    names = {str(car): starter_name_sha256(rider['name']) for car, rider in by_car.items()}
    _need(names == starter_input['name_sha256_by_car'] and
          len(set(names.values())) == len(names), 'OFFICIAL_NAMES')
    identity_scope = official_inputs.IDENTITY_NAMESPACE
    for rider in target['riders']:
        registration = by_car[rider['car']]['registration_id']
        rider.update(official_registration_id=registration, identity_usable=True, identity_collision_risk=False,
            identity_status='OFFICIAL_REGISTRATION_SOURCE_BOUND',
            identity_key=digest({'namespace': identity_scope, 'registration': registration}))

    target.update(cohort='prospective', cutoff_at=official_cutoff,
                  available_at=available.isoformat(), identity_scope=identity_scope,
                  pre_cutoff_authenticated=True, source_attestation_sha256=digest(dict(
                      site_note_cipher_sha256=checked_sha(original['source_note_cipher_sha256']),
                      site_card_sha256=checked_sha(card['source_sha256']),
                      official_card_sha256=checked_sha(official_card['source_sha256']),
                      official_origin_sha256=checked_sha(official_proof['evidence_sha256']),
                      site_cutoff_at=site_cutoff, official_cutoff_at=official_cutoff,
                      site_verified_at=site_verified_at, available_at=available.isoformat())))
    target['input_sha256'] = input_digest(target)
    return target


def _arm(model, venues, target, prediction_at, arguments):
    features = official_inputs._prepare_verified_target(target, prediction_at=prediction_at, **arguments)
    features = augment_abilities(augment_agari(augment_features([features], venue_store=venues,
        as_of=prediction_at, allow_current_geometry_assumption=False)))[0]
    forecast = validate_forecast(forecast_row(model, features, prediction_at=prediction_at))
    forecast['scope'] = SCOPE
    return features, forecast


def predict_pair(model, venues, original, *, official_card, official_proof, site_verified_at, prediction_at, prior):
    """Compare the saved Site original, identity alone, and authenticated prior results.

    The caller must independently read the Site original and re-admit the official
    original using the existing protected archive authority before calling this.
    The returned arms are private. Subsequent server witnessing is required.
    """
    target = _target(original, official_card, official_proof, site_verified_at, prediction_at)
    history_arguments = prior._arguments_for_target(target, prediction_at)
    baseline, identity = _arm(model, venues, target, prediction_at, {})
    features, history = _arm(model, venues, target, prediction_at, history_arguments)
    saved = validate_forecast(original['forecast'])
    _need(saved['model_id'] == identity['model_id'] and saved['model_sha256'] == identity['model_sha256'] and
          saved['starters'] == identity['starters'] == history['starters'], 'FIXED_MODEL_AND_ROSTER')
    support = features['history_evidence']['official_support']
    riders = features['history_evidence']['rider_evidence'].values()
    return dict(arms=dict(saved_site=saved, verified_identity=identity, verified_history=history),
        support=dict(**support, riders_with_numeric_history=sum(r['numeric_finishes'] > 0 for r in riders),
            riders_with_half_lap=sum(r['timing_counts']['half_lap'] > 0 for r in riders),
            changed_feature_columns=int((baseline['features'] != features['features']).any(axis=0).sum())),
        production_promoted=False)
