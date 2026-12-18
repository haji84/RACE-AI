"""WINTICKET public Keirin provider (lines, comments, results/payouts, and full racecard fallback).

Complements K-dreams in `keirin_v36_daily_site_builder.py`:
1. Backfills missing line formations & rider comments (especially F2 Midnight Keirin where K-dreams omits them).
2. Settles race results & payouts when K-dreams is in maintenance (e.g. DERUCA emergency maintenance) or lagging.
3. Provides full racecard discovery & entry fallback when K-dreams `/racecard/` is unavailable.
"""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
import re
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))
USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
)

# Official 43 Keirin velodromes: venue_code -> (winticket_slug, short_ja_name)
VENUE_MAP: dict[str, tuple[str, str]] = {
    '11': ('hakodate', '函館'), '12': ('aomori', '青森'), '13': ('iwakitaira', 'いわき平'),
    '21': ('yahiko', '弥彦'), '22': ('maebashi', '前橋'), '23': ('toride', '取手'),
    '24': ('utsunomiya', '宇都宮'), '25': ('omiya', '大宮'), '26': ('seibuen', '西武園'),
    '27': ('keiokaku', '京王閣'), '28': ('tachikawa', '立川'),
    '31': ('matsudo', '松戸'), '32': ('chiba', '千葉'), '34': ('kawasaki', '川崎'),
    '35': ('hiratsuka', '平塚'), '36': ('odawara', '小田原'), '37': ('ito', '伊東'),
    '38': ('shizuoka', '静岡'),
    '42': ('nagoya', '名古屋'), '43': ('gifu', '岐阜'), '44': ('ogaki', '大垣'),
    '45': ('toyohashi', '豊橋'), '46': ('toyama', '富山'), '47': ('matsusaka', '松阪'),
    '48': ('yokkaichi', '四日市'),
    '51': ('fukui', '福井'), '53': ('nara', '奈良'), '54': ('mukomachi', '向日町'),
    '55': ('wakayama', '和歌山'), '56': ('kishiwada', '岸和田'),
    '61': ('tamano', '玉野'), '62': ('hiroshima', '広島'), '63': ('hofu', '防府'),
    '71': ('takamatsu', '高松'), '73': ('komatsushima', '小松島'), '74': ('kochi', '高知'),
    '75': ('matsuyama', '松山'),
    '81': ('kokura', '小倉'), '83': ('kurume', '久留米'), '84': ('takeo', '武雄'),
    '85': ('sasebo', '佐世保'), '86': ('beppu', '別府'), '87': ('kumamoto', '熊本'),
}
SLUG_TO_VCODE: dict[str, str] = {slug: vc for vc, (slug, _) in VENUE_MAP.items()}
JA_TO_VCODE: dict[str, str] = {ja: vc for vc, (_, ja) in VENUE_MAP.items()}


