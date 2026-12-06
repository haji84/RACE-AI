"""Score a committed editorial winner claim against a protected official result."""

from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re

from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import check_race_day, checked_day, checked_sha, clock, digest

from .official import T15, official_history_record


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



_REGISTRATION_DIRECTORY = Path('docs/evidence/gorical-611/editorial-winner')
_REGISTRATION_SCHEMA = 'GORICAL_PROSPECTIVE_EDITORIAL_WINNER_REGISTRATION_V1'
_SOURCE_SCHEMA = 'GORICAL_EDITORIAL_PUBLIC_MARK_REFERENCE_V1'


def _legacy_registration():
    return dict(day=DAY, race_id=RACE_ID, comment_id=COMMENT_ID, comment_body_sha256=COMMENT_BODY_SHA,
                comment_updated_at=COMMENT_UPDATED_AT, claim_sha256=CLAIM_SHA, source_sha256=SOURCE_SHA,
                original_sha256=ORIGINAL, observed_at=OBSERVED_AT, registration_deadline=DEADLINE,
                official_cutoff=OFFICIAL_CUTOFF, race_start=RACE_START)


def _load_registration(repo, day, race_id):
    checked_day(day)
    if race_id is None:
        if day != DAY:
            raise ValueError('GORICAL_EDITORIAL_WINNER_DAY')
        return _legacy_registration(), repo / CLAIM_PACKET
    if (type(race_id) is not str or race_id[8:10] == '00' or
            re.fullmatch(day.replace('-', '') + r'[0-9]{2}(?:0[1-9]|1[0-2])', race_id) is None):
        raise ValueError('GORICAL_EDITORIAL_WINNER_RACE_ID')
    directory = repo / _REGISTRATION_DIRECTORY
    try:
        registration = json.loads((directory / f'{race_id}.json').read_bytes())
    except (OSError, ValueError):
        raise ValueError('GORICAL_EDITORIAL_WINNER_REGISTRATION_FILE') from None
    expected = _legacy_registration().keys() | {'schema', 'publisher_cutoff'}
    if (type(registration) is not dict or registration.keys() != expected or
            (registration['schema'], registration['day'], registration['race_id']) !=
            (_REGISTRATION_SCHEMA, day, race_id) or
            type(registration['comment_id']) is not int or registration['comment_id'] <= 0):
        raise ValueError('GORICAL_EDITORIAL_WINNER_REGISTRATION_FIELDS')
    for field in ('comment_body_sha256', 'claim_sha256', 'source_sha256', 'original_sha256'):
        checked_sha(registration[field], 'GORICAL_EDITORIAL_WINNER_REGISTRATION_SHA')
    for field in ('official_cutoff', 'publisher_cutoff', 'race_start'):
        check_race_day(day, registration[field])
    official = clock(registration['official_cutoff'])
    publisher = clock(registration['publisher_cutoff'])
    limit = clock(registration['registration_deadline'])
    if (limit != min(official, publisher) - T15 or
            not clock(registration['observed_at']) <= clock(registration['comment_updated_at']) < limit or
            not max(official, publisher) <= clock(registration['race_start'])):
        raise ValueError('GORICAL_EDITORIAL_WINNER_REGISTRATION_CLOCK')
    return registration, directory / f'{race_id}.sealed.json'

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


def _verify_registration(comment, body_sha, registration=None):
    row = _legacy_registration() if registration is None else registration
    user = comment.get('user')
    body = comment.get('body')
    updated = row['comment_updated_at']
    required_hashes = (row['claim_sha256'],)
    if row.get('schema') == _REGISTRATION_SCHEMA:
        required_hashes += (row['source_sha256'], row['original_sha256'])
    if (comment.get('id') != row['comment_id'] or comment.get('issue_url') != ISSUE_URL
            or type(user) is not dict or user.get('login') != 'haji84'
            or type(body) is not str or sha256(body.encode()).hexdigest() != body_sha
            or row['race_id'] not in body or any(value not in body for value in required_hashes)
            or comment.get('updated_at') != updated
            or not clock(comment['created_at']) <= clock(updated)
            or not clock(row['observed_at']) <= clock(updated) < clock(row['registration_deadline'])):
        raise ValueError('GORICAL_EDITORIAL_WINNER_LOCK')


