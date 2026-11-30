"""Freeze, independently replay, or score a DT-R1 Site history comparison."""

from argparse import ArgumentParser
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from race_ai import keirin_nationwide_cipher_history as git
from race_ai import keirin_official_nationwide_extension as extension
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1 import public_shortlists
from research.chatgpt_dt_r1 import site_official_history as study
from research.chatgpt_dt_r1.official_history import HALF_LAP_POLICY, OfficialHistory
from research.chatgpt_dt_r1.pipeline import summarize_predictions
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, clock, digest
from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay
from scripts import keirin_dt_r1_back_auxiliary_prospective as trial
from scripts import keirin_dt_r1_blind_day as blind
from scripts import keirin_dt_r1_future_readback as readback
from scripts import keirin_dt_r1_future_settle as settlement
from scripts import keirin_dt_r1_future_shadow as shadow
from scripts import keirin_dt_r1_note_settle as note
from scripts import keirin_official_nationwide_continuation as continuation
from scripts.keirin_dt_r1_line_relationship_prospective import _write_cipher


SCHEMA = 'DT_R1_SITE_OFFICIAL_HISTORY_COMPARISON_V1'
SAVED = 'SITE_OFFICIAL_HISTORY_COMPARISON_SAVED'
READY = 'SITE_OFFICIAL_HISTORY_READY_FOR_OFFICIAL_RESULTS'
HOLD = 'HOLD_SITE_OFFICIAL_HISTORY_NO_COMPARISON'
_SOURCE_ERRORS = (ValueError, KeyError, TypeError)
AUDIT_SCHEMA = 'DT_R1_SITE_OFFICIAL_HISTORY_INPUT_AUDIT_V1'
AUDIT_DAY = '2026-11-28'
AUDIT_OFFICIAL_ARCHIVE = '02cebfa4fb53c5be7c763c5db770d5abe869bf67'
AUDIT_CIPHER_SHA = '63a67b8d7b10811a43ee1fd659830ee2459a3636e279f0e4950c563f80cd4345'
AUDIT_CIPHER_PATH = ('research/chatgpt_dt_r1/evidence/20261201-site-official-history/'
                     'archived-site-inputs.sealed.json')


def _need(ok, reason):
    if not ok:
        raise ValueError('SITE_OFFICIAL_HISTORY_' + reason)


def _deadline(source, rid, original):
    return study.comparison_deadline(original['evidence']['published_cutoff_at'],
                                    source.index['originals'][rid]['cutoff_at'])


def _scope(day, origin, count):
    report = origin.receipt
    return dict(schema=SCHEMA, scope=study.SCOPE, day_jst=day, official_history_policy=HALF_LAP_POLICY,
                base_producer_run_id=report['producer_run_id'],
                site_producer_attempt=report['producer_run_attempt'], model_sha256=public_shortlists.MODEL_SHA,
                registered_races=report['observed_races'], forecast_races=count)


def _pins(source, origin, source_bindings):
    return dict(source_archive_commit=source.head,
                base_forecast_cipher_sha256=source_bindings['origin_cipher_set_sha256'],
                base_projection_sha256=digest(origin.receipt))


def _official_card(source, rid, private, client, cache):
    meta = source.index['originals'][rid]
    payload = source.read(meta, private)
    original, _ = records.admit_original(source, payload, private, origin_client=client, packet_cache=cache)
    args = dict(payload['baseline_arguments']['card_arguments'])
    args.pop('line_view_source', None)
    card = extension.parse_extension_starter(**args, now=clock(original['baseline']['generated_at']))
    snapshot = original['snapshot']
    identities = {r['car']: r['registration_id'] for r in card['riders']}
    _need(card['race_id'] == snapshot['race_id'] == rid and
          clock(card['official_cutoff_at']) == clock(snapshot['published_cutoff_at']) == clock(meta['cutoff_at']) and
          card['source_sha256'] == snapshot['cutoff_source']['bytes_sha256'] and
          clock(card['source_observed_at']) == clock(snapshot['cutoff_source']['captured_at']) and
          identities == {r['car']: r['athlete_id'] for r in snapshot['riders']}, 'OFFICIAL_SOURCE_MISMATCH')
    return card, original['origin_receipts']['baseline_origin']


def _pair(source, rid, original, model, venues, history, private, client, cache, site_verified_at, prediction_clock):
    card, proof = _official_card(source, rid, private, client, cache)
    prediction_at = prediction_clock()
    _need(clock(source.index['originals'][rid]['observed_at']) <= prediction_at <= _deadline(source, rid, original),
          'REPLAY_AS_OF_CLOCK')
    return study.predict_pair(model, venues, original, official_card=card, official_proof=proof,
        site_verified_at=site_verified_at, prediction_at=prediction_at.isoformat(), prior=history)


