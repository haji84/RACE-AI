"""Resumable, rate-limited historical Keirin archive backfill (2023-2025) from keirin.kdreams.jp.

Writes into the exact SQLite schema used by ``keirin.db`` / ``keirin_2026q4.db``
(``races``, ``entries``, ``results``, ``payouts``, ``line_predictions``, ``scrape_log``)
so backfilled databases plug directly into ``scripts/keirin_learned_order_v3_study.py``
with zero schema translation.

Features:
- Strictly resumable by calendar day via ``scrape_log`` (re-running skips completed days).
- 1 HTTP request per race (each ``?pageType=showResult`` page contains racecard, line
  prediction, results/agari/SB, and trifecta/exacta payouts).
- Configurable polite delay (default ``--delay 0.5`` seconds) and exponential retry.

Usage:
  # Smoke test 3 races on 2023-01-01
  python -m scripts.keirin_historical_backfill \
    --start-date 2023-01-01 --end-date 2023-01-01 \
    --db /tmp/keirin_2023_smoke.db --max-races-per-day 3

  # Full resumable monthly / multi-year backfill
  python -m scripts.keirin_historical_backfill \
    --start-date 2023-01-01 --end-date 2025-09-30 \
    --db data_local/keirin_2023_2025.db --delay 0.5
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
import time
import unicodedata
import urllib.error
import urllib.request

from bs4 import BeautifulSoup

BASE_URL = 'https://keirin.kdreams.jp'
USER_AGENT = (
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/120.0 Safari/537.36'
)
JST = timezone(timedelta(hours=9))

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS races (
    race_date TEXT, venue_code TEXT, venue_slug TEXT, venue_name TEXT,
    rno INTEGER, title TEXT, race_type TEXT, grade TEXT, is_girls INTEGER,
    weather TEXT, wind_speed REAL, kimarite TEXT, fetched_at TEXT,
    PRIMARY KEY (race_date, venue_code, rno)
);
CREATE TABLE IF NOT EXISTS entries (
    race_date TEXT, venue_code TEXT, venue_name TEXT, rno INTEGER,
    kumiban INTEGER, waku INTEGER, racer_name TEXT, gender TEXT,
    prefecture TEXT, age INTEGER, kyu TEXT, racer_class TEXT,
    kyaku_shitsu TEXT, gear_ratio REAL, keisoku_tokuten REAL,
    recent_win_rate REAL, recent_2rentai_rate REAL, recent_3rentai_rate REAL,
    forecast_mark TEXT, fetched_at TEXT,
    PRIMARY KEY (race_date, venue_code, rno, kumiban)
);
CREATE TABLE IF NOT EXISTS results (
    race_date TEXT, venue_code TEXT, venue_name TEXT, rno INTEGER,
    kumiban INTEGER, rank INTEGER, is_incident INTEGER, racer_name TEXT,
    margin TEXT, agari REAL, sb_mark TEXT, fetched_at TEXT,
    PRIMARY KEY (race_date, venue_code, rno, kumiban)
);
CREATE TABLE IF NOT EXISTS payouts (
    race_date TEXT, venue_code TEXT, venue_name TEXT, rno INTEGER,
    bet_type TEXT, combination TEXT, payout INTEGER, popularity INTEGER,
    fetched_at TEXT,
    PRIMARY KEY (race_date, venue_code, rno, bet_type, combination)
);
CREATE TABLE IF NOT EXISTS line_predictions (
    race_date TEXT, venue_code TEXT, venue_name TEXT, rno INTEGER,
    line_no INTEGER, position_in_line INTEGER, line_size INTEGER,
    kumiban INTEGER, role TEXT, fetched_at TEXT,
    PRIMARY KEY (race_date, venue_code, rno, kumiban)
);
CREATE TABLE IF NOT EXISTS scrape_log (
    race_date TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT,
    venues_count INTEGER, races_count INTEGER, status TEXT
);
"""