def _verified_claim(repo, private_pem, *, registration=None, claim_packet=None):
    row = _legacy_registration() if registration is None else registration
    claim_packet = (repo / CLAIM_PACKET) if claim_packet is None else claim_packet
    client = GitHubEvidenceClient()
    _verify_registration(client.json(f"/issues/comments/{row['comment_id']}"), row['comment_body_sha256'], row)
    payload = codec.decrypt_evidence(claim_packet.read_bytes(), private_pem)
    safe = dict(day_jst=row['day'], race_id=row['race_id'], claim_sha256=row['claim_sha256'],
                source_sha256=row['source_sha256'], original_sha256=row['original_sha256'],
                registration_comment_id=row['comment_id'])
    if payload.get('safe_report') != safe or payload.get('day_jst') != row['day']:
        raise ValueError('GORICAL_EDITORIAL_WINNER_CIPHER_BINDING')
    claim = payload['claim']
    number = _claim_number(claim, row['claim_sha256'])
    if row.get('schema') == _REGISTRATION_SCHEMA:
        source = payload.get('source_reference')
        expected = dict(schema=_SOURCE_SCHEMA, day=row['day'], race_id=row['race_id'],
                        publisher_reported_cutoff=row['publisher_cutoff'], displayed_start=row['race_start'],
                        observed_at=row['observed_at'], race_front_mark_car=number)
        if (type(source) is not dict or digest(source) != row['source_sha256'] or
                any(source.get(key) != value for key, value in expected.items())):
            raise ValueError('GORICAL_EDITORIAL_WINNER_PUBLISHER_BINDING')
    return number, len(claim['qualitative'])


def audit_registered_winner(repo, index_commit, private_pem, *, day=DAY, race_id=None, now=None,
                            synthetic_local=False):
    """Read one frozen claim at a pinned archive head and publish aggregate coverage."""
    if not private_pem:
        raise ValueError('GORICAL_EDITORIAL_WINNER_OWNER_KEY')
    registration, claim_packet = _load_registration(repo, day, race_id)
    race_id = registration['race_id']
    scheduled_start = clock(registration['race_start'])
    now = clock((now if now is not None else datetime.now(timezone.utc)).isoformat())
    if now < scheduled_start:
        raise ValueError('GORICAL_EDITORIAL_WINNER_TOO_EARLY')
    if type(index_commit) is not str or not re.fullmatch(r'[0-9a-f]{40}', index_commit):
        raise ValueError('GORICAL_EDITORIAL_WINNER_ARCHIVE_PIN')
    number, qualitative = _verified_claim(repo, private_pem, registration=registration, claim_packet=claim_packet)
    store = records.RecordStore(repo, day, index_commit=index_commit, reuse_owner_key=True,
                                **({'synthetic_local': True} if synthetic_local else {}))
    original = store.index['originals'].get(race_id, {})
    if (original.get('evidence_sha256') != registration['original_sha256']
            or clock(original['cutoff_at']) != clock(registration['official_cutoff'])):
        raise ValueError('GORICAL_EDITORIAL_WINNER_ORIGINAL_LINKAGE')
    versions = [row for row in store.index['results'].get(race_id, ()) if clock(row['observed_at']) < now]
    state, hit, revision, source = 'WAIT_OFFICIAL_RESULT', None, None, None
    if versions:
        if any(clock(row['observed_at']) <= scheduled_start for row in versions):
            raise ValueError('GORICAL_EDITORIAL_WINNER_RESULT_CLOCK')
        reader = OfficialHistory(store, private_pem, preselect_by_verified_roster=True)
        result = reader._latest(store, original, versions, now)
        if (not result or result['race_id'] != race_id
                or result['source_original_evidence_sha256'] != registration['original_sha256']
                or result['result_revision_evidence_sha256'] != versions[-1]['evidence_sha256']):
            raise ValueError('GORICAL_EDITORIAL_WINNER_RESULT_LINKAGE')
        if not scheduled_start < clock(result['result_source_observed_at']) <= clock(versions[-1]['observed_at']):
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
        schema=SCHEMA, state=state, day=day, race_id=race_id, archive_commit=store.head,
        official_original_sha256=registration['original_sha256'], result_revision_sha256=revision, result_source_sha256=source,
        editorial_claim_sha256=registration['claim_sha256'], editorial_source_sha256=registration['source_sha256'],
        registration_comment_id=registration['comment_id'], registration_body_sha256=registration['comment_body_sha256'],
        editorial_observed_at=registration['observed_at'], registered_at=registration['comment_updated_at'],
        registration_deadline=registration['registration_deadline'],
        research_only=True, model_updates=0,
        counts=dict(registered_marks=1, official_results=int(hit is not None),
                    unobserved_qualitative_claims=qualitative),
    )
    return report, {'main_mark_hits': hit}
