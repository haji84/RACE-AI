"""Score only server-attested, frozen older-history study forecasts."""

from collections import Counter
from hashlib import sha256

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .certified_history_future import (SCHEMA as CAPTURE_SCHEMA, _MODEL_ARMS, _capture_arms,
                                       _checked_capture_payload, _now, _read_scope)
from .certified_rider_learning import _CertifiedNonNormalFinish, _attach_truth
from .freeze import _utc
from .model import MODEL_VERSION
from .official import _read_official_target
from .replay import _summarize, race_metrics
from .score_privacy import CERTIFIED_HISTORY_CAPTURE_SCOPE, open_score_metrics


SCHEMA = 'GORICAL_OLDER_CERTIFIED_HISTORY_OUTCOMES_V1'
_CAPTURE_BINDING = 'GORICAL_CERTIFIED_OUTCOMES_CAPTURE_BINDING'


def _bind_capture(proof, report, sealed):
    evidence = checked_sha(report['evidence_sha256'])
    cipher = sha256(sealed).hexdigest()
    fields = {key: value for key, value in report.items() if key not in ('evidence_sha256', 'metrics_cipher_sha256')}
    attested = {key: value for key, value in proof.items() if key != 'evidence_sha256'}
    if (report['schema'] != CAPTURE_SCHEMA or proof['schema'] != CAPTURE_SCHEMA + '_SERVER_ATTESTATION'
            or digest(fields) != evidence or digest(attested) != checked_sha(proof['evidence_sha256'])
            or proof['captured_evidence_sha256'] != evidence
            or checked_sha(report['frozen_cases_sha256']) != proof['frozen_cases_sha256']
            or cipher != report['metrics_cipher_sha256'] or cipher != proof['cipher_sha256']
            or proof['counts'] != report['counts'] or type(proof['run_id']) is not int or proof['run_id'] <= 0
            or not archive.COMMIT.fullmatch(proof['code_sha'])
            or proof['target_archive_commit'] != report['target_archive_commit']
            or proof['registration_sha256'] != report['registration_sha256']
            or codec._checked_cipher(sealed)['observed_at'] != report['sealed_at']):
        raise ValueError(_CAPTURE_BINDING)
    return evidence


def _bind_selection(report, proof, plan, registration, selected, deadline):
    counts = report['counts']
    required = ('registered', 'captured', 'source_held', 'with_added_history', 'ability_changed',
                'trifecta_distribution_changed')
    if (registration != report['registration_sha256'] or plan['day'] != report['day']
            or report.get('variant') != plan.get('variant')
            or plan['input_at'] != report['input_at'] or plan['trials'] != report['trials']
            or plan['training_archive_commit'] != report['training_archive_commit']
            or plan['target_scope_sha256'] != report['source_scope_sha256']
            or report['model_version'] != MODEL_VERSION
            or any(type(counts[key]) is not int or counts[key] < 0 for key in required)
            or not 0 < counts['captured'] <= len(selected) == counts['registered']
            or counts['registered'] != counts['captured'] + counts['source_held']
            or clock(report['readback_deadline']) != deadline or clock(proof['deadline']) != deadline
            or not (clock(report['input_at']) <= clock(report['started_at']) <= clock(report['sealed_at'])
                    <= clock(proof['readback_complete_at']) < deadline)):
        raise ValueError(_CAPTURE_BINDING)


def _same_original(store, case, report, metadata, private_pem, client, source_cache):
    original, _, _, target = _read_official_target(store, case['race_id'], private_pem=private_pem,
                                                  client=client, cache=source_cache, at=report['input_at'])
    roster = {str(rider['car']): 'official:' + rider['official_registration_id'] for rider in target['riders']}
    return (original == metadata and target['race_id'] == case['race_id']
            and clock(target['cutoff_at']) == clock(case['cutoff_at']) and target['race_class'] != 'L1'
            and target['source_attestation_sha256'] == case['source_attestation_sha256'] and roster == case['roster'])


def _trifecta_scores(law, finish):
    scores = race_metrics(law, finish[:3])
    truth = '-'.join(map(str, finish[:3]))
    ranked = sorted(law, key=lambda ticket: (-law[ticket], ticket))
    place = ranked.index(truth) + 1
    scores.update({f'hit{count}': int(place <= count) for count in (2, 9, 12)})
    return scores


