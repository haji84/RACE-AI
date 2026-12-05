"""Post-race scoring for one independently witnessed prospective MATCHUP trial."""

from hashlib import sha256
import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from . import matchup_prospective as study
from .freeze import _git_pin, _utc
from .matchup_trial import MATCHUP_VERSION, PROSPECTIVE_SCHEMA
from .pace_trial import _laws, _primary
from .replay import _scores, _summarize
from .settlement import _official_finish, _official_lookups, _verified_payload
from .shadow_archive import verify_day_records


SCHEMA = 'GORICAL_PROSPECTIVE_MATCHUP_SCORE_PUBLIC_V1'
_INVALID = 'GORICAL_MATCHUP_SCORE_PROVENANCE'
_ERRORS = (ArithmeticError, AttributeError, KeyError, OSError, TypeError, ValueError)
_PHASES = {'GOAL', 'FINAL_BACK'}


def _need(ok):
    if not ok:
        raise ValueError(_INVALID)


def _admit_pair(repo, selection, run, packets, private_pem):
    try:
        attested = study.verify_completed_run(packets, selection, run)
        producer = study._bundle(packets['producer'], role='producer', policy=study.attempt_policy(run['attempt']))
        manifest, raw = producer['report'], producer['members'][study.SEALED]
        _need(attested['producer_manifest_sha256'] == digest(manifest)
              and attested['cipher_sha256'] == manifest['cipher_sha256'] == sha256(raw).hexdigest()
              and attested['trial_sha256'] == manifest['trial_sha256'])
        private = codec.decrypt_evidence(raw, private_pem)
        trial, nonce, case = private['trial'], private['private_nonce'], manifest['case']
        _need(type(nonce) is str and re.fullmatch('[0-9a-f]{32}', nonce)
              and private == study._private(selection, run, case, trial, nonce))
        _need(trial['trial_sha256'] == manifest['trial_sha256']
              == digest({key: value for key, value in trial.items() if key != 'trial_sha256'})
              and trial['schema'] == PROSPECTIVE_SCHEMA and trial['model_version'] == MATCHUP_VERSION
              and trial['day_jst'] == selection['day_jst'] and trial['slot_sha256'] == case['slot_sha256']
              and clock(trial['prediction_at']) == clock(manifest['prediction_at']))

        day, pin, slots = (selection[key] for key in ('day_jst', 'origin_sha', 'slots'))
        chosen = checked_sha(case['slot_sha256'])
        _need(chosen in slots)
        records._check_archive_commit(repo, pin)
        originals = list(verify_day_records(repo, pin, day, slots=[chosen]))
        _need(len(originals) == 1)
        row, encrypted, origin = originals[0]
        _need(row['slot_sha256'] == chosen
              and clock(row['cutoff_at']) == clock(case['cutoff_at'])
              and origin['evidence_sha256'] == case['origin_evidence_sha256']
              and clock(origin['latest_server_evidence_at']) == clock(case['origin_verified_at']))
        _, champion = _verified_payload(row, encrypted, origin, day, private_pem)
        forecast = champion['forecast']
        cutoff, input_at = clock(champion['cutoff_at']), clock(champion['input_at'])
        cars = _primary(forecast, champion['race_id'], cutoff, input_at)
        _need(
            trial['source_archive_commit'] == champion['archive_commit']
            and trial['source_record_sha256'] == champion['source_record_sha256']
            and trial['champion_code_sha'] == champion['code_commit']
            and trial['champion_forecast_sha256'] == champion['forecast_sha256'] == digest(forecast)
            and trial['champion_input_sha256'] == forecast['input_sha256']
            and trial['training_sha256'] == forecast['training_sha256']
            and trial['seed'] == forecast['seed'] and type(trial['seed']) is int
            and trial['trials'] == forecast['simulation']['trials'] == 1000 and type(trial['trials']) is int
            and clock(trial['input_at']) == input_at and clock(trial['cutoff_at']) == cutoff
            and clock(champion['seal_started_at']) <= clock(trial['prediction_at'])
            and checked_sha(trial['candidate_input_sha256']) != forecast['input_sha256']
        )
        checked_sha(trial['matchup_evidence_sha256'])
        candidate = trial['candidate']
        _need(type(candidate) is dict and candidate.keys() == {'trifecta', 'exacta', 'phases'}
              and type(candidate['phases']) is dict and candidate['phases'].keys() == _PHASES
              and all(type(phase) is dict and phase.keys() == {'leader'} for phase in candidate['phases'].values()))
        _laws(forecast, cars)
        _laws(candidate, cars)
        return attested, trial, champion, cars
    except _ERRORS:
        raise ValueError(_INVALID) from None


