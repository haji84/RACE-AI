"""Prepare and independently witness owner-encrypted forecasts with unresolved lines."""

import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from subprocess import check_output

from race_ai import keirin_github_origin_evidence as origin
from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.gorical import line_contest_study as contest_study, line_hold_replay as replay
from race_ai.gorical.line_hold_outcomes import _validated_case
from race_ai.gorical.official import T15, official_race
from race_ai.gorical.origin import DISPATCH_ACTOR, DISPATCH_ACTOR_ID
from race_ai.gorical.score_privacy import (
    OFFICIAL_LINE_HOLD_FORECAST_SCOPE as CIPHER_SCOPE, check_score_metrics, open_score_metrics, seal_score_metrics,
)
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore


WORKFLOW = '.github/workflows/keirin-gorical-line-hold-shadow.yml'
SOURCE_NOTICE = 'keirin-gorical-line-hold-source-ready'
READBACK_SCHEMA = 'GORICAL_OFFICIAL_LINE_HOLD_FORECAST_READBACK_V1'
ORIGIN_SCHEMA = 'GORICAL_OFFICIAL_LINE_HOLD_FORECAST_ORIGIN_V1'
CIPHER = 'forecast.sealed.json'
POLICY = origin.OriginPolicy(
    producer_workflow_path=WORKFLOW, readback_workflow_path=WORKFLOW,
    allowed_events=('workflow_dispatch', 'repository_dispatch'),
    producer_job_name='prepare', readback_job_name='independent-readback',
    producer_artifact_name='gorical-line-hold-forecast-{run_id}',
    readback_artifact_name='gorical-line-hold-readback-{run_id}',
    producer_report_member='summary.json', readback_report_member='readback.json',
    producer_archive_members=('summary.json', CIPHER), minimum_margin_seconds=900,
)


def _need(condition, reason):
    if not condition:
        raise ValueError('GORICAL_LINE_HOLD_SHADOW_' + reason)


def _bot(actor):
    return (type(actor) is dict and actor.get('id') == DISPATCH_ACTOR_ID
            and actor.get('login') == DISPATCH_ACTOR and actor.get('type') == 'Bot')


def trusted_run_event(run):
    return (run.get('event') == 'workflow_dispatch'
            or run.get('event') == 'repository_dispatch' and _bot(run.get('actor')))


def source_notice(env, now):
    if env.get('GITHUB_EVENT_NAME') == 'workflow_dispatch':
        return None
    _need(env.get('GITHUB_EVENT_NAME') == 'repository_dispatch' and env.get('GITHUB_ACTOR') == DISPATCH_ACTOR
          and env.get('GITHUB_ACTOR_ID') == str(DISPATCH_ACTOR_ID), 'SOURCE_NOTICE')
    with Path(env['GITHUB_EVENT_PATH']).open('rb') as stream:
        raw = stream.read(262_145)
    _need(len(raw) <= 262_144, 'SOURCE_NOTICE')
    packet = origin._json_report(raw)
    repository, notice = packet.get('repository'), packet.get('client_payload')
    _need(packet.get('action') == SOURCE_NOTICE and _bot(packet.get('sender'))
          and type(repository) is dict and repository.get('id') == POLICY.repository_id
          and repository.get('full_name') == POLICY.repository_full_name and type(notice) is dict
          and notice.keys() == {'run_id', 'run_attempt', 'head_sha', 'day'}
          and type(notice['run_id']) is int and archive.RUN.fullmatch(str(notice['run_id']))
          and type(notice['run_attempt']) is int and notice['run_attempt'] == 1
          and type(notice['head_sha']) is str and archive.COMMIT.fullmatch(notice['head_sha'])
          and notice['day'] == now.astimezone(replay.RACE_TIMEZONE).date().isoformat(), 'SOURCE_NOTICE')
    return notice


def _runtime(repo, command):
    job = 'independent-readback' if command == 'readback' else command
    expected = dict(GITHUB_ACTIONS='true', GITHUB_REPOSITORY=POLICY.repository_full_name,
                    GITHUB_REPOSITORY_ID=str(POLICY.repository_id), GITHUB_REF=POLICY.allowed_ref,
                    GITHUB_REF_PROTECTED='true',
                    GITHUB_RUN_ATTEMPT='1', GITHUB_JOB=job,
                    GITHUB_WORKFLOW_REF=f'{POLICY.repository_full_name}/{WORKFLOW}@{POLICY.allowed_ref}')
    _need(all(os.getenv(key) == value for key, value in expected.items())
          and os.getenv('GITHUB_EVENT_NAME') in POLICY.allowed_events, 'UNTRUSTED_RUNTIME')
    head = check_output(['git', 'rev-parse', '--verify', 'HEAD'], cwd=repo, text=True).strip()
    run_id = os.getenv('GITHUB_RUN_ID', '')
    _need(archive.COMMIT.fullmatch(head) and os.getenv('GITHUB_SHA') == head and archive.RUN.fullmatch(run_id),
          'CHECKOUT_OR_RUN')
    return head, run_id


