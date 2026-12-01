"""Authenticate one pinned replay receipt and its unchanged encrypted archive."""
from __future__ import annotations

import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai.keirin_github_origin_evidence import _id
from research.chatgpt_dt_r1 import codex_future_candidate, future_batch_retention as retention
from scripts import keirin_dt_r1_future_readback as reader, keirin_dt_r1_future_shadow as shadow


DAY = '2026-12-01'
PRIOR_RUN_ID = '46602568620'
PRIOR_ARTIFACT_ID = 15465840143
PRIOR_RECEIPT_SHA256 = 'ec6afee53fdbf64211560290869b09e717a7946b6aa6e6e54abd33d9cb4b0688'
PRIOR_CODE_COMMIT = '694aba6564f07b3a48091e89a8b4bea66c53bf6f'
PRIOR_ARCHIVE = 'ba55a0fa3b05b673050b0eaf5211fa78b7ee49d7'
DT_MODEL_SHA = '5e022092a35c0258954090c6f3d0f8fa14f03f22511b28d6aa9183f5a38c381c'
CODEX_MODEL_SHA = '17d8fddfbe4f6ba25871c9e869175e5ca2ca5e7475e96ab5f5b6a19e1bf0d7c6'
PAIR_COUNT = 40


def _need(condition, reason):
    if not condition:
        raise ValueError('DT_R1_PRIOR_PAIR_' + reason + '_UNVERIFIED')


def _checked_receipt(bundle):
    run, report = bundle['packet']['run'], bundle['report']
    pair = report['metrics']['paired_codex']
    return (
        bundle['run_id'] == int(PRIOR_RUN_ID) and bundle['commit'] == PRIOR_CODE_COMMIT
        and _id(bundle['job_id']) and bundle['artifact_id'] == PRIOR_ARTIFACT_ID
        and bundle['archive_sha256'] == PRIOR_RECEIPT_SHA256
        and run['status'] == 'completed' and run['conclusion'] == 'success'
        and type(run['run_attempt']) is int and run['run_attempt'] == 1
        and report['schema'] == 'DT_R1_CODEX_PRIMARY_SETTLEMENT_V1'
        and report['scope'] == 'REGISTERED_DAY_FIRST_T15_EXACT_PRIMARY_PAIR'
        and report['state'] == 'DT_CODEX_PRIMARY_PAIR_SCORED'
        and report['day_jst'] == DAY and report['reader_run_id'] == PRIOR_RUN_ID
        and report['reader_code_commit'] == PRIOR_CODE_COMMIT
        and report['forecast_archive_commit'] == report['result_archive_commit'] == PRIOR_ARCHIVE
        and report['independently_timed_candidates'] == report['owner_originals_replayed'] == PAIR_COUNT
        and report['exact_primary_comparison']['primary'] == {
            'independently_timed': PAIR_COUNT, 'replayed': PAIR_COUNT}
        and all(pair[field] == PAIR_COUNT for field in ('codex_independently_timed', 'codex_replayed',
                                                        'dt_r1_replayed', 'same_source_originals'))
        and pair['replay_holds'] == {}
    )


def authenticate_prior_pair(client, day):
    """Return only immutable receipt provenance and the independently replayed count."""
    _need(day == DAY, 'RECEIPT')
    try:
        # The shared reader checks the workflow, successful job, repository/main
        # lineage and protected artifact digest before decoding summary.json.
        bundle = reader.fetch_report(client, PRIOR_RUN_ID)
        _need(_checked_receipt(bundle), 'RECEIPT')
    except Exception:
        raise ValueError('DT_R1_PRIOR_PAIR_RECEIPT_UNVERIFIED') from None
    return dict(prior_pair_run_id=PRIOR_RUN_ID, prior_pair_job_id=bundle['job_id'],
                prior_pair_artifact_id=PRIOR_ARTIFACT_ID, prior_pair_receipt_archive_sha256=PRIOR_RECEIPT_SHA256,
                prior_pair_reader_code_commit=PRIOR_CODE_COMMIT, prior_forecast_archive_commit=PRIOR_ARCHIVE,
                independently_replayed_pairs=PAIR_COUNT)


def _forecast_trees():
    return tuple(f'{retention._prefix(DAY, model)}/{part}'
                 for model in (DT_MODEL_SHA, CODEX_MODEL_SHA) for part in ('batches', 'first-slots'))


def verify_unchanged_originals(work, source, results):
    """Check encrypted tree identities and validated RecordStore index lineage."""
    _need(source.day == results.day == DAY and source.head == PRIOR_ARCHIVE
          and type(results.head) is str and archive.COMMIT.fullmatch(results.head), 'ARCHIVE_LINEAGE')
    try:
        status, _ = archive._cmd(work, '--no-replace-objects', 'merge-base', '--is-ancestor',
                                 source.head, results.head, okay=True)
    except Exception:
        raise ValueError('DT_R1_PRIOR_PAIR_ARCHIVE_LINEAGE_UNVERIFIED') from None
    _need(status == 0, 'ARCHIVE_LINEAGE')
    _need(shadow.MODEL_SHA == DT_MODEL_SHA and codex_future_candidate.MODEL_SHA256 == CODEX_MODEL_SHA, 'MODEL')
    paths = set(_forecast_trees())
    try:
        before = retention._tree_entries(work, source.head, paths)
        after = retention._tree_entries(work, results.head, paths)
        _need(before.keys() == paths and before == after
              and all(re.fullmatch('040000 tree [0-9a-f]{40}', entry) for entry in before.values()),
              'FORECAST_TREES')
    except Exception:
        raise ValueError('DT_R1_PRIOR_PAIR_FORECAST_TREES_UNVERIFIED') from None

    older, newer = source.index, results.index
    _need(older['registry'] is not None and older['registry'] == newer['registry']
          and len(older['originals']) == 41 and older['originals'] == newer['originals'],
          'OFFICIAL_ORIGINALS')
    _need(len(older['results']) == 14 and all(
        newer['results'].get(race, [])[:len(versions)] == versions
        for race, versions in older['results'].items()), 'RESULT_HISTORY')