_RACE_URL_RE = re.compile(r'/([a-z0-9_-]+)/racedetail/(\d{2})(\d{8})(\d{2})(\d{4})/')
_PAYOUT_ITEM_RE = re.compile(r'([1-9][-=][1-9](?:[-=][1-9])?)\s+([\d,]+)円\s*(?:\((\d+)\))?')
_AGE_RE = re.compile(r'/(\d{2})/')


def _nfkc(text: str | None) -> str:
    return unicodedata.normalize('NFKC', text or '').strip()


def _to_float(val: str | None) -> float | None:
    s = _nfkc(val)
    m = re.search(r'-?\d+(?:\.\d+)?', s)
    return float(m.group()) if m else None


def _to_int(val: str | None) -> int | None:
    s = _nfkc(val)
    m = re.search(r'-?\d+', s)
    return int(m.group()) if m else None


def _fetch_html(url: str, *, retries: int = 3, timeout: float = 20.0) -> str:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode('utf-8', 'ignore')
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
            time.sleep(1.0 * (2 ** attempt))
    raise RuntimeError(f'FETCH_FAILED:{url}:{last_err}')


def fetch_day_race_urls(day_ymd: str) -> list[str]:
    """Fetch all racedetail URLs listed on kdreams.jp for ``YYYYMMDD``."""
    yyyy, mm, dd = day_ymd[:4], day_ymd[4:6], day_ymd[6:8]
    url = f'{BASE_URL}/raceresult/{yyyy}/{mm}/{dd}/'
    html = _fetch_html(url)
    soup = BeautifulSoup(html, 'html.parser')
    urls = set()
    for a in soup.find_all('a', href=True):
        href = a['href']
        if '/racedetail/' in href:
            full = href if href.startswith('http') else f'{BASE_URL}{href}'
            base = full.split('?')[0]
            urls.add(f'{base}?pageType=showResult')
    return sorted(urls)