def fetch_bytes_via_jp_relay(
    url: str,
    *,
    accept: str = 'application/json, text/html;q=0.9,*/*;q=0.8',
    referer: str = 'https://www.winticket.jp/keirin/',
    timeout: float = 15.0,
) -> tuple[int, bytes, str]:
    """Fetch `url` through `JP_RELAY_URL` (Japan-region relay) when set, else directly."""
    relay_base = (os.environ.get('JP_RELAY_URL') or '').strip().rstrip('/')
    relay_secret = (os.environ.get('JP_RELAY_SECRET') or '').strip()
    if relay_base:
        target_url = f'{relay_base}/fetch?url={urllib.parse.quote(url, safe="")}'
        headers = {
            'User-Agent': USER_AGENT,
            'Accept': accept,
            'X-Target-Accept': accept,
            'X-Target-Referer': referer,
        }
        if relay_secret:
            headers['X-Relay-Secret'] = relay_secret
    else:
        target_url = url
        headers = {
            'User-Agent': USER_AGENT,
            'Accept': accept,
            'Accept-Language': 'ja,en-US;q=0.8,en;q=0.7',
            'Referer': referer,
        }
    req = urllib.request.Request(target_url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            ctype = str(resp.headers.get('Content-Type') or '')
            return int(resp.status), raw, ctype
    except urllib.error.HTTPError as exc:
        return int(exc.code), b'', ''
    except Exception as exc:
        print(f'WINTICKET_HTTP_ERR {url}: {exc!r}', flush=True)
        return 0, b'', ''


def _http_get(url: str, *, accept: str = 'application/json, text/html;q=0.9,*/*;q=0.8', timeout: float = 15.0) -> tuple[int, str]:
    status, raw, _ = fetch_bytes_via_jp_relay(url, accept=accept, timeout=timeout)
    return status, raw.decode('utf-8', 'ignore') if raw else ''


def _extract_embedded_json(html: str) -> list[dict[str, Any]]:
    """Extract JSON blobs from Next.js __NEXT_DATA__ or window.__INITIAL_STATE__ / ld+json."""
    out: list[dict[str, Any]] = []
    if not html:
        return out
    soup = BeautifulSoup(html, 'html.parser')
    for sc in soup.find_all('script'):
        sid = str(sc.get('id') or '')
        stype = str(sc.get('type') or '')
        txt = (sc.string or sc.get_text() or '').strip()
        if not txt:
            continue
        if sid == '__NEXT_DATA__' or 'application/json' in stype:
            try:
                obj = json.loads(txt)
                if isinstance(obj, dict):
                    out.append(obj)
            except Exception:
                pass
        elif '__INITIAL_STATE__' in txt or '__PRELOADED_STATE__' in txt:
            m = re.search(r'=\s*(\{.*\})\s*;?\s*$', txt, re.S)
            if m:
                try:
                    obj = json.loads(m.group(1))
                    if isinstance(obj, dict):
                        out.append(obj)
                except Exception:
                    pass
    return out


def _walk_dicts(obj: Any):
    """Yield every dict nested inside arbitrary JSON structures."""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk_dicts(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_dicts(item)


def _normalize_venue_code(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if s.isdigit():
        z = s.zfill(2)
        return z if z in VENUE_MAP else None
    low = s.lower()
    if low in SLUG_TO_VCODE:
        return SLUG_TO_VCODE[low]
    clean = s.replace('競輪場', '').replace('競輪', '').strip()
    return JA_TO_VCODE.get(clean)


def discover_winticket_day_races(ymd: str) -> dict[tuple[str, int], dict[str, Any]]:
    """Discover WINTICKET cup/day/race metadata for YYYYMMDD keyed by (vcode, rno).

    Returns { (vcode, rno): {'cup_id': str, 'index': int, 'rno': int, 'slug': str,
                             'racecard_url': str, 'result_url': str, 'api_race_url': str} }.
    """
    found: dict[tuple[str, int], dict[str, Any]] = {}

    # 1. Try public WINTICKET JSON API endpoints first
    api_candidates = [
        f'https://api.winticket.jp/v1/keirin/cups?date={ymd}',
        f'https://api.winticket.jp/v1/keirin/races?date={ymd}',
        f'https://api.winticket.jp/v1/keirin/schedules?date={ymd}',
    ]
    for api_url in api_candidates:
        status, body = _http_get(api_url, accept='application/json')
        print(f'WINTICKET_PROBE url={api_url} status={status} len={len(body)}', flush=True)
        if status == 200 and body.lstrip().startswith('{'):
            try:
                data = json.loads(body)
            except Exception:
                continue
            _collect_races_from_json(data, ymd, found)
            if found:
                return found

    # 2. Fallback: WINTICKET SSR racecard index page (e.g. /keirin/racecard/YYYYMMDD or /keirin/racecard)
    for page_url in (
        f'https://www.winticket.jp/keirin/racecard/{ymd}',
        'https://www.winticket.jp/keirin/racecard',
    ):
        status, html = _http_get(page_url, accept='text/html')
        print(f'WINTICKET_PROBE url={page_url} status={status} len={len(html)}', flush=True)
        if status != 200 or not html:
            continue
        for blob in _extract_embedded_json(html):
            _collect_races_from_json(blob, ymd, found)
        # Also parse direct anchor links like /keirin/kokura/racecard/2026121581/3/1
        for m in re.finditer(
            r'/keirin/([a-z]+)/(?:racecard|raceresult|predictions)/(\d{10})/(\d+)/(\d{1,2})',
            html,
        ):
            slug, cup_id, idx_s, rno_s = m.groups()
            vc = SLUG_TO_VCODE.get(slug) or cup_id[-2:]
            if vc not in VENUE_MAP:
                continue
            rno = int(rno_s)
            idx = int(idx_s)
            found.setdefault((vc, rno), _make_race_ref(vc, cup_id, idx, rno))
        if found:
            break
    return found


def _make_race_ref(vc: str, cup_id: str, idx: int, rno: int) -> dict[str, Any]:
    slug = VENUE_MAP[vc][0]
    return {
        'vcode': vc,
        'slug': slug,
        'cup_id': str(cup_id),
        'index': int(idx),
        'rno': int(rno),
        'racecard_url': f'https://www.winticket.jp/keirin/{slug}/racecard/{cup_id}/{idx}/{rno}',
        'result_url': f'https://www.winticket.jp/keirin/{slug}/raceresult/{cup_id}/{idx}/{rno}',
        'api_race_url': f'https://api.winticket.jp/v1/keirin/cups/{cup_id}/schedules/{idx}/races/{rno}',
    }


def _collect_races_from_json(data: Any, ymd: str, out: dict[tuple[str, int], dict[str, Any]]) -> None:
    """Populate `out[(vcode, rno)]` from WINTICKET API or SSR JSON payloads."""
    # Map cup_id -> (vcode, day_index_for_ymd)
    cup_meta: dict[str, tuple[str, int]] = {}
    for d in _walk_dicts(data):
        cid = str(d.get('id') or d.get('cupId') or '')
        if len(cid) == 10 and cid.isdigit():
            vc = _normalize_venue_code(d.get('venueId') or d.get('venueCode') or cid[-2:])
            if not vc:
                continue
            start_s = str(d.get('startDate') or cid[:8]).replace('-', '')[:8]
            day_idx = 1
            if len(start_s) == 8 and start_s.isdigit():
                try:
                    dt_s = datetime.strptime(start_s, '%Y%m%d')
                    dt_t = datetime.strptime(ymd, '%Y%m%d')
                    diff = (dt_t - dt_s).days + 1
                    if 1 <= diff <= 6:
                        day_idx = diff
                except Exception:
                    pass
            # Check explicit schedules array if present
            for sc in (d.get('schedules') or []):
                if isinstance(sc, dict):
                    sdate = str(sc.get('date') or '').replace('-', '')[:8]
                    if sdate == ymd and sc.get('index'):
                        day_idx = int(sc['index'])
            cup_meta[cid] = (vc, day_idx)

            # Expand races if present directly on the cup/schedule
            for sc in (d.get('schedules') or []):
                if isinstance(sc, dict) and int(sc.get('index') or 0) == day_idx:
                    for rc in (sc.get('races') or []):
                        if isinstance(rc, dict) and rc.get('number'):
                            rno = int(rc['number'])
                            out.setdefault((vc, rno), _make_race_ref(vc, cid, day_idx, rno))

        # Standalone race object with cupId + number
        if d.get('cupId') and d.get('number'):
            cid2 = str(d['cupId'])
            rdate = str(d.get('date') or '').replace('-', '')[:8]
            if rdate and rdate != ymd:
                continue
            vc2 = _normalize_venue_code(d.get('venueId') or d.get('venueCode') or (cid2[-2:] if len(cid2) == 10 else None))
            if vc2:
                idx2 = int(d.get('scheduleIndex') or d.get('index') or (cup_meta.get(cid2, (vc2, 1))[1]))
                rno2 = int(d['number'])
                out.setdefault((vc2, rno2), _make_race_ref(vc2, cid2, idx2, rno2))

    # If we found cups for today but no explicit races array, probe 1..12R lazily via cup_meta
    if not out and cup_meta:
        for cid, (vc, day_idx) in cup_meta.items():
            for rno in range(1, 13):
                out.setdefault((vc, rno), _make_race_ref(vc, cid, day_idx, rno))


def parse_winticket_lines_and_comments_from_json(
    data: Any,
    active_cars: list[int],
    *,
    is_girls: bool = False,
) -> dict[str, Any]:
    """Extract line_groups, contested flags, and rider comments from WINTICKET race JSON."""
    active_set = {int(c) for c in active_cars}
    comments: dict[int, str] = {}
    line_groups: list[list[int]] | None = None
    line_contested = False
    contested_groups: list[list[list[int]]] = []
    contested_cars: list[int] = []

    for d in _walk_dicts(data):
        # Rider comments (前検日コメント / レース後コメント / 選手コメント)
        car_v = d.get('number') or d.get('carNumber') or d.get('playerNumber')
        if car_v is not None and str(car_v).isdigit():
            cno = int(car_v)
            if cno in active_set:
                for key in ('comment', 'playerComment', 'preComment', 'raceComment', 'interview'):
                    val = d.get(key)
                    if isinstance(val, str):
                        clean = re.sub(r'\s+', ' ', val).strip()
                        if clean and not re.fullmatch(r'[-―－ー\s]+', clean) and len(clean) >= 2:
                            comments.setdefault(cno, clean)

        # Line formations (linePrediction / lines / formations)
        if not is_girls and line_groups is None:
            for lkey in ('lines', 'lineFormation', 'linePrediction', 'formations'):
                lval = d.get(lkey)
                if not isinstance(lval, list) or not lval:
                    continue
                groups: list[list[int]] = []
                c_groups: list[list[list[int]]] = []
                c_cars: set[int] = set()
                has_seri = False
                for grp in lval:
                    if isinstance(grp, list):
                        # Could be [1, 2, 3] or [[1], [2, 5], [3]] (contested/seri)
                        flat: list[int] = []
                        slots: list[list[int]] = []
                        for item in grp:
                            if isinstance(item, list):
                                nums = [int(x) for x in item if str(x).isdigit() and int(x) in active_set]
                                if len(nums) >= 2:
                                    has_seri = True
                                    c_cars.update(nums)
                                if nums:
                                    slots.append(nums)
                                    flat.extend(nums)
                            elif isinstance(item, dict):
                                cn = item.get('number') or item.get('carNumber')
                                if cn is not None and str(cn).isdigit() and int(cn) in active_set:
                                    slots.append([int(cn)])
                                    flat.append(int(cn))
                            elif str(item).isdigit() and int(item) in active_set:
                                slots.append([int(item)])
                                flat.append(int(item))
                        if flat:
                            groups.append(flat)
                            c_groups.append(slots)
                    elif isinstance(grp, dict):
                        members = grp.get('members') or grp.get('numbers') or grp.get('entries') or grp.get('cars') or []
                        if isinstance(members, list):
                            flat2: list[int] = []
                            slots2: list[list[int]] = []
                            for m in members:
                                if isinstance(m, list):
                                    nums = [int(x) for x in m if str(x).isdigit() and int(x) in active_set]
                                    if len(nums) >= 2:
                                        has_seri = True
                                        c_cars.update(nums)
                                    if nums:
                                        slots2.append(nums)
                                        flat2.extend(nums)
                                elif isinstance(m, dict):
                                    cn = m.get('number') or m.get('carNumber')
                                    if cn is not None and str(cn).isdigit() and int(cn) in active_set:
                                        slots2.append([int(cn)])
                                        flat2.append(int(cn))
                                elif str(m).isdigit() and int(m) in active_set:
                                    slots2.append([int(m)])
                                    flat2.append(int(m))
                            if flat2:
                                groups.append(flat2)
                                c_groups.append(slots2)
                flat_all = [c for g in groups for c in g]
                if len(flat_all) >= max(4, len(active_set) - 1) and len(flat_all) == len(set(flat_all)):
                    if has_seri:
                        line_contested = True
                        contested_groups = c_groups
                        contested_cars = sorted(c_cars)
                    else:
                        line_groups = groups
                    break

    return {
        'line_groups': line_groups,
        'line_contested': line_contested,
        'contested_groups': contested_groups,
        'contested_cars': contested_cars,
        'comments': comments,
    }


def parse_winticket_settlement_from_json(data: Any, now_jst: datetime) -> dict[str, Any] | None:
    """Extract official 3連単 / 2車単 / 3連複 / 2車複 results & payouts from WINTICKET race/result JSON."""
    tri_items: list[dict[str, Any]] = []
    exa_items: list[dict[str, Any]] = []
    trio_items: list[dict[str, Any]] = []
    qui_items: list[dict[str, Any]] = []

    # WINTICKET betType codes or names:
    # 1/2枠複, 2/2枠単, 3/2車複(quinella), 4/2車単(exacta), 5/ワイド, 6/3連複(trio), 7/3連単(trifecta)
    type_map = {
        'trifecta': '3連単', '3t': '3連単', '3連単': '3連単', 'sanrentan': '3連単', '7': '3連単',
        'exacta': '2車単', '2t': '2車単', '2車単': '2車単', 'nishatan': '2車単', '4': '2車単',
        'trio': '3連複', '3f': '3連複', '3連複': '3連複', 'sanrenpuku': '3連複', '6': '3連複',
        'quinella': '2車複', '2f': '2車複', '2車複': '2車複', 'nishafuku': '2車複', '3': '2車複',
    }

    for d in _walk_dicts(data):
        # Pattern A: dict with payouts list
        payouts = d.get('payouts') or d.get('payoffs') or d.get('dividends')
        if isinstance(payouts, list):
            for p in payouts:
                if not isinstance(p, dict):
                    continue
                bt_raw = str(p.get('betType') or p.get('type') or p.get('kind') or '').strip().lower()
                btype = type_map.get(bt_raw)
                if not btype:
                    continue
                pay = p.get('payout') or p.get('payoff') or p.get('amount') or p.get('dividend')
                pop = p.get('popularity') or p.get('order')
                raw_nums = p.get('numbers') or p.get('key') or p.get('combination') or p.get('cars')
                if isinstance(raw_nums, list):
                    digits = [str(int(x)) for x in raw_nums if str(x).isdigit()]
                elif isinstance(raw_nums, str):
                    digits = re.findall(r'[1-9]', raw_nums)
                else:
                    digits = []
                if not digits or pay is None:
                    continue
                if btype in ('3連複', '2車複'):
                    combo = '='.join(sorted(digits))
                else:
                    combo = '-'.join(digits)
                item = {
                    'combo': combo,
                    'payout': int(pay),
                    'popularity': int(pop) if pop is not None and str(pop).isdigit() else None,
                }
                if btype == '3連単':
                    tri_items.append(item)
                elif btype == '2車単':
                    exa_items.append(item)
                elif btype == '3連複':
                    trio_items.append(item)
                elif btype == '2車複':
                    qui_items.append(item)

        # Pattern B: keyed payout dict e.g. {'trifecta': [{'key': [1,2,3], 'payout': 1230, 'popularity': 4}]}
        for k_raw, v_list in d.items():
            btype = type_map.get(str(k_raw).strip().lower())
            if not btype or not isinstance(v_list, list):
                continue
            for p in v_list:
                if not isinstance(p, dict):
                    continue
                pay = p.get('payout') or p.get('payoff') or p.get('amount') or p.get('dividend')
                pop = p.get('popularity') or p.get('order')
                raw_nums = p.get('numbers') or p.get('key') or p.get('combination') or p.get('cars')
                if isinstance(raw_nums, list):
                    digits = [str(int(x)) for x in raw_nums if str(x).isdigit()]
                elif isinstance(raw_nums, str):
                    digits = re.findall(r'[1-9]', raw_nums)
                else:
                    digits = []
                if not digits or pay is None:
                    continue
                combo = '='.join(sorted(digits)) if btype in ('3連複', '2車複') else '-'.join(digits)
                item = {
                    'combo': combo,
                    'payout': int(pay),
                    'popularity': int(pop) if pop is not None and str(pop).isdigit() else None,
                }
                if btype == '3連単' and item not in tri_items:
                    tri_items.append(item)
                elif btype == '2車単' and item not in exa_items:
                    exa_items.append(item)
                elif btype == '3連複' and item not in trio_items:
                    trio_items.append(item)
                elif btype == '2車複' and item not in qui_items:
                    qui_items.append(item)

    if not tri_items and not exa_items:
        return None

    primary_tri = tri_items[0] if tri_items else {'combo': '', 'payout': None, 'popularity': None}
    primary_exa = exa_items[0] if exa_items else {'combo': '', 'payout': None, 'popularity': None}
    primary_trio = trio_items[0] if trio_items else {'combo': '', 'payout': None, 'popularity': None}
    primary_qui = qui_items[0] if qui_items else {'combo': '', 'payout': None, 'popularity': None}
    return {
        'settled_at_jst': now_jst.strftime('%Y-%m-%d %H:%M JST'),
        'settled_hm': now_jst.strftime('%H:%M'),
        'tri_combo': primary_tri['combo'],
        'tri_payout': primary_tri['payout'],
        'tri_popularity': primary_tri['popularity'],
        'tri_all': tri_items,
        'exa_combo': primary_exa['combo'],
        'exa_payout': primary_exa['payout'],
        'exa_popularity': primary_exa['popularity'],
        'exa_all': exa_items,
        'trio_combo': primary_trio['combo'],
        'trio_payout': primary_trio['payout'],
        'trio_all': trio_items,
        'qui_combo': primary_qui['combo'],
        'qui_payout': primary_qui['payout'],
        'qui_all': qui_items,
    }


def parse_winticket_settlement_from_html(html: str, now_jst: datetime) -> dict[str, Any] | None:
    """Fallback HTML parser for WINTICKET raceresult pages if JSON blobs lack payout arrays."""
    for blob in _extract_embedded_json(html):
        s = parse_winticket_settlement_from_json(blob, now_jst)
        if s is not None:
            return s

    soup = BeautifulSoup(html, 'html.parser')
    tri_items: list[dict[str, Any]] = []
    exa_items: list[dict[str, Any]] = []
    trio_items: list[dict[str, Any]] = []
    qui_items: list[dict[str, Any]] = []

    for tr in soup.find_all('tr'):
        txt = tr.get_text(' ', strip=True)
        for label, target, unordered in (
            ('3連単', tri_items, False),
            ('2車単', exa_items, False),
            ('3連複', trio_items, True),
            ('2車複', qui_items, True),
        ):
            if label not in txt:
                continue
            m_c = re.search(r'(\d(?:[-=→]\d){1,2})', txt)
            m_p = re.search(r'([\d,]+)\s*円', txt)
            m_pop = re.search(r'(\d+)\s*番人気', txt)
            if m_c and m_p:
                digits = re.findall(r'[1-9]', m_c.group(1))
                combo = '='.join(sorted(digits)) if unordered else '-'.join(digits)
                target.append({
                    'combo': combo,
                    'payout': int(m_p.group(1).replace(',', '')),
                    'popularity': int(m_pop.group(1)) if m_pop else None,
                })

    if not tri_items and not exa_items:
        return None
    primary_tri = tri_items[0] if tri_items else {'combo': '', 'payout': None, 'popularity': None}
    primary_exa = exa_items[0] if exa_items else {'combo': '', 'payout': None, 'popularity': None}
    primary_trio = trio_items[0] if trio_items else {'combo': '', 'payout': None, 'popularity': None}
    primary_qui = qui_items[0] if qui_items else {'combo': '', 'payout': None, 'popularity': None}
    return {
        'settled_at_jst': now_jst.strftime('%Y-%m-%d %H:%M JST'),
        'settled_hm': now_jst.strftime('%H:%M'),
        'tri_combo': primary_tri['combo'],
        'tri_payout': primary_tri['payout'],
        'tri_popularity': primary_tri['popularity'],
        'tri_all': tri_items,
        'exa_combo': primary_exa['combo'],
        'exa_payout': primary_exa['payout'],
        'exa_popularity': primary_exa['popularity'],
        'exa_all': exa_items,
        'trio_combo': primary_trio['combo'],
        'trio_payout': primary_trio['payout'],
        'trio_all': trio_items,
        'qui_combo': primary_qui['combo'],
        'qui_payout': primary_qui['payout'],
        'qui_all': qui_items,
    }


def _fetch_winticket_race_payload(ref: dict[str, Any], *, want_result: bool = False) -> tuple[dict[str, Any] | None, str]:
    """Fetch one WINTICKET race via JSON API first, falling back to SSR HTML."""
    api_url = ref['api_race_url'] + ('/result' if want_result else '')
    status, body = _http_get(api_url, accept='application/json')
    if status == 200 and body.lstrip().startswith('{'):
        try:
            return json.loads(body), ''
        except Exception:
            pass
    page_url = ref['result_url'] if want_result else ref['racecard_url']
    status2, html = _http_get(page_url, accept='text/html')
    if status2 == 200 and html:
        blobs = _extract_embedded_json(html)
        return (blobs[0] if blobs else None), html
    return None, ''


def backfill_lines_and_comments_from_winticket(ymd: str, all_races: list[dict[str, Any]]) -> int:
    """Fill missing line_groups and rider comments from WINTICKET for races K-dreams left blank."""
    targets: list[tuple[dict[str, Any], str, int, list[int], bool]] = []
    for r in all_races:
        if r.get('is_girls'):
            continue
        missing_lines = (not r.get('line_groups')) and (not r.get('line_contested'))
        charts = r.get('rider_charts') or []
        missing_comments = bool(charts) and all(
            (not c.get('comment')) or re.fullmatch(r'[-―－ー\s]+', str(c.get('comment')))
            for c in charts
        )
        if not (missing_lines or missing_comments):
            continue
        rid = str(r.get('race_id') or '')
        vc = rid[8:10] if len(rid) >= 12 else ''
        rno = int(r.get('rno') or 0)
        cars = sorted(int(w['car']) for w in (r.get('win_probs') or []) if w.get('car'))
        if not cars:
            cars = sorted(int(c['car']) for c in charts if c.get('car'))
        if vc in VENUE_MAP and rno > 0 and len(cars) >= 4:
            targets.append((r, vc, rno, cars, missing_lines))
    if not targets:
        return 0

    day_refs = discover_winticket_day_races(ymd)
    if not day_refs:
        print(f'WINTICKET_LINES_BACKFILL ymd={ymd} targets={len(targets)} discovered=0', flush=True)
        return 0

    def _one(item):
        r_obj, vc, rno, cars, miss_l = item
        ref = day_refs.get((vc, rno))
        if not ref:
            return r_obj, miss_l, None
        jdata, html = _fetch_winticket_race_payload(ref, want_result=False)
        if jdata is not None:
            return r_obj, miss_l, parse_winticket_lines_and_comments_from_json(jdata, cars, is_girls=False)
        if html:
            for blob in _extract_embedded_json(html):
                parsed = parse_winticket_lines_and_comments_from_json(blob, cars, is_girls=False)
                if parsed.get('line_groups') or parsed.get('line_contested') or parsed.get('comments'):
                    return r_obj, miss_l, parsed
        return r_obj, miss_l, None

    updated = 0
    with ThreadPoolExecutor(max_workers=3) as pool:
        for r_obj, miss_l, wt in pool.map(_one, targets):
            if not wt:
                continue
            changed = False
            if miss_l:
                if wt.get('line_contested'):
                    r_obj['line_contested'] = True
                    r_obj['contested_groups'] = wt.get('contested_groups') or []
                    r_obj['contested_cars'] = wt.get('contested_cars') or []
                    changed = True
                elif wt.get('line_groups'):
                    r_obj['line_groups'] = wt['line_groups']
                    changed = True
            wt_c = wt.get('comments') or {}
            if wt_c and r_obj.get('rider_charts'):
                for ch in r_obj['rider_charts']:
                    c_no = int(ch.get('car') or 0)
                    cur_c = str(ch.get('comment') or '').strip()
                    if c_no in wt_c and (not cur_c or re.fullmatch(r'[-―－ー\s]+', cur_c)):
                        ch['comment'] = wt_c[c_no]
                        changed = True
            if changed:
                updated += 1
    print(f'WINTICKET_LINES_BACKFILL ymd={ymd} targets={len(targets)} discovered={len(day_refs)} updated={updated}', flush=True)
    return updated


def fetch_winticket_settlements(
    ymd: str,
    unsettled_races: list[dict[str, Any]],
    now_jst: datetime,
) -> dict[str, dict[str, Any]]:
    """Fetch official settlements from WINTICKET for unsettled past-cutoff races. Returns {race_id: raw_settlement}."""
    if not unsettled_races:
        return {}
    day_refs = discover_winticket_day_races(ymd)
    if not day_refs:
        print(f'WINTICKET_SETTLE ymd={ymd} targets={len(unsettled_races)} discovered=0', flush=True)
        return {}

    def _one(r_obj: dict[str, Any]):
        rid = str(r_obj.get('race_id') or '')
        vc = rid[8:10] if len(rid) >= 12 else ''
        rno = int(r_obj.get('rno') or 0)
        ref = day_refs.get((vc, rno))
        if not ref:
            return rid, None
        jdata, html = _fetch_winticket_race_payload(ref, want_result=True)
        if jdata is not None:
            raw_s = parse_winticket_settlement_from_json(jdata, now_jst)
            if raw_s is not None:
                return rid, raw_s
        if html:
            raw_s = parse_winticket_settlement_from_html(html, now_jst)
            if raw_s is not None:
                return rid, raw_s
        return rid, None

    out: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for rid, raw_s in pool.map(_one, unsettled_races):
            if rid and raw_s is not None:
                out[rid] = raw_s
    print(f'WINTICKET_SETTLE ymd={ymd} targets={len(unsettled_races)} discovered={len(day_refs)} settled={len(out)}', flush=True)
    return out


def parse_winticket_racecard_to_parsed(
    jdata: dict[str, Any],
    ref: dict[str, Any],
    ymd: str,
) -> tuple[dict[str, Any], str] | None:
    """Convert a WINTICKET race JSON payload into the `parsed` dict schema expected by `build_live_payload`."""
    vc = str(ref['vcode']).zfill(2)
    vname = VENUE_MAP.get(vc, ('', ''))[1]
    rno = int(ref['rno'])
    entries_raw: list[dict[str, Any]] = []
    race_name = ''
    grade = ''
    cutoff_str = ''

    for d in _walk_dicts(jdata):
        if not race_name and isinstance(d.get('name'), str) and ('級' in d['name'] or 'ガールズ' in d['name'] or '決勝' in d['name'] or '予選' in d['name']):
            race_name = d['name'].strip()
        if not grade and isinstance(d.get('grade'), str) and d['grade'].strip():
            grade = d['grade'].strip()
        if not cutoff_str:
            for tk in ('closeAt', 'startAt', 'deadline', 'startTime'):
                tv = d.get(tk)
                if isinstance(tv, (int, float)) and tv > 1_000_000_000:
                    cutoff_str = datetime.fromtimestamp(float(tv), JST).strftime('%H:%M')
                    break
                if isinstance(tv, str):
                    m = re.search(r'(\d{1,2}:\d{2})', tv)
                    if m:
                        cutoff_str = m.group(1)
                        break
        for ek in ('entries', 'players', 'lineups'):
            ev = d.get(ek)
            if isinstance(ev, list) and len(ev) >= 4 and isinstance(ev[0], dict) and not entries_raw:
                entries_raw = ev

    if len(entries_raw) < 4:
        return None

    is_girls = ('ガールズ' in race_name) or ('L級' in race_name)
    entries: list[tuple[Any, ...]] = []
    rider_sb: dict[int, dict[str, Any]] = {}
    active_cars: list[int] = []
    for e in entries_raw:
        car_v = e.get('number') or e.get('carNumber') or e.get('frameNumber')
        if car_v is None or not str(car_v).isdigit():
            continue
        car = int(car_v)
        active_cars.append(car)
        player = e.get('player') if isinstance(e.get('player'), dict) else e
        name = str(player.get('name') or e.get('playerName') or f'{car}番').strip()
        rcls = str(player.get('class') or e.get('class') or '').strip()
        style = str(player.get('style') or e.get('style') or '').strip()
        gear = e.get('gear') or player.get('gear')
        pts = e.get('racePoint') or e.get('points') or player.get('racePoint') or player.get('points')
        age = player.get('age') or e.get('age')
        win_r = e.get('winRate') or player.get('winRate')
        top2_r = e.get('quinellaRate') or e.get('top2Rate') or player.get('top2Rate')
        top3_r = e.get('trioRate') or e.get('top3Rate') or player.get('top3Rate')
        b_cnt = e.get('backCount') or e.get('bCount') or player.get('backCount')
        rider_sb[car] = {'b_count': int(b_cnt) if b_cnt is not None and str(b_cnt).isdigit() else None}
        # Match 19-element entry tuple expected by build_live_payload
        entries.append((
            ymd, vc, rno, car, car, '', name, '', '',
            int(age) if age is not None and str(age).isdigit() else None,
            '', rcls, style,
            float(gear) if gear is not None else None,
            float(pts) if pts is not None else None,
            float(win_r) if win_r is not None else None,
            float(top2_r) if top2_r is not None else None,
            float(top3_r) if top3_r is not None else None,
            '',
        ))

    if len(entries) < 4:
        return None

    lc = parse_winticket_lines_and_comments_from_json(jdata, active_cars, is_girls=is_girls)
    line_predictions: list[dict[str, Any]] = []
    if lc.get('line_groups'):
        for g_idx, grp in enumerate(lc['line_groups'], 1):
            for pos, c in enumerate(grp, 1):
                line_predictions.append({'line_no': g_idx, 'pos': pos, 'kumiban': c, 'car': c})

    parsed = {
        'race': (ymd, vc, ref['slug'], vname, rno, '', race_name, grade, is_girls, '', None, ''),
        'entries': entries,
        'results': [],
        'payouts': [],
        'rider_sb': rider_sb,
        'line_predictions': line_predictions,
        'line_contested': bool(lc.get('line_contested')),
        'contested_groups': lc.get('contested_groups') or [],
        'contested_cars': lc.get('contested_cars') or [],
        'rider_comments': lc.get('comments') or {},
        'source_provider': 'winticket',
    }
    return parsed, cutoff_str


def fetch_winticket_full_cards(ymd: str) -> list[tuple[str, str, dict[str, Any], str]]:
    """Fetch full day's racecards from WINTICKET when K-dreams `/racecard/` is unavailable."""
    day_refs = discover_winticket_day_races(ymd)
    if not day_refs:
        print(f'WINTICKET_FULL_CARDS ymd={ymd} discovered=0', flush=True)
        return []

    def _one(ref: dict[str, Any]):
        jdata, html = _fetch_winticket_race_payload(ref, want_result=False)
        if jdata is None:
            return None
        conv = parse_winticket_racecard_to_parsed(jdata, ref, ymd)
        if conv is None:
            return None
        parsed, cutoff_str = conv
        return (ref['racecard_url'], html, parsed, cutoff_str)

    out: list[tuple[str, str, dict[str, Any], str]] = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for res in pool.map(_one, day_refs.values()):
            if res is not None:
                out.append(res)
    print(f'WINTICKET_FULL_CARDS ymd={ymd} discovered={len(day_refs)} parsed={len(out)}', flush=True)
    return out


if __name__ == '__main__':
    import sys
    ymd_arg = sys.argv[1] if len(sys.argv) > 1 else datetime.now(JST).strftime('%Y%m%d')
    refs = discover_winticket_day_races(ymd_arg)
    print(f'WINTICKET_CLI_PROBE ymd={ymd_arg} discovered={len(refs)} sample={list(refs.keys())[:6]}', flush=True)
    if refs:
        first_ref = next(iter(refs.values()))
        jd, ht = _fetch_winticket_race_payload(first_ref, want_result=False)
        print(
            f'WINTICKET_CLI_RACE url={first_ref["racecard_url"]} json_keys={list(jd.keys())[:10] if isinstance(jd, dict) else None} html_len={len(ht)}',
            flush=True,
        )

