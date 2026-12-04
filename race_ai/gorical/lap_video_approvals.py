"""Admit protected, owner-encrypted direct lap measurements by exact result revision."""

from datetime import datetime
from hashlib import sha256
from pathlib import Path
import re

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1.policy import check_race_day, checked_day, checked_sha, clock, digest

from .checkpoint_annotations import _read_packet
from .lap_segment_video import match_reviewed_laps


APPROVAL_ROOT = 'docs/evidence/gorical-611/lap-video'
APPROVAL_SCHEMA = 'GORICAL_LAP_VIDEO_APPROVALS_V1'
REVIEW_SCHEMA = 'GORICAL_LAP_VIDEO_REVIEW_V1'
_ERROR = 'GORICAL_LAP_VIDEO_APPROVAL_INVALID'
_CIPHER_ROOT = 'state/keirin/research/gorical-video/v1'
_FIELDS = {'schema', 'day_jst', 'evidence_sha256', 'approvals'}
_REVIEW_DIGESTS = {'video_evidence_sha256', 'review_sha256', 'rights_sha256'}
_ROW_DIGESTS = _REVIEW_DIGESTS | {'official_original_sha256', 'result_revision_sha256', 'cipher_sha256'}
_ROW_FIELDS = _ROW_DIGESTS | {'archive_commit', 'approved_at'}
_MATCH_FIELDS = {'race_id', 'day_jst', 'cutoff_at', 'original_evidence_sha256', 'result_revision_sha256',
                 'available_at', 'video_evidence_sha256'}
_PACKET_FIELDS = _MATCH_FIELDS | _REVIEW_DIGESTS | {'schema', 'segments', 'safe_report', 'video_clock'}
_CLOCK_FIELDS = {'source_sha256', 'time_base_numerator', 'time_base_denominator', 'continuous_pts',
                 'continuity_review_sha256'}
_MAX_PTS = (1 << 53) - 1
_END = {'early': 'FINAL_BACK', 'final': 'GOAL'}


def _need(valid):
    if not valid:
        raise ValueError(_ERROR)


def _at(value):
    return clock(value.isoformat() if isinstance(value, datetime) else value)


def load_approvals(repo, day, *, as_of):
    """Return only reviewed manifest rows available at the evaluation clock."""
    try:
        day = checked_day(day).isoformat()
        as_of = _at(as_of)
        path = Path(repo).resolve() / APPROVAL_ROOT / f'{day}.approvals.json'
        packet = _read_packet(path, fields=_FIELDS)
        if packet is None:
            return ()
        rows = packet['approvals']
        _need(packet['schema'] == APPROVAL_SCHEMA and packet['day_jst'] == day
              and checked_sha(packet['evidence_sha256']) == digest({k: v for k, v in packet.items() if k != 'evidence_sha256'})
              and type(rows) is list and len(rows) <= 64)
        available, identities = [], set()
        for row in rows:
            _need(type(row) is dict and row.keys() == _ROW_FIELDS
                  and type(row['archive_commit']) is str and archive.COMMIT.fullmatch(row['archive_commit']))
            for field in _ROW_DIGESTS:
                checked_sha(row[field])
            identity = row['official_original_sha256'], row['result_revision_sha256']
            _need(identity not in identities)
            identities.add(identity)
            if clock(row['approved_at']) <= as_of:
                available.append(row)
        return tuple(available)
    except (OSError, TypeError, ValueError):
        raise ValueError(_ERROR) from None


def _pts_pair(value, lower, upper):
    _need(type(value) is list and len(value) == 2 and all(type(tick) is int for tick in value)
          and lower <= value[0] <= value[1] <= upper)
    return value