def parse_racedetail_html(html: str, url: str, race_date: str) -> dict | None:
    """Parse one kdreams.jp racedetail HTML page into the 5 SQLite table payloads."""
    m = _RACE_URL_RE.search(url)
    if not m:
        return None
    venue_slug, venue_code, _, _, rno_str = m.groups()
    # kdreams 4-digit suffix is PP+RR where PP=postponement days (00/01/02...) and RR=race number (01..12)
    rno = int(rno_str[-2:])
    soup = BeautifulSoup(html, 'html.parser')
    now_iso = datetime.now(JST).isoformat(timespec='seconds')

    title_text = _nfkc(soup.title.text if soup.title else '')
    venue_name = title_text.split('競輪')[0].strip() if '競輪' in title_text else venue_slug
    h1 = soup.select_one('h1.raceinfo_headline')
    if h1:
        vn = _nfkc(h1.get_text(' ', strip=True)).replace('競輪', '').strip()
        if vn:
            venue_name = vn

    grade = ''
    grade_el = soup.select_one('.raceinfo_contents-title .icon_grade')
    if grade_el:
        grade = _nfkc(grade_el.get_text(strip=True))
    meet_title = ''
    mt_el = soup.select_one('.raceinfo_contents-title .text')
    if mt_el:
        meet_title = _nfkc(mt_el.get_text(strip=True))
    race_type = ''
    st_el = soup.select_one('h2.title .status') or soup.select_one('h2.title')
    if st_el:
        race_type = _nfkc(st_el.get_text(' ', strip=True))
    is_girls = 1 if ('ガールズ' in race_type or 'ガールズ' in title_text or 'L級' in race_type) else 0

    weather = ''
    wind_speed = None
    w_el = soup.select_one('p.weather')
    if w_el:
        wtxt = _nfkc(w_el.get_text(' ', strip=True))
        weather = wtxt
        wm = re.search(r'風速\s*(\d+(?:\.\d+)?)', wtxt)
        if wm:
            wind_speed = float(wm.group(1))

    # 1. Entries from default racecard_table
    entries = []
    rider_sb: dict[int, dict[str, int | None]] = {}
    rc_tables = [
        t for t in soup.find_all('table', class_='racecard_table')
        if 'none' not in (t.get('class') or [])
    ]
    if rc_tables:
        rc = rc_tables[0]
        for car_i in range(1, 10):
            tr = rc.find('tr', class_=f'n{car_i}')
            if tr is None:
                continue
            cells = [_nfkc(td.get_text(' ', strip=True)) for td in tr.find_all(['th', 'td'])]
            if len(cells) < 10:
                continue
            mark = cells[0] if cells[0] in ('◎', '○', '▲', '△', '×', '注') else ''
            # Find rider info cell containing prefecture/age/period pattern "/NN/"
            rider_idx = next((i for i, c in enumerate(cells) if _AGE_RE.search(c)), None)
            if rider_idx is None:
                continue
            rider_raw = cells[rider_idx]
            age_m = _AGE_RE.search(rider_raw)
            age = int(age_m.group(1)) if age_m else None
            # Name precedes prefecture token
            parts = rider_raw.split()
            racer_name = ' '.join(parts[:2]) if len(parts) >= 2 else (parts[0] if parts else '')
            prefecture = ''
            if age_m:
                before_age = rider_raw[:age_m.start()].strip()
                bparts = before_age.split()
                if len(bparts) >= 3:
                    racer_name = ' '.join(bparts[:2])
                    prefecture = ''.join(bparts[2:])
            waku = _to_int(cells[rider_idx - 2]) if rider_idx >= 2 else car_i
            racer_class = cells[rider_idx + 1] if rider_idx + 1 < len(cells) else ''
            kyu = racer_class[:1] if racer_class else ''
            kyaku = cells[rider_idx + 2] if rider_idx + 2 < len(cells) else ''
            gear = _to_float(cells[rider_idx + 3]) if rider_idx + 3 < len(cells) else None
            tokuten = _to_float(cells[rider_idx + 4]) if rider_idx + 4 < len(cells) else None
            s_cnt = _to_int(cells[rider_idx + 5]) if rider_idx + 5 < len(cells) else None
            b_cnt = _to_int(cells[rider_idx + 6]) if rider_idx + 6 < len(cells) else None
            rider_sb[car_i] = {'s_count': s_cnt, 'b_count': b_cnt}
            win_r = _to_float(cells[-3]) if len(cells) >= 3 else None
            r2_r = _to_float(cells[-2]) if len(cells) >= 2 else None
            r3_r = _to_float(cells[-1]) if len(cells) >= 1 else None
            entries.append((
                race_date, venue_code, venue_name, rno, car_i, waku, racer_name,
                'F' if is_girls else 'M', prefecture, age, kyu, racer_class,
                kyaku, gear, tokuten, win_r, r2_r, r3_r, mark, now_iso,
            ))

    # 2. Line predictions from first .line_position box
    line_preds = []
    lp_box = soup.select_one('.line_position_inner') or soup.select_one('.line_position')
    if lp_box:
        groups: list[list[tuple[int, str]]] = []
        current: list[tuple[int, str]] = []
        in_bracket = False
        nodes = [
            sp for sp in lp_box.find_all('span')
            if any(k in ' '.join(sp.get('class') or []).lower() for k in ('icon_p', 'bracket_open', 'bracket_close', 'seri'))
        ]
        for sp in nodes:
            cls_list = sp.get('class') or []
            cls_joined = ' '.join(cls_list).lower()
            txt = _nfkc(sp.get_text(' ', strip=True))
            if 'bracket_open' in cls_joined or txt in ('(', '[', '（', '［'):
                in_bracket = True
                continue
            if 'bracket_close' in cls_joined or txt in (')', ']', '）', '］'):
                in_bracket = False
                continue
            if 'space' in cls_list:
                if current:
                    groups.append(current)
                    current = []
                in_bracket = False
                continue
            if not txt or txt.startswith('←'):
                continue
            is_seri_node = in_bracket or ('seri' in cls_joined) or ('競' in txt)
            # Check for stacked multi-car seri cell (e.g. "2 5" or "2/5")
            multi = re.findall(r'[1-9]', txt)
            if len(multi) >= 2 and re.fullmatch(r'[1-9](?:[\s/・]+[1-9])+(?:\s*競り?)?', txt):
                for mc in multi:
                    current.append((int(mc), '競り'))
                continue
            cm = re.match(r'^([1-9])\s*(.*)$', txt)
            if cm:
                role = cm.group(2).strip()
                if is_seri_node and '競' not in role:
                    role = '競り' if not role else f'{role}・競り'
                current.append((int(cm.group(1)), role))
        if current:
            groups.append(current)
        for lno, grp in enumerate(groups, start=1):
            lsize = len(grp)
            for pos, (car_num, role) in enumerate(grp, start=1):
                line_preds.append((
                    race_date, venue_code, venue_name, rno, lno, pos, lsize, car_num, role, now_iso,
                ))

    # 3. Results from result_table
    results = []
    kimarite_winner = ''
    rt = soup.find('table', class_='result_table')
    if rt:
        for tr in rt.find_all('tr')[1:]:
            cells = [_nfkc(td.get_text(' ', strip=True)) for td in tr.find_all(['th', 'td'])]
            if len(cells) < 7:
                continue
            rk_str, car_str, rname = cells[1], cells[2], cells[3]
            car_num = _to_int(car_str)
            if car_num is None or not (1 <= car_num <= 9):
                continue
            rk = _to_int(rk_str)
            is_inc = 1 if (rk is None or any(k in rk_str for k in ('落', '棄', '失', '欠'))) else 0
            margin = cells[4] if len(cells) > 4 else ''
            agari = _to_float(cells[5]) if len(cells) > 5 else None
            kim = cells[6] if len(cells) > 6 else ''
            sb = cells[7] if len(cells) > 7 else ''
            if rk == 1 and kim:
                kimarite_winner = kim
            results.append((
                race_date, venue_code, venue_name, rno, car_num, rk, is_inc, rname,
                margin, agari, sb, now_iso,
            ))

    # 4. Payouts from refund_table
    payouts = []
    rf = soup.find('table', class_='refund_table')
    if rf:
        rf_rows = rf.find_all('tr')
        if len(rf_rows) >= 2:
            # Row 0 has 複 (2枠複, 2車複, 3連複, ワイド); Row 1 has 単 (2枠単, 2車単, 3連単)
            r0 = [_nfkc(td.get_text(' ', strip=True)) for td in rf_rows[0].find_all(['th', 'td'])]
            r1 = [_nfkc(td.get_text(' ', strip=True)) for td in rf_rows[1].find_all(['th', 'td'])]
            # Extract 2車単 (after 2nd '単') and 3連単 (after 3rd '単') from row 1
            tan_cells = [r1[i + 1] for i, c in enumerate(r1) if c == '単' and i + 1 < len(r1)]
            for idx, btype in ((1, '2車単'), (2, '3連単')):
                if idx < len(tan_cells):
                    for combo, pay_s, pop_s in _PAYOUT_ITEM_RE.findall(tan_cells[idx]):
                        payouts.append((
                            race_date, venue_code, venue_name, rno, btype,
                            combo, int(pay_s.replace(',', '')), int(pop_s) if pop_s else None, now_iso,
                        ))
            # Extract 2車複 and 3連複 from row 0
            fuku_cells = [r0[i + 1] for i, c in enumerate(r0) if c == '複' and i + 1 < len(r0)]
            for idx, btype in ((1, '2車複'), (2, '3連複')):
                if idx < len(fuku_cells):
                    for combo, pay_s, pop_s in _PAYOUT_ITEM_RE.findall(fuku_cells[idx]):
                        payouts.append((
                            race_date, venue_code, venue_name, rno, btype,
                            combo, int(pay_s.replace(',', '')), int(pop_s) if pop_s else None, now_iso,
                        ))

    race_row = (
        race_date, venue_code, venue_slug, venue_name, rno, meet_title, race_type,
        grade, is_girls, weather, wind_speed, kimarite_winner, now_iso,
    )
    return {
        'race': race_row,
        'entries': entries,
        'rider_sb': rider_sb,
        'line_predictions': line_preds,
        'results': results,
        'payouts': payouts,
    }


