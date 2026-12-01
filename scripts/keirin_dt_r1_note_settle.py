"""Independently read back DT-R1 Site originals for research scoring or protected publication."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from race_ai import keirin_dt_r1_note_archive as note_archive
from race_ai import keirin_github_origin_evidence as origin
from race_ai import keirin_nationwide_cipher_history as git
from race_ai import keirin_note_feed as feed
from race_ai import keirin_official_nationwide_records as official_records
from race_ai import keirin_official_run_history as codec
from race_ai import keirin_public_forecasts as public
from race_ai import keirin_secondary_result_consensus as consensus
from race_ai.keirin_github_evidence_client import API, GitHubEvidenceClient, _server_time, only_named
from research.chatgpt_dt_r1 import line_hold_public_score as score
from research.chatgpt_dt_r1 import public_shortlists
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, checked_sha, clock, digest
from scripts import keirin_official_nationwide_continuation as continuation
from scripts import keirin_public_site_results as public_site_results
from scripts import keirin_publish_dt_r1_shortlists as public_writer
from scripts.keirin_dt_r1_line_hold_settle import MAX_RESULT_BYTES, RESULT_REF, _published_results, _published_results_at


SCHEMA = 'DT_R1_NOTE_SETTLEMENT_V1'
_PRODUCER_SCHEMA = 'DT_R1_NOTE_FORECAST_RECEIPT_V1'
_PRODUCER_WORKFLOW = '.github/workflows/keirin-pr71-owner-autonomous.yml'
_PRODUCER_JOB = 'github-hosted-pr71-cycle'
_LOG_PREFIX = b'DT_R1_NOTE_FORECAST_RECEIPT '
_SELECTOR = re.compile(r'([1-9][0-9]{0,17})(?:@([1-9][0-9]{0,8}))?')
_COUNT_FIELDS = ('observed_races', 'eligible_card_races', 'new_forecasts', 'already_retained', 'held_cards')
_ORIGIN_FIELDS = {'schema', 'day_jst', 'producer_run_id', 'producer_run_attempt', 'producer_code_commit',
                  'archive_commit', 'source_note_commit', 'source_note_cipher_sha256', 'forecasts_frozen_at',
                  'provider_source_requests', 'target_result_reads_before_freeze', *_COUNT_FIELDS}


@dataclass(frozen=True)
class ProducerProof:
    receipt: dict
    job_id: int
    started: datetime
    logged: datetime


def _need(ok, reason):
    if not ok:
        raise ValueError('DT_R1_NOTE_SETTLE_' + reason)


def _commit(value):
    _need(type(value) is str and git.COMMIT.fullmatch(value), 'COMMIT')
    return value


def _find_receipt(raw):
    found = []
    for line in raw.splitlines():
        timestamp, _, message = line.partition(b' ')
        if message.startswith(_LOG_PREFIX):
            _need(len(message) <= 4096, 'PRODUCER_LOG_RECEIPT_SIZE')
            found.append((timestamp, message[len(_LOG_PREFIX):]))
    _need(len(found) == 1, 'PRODUCER_LOG_RECEIPT_MISSING_OR_AMBIGUOUS')
    timestamp, report = found[0]
    return _server_time(timestamp.decode('ascii')), origin._json_report(report)


def inspect_producer(client, selector, day, *, now):
    """Read one trusted same-repository main run and one positive pre-result receipt."""
    checked_day(day)
    match = _SELECTOR.fullmatch(selector) if type(selector) is str else None
    _need(match is not None, 'PRODUCER_RUN_ID')
    run_id, requested_attempt = match.groups()
    path = '/actions/runs/' + run_id
    run = client.json(path + '/attempts/' + requested_attempt if requested_attempt else path)
    _need(type(run.get('id')) is int and run['id'] == int(run_id) and run.get('url') == API + path and run.get('head_branch') == 'main' and
          run.get('path') == _PRODUCER_WORKFLOW and run.get('event') in ('schedule', 'workflow_dispatch') and
          run.get('status') == 'completed' and run.get('conclusion') == 'success' and
          type(run.get('run_attempt')) is int and run['run_attempt'] > 0 and
          (requested_attempt is None or run['run_attempt'] == int(requested_attempt)), 'PRODUCER_RUN')
    revision = _commit(run.get('head_sha'))
    for name in ('repository', 'head_repository'):
        repo = run.get(name)
        _need(type(repo) is dict and repo.get('id') == int(git.REPO_ID) and repo.get('full_name') == git.REPO,
              'PRODUCER_REPOSITORY')
    jobs = client.json(path + '/jobs?per_page=100&filter=all')
    _need(type(jobs.get('jobs')) is list and type(jobs.get('total_count')) is int and
          1 <= jobs['total_count'] == len(jobs['jobs']) <= 100 and all(type(job) is dict for job in jobs['jobs']),
          'PRODUCER_JOB_LIST')
    job = only_named([item for item in jobs['jobs'] if type(item.get('run_attempt')) is int and
                      item['run_attempt'] == run['run_attempt']], _PRODUCER_JOB)
    job_id = job.get('id')
    _need(type(job_id) is int and job_id > 0 and job.get('run_id') == int(run_id) and
          job.get('url') == API+'/actions/jobs/'+str(job_id) and job.get('head_sha') == revision and
          job.get('status') == 'completed' and job.get('conclusion') == 'success', 'PRODUCER_JOB')
    started, finished = (_server_time(job[name]) for name in ('started_at', 'completed_at'))
    _need(started <= finished <= now, 'PRODUCER_JOB_CLOCK')
    logged, receipt = _find_receipt(client.job_log(str(job_id)))
    _need(set(receipt) == _ORIGIN_FIELDS and receipt['schema'] == _PRODUCER_SCHEMA and receipt['day_jst'] == day and
          receipt['producer_run_id'] == run_id and type(receipt['producer_run_attempt']) is int and
          receipt['producer_run_attempt'] == run['run_attempt'] and receipt['producer_code_commit'] == revision,
          'PRODUCER_RECEIPT_IDENTITY')
    _need(all(type(receipt[name]) is int and 0 <= receipt[name] <= public_shortlists.MAX_RACES for name in _COUNT_FIELDS)
          and all(type(receipt[name]) is int and receipt[name] == 0 for name in
                  ('provider_source_requests', 'target_result_reads_before_freeze')) and
          0 < receipt['new_forecasts'] <= receipt['eligible_card_races'] <= receipt['observed_races'] and
          receipt['new_forecasts'] + receipt['already_retained'] + receipt['held_cards'] == receipt['eligible_card_races'],
          'PRODUCER_RECEIPT_COUNTS')
    _commit(receipt['archive_commit'])
    _commit(receipt['source_note_commit'])
    checked_sha(receipt['source_note_cipher_sha256'])
    _need(started <= clock(receipt['forecasts_frozen_at']) <= logged <= finished, 'PRODUCER_FREEZE_CLOCK')
    return ProducerProof(receipt, job_id, started, logged)


def _cmd(repo, *args, **kwargs):
    return git._cmd(repo, '--no-replace-objects', *args, **kwargs)[1]


def _pin(repo, ref):
    _cmd(repo, 'fetch', '--no-tags', '--filter=blob:none', '--no-recurse-submodules',
         'origin', 'refs/heads/'+ref, timeout=90)
    return _commit(_cmd(repo, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}'))


def _ancestor(repo, earlier, later):
    code, _ = git._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', earlier, later, okay=True)
    _need(code == 0, 'CANONICAL_ARCHIVE_ANCESTRY')


def _entries(repo, revision, path):
    return _cmd(repo, 'ls-tree', '-r', '--format=%(objectmode)%x09%(objectname)%x09%(path)',
                revision, '--', path).splitlines()


def _append_paths(repo, receipt, tip):
    commit, day = receipt['archive_commit'], receipt['day_jst']
    _ancestor(repo, commit, tip)
    parents = _cmd(repo, 'show', '-s', '--format=%P', commit).split()
    _need(len(parents) == 1, 'ARCHIVE_FIRST_PARENT')
    parent, = parents
    changes = _cmd(repo, 'diff-tree', '--no-commit-id', '--no-renames', '-r', '--name-status', parent, commit)
    prefix = note_archive._prefix(day)
    rows = {}
    for line in changes.splitlines():
        state, _, path = line.partition('\t')
        rid = path.removeprefix(prefix).removesuffix('.sealed.json')
        _need(state == 'A' and path == note_archive._path(day, rid) and rid not in rows, 'ARCHIVE_FIRST_ADDITIONS')
        rows[rid] = path
    _need(len(rows) == receipt['new_forecasts'], 'ARCHIVE_ORIGINAL_COUNT')
    at_creation = {entry.rpartition('\t')[-1]:entry for entry in _entries(repo, commit, prefix)}
    current = {entry.rpartition('\t')[-1]:entry for entry in _entries(repo, tip, prefix)}
    for path in rows.values():
        entry = at_creation.get(path, '')
        _need(entry.startswith('100644\t') and entry == current.get(path), 'ARCHIVE_ORIGINAL_CHANGED')
    return rows


def _linked_note(repo, proof, recipient):
    receipt = proof.receipt
    note_tip = _pin(repo, feed.BRANCH)
    revision = receipt['source_note_commit']
    _ancestor(repo, revision, note_tip)
    note = feed.NoteFeedGit(repo)
    index_entries = _entries(repo, revision, 'index.json')
    _need(len(index_entries) == 1 and index_entries[0].startswith('100644\t'), 'NOTE_INDEX_MODE')
    index = feed.checked_index(public._json(note.read(revision, 'index.json')), recipient)
    expected_hash = receipt['source_note_cipher_sha256']
    entries = [entry for entry in index['entries'] if entry['cipher_sha256'] == expected_hash]
    _need(len(entries) == 1, 'NOTE_INDEX_BINDING')
    entry, = entries
    path = 'views/'+expected_hash+'.json'
    views = _entries(repo, revision, path)
    _need(entry['kind'] == 'research' and entry['days'] == [receipt['day_jst']] and
          index['provider_denied'] is False and len(views) == 1 and views[0].startswith('100644\t') and
          views == _entries(repo, note_tip, path) and sha256(note.read(revision, path)).hexdigest() == expected_hash,
          'NOTE_CIPHERTEXT_BINDING')
    created = clock(entry['created_at'])
    _need(proof.started <= created <= clock(receipt['forecasts_frozen_at']), 'NOTE_CIPHERTEXT_CLOCK')
    return created


def read_originals(repo, proof, private, recipient):
    """Read and authenticate every first original from the exact producer append."""
    receipt = proof.receipt
    day, revision = (receipt[name] for name in ('day_jst', 'archive_commit'))
    public_tip = _pin(repo, public.PublicForecastGit.ref)
    paths = _append_paths(repo, receipt, public_tip)
    note_created = _linked_note(repo, proof, recipient)
    git.prefetch_pinned_blobs(repo, revision, set(paths.values()), (note_archive._prefix(day),))
    decrypt = codec.verified_evidence_reader(private)
    originals, cipher_sha = {}, {}
    for rid, path in sorted(paths.items()):
        raw = git.read_blob_bytes(repo, revision, path, max_bytes=public.MAX_BYTES + 1)
        original = note_archive.decode_original(raw, day=day, race_id=rid, decrypt=decrypt)
        header = codec._checked_cipher(raw)
        evidence = original['evidence']
        observed, calculated = (clock(evidence[name]) for name in ('observed_at', 'calculated_at'))
        _need(original['source_note_commit'] == receipt['source_note_commit'] and
              original['source_note_cipher_sha256'] == receipt['source_note_cipher_sha256'] and
              header['observed_at'] == receipt['forecasts_frozen_at'] and
              proof.started <= observed <= note_created <= calculated <= clock(header['observed_at']) and
              observed.astimezone(RACE_TIMEZONE).date().isoformat() == day, 'ORIGINAL_SOURCE_BINDING')
        originals[rid] = original
        cipher_sha[rid] = sha256(raw).hexdigest()
    return originals, dict(origin_cipher_set_sha256=digest(cipher_sha))


def _public_roster(repo, day):
    # The roster and forecast projections live on separate canonical refs.
    # Fetch and read only the roster blob, never a results or payout blob.
    _cmd(repo, 'fetch', '--no-tags', '--depth=1', '--filter=blob:none', '--no-recurse-submodules',
         'origin', RESULT_REF, timeout=90)
    pin = _commit(_cmd(repo, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}'))
    raw = git.read_blob_bytes(repo, pin, f'rosters/{day}.json', max_bytes=MAX_RESULT_BYTES)
    _need(raw is not None, 'PUBLIC_ROSTER_REQUIRED')
    roster = public._json(raw)
    public_site_results.validate_roster(roster, consensus)
    return pin, roster


def _official_inventory(repo, private, day):
    store = official_records.RecordStore(repo, day, partial_read=True)
    meta = store.index['registry']
    return official_records.replay_registry(store.read(meta, private)) if meta is not None else None


def _publish(repo, day, receipt, selections, *, forecasts, store, now, load_official):
    _need(len(selections) == receipt['observed_races'] == receipt['eligible_card_races'],
          'PUBLIC_SITE_COVERAGE')
    parent = store.head()
    _need(parent is not None, 'PUBLIC_REGISTRY_REQUIRED')
    store.fetch(parent)
    raw_registry = store.read_previous(parent, f'forecasts/{day}.json')
    _need(raw_registry is not None, 'PUBLIC_REGISTRY_REQUIRED')
    registry = public.checked(public._json(raw_registry))
    roster_pin, roster = _public_roster(repo, day)
    _need(roster['forecast_asset_sha256'] == sha256(raw_registry).hexdigest(),
          'PUBLIC_ROSTER_FORECAST_SHA_MISMATCH')
    registered = {row['race_id']: row for row in registry['races']}
    rostered = {row['race_id']: row for row in roster['races']}
    _need(registry['day'] == roster['date'] == day and registered.keys() == rostered.keys() == selections.keys(),
          'PUBLIC_REGISTRY_PARTITION')
    _need(clock(roster['generated_at']) <= now(), 'PUBLIC_ROSTER_CLOCK')
    # The published forecast registry omits the official census completeness flag.
    inventory = load_official()
    _need(inventory is not None and inventory['event_day'] == day and inventory['day_inventory_complete'] is True
          and set(inventory['registered_race_ids']) == selections.keys(), 'PUBLIC_OFFICIAL_INVENTORY')
    for rid, row in selections.items():
        proven = rostered[rid]
        _need({rider['number'] for rider in proven['observed_riders']} == set(row['starter_cars']),
              'PUBLIC_STARTER_MISMATCH')
        note, roster_cut = clock(row['cutoff_at']), clock(proven['published_cutoff_at'])
        official_cut = registered[rid]['cutoff_at']
        _need(roster_cut.astimezone(RACE_TIMEZONE).date().isoformat() == day and note <= roster_cut and
              (official_cut is None or
               (clock(official_cut).astimezone(RACE_TIMEZONE).date().isoformat() == day and note <= clock(official_cut))),
              'PUBLIC_OFFICIAL_CUTOFF')
    store.run(['merge-base', '--is-ancestor', receipt['archive_commit'], parent])
    # The archive commit is the fixed input identity across retries. The
    # separately checked public parent must still be current at CAS write.
    proposal = public_shortlists.project_day(day, model_sha256=public_shortlists.MODEL_SHA,
        input_commit=receipt['archive_commit'], published_at=now().isoformat(), races=selections.values())
    return dict(public_writer.publish(repo, proposal, store=store, now=now, expected_head=parent, forecasts=forecasts),
                public_validation_commit=parent, public_roster_commit=roster_pin)


def evaluate(repo, client, producer_run, day, private, recipient, *, now, load_results=None, publish_public=False,
             public_store=None, load_official=None, audit_original_odds=False):
    _need(sum((bool(publish_public), load_results is not None, bool(audit_original_odds))) <= 1, 'PUBLIC_MODE_CONFLICT')
    if audit_original_odds:
        from scripts import keirin_dt_r1_note_quote_audit as quote_audit

        _need(day == quote_audit.DAY and producer_run in (quote_audit.RUN_ID, quote_audit.RUN_ID + '@1'),
              'QUOTE_AUDIT_SCOPE')

    proof = inspect_producer(client, producer_run, day, now=now())
    originals, binding = read_originals(repo, proof, private, recipient)
    r = proof.receipt
    _need(len(originals) == r['new_forecasts'], 'READBACK_COUNT')
    forecasts = {rid:record['forecast'] for rid,record in originals.items()}
    selections = {rid:record['selection'] for rid,record in originals.items()}
    # The scoring contract also validates the entire frozen prediction slate.
    score.score(forecasts, selections, day=day, results=None, now=now())
    observed_lines = Counter(row['evidence']['line_status'] for row in originals.values())
    _need(observed_lines.keys() <= {'KNOWN', 'MISSING', 'CONTESTED', 'PARTIAL_OR_INVALID'}, 'LINE_STATUS')
    ticket_counts = Counter(str(len(row['tickets'])) for row in selections.values())
    report = dict(schema=SCHEMA, scope=score.SCOPE, state='DT_R1_NOTE_ORIGINALS_READBACK_VERIFIED',
                  day_jst=day, producer_run_id=r['producer_run_id'], producer_job_id=proof.job_id,
                  producer_run_attempt=r['producer_run_attempt'],
                  producer_code_commit=r['producer_code_commit'], archive_commit=r['archive_commit'],
                  source_note_commit=r['source_note_commit'], source_note_cipher_sha256=r['source_note_cipher_sha256'],
                  forecasts_frozen_at=r['forecasts_frozen_at'], model_id=public_shortlists.MODEL,
                  model_sha256=public_shortlists.MODEL_SHA,
                  site_observed_races=r['observed_races'], site_eligible_card_races=r['eligible_card_races'],
                  readback_forecasts=len(originals), line_status_counts=dict(observed_lines),
                  lines_known_races=sum(row['evidence']['lines_known'] for row in originals.values()),
                  selected_ticket_count_histogram=dict(ticket_counts),
                  result_snapshot_read=False, target_result_reads_before_readback=0,
                  provider_source_requests=0, state_writes=0, formal_three_way_races=0, production_promoted=False, **binding)
    if audit_original_odds:
        quote_commit = quote_audit.QUOTE_ARCHIVE_COMMIT
        _ancestor(repo, r['archive_commit'], quote_commit)
        _ancestor(repo, quote_commit, _pin(repo, public.PublicForecastGit.ref))
        return dict(report, forecast_time_odds=quote_audit.audit(repo, proof, originals, private, now=now))
    if publish_public:
        store = public_store or public.PublicForecastGit(repo)
        official = load_official or (lambda: _official_inventory(repo, private, day))
        published = _publish(repo, day, r, selections, forecasts=forecasts, store=store, now=now, load_official=official)
        return {**report, **published, 'state_writes': int(published['state'] == 'DT_R1_PUBLIC_PUBLISHED')}
    if load_results is None:
        return report
    pin, snapshots = load_results()
    result_sha, results = snapshots['results']
    roster_sha, rosters = snapshots['rosters']
    metrics = score.score(forecasts, selections, day=day, results=results, roster=rosters, now=now(),
                          allow_distinct_cutoffs=True)
    return dict(report, state='DT_R1_NOTE_ORIGINALS_SCORED' if metrics['common_scorable'] else
                'DT_R1_NOTE_ORIGINALS_WAIT_PUBLIC_RESULTS', result_snapshot_read=True,
                result_snapshot_commit=pin, result_snapshot_sha256=result_sha, roster_snapshot_sha256=roster_sha,
                metrics_scope='THIS_PRODUCER_FORECASTS', metrics=metrics)


def run(*, repo, private_root, owner_public_pem, owner_private_pem, day, producer_run, score_public=False,
        publish_public=False, audit_original_odds=False, pinned_results=None, now=continuation.now_utc):
    _need(sum((bool(score_public), bool(publish_public), bool(audit_original_odds))) <= 1, 'PUBLIC_MODE_CONFLICT')
    _need(pinned_results is None or score_public, 'RESULT_PIN_REQUIRES_SCORE')
    mode = 'study' if pinned_results is None else 'note-auto-score'
    repo, root, day, _, revision = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=day, clock=now, mode=mode)
    recipient = feed.checked_recipient(public._json((repo/'config/keirin-note-recipient.json').read_bytes()))
    with TemporaryDirectory(prefix='dt-r1-note-result-study-', dir=root) as folder:
        work = Path(folder)
        _cmd(work, 'init', '--quiet', '--template=')
        _cmd(work, 'remote', 'add', 'origin', 'https://github.com/'+git.REPO+'.git')
        _cmd(work, 'config', '--local', 'remote.origin.promisor', 'true')
        _cmd(work, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        load_results = None
        if pinned_results is not None:
            result_repo, pin = pinned_results
            load_results = lambda: _published_results_at(result_repo, day, pin)
        elif score_public:
            load_results = lambda: _published_results(work, day)
        report = evaluate(work, GitHubEvidenceClient(), producer_run, day, owner_private_pem, recipient, now=now,
                          load_results=load_results,
                          publish_public=publish_public, audit_original_odds=audit_original_odds,
                          public_store=public.PublicForecastGit(repo) if publish_public else None)
    return dict(report, reader_code_commit=revision, reader_run_id=os.environ['GITHUB_RUN_ID'])


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--owner-public-pem', type=Path, required=True)
    parser.add_argument('--day', required=True)
    parser.add_argument('--producer-run', required=True, help='Producer run ID or exact RUN@ATTEMPT')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--score-public', action='store_true')
    mode.add_argument('--publish-public', action='store_true')
    mode.add_argument('--audit-original-odds', action='store_true')
    args = parser.parse_args()
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(args), owner_private_pem=private)
    except (ValueError, OSError, TypeError, KeyError) as error:
        reason = str(error)
        if not re.fullmatch(r'(?:DT_R1_NOTE_SETTLE_|DT_R1_NOTE_QUOTE_AUDIT_|GITHUB_EVIDENCE_)[A-Z0-9_]{1,110}', reason):
            reason = 'DT_R1_NOTE_SETTLE_UNVERIFIED'
        print(json.dumps(dict(schema=SCHEMA, state='HOLD_DT_R1_NOTE_SETTLEMENT', reason=reason)))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