def _rows(cases, day):
    return sorted((dict(slot_sha256=replay.forecast_slot(day, case['race_id']),
                        cutoff_at=case['cutoff_at']) for case in cases), key=lambda row: row['slot_sha256'])


def _slots(rows):
    _need(type(rows) is list and len(rows) <= records.MAX_RACES, 'SLOTS')
    indexed = {}
    for row in rows:
        _need(type(row) is dict and row.keys() == {'slot_sha256', 'cutoff_at'}, 'SLOT_FIELDS')
        slot = checked_sha(row['slot_sha256'])
        _need(slot not in indexed and clock(row['cutoff_at']).isoformat() == row['cutoff_at'], 'SLOT_VALUE')
        indexed[slot] = row
    return indexed


def _current_store(repo, day, input_pin=None):
    current = records.fetch_partial_head(repo, with_ancestry=True)
    if input_pin is not None:
        status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', input_pin, current, okay=True)
        _need(status == 0, 'OFFICIAL_ARCHIVE_ANCESTRY')
    return records.RecordStore(repo, day, index_commit=current, reuse_owner_key=True)


def _prepare(args, head, run_id, private, notice):
    from race_ai.gorical.line_hold_archive import retained_slots

    if notice is None:
        day, requested_pin, source_run = args.day, args.index_commit, args.source_run_id
        _need(archive.COMMIT.fullmatch(requested_pin) and archive.RUN.fullmatch(source_run), 'MANUAL_INPUT_SCOPE')
    else:
        _need(not (args.day or args.index_commit or args.source_run_id), 'AUTOMATIC_INPUT_SCOPE')
        day, requested_pin, source_run = notice['day'], None, str(notice['run_id'])
    current = _current_store(args.repo, checked_day(day).isoformat(), requested_pin)
    fresh_commit = notice['head_sha'] if notice is not None else None
    report, details = replay.prepare_line_hold_forecasts(
        args.repo, day, index_commit=requested_pin or current.head, source_run_id=source_run, private_pem=private,
        fresh_source_commit=fresh_commit, retained_slots=retained_slots(args.repo, current.head, day))
    sealed_at = datetime.now(timezone.utc)
    cases = [case for case in details['cases'] if case['race_id'] not in current.index['originals']
             and sealed_at <= clock(case['cutoff_at']) - T15 - replay.READBACK_RESERVE]
    prepared = dict(report, prepared_races=len(cases), forecast_holds=report['source_cards_verified'] - len(cases),
                    strict_history_races=sum(case['prior_history']['strict_races'] for case in cases),
                    history_backed_forecasts=sum(bool(case['prior_history']['strict_races']) for case in cases),
                    code_commit=head, producer_run_id=run_id, slots=_rows(cases, day))
    if not cases:
        return prepared
    proof = digest(prepared)
    raw = seal_score_metrics(args.repo, day, report_ref=proof, scope=CIPHER_SCOPE,
                             observed_at=sealed_at.isoformat(), metrics=dict(report=prepared, cases=cases))
    with (args.directory / CIPHER).open('xb') as output:
        output.write(raw)
    return dict(prepared, evidence_sha256=proof, metrics_cipher_sha256=sha256(raw).hexdigest())


