"""Score a previously sealed DT-R1 supplement using the saved two-provider results."""

import argparse
import json
import os
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from race_ai import keirin_github_origin_evidence as origin
from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_run_history as codec
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_public_forecasts as public_forecasts
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1 import public_shortlists
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest, validate_forecast
from scripts import keirin_dt_r1_blind_day as blind
from scripts import keirin_dt_r1_future_settle as official_settlement
from scripts import keirin_official_nationwide_continuation as continuation
from scripts import keirin_publish_dt_r1_shortlists as public_dt_r1


SCHEMA = 'DT_R1_BLIND_DAY_LINE_HOLD_RESULT_REFERENCE_V1'
RESULT_REF = 'refs/heads/state/keirin-public-results'
MAX_RESULT_BYTES = 2_000_000


def _need(ok, reason):
    if not ok:
        raise ValueError('DT_R1_LINE_HOLD_SETTLE_' + reason)


def restore(client, producer_run, day, private, *, now):
    """Authenticate both immutable uploads from the same protected forecast job."""
    bundle = client.read_run_bundle(producer_run, policy=blind._RESCORE_POLICY)
    reader = origin._bundle(bundle['readback'], role='readback', policy=blind._RESCORE_POLICY)
    producer = bundle['producer']
    report = reader['report']
    _need(str(reader['run_id']) == producer_run and reader['commit'] == report['reader_code_commit'] and
          all(producer[key] == bundle['readback'][key] for key in ('run', 'job')) and
          all(bundle[role]['run'].get('status') == 'completed' and
              bundle[role]['run'].get('conclusion') == 'success' for role in ('producer', 'readback')) and
          reader['started_at'] <= origin._time(producer['artifact']['created_at']) <= reader['completed_at'] <= now,
          'PRODUCER_LINEAGE')
    expected = dict(schema=blind.LINE_HOLD_SCHEMA, scope=blind.LINE_HOLD_SCOPE, day_jst=day,
        model_sha256=public_shortlists.MODEL_SHA, state='LINE_HOLD_BLIND_FORECASTS_FROZEN',
        reader_run_id=producer_run, production_promoted=False)
    _need(all(report[key] == expected[key] for key in expected) and type(report['forecast_races']) is int and
          0 < report['forecast_races'] <= report['registered_races'] and
          all(type(report[key]) is int and report[key] == 0 for key in (
              'results_read', 'target_result_reads_before_freeze', 'provider_source_requests', 'state_writes',
              'prospective_forecasts')), 'PRODUCER_RECEIPT')
    frozen_at = report['forecasts_frozen_at']
    frozen = clock(frozen_at)
    _need(reader['started_at'] <= frozen <= reader['completed_at'], 'PRODUCER_FREEZE_CLOCK')
    raw = blind._cipher_member(producer)
    envelope = origin._json_report(raw)
    _need(sha256(raw).hexdigest() == checked_sha(report['forecast_cipher_sha256']) and
          envelope['day_jst'] == day and envelope['observed_at'] == frozen_at, 'PRODUCER_CIPHER')
    doc = codec.decrypt_evidence(raw, private)
    forecasts, selections, sources = doc['forecasts'], doc['selections'], doc['source_evidence']
    _need(digest(doc) == checked_sha(report['packet_sha256']) and
          all(doc[key] == report[key] for key in ('schema', 'scope', 'day_jst', 'model_sha256',
              'source_archive_commit', 'line_hold_source_run_id', 'forecasts_frozen_at')) and
          doc['safe_report'] == {key: report[key] for key in ('day_jst', 'registered_races', 'forecast_races',
              'source_cards_verified', 'source_cards_held', 'forecast_holds')} and
          len(forecasts) == report['forecast_races'] and forecasts.keys() == selections.keys() == sources.keys(),
          'PRIVATE_FORECAST_PACKET')
    for rid, forecast in forecasts.items():
        forecast = validate_forecast(forecast)
        selection, source = selections[rid], sources[rid]
        _need(forecast['race_id'] == selection['race_id'] == rid and forecast['day'] == day and
              forecast['cohort'] == 'retrospective' and forecast['model_sha256'] == public_shortlists.MODEL_SHA and
              forecast['source_attestation_sha256'] == checked_sha(source['receipt_sha256']) and
              source['capture_run_id'] == report['line_hold_source_run_id'] and
              source['store_sha'] == report['source_registry_archive_commit'] and
              clock(selection['source_at']) <= clock(source['readback_at']) <= clock(source['inputs_as_of']) <=
              clock(source['calculated_at']) <= clock(selection['selected_at']) <= frozen and
              clock(source['inputs_as_of']) <= clock(selection['cutoff_at']) - timedelta(minutes=15),
              'FROZEN_SOURCE_BINDING')
    return doc, report


def _published_results(repo, day):
    """Read both existing public projections at one immutable state commit."""
    archive._cmd(repo, 'fetch', '--no-tags', '--depth=1', 'origin', RESULT_REF)
    pin = archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'FETCH_HEAD^{commit}')[1]
    return _published_results_at(repo, day, pin)