def _totals(arms, support):
    return dict(history_race_references=sum(row['history_races'] for row in support.values()),
        riders_with_numeric_history=sum(row['riders_with_numeric_history'] for row in support.values()),
        riders_with_half_lap=sum(row['riders_with_half_lap'] for row in support.values()),
        races_with_changed_features=sum(row['changed_feature_columns'] > 0 for row in support.values()),
        top1_changes_vs_identity={market: sum(arms['verified_identity'][rid][market][0]['cars'] !=
            row[market][0]['cars'] for rid, row in arms['verified_history'].items())
            for market in ('trifectas', 'exactas')},
        top1_changes_vs_saved_site={market: sum(arms['saved_site'][rid][market][0]['cars'] !=
            row[market][0]['cars'] for rid, row in arms['verified_history'].items())
            for market in ('trifectas', 'exactas')})


def freeze(source, model_repo, client, private, public, origin, originals, source_bindings, destination, now):
    before = now()
    holds = Counter()
    eligible = {}
    site_verified_at = origin.logged.isoformat()
    for rid, original in sorted(originals.items()):
        if 'starter_input' not in original:
            holds['STARTER_INPUT_NOT_RETAINED'] += 1
        elif rid not in source.index['originals']:
            holds['OFFICIAL_ORIGINAL_MISSING'] += 1
        elif (max(origin.logged, before) > _deadline(source, rid, original) or
              before.astimezone(RACE_TIMEZONE).date().isoformat() != source.day):
            holds['SITE_OR_COMPARISON_AFTER_T15'] += 1
        else:
            eligible[rid] = original
    cases = {}
    if eligible:
        records.prefetch_original_sources(source, sorted(eligible))
        model, venues = shadow.load_frozen(model_repo)
        history = OfficialHistory(source, private, include_half_lap=True)
        cache = {}
        for rid, original in eligible.items():
            if now() > _deadline(source, rid, original):
                holds['COMPARISON_AFTER_T15'] += 1
                continue
            try:
                pair = _pair(source, rid, original, model, venues, history, private, client, cache,
                             site_verified_at, now)
            except git.GitCipherArchiveError:
                raise
            except _SOURCE_ERRORS:
                holds['OFFICIAL_SOURCE_OR_HISTORY_UNVERIFIED'] += 1
                continue
            if pair['support']['riders_with_numeric_history'] == 0:
                holds['NO_NUMERIC_PRIOR_HISTORY'] += 1
                continue
            cases[rid] = pair

    frozen = now()
    for rid in tuple(cases):
        if frozen > _deadline(source, rid, eligible[rid]):
            holds['FREEZE_AFTER_T15'] += 1
            del cases[rid]
    arms = {arm: {rid: pair['arms'][arm] for rid, pair in cases.items()} for arm in study.ARMS}
    support = {rid: pair['support'] for rid, pair in cases.items()}
    scope = _scope(source.day, origin, len(cases))
    pins = _pins(source, origin, source_bindings)
    safe = dict(scope, **pins, **_totals(arms, support), holds=dict(sorted(holds.items())),
                site_origins=len(originals), production_promoted=False, provider_source_requests=0,
                target_result_reads=0, state_writes=0)
    _need(len(cases) + sum(holds.values()) == len(originals), 'SITE_DENOMINATOR')
    if not cases:
        return dict(safe, state=HOLD, new_forecasts=0)
    packet = dict(scope, **pins, arms=arms, support_rows=support, forecasts_frozen_at=frozen.isoformat(),
                  safe_report={key: scope[key] for key in trial._COHORT_FIELDS})
    deadline = min(_deadline(source, rid, eligible[rid]) for rid in cases)
    cipher = codec.seal_evidence(packet, public, source.day, packet['forecasts_frozen_at'])
    _need(now() <= deadline, 'FREEZE_AFTER_T15')
    cipher_sha = _write_cipher(destination, cipher)
    if now() > deadline:
        destination.unlink()
        _need(False, 'FREEZE_AFTER_T15')
    return dict(safe, state=SAVED, new_forecasts=len(cases), forecasts_frozen_at=packet['forecasts_frozen_at'],
                forecast_cipher_sha256=cipher_sha, packet_sha256=digest(packet))


