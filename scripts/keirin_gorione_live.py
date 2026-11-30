"""Freeze, independently replay, publish or settle the separate GORIONE arm."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai import keirin_market_quote_archive as market_archive
from race_ai import keirin_public_forecasts as public
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1 import back_auxiliary_prospective as comparison
from research.chatgpt_dt_r1 import gorione
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, clock, digest
from scripts import keirin_dt_r1_back_auxiliary_prospective as proof
from scripts import keirin_dt_r1_future_settle as settlement
from scripts import keirin_dt_r1_future_shadow as shadow
from scripts import keirin_official_nationwide_continuation as continuation


SCHEMA = 'RACE_AI_KEIRIN_GORIONE_PROSPECTIVE_V1'
SCOPE = 'SAME_OFFICIAL_CARD_GORIONE_PROSPECTIVE_RESEARCH'
SAVED = 'GORIONE_PROSPECTIVE_CIPHER_SAVED'
READY = 'GORIONE_PROSPECTIVE_INDEPENDENT_READBACK'
ARCHIVE_ROOT = 'research/chatgpt-dt-r1/gorione/v1'


def _scope(day, base_producer, report):
    return dict(schema=SCHEMA, scope=SCOPE, day_jst=day, base_producer_run_id=base_producer,
                base_model_sha256=gorione.ARM_PINS['frozen_dt_r1'], model_sha256={gorione.MODEL: gorione.MODEL_SHA},
                registered_races=report['registered_races'], forecast_races=report['forecast_races'])


def _race_forecasts(source, baseline, *, repo, model_cipher, private, client, now, deadline, saved=None):
    trained, venues = shadow.load_frozen(repo)
    candidate = gorione.load_encrypted_model(model_cipher, private)
    gorione.need(candidate.feature_names == trained.feature_names, 'SHARED_MODEL_SCHEMA')
    cache = {}
    history = OfficialHistory(source, private)
    forecasts = {}
    records.prefetch_original_sources(source, sorted(baseline))
    for rid, comparator in sorted(baseline.items()):
        gorione.need(now() <= deadline, 'T15')
        payload = source.read(source.index['originals'][rid], private)
        original, _ = records.admit_original(source, payload, private, origin_client=client, packet_cache=cache)
        row, at, _ = shadow._candidate(store=source, payload=payload, original=original,
            trained=trained, venues=venues, private=private, client=client, cache=cache,
            clock=lambda: clock(comparator['prediction_at']), official_history=history)
        gorione.need(clock(at) == clock(comparator['prediction_at']), 'INPUT_CLOCK')
        prediction_at = saved[rid]['prediction_at'] if saved is not None else now().isoformat()
        forecasts[rid] = gorione.predict(candidate, row, comparator, prediction_at=prediction_at)
    return gorione.checked_arms(baseline, forecasts)[gorione.MODEL]


def _read_odds(repo, day, private, *, pinned=None):
    """Read the admitted, owner-encrypted pre-race quotes at an exact Git SHA."""
    store = public.PublicForecastGit(repo)
    head = pinned or store.head()
    if head is None:
        return None, None
    gorione.need(archive.COMMIT.fullmatch(head), 'ODDS_BOOK_COMMIT')
    store.run(['fetch', '--no-tags', '--depth=1', store.remote, head])
    return head, market_archive.read(store, head, day, private)


def _market_choices(baseline, forecasts, frozen_at, book, *, legacy=False):
    return [gorione.market_pair(forecasts[rid], baseline[rid], frozen_at, book, legacy=legacy) for rid in sorted(forecasts)]


def freeze(source, baseline, headers, *, repo, model_cipher, private, key, client, destination, now, deadline):
    forecasts = _race_forecasts(source, baseline, repo=repo, model_cipher=model_cipher,
        private=private, client=client, now=now, deadline=deadline)
    book_commit, book = _read_odds(repo, headers['day_jst'], private)
    frozen = now()
    gorione.need(frozen <= deadline, 'T15')
    headers = dict(headers, forecasts_frozen_at=frozen.isoformat())
    packet = dict(headers, arms={gorione.MODEL: forecasts},
                  market=dict(book_commit=book_commit, selection_policy=gorione.offers.UPSET_POLICY,
                              rows=_market_choices(baseline, forecasts, frozen.isoformat(), book)),
                  safe_report={key: headers[key] for key in proof._COHORT_FIELDS})
    cipher = codec.seal_evidence(packet, key, headers['day_jst'], headers['forecasts_frozen_at'])
    gorione.need(now() <= deadline, 'T15')
    with destination.open('xb') as handle:
        handle.write(cipher)
        handle.flush()
        os.fsync(handle.fileno())
    gorione.need(now() <= deadline, 'T15')
    return dict(headers, state=SAVED, forecast_cipher_sha256=sha256(cipher).hexdigest(),
                packet_sha256=digest(packet), target_result_reads=0, new_forecasts=len(forecasts),
                provider_source_requests=0, state_writes=0, production_promoted=False)


def publish_rows(repo, day, source_pin, forecasts, frozen_at, now, *, baseline, baseline_frozen_at, market=None):
    rows = market['rows'] if market is not None else [
        gorione.select_pair(forecast, baseline[rid], frozen_at, baseline_frozen_at) for rid, forecast in forecasts.items()]
    gorione.need(all(now() < clock(row['cutoff_at']) for row in rows), 'PUBLICATION_CUTOFF')
    policy = gorione.ODDS_POLICY if market is not None else gorione.POLICY
    packet = gorione.project_day(day, source_pin, now().isoformat(), rows, policy=policy)
    return public._append_candidates(repo, packet, gorione.MODEL, gorione.checked, 'GORIONE_PUBLIC', None)


def retain(repo, day, packet, *, key, private, observed_at, result_pin=None):
    """Create once on the existing encrypted Git branch and read back the exact bytes."""
    gorione.need(checked_day(day).isoformat() == day and (result_pin is None or archive.SHA.fullmatch(result_pin)),
                 'RETENTION_IDENTITY')
    relative = 'original' if result_pin is None else f'scores/{result_pin}'
    path = f'{ARCHIVE_ROOT}/{day}/{relative}.sealed.json'
    raw = codec.seal_evidence(packet, key, day, observed_at)
    for _ in range(3):
        head = records.fetch_partial_head(repo)
        previous = archive.read_blob_bytes(repo, head, path, max_bytes=codec.MAX_CIPHER_BYTES)
        if previous is not None:
            gorione.need(codec._canonical(codec.decrypt_evidence(previous, private)) == codec._canonical(packet),
                         'RETENTION_ORIGINAL_CHANGED')
            return head
        status, _ = archive._push_archive_files(repo, head, {path: raw}, f'archive(keirin): sealed GORIONE {day} {relative}')
        if status == 0:
            observed = records.fetch_partial_head(repo)
            gorione.need(archive.read_blob_bytes(repo, observed, path, max_bytes=codec.MAX_CIPHER_BYTES) == raw,
                         'RETENTION_READBACK')
            return observed
    raise ValueError('GORIONE_RETENTION_CONCURRENT_WRITE')


def _score_offered(rows, outcomes):
    verified = {row['race_id']: row['top3'] for row in outcomes if row['result_status'] == 'VERIFIED_NORMAL'}
    scores = {arm: {market: dict(scored=0, hits=0, quoted=0) for market in ('trifecta', 'exacta')}
              for arm in gorione.ARM_PINS}
    for row in rows:
        official = verified.get(row['race_id'])
        if official is None:
            continue
        for arm, offer in ((gorione.MODEL, row), ('frozen_dt_r1', row['dt_r1'])):
            for market, key, target in (('trifecta', 'tickets', official), ('exacta', 'exacta_top2', official[:2])):
                bucket = scores[arm][market]
                bucket['scored'] += 1
                bucket['hits'] += int(target in offer[key])
                bucket['quoted'] += int(market == 'trifecta' and offer.get('odds') is not None)
    return scores


def evaluate(current, source, races, baseline, headers, *, repo, model_cipher, private, key, client,
             producer, readback, publish, now, earliest, deadline, baseline_frozen_at):
    scope = {k: v for k, v in headers.items() if k not in proof._BASE_FIELDS}
    doc, lineage = proof._restore_trial(client, producer, private, gorione, now, scope=scope,
                                        saved_state=SAVED, optional_fields=('market',))
    gorione.need(all(doc[key] == headers[key] for key in proof._BASE_FIELDS) and
                 set(doc['arms']) == {gorione.MODEL}, 'SEALED_SOURCE_BINDING')
    arms = gorione.checked_arms(baseline, doc['arms'][gorione.MODEL])
    forecasts, frozen_at = arms[gorione.MODEL], doc['forecasts_frozen_at']
    market = doc.get('market')
    if market is not None:
        gorione.need(type(market) is dict and set(market) in (
            {'book_commit', 'rows'}, {'book_commit', 'rows', 'selection_policy'}) and
            market.get('selection_policy', gorione.offers.UPSET_POLICY) == gorione.offers.UPSET_POLICY, 'MARKET_EVIDENCE')
        gorione.project_day(current.day, source.head, frozen_at, market['rows'], policy=gorione.ODDS_POLICY)
    gorione.need(clock(frozen_at) <= clock(lineage['server_witness_at']) <= deadline and all(
        clock(lineage['producer_started_at']) <= clock(item['prediction_at']) <= clock(frozen_at)
        for item in forecasts.values()), 'PRODUCER_SERVER_T15')
    safe = dict(headers, producer_run_id=producer, forecast_cipher_sha256=lineage['forecast_cipher_sha256'],
        packet_sha256=lineage['packet_sha256'], forecasts_frozen_at=frozen_at,
        server_witness_at=lineage['server_witness_at'], provider_source_requests=0,
        new_forecasts=0, state_writes=0, production_promoted=False)
    if readback is None:
        replay = _race_forecasts(source, baseline, repo=repo, model_cipher=model_cipher, private=private,
            client=client, now=now, deadline=deadline, saved=forecasts)
        if market is not None:
            book_pin = market['book_commit']
            book = _read_odds(repo, current.day, private, pinned=book_pin)[1] if book_pin is not None else None
            gorione.need(market['rows'] == _market_choices(baseline, replay, frozen_at, book,
                legacy='selection_policy' not in market), 'INDEPENDENT_MARKET_REPLAY')
        observed = now()
        gorione.need(digest(replay) == digest(forecasts) and observed <= deadline, 'INDEPENDENT_REPLAY_OR_T15')
        return dict(safe, state=READY, readback_verified_at=observed.isoformat(), target_result_reads=0,
                    target_result_lookups=0, common_scorable=0)
    witness = proof._authenticate_independent_readback(client, readback, producer=lineage,
        expected=safe, latest=deadline, ready_state=READY)
    if publish:
        retained = retain(repo, current.day, dict(doc, arms=arms, baseline_frozen_at=baseline_frozen_at, **witness),
                          key=key, private=private, observed_at=witness['independent_readback_completed_at'])
        published = publish_rows(repo, current.day, source.head, forecasts, frozen_at, now,
                                 baseline=arms['frozen_dt_r1'], baseline_frozen_at=baseline_frozen_at, market=market)
        return {**safe, **witness, **published, 'state_writes': int(published['state'] == 'GORIONE_PUBLIC_UPDATED'),
                'target_result_reads': 0, 'original_archive_commit': retained}
    gorione.need(earliest <= now(), 'SCORE_BEFORE_FIRST_CUTOFF')
    settlement._prefetch_result_ciphers(current, races)
    outcomes = [settlement._result_row(current, rid, private, source.index['originals'].get(rid), now())
                for rid in races]
    metrics = comparison.score(arms, outcomes, pins=gorione.ARM_PINS, separate_input_clock=True)
    if market is not None:
        metrics['offered'] = _score_offered(market['rows'], outcomes)
    revisions = {rid: current.index['results'].get(rid, []) for rid in races}
    revision_pin = digest(revisions)
    score = dict(headers, **witness, metrics=metrics, result_revisions=revisions, result_revision_sha256=revision_pin,
                 safe_report=dict(day_jst=current.day, common_scorable=metrics['common_scorable']))
    retained = retain(repo, current.day, score, key=key, private=private, observed_at=now().isoformat(),
                      result_pin=revision_pin)
    return dict(safe, **witness, metrics=metrics, common_scorable=metrics['common_scorable'],
                state='GORIONE_PROSPECTIVE_SCORED', result_archive_commit=current.head,
                score_archive_commit=retained, result_revision_sha256=revision_pin,
                target_result_reads=sum(bool(current.index['results'].get(rid)) for rid in races))


def run(*, repo, private_root, owner_public_pem, owner_private_pem, day, base_producer,
        model_cipher=None, cipher_output=None, rescore_producer=None, readback_run=None,
        publish=False, now=continuation.now_utc):
    ids = [v for v in (base_producer, rescore_producer, readback_run) if v is not None]
    gorione.need(gorione.FIRST_DAY <= checked_day(day).isoformat() <= now().astimezone(RACE_TIMEZONE).date().isoformat()
        and base_producer is not None and all(archive.RUN.fullmatch(v) for v in ids) and len(ids) == len(set(ids))
        and ((cipher_output is not None and rescore_producer is None and readback_run is None and not publish)
             or (cipher_output is None and rescore_producer is not None and (readback_run is not None or not publish)))
        and (readback_run is not None or model_cipher is not None), 'ARGUMENTS')
    repo, root, day, key, revision = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=day, clock=now, mode='study')
    with TemporaryDirectory(prefix='gorione-prospective-', dir=root) as folder:
        work = Path(folder)
        archive._cmd(work, 'init', '--quiet', '--template=')
        archive._cmd(work, 'remote', 'add', 'origin', f'https://github.com/{archive.REPO}.git')
        archive._cmd(work, 'config', '--local', 'remote.origin.promisor', 'true')
        archive._cmd(work, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        head = records.fetch_partial_head(work, with_ancestry=True)
        current = records.RecordStore(work, day, index_commit=head, reuse_owner_key=True)
        client = GitHubEvidenceClient()
        source, races, baseline, base_report = proof._restore_base(current, repo=work,
            private=owner_private_pem, client=client, now=now, base_run=base_producer)
        earliest = min(clock(f['cutoff_at']) for f in baseline.values())
        deadline = earliest - gorione.MARGIN
        headers = dict(_scope(day, base_producer, base_report), **proof._base_pins(base_report))
        if cipher_output is not None:
            report = freeze(source, baseline, headers, repo=repo, model_cipher=model_cipher,
                private=owner_private_pem, key=key, client=client, destination=cipher_output,
                now=now, deadline=deadline)
        else:
            report = evaluate(current, source, races, baseline, headers, repo=repo, model_cipher=model_cipher,
                private=owner_private_pem, key=key, client=client, producer=rescore_producer, readback=readback_run,
                publish=publish, now=now, earliest=earliest, deadline=deadline,
                baseline_frozen_at=base_report['forecasts_frozen_at'])
    return dict(report, reader_code_commit=revision, reader_run_id=os.environ['GITHUB_RUN_ID'])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--owner-public-pem', type=Path, required=True)
    parser.add_argument('--day', required=True)
    parser.add_argument('--base-producer', required=True)
    parser.add_argument('--model-cipher', type=Path)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument('--cipher-output', type=Path)
    operation.add_argument('--rescore-producer')
    parser.add_argument('--readback-run')
    parser.add_argument('--publish', action='store_true')
    args = parser.parse_args(argv)
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(args), owner_private_pem=private)
    except (ValueError, OSError, KeyError, TypeError) as error:
        reason = str(error)
        if type(error) not in (ValueError, settlement.SettlementError) or not (
                reason.startswith('GORIONE_') and reason.replace('_', '').isalnum()):
            reason = 'GORIONE_SOURCE_MODEL_OR_RUNTIME_UNVERIFIED'
        print(json.dumps(dict(schema=SCHEMA, scope=SCOPE, state='HOLD_GORIONE_PROSPECTIVE',
                              reason=reason, production_promoted=False)))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
