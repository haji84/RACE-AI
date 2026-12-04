"""Replay independently witnessed official starter cards with unresolved lines."""

from datetime import datetime, timezone

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1 import official_inputs
from research.chatgpt_dt_r1 import official_line_hold_inputs as line_hold_inputs
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from .model import MODEL_VERSION, SimulationConfig, predict
from .official import T15, official_history_record, official_race
from .replay import seed_for


SCHEMA = 'GORICAL_OFFICIAL_LINE_HOLD_REPLAY_V1'
SCOPE = 'RETROSPECTIVE_OFFICIAL_LINE_HOLD_INPUTS'
_LINE_STATUSES = ('MISSING', 'CONTESTED')
_SOURCE_PROOF_FIELDS = ('capture_run_id', 'store_sha', 'readback_at', 'producer_zip_sha256', 'readback_zip_sha256',
                        'registry_cipher_sha256', 'receipt_sha256')


def _replay_case(race_id, card, proof, reader, venues, config, at, source_run_id):
    cutoff = clock(card['official_cutoff_at'])
    input_clock = cutoff - T15
    input_at = input_clock.isoformat()
    if input_clock > at or proof['capture_run_id'] != source_run_id:
        raise ValueError('GORICAL_LINE_HOLD_REPLAY_CLOCK_OR_RUN')
    target = line_hold_inputs._target(card, proof, prediction_at=input_at)
    if (target['race_id'] != race_id or target['line_status'] != card['line_status']
            or target['lines_known'] is not False or target['line_groups'] or target['published_line_groups']):
        raise ValueError('GORICAL_LINE_HOLD_REPLAY_TARGET')
    target['cohort'] = 'retrospective'
    inputs = official_race(target, input_at, venues=venues)
    if 'lines' in inputs or 'line_hypotheses' in inputs:
        raise ValueError('GORICAL_LINE_HOLD_REPLAY_UNRESOLVED_LINES')
    support = reader._arguments_for_target(target, input_at)
    history, history_proof = official_inputs._history(
        support['history_records'], target, input_at, support['history_verifier'])
    strict_history = [prior for row in history if (prior := official_history_record(row, input_at)) is not None]
    seed = seed_for(race_id)
    forecast = predict(inputs, strict_history, seed=seed, config=config)
    if (forecast['race_id'] != race_id or clock(forecast['cutoff_at']) != cutoff
            or clock(forecast['inputs_as_of']) != input_clock or forecast['seed'] != seed
            or forecast['model_version'] != MODEL_VERSION
            or forecast['coverage']['line_source'] != 'unknown_no_assumed_team'):
        raise ValueError('GORICAL_LINE_HOLD_REPLAY_FORECAST_BINDING')
    forecast['simulation'].pop('elapsed_seconds', None)
    return dict(
        race_id=race_id, cutoff_at=cutoff.isoformat(), inputs_as_of=input_at, line_status=target['line_status'],
        source_sha256=checked_sha(card['source_sha256']),
        source_proof={key: proof[key] for key in _SOURCE_PROOF_FIELDS},
        target_input_sha256=checked_sha(target['input_sha256']),
        forecast_input_sha256=checked_sha(forecast['input_sha256']),
        training_sha256=checked_sha(forecast['training_sha256']),
        prior_history=dict(history_proof, strict_races=len(strict_history)),
        forecast=forecast,
    )


def run_line_hold_replay(repo, day, *, index_commit, source_run_id, private_pem, config, now=None):
    """Return aggregate evidence and owner-only predictions without opening target results."""
    day_iso = checked_day(day)
    at = datetime.now(timezone.utc) if now is None else now
    if (type(index_commit) is not str or not archive.COMMIT.fullmatch(index_commit)
            or type(source_run_id) is not str or not archive.RUN.fullmatch(source_run_id)
            or type(private_pem) is not bytes or not private_pem
            or type(config) is not SimulationConfig or config != SimulationConfig()
            or not isinstance(at, datetime) or at.utcoffset() is None
            or day_iso > at.astimezone(RACE_TIMEZONE).date()):
        raise ValueError('GORICAL_LINE_HOLD_REPLAY_SCOPE')
    store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True)
    if store.head != index_commit or store.day != day:
        raise ValueError('GORICAL_LINE_HOLD_REPLAY_ARCHIVE')
    source_registry_held = 0
    try:
        cards, source_held = line_hold_inputs.restore_cards(
            store, source_run_id, private_pem, client=GitHubEvidenceClient(), now=at)
    except (KeyError, OSError, TypeError, ValueError):
        cards, source_held, source_registry_held = {}, 0, 1
    source_counts = dict.fromkeys(_LINE_STATUSES, 0)
    replay_counts = dict.fromkeys(_LINE_STATUSES, 0)
    cases = []
    if cards:
        reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
        venues = VenueStore.load()
        for race_id, (card, proof) in sorted(cards.items()):
            status = card.get('line_status')
            if status not in _LINE_STATUSES or race_id in store.index['originals']:
                continue
            source_counts[status] += 1
            try:
                case = _replay_case(race_id, card, proof, reader, venues, config, at, source_run_id)
            except (ArithmeticError, KeyError, OSError, TypeError, ValueError):
                continue
            cases.append(case)
            replay_counts[status] += 1
    source_verified = sum(source_counts.values())
    history_counts = [case['prior_history']['strict_races'] for case in cases]
    input_binding = dict(day_jst=day, index_commit=index_commit, source_run_id=source_run_id, model_version=MODEL_VERSION,
                         cases=[{key: value for key, value in case.items() if key != 'forecast'} for case in cases])
    public = dict(
        schema=SCHEMA, scope=SCOPE, day_jst=day, index_commit=index_commit, source_run_id=source_run_id,
        state='REPLAYED_OFFICIAL_LINE_HOLD_INPUTS' if cases else 'HELD_NO_VERIFIED_LINE_HOLD_REPLAY',
        source_cards_verified=source_verified, source_cards_held=source_held + len(cards) - source_verified,
        source_registry_held=source_registry_held, replayed_races=len(cases), forecast_holds=source_verified - len(cases),
        source_cards_by_line_status=source_counts, replayed_by_line_status=replay_counts,
        prior_history_races=sum(history_counts), replayed_races_with_prior_history=sum(bool(count) for count in history_counts),
        target_result_reads=0, provider_source_requests=0, prospective_forecasts=0,
        input_binding_sha256=digest(input_binding),
    )
    return public, {**public, 'cases': cases}