def audit(source, model_repo, client, private, encrypted):
    """Measure use of real preserved input without a new forecast or a target result read."""
    packet = codec.decrypt_evidence(encrypted, private)
    cards = packet['cards']
    _need(packet == dict(schema=AUDIT_SCHEMA, day_jst=source.day, source_archive_commit=source.head,
                        cards=cards, safe_report=dict(day_jst=source.day, site_cards=len(cards))) and
          type(cards) is list and 0 < len(cards) <= public_shortlists.MAX_RACES, 'ARCHIVED_INPUT_PACKET')
    by_race = {row['card']['race_id']: row for row in cards}
    _need(len(by_race) == len(cards) and list(by_race) == sorted(by_race) and
          all(type(rid) is str and rid.startswith(source.day.replace('-', '')) for rid in by_race),
          'ARCHIVED_INPUT_ROSTER')
    cipher_sha = sha256(encrypted).hexdigest()
    common = sorted(by_race.keys() & source.index['originals'].keys())
    holds = Counter()
    if len(common) < len(cards):
        holds['OFFICIAL_ORIGINAL_MISSING'] = len(cards)-len(common)
    arms = {name: {} for name in study.ARMS}
    support, cutoff_offsets = {}, Counter()
    if common:
        records.prefetch_original_sources(source, common)
        replay = PublicCardReplay(model_repo)
        history = OfficialHistory(source, private, include_half_lap=True)
        cache = {}
        for rid in common:
            starter_input = by_race[rid]
            card = starter_input['card']
            official_cutoff = source.index['originals'][rid]['cutoff_at']
            site_cutoff = card['published_cutoff_at']
            seconds = int((clock(official_cutoff) - clock(site_cutoff)).total_seconds())
            cutoff_offsets[str(seconds)] += 1
            at = study.comparison_deadline(site_cutoff, official_cutoff)
            try:
                original = replay.predict(card, calculated_at=at.isoformat())
                original.update(starter_input=starter_input, source_note_cipher_sha256=cipher_sha)
                pair = _pair(source, rid, original, replay._model, replay._venues, history, private, client,
                             cache, at.isoformat(), lambda: at)
            except git.GitCipherArchiveError:
                raise
            except _SOURCE_ERRORS as error:
                reason = str(error)
                if not re.fullmatch('SITE_OFFICIAL_HISTORY_[A-Z0-9_]{1,60}', reason):
                    reason = 'OFFICIAL_SOURCE_OR_HISTORY_UNVERIFIED'
                holds[reason] += 1
                continue
            support[rid] = pair['support']
            for name, forecast in pair['arms'].items():
                arms[name][rid] = forecast
    return dict(schema=AUDIT_SCHEMA, day_jst=source.day, state='SITE_OFFICIAL_HISTORY_ARCHIVED_INPUTS_AUDITED',
                scope='ARCHIVED_SITE_INPUT_REPLAY_ONLY', encrypted_input_sha256=cipher_sha,
                source_archive_commit=source.head, official_history_policy=HALF_LAP_POLICY,
                site_cards=len(cards), exact_race_id_overlaps=len(common), compared_races=len(support),
                official_minus_site_cutoff_seconds=dict(sorted(cutoff_offsets.items())),
                **_totals(arms, support), holds=dict(sorted(holds.items())), target_result_reads=0,
                provider_source_requests=0, new_forecasts=0, production_promoted=False)


def _score(arms, outcomes):
    common = [row for row in outcomes if row['result_status'] == 'VERIFIED_NORMAL']
    results = {}
    for name, forecasts in arms.items():
        rows = [dict(row, input_sha256=forecasts[row['race_id']]['input_sha256']) for row in common]
        results[name] = summarize_predictions(forecasts.values(), rows)
        _need(results[name]['predicted_evaluable'] == len(common), 'COMMON_SCORE_DENOMINATOR')
    pairs = {}
    for label, baseline in (('history_vs_identity', 'verified_identity'), ('history_vs_saved_site', 'saved_site')):
        pairs[label] = settlement._paired_one_point(common, baseline=baseline, baseline_forecasts=arms[baseline],
            comparison='verified_history', comparison_forecasts=arms['verified_history'])
    return dict(common_scorable=len(common), result_states=dict(Counter(row['result_status'] for row in outcomes)),
                arms=results, paired_one_point=pairs)


