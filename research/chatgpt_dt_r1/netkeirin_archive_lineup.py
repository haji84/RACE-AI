"""Read the published lineup projection of one pinned netkeirin-derived archive."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import re
import sqlite3
from unicodedata import normalize

from .data import ArchiveError, _verify_file

RELEASE_ASSET_ID = 426349557
RELEASE_SHA256 = '188a04241809a41ae9f7bfac3861225666361c6d3cb81e3387ddf4815e6b14e0'
RELEASE_BYTES = 100_343_808
FIRST_DATE, STOP_DATE = '20240101', '20260101'
RESULT_TABLE = 'race_results'
LINE_COLUMNS = ('race_id', 'bike_number', 'rider_name', 'prefecture', 'line_group', 'line_role')
POSITIONS = {'自力': 1, '番手': 2, '3番手': 3}
PREFECTURES = frozenset('''北海道 青森 岩手 宮城 秋田 山形 福島 茨城 栃木 群馬 埼玉 千葉 東京 神奈川
新潟 富山 石川 福井 山梨 長野 岐阜 静岡 愛知 三重 滋賀 京都 大阪 兵庫 奈良 和歌山 鳥取 島根 岡山
広島 山口 徳島 香川 愛媛 高知 福岡 佐賀 長崎 熊本 大分 宮崎 鹿児島 沖縄'''.split())


def read_lineup_release(path):
    """Bind the release bytes and expose no odds or finishing-order columns."""
    path, _, size = _verify_file(path, {str(path): RELEASE_SHA256})
    if size != RELEASE_BYTES:
        raise ArchiveError('LINEUP_RELEASE_BYTES_MISMATCH')
    columns = ','.join(LINE_COLUMNS)
    index = defaultdict(list)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA trusted_schema=OFF')
        if [tuple(row) for row in db.execute('PRAGMA quick_check')] != [('ok',)]:
            raise ArchiveError('LINEUP_RELEASE_INTEGRITY_FAILED')
        actual = {row[1] for row in db.execute('PRAGMA table_info(race_results)')}
        if not set(LINE_COLUMNS) <= actual:
            raise ArchiveError('LINEUP_RELEASE_SCHEMA_MISMATCH')
        db.set_authorizer(lambda action, table, column, *_: sqlite3.SQLITE_OK if
                          action == sqlite3.SQLITE_SELECT or (action == sqlite3.SQLITE_READ and
                          table == RESULT_TABLE and column in LINE_COLUMNS) else sqlite3.SQLITE_DENY)
        for row in db.execute(f'SELECT {columns} FROM race_results '
                              'WHERE race_id >= ? AND race_id < ?', (FIRST_DATE, STOP_DATE)):
            if type(row['race_id']) is not str or not re.fullmatch(r'20[0-9]{10}', row['race_id']):
                raise ArchiveError('LINEUP_RELEASE_RACE_KEY_INVALID')
            index[row['race_id']].append(dict(row))
    return index


def _compact(value):
    return ''.join(normalize('NFKC', value or '').split())


def _prefecture(value):
    return re.sub(r'(?<=.{2})[都府県]$', '', _compact(value))


def _card_name(rider, source):
    name = normalize('NFKC', rider.get('name') or '').strip()
    prefecture = _prefecture(rider.get('pref'))
    if source == 'pinned_monthly_csv' and (prefix := re.fullmatch(r'(.+?)\s{2,}([^\s]+)', name)):
        # The legacy CSV can split 群馬 into the 群 badge in the name and 馬 in the prefecture.
        badge = prefix[2]
        joined = _prefecture(badge + prefecture)
        if prefecture in PREFECTURES and badge in {prefecture, prefecture[:1]}:
            name = prefix[1]
        elif len(badge) == 1 and prefecture and joined in PREFECTURES:
            name, prefecture = prefix[1], joined
    return _compact(name), prefecture


def _matches_name(observed, observed_prefecture, card_name, card_prefecture):
    if not observed or not card_name:
        return False
    return observed == card_name or (len(observed) >= 3 and observed == card_name[:-1] and
                                    bool(observed_prefecture) and observed_prefecture == card_prefecture)


def match_archived_lineup(card, rows):
    """Cross-check the entire historical card and return reconstructible orders only.

    Short published names require a unique same-card name prefix at the same car
    and matching prefecture. This join does not attest an official rider ID or
    a pre-cutoff clock. Groups with a collapsed fourth or later position are held.
    """
    if not rows:
        return 'archive_missing', []
    rid = card['race_id']
    if any(r['race_id'] != rid for r in rows) or rid != card['date'].replace('-', '') + card['venue'] + rid[-2:]:
        return 'race_id_conflict', []
    riders = card['riders']
    if riders and all(r['rider_class'] == 'L1' for r in riders):
        return 'not_applicable', []
    cars = {r['car'] for r in riders}
    if len(cars) != len(riders) or len(rows) != len(cars) or {r['bike_number'] for r in rows} != cars:
        return 'roster_cars', []
    identities = {rider['car']: _card_name(rider, card['source']) for rider in riders}
    for row in rows:
        observed, prefecture = _compact(row['rider_name']), _prefecture(row['prefecture'])
        identified = {car for car, (name, region) in identities.items() if _matches_name(observed, prefecture, name, region)}
        if identified != {row['bike_number']}:
            return 'roster_names', []
    groups = defaultdict(list)
    for row in rows:
        group, position = str(row['line_group']), POSITIONS.get(_compact(row['line_role']))
        if not re.fullmatch('[1-9]', group) or position is None:
            return 'layout_missing', []
        groups[int(group)].append((position, row['bike_number'], row['line_role']))
    if sorted(groups) != list(range(1, len(groups) + 1)):
        return 'layout_missing', []
    if any(sorted(pos for pos, _, _ in group) != list(range(1, len(group) + 1)) for group in groups.values()):
        return 'ambiguous_order', []
    return 'matched', [dict(race_date=rid[:8], venue_code=rid[8:10], rno=int(rid[-2:]), line_no=line,
                            position_in_line=position, line_size=len(group), kumiban=car, role=role)
                       for line, group in sorted(groups.items()) for position, car, role in sorted(group)]
