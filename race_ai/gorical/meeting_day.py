"""Recover a scheduled meeting ordinal from exact pre-T−15 official bytes."""
from datetime import timedelta
from hashlib import sha256
import re

from race_ai import keirin_github_origin_evidence as origin
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_sp_receipt as receipt
from research.chatgpt_dt_r1.policy import check_race_day, checked_day, checked_sha


_T15 = timedelta(minutes=15)
_DAY_LABEL = re.compile(r'(初日|最終日|[2-9]日目)\(([0-9]{1,2})/([0-9]{1,2})\)')
_ERROR = 'GORICAL_SCHEDULED_MEETING_DAY_UNVERIFIED'


_HOLD_STAGES = frozenset({
    'ORIGINAL_IDENTITY', 'WRAPPER_SHA', 'PRODUCER_RECEIPT',
    'PRODUCER_WRAPPER_BINDING', 'SOURCE_CLOCKS',
    'OFFICIAL_LIST_OR_DETAIL', 'CALENDAR_RANGE_OR_DAY_LABEL',
})
_SOURCE_ERRORS = (KeyError, TypeError, ValueError, AttributeError, StopIteration, OverflowError)


class MeetingDayEvidenceHold(ValueError):
    """A safe rejection category for aggregate provenance diagnostics."""

    def __init__(self, stage):
        if stage not in _HOLD_STAGES:
            raise ValueError(_ERROR)
        super().__init__(_ERROR)
        self.stage = stage


def _need(condition):
    if not condition:
        raise ValueError(_ERROR)


def _check_race_documents(args, day, rid, cutoff):
    aware = records.form._aware
    cal = args['calendar_receipt']
    _need(type(cal) is dict)
    # The archive preserves timestamps as ISO text, while the parsers take
    # a zoned datetime, as in the official starter replay.
    cal = dict(cal, observed_at=aware(cal['observed_at']))
    venue = args['venue_code']
    list_at, detail_at = (aware(args[key]) for key in ('list_observed_at', 'detail_observed_at'))
    common = dict(expected_day=day, expected_venue_code=venue, calendar_receipt=cal)
    listing = receipt.parse_race_list(args['list_raw'], observed_at=list_at,
                                     expected_sha256=args['list_sha256'], **common)
    detail = receipt.parse_race_detail(args['detail_raw'], observed_at=detail_at,
        expected_sha256=args['detail_sha256'], expected_race_number=args['race_number'], **common)
    _need(detail['race_id'] == rid and aware(detail['official_cutoff_at']) == cutoff
          and detail['race_cancelled'] is False
          and any(row['race_id'] == rid for row in listing['day_roster_manifest']['races'])
          and any(row['race_no'] == args['race_number'] and row['link_kind'] == '1'
                  for row in listing['race_references']))
    return cal, venue, list_at


def _scheduled_day(args, day, rid, cutoff):
    stage = 'OFFICIAL_LIST_OR_DETAIL'
    try:
        cal, venue, list_at = _check_race_documents(args, day, rid, cutoff)
        raw_list, list_sha = args['list_raw'], args['list_sha256']
        stage = 'CALENDAR_RANGE_OR_DAY_LABEL'
        _, meeting = receipt._calendar_binding(cal, day, venue, list_at)
        start, end, event_day = map(checked_day, (meeting['start_date_jst'], meeting['end_date_jst'], day))
        ordinal = (event_day - start).days + 1
        _need(start <= event_day <= end and 1 <= ordinal <= 10)
        groups = receipt._embedded(receipt._body(raw_list, list_sha))['SJ0301']['kaisaiDayList']
        labels = [match[1] for group in groups
                  if (match := _DAY_LABEL.fullmatch(receipt._norm(group['strKaisaiNitijName'])))
                  and (int(match[2]), int(match[3])) == (event_day.month, event_day.day)]
        _need(len(labels) == 1)
        label = labels[0]
        expected = {'初日': event_day == start, '最終日': event_day == end, f'{ordinal}日目': True}
        _need(expected.get(label) is True)
        return ordinal
    except _SOURCE_ERRORS:
        raise MeetingDayEvidenceHold(stage) from None


def _verified_card_arguments(payload, meta, producer_packet):
    """Bind a re-admitted wrapper to the exact protected producer commitment.

    The caller independently verifies the same archive envelope and the
    original's baseline readback. This function ties the calendar/list bytes to
    the wrapper committed by the successful producer by the original's T−15.
    """
    aware = records.form._aware
    stage = 'ORIGINAL_IDENTITY'
    try:
        day, rid = payload['day_jst'], payload['race_id']
        baseline, snapshot = payload['baseline'], payload['snapshot']
        cutoff = aware(meta['cutoff_at'])
        check_race_day(day, meta['cutoff_at'])
        _need(payload['schema'] == records.PRE_SCHEMA and meta['kind'] == 'original'
              and rid == meta['race_id'] == baseline['race_id'] == snapshot['race_id']
              and cutoff == aware(snapshot['published_cutoff_at']) == aware(baseline['published_cutoff_at'])
              and checked_sha(baseline['source_facts_sha256']) == records.model.digest(snapshot))
        stage = 'WRAPPER_SHA'
        _need(checked_sha(meta['evidence_sha256']) ==
              sha256(records.history._canonical(records.wire(payload))).hexdigest())
        stage = 'PRODUCER_RECEIPT'
        proof = origin._bundle(producer_packet, role='producer', policy=records.POLICY)
        report = proof['report']
        stage = 'PRODUCER_WRAPPER_BINDING'
        baseline_sha = checked_sha(meta['baseline_cipher_sha256'])
        _need(meta['producer_run_id'] == payload['producer_run_id'] == str(proof['run_id'])
              and meta['producer_commit'] == payload['producer_commit'] == proof['commit']
              and origin._report_rows(report, role='producer', day=day).get(rid) ==
              baseline_sha == payload['baseline_cipher_sha256'])
        row = next(row for row in report['new_encrypted_originals'] if row['race_id'] == rid)
        _need(row['evidence_cipher_sha256'] == checked_sha(meta['cipher_sha256'])
              and row['baseline_prediction_sha256'] == checked_sha(baseline['prediction_sha256']))
        stage = 'SOURCE_CLOCKS'
        args = payload['baseline_arguments']['card_arguments']
        detail_at = aware(args['detail_observed_at'])
        detail_source = snapshot['cutoff_source']
        archive_at = aware(meta['observed_at'])
        published_at = origin._time(producer_packet['artifact']['created_at'])
        _need(args['expected_day'] == day and detail_source['bytes_sha256'] == args['detail_sha256']
              and aware(detail_source['captured_at']) == detail_at
              and aware(args['calendar_receipt']['observed_at']) <= aware(args['list_observed_at'])
              <= detail_at <= aware(snapshot['as_of']) <= aware(baseline['generated_at'])
              <= aware(payload['baseline_sealed_at']) <= archive_at
              and proof['started_at'] <= archive_at <= published_at <= proof['completed_at'] <= cutoff - _T15)
        return args, day, rid, cutoff
    except _SOURCE_ERRORS:
        raise MeetingDayEvidenceHold(stage) from None


def verified_scheduled_meeting_day(payload, meta, producer_packet) -> int:
    """Read the scheduled meeting ordinal from the verified race documents."""
    return _scheduled_day(*_verified_card_arguments(payload, meta, producer_packet))
