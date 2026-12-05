"""Counts-only monitoring of the current GORICAL Champion's daily scores."""

import json

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as official
from research.chatgpt_dt_r1.policy import checked_day, digest

from . import shadow_archive
from .model import MODEL_VERSION
from .score_privacy import DAY_METRICS_SCOPE, open_score_metrics
from .settlement import SCHEMA, SCOPE
from .ticket_selection import POLICY


def _count(value, maximum):
    archive.need(type(value) is int and 0 <= value <= maximum, 'GORICAL_CHAMPION_MONITOR_COUNT')
    return value


def _section(mapping, name):
    archive.need(type(mapping) is dict, 'GORICAL_CHAMPION_MONITOR_SECTION')
    section = mapping.get(name, {})
    archive.need(type(section) is dict, 'GORICAL_CHAMPION_MONITOR_SECTION')
    return section


def champion_daily_monitor(report, public_report, *, official_index_commit, scoring_code_commit):
    """Project authenticated ordinary daily scoring evidence without revealing its metrics."""
    archive.need(type(report) is dict and report.get('schema') == SCHEMA and report.get('scope') == SCOPE
                 and type(public_report) is dict and public_report.get('schema') == shadow_archive.PUBLIC_SCORE_SCHEMA
                 and public_report.get('scope') == SCOPE, 'GORICAL_CHAMPION_MONITOR_SCOPE')
    day = checked_day(report.get('day_jst')).isoformat()
    archive.need(all(type(commit) is str and archive.COMMIT.fullmatch(commit)
                     for commit in (official_index_commit, scoring_code_commit)),
                 'GORICAL_CHAMPION_MONITOR_PROVENANCE')
    shadow_archive._public_score_bytes(public_report, day)
    counts = _section(report, 'counts')
    archive.need(shadow_archive._public_amounts(counts, shadow_archive._PUBLIC_SCORE_COUNTS) == public_report['counts'],
                 'GORICAL_CHAMPION_MONITOR_COUNTS_MISMATCH')
    verified = _count(counts.get('verified_originals'), 100_000)
    scored = _count(counts.get('scored'), verified)

    versions = _section(_section(report, 'pre_cutoff_ticket_selection'), POLICY)
    champion_scored = 0
    if MODEL_VERSION in versions:
        selected = _section(versions, MODEL_VERSION)
        model = _section(_section(report, 'scores_by_model'), MODEL_VERSION)
        model_scored = _count(_section(model, 'trifecta').get('races'), scored)
        champion_scored = _count(selected.get('races'), model_scored)

    state = 'HELD_NO_OFFICIAL_SCORES'
    if scored:
        state = 'OBSERVED_CHAMPION_RESULTS' if champion_scored else 'HELD_NO_CHAMPION_SELECTION_SCORES'
    proof = dict(schema='GORICAL_CHAMPION_DAILY_MONITOR_V1', day_jst=day,
                 daily_evaluation_sha256=public_report['evaluation_sha256'], official_index_commit=official_index_commit,
                 scoring_code_commit=scoring_code_commit, state=state, model_version=MODEL_VERSION, ticket_policy=POLICY,
                 counts=dict(champion_scored=champion_scored, scored=scored, verified_originals=verified))
    return dict(proof, evidence_sha256=digest(proof))


def read_champion_monitor(repo, pin, day, revision, private_pem):
    """Verify exactly one retained ordinary V2 score and return its unchanged ciphertext."""
    official._check_archive_commit(repo, pin)
    path, receipt_path = shadow_archive._score_paths(day, revision)
    body = archive.read_blob_bytes(repo, pin, path, max_bytes=32_768)
    raw_receipt = archive.read_blob_bytes(repo, pin, receipt_path, max_bytes=4096)
    encrypted = archive.read_blob_bytes(repo, pin, shadow_archive._metrics_path(path),
                                        max_bytes=shadow_archive.MAX_CIPHER_BYTES)
    archive.need(body is not None and raw_receipt is not None and encrypted is not None,
                 'GORICAL_CHAMPION_MONITOR_ARCHIVE_TRIPLET')
    public_report, receipt = json.loads(body), json.loads(raw_receipt)
    archive.need(type(public_report) is dict and public_report.get('schema') == shadow_archive.PUBLIC_SCORE_SCHEMA
                 and public_report.get('scope') == SCOPE and public_report.get('evaluation_sha256') == revision
                 and body == shadow_archive._public_score_bytes(public_report, day),
                 'GORICAL_CHAMPION_MONITOR_PUBLIC_BINDING')
    shadow_archive._check_public_score_revision(repo, pin, day, revision, path, body, receipt, encrypted=encrypted)
    index, code = receipt['official_index_commit'], receipt['scoring_code_commit']
    status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', index, pin, okay=True)
    archive.need(status == 0, 'GORICAL_CHAMPION_MONITOR_INDEX_ANCESTRY')
    metrics = open_score_metrics(encrypted, private_pem, day, report_ref=revision, scope=DAY_METRICS_SCOPE)
    archive.need(metrics.get('official_index_commit') == index and metrics.get('scoring_code_commit') == code,
                 'GORICAL_CHAMPION_MONITOR_PRIVATE_BINDING')
    return champion_daily_monitor(metrics.get('report'), public_report, official_index_commit=index,
                                  scoring_code_commit=code), encrypted
