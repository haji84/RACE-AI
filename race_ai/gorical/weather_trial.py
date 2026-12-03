"""Seal and authenticate a prospective, off-track humidity-only GORICAL pair."""

import argparse
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_github_origin_evidence import COMMIT, MAX_REPORT_BYTES, _bundle, _json_report
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore
from scripts.keirin_capture_official_form_history import _private_directory
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY

from . import weather_capture as weather
from .freeze import _check_card
from .model import SimulationConfig, predict
from .official import _source_bundle
from .replay import JST, seed_for


SCOPE = 'OFF_TRACK_HUMIDITY_RESEARCH_NOT_ADMITTED'
SCHEMA = 'GORICAL_OFF_TRACK_WEATHER_TRIAL_V1'
ARMS = ('control', 'off_track_humidity')
STUDY = {
    'id': 'gorical-611-tachikawa-off-track-humidity-v1',
    'first_day_jst': weather.HUMIDITY_STUDY_FIRST_DAY, 'last_day_jst': weather.HUMIDITY_STUDY_LAST_DAY,
    'venue_code': '28', 'station': '44116', 'max_observation_age_seconds': 3600,
    'feature': 'humidity_pct', 'trials_per_arm': 1000,
    'outcomes': ['official_strict_finish', 'official_final_back_leader', 'official_half_lap_times'],
    'eligibility': 'BOTH_ARMS_AND_INDEPENDENT_GITHUB_READBACK_BY_T_MINUS_15',
    'use': 'EXPLORATORY_NO_AUTOMATIC_ADOPTION',
}
CONFIG = SimulationConfig(trials=STUDY['trials_per_arm'], max_trials=STUDY['trials_per_arm'])
MIN_PRODUCER_RESERVE = timedelta(minutes=3)
SEALED = 'weather-trial.sealed.json'
MANIFEST = 'weather-trial.json'
READBACK = 'weather-trial-readback.json'
SCORE = 'weather-trial-score.sealed.json'
POLICY = replace(
    weather.POLICY, producer_job_name='weather-trial-producer', readback_job_name='weather-trial-readback',
    producer_artifact_name='gorical-weather-trial-{run_id}',
    readback_artifact_name='gorical-weather-trial-readback-{run_id}',
    producer_report_member=MANIFEST, readback_report_member=READBACK,
    producer_archive_members=(MANIFEST, SEALED),
)
JOBS = {'produce': 'weather-trial-producer', 'readback': 'weather-trial-readback', 'score': 'weather-trial-score'}


def _require(condition, code):
    if not condition:
        raise ValueError('GORICAL_WEATHER_TRIAL_' + code)


def build_trial(inputs, attestation, *, inputs_as_of):
    """Change only humidity, applying a shared input clock and fixed random seed."""
    at = clock(inputs_as_of)
    day = at.astimezone(JST).date().isoformat()
    race = attestation['race']
    observation = attestation['observation']
    observed = clock(observation['observed_at'])
    cutoff = clock(race['cutoff_at'])
    _require(attestation['schema'] == 'GORICAL_OFF_TRACK_WEATHER_READBACK_V1'
             and attestation['scope'] == 'GORICAL_OFF_TRACK_WEATHER_RESEARCH_ATTESTATION_V1'
             and attestation['forecast_admitted'] is False and COMMIT.fullmatch(attestation['code_sha'])
             and COMMIT.fullmatch(race['archive_commit'])
             and STUDY['first_day_jst'] <= day <= STUDY['last_day_jst']
             and race['race_id'][8:10] == STUDY['venue_code'] and race['station'] == STUDY['station'],
             'ATTESTATION_SCOPE')
    checked_sha(attestation['capture_sha256'])
    _require(observation['source_kind'] == 'OFF_TRACK_OBSERVATION'
             and observed <= clock(attestation['readback_completed_at']) <= at <= weather._gate(race['cutoff_at'])
             and (at - observed).total_seconds() <= STUDY['max_observation_age_seconds'], 'INPUT_CLOCK')
    feature = STUDY['feature']
    humidity = observation[feature]
    context = inputs.card['context']
    _require(type(humidity) in (int, float) and 0 <= humidity <= 100 and feature not in context
             and context['venue'] == STUDY['venue_code'], 'HUMIDITY_ONLY')
    original = inputs.comparison_args['original_meta']
    _require(original['evidence_sha256'] == checked_sha(race['original_sha256']), 'ORIGINAL_BINDING')
    _check_card(inputs.card, inputs.history, race['race_id'], day, at, cutoff)

    candidate = dict(inputs.card, context={**context, feature: humidity})
    arms = {}
    for name, card in zip(ARMS, (inputs.card, candidate), strict=True):
        forecasts = predict(card, inputs.history, seed=seed_for(race['race_id']), config=CONFIG,
                            include_half_lap_times='lap_m' in context)
        forecasts['simulation'].pop('elapsed_seconds')
        arms[name] = forecasts
    _require(arms[ARMS[0]]['training_sha256'] == arms[ARMS[1]]['training_sha256'], 'TRAINING_CHANGED')
    return dict(
        schema=SCHEMA, scope=SCOPE, day_jst=day, race_id=race['race_id'],
        code_sha=attestation['code_sha'], run_id=attestation['run_id'],
        cutoff_at=cutoff.isoformat(), inputs_as_of=at.isoformat(),
        source_archive_commit=race['archive_commit'], source_record_sha256=digest(original),
        weather_attestation_sha256=digest(attestation), study_sha256=digest(STUDY),
        safe_report=dict(day_jst=day, scope=SCOPE), arms=arms,
    )


