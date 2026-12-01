"""Read-only official scoring of independently authenticated GORICAL P1 originals."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import re

from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from .freeze import _git_pin, _utc, codec, validate_shadow_cipher
from .official import official_history_record
from .origin import checked_row
from .replay import _scores, _summarize


SCHEMA = 'GORICAL_OFFICIAL_SHADOW_SCORE_V1'
SCOPE = 'INDEPENDENT_PRE_CUTOFF_ORIGINALS_WITH_AUTHENTICATED_OFFICIAL_RESULTS'


def _now():
    return datetime.now(timezone.utc)


def _verified_payload(row, raw, proof, day, private_pem):
    row = checked_row(row)
    claimed = {key: value for key, value in proof.items() if key != 'evidence_sha256'}
    if (proof['schema'] != 'GORICAL_PRE_CUTOFF_ORIGIN_V1'
            or digest(claimed) != proof['evidence_sha256']
            or any(proof[key] != value for key, value in row.items())
            or not re.fullmatch(r'[1-9][0-9]{0,16}', proof['run_id'])):
        raise ValueError('GORICAL_SETTLEMENT_ORIGIN_BINDING')
    _git_pin(proof['archive_revision'])
    checked = validate_shadow_cipher(raw, private_pem=private_pem,
        expected_cipher_sha256=row['cipher_sha256'], expected_slot=row['slot_sha256'],
        expected_archive_commit=row['archive_commit'], independent_at=proof['latest_server_evidence_at'])
    if (checked['day_jst'] != day or checked['code_commit'] != proof['code_sha']
            or checked['cutoff_at'] != row['cutoff_at']
            or not re.fullmatch(r'gorical-[a-z0-9-]{1,60}', checked['model_version'])):
        raise ValueError('GORICAL_SETTLEMENT_FORECAST_BINDING')
    return row, codec.decrypt_evidence(raw, private_pem)


def _official_score(payload, lookup, at):
    race_id = payload['race_id']
    try:
        original, result, revisions = lookup(race_id)
        indexed = list(map(checked_sha, revisions))
    except (OSError, TypeError, ValueError, KeyError):
        return 'official_result_archive_or_admission_held', [], None, None
    if (not original or original.get('race_id') != race_id
            or digest(original) != payload['source_record_sha256']):
        return 'official_original_mismatch', indexed, None, None
    if callable(result):
        try:
            result = result()
        except (OSError, TypeError, ValueError, KeyError):
            return 'official_result_archive_or_admission_held', indexed, None, None
    if result is None:
        return 'official_result_unavailable', indexed, None, None
    try:
        revision = checked_sha(result['result_revision_evidence_sha256'])
        checked_sha(result['result_source_sha256'])
        if not indexed or indexed[-1] != revision or len(set(indexed)) != len(indexed):
            return 'official_revision_mismatch', indexed, None, None
        if (result['race_id'] != race_id or result['day'] != payload['day_jst']
                or result['source_original_evidence_sha256'] != original['evidence_sha256']
                or clock(result['cutoff_at']) != clock(payload['cutoff_at'])):
            return 'official_original_mismatch', indexed, None, None
        truth = official_history_record(result, at.isoformat())
    except (KeyError, TypeError, ValueError):
        return 'official_result_archive_or_admission_held', indexed, None, None
    if truth is None:
        return 'normal_official_result_unavailable', indexed, revision, None
    try:
        scores = _scores(payload['forecast'], truth['finish'], truth['back_leader'])
    except (KeyError, TypeError, ValueError):
        return 'forecast_distribution_held', indexed, revision, None
    return 'scored', indexed, revision, scores


def score_verified(day, verified_records, official_lookup, *, private_pem, at):
    """Return reproducible aggregate evidence, never private rows or predictions.

    The iterator must come from the durable archive's platform-origin verifier.
    The official lookup supplies the original metadata, a result row or its
    read-only loader, and eligible revisions in chronological order.
    """
    day = checked_day(day).isoformat()
    at = _utc(at)
    if not private_pem:
        raise ValueError('GORICAL_SETTLEMENT_EXISTING_OWNER_KEY_REQUIRED')
    counts = Counter(dict(records_read=0, verified_originals=0, scored=0,
                          result_revisions_in_index=0, revised_result_slots=0,
                          duplicate_records_ignored=0))
    coverage = Counter()
    seen, decisions, conflicts = {}, {}, set()
    for item in verified_records:
        counts['records_read'] += 1
        try:
            expected, raw, proof = item
            row, payload = _verified_payload(expected, raw, proof, day, private_pem)
        except (KeyError, TypeError, ValueError, OSError):
            coverage['origin_or_cipher_held'] += 1
            continue
        slot = row['slot_sha256']
        identity = (row['cipher_sha256'], proof['evidence_sha256'])
        if slot in seen:
            if seen[slot] == identity:
                counts['duplicate_records_ignored'] += 1
            else:
                conflicts.add(slot)
            continue
        seen[slot] = identity
        reason, revisions, selected, metrics = _official_score(payload, official_lookup, at)
        decisions[slot] = (reason, revisions, selected, payload['forecast']['model_version'], metrics)
    for slot in conflicts:
        del decisions[slot]
    if conflicts:
        coverage['conflicting_verified_slot'] = len(conflicts)
    all_scores = defaultdict(list)
    model_scores = defaultdict(lambda: defaultdict(list))
    fingerprint = []
    for slot, (reason, revisions, selected, version, metrics) in sorted(decisions.items()):
        counts['verified_originals'] += 1
        counts['result_revisions_in_index'] += len(revisions)
        counts['revised_result_slots'] += len(revisions) > 1
        fingerprint.append([slot, *seen[slot], reason, revisions, selected])
        if metrics is None:
            coverage[reason] += 1
            continue
        counts['scored'] += 1
        for outcome, score in metrics.items():
            all_scores[outcome].append(score)
            model_scores[version][outcome].append(score)
    counts['back_leader_scored'] = len(all_scores.get('back_leader', ()))
    counts['held_verified_originals'] = counts['verified_originals'] - counts['scored']
    report = dict(
        schema=SCHEMA, scope=SCOPE, day_jst=day, counts=dict(counts), coverage=dict(coverage),
        scores={outcome: _summarize(rows) for outcome, rows in all_scores.items()},
        scores_by_model={version: {outcome: _summarize(rows) for outcome, rows in metrics.items()}
                         for version, metrics in model_scores.items()},
        comparison=dict(eligible_matches=0, status='HELD_MATCHED_INPUT_AND_CUTOFF_ORIGINALS_REQUIRED'),
    )
    evidence_sha = digest(dict(report=report, verified_record_bindings=fingerprint))
    return dict(report, evaluation_sha256=evidence_sha, settlement_sha256=evidence_sha)


def run_settlement(repo, day, pin, private_pem, verified_records, *, now=_now):
    """Settle against the fixed official index after authenticating result history."""
    from race_ai import keirin_official_nationwide_records as official
    from research.chatgpt_dt_r1.official_history import OfficialHistory

    day = checked_day(day).isoformat()
    at = _utc(now())
    if not private_pem:
        raise ValueError('GORICAL_SETTLEMENT_EXISTING_OWNER_KEY_REQUIRED')
    store = official.RecordStore(repo, day, index_commit=_git_pin(pin), reuse_owner_key=True)
    if store.head != pin:
        raise ValueError('GORICAL_SETTLEMENT_OFFICIAL_INDEX_BINDING')
    reader = OfficialHistory(store, private_pem, include_back=True)

    def lookup(race_id):
        original = store.index['originals'].get(race_id)
        if original is None:
            return None, None, []
        eligible = [item for item in store.index['results'].get(race_id, ())
                    if clock(item['observed_at']) < at]
        revisions = [item['evidence_sha256'] for item in eligible]
        def verified_result():
            return reader._latest(store, original, eligible, at)

        return original, verified_result if eligible else None, revisions

    return score_verified(day, verified_records, lookup, private_pem=private_pem, at=at)
