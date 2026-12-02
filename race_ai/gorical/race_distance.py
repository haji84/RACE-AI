"""Read official programmed race distance from a previously admitted SP detail."""

from datetime import date
import re

from race_ai import keirin_official_sp_receipt as receipt


_RENDERER = '/sp/static/js/SC0201_v.js'
_ERROR = 'GORICAL_SCHEDULED_RACE_DISTANCE_UNVERIFIED'
HOLD_STAGES = frozenset(('HEADER_BINDING', 'RENDERER_UNVERIFIED', 'FIELD_MISSING', 'FIELD_INVALID'))
_DIGITS = str.maketrans('０１２３４５６７８９，', '0123456789,')


class RaceDistanceHold(ValueError):
    """Expose a fixed rejection category without returning raw source values."""

    def __init__(self, stage):
        if stage not in HOLD_STAGES:
            raise ValueError(_ERROR)
        super().__init__(_ERROR)
        self.stage = stage


def _renderer_present(document):
    matches = 0
    for node in document.nodes:
        if (node.tag != 'script' or not node.closed or node.attrs.get('src') != _RENDERER
                or node.attrs.get('type', 'text/javascript') != 'text/javascript'):
            continue
        ancestors, parent = set(), node.parent
        while parent is not None:
            ancestors.add(parent.tag)
            parent = parent.parent
        if ('html' in ancestors and {'head', 'body'} & ancestors
                and not {'template', 'noscript'} & ancestors):
            matches += 1
    return matches == 1


def _integer(raw, minimum, maximum, *, grouped=False):
    if type(raw) is str:
        number = raw.translate(_DIGITS)
        if grouped and re.fullmatch(r'[1-9][0-9]{0,2},[0-9]{3}', number):
            number = number.replace(',', '')
        if not re.fullmatch(r'[0-9]{1,5}', number):
            raise RaceDistanceHold('FIELD_INVALID')
        raw = int(number)
    if type(raw) is not int or not minimum <= raw <= maximum:
        raise RaceDistanceHold('FIELD_INVALID')
    return raw


def scheduled_race_distance(document, race_id):
    """Return official programmed metres and laps. Source admission belongs to the caller."""
    if type(race_id) is not str or not re.fullmatch(r'[0-9]{12}', race_id):
        raise RaceDistanceHold('HEADER_BINDING')
    try:
        event_day = date.fromisoformat(race_id[:8]).isoformat().replace('-', '/')
    except ValueError:
        raise RaceDistanceHold('HEADER_BINDING') from None
    race_no = int(race_id[10:])
    if (not 1 <= int(race_id[8:10]) <= 99 or not 1 <= race_no <= 12
            or not isinstance(document, receipt.calendar._Document)):
        raise RaceDistanceHold('HEADER_BINDING')
    try:
        data = receipt._embedded(document).get('SC0201')
    except receipt.OfficialSPReceiptError:
        raise RaceDistanceHold('HEADER_BINDING') from None
    header = data.get('C0201data') if type(data) is dict else None
    if (type(header) is not dict or type(data.get('resultCd')) is not int or data['resultCd'] != 0
            or type(header.get('selRaceNo')) is not int or header['selRaceNo'] != race_no
            or header.get('txtEventDate') != event_day):
        raise RaceDistanceHold('HEADER_BINDING')
    if not _renderer_present(document):
        raise RaceDistanceHold('RENDERER_UNVERIFIED')

    # The SC0201 renderer displays this exact pair as metres and laps.
    distance, laps = header.get('kyori'), header.get('syukai')
    if distance is None or distance == '' or laps is None or laps == '':
        raise RaceDistanceHold('FIELD_MISSING')
    return _integer(distance, 500, 6000, grouped=True), _integer(laps, 1, 20)
