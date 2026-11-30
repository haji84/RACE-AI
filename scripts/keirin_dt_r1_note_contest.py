"""Independently witness and score an encrypted Site DT-R1 contest comparison."""

from argparse import ArgumentParser
from collections import Counter
from math import fsum
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from race_ai import keirin_github_origin_evidence as evidence
from race_ai import keirin_nationwide_cipher_history as git
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1 import public_shortlists
from research.chatgpt_dt_r1.contest_site_shadow import replay_contest_comparison as _replay
from research.chatgpt_dt_r1 import site_official_history as site
from research.chatgpt_dt_r1.pipeline import summarize_predictions
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, clock, digest
from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay
from scripts import keirin_dt_r1_blind_day as blind
from scripts import keirin_dt_r1_future_readback as readback
from scripts import keirin_dt_r1_future_settle as settlement
from scripts import keirin_dt_r1_note_settle as note
from scripts import keirin_official_nationwide_continuation as continuation
from scripts.keirin_dt_r1_line_relationship_prospective import _write_cipher
from scripts.keirin_dt_r1_site_official_history import _official_card


SCHEMA = 'DT_R1_NOTE_CONTEST_COMPARATOR_V1'
READY = 'NOTE_CONTEST_READY_FOR_OFFICIAL_RESULTS'
HOLD = 'HOLD_NOTE_CONTEST_NO_VERIFIABLE_PAIR'
ARMS = ('direct', 'contest_uniform')


def _need(ok, reason):
    if not ok:
        raise ValueError('DT_R1_NOTE_CONTEST_' + reason)


def _binding(proof, bindings):
    receipt = proof.receipt
    return dict(schema=SCHEMA, day_jst=receipt['day_jst'], model_sha256=public_shortlists.MODEL_SHA,
                producer_run_id=receipt['producer_run_id'], producer_run_attempt=receipt['producer_run_attempt'],
                producer_job_id=proof.job_id, forecast_archive_commit=receipt['archive_commit'],
                origin_cipher_set_sha256=bindings['origin_cipher_set_sha256'],
                forecasts_frozen_at=receipt['forecasts_frozen_at'],
                producer_server_receipt_at=proof.logged.isoformat(), observed_site_races=receipt['observed_races'],
                new_forecasts=0, production_promoted=False, provider_source_requests=0)


def replay_and_report(source, *, replay, client, private, proof, originals, bindings, as_of, verified_at):
    """Rebuild the candidates from the first original and verify the official roster."""
    _need(proof.logged <= as_of, 'READBACK_BEFORE_PRODUCER')
    candidates = {rid: row for rid, row in originals.items() if 'contest_comparison' in row}
    marked = sum(row['evidence']['line_status'] == 'CONTESTED' for row in originals.values())
    holds = Counter()
    if marked > len(candidates):
        holds['CONTEST_MARK_WITHOUT_SAVED_PAIR'] = marked-len(candidates)
    eligible = {}
    for rid, original in sorted(candidates.items()):
        if source is None or rid not in source.index['originals']:
            holds['OFFICIAL_ORIGINAL_MISSING'] += 1
            continue
        meta = source.index['originals'][rid]
        deadline = site.comparison_deadline(original['evidence']['published_cutoff_at'], meta['cutoff_at'])
        if as_of > deadline:
            holds['EARLIER_CUTOFF_MARGIN_PASSED'] += 1
        elif clock(meta['observed_at']) > as_of:
            holds['OFFICIAL_ORIGINAL_AFTER_READBACK_START'] += 1
        else:
            eligible[rid] = deadline

    pairs = {}
    if eligible:
        records.prefetch_original_sources(source, sorted(eligible))
        cache = {}
        for rid in eligible:
            original = candidates[rid]
            try:
                official, witness = _official_card(source, rid, private, client, cache)
                _need(official['competition'] != 'GIRLS', 'OFFICIAL_CONTEST_ELIGIBILITY')
                target = site._target(original, official, witness, proof.logged.isoformat(), as_of.isoformat())
            except git.GitCipherArchiveError:
                raise
            except (ValueError, TypeError, KeyError):
                holds['OFFICIAL_ROSTER_OR_TIMESTAMP_UNVERIFIED'] += 1
                continue
            try:
                arms = _replay(replay, original)
                _need(arms.keys() == set(ARMS) and arms['direct'] == original['forecast'] and
                      all(arm['model_sha256'] == public_shortlists.MODEL_SHA and arm['race_id'] == rid and
                          arm['starters'] == arms['direct']['starters'] for arm in arms.values()),
                      'REPLAY_FORECAST_IDENTITY')
            except (ValueError, TypeError, KeyError):
                holds['CANDIDATE_REPLAY_UNVERIFIED'] += 1
                continue
            pairs[rid] = dict(arms=arms, site_cutoff=original['evidence']['published_cutoff_at'],
                              official_cutoff=target['cutoff_at'], source_sha256=target['source_attestation_sha256'],
                              official_original_sha256=source.index['originals'][rid]['evidence_sha256'])

    observed = verified_at()
    _need(as_of <= observed, 'READBACK_CLOCK')
    for rid in tuple(pairs):
        if observed > eligible[rid]:
            holds['EARLIER_CUTOFF_MARGIN_PASSED'] += 1
            del pairs[rid]
    _need(len(pairs)+sum(holds.values()) == marked, 'CONTEST_COUNTS')
    report = dict(_binding(proof, bindings), state=READY if pairs else HOLD,
                  source_archive_commit=source.head if source is not None else None,
                  marked_contest_races=marked, direct_originals=len(originals), contest_pairs_saved=len(candidates),
                  independently_replayed_pairs=len(pairs), held_pairs=dict(sorted(holds.items())),
                  pair_snapshot_sha256=digest(pairs),
                  assessment_at=as_of.isoformat(), readback_verified_at=observed.isoformat(),
                  target_result_reads=0, target_result_lookups=0, state_writes=0)
    return report, pairs