def score_captured_history(repo, result_commit, private_pem, capture_proof, capture_report, sealed, *, as_of=None):
    """Return aggregate scores after the caller verifies the GitHub server attestation."""
    now = _now()
    ending = _utc(as_of) if as_of is not None else now
    if ending > now:
        raise ValueError('GORICAL_CERTIFIED_OUTCOMES_FUTURE_CLOCK')
    evidence = _bind_capture(capture_proof, capture_report, sealed)
    target_commit = capture_report['target_archive_commit']
    plan, registration, original_store, selected, deadline = _read_scope(repo, target_commit)
    _bind_selection(capture_report, capture_proof, plan, registration, selected, deadline)
    latest_cutoff = max(clock(row['cutoff_at']) for row in selected.values())
    if ending <= latest_cutoff:
        raise ValueError('GORICAL_CERTIFIED_OUTCOMES_BEFORE_SELECTED_CUTOFF')

    payload = open_score_metrics(sealed, private_pem, plan['day'], report_ref=evidence,
                                 scope=CERTIFIED_HISTORY_CAPTURE_SCOPE)
    _checked_capture_payload(capture_report, payload, selected)
    cases = payload['cases']
    frozen_counts = capture_report['counts']
    capture_counts = dict(
        with_added_history=sum(case['additional_races'] > 0 for case in cases),
        ability_changed=sum(case['ability_changed'] for case in cases),
        trifecta_distribution_changed=sum(case['trifecta'][_MODEL_ARMS[0]] !=
                                          case['trifecta'][_MODEL_ARMS[1]] for case in cases))
    if any(frozen_counts[field] != value for field, value in capture_counts.items()):
        raise ValueError(_CAPTURE_BINDING)
    if (not archive.COMMIT.fullmatch(result_commit) or archive._cmd(
            original_store.repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
            target_commit, result_commit, okay=True)[0] != 0):
        raise ValueError('GORICAL_CERTIFIED_OUTCOMES_ARCHIVE_LINEAGE')

    result_store = records.RecordStore(repo, plan['day'], index_commit=result_commit, reuse_owner_key=True)
    reader = OfficialHistory(result_store, private_pem)
    client, source_cache = GitHubEvidenceClient(), {}
    counts = Counter(registered=len(selected), captured=len(cases), source_held=frozen_counts['source_held'],
                     scored=0, original_changed_held=0, original_unverified_held=0, result_missing_held=0,
                     result_not_yet_visible_held=0, result_nonnormal_held=0, result_unverified_held=0)
    scores = {arm: [] for arm in _capture_arms(capture_report)}
    bindings = []
    for case in cases:
        rid = case['race_id']
        metadata = selected[rid]
        if result_store.index['originals'].get(rid) != metadata:
            counts['original_changed_held'] += 1
            continue
        versions = result_store.index['results'].get(rid)
        if not versions:
            counts['result_missing_held'] += 1
            continue
        if clock(versions[-1]['observed_at']) >= ending:
            counts['result_not_yet_visible_held'] += 1
            continue
        try:
            same_original = _same_original(original_store, case, capture_report, metadata, private_pem,
                                           client, source_cache)
        except archive.GitCipherArchiveError:
            raise
        except (KeyError, TypeError, ValueError, OverflowError):
            counts['original_unverified_held'] += 1
            continue
        if not same_original:
            counts['original_changed_held'] += 1
            continue
        card = dict(entrants=[dict(number=int(car), rider_id=rider) for car, rider in case['roster'].items()])
        try:
            finish, revision = _attach_truth(result_store, reader, rid, card, ending, revisions=versions)
        except _CertifiedNonNormalFinish:
            counts['result_nonnormal_held'] += 1
            continue
        except archive.GitCipherArchiveError:
            raise
        except (KeyError, TypeError, ValueError, OverflowError):
            counts['result_unverified_held'] += 1
            continue
        for arm in scores:
            scores[arm].append(_trifecta_scores(case['trifecta'][arm], finish))
        counts['scored'] += 1
        bindings.append([rid, case['source_sha256'], revision])
    scored = counts['scored']
    dated = plan.get('variant') is not None
    public_metrics = not dated or scored >= plan['minimum_public_matches']
    state = ('HOLD_NO_OFFICIAL_MATCHES' if not scored else 'PARTIAL_OFFICIAL_MATCHES'
             if scored < len(cases) else 'SCORED_FROZEN_CASES')
    report = dict(schema=SCHEMA, state=state, day=plan['day'], primary='TRIFECTA_HIT_AT_1',
                  registration_sha256=registration, target_archive_commit=target_commit,
                  result_archive_commit=result_commit, capture_server_attestation_sha256=capture_proof['evidence_sha256'],
                  capture_evidence_sha256=evidence, frozen_cases_sha256=capture_report['frozen_cases_sha256'],
                  result_as_of=ending.isoformat(), latest_selected_cutoff=latest_cutoff.isoformat(),
                  counts=dict(counts), scored_scope_sha256=digest(sorted(bindings)),
                  metrics={arm: _summarize(rows) for arm, rows in scores.items() if rows} if public_metrics else {},
                  production_promoted=False)
    if dated:
        report.update(variant=plan['variant'], primary_arms=plan['primary_arms'],
                      minimum_public_matches=plan['minimum_public_matches'], paired_metrics_published=public_metrics,
                      eligible_for_promotion=False)
        if public_metrics:
            baseline, venue = plan['primary_arms']
            comparisons = [right['hit1'] - left['hit1'] for left, right in zip(scores[baseline], scores[venue], strict=True)]
            report['paired_hit1'] = dict(gains=comparisons.count(1), losses=comparisons.count(-1))
    return dict(report, evidence_sha256=digest(report))