def _validate_packet(packet, proof, source, originals, origin, source_bindings):
    pins = _pins(source, origin, source_bindings)
    _need(all(packet[key] == value for key, value in pins.items()), 'BASE_SOURCE_CHANGED')
    arms, support = packet['arms'], packet['support_rows']
    races = set(support)
    _need(set(arms) == set(study.ARMS) and all(arm.keys() == races for arm in arms.values()) and
          0 < len(races) == packet['forecast_races'] <= len(originals) and
          races <= originals.keys() and races <= source.index['originals'].keys() and
          all('starter_input' in originals[rid] for rid in races), 'COMMON_FORECASTS')
    deadline = min(_deadline(source, rid, originals[rid]) for rid in races)
    frozen = clock(packet['forecasts_frozen_at'])
    started = clock(proof['producer_started_at'])
    _need(origin.logged <= started <= frozen <= clock(proof['server_witness_at']) <= deadline,
          'INDEPENDENT_SERVER_T15')
    for rid in races:
        base = originals[rid]['forecast']
        control, history = (arms[name][rid] for name in ('verified_identity', 'verified_history'))
        _need(arms['saved_site'][rid] == base and
              control['race_id'] == history['race_id'] == rid and
              control['model_sha256'] == history['model_sha256'] == base['model_sha256'] and
              control['input_sha256'] == history['input_sha256'] and
              control['source_attestation_sha256'] == history['source_attestation_sha256'] and
              control['starters'] == history['starters'] == base['starters'] and
              clock(control['cutoff_at']) == clock(history['cutoff_at']) ==
              clock(source.index['originals'][rid]['cutoff_at']) and
              started <= clock(history['prediction_at']) == clock(control['prediction_at']) <= frozen,
              'PAIRED_INPUTS_OR_CLOCKS_CHANGED')
    totals = _totals(arms, support)
    _need(all(proof.get(key) == value for key, value in totals.items()), 'HISTORY_SUPPORT_RECEIPT')
    return pins, totals, deadline


def evaluate(current, repo, model_repo, client, private, public, origin, originals, source_bindings,
             comparison_run, readback_run, score_output, now):
    count = readback.fetch_report(client, comparison_run)['report']['forecast_races']
    _need(type(count) is int and 0 < count <= len(originals), 'FORECAST_COUNT')
    scope = _scope(current.day, origin, count)
    packet, proof = trial._restore_trial(client, comparison_run, private, None, now,
        scope=scope, saved_state=SAVED, optional_fields=('support_rows',))
    pin = packet['source_archive_commit']
    _need(type(pin) is str and git.COMMIT.fullmatch(pin), 'OFFICIAL_ARCHIVE_PIN')
    source = blind._frozen_source(repo, current.day, pin, current.head)
    pins, totals, deadline = _validate_packet(packet, proof, source, originals, origin, source_bindings)
    safe = dict(scope, **pins, **totals, producer_run_id=comparison_run,
                forecasts_frozen_at=packet['forecasts_frozen_at'], server_witness_at=proof['server_witness_at'],
                forecast_cipher_sha256=proof['forecast_cipher_sha256'], packet_sha256=proof['packet_sha256'],
                provider_source_requests=0, new_forecasts=0, state_writes=0, production_promoted=False)
    arms = packet['arms']
    races = sorted(packet['support_rows'])
    if readback_run is None:
        _need(now() <= deadline, 'INDEPENDENT_READBACK_DEADLINE')
        records.prefetch_original_sources(source, races)
        model, venues = shadow.load_frozen(model_repo)
        history = OfficialHistory(source, private, include_half_lap=True)
        cache = {}
        for rid in races:
            historical_clock = clock(arms['verified_history'][rid]['prediction_at'])
            pair = _pair(source, rid, originals[rid], model, venues, history, private, client, cache,
                         origin.logged.isoformat(), lambda: historical_clock)
            _need(pair['arms'] == {arm: values[rid] for arm, values in arms.items()} and
                  pair['support'] == packet['support_rows'][rid], 'INDEPENDENT_REPLAY_CHANGED')
        observed = now()
        _need(observed <= deadline, 'INDEPENDENT_READBACK_DEADLINE')
        return dict(safe, state=READY, readback_verified_at=observed.isoformat(), target_result_reads=0,
                    target_result_lookups=0, common_scorable=0)

    reader = trial._authenticate_independent_readback(client, readback_run, producer=proof,
                                                     expected=safe, latest=deadline, ready_state=READY)
    at = now()
    closed = [rid for rid in races if max(clock(originals[rid]['evidence']['published_cutoff_at']),
                                        clock(arms['verified_history'][rid]['cutoff_at'])) < at]
    _need(closed, 'SCORE_BEFORE_FIRST_CUTOFF')
    settlement._prefetch_result_ciphers(current, closed)
    outcomes = [settlement._result_row(current, rid, private, source.index['originals'][rid], at) for rid in closed]
    outcomes.extend(dict(race_id=rid, day=current.day, result_status='BEFORE_CUTOFF')
                    for rid in races if rid not in closed)
    report = _score(arms, outcomes)
    proper = {label: scores.pop('proper_scores') for label, scores in report['arms'].items()}
    provenance = dict(safe, **reader, result_archive_commit=current.head)
    scores = dict(schema='DT_R1_SITE_OFFICIAL_HISTORY_PRIVATE_SCORES_V1',
                  day_jst=current.day, common_scorable=report['common_scorable'])
    cipher = codec.seal_evidence(dict(scores, safe_report=scores, comparison=provenance, proper_scores=proper),
                                 public, current.day, at.isoformat())
    return dict(provenance | report, state='SITE_OFFICIAL_HISTORY_SCORED' if report['common_scorable'] else READY,
                probability_score_cipher_sha256=_write_cipher(score_output, cipher),
                target_result_reads=sum(bool(current.index['results'].get(rid)) for rid in closed),
                target_result_lookups=len(closed))