def _source(repo, attestation, at, private_pem):
    race = attestation['race']
    store = records.RecordStore(repo, clock(at).astimezone(JST).date().isoformat(),
                                index_commit=race['archive_commit'], reuse_owner_key=True)
    _require(store.head == race['archive_commit'], 'ARCHIVE_BINDING')
    reader = OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)
    return _source_bundle(store, race['race_id'], private_pem=private_pem, client=GitHubEvidenceClient(),
                          cache={}, reader=reader, venues=VenueStore.load(), at=at)


def _read_fixed(folder, name, limit):
    with (folder / name).open('rb') as stream:
        raw = stream.read(limit + 1)
    _require(0 < len(raw) <= limit, 'BLOB_SIZE')
    return raw


def _manifest(trial, ciphertext, sealed_at):
    return dict(
        schema=SCHEMA + '_PRODUCER', race_id=trial['race_id'], run_id=trial['run_id'], code_sha=trial['code_sha'],
        cutoff_at=trial['cutoff_at'], inputs_as_of=trial['inputs_as_of'], sealed_at=sealed_at,
        study_sha256=trial['study_sha256'], trial_sha256=digest(trial), cipher_sha256=sha256(ciphertext).hexdigest(),
    )


def _readback_receipt(manifest):
    return dict(schema=SCHEMA + '_INDEPENDENT_READBACK', producer_manifest_sha256=digest(manifest),
                trial_sha256=manifest['trial_sha256'], cipher_sha256=manifest['cipher_sha256'],
                study_sha256=manifest['study_sha256'])


def _read_trial(raw, manifest, private_pem):
    _require(manifest['cipher_sha256'] == sha256(raw).hexdigest(), 'CIPHERTEXT_BINDING')
    trial = codec.decrypt_evidence(raw, private_pem)
    sealed = codec._checked_cipher(raw)['observed_at']
    _require(trial['schema'] == SCHEMA and trial['scope'] == SCOPE and trial['study_sha256'] == digest(STUDY)
             and trial['safe_report'] == dict(day_jst=trial['day_jst'], scope=SCOPE)
             and manifest == _manifest(trial, raw, sealed), 'PAYLOAD_BINDING')
    return trial