def backfill_range(
    *,
    db_path: Path,
    start_date: str,
    end_date: str,
    delay_sec: float = 0.5,
    max_races_per_day: int | None = None,
    force: bool = False,
) -> dict:
    """Backfill [start_date, end_date] (YYYY-MM-DD) resumable into ``db_path``."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.executescript(SCHEMA_SQL)
    con.commit()

    d_cur = datetime.strptime(start_date, '%Y-%m-%d')
    d_end = datetime.strptime(end_date, '%Y-%m-%d')
    stats = {'days_processed': 0, 'days_skipped': 0, 'races_saved': 0, 'errors': 0}

    try:
        while d_cur <= d_end:
            ymd = d_cur.strftime('%Y%m%d')
            if not force:
                existing = con.execute(
                    "SELECT status FROM scrape_log WHERE race_date = ?", (ymd,)
                ).fetchone()
                if existing and existing[0] == 'ok':
                    stats['days_skipped'] += 1
                    d_cur += timedelta(days=1)
                    continue

            started = datetime.now(JST).isoformat(timespec='seconds')
            urls = fetch_day_race_urls(ymd)
            if max_races_per_day is not None:
                urls = urls[:max_races_per_day]

            saved_today = 0
            venues_today = set()
            for url in urls:
                if delay_sec > 0:
                    time.sleep(delay_sec)
                try:
                    html = _fetch_html(url)
                    parsed = parse_racedetail_html(html, url, ymd)
                    if not parsed:
                        continue
                    con.execute('INSERT OR REPLACE INTO races VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', parsed['race'])
                    con.executemany('INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', parsed['entries'])
                    con.executemany('INSERT OR REPLACE INTO line_predictions VALUES (?,?,?,?,?,?,?,?,?,?)', parsed['line_predictions'])
                    con.executemany('INSERT OR REPLACE INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', parsed['results'])
                    con.executemany('INSERT OR REPLACE INTO payouts VALUES (?,?,?,?,?,?,?,?,?)', parsed['payouts'])
                    venues_today.add(parsed['race'][1])
                    saved_today += 1
                except Exception:
                    stats['errors'] += 1

            finished = datetime.now(JST).isoformat(timespec='seconds')
            status = 'ok' if (not max_races_per_day and (not urls or saved_today >= len(urls) * 0.9)) else 'partial'
            con.execute(
                'INSERT OR REPLACE INTO scrape_log VALUES (?,?,?,?,?,?)',
                (ymd, started, finished, len(venues_today), saved_today, status),
            )
            con.commit()
            stats['days_processed'] += 1
            stats['races_saved'] += saved_today
            d_cur += timedelta(days=1)
    finally:
        con.close()
    return stats


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start-date', required=True, help='YYYY-MM-DD (e.g. 2023-01-01)')
    parser.add_argument('--end-date', required=True, help='YYYY-MM-DD (e.g. 2025-09-30)')
    parser.add_argument('--db', type=Path, required=True, help='Output SQLite database path')
    parser.add_argument('--delay', type=float, default=0.5, help='Polite delay between requests (sec)')
    parser.add_argument('--max-races-per-day', type=int, default=None, help='Optional cap for smoke testing')
    parser.add_argument('--force', action='store_true', help='Re-fetch days already marked ok in scrape_log')
    args = parser.parse_args(argv)

    summary = backfill_range(
        db_path=args.db,
        start_date=args.start_date,
        end_date=args.end_date,
        delay_sec=args.delay,
        max_races_per_day=args.max_races_per_day,
        force=args.force,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