def authenticated_readback(client, run_id, proof, at):
    """Obtain the distinct completed protected job's receipt and server clocks."""
    _need(run_id != proof.receipt['producer_run_id'], 'DISTINCT_READER_JOB')
    witness = readback.fetch_report(client, run_id)
    report, packet = witness['report'], witness['packet']
    _need(str(witness['run_id']) == run_id == report['reader_run_id'] and witness['job_id'] != proof.job_id and
          witness['commit'] == report['reader_code_commit'] and packet['run']['status'] == 'completed' and
          packet['run']['conclusion'] == 'success', 'INDEPENDENT_READBACK_LINEAGE')
    _need(report['schema'] == SCHEMA and report['state'] == READY and
          type(report['independently_replayed_pairs']) is int and report['independently_replayed_pairs'] > 0 and
          type(report['source_archive_commit']) is str and git.COMMIT.fullmatch(report['source_archive_commit']) and
          report['target_result_reads'] == report['target_result_lookups'] == 0, 'READY_READBACK_REQUIRED')
    uploaded = evidence._time(packet['artifact']['created_at'])
    _need(proof.logged <= witness['started_at'] <= clock(report['assessment_at']) <=
          clock(report['readback_verified_at']) <= uploaded <= witness['completed_at'] <= at,
          'INDEPENDENT_READBACK_CLOCK')
    return witness


def verify_replay_receipt(witness, reconstructed, proof, pairs):
    report = witness['report']
    _need(report == dict(reconstructed, reader_run_id=str(witness['run_id']),
                        reader_code_commit=witness['commit']) and reconstructed['state'] == READY and
          len(pairs) == reconstructed['independently_replayed_pairs'] > 0 and
          reconstructed['pair_snapshot_sha256'] == digest(pairs), 'INDEPENDENT_READBACK_BINDING')
    deadline = min(site.comparison_deadline(pair['site_cutoff'], pair['official_cutoff'])
                   for pair in pairs.values())
    _need(clock(proof.receipt['forecasts_frozen_at']) <= proof.logged <=
          witness['completed_at'] <= deadline, 'INDEPENDENT_SERVER_T15')


def _exacta_brier(forecasts, common):
    losses = []
    for row in common:
        tickets = forecasts[row['race_id']]['exactas']
        target = row['top3'][:2]
        losses.append(fsum((ticket['probability'] - (ticket['cars'] == target)) ** 2 for ticket in tickets))
    return fsum(losses)/len(losses) if losses else None


def score_closed(current, source, pairs, private, *, at):
    closed = [rid for rid, pair in pairs.items() if
              max(clock(pair['site_cutoff']), clock(pair['official_cutoff'])) < at]
    _need(closed, 'SCORE_BEFORE_FIRST_CUTOFF')
    settlement._prefetch_result_ciphers(current, closed)
    outcomes = [settlement._result_row(current, rid, private, source.index['originals'][rid], at)
                for rid in closed]
    common = [dict(row, day=current.day) for row in outcomes if row['result_status'] == 'VERIFIED_NORMAL']
    forecasts = {arm: {rid: pair['arms'][arm] for rid, pair in pairs.items()} for arm in ARMS}
    metrics, proper = {}, {}
    for arm, predicted in forecasts.items():
        rows = [dict(row, input_sha256=predicted[row['race_id']]['input_sha256']) for row in common]
        metrics[arm] = summarize_predictions(predicted.values(), rows)
        _need(metrics[arm]['predicted_evaluable'] == len(common), 'COMMON_OUTCOME_DENOMINATOR')
        proper[arm] = dict(metrics[arm].pop('proper_scores'), exacta_brier=_exacta_brier(predicted, common))
    states = Counter(row['result_status'] for row in outcomes)
    if len(closed) < len(pairs):
        states['BEFORE_CUTOFF'] = len(pairs)-len(closed)
    paired = settlement._paired_one_point(common, baseline='direct', baseline_forecasts=forecasts['direct'],
        comparison='contest_uniform', comparison_forecasts=forecasts['contest_uniform'])
    return dict(common_scorable=len(common), arms=metrics, paired_one_point=paired,
        result_states=dict(sorted(states.items())), target_result_lookups=len(closed),
        target_result_reads=sum(bool(current.index['results'].get(rid)) for rid in closed)), proper


