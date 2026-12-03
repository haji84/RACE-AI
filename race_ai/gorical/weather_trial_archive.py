"""Keep each independently witnessed humidity forecast pair available for later scoring."""

from datetime import timedelta
import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1.policy import checked_day, digest

from . import weather_archive as store
from . import weather_trial as native
from .shadow_archive import PREFIX as GORICAL_PREFIX


PREFIX = f'{GORICAL_PREFIX}/weather-trials'
SCHEMA = 'GORICAL_WEATHER_TRIAL_ARCHIVED_V1'


def _paths(day, run_id):
    store._need(type(run_id) is str and archive.RUN.fullmatch(run_id), 'RUN_ID')
    stem = f'{PREFIX}/{checked_day(day).isoformat()}/{run_id}'
    return stem + '.sealed.json', stem + '.receipt.json'


def _public(trial, proof):
    return dict(schema=SCHEMA, day_jst=trial['day_jst'], race_id=proof['race_id'], run_id=proof['run_id'],
                code_sha=proof['code_sha'], official_archive_commit=trial['source_archive_commit'],
                attestation_sha256=digest(proof))


def _verified_trial(repo, run_id, source_code, packets, private_pem):
    store._check_packets_run(packets, run_id)
    trial, proof = native._attest_trial_packets(repo, run_id, source_code, private_pem, packets)
    store._need(proof['code_sha'] == source_code, 'TRIAL_SOURCE_HEAD')
    return trial, proof


def _read_at(repo, pin, day, run_id, private_pem):
    payload = store._read_payload(repo, pin, day, run_id, private_pem, paths=_paths, schema=SCHEMA,
                                  max_cipher_bytes=codec.MAX_CIPHER_BYTES)
    if payload is None:
        return None
    store._need(payload['parent'] == {}, 'TRIAL_PAYLOAD_BINDING')
    trial, proof = _verified_trial(repo, run_id, payload['safe_report']['code_sha'],
                                   store._decode(payload['packets']), private_pem)
    store._need(_public(trial, proof) == payload['safe_report'], 'TRIAL_ATTESTATION_BINDING')
    return trial, proof


def _listed_runs(repo, pin, day):
    folder = f'{PREFIX}/{checked_day(day).isoformat()}/'
    _, listing = archive._cmd(repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only', pin, '--', folder)
    groups = {'sealed': set(), 'receipt': set()}
    for path in listing.splitlines():
        match = re.fullmatch(re.escape(folder) + r'([1-9][0-9]{0,17})[.](sealed|receipt)[.]json', path)
        store._need(match is not None, 'TRIAL_ARCHIVE_PATH')
        run, kind = match.groups()
        groups[kind].add(run)
    store._need(groups['sealed'] == groups['receipt'], 'TRIAL_INCOMPLETE_PAIR')
    return sorted(groups['receipt'], key=int)


def _check_main_lineage(repo, head, restored):
    trial, proof = restored
    store._need(type(head) is str and archive.COMMIT.fullmatch(head), 'TRIAL_READER_HEAD')
    status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', proof['code_sha'], head,
                             okay=True)
    store._need(status == 0, 'TRIAL_MAIN_LINEAGE')
    return trial, proof


def read_day_trials(repo, pin, day, head, private_pem, *, synthetic_local=False):
    repo = store._canonical_repo(repo, pin, synthetic_local=synthetic_local)
    return {run: _check_main_lineage(repo, head, _read_at(repo, pin, day, run, private_pem))
            for run in _listed_runs(repo, pin, day)}


def read_trial(repo, pin, run_id, head, private_pem, *, synthetic_local=False):
    """Find one trial within this study's fixed dates without the Actions API."""
    store._need(type(run_id) is str and archive.RUN.fullmatch(run_id), 'RUN_ID')
    repo = store._canonical_repo(repo, pin, synthetic_local=synthetic_local)
    first, last = (checked_day(native.STUDY[key]) for key in ('first_day_jst', 'last_day_jst'))
    matches = []
    for offset in range((last - first).days + 1):
        day = (first + timedelta(days=offset)).isoformat()
        if run_id in _listed_runs(repo, pin, day):
            matches.append(day)
    store._need(len(matches) <= 1, 'TRIAL_MULTIPLE_DAYS')
    if not matches:
        return None
    return _check_main_lineage(repo, head, _read_at(repo, pin, matches[0], run_id, private_pem))


def append_trial(repo, run_id, source_code, packets, private_pem, *, weather_attestation_sha256,
                 synthetic_local=False):
    repo = archive._remote(repo, synthetic_local=synthetic_local)
    store._need(type(source_code) is str and archive.COMMIT.fullmatch(source_code), 'SOURCE_HEAD')
    trial, proof = _verified_trial(repo, run_id, source_code, packets, private_pem)
    store._need(proof['weather_attestation_sha256'] == weather_attestation_sha256, 'TRIAL_WEATHER_BINDING')
    public = _public(trial, proof)
    saved = store._append_verified(repo, public, packets, {}, private_pem, completed_at=proof['readback_completed_at'],
                                    paths=_paths, read_at=_read_at, expected=(trial, proof),
                                    synthetic_local=synthetic_local, max_cipher_bytes=codec.MAX_CIPHER_BYTES)
    return dict(saved, trial=public)