def _checked_producer(first, head, run_id):
    prepared = first['report']
    day = checked_day(prepared['day_jst']).isoformat()
    slots = _slots(prepared['slots'])
    _need(first['commit'] == prepared['code_commit'] == head and str(first['run_id']) == run_id ==
          prepared['producer_run_id'] and prepared['schema'] == replay.PREPARED_SCHEMA and
          prepared['scope'] == replay.PROSPECTIVE_SCOPE and type(prepared['prepared_races']) is int and
          prepared['prepared_races'] == len(slots) and slots and
          prepared['provider_source_requests'] == prepared['target_result_reads'] == 0 and
          archive.COMMIT.fullmatch(prepared['index_commit']) and archive.RUN.fullmatch(prepared['source_run_id']),
          'PREPARED_REPORT')
    binding = {key: value for key, value in prepared.items()
               if key not in ('evidence_sha256', 'metrics_cipher_sha256')}
    raw = first['members'][CIPHER]
    proof = digest(binding)
    _need(prepared['evidence_sha256'] == proof and prepared['metrics_cipher_sha256'] == sha256(raw).hexdigest()
          and all(clock(row['cutoff_at']).astimezone(replay.RACE_TIMEZONE).date().isoformat() == day
                  for row in slots.values()), 'PRODUCER_CIPHER_BINDING')
    check_score_metrics(raw, day, report_ref=proof, scope=CIPHER_SCOPE)
    sealed_at = clock(codec._checked_cipher(raw)['observed_at'])
    # The Actions API reports artifact creation at whole-second precision.
    artifact_second_end = first['artifact_created_at'] + timedelta(seconds=1)
    _need(first['started_at'] <= sealed_at <= first['completed_at'] and sealed_at < artifact_second_end,
          'PRODUCER_SEALED_CLOCK')
    return day, binding, raw, sealed_at


def _check_notice_binding(report, notice):
    if notice is not None:
        _need(report['day_jst'] == notice['day'] and report['source_run_id'] == str(notice['run_id']), 'SOURCE_NOTICE_BINDING')


def _readback(args, first, head, run_id, private, notice):
    day, prepared, raw, sealed_at = _checked_producer(first, head, run_id)
    _check_notice_binding(prepared, notice)
    metrics = open_score_metrics(raw, private, day, report_ref=digest(prepared), scope=CIPHER_SCOPE)
    cases = metrics['cases']
    _need(metrics['report'] == prepared and type(cases) is list and _rows(cases, day) == prepared['slots'],
          'DECRYPTED_REPORT_BINDING')
    current = _current_store(args.repo, day, prepared['index_commit'])
    has_contest = any(contest_study.CONTEST_FIELDS & case.keys() for case in cases)
    cards, _, registry_held = replay._restore_cards(
        current, prepared['source_run_id'], private, datetime.now(timezone.utc),
        fresh_source_commit=notice['head_sha'] if notice is not None else None, include_contest_layout=has_contest)
    _need(not registry_held, 'OFFICIAL_SOURCE_READBACK')
    venues = None
    witnessed = []
    verified_contests = 0
    contest_readback_complete = True
    for case in cases:
        race_id, starter, _ = _validated_case(case, day, prepared['source_run_id'], sealed_at, prospective=True)
        inputs = clock(case['inputs_as_of'])
        cutoff = clock(case['cutoff_at'])
        _need(first['started_at'] <= inputs <= sealed_at <= cutoff - T15, 'INPUT_SEALED_CLOCK')
        if race_id not in cards or race_id in current.index['originals']:
            continue
        source, proof = cards[race_id]
        target = replay.line_hold_inputs._target(source, proof, prediction_at=case['inputs_as_of'])
        _need(case['source_proof'] == {key: proof[key] for key in replay._SOURCE_PROOF_FIELDS}
              and target['input_sha256'] == case['target_input_sha256']
              and source['source_sha256'] == case['source_sha256']
              and starter['starter_cars'] == sorted(rider['car'] for rider in source['riders']),
              'DECRYPTED_OFFICIAL_SOURCE')
        contest_verified = None
        if contest_study.CONTEST_FIELDS & case.keys():
            try:
                contest_study.checked_prospective_contest(case, day)
                if venues is None:
                    venues = VenueStore.load()
                race_inputs = official_race(target, case['inputs_as_of'], venues=venues)
                contest_study.verify_official_contest_input(case, race_inputs, source.get('contest_layout'))
                contest_verified = True
            except (ArithmeticError, AttributeError, KeyError, OSError, TypeError, ValueError):
                contest_verified = False
        if datetime.now(timezone.utc) <= cutoff - T15:
            witnessed.append(case)
            if contest_verified is not None:
                contest_readback_complete &= contest_verified
                verified_contests += int(contest_verified)
    report = dict(schema=READBACK_SCHEMA, day_jst=day, producer_evidence_sha256=digest(prepared),
                  metrics_cipher_sha256=sha256(raw).hexdigest(), slots=_rows(witnessed, day))
    if verified_contests and contest_readback_complete:
        report['contest_study_sha256'] = contest_study.STUDY_SHA256
    return report