def _published_results_at(repo, day, pin):
    _need(archive.COMMIT.fullmatch(pin), 'PUBLIC_RESULT_ARCHIVE_PIN')
    snapshots = {}
    for kind in ('results', 'rosters'):
        raw = archive.read_blob_bytes(repo, pin, f'{kind}/{day}.json', max_bytes=MAX_RESULT_BYTES)
        snapshots[kind] = (sha256(raw).hexdigest(), json.loads(raw)) if raw is not None else (None, None)
    return pin, snapshots


def evaluate(client, producer_run, day, private, *, load_results, now):
    from research.chatgpt_dt_r1 import line_hold_public_score

    doc, receipt = restore(client, producer_run, day, private, now=now())
    forecasts, selections = doc['forecasts'], doc['selections']
    line_hold_public_score.score(forecasts, selections, day=day, results=None, now=now())
    pin, snapshots = load_results()
    result_sha, packet = snapshots['results']
    roster_sha, roster = snapshots['rosters']
    scored = line_hold_public_score.score(forecasts, selections, day=day, results=packet, roster=roster, now=now(),
                                         allow_distinct_cutoffs=True)
    return dict(scored, schema=SCHEMA, day_jst=day, registered_races=receipt['registered_races'],
        forecast_races=receipt['forecast_races'], producer_run_id=producer_run, model_sha256=receipt['model_sha256'],
        forecast_cipher_sha256=receipt['forecast_cipher_sha256'], forecasts_frozen_at=receipt['forecasts_frozen_at'],
        forecast_packet_sha256=receipt['packet_sha256'], result_snapshot_commit=pin,
        result_snapshot_sha256=result_sha, roster_snapshot_sha256=roster_sha,
        provider_source_requests=0, new_forecasts=0, state_writes=0, production_promoted=False)


def _publish_day(repo, work, client, producer_run, public_base_run, day, private, now):
    from research.chatgpt_dt_r1 import blind_public_day

    normal, normal_forecasts, normal_receipt = blind._restore_private_projection(client, public_base_run, day, private, now)
    supplement, supplement_receipt = restore(client, producer_run, day, private, now=now())
    archive._cmd(work, 'config', '--local', 'remote.origin.promisor', 'true')
    archive._cmd(work, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
    current = records.fetch_partial_head(work, with_ancestry=True)
    source = blind._frozen_source(work, day, normal_receipt['source_archive_commit'], current)
    registered = sorted(official_settlement._load_registry(source, private)['registered_race_ids'])
    blind._verify_frozen_races(normal, normal_forecasts, normal_receipt, registered, source.index['originals'])
    store = public_forecasts.PublicForecastGit(repo)
    public_parent = store.head()
    _need(public_parent is not None, 'PUBLIC_FORECAST_PARENT')
    proposal = blind_public_day.project(day, normal, normal_forecasts, supplement,
        input_commit=public_parent, published_at=now().isoformat())
    published = public_dt_r1.publish(repo, proposal, store=store, now=now,
        forecasts=normal_forecasts | supplement['forecasts'])
    return dict(published, registered_races=len(registered), primary_forecasts=len(normal_forecasts),
        supplemented_forecasts=supplement_receipt['forecast_races'], primary_producer_run_id=public_base_run,
        supplement_producer_run_id=producer_run, target_result_reads=0)


def run(*, repo, private_root, owner_public_pem, owner_private_pem, day, producer_run, public_base_run=None,
        now=continuation.now_utc):
    repo, root, day, _, revision = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=day, clock=now, mode='study')
    with TemporaryDirectory(prefix='dt-r1-line-hold-score-', dir=root) as folder:
        work = Path(folder)
        archive._cmd(work, 'init', '--quiet', '--template=')
        archive._cmd(work, 'remote', 'add', 'origin', f'https://github.com/{archive.REPO}.git')
        client = GitHubEvidenceClient()
        if public_base_run is None:
            report = evaluate(client, producer_run, day, owner_private_pem,
                              load_results=lambda: _published_results(work, day), now=now)
        else:
            report = _publish_day(repo, work, client, producer_run, public_base_run, day, owner_private_pem, now)
    return dict(report, reader_code_commit=revision, reader_run_id=os.environ['GITHUB_RUN_ID'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--private-root', required=True, type=Path)
    parser.add_argument('--owner-public-pem', required=True, type=Path)
    parser.add_argument('--day', required=True)
    parser.add_argument('--producer-run', required=True)
    parser.add_argument('--public-base-run', help='Publish only when this base run and supplement cover the full registry')
    args = parser.parse_args()
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(args), owner_private_pem=private)
    except (ValueError, OSError, KeyError, TypeError) as error:
        reason = str(error)
        if not reason.startswith('DT_R1_LINE_HOLD_SETTLE_') or not reason.isascii() or not reason.replace('_', '').isalnum():
            reason = 'DT_R1_LINE_HOLD_SETTLE_UNVERIFIED'
        print(json.dumps(dict(schema=SCHEMA, state='HOLD_LINE_HOLD_SETTLEMENT', reason=reason)))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
