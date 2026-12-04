"""Reconcile research-only Monte Carlo decisions against later official results."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from race_ai.gorical import score_privacy
from race_ai.gorical.evolution import ordered_mc_calibration_study
from race_ai.gorical.ordered_mc_replay import run_retained_ordered_mc_replay
from race_ai.gorical.replay import JST
from race_ai.gorical.settlement import OfficialResultClockPending
from race_ai.gorical.shadow_archive import (
    PREFIX, ordered_mc_review_scope, period_review_scope, prefetch_day_record_blobs,
    read_ordered_mc_research_selection, verify_day_records,
)
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest
from scripts.keirin_gorical_nightly_admission import NIGHTLY_SOURCE
from scripts.keirin_gorical_score import GENUINE_RUNTIME, _verify_event

SCHEMA = 'GORICAL_RETAINED_ORDERED_MC_REPLAY_V1'
REPLAY_PREFIX = f'{PREFIX}/ordered-mc-calibration/replays'
RECOVERY_DAYS = 2
_RETRYABLE_HOLDS = {
    'official_original_mismatch', 'official_result_archive_or_admission_held', 'official_revision_mismatch',
    'origin_after_replay_clock', 'origin_or_cipher_held', 'review_frozen_archive_unavailable',
}


def _read_replay(repo, pin, paths, identity):
    day = identity['day_jst']
    raw = archive.read_blob_bytes(repo, pin, paths[0], max_bytes=8192)
    cipher = archive.read_blob_bytes(repo, pin, paths[1])
    archive.need((raw is None) == (cipher is None), 'GORICAL_ORDERED_MC_REPLAY_PAIR')
    if raw is None:
        return None
    report = json.loads(raw)
    body = {key: value for key, value in report.items() if key not in ('evidence_sha256', 'metrics_cipher_sha256')}
    archive.need(report.keys() == set(identity) | {'eligible_originals', 'scored', 'official_index_commit',
                                                   'scoring_code_commit', 'evidence_sha256', 'metrics_cipher_sha256'}
                 and all(report[key] == value for key, value in identity.items())
                 and all(type(report[key]) is int for key in ('scored', 'eligible_originals'))
                 and 0 < report['scored'] <= report['eligible_originals'] <= official.MAX_RACES
                 and all(type(report[key]) is str and archive.COMMIT.fullmatch(report[key])
                         for key in ('official_index_commit', 'scoring_code_commit'))
                 and report['evidence_sha256'] == digest(body)
                 and report['metrics_cipher_sha256'] == sha256(cipher).hexdigest(),
                 'GORICAL_ORDERED_MC_REPLAY_RECEIPT')
    score_privacy.check_score_metrics(cipher, day, report_ref=report['evidence_sha256'],
                                      scope=score_privacy.ORDERED_REPLAY_SCOPE)
    return report


def _replay_day(repo, day, pin, code, private, study, selection, at, *, synthetic_local=False):
    target = dict(first_day=day, last_day=day, study_sha256=study['study_sha256'])
    scope = period_review_scope(repo, pin, target)
    identity = dict(schema=SCHEMA, day_jst=day, input_tree_sha256=scope,
                    study_sha256=checked_sha(study['study_sha256']),
                    review_evidence_sha256=checked_sha(selection['review_evidence_sha256']),
                    review_archive_commit=selection['review_archive_commit'], selection_state=selection['state'],
                    selected_law=selection['selected_law'], operational_model_changed=False)
    stem = f'{REPLAY_PREFIX}/{day}/{digest(identity)}'
    paths = (stem + '.json', stem + '.metrics.sealed.json')
    if existing := _read_replay(repo, pin, paths, identity):
        return dict(state='ORDERED_MC_REPLAY_ALREADY_RETAINED', **existing)

    origin_holds = Counter()
    if not synthetic_local:
        prefetch_day_record_blobs(repo, pin, day)
    records = verify_day_records(repo, pin, day, holds=origin_holds, synthetic_local=synthetic_local)
    try:
        replay = run_retained_ordered_mc_replay(repo, day, pin, private, records, selection, at=at)
    except OfficialResultClockPending:
        return dict(state='HELD_ORDERED_MC_REPLAY_RESULT_CLOCK', **identity)
    counts = {key: replay[key] for key in ('eligible_originals', 'scored')}
    if origin_holds or _RETRYABLE_HOLDS.intersection(replay['holds']):
        return dict(state='HELD_ORDERED_MC_REPLAY_INPUT_VERIFICATION', **identity, **counts)
    if not replay['scored']:
        return dict(state='HELD_ORDERED_MC_REPLAY_RESULTS_OR_ORIGINS', **identity, **counts)

    body = dict(identity, **counts, official_index_commit=pin, scoring_code_commit=code)
    evidence = digest(body)
    metrics = dict(replay=replay, selection=selection, origin_holds=dict(origin_holds), observed_at=at.isoformat())
    cipher = score_privacy.seal_score_metrics(repo, day, report_ref=evidence, scope=score_privacy.ORDERED_REPLAY_SCOPE,
                                              observed_at=at.isoformat(), metrics=metrics)
    opened = score_privacy.open_score_metrics(cipher, private, day, report_ref=evidence, scope=score_privacy.ORDERED_REPLAY_SCOPE)
    archive.need(opened == metrics, 'GORICAL_ORDERED_MC_REPLAY_ENCRYPTION_READBACK')
    report = dict(body, evidence_sha256=evidence, metrics_cipher_sha256=sha256(cipher).hexdigest())
    files = {paths[0]: (json.dumps(report, sort_keys=True, separators=(',', ':')) + '\n').encode(), paths[1]: cipher}
    for _ in range(3):
        head = official.fetch_partial_head(repo, synthetic_local=synthetic_local, with_ancestry=True)
        official._check_archive_commit(repo, pin)
        if (period_review_scope(repo, head, target) != scope
                or ordered_mc_review_scope(repo, head, study) != selection['input_tree_sha256']):
            return dict(state='HELD_ORDERED_MC_REPLAY_SCOPE_CHANGED', **identity, **counts)
        if existing := _read_replay(repo, head, paths, identity):
            return dict(state='ORDERED_MC_REPLAY_ALREADY_RETAINED', **existing)
        status, saved = archive._push_archive_files(repo, head, files, 'archive(keirin): GORICAL retained ordered MC replay')
        if status == 0:
            tip = official.fetch_partial_head(repo, synthetic_local=synthetic_local, with_ancestry=True)
            official._check_archive_commit(repo, saved)
            archive.need(_read_replay(repo, tip, paths, identity) == report, 'GORICAL_ORDERED_MC_REPLAY_ARCHIVE_READBACK')
            return dict(state='ORDERED_MC_REPLAY_RETAINED', archive_commit=saved, **report)
    raise archive.GitCipherArchiveError('GORICAL_ORDERED_MC_REPLAY_CONCURRENT_WRITES')


def main():
    try:
        at = datetime.now(timezone.utc)
        context = dict(GENUINE_RUNTIME, GITHUB_SERVER_URL='https://github.com',
                       RUNNER_ENVIRONMENT='github-hosted')
        archive.need(all(os.getenv(key) == value for key, value in context.items())
                     and (os.getenv('GITHUB_EVENT_NAME') == 'schedule' or os.getenv(NIGHTLY_SOURCE)),
                     'GORICAL_ORDERED_MC_REPLAY_RUNTIME')
        _verify_event(at)
        study = ordered_mc_calibration_study()
        today, last = at.astimezone(JST).date(), checked_day(study['last_day'])
        if today - timedelta(days=1) <= last:
            print(json.dumps(dict(state='HELD_ORDERED_MC_REPLAY_AWAITING_POST_STUDY_RESULTS')), flush=True)
            return 0
        repo = Path(os.environ['GITHUB_WORKSPACE']).resolve()
        code = os.environ['GITHUB_SHA']
        archive.need(archive.COMMIT.fullmatch(code) and
                     archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1] == code,
                     'GORICAL_ORDERED_MC_REPLAY_CHECKOUT')
        private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        archive.need(bool(private), 'GORICAL_ORDERED_MC_REPLAY_OWNER_KEY')
        pin = official.fetch_partial_head(repo, with_ancestry=True)
        at = datetime.now(timezone.utc)
        selection = read_ordered_mc_research_selection(repo, pin, code, at=at, private_pem=private)
        if selection is None:
            print(json.dumps(dict(state='HELD_ORDERED_MC_REPLAY_NO_ELIGIBLE_REVIEW')), flush=True)
            return 0
        decision_day = clock(selection['decision_at']).astimezone(JST).date()
        for offset in range(1, RECOVERY_DAYS + 1):
            day = today - timedelta(days=offset)
            if day > last and day >= decision_day:
                report = _replay_day(repo, day.isoformat(), pin, code, private, study, selection, at)
                print(json.dumps(report, sort_keys=True, allow_nan=False), flush=True)
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        print(json.dumps(dict(state='HELD_ORDERED_MC_REPLAY', error_type=type(error).__name__)), flush=True)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
