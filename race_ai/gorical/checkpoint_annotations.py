"""Read separately reviewed checkpoint labels from a protected research checkout."""

from datetime import datetime
import json
from pathlib import Path
import re

from research.chatgpt_dt_r1.policy import checked_sha, clock, digest


_PATH = Path('docs/evidence/gorical-611/dec3-beppu-prospective-checkpoint.observations.json')
_SCHEMA = 'GORICAL_PROSPECTIVE_CHECKPOINT_ANNOTATIONS_V1'
_MAX_BYTES = 65_536
_EDITORIAL_SOURCES = ('editorial_explicit', 'editorial_continuity')
# Add a packet digest only after its exact sources and labels have been independently reviewed.
_REVIEWED_PACKET_DIGESTS = frozenset()
_APPROVED_VIDEO_DERIVATIVES = frozenset()
_ENVELOPE_FIELDS = {'schema', 'plan_sha256', 'frozen_at', 'annotations', 'evidence_sha256'}
_ANNOTATION_FIELDS = {
    'race_id', 'phase', 'source', 'official_original_sha256', 'result_revision_sha256',
    'car', 'registration_id', 'observed_at', 'reviewed_at', 'source_url', 'source_sha256', 'review_sha256',
}


def _require(valid, reason):
    if not valid:
        raise ValueError('GORICAL_CHECKPOINT_ANNOTATIONS_' + reason)


def _unique_fields(pairs):
    fields = dict(pairs)
    _require(len(fields) == len(pairs), 'DUPLICATE_JSON_FIELD')
    return fields


def _read_packet(path, *, fields=_ENVELOPE_FIELDS):
    _require(path.resolve() == path, 'PATH')
    try:
        path.stat()
    except FileNotFoundError:
        return None
    _require(path.is_file(), 'PATH')
    with path.open('rb') as stream:
        raw = stream.read(_MAX_BYTES + 1)
    _require(0 < len(raw) <= _MAX_BYTES, 'SIZE')
    try:
        packet = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_fields)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ValueError('GORICAL_CHECKPOINT_ANNOTATIONS_JSON') from None
    _require(type(packet) is dict and set(packet) == fields, 'SCHEMA')
    return packet


def _checked_row(row, cases, phases, frozen):
    _require(type(row) is dict and set(row) == _ANNOTATION_FIELDS, 'ROW_FIELDS')
    race_id, phase, source = row['race_id'], row['phase'], row['source']
    _require(type(race_id) is str and race_id in cases and type(phase) is str and phase in phases, 'COHORT')
    original = cases[race_id]
    _require(checked_sha(row['official_original_sha256']) == original['official_original_sha256'], 'OFFICIAL_ORIGINAL')
    for field in ('result_revision_sha256', 'source_sha256', 'review_sha256'):
        checked_sha(row[field])
    _require(type(row['car']) is int and 1 <= row['car'] <= 9
             and type(row['registration_id']) is str
             and re.fullmatch(r'(?!000000)[0-9]{6}', row['registration_id']) is not None, 'IDENTITY')
    _require(clock(original['cutoff_at']) < clock(row['observed_at']) <= clock(row['reviewed_at']) <= frozen,
             'OBSERVATION_CLOCK')
    url = row['source_url']
    _require(type(url) is str and 0 < len(url) <= 250, 'SOURCE_URL')
    if source in _EDITORIAL_SOURCES:
        _require(re.fullmatch(
            r'https://(?:www\.)?keirin\.jp/pc/dfw/portal/guest/report/(?:[A-Za-z0-9_-]+/)+[A-Za-z0-9_-]+\.html',
            url,
        ) is not None, 'EDITORIAL_SOURCE')
    else:
        _require(source == 'reviewed_video' and row['source_sha256'] in _APPROVED_VIDEO_DERIVATIVES,
                 'SOURCE_UNAPPROVED')
    return race_id, phase, source


def load_annotations(repo, registration, *, as_of):
    """Return admitted rows, or no rows if the fixed optional packet is absent.

    The protected checkout pins the digest of each independently reviewed packet.
    The settlement caller must still verify official result revision and rider.
    """
    packet = _read_packet(Path(repo).resolve() / _PATH)
    if packet is None:
        return ()
    _require(packet['schema'] == _SCHEMA and checked_sha(packet['plan_sha256']) == registration['plan_sha256'],
             'REGISTRATION')
    packet_sha = checked_sha(packet['evidence_sha256'])
    _require(packet_sha == digest({k: v for k, v in packet.items() if k != 'evidence_sha256'}), 'DIGEST')
    _require(packet_sha in _REVIEWED_PACKET_DIGESTS, 'REVIEW_NOT_PINNED')
    frozen = clock(packet['frozen_at'])
    _require(frozen <= clock(as_of.isoformat() if isinstance(as_of, datetime) else as_of), 'FREEZE_CLOCK')
    cases = {case['race_id']: case for case in registration['cases']}
    phases = set(registration['phases'])
    rows = packet['annotations']
    _require(type(rows) is list and len(rows) <= len(cases) * len(phases) * 3, 'ROW_COUNT')
    seen, phase_claims = set(), {}
    for row in rows:
        key = _checked_row(row, cases, phases, frozen)
        _require(key not in seen, 'DUPLICATE_SOURCE')
        seen.add(key)
        identity = (row['result_revision_sha256'], row['car'], row['registration_id'])
        _require(phase_claims.setdefault(key[:2], identity) == identity, 'AMBIGUOUS_LEADER')
    return tuple(rows)
