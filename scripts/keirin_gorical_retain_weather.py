"""Preserve an independently verified weather run in the official encrypted Git archive."""

import argparse
import json
import os
from pathlib import Path
from subprocess import CalledProcessError
import sys

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai.gorical import weather_archive, weather_capture as weather, weather_trial, weather_trial_archive
from race_ai.gorical.pace_archive import is_repository
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from race_ai.keirin_github_origin_evidence import _json_report
from scripts.keirin_gorical_retain_pace import RUNTIME


def _need(condition, reason):
    if not condition:
        raise ValueError('GORICAL_WEATHER_RETENTION_' + reason)


def _checked_run(upstream, run_id, attempt, head):
    _need(type(run_id) is str and archive.RUN.fullmatch(run_id)
          and attempt == '1' and type(head) is str and archive.COMMIT.fullmatch(head), 'ARGUMENTS')
    _need(type(upstream) is dict and type(upstream.get('id')) is int and upstream['id'] == int(run_id)
          and type(upstream.get('run_attempt')) is int and upstream['run_attempt'] == 1
          and upstream.get('head_sha') == head and upstream.get('path') == weather.WORKFLOW
          and upstream.get('event') in weather.POLICY.allowed_events
          and upstream.get('head_branch') == 'main' and upstream.get('status') == 'completed'
          and upstream.get('conclusion') in weather_archive.SOURCE_CONCLUSIONS
          and all(is_repository(upstream.get(field)) for field in ('repository', 'head_repository')), 'SOURCE')


def checked_source(event, run_id, attempt, head):
    _need(type(event) is dict and event.get('action') == 'completed'
          and is_repository(event.get('repository')), 'EVENT')
    _checked_run(event.get('workflow_run'), run_id, attempt, head)


def _runtime(args, client):
    _need(all(os.environ.get(key) == value for key, value in RUNTIME.items()), 'RUNTIME')
    repo, head = args.repo.resolve(), os.environ.get('GITHUB_SHA', '')
    _need(repo == Path(os.environ['GITHUB_WORKSPACE']).resolve() and archive.COMMIT.fullmatch(head)
          and archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1] == head, 'CHECKOUT')
    with Path(os.environ['GITHUB_EVENT_PATH']).open('rb') as source:
        event = source.read(weather.MAX_EVENT + 1)
    _need(0 < len(event) <= weather.MAX_EVENT, 'EVENT_SIZE')
    event = _json_report(event)
    mode = os.environ.get('GITHUB_EVENT_NAME')
    if args.backfill_run is None:
        _need(mode == 'workflow_run', 'RUNTIME')
        run_id, source_head = args.upstream_run, args.upstream_sha
        checked_source(event, run_id, args.upstream_attempt, source_head)
    else:
        run_id = args.backfill_run
        inputs = event.get('inputs') if type(event) is dict else None
        _need(mode == 'workflow_dispatch' and type(inputs) is dict and inputs.get('weather_retain_run') == run_id
              and not any(inputs.get(key) for key in ('day', 'comparison_from', 'comparison_to'))
              and archive.RUN.fullmatch(run_id) and len(run_id) <= 17
              and is_repository(event.get('repository')), 'BACKFILL_EVENT')
        upstream = client.json(f'/actions/runs/{run_id}/attempts/1')
        source_head = upstream.get('head_sha')
        _checked_run(upstream, run_id, '1', source_head)
    ancestry, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                               source_head, head, okay=True)
    _need(ancestry == 0, 'MAIN_LINEAGE')
    return repo, run_id, source_head


def _has_verified_trial(client, run_id, source_head):
    raw = client.json(f'/actions/runs/{run_id}/attempts/1/jobs?per_page=100')
    jobs = raw.get('jobs')
    _need(type(jobs) is list and type(raw.get('total_count')) is int and len(jobs) == raw['total_count'] <= 100
          and all(type(job) is dict and type(job.get('id')) is int and job['id'] > 0 for job in jobs)
          and len(jobs) == len({job['id'] for job in jobs}), 'TRIAL_JOB_INVENTORY')

    def succeeded(name):
        matches = [job for job in jobs if job.get('name') == name]
        _need(len(matches) <= 1, 'TRIAL_JOB_DUPLICATE')
        if not matches:
            return False
        (job,) = matches
        return (type(job.get('run_id')) is int and job['run_id'] == int(run_id)
                and type(job.get('run_attempt')) is int and job['run_attempt'] == 1
                and job.get('head_sha') == source_head and job.get('status') == 'completed'
                and job.get('conclusion') == 'success')

    _need(succeeded('weather-attest'), 'OBSERVATION_ATTEST_JOB')
    return succeeded('weather-trial-readback')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--upstream-run')
    parser.add_argument('--upstream-attempt')
    parser.add_argument('--upstream-sha')
    parser.add_argument('--backfill-run')
    args = parser.parse_args(argv)
    try:
        upstream = (args.upstream_run, args.upstream_attempt, args.upstream_sha)
        _need((args.backfill_run is None and all(upstream))
              or (args.backfill_run is not None and not any(upstream)), 'MODE')
        client = GitHubEvidenceClient()
        repo, run_id, source_head = _runtime(args, client)
        private_pem = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        _need(private_pem, 'OWNER_KEY')
        packets = client.read_run_bundle(run_id, policy=weather.POLICY, attempt=1)
        race_id, _ = weather_archive._source(packets)
        has_trial = weather._is_humidity_study_race(race_id) and _has_verified_trial(client, run_id, source_head)
        _need(args.backfill_run is None or has_trial, 'BACKFILL_TRIAL_NOT_WITNESSED')
        parent = weather_archive.parent_evidence(client, packets)
        saved = weather_archive.append_observation(repo, run_id, source_head, packets, parent, private_pem)
        if has_trial:
            pair = client.read_run_bundle(run_id, policy=weather_trial.POLICY, attempt=1)
            saved['trial_saved'] = weather_trial_archive.append_trial(
                repo, run_id, source_head, pair, private_pem,
                weather_attestation_sha256=saved['observation']['attestation_sha256'])
    except (ValueError, TypeError, KeyError, OSError, CalledProcessError) as error:
        print(json.dumps(dict(state='GORICAL_WEATHER_RETENTION_FAILED', error_type=type(error).__name__)),
              file=sys.stderr)
        return 1
    print(json.dumps(dict(saved, state='GORICAL_WEATHER_RETAINED', readback_from_git=True),
                     sort_keys=True, allow_nan=False), flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