def score_receipt(pins, measured, proper, public, destination, *, at):
    count = measured['common_scorable']
    safe = {key: measured[key] for key in
            ('common_scorable', 'result_states', 'target_result_lookups', 'target_result_reads')}
    summary = dict(day_jst=pins['day_jst'], schema='DT_R1_NOTE_CONTEST_PRIVATE_SCORES_V1', **safe)
    # A hit on a single publicly known result would reveal the private top ticket.
    measurements = dict(measured, proper_scores=proper)
    cipher = codec.seal_evidence(dict(summary, safe_report=summary, comparison=pins,
                                       measurements=measurements), public, pins['day_jst'], at.isoformat())
    return dict(pins | safe, state='NOTE_CONTEST_SCORED' if count else 'NOTE_CONTEST_WAIT_RESULTS',
                score_cipher_sha256=_write_cipher(destination, cipher))


def run(*, repo, private_root, owner_public_pem, owner_private_pem, day, producer_run,
        readback_run=None, score_output=None, now=continuation.now_utc):
    _need((readback_run is None) == (score_output is None) and
          checked_day(day) <= now().astimezone(RACE_TIMEZONE).date(), 'MODE_OR_DAY')
    repo, root, day, public, revision = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=day, clock=now, mode='study')
    recipient = note.feed.checked_recipient(note.public._json((repo/'config/keirin-note-recipient.json').read_bytes()))
    with TemporaryDirectory(prefix='dt-r1-site-contest-', dir=root) as folder:
        work = Path(folder)
        note._cmd(work, 'init', '--quiet', '--template=')
        note._cmd(work, 'remote', 'add', 'origin', f'https://github.com/{git.REPO}.git')
        note._cmd(work, 'config', '--local', 'remote.origin.promisor', 'true')
        note._cmd(work, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        client = GitHubEvidenceClient()
        proof = note.inspect_producer(client, producer_run, day, now=now())
        originals, bindings = note.read_originals(work, proof, owner_private_pem, recipient)
        has_pairs = any('contest_comparison' in original for original in originals.values())
        common = dict(replay=PublicCardReplay(repo) if has_pairs else None, client=client,
                      private=owner_private_pem, proof=proof, originals=originals, bindings=bindings)
        if readback_run is None:
            source = None
            if has_pairs:
                head = records.fetch_partial_head(work, with_ancestry=True)
                source = records.RecordStore(work, day, index_commit=head, reuse_owner_key=True)
            report, _ = replay_and_report(source, as_of=now(), verified_at=now, **common)
        else:
            witness = authenticated_readback(client, readback_run, proof, now())
            head = records.fetch_partial_head(work, with_ancestry=True)
            source = blind._frozen_source(work, day, witness['report']['source_archive_commit'], head)
            report, pairs = replay_and_report(source, as_of=clock(witness['report']['assessment_at']),
                verified_at=lambda: clock(witness['report']['readback_verified_at']), **common)
            verify_replay_receipt(witness, report, proof, pairs)
            current = records.RecordStore(work, day, index_commit=head, reuse_owner_key=True)
            at = now()
            measured, proper = score_closed(current, source, pairs, owner_private_pem, at=at)
            pins = dict(report, result_archive_commit=head, independent_readback_run_id=readback_run,
                        independent_readback_receipt_sha256=witness['archive_sha256'])
            report = score_receipt(pins, measured, proper, public, score_output, at=at)
    return dict(report, reader_code_commit=revision, reader_run_id=os.environ['GITHUB_RUN_ID'])


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--owner-public-pem', type=Path, required=True)
    parser.add_argument('--day', required=True)
    parser.add_argument('--producer-run', required=True)
    parser.add_argument('--readback-run')
    parser.add_argument('--score-output', type=Path)
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(parser.parse_args(argv)), owner_private_pem=private)
    except (ValueError, KeyError, OSError, TypeError) as error:
        reason = str(error)
        if not re.fullmatch(r'(?:DT_R1_NOTE_(?:CONTEST|SETTLE)_|OFFICIAL_CONTINUATION_|GITHUB_EVIDENCE_)[A-Z0-9_]{1,100}', reason):
            reason = 'DT_R1_NOTE_CONTEST_RUNTIME_UNVERIFIED'
        print(json.dumps(dict(schema=SCHEMA, state='HOLD_DT_R1_NOTE_CONTEST', reason=reason)))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
