"""Research-only final-back probabilities from the matched archived eight- and ten-column fits."""

from collections import Counter
from hashlib import sha256
from math import fsum, log

import numpy as np

from race_ai.keirin_official_run_history import decrypt_evidence
from .back_auxiliary_prospective import card_features, load_models as load_archived_models, MODEL_SHA256
from .back_finish_transition import auxiliary_probabilities
from .features import _bind_feature_input
from .model import RankModel
from .official_inputs import SCHEMA as OFFICIAL_INPUT_SCHEMA
from .official_tactics_input_audit import _back_form, CARD_COLUMNS
from .pipeline import validate_prediction_inputs
from .policy import checked_sha, clock


PRIOR_COLUMNS = ('prior_back_observed_count_fraction', 'prior_back_shrunk_relative_rate')
ARMS = ('eight_card_columns', 'with_prior_back')
BASE_SHA = MODEL_SHA256['back_auxiliary']
CANDIDATE_SHA = '22d3635f2268e9a415056376951949c9bb53f01df4b9e23ea2456192db433345'
CIPHER_SHA = '0bf24acf848a10893a949c754c3c30e0c3b0e448483c18a41ec4bf8ee04a473d'
MODEL_PATH = 'research/chatgpt_dt_r1/evidence/20261130-prior-back-auxiliary/candidate.sealed.json'
SCHEMA = 'DT_R1_ARCHIVED_PRIOR_BACK_AUXILIARY_CANDIDATE_V1'
DAY = '2026-11-30'
REPLAY_DAY = '2026-11-29'
PRODUCER_RUN = '46262228480'
SOURCE_PIN = '35df701174ad33fe43b7a1f86c71836acbfb445c'
RESULT_PIN = 'b5bbd1b8070fa2dd4606cd819dde81a9c9b3fa52'
REPLAY_SCHEMA = 'DT_R1_OFFICIAL_PRIOR_BACK_HEAD_REPLAY_V1'
REPLAY_SCOPE = 'RETROSPECTIVE_OFFICIAL_B_ONLY'
REPLAY_REGISTRY_SIZE = 54
REPLAY_COHORT_SIZE = 51


def _need(ok, reason):
    if not ok:
        raise ValueError('DT_R1_OFFICIAL_PRIOR_BACK_' + reason)


def load_models(repo, private):
    baseline = load_archived_models(repo, private)['back_auxiliary']
    raw = (repo / MODEL_PATH).read_bytes()
    _need(sha256(raw).hexdigest() == CIPHER_SHA, 'MODEL_CIPHER')
    packet = decrypt_evidence(raw, private)
    artifact = packet['model']
    report = dict(day_jst=DAY, schema=SCHEMA, model_sha256=CANDIDATE_SHA,
                  baseline_sha256=BASE_SHA, finish_candidate_selected=False)
    _need(packet == dict(schema=SCHEMA, day_jst=DAY, safe_report=report, model=artifact), 'MODEL_PACKET')
    candidate = RankModel.from_dict(artifact)
    _need(artifact['model_sha256'] == CANDIDATE_SHA and candidate.feature_names == (*CARD_COLUMNS, *PRIOR_COLUMNS),
          'MODEL_IDENTITY')
    return dict(zip(ARMS, (baseline, candidate), strict=True))


def project(row, history_records, *, inputs_as_of):
    """Project authenticated prior observations onto the same eight-column target card."""
    at = clock(inputs_as_of)
    _need(row.get('cohort') == 'prospective' and row.get('source_admission_status') == 'ADMITTED' and
          row.get('pre_cutoff_authenticated') is True and row.get('source_available_at_verified') is True and
          row.get('source_projection_schema') == OFFICIAL_INPUT_SCHEMA and
          row.get('result_status') == 'PENDING' and row.get('official_result_authenticated') is False and
          clock(row['source_verified_at']) <= at == clock(row['context_as_of']) < clock(row['cutoff_at']) and
          all(not row.get(key) for key in ('finish', 'top3', 'result_rows')), 'OFFICIAL_BLIND_CLOCK')
    checked_sha(row['source_attestation_sha256'])
    _need(isinstance(history_records, (tuple, list)) and
          all('official_back_leader_car' in prior for prior in history_records), 'OFFICIAL_BACK_REQUIRED')
    support = row['history_evidence']['official_support']
    if history_records:
        _need(support['status'] == 'INDEPENDENTLY_VERIFIED', 'HISTORY_VERIFIER')
        checked_sha(support['verification_receipt_sha256'])
    else:
        _need(support['status'] == 'MISSING_HISTORY' and support['verification_receipt_sha256'] is None,
              'MISSING_HISTORY')
    form = _back_form(row, history_records)
    base = card_features(row)
    size = len(base['riders'])
    extra = [(entry['observed_starts'] / 30., (entry['back_leads'] - entry['observed_starts'] / size) /
              (entry['observed_starts'] + 3.)) for entry in form]
    extended = dict(base, features=np.column_stack((base['features'], extra)),
                    feature_names=(*CARD_COLUMNS, *PRIOR_COLUMNS),
                    feature_version=base['feature_version'] + '+prior-back-7d')
    return base, _bind_feature_input(extended)


