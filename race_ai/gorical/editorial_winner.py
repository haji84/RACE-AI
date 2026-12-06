"""Score a committed editorial winner claim against a protected official result."""

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import re

from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .official import official_history_record


SCHEMA = 'GORICAL_PROSPECTIVE_EDITORIAL_WINNER_AUDIT_V1'
DAY = '2026-12-06'
RACE_ID = '202612068610'
COMMENT_ID = 7447787787
ISSUE_URL = 'https://api.github.com/repos/haji84/RACE-AI/issues/611'
COMMENT_UPDATED_AT = '2026-12-06T04:29:22Z'
COMMENT_BODY_SHA = 'cc6cdbc83b5f16f0f822a0b4b62eafa93bbef9db403d1f6267ba99200afe6012'
CLAIM_SHA = '770d0abd336eb3260e5d3818f0b3286ad0e462d38b3b6c4815820e21ff9e8c62'
SOURCE_SHA = 'c5bf294413edcca72d0d5f64c87ce60f5cccfdd7696461ef489042119dd72f89'
ORIGINAL = '9f0e6aee2b39b1d2f2cff91785427578bd17ec071ec33948663379949ed5f9cf'
OBSERVED_AT = '2026-12-06T13:27:36.574802+09:00'
DEADLINE = '2026-12-06T14:55:00+09:00'
OFFICIAL_CUTOFF = '2026-12-06T15:12:00+09:00'
RACE_START = '2026-12-06T15:15:00+09:00'
CLAIM_PACKET = 'docs/evidence/gorical-611/beppu10-editorial-reference.sealed.json'


def _claim_number(claim, expected_digest):
    if digest(claim) != expected_digest:
        raise ValueError('GORICAL_EDITORIAL_WINNER_CLAIM_HASH')
    if type(claim) is not dict or set(claim) != {'scoreable', 'qualitative'}:
        raise ValueError('GORICAL_EDITORIAL_WINNER_CLAIM_SCHEMA')
    marks, qualitative = claim['scoreable'], claim['qualitative']
    if type(marks) is not list or len(marks) != 1 or type(qualitative) is not list:
        raise ValueError('GORICAL_EDITORIAL_WINNER_CLAIM_SCHEMA')
    mark = marks[0]
    if (type(mark) is not dict or set(mark) != {'type', 'finish_rank', 'rider_number', 'reference_kind'}
            or mark['type'] != 'top_mark_wins' or mark['reference_kind'] != 'editorial_top_mark'
            or type(mark['finish_rank']) is not int or mark['finish_rank'] != 1
            or type(mark['rider_number']) is not int or not 1 <= mark['rider_number'] <= 9):
        raise ValueError('GORICAL_EDITORIAL_WINNER_MARK')
    return mark['rider_number']


def _verify_registration(comment, body_sha):
    user = comment.get('user')
    body = comment.get('body')
    if (comment.get('id') != COMMENT_ID or comment.get('issue_url') != ISSUE_URL
            or type(user) is not dict or user.get('login') != 'haji84'
            or type(body) is not str or sha256(body.encode()).hexdigest() != body_sha
            or RACE_ID not in body or CLAIM_SHA not in body
            or comment.get('updated_at') != COMMENT_UPDATED_AT
            or not clock(comment['created_at']) <= clock(COMMENT_UPDATED_AT)
            or not clock(OBSERVED_AT) <= clock(COMMENT_UPDATED_AT) < clock(DEADLINE)):
        raise ValueError('GORICAL_EDITORIAL_WINNER_LOCK')