def _verified_slots(first, second):
    reader = second['report']
    prepared = first['report']
    producer_slots = _slots(prepared['slots'])
    reader_slots = _slots(reader['slots'])
    runners = (first['runner_id'], second['runner_id'])
    _need(first['run_id'] == second['run_id'] and first['commit'] == second['commit'] and
          first['job_id'] != second['job_id'] and first['artifact_id'] != second['artifact_id'] and
          all(type(runner) is int and runner > 0 for runner in runners) and runners[0] != runners[1] and
          first['completed_at'] <= second['started_at'] <= second['completed_at'] and
          reader['producer_evidence_sha256'] == prepared['evidence_sha256'] and
          reader['metrics_cipher_sha256'] == prepared['metrics_cipher_sha256'] and
          all(producer_slots.get(slot) == row for slot, row in reader_slots.items()), 'INDEPENDENT_LINEAGE')
    return [row for row in reader_slots.values() if second['completed_at'] <= clock(row['cutoff_at']) - T15]


def _attest(first, second, head, run_id):
    day, prepared, raw, _ = _checked_producer(first, head, run_id)
    _need(second['report']['schema'] == READBACK_SCHEMA and second['report']['day_jst'] == day, 'READBACK_REPORT')
    verified = _verified_slots(first, second)
    report = dict(schema=ORIGIN_SCHEMA, day_jst=day, source_run_id=prepared['source_run_id'], run_id=run_id,
                code_commit=head, index_commit=prepared['index_commit'], prepared_races=prepared['prepared_races'],
                strict_history_races=prepared['strict_history_races'],
                history_backed_forecasts=prepared['history_backed_forecasts'],
                verified_pre_cutoff_forecasts=len(verified), verified_slot_set_sha256=digest(verified),
                readback_completed_at=second['completed_at'].isoformat(), producer_evidence_sha256=digest(prepared),
                metrics_cipher_sha256=sha256(raw).hexdigest(), jobs=[first['job_id'], second['job_id']],
                artifacts=[first['artifact_id'], second['artifact_id']],
                artifact_zip_sha256=[first['archive_sha256'], second['archive_sha256']])
    if 'contest_study_sha256' in second['report']:
        _need(second['report']['contest_study_sha256'] == contest_study.STUDY_SHA256, 'CONTEST_STUDY_BINDING')
        report['contest_study_sha256'] = contest_study.STUDY_SHA256
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for command in ('prepare', 'readback', 'attest'):
        child = commands.add_parser(command)
        child.add_argument('--repo', required=True, type=Path)
        child.add_argument('--directory', required=True, type=Path)
        if command == 'prepare':
            child.add_argument('--day', default='')
            child.add_argument('--index-commit', default='')
            child.add_argument('--source-run-id', default='')
    args = parser.parse_args()
    try:
        head, run_id = _runtime(args.repo, args.command)
        notice = source_notice(os.environ, datetime.now(timezone.utc))
        _need(args.directory.is_dir() and not args.directory.is_symlink()
              and not args.directory.stat().st_mode & 0o077, 'OUTPUT_DIRECTORY')
        if args.command in ('prepare', 'readback'):
            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            _need(bool(private), 'OWNER_KEY_REQUIRED')
        if args.command == 'prepare':
            report, name = _prepare(args, head, run_id, private, notice), 'summary.json'
        else:
            packets = GitHubEvidenceClient().read_run_bundle(
                run_id, policy=POLICY, attempt=1, producer_only=args.command == 'readback')
            producer = packets['producer']
            _need(trusted_run_event(producer['run']) and producer['run']['event'] == os.getenv('GITHUB_EVENT_NAME'),
                  'PRODUCER_EVENT')
            first = origin._bundle(producer, role='producer', policy=POLICY)
            first['artifact_created_at'] = origin._time(producer['artifact']['created_at'])
            if args.command == 'readback':
                report, name = _readback(args, first, head, run_id, private, notice), 'readback.json'
            else:
                second = origin._bundle(packets['readback'], role='readback', policy=POLICY)
                report, name = _attest(first, second, head, run_id), 'origin.json'
                _check_notice_binding(report, notice)
        encoded = json.dumps(report, sort_keys=True, allow_nan=False)
        with (args.directory / name).open('x', encoding='utf-8') as output:
            output.write(encoded + '\n')
        print(encoded)
        return 0
    except (ArithmeticError, KeyError, OSError, TypeError, ValueError) as error:
        label = str(error) if type(error) is ValueError and str(error).startswith('GORICAL_LINE_HOLD_SHADOW_') else (
            type(error).__name__)
        print(json.dumps(dict(state='GORICAL_LINE_HOLD_SHADOW_HELD', error=label)))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
