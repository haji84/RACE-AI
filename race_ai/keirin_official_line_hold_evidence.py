"""Private official starter evidence for two independently replayable line holds.

These validators bind source facts. The protected caller must authenticate storage,
producer and independent readback before using the facts for model inference.
"""
from copy import deepcopy
from datetime import timedelta
from math import isfinite
import re

from . import keirin_official_nationwide_extension as extension
from .keirin_official_form_history import _aware

SCHEMA = 'RACE_AI_KEIRIN_OFFICIAL_LINE_HOLD_STARTER_EVIDENCE_V1'
CONTESTED = 'OFFICIAL_EXTENSION_CONTESTED_OR_MULTILEVEL_LINE_UNSUPPORTED'
# Captured official SJ0314 renderer: exactly fourteen slots on each displayed row.
_CONTEST_LINE_VIEW_SHA256 = '5bfbed915fd4f563e59088d18f171fe972c9d2de94727ca3aa015d29de00ab6f'
_CONTEST_COLUMNS = 14
_CONTEST_CELL = re.compile(r'[1-9]|1[0-9]|2[0-8]')
GROUP_COUNT_MISMATCH = 'OFFICIAL_EXTENSION_LINE_LABEL_GROUP_COUNT_MISMATCH'
LINE_STATUS = {
    GROUP_COUNT_MISMATCH: 'MISSING',
    CONTESTED: 'CONTESTED',
}
_CARD_FIELDS = frozenset(('list_raw', 'detail_raw', 'expected_day', 'venue_code', 'race_number',
                         'calendar_receipt', 'list_observed_at', 'detail_observed_at',
                         'list_sha256', 'detail_sha256', 'line_view_source'))
_RECEIPT_FIELDS = frozenset(('source_url', 'method', 'form_fields', 'http_status',
                            'captured_at', 'bytes_sha256', 'kind'))
_RECORD_FIELDS = frozenset(('schema', 'race_id', 'official_cutoff_at', 'validated_at', 'reason',
                           'line_status', 'card_arguments', 'detail_receipt'))


class OfficialLineHoldEvidenceError(ValueError):
    """Safe reason codes for rejecting unauthenticated starter evidence."""


def _need(ok, code):
    if not ok:
        raise OfficialLineHoldEvidenceError('OFFICIAL_LINE_HOLD_' + code)


def _replay(args, detail_receipt, reason, at, *, from_archive=False):
    _need(type(args) is dict and set(args) == _CARD_FIELDS and
          type(detail_receipt) is dict and set(detail_receipt) == _RECEIPT_FIELDS and
          type(reason) is str and reason in LINE_STATUS, 'SCHEMA')
    starter_args = {name: value for name, value in args.items() if name != 'line_view_source'}
    card = extension.parse_extension_starter(**starter_args, now=at)
    cutoff = _aware(card['official_cutoff_at'])
    _need(at <= cutoff - timedelta(minutes=15), 'T15_REQUIRED')
    _need(all(rider['registration_id'] != '000000' for rider in card['riders']), 'REGISTRATION_REQUIRED')

    calendar = args['calendar_receipt']
    list_at = _aware(args['list_observed_at'])
    detail_at = _aware(args['detail_observed_at'])
    listing = extension.receipt.parse_race_list(args['list_raw'], expected_day=args['expected_day'],
        expected_venue_code=args['venue_code'], observed_at=list_at, expected_sha256=args['list_sha256'],
        calendar_receipt=dict(calendar, observed_at=_aware(calendar['observed_at'])))
    ref = next(row for row in listing['race_references'] if row['race_no'] == args['race_number'])
    _need(ref['link_kind'] == '1' and ref['path'] == '/sp/race' and
          detail_receipt['source_url'] == card['source_url'] == 'https://keirin.jp/sp/race' and
          detail_receipt['method'] == 'POST' and
          detail_receipt['form_fields'] == {'encp': ref['opaque_reference'], 'disp': 'SJ0315'} and
          type(detail_receipt['http_status']) is int and detail_receipt['http_status'] == 200 and
          detail_receipt['kind'] == 'PROGRAM' and
          detail_receipt['bytes_sha256'] == card['source_sha256'] == args['detail_sha256'] and
          _aware(calendar['observed_at']) <= list_at <= detail_at ==
          _aware(detail_receipt['captured_at']) == _aware(card['source_observed_at']) <= at,
          'DETAIL_RECEIPT_BINDING')

    line_view = args['line_view_source']
    view_url = 'https://keirin.jp' + extension.LINE_VIEW_PATH
    doc = extension.card_api.browser_source._document(args['detail_raw'])
    _need(card['competition'] != 'GIRLS' and type(line_view) is dict and
          {'raw_bytes', 'expected_sha256', 'observed_at', 'receipt'} <= line_view.keys() and
          line_view.get('source_url') == line_view.get('request_url') == view_url and
          line_view.get('http_status') == 200 and
          _aware(line_view['observed_at']) <= at and
          any(node.tag == 'script' and node.attrs.get('src') == extension.LINE_VIEW_PATH
              for node in doc.nodes), 'LINE_SOURCE_REQUIRED')
    _need(line_view['receipt'] == dict(source_url=view_url, method='GET', form_fields=None, http_status=200,
          captured_at=_aware(line_view['observed_at']).isoformat(), bytes_sha256=line_view['expected_sha256'],
          kind='PROGRAM'), 'LINE_VIEW_RECEIPT')
    extension._source(line_view['raw_bytes'], line_view['expected_sha256'])
    historical_fragmented_hold = False
    try:
        layout = extension.parse_published_lines(args['detail_raw'], detail_sha256=args['detail_sha256'],
            starters=[rider['car'] for rider in card['riders']], competition=card['competition'],
            line_view_source=line_view)
    except extension.OfficialExtensionError as error:
        _need(str(error) == reason, 'LINE_HOLD_CHANGED')
    else:
        # Older receipts classified an otherwise valid layout above four groups as held.
        historical_fragmented_hold = (
            from_archive and reason == GROUP_COUNT_MISMATCH and len(layout['groups']) > 4
            and extension.receipt._embedded(doc)['SJ0314']['narabiyoso']['lineKeitai'] == 'コマ切れ'
        )
        _need(historical_fragmented_hold, 'LINE_ALREADY_VALID')
    if reason == CONTESTED:
        line = extension.receipt._embedded(doc)['SJ0314']['narabiyoso']
        levels = line.get('maxAxixY')
        _need(line.get('kyoHyoji') == 'true' or (type(levels) is int and levels > 1),
              'CONTEST_NOT_PUBLISHED')
    rebuilt = dict(card, line_status=LINE_STATUS[reason], line_groups=[], published_line_groups=[],
                   lines_known=False, lines_applicable=True)
    if historical_fragmented_hold:
        rebuilt['historical_fragmented_label_hold'] = True
    return rebuilt