def run(*, repo, private_root, owner_public_pem, owner_private_pem, day, site_producer=None, cipher_output=None,
        comparison_run=None, readback_run=None, score_output=None, audit_saved_input=False, now=continuation.now_utc):
    _need(sum((cipher_output is not None, comparison_run is not None, audit_saved_input)) == 1 and
          (site_producer is None) == audit_saved_input and (not audit_saved_input or day == AUDIT_DAY) and
          (readback_run is None) == (score_output is None) and
          (comparison_run is not None or readback_run is None) and
          all(identifier is None or git.RUN.fullmatch(identifier) for identifier in (comparison_run, readback_run)),
          'MODE')
    _need(checked_day(day) <= now().astimezone(RACE_TIMEZONE).date(), 'DAY')
    repo, root, day, public, revision = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=day, clock=now, mode='study')
    recipient = note.feed.checked_recipient(note.public._json((repo/'config/keirin-note-recipient.json').read_bytes()))
    with TemporaryDirectory(prefix='dt-r1-site-official-history-', dir=root) as folder:
        work = Path(folder)
        note._cmd(work, 'init', '--quiet', '--template=')
        note._cmd(work, 'remote', 'add', 'origin', f'https://github.com/{git.REPO}.git')
        note._cmd(work, 'config', '--local', 'remote.origin.promisor', 'true')
        note._cmd(work, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        client = GitHubEvidenceClient()
        head = records.fetch_partial_head(work, with_ancestry=True)
        if audit_saved_input:
            encrypted = (repo/AUDIT_CIPHER_PATH).read_bytes()
            _need(sha256(encrypted).hexdigest() == AUDIT_CIPHER_SHA, 'ARCHIVED_CIPHER_PIN')
            source = blind._frozen_source(work, day, AUDIT_OFFICIAL_ARCHIVE, head)
            report = audit(source, repo, client, owner_private_pem, encrypted)
        else:
            origin = note.inspect_producer(client, site_producer, day, now=now())
            originals, bindings = note.read_originals(work, origin, owner_private_pem, recipient)
            source = records.RecordStore(work, day, index_commit=head, reuse_owner_key=True)
            if comparison_run is None:
                report = freeze(source, repo, client, owner_private_pem, public, origin,
                                originals, bindings, cipher_output, now)
            else:
                report = evaluate(source, work, repo, client, owner_private_pem, public, origin, originals,
                                  bindings, comparison_run, readback_run, score_output, now)
    return dict(report, reader_code_commit=revision, reader_run_id=os.environ['GITHUB_RUN_ID'])


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--owner-public-pem', type=Path, required=True)
    parser.add_argument('--day', required=True)
    parser.add_argument('--site-producer')
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--cipher-output', type=Path)
    modes.add_argument('--comparison-run')
    modes.add_argument('--audit-saved-input', action='store_true')
    parser.add_argument('--readback-run')
    parser.add_argument('--score-output', type=Path)
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(parser.parse_args(argv)), owner_private_pem=private)
    except Exception as error:
        reason = getattr(error, 'reason', None) or str(error)
        if not re.fullmatch(r'(?:SITE_OFFICIAL_HISTORY_|OFFICIAL_CONTINUATION_|DT_R1_NOTE_SETTLE_|GITHUB_EVIDENCE_|BACK_AUXILIARY_)[A-Z0-9_]{1,100}', reason):
            reason = 'SITE_OFFICIAL_HISTORY_RUNTIME_UNVERIFIED'
        print(json.dumps(dict(schema=SCHEMA, state='HOLD_SITE_OFFICIAL_HISTORY', reason=reason)))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
