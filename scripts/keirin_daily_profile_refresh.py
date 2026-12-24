#!/usr/bin/env python3
"""Daily refresh of Keirin v4.6/v5.0 rider profiles (S/B rates, latest gear, bank/timeband affinity, line synergy, H2H).

Reads latest SQLite archive DBs (e.g. keirin.db + keirin_2026q4.db), deduplicates overlapping
races by (race_date, venue_code, rno), and atomically writes race_ai/models/keirin_v46_rider_profile.json.gz.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from race_ai.keirin_v46_deep_chaos import (
    DEFAULT_PROF_PATH,
    get_bank_perimeter,
    get_timeband_code,
)


def _norm_name(name: Any) -> str:
    return str(name or '').replace(' ', '').replace('\u3000', '').strip()


def build_rider_profile_from_dbs(
    db_paths: list[Path],
    *,
    min_race_date: str = '20250101',
    min_pair_n: int = 2,
    min_h2h_n: int = 3,
) -> dict[str, Any]:
    t0 = time.time()
    races: dict[str, dict[str, Any]] = {}

    for db in db_paths:
        if not db.exists():
            continue
        con = sqlite3.connect(str(db))
        cur = con.cursor()
        for rdate, vc, vname, rno, title in cur.execute(
            'SELECT race_date, venue_code, venue_name, rno, title FROM races WHERE race_date >= ?',
            (min_race_date,),
        ):
            rid = f'{rdate}{int(vc):02d}{int(rno):02d}'
            vn = str(vname or vc).replace(' レース詳細', '').strip()
            races[rid] = {
                'ymd': str(rdate),
                'blen': get_bank_perimeter(vn),
                'tb': get_timeband_code(str(title or '')),
                'riders': {},
                'res': {},
                'lines': defaultdict(list),
            }

        for rdate, vc, rno, car, name, gear in cur.execute(
            'SELECT race_date, venue_code, rno, kumiban, racer_name, gear_ratio FROM entries WHERE race_date >= ?',
            (min_race_date,),
        ):
            rid = f'{rdate}{int(vc):02d}{int(rno):02d}'
            r = races.get(rid)
            if r is None or car is None:
                continue
            try:
                ci = int(car)
            except Exception:
                continue
            nm = _norm_name(name)
            if not nm:
                continue
            try:
                gv = float(gear) if gear not in (None, '', 0) else 3.92
            except Exception:
                gv = 3.92
            r['riders'][ci] = {'name': nm, 'gear': gv}

        for rdate, vc, rno, car, rk, sb in cur.execute(
            'SELECT race_date, venue_code, rno, kumiban, rank, sb_mark FROM results WHERE race_date >= ?',
            (min_race_date,),
        ):
            rid = f'{rdate}{int(vc):02d}{int(rno):02d}'
            r = races.get(rid)
            if r is None or car is None:
                continue
            try:
                ci = int(car)
                rki = int(rk) if rk not in (None, '') else 9
            except Exception:
                continue
            r['res'][ci] = {'rank': rki, 'sb': str(sb or '')}

        # Optional line_predictions table for line-mate 1-2 synergy
        tbls = {row[0] for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if 'line_predictions' in tbls:
            for rdate, vc, rno, car, lno in cur.execute(
                'SELECT race_date, venue_code, rno, kumiban, line_no FROM line_predictions WHERE race_date >= ?',
                (min_race_date,),
            ):
                rid = f'{rdate}{int(vc):02d}{int(rno):02d}'
                r = races.get(rid)
                if r is None or car is None or lno is None:
                    continue
                try:
                    ci, li = int(car), int(lno)
                except Exception:
                    continue
                if ci not in r['lines'][li]:
                    r['lines'][li].append(ci)
        con.close()

    rids = sorted(races.keys())
    rider_n: Counter[str] = Counter()
    rider_s: Counter[str] = Counter()
    rider_b: Counter[str] = Counter()
    rider_g: dict[str, float] = {}
    rb_n: Counter[tuple[str, int]] = Counter()
    rb_t3: Counter[tuple[str, int]] = Counter()
    rtb_n: Counter[tuple[str, int]] = Counter()
    rtb_t3: Counter[tuple[str, int]] = Counter()
    pair_n: Counter[tuple[str, str]] = Counter()
    pair_12: Counter[tuple[str, str]] = Counter()
    h2h_n: Counter[tuple[str, str]] = Counter()
    h2h_w: Counter[tuple[str, str]] = Counter()

    max_ymd = ''
    for rid in rids:
        r = races[rid]
        if r['ymd'] > max_ymd:
            max_ymd = r['ymd']
        blen, tb = r['blen'], r['tb']
        riders = r['riders']
        res = r['res']
        if not riders or not res:
            continue

        top3_cars = {c for c, v in res.items() if 1 <= v['rank'] <= 3}
        top2_cars = {c for c, v in res.items() if 1 <= v['rank'] <= 2}

        for car, rd in riders.items():
            nm = rd['name']
            rider_n[nm] += 1
            rider_g[nm] = rd['gear']
            rc = res.get(car)
            if rc:
                if 'S' in rc['sb']:
                    rider_s[nm] += 1
                if 'B' in rc['sb']:
                    rider_b[nm] += 1
            rb_n[(nm, blen)] += 1
            rtb_n[(nm, tb)] += 1
            if car in top3_cars:
                rb_t3[(nm, blen)] += 1
                rtb_t3[(nm, tb)] += 1

        # Line-mate 1-2 synergy
        for grp in r['lines'].values():
            if len(grp) < 2:
                continue
            for i in range(len(grp)):
                for j in range(i + 1, len(grp)):
                    n1 = riders.get(grp[i], {}).get('name', '')
                    n2 = riders.get(grp[j], {}).get('name', '')
                    if n1 and n2 and n1 != n2:
                        pk = (n1, n2) if n1 < n2 else (n2, n1)
                        pair_n[pk] += 1
                        if grp[i] in top2_cars and grp[j] in top2_cars:
                            pair_12[pk] += 1

        # Head-to-head finish order (canonical sorted key a < b, storing wins for a)
        fin = {c: v['rank'] for c, v in res.items() if 1 <= v['rank'] <= 9}
        cf = list(fin.keys())
        for i in range(len(cf)):
            for j in range(i + 1, len(cf)):
                ca, cb = cf[i], cf[j]
                if fin[ca] == fin[cb]:
                    continue
                na = riders.get(ca, {}).get('name', '')
                nb = riders.get(cb, {}).get('name', '')
                if not na or not nb or na == nb:
                    continue
                if na < nb:
                    key = (na, nb)
                    a_won = fin[ca] < fin[cb]
                else:
                    key = (nb, na)
                    a_won = fin[cb] < fin[ca]
                h2h_n[key] += 1
                if a_won:
                    h2h_w[key] += 1

    riders_out: dict[str, dict[str, Any]] = {}
    for nm, n in rider_n.items():
        b_map = {}
        for bl in (333, 400, 500):
            bn = rb_n[(nm, bl)]
            if bn > 0:
                b_map[str(bl)] = round((rb_t3[(nm, bl)] + 1.2) / (bn + 4.0), 3)
        t_map = {}
        for tb_c in (0, 1, 2, 3):
            tn = rtb_n[(nm, tb_c)]
            if tn > 0:
                t_map[str(tb_c)] = round((rtb_t3[(nm, tb_c)] + 1.2) / (tn + 4.0), 3)
        riders_out[nm] = {
            'n': n,
            'sr': round((rider_s[nm] + 0.5) / (n + 5.0), 3),
            'br': round((rider_b[nm] + 0.5) / (n + 5.0), 3),
            'g': round(rider_g.get(nm, 3.92), 2),
            'b': b_map,
            't': t_map,
        }

    pairs_out = {
        f'{a}|{b}': [int(pair_12[(a, b)]), int(cnt)]
        for (a, b), cnt in pair_n.items()
        if cnt >= min_pair_n
    }
    h2h_out = {
        f'{a}|{b}': [int(h2h_w[(a, b)]), int(cnt)]
        for (a, b), cnt in h2h_n.items()
        if cnt >= min_h2h_n
    }

    return {
        'meta': {
            'max_race_date': max_ymd,
            'n_races': len(rids),
            'n_riders': len(riders_out),
            'n_pairs': len(pairs_out),
            'n_h2h': len(h2h_out),
            'updated_utc': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'elapsed_sec': round(time.time() - t0, 1),
        },
        'riders': riders_out,
        'pairs': pairs_out,
        'h2h': h2h_out,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description='Refresh Keirin v4.6/v5.0 daily rider profiles from latest SQLite DBs.')
    ap.add_argument('--dbs', nargs='+', required=True, help='Paths to SQLite archive DBs (e.g. keirin.db keirin_2026q4.db)')
    ap.add_argument('--out', default=str(DEFAULT_PROF_PATH), help='Output .json.gz path')
    ap.add_argument('--min-date', default='20250101', help='Minimum race_date YYYYMMDD')
    ap.add_argument('--backfill-recent-days', type=int, default=0, help='Also backfill last N days (JST) from kdreams to close any external DB lag')
    ap.add_argument('--recent-db', default='/tmp/keirin_profile_recent.db', help='Temp SQLite DB path for kdreams recent backfill')
    args = ap.parse_args()

    db_list = [Path(p) for p in args.dbs]
    if args.backfill_recent_days > 0:
        from datetime import timedelta
        from scripts import keirin_historical_backfill as bf
        jst = timezone(timedelta(hours=9))
        now_jst = datetime.now(jst)
        end_dt = now_jst - timedelta(days=1)
        start_dt = now_jst - timedelta(days=args.backfill_recent_days)
        recent_db = Path(args.recent_db)
        bf.backfill_range(
            db_path=recent_db,
            start_date=start_dt.strftime('%Y-%m-%d'),
            end_date=end_dt.strftime('%Y-%m-%d'),
            delay_sec=0.08,
        )
        if recent_db.exists():
            db_list.append(recent_db)

    prof = build_rider_profile_from_dbs(db_list, min_race_date=args.min_date)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix('.tmp.gz')
    with gzip.open(tmp_path, 'wt', encoding='utf-8', compresslevel=6) as f:
        json.dump(prof, f, ensure_ascii=False, separators=(',', ':'))
    tmp_path.replace(out_path)
    meta = prof['meta']
    print(
        f"Refreshed {out_path} ({out_path.stat().st_size / 1024:.1f} KB) | "
        f"max_date={meta['max_race_date']} races={meta['n_races']:,} "
        f"riders={meta['n_riders']:,} pairs={meta['n_pairs']:,} h2h={meta['n_h2h']:,} "
        f"in {meta['elapsed_sec']}s"
    )


if __name__ == '__main__':
    main()