def build(card_arguments, detail_receipt, reason, *, now):
    """Build starter evidence at its real validation time, before cutoff minus 15 minutes."""
    try:
        at = _aware(now)
        card = _replay(card_arguments, detail_receipt, reason, at)
    except (KeyError, TypeError, StopIteration):
        raise OfficialLineHoldEvidenceError('OFFICIAL_LINE_HOLD_MALFORMED_INPUT') from None
    return dict(schema=SCHEMA, race_id=card['race_id'], official_cutoff_at=card['official_cutoff_at'],
        validated_at=at.isoformat(), reason=reason, line_status=card['line_status'],
        card_arguments=deepcopy(card_arguments), detail_receipt=deepcopy(detail_receipt))


def _contest_layout(args, starters):
    """Project a single published second-position contest from authenticated bytes."""
    if len(starters) not in (7, 9):
        return None, 'FIELD_SIZE'
    if args['line_view_source']['expected_sha256'] != _CONTEST_LINE_VIEW_SHA256:
        return None, 'RENDERER_VERSION'
    doc = extension.card_api.browser_source._document(args['detail_raw'])
    line = extension.receipt._embedded(doc)['SJ0314']['narabiyoso']
    # The pinned renderer suppresses chushiFlg == "0". For JSON scalars,
    # its loose comparison also matches numeric zero and false.
    display_flag = line.get('chushiFlg')
    if (type(display_flag) not in (str, int, float, bool, type(None))
            or (type(display_flag) is float and not isfinite(display_flag))
            or display_flag in ('0', 0)):
        return None, 'ACTIVE_DISPLAY_UNVERIFIED'
    if (line.get('kyoHyoji') != 'true' or type(line.get('maxAxixY')) is not int
            or line['maxAxixY'] != 2):
        return None, 'NO_EXPLICIT_TWO_ROW_CONTEST'

    cells = {}
    for row in line['shaban']:
        cell = row.get('ichi')
        if type(cell) is not str or _CONTEST_CELL.fullmatch(cell) is None:
            return None, 'CELL_MAPPING'
        position = int(cell)
        if position in cells:
            return None, 'CELL_MAPPING'
        cells[position] = int(row['shaban'])
    if sorted(cells.values()) != sorted(starters):
        return None, 'CELL_MAPPING'
    upper = {position: car for position, car in cells.items() if position <= _CONTEST_COLUMNS}
    lower = [(position - _CONTEST_COLUMNS, car)
             for position, car in cells.items() if position > _CONTEST_COLUMNS]
    if len(lower) != 1:
        return None, 'LOWER_ROW_COUNT'
    column, competing_car = lower[0]
    if column not in upper or column - 1 not in upper or column - 2 in upper:
        return None, 'SECOND_POSITION_UNVERIFIED'

    groups = []
    previous = 0
    for position, car in sorted(upper.items()):
        if not groups or position != previous + 1:
            groups.append([])
        groups[-1].append((car, competing_car) if position == column else car)
        previous = position
    return groups, None


def verify(record, *, now, include_contest_layout=False):
    """Rebuild starter evidence and optionally project a verified research-only contest layout."""
    _need(type(record) is dict and set(record) == _RECORD_FIELDS and record['schema'] == SCHEMA,
          'RECORD_SCHEMA')
    at = _aware(record['validated_at'])
    _need(record['validated_at'] == at.isoformat() and at <= _aware(now), 'VALIDATION_CLOCK')
    try:
        card = _replay(record['card_arguments'], record['detail_receipt'], record['reason'], at, from_archive=True)
    except (KeyError, TypeError, StopIteration):
        raise OfficialLineHoldEvidenceError('OFFICIAL_LINE_HOLD_MALFORMED_INPUT') from None
    _need(all(record[field] == card[field] for field in ('race_id', 'official_cutoff_at', 'line_status')),
          'RECORD_BINDING')
    if include_contest_layout and record['reason'] == CONTESTED:
        layout, hold = _contest_layout(record['card_arguments'], [rider['car'] for rider in card['riders']])
        if layout is not None:
            card['contest_layout'] = layout
        else:
            card['contest_layout_hold'] = hold
    return card