def _direct_intervals(segments, native_clock, review_sha):
    _need(type(native_clock) is dict and native_clock.keys() == _CLOCK_FIELDS
          and native_clock['continuity_review_sha256'] == review_sha)
    checked_sha(native_clock['source_sha256'])
    numerator, denominator = native_clock['time_base_numerator'], native_clock['time_base_denominator']
    _need(type(numerator) is int and type(denominator) is int
          and 1 <= numerator <= min(denominator, 1_000_000) and denominator <= 1_000_000_000)
    first, last = _pts_pair(native_clock['continuous_pts'], 0, _MAX_PTS)
    _need(first < last and type(segments) is dict and segments and segments.keys() <= _END.keys())
    intervals, crossings = {}, {}
    for name, segment in segments.items():
        _need(type(segment) is dict and segment.keys() == {'start', 'end', 'crossings'}
              and segment['start'] == 'FINAL_HOME' and segment['end'] == _END[name]
              and type(segment['crossings']) is dict and 1 <= len(segment['crossings']) <= 9)
        values = segment['crossings']
        crossings[name], intervals[name] = values, {}
        for car, rider in values.items():
            _need(type(rider) is list and len(rider) == 3)
            registration, start, end = rider
            start_lo, start_hi = _pts_pair(start, first, last)
            end_lo, end_hi = _pts_pair(end, first, last)
            _need(start_hi < end_lo)
            intervals[name][car] = (registration, ((end_lo - start_hi) * numerator / denominator,
                                                   (end_hi - start_lo) * numerator / denominator))
    early, final = crossings.get('early', {}), crossings.get('final', {})
    for car in early.keys() & final.keys():
        _need(early[car][:2] == final[car][:2] and early[car][2][1] < final[car][2][0])
    return intervals


def _review(packet, approval, original, result, at):
    _need(type(packet) is dict and packet.keys() == _PACKET_FIELDS and packet['schema'] == REVIEW_SCHEMA
          and packet['safe_report'] == {'day_jst': result['day']}
          and packet['available_at'] == approval['approved_at']
          and all(packet[key] == approval[key] for key in _REVIEW_DIGESTS))
    review = {field: packet[field] for field in _MATCH_FIELDS}
    review['intervals'] = _direct_intervals(packet['segments'], packet['video_clock'], approval['review_sha256'])
    # The existing matcher owns result, roster, and interval semantics. No forecast or scoring is needed here.
    match_reviewed_laps(review, original, result, {}, at)
    return review


def read_approved_lap_review(repo, pin, private_pem, original, result, at):
    """Return the existing lap matcher contract for the one approved same-race revision."""
    try:
        at = _at(at)
        day = checked_day(result['day']).isoformat()
        original_sha = checked_sha(original['evidence_sha256'])
        revision = checked_sha(result['result_revision_evidence_sha256'])
        approval = next((row for row in load_approvals(repo, day, as_of=at)
                         if (row['official_original_sha256'], row['result_revision_sha256']) == (original_sha, revision)), None)
        if approval is None:
            return None
        race = result['race_id']
        check_race_day(day, result['cutoff_at'])
        _need(type(race) is str and re.fullmatch(day.replace('-', '') + r'[0-9]{4}', race)
              and race == original['race_id'] and clock(original['cutoff_at']) == clock(result['cutoff_at'])
              and original_sha == result['source_original_evidence_sha256'])
        if not clock(result['cutoff_at']) < clock(result['result_at']) <= clock(approval['approved_at']) <= at:
            return None
        revision_pin = approval['archive_commit']
        records._check_archive_commit(repo, pin)
        records._check_archive_commit(repo, revision_pin)
        status, _ = archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', revision_pin, pin, okay=True)
        if status == 1:
            return None
        _need(status == 0)
        cipher = approval['cipher_sha256']
        raw = archive.read_blob_bytes(repo, revision_pin, f'{_CIPHER_ROOT}/{day}/{cipher}.sealed.json',
                                      max_bytes=128 * 1024)
        _need(type(raw) is bytes and sha256(raw).hexdigest() == cipher)
        packet = codec.decrypt_evidence(raw, private_pem)
        return _review(packet, approval, original, result, at)
    except (KeyError, OSError, OverflowError, TypeError, ValueError):
        raise ValueError(_ERROR) from None