def _verified_claim(repo, private_pem):
    client = GitHubEvidenceClient(token='')
    _verify_registration(client.json(f'/issues/comments/{COMMENT_ID}'), COMMENT_BODY_SHA)
    payload = codec.decrypt_evidence((repo / CLAIM_PACKET).read_bytes(), private_pem)
    safe = dict(day_jst=DAY, race_id=RACE_ID, claim_sha256=CLAIM_SHA, source_sha256=SOURCE_SHA,
                original_sha256=ORIGINAL, registration_comment_id=COMMENT_ID)
    if payload.get('safe_report') != safe or payload.get('day_jst') != DAY:
        raise ValueError('GORICAL_EDITORIAL_WINNER_CIPHER_BINDING')
    claim = payload['claim']
    return _claim_number(claim, CLAIM_SHA), len(claim['qualitative'])


def audit_registered_winner(repo, index_commit, private_pem, *, now=None):
    """Read one frozen claim at a pinned archive head and publish aggregate coverage."""
    if not private_pem:
        raise ValueError('GORICAL_EDITORIAL_WINNER_OWNER_KEY')
    now = clock((now if now is not None else datetime.now(timezone.utc)).isoformat())
    if now < clock(RACE_START):
        raise ValueError('GORICAL_EDITORIAL_WINNER_TOO_EARLY')
    if type(index_commit) is not str or not re.fullmatch(r'[0-9a-f]{40}', index_commit):
        raise ValueError('GORICAL_EDITORIAL_WINNER_ARCHIVE_PIN')
    number, qualitative = _verified_claim(repo, private_pem)
    store = records.RecordStore(repo, DAY, index_commit=index_commit, reuse_owner_key=True)
    original = store.index['originals'].get(RACE_ID, {})
    if (original.get('evidence_sha256') != ORIGINAL
            or clock(original['cutoff_at']) != clock(OFFICIAL_CUTOFF)):
        raise ValueError('GORICAL_EDITORIAL_WINNER_ORIGINAL_LINKAGE')
    versions = [row for row in store.index['results'].get(RACE_ID, ()) if clock(row['observed_at']) < now]
    state, hit, revision, source = 'WAIT_OFFICIAL_RESULT', None, None, None
    if versions:
        if any(clock(row['observed_at']) <= clock(RACE_START) for row in versions):
            raise ValueError('GORICAL_EDITORIAL_WINNER_RESULT_CLOCK')
        reader = OfficialHistory(store, private_pem, preselect_by_verified_roster=True)
        result = reader._latest(store, original, versions, now)
        if (not result or result['race_id'] != RACE_ID
                or result['source_original_evidence_sha256'] != ORIGINAL
                or result['result_revision_evidence_sha256'] != versions[-1]['evidence_sha256']):
            raise ValueError('GORICAL_EDITORIAL_WINNER_RESULT_LINKAGE')
        if not clock(RACE_START) < clock(result['result_source_observed_at']) <= clock(versions[-1]['observed_at']):
            raise ValueError('GORICAL_EDITORIAL_WINNER_SOURCE_CLOCK')
        revision = checked_sha(result['result_revision_evidence_sha256'])
        source = checked_sha(result['result_source_sha256'])
        history = official_history_record(result, now.isoformat())
        if history is None or number not in history['finish']:
            state = 'HOLD_STRICT_FINISH'
        else:
            state = 'SCORED'
            hit = int(history['finish'][0] == number)
    report = dict(
        schema=SCHEMA, state=state, day=DAY, race_id=RACE_ID, archive_commit=store.head,
        official_original_sha256=ORIGINAL, result_revision_sha256=revision, result_source_sha256=source,
        editorial_claim_sha256=CLAIM_SHA, editorial_source_sha256=SOURCE_SHA,
        registration_comment_id=COMMENT_ID, registration_body_sha256=COMMENT_BODY_SHA,
        editorial_observed_at=OBSERVED_AT, registered_at=COMMENT_UPDATED_AT, registration_deadline=DEADLINE,
        research_only=True, model_updates=0,
        counts=dict(registered_marks=1, official_results=int(hit is not None),
                    unobserved_qualitative_claims=qualitative),
    )
    return report, {'main_mark_hits': hit}