def score_prospective_matchup(repo, selection, run, packets, index_commit, private_pem, *, at, archive_tip):
    """Return a safe receipt and exact private metrics for the existing owner seal.

    Supply packets from read_run_bundle with study.attempt_policy and the
    official index from the request and the current archive observation. The
    result for this race must agree in both indexes.
    """
    _need(bool(private_pem))
    at, pin, tip = _utc(at), _git_pin(index_commit), _git_pin(archive_tip)
    attested, trial, champion, cars = _admit_pair(repo, selection, run, packets, private_pem)
    report = dict(schema=SCHEMA, scope=study.SCOPE, state='HELD', day_jst=selection['day_jst'],
                  official_index_commit=pin, observed_archive_commit=tip,
                  attestation_sha256=checked_sha(attested['evidence_sha256']),
                  trial_sha256=trial['trial_sha256'], paired_races=0, paired_final_back_races=0,
                  result_revision_sha256=None, operational_model_changed=False, hold=None)

    def finish(reason=None, *, scores=None):
        report['hold'] = reason
        proof = dict(report, evidence_sha256=digest(report))
        return proof, dict(proof, scores={} if scores is None else scores)

    if at <= clock(champion['cutoff_at']):
        return finish('official_result_clock_pending')
    try:
        source_pin, origin_pin = _git_pin(champion['archive_commit']), _git_pin(selection['origin_sha'])
        day, race = champion['day_jst'], champion['race_id']
        for earlier, later in ((source_pin, origin_pin), (origin_pin, pin), (pin, tip)):
            status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base',
                                     '--is-ancestor', earlier, later, okay=True)
            if status != 0:
                return finish('source_archive_lineage')
        source = records.RecordStore(repo, day, index_commit=source_pin)
        selected = records.RecordStore(repo, day, index_commit=pin, reuse_owner_key=True)
        _need(source.head == source_pin and selected.head == pin)
        original = source.index['originals'].get(race)
        if (not original or original['race_id'] != race
                or clock(original['cutoff_at']) != clock(champion['cutoff_at'])
                or digest(original) != champion['source_record_sha256']):
            return finish('official_original_mismatch')
        revisions = selected.index['results'].get(race, [])
        if tip != pin:
            current = records.RecordStore(repo, day, index_commit=tip)
            _need(current.head == tip)
            if revisions != current.index['results'].get(race, []):
                return finish('official_result_revision_superseded')
        if any(clock(row['observed_at']) >= at for row in revisions):
            return finish('official_result_clock_pending')
        lookup, _, _ = _official_lookups(selected, private_pem, at)
        reason, _, revision, admitted = _official_finish(champion, lookup, at)
        if admitted is None:
            return finish(reason)
        truth, result, _ = admitted
        if (not revisions or revisions[-1]['evidence_sha256'] != revision
                or clock(revisions[-1]['observed_at']) != clock(result['result_at'])):
            return finish('official_revision_mismatch')
    except _ERRORS:
        return finish('official_result_archive_or_admission_held')

    order, back = truth['finish'], truth['back_leader']
    if set(map(str, order)) != cars or (back is not None and str(back) not in cars):
        return finish('official_result_field_mismatch')
    try:
        scores = {name: {market: _summarize([values]) for market, values in _scores(arm, order, back).items()}
                  for name, arm in (('champion', champion['forecast']), ('matchup', trial['candidate']))}
    except _ERRORS:
        return finish('forecast_distribution_held')
    report.update(state='SCORED_RESEARCH_ONLY', paired_races=1, paired_final_back_races=int(back is not None),
                  result_revision_sha256=revision)
    return finish(scores=scores)