def _produce(repo, attestation, race_id, run_id, head, output, private_pem):
    _require((attestation['race']['race_id'], attestation['run_id'], attestation['code_sha'])
             == (race_id, run_id, head), 'ATTESTATION_RUN')
    at = weather._now()
    day = at.astimezone(JST).date().isoformat()
    gate = weather._gate(attestation['race']['cutoff_at'])
    if not STUDY['first_day_jst'] <= day <= STUDY['last_day_jst']:
        return {'state': 'WEATHER_TRIAL_HELD_OUTSIDE_STUDY'}
    if gate - at < MIN_PRODUCER_RESERVE:
        return {'state': 'WEATHER_TRIAL_HELD_INDEPENDENT_READBACK_RESERVE'}
    if (at - clock(attestation['observation']['observed_at'])).total_seconds() > STUDY['max_observation_age_seconds']:
        return {'state': 'WEATHER_TRIAL_HELD_STALE_OBSERVATION'}
    inputs = _source(repo, attestation, at.isoformat(), private_pem)
    trial = build_trial(inputs, attestation, inputs_as_of=at.isoformat())
    sealed_at = weather._now()
    if sealed_at > gate:
        return {'state': 'WEATHER_TRIAL_HELD_T15'}
    raw = codec.seal_evidence(trial, (repo / OWNER_PUBLIC_KEY).read_bytes(), day, sealed_at.isoformat())
    _require(len(raw) <= MAX_REPORT_BYTES, 'BLOB_SIZE')
    if weather._now() > gate:
        return {'state': 'WEATHER_TRIAL_HELD_T15'}
    manifest = _manifest(trial, raw, sealed_at.isoformat())
    weather._write(output, SEALED, raw)
    weather._write(output, MANIFEST, weather._json_bytes(manifest))
    return dict(manifest, state='WEATHER_TRIAL_PENDING_REPRODUCTION')


def _independent_readback(repo, race_id, run_id, head, source, output, private_pem, trigger):
    manifest = _json_report(weather._read(source, MANIFEST))
    _require((manifest['race_id'], manifest['run_id'], manifest['code_sha']) == (race_id, run_id, head), 'RUN_BINDING')
    gate = weather._gate(manifest['cutoff_at'])
    _require(clock(manifest['sealed_at']) <= weather._now() <= gate, 'READBACK_CLOCK')
    trial = _read_trial(_read_fixed(source, SEALED, MAX_REPORT_BYTES), manifest, private_pem)
    attestation = weather._attest(repo, race_id, run_id, head, trigger)
    at = trial['inputs_as_of']
    rebuilt = build_trial(_source(repo, attestation, at, private_pem), attestation, inputs_as_of=at)
    _require(digest(rebuilt) == manifest['trial_sha256'], 'INDEPENDENT_REPRODUCTION_MISMATCH')
    _require(weather._now() <= gate, 'READBACK_CLOCK')
    receipt = _readback_receipt(manifest)
    weather._write(output, READBACK, weather._json_bytes(receipt))
    return dict(receipt, state='WEATHER_TRIAL_REPRODUCED_AWAITING_SERVER_CLOCKS')


def verify_trial_clocks(manifest, producer, reader, packets):
    _require(producer['commit'] == reader['commit'] == manifest['code_sha']
             and producer['run_id'] == reader['run_id']
             and all(type(job['runner_id']) is int and job['runner_id'] > 0 for job in (producer, reader))
             and producer['runner_id'] != reader['runner_id'], 'INDEPENDENT_RUNNER_REQUIRED')
    _require(producer['started_at'] <= clock(manifest['inputs_as_of']) <= clock(manifest['sealed_at']), 'INPUT_CLOCK')
    return weather.verify_server_clocks(
        captured_at=manifest['sealed_at'], official_cutoff_at=manifest['cutoff_at'],
        producer_started_at=producer['started_at'].isoformat(), producer_completed_at=producer['completed_at'].isoformat(),
        producer_artifact_at=packets['producer']['artifact']['created_at'],
        readback_started_at=reader['started_at'].isoformat(), readback_completed_at=reader['completed_at'].isoformat(),
        readback_artifact_at=packets['readback']['artifact']['created_at'],
    )


def _attest_trial(repo, run, head, private_pem, *, client=None):
    client = GitHubEvidenceClient() if client is None else client
    packets = client.read_run_bundle(run, policy=POLICY, attempt=1)
    return _attest_trial_packets(repo, run, head, private_pem, packets)


def _attest_trial_packets(repo, run, head, private_pem, packets):
    producer = _bundle(packets['producer'], role='producer', policy=POLICY)
    reader = _bundle(packets['readback'], role='readback', policy=POLICY)
    manifest = producer['report']
    _require(manifest['run_id'] == run and int(run) == producer['run_id']
             and reader['report'] == _readback_receipt(manifest), 'SERVER_RECEIPT_BINDING')
    clocks = verify_trial_clocks(manifest, producer, reader, packets)
    subprocess.run(['git', '--no-replace-objects', 'merge-base', '--is-ancestor', producer['commit'], head],
                   cwd=repo, check=True, capture_output=True)
    trial = _read_trial(producer['members'][SEALED], manifest, private_pem)
    proof = dict(trial_sha256=manifest['trial_sha256'], study_sha256=manifest['study_sha256'],
                 race_id=manifest['race_id'], code_sha=manifest['code_sha'], run_id=run,
                 weather_attestation_sha256=trial['weather_attestation_sha256'],
                 producer_archive_sha256=producer['archive_sha256'], readback_archive_sha256=reader['archive_sha256'],
                 **clocks)
    return trial, proof