def predict(models, row, history_records, *, inputs_as_of, prediction_at):
    """Keep each learned final-back distribution on the exact official roster."""
    _need(clock(inputs_as_of) <= clock(prediction_at), 'PROSPECTIVE_CLOCK')
    cards = project(row, history_records, inputs_as_of=inputs_as_of)
    return _probabilities(models, cards, prediction_at=prediction_at)


def replay_probabilities(models, row, history_records, *, inputs_as_of):
    """For the retrospective study, check material availability at T-15."""
    _need(row['day'] == REPLAY_DAY, 'REPLAY_DAY')
    cards = project(row, history_records, inputs_as_of=inputs_as_of)
    validate_prediction_inputs(cards[0], prediction_at=inputs_as_of)
    rider_rows = len(cards[0]['riders'])
    supported = int(np.count_nonzero(cards[1]['features'][:, -2]))
    return _probabilities(models, cards), supported, rider_rows


def _probabilities(models, cards, *, prediction_at=None):
    _need(models.keys() == set(ARMS), 'MODEL_ARMS')
    predictions = {}
    for name, card, pinned_sha in zip(ARMS, cards, (BASE_SHA, CANDIDATE_SHA), strict=True):
        model = models[name]
        _need(model.to_dict()['model_sha256'] == pinned_sha, 'MODEL_IDENTITY')
        if prediction_at is not None:
            validate_prediction_inputs(card, prediction_at=prediction_at, model_meta=model.fit_meta)
        values = auxiliary_probabilities(model, card)
        _need(np.isfinite(values).all() and np.all(values > 0.) and
              np.isclose(values.sum(), 1., rtol=0., atol=1e-12), 'PROBABILITY_MASS')
        predictions[name] = dict(zip((rider['car'] for rider in card['riders']), map(float, values), strict=True))
    return predictions


def summarize(rows):
    """Assess the common cohort. Publish exact scores for the fixed cohort only."""
    n = len(rows)
    _need(n <= REPLAY_COHORT_SIZE, 'REPLAY_COHORT_OVERFLOW')
    paired = Counter(dict.fromkeys(('both_hit', 'control_only', 'candidate_only', 'neither_hit'), 0))
    bins = dict.fromkeys(('common_labeled_races', 'supported_rider_rows', 'rider_rows'), 0)
    prior_support = {name: Counter(bins) for name in ('with_history', 'without_history')}
    for leader, probabilities, supported, riders in rows:
        group = prior_support['with_history' if supported else 'without_history']
        group.update(common_labeled_races=1, supported_rider_rows=supported, rider_rows=riders)
        hits = tuple(min(probabilities[arm], key=lambda car: (-probabilities[arm][car], car)) == leader
                     for arm in ARMS)
        paired[{(True, True): 'both_hit', (True, False): 'control_only',
                (False, True): 'candidate_only', (False, False): 'neither_hit'}[hits]] += 1

    minimum_common = 30
    report = dict(common_labeled_races=n, prior_support={name: dict(group) for name, group in prior_support.items()},
                  gate=dict(minimum_common=minimum_common, passed=False))
    if n < minimum_common:
        return report
    results = {}
    for arm, wins in zip(ARMS, ('control_only', 'candidate_only'), strict=True):
        joint = [(leader, probabilities[arm]) for leader, probabilities, _, _ in rows]
        results[arm] = dict(top1_hits=paired['both_hit'] + paired[wins],
            log_loss=fsum(-log(p[leader]) for leader, p in joint) / n,
            brier=fsum(fsum((value - (car == leader)) ** 2 for car, value in p.items())
                       for leader, p in joint) / n)
    control, candidate = (results[arm] for arm in ARMS)
    report['gate']['passed'] = (candidate['top1_hits'] > control['top1_hits'] and
                                candidate['log_loss'] <= control['log_loss'])
    # Repeated partial runs must not disclose a race by subtraction from the full cohort.
    if n == REPLAY_COHORT_SIZE:
        report.update(arms=results, paired=dict(paired, difference=(paired['candidate_only'] - paired['control_only']) / n))
    return report