def _save_score(repo, output, day, score, proof):
    # A one-race log loss or calibration value can disclose a ticket probability.
    # The score payload and its digest stay inside the owner-encrypted evidence.
    payload = dict(day_jst=day, safe_report=dict(day_jst=day, scope=SCOPE),
                   score=score, origin=proof, private_nonce=os.urandom(16).hex())
    raw = codec.seal_evidence(payload, (repo / OWNER_PUBLIC_KEY).read_bytes(), day, weather._now().isoformat())
    weather._write(output, SCORE, raw)
    fields = ('schema', 'scope', 'state', 'archive_commit', 'result_revision_sha256', 'coverage', 'holds')
    return {key: score[key] for key in fields} | {'encrypted_score_sha256': sha256(raw).hexdigest()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=tuple(JOBS))
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--race-id')
    parser.add_argument('--input', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--source-run-id')
    parser.add_argument('--index-commit')
    args = parser.parse_args(argv)
    try:
        run, head = weather._trusted_job(args.operation, os.environ, jobs=JOBS)
        checked_head = subprocess.check_output(
            ['git', '--no-replace-objects', 'rev-parse', '--verify', 'HEAD'], cwd=args.repo, text=True,
        ).strip()
        private_pem = os.environ.get('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        _require(checked_head == head and private_pem, 'PROTECTED_CHECKOUT_OR_KEY')
        if args.operation == 'score':
            from .weather_trial_archive import read_trial
            from .weather_trial_scoring import score_trial

            _require(os.environ['GITHUB_EVENT_NAME'] == 'workflow_dispatch' and args.source_run_id
                     and re.fullmatch(r'[1-9][0-9]{0,16}', args.source_run_id)
                     and args.output and not (args.input or args.race_id), 'SCORE_ARGUMENTS')
            _require(not args.index_commit or COMMIT.fullmatch(args.index_commit), 'RESULT_ARCHIVE_PIN')
            tip = records.fetch_partial_head(args.repo, with_ancestry=True)
            retained = read_trial(args.repo, tip, args.source_run_id, head, private_pem)
            trial, proof = retained if retained is not None else _attest_trial(
                args.repo, args.source_run_id, head, private_pem)
            score = score_trial(args.repo, trial, args.index_commit or tip, private_pem, at=weather._now())
            evaluation = _save_score(args.repo, _private_directory(args.output), trial['day_jst'], score, proof)
            result = dict(origin=proof, evaluation=evaluation,
                          trial_source='encrypted_git' if retained is not None else 'actions_artifacts')
        else:
            _require(args.output and args.race_id and not (args.source_run_id or args.index_commit)
                     and bool(args.input) == (args.operation == 'readback'),
                     'PRE_CUTOFF_ARGUMENTS')
            output = _private_directory(args.output)
            trigger = None
            if os.environ['GITHUB_EVENT_NAME'] == 'workflow_run':
                trigger = weather._p1_trigger(os.environ['GITHUB_EVENT_PATH'], head)
                weather._verify_trigger(trigger)
            if args.operation == 'produce':
                attestation = weather._attest(args.repo, args.race_id, run, head, trigger)
                result = _produce(args.repo, attestation, args.race_id, run, head, output, private_pem)
                if result['state'] == 'WEATHER_TRIAL_PENDING_REPRODUCTION':
                    with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as stream:
                        print('ready=true', file=stream)
            else:
                result = _independent_readback(args.repo, args.race_id, run, head, args.input, output, private_pem, trigger)
    except (OSError, subprocess.CalledProcessError, TypeError, KeyError, ValueError) as error:
        code = str(error)
        if not re.fullmatch(r'[A-Z][A-Z0-9_]+', code):
            code = 'GORICAL_WEATHER_TRIAL_EVIDENCE_UNAVAILABLE'
        print(json.dumps(dict(state='WEATHER_TRIAL_HELD', reason=code)), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
