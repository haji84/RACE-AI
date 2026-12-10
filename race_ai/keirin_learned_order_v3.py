"""Conditional order trees v3: 100% odds-independent rider history & line-pair synergy extension.

Extends ``keirin_learned_order_v2`` (keeping v1 and v2 completely unchanged) by adding
strictly chronological, leak-free pre-race rider form and line-partnership history features:
  1. Recent form (last 5 / 15 runs): avg finish rank, win/top2/top3 rate, form trend.
  2. Closing kick & aggression: recent-5 mean agari (last-half-lap time) & field-relative agari,
     recent-5 B (back) & S (standing) mark rates.
  3. Post-incident risk: incident/crash flag within last 3 runs.
  4. Current meeting (今節) form: runs & avg rank at the same venue within the last 1..3 days.
  5. Venue affinity: rider's historical top-2 rate at this specific velodrome.
  6. Line-pair synergy: historical same-line count & 1-2 finish rate between line partners
     (both as static partner features and conditional stage-2/3 interaction with the 1st-place rider).

Strictly odds-independent: odds are NEVER accepted as model inputs.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
from math import isfinite, log1p
from pathlib import Path
import sqlite3
from typing import Any

import lightgbm as lgb
import numpy as np
from scipy.optimize import minimize_scalar

from . import keirin_learned_order_v2 as v2
from . import keirin_nationwide_auto_generator as core
from .keirin_joint_finish import JointFinish

SCHEMA = 'RACE_AI_KEIRIN_LEARNED_ORDER_V3'
MODEL_ID = 'keirin-conditional-order-trees-v3'
NAN = float('nan')

HISTORY_NUMERIC = (
    'hist_runs_log',
    'hist_recent5_avg_rank',
    'hist_recent5_win_rate',
    'hist_recent5_top2_rate',
    'hist_recent5_top3_rate',
    'hist_recent5_agari_mean',
    'hist_recent5_agari_rel_field',
    'hist_recent5_b_rate',
    'hist_recent5_s_rate',
    'hist_recent3_incident_flag',
    'hist_form_trend',
    'hist_meeting_runs',
    'hist_meeting_avg_rank',
    'hist_venue_top2_rate',
    'pair_coop_runs_log',
    'pair_coop_onetwo_rate',
    'hist_win_nige_rate',
    'hist_win_makuri_rate',
    'hist_win_sashi_rate',
    'race_wind_speed',
    'race_is_rain',
    'wind_x_front_runner',
    'hist_leader_sink_top3_rate',
    'hist_leader_sink_top2_rate',
    'hist_sink_vs_hold_drop',
    'hist_leader_sink_samples_log',
    'third_tsukinuke_potential',
    'hist_b_hold_top3_rate',
    'hist_b_hold_win_rate',
    'hist_makuri_fail_rate',
    'hist_h2h_vs_field_win_rate',
    'hist_h2h_vs_field_meetings_log',
    'hist_h2h_venue_edge',
)

BASE = v2.BASE + HISTORY_NUMERIC
CONDITIONAL_V3 = (
    'prev1_form_diff',
    'prev1_agari_diff',
    'pair_with_prev1_coop_rate',
    'follower_chigire_risk',
    'follower_agari_gap_risk',
    'third_in_line_detach_risk',
    'other_line_when_follower_weak',
    'prev1_makuri_x_third_in_line',
    'other_line_win_x_switch_ability',
    'zubuzubu_2nd_boost',
    'leader_fade_to_third_boost',
    'contested_other_leader_2nd_boost',
    'third_win_to_same_line_2nd',
    'solo_chain_in_chaos',
    'h2h_vs_prev1_win_rate',
    'bante_win_x_leader_b_hold',
)
CONDITIONAL = v2.CONDITIONAL + CONDITIONAL_V3
FEATURES = BASE + CONDITIONAL
CATEGORICAL = v2.CATEGORICAL
NUM_ROUNDS = v2.NUM_ROUNDS
TEMPERATURE_BOUNDS = v2.TEMPERATURE_BOUNDS


def _norm_name(name: str | None) -> str:
    if not name:
        return ''
    return ''.join(str(name).split())


def _parse_ymd(ymd: str) -> int:
    """Convert YYYYMMDD string to ordinal day integer for fast meeting-window math."""
    try:
        return datetime.strptime(ymd[:8], '%Y%m%d').toordinal()
    except ValueError:
        return 0


class RiderHistoryIndex:
    """Strictly chronological pre-race rider & line-pair history index (zero same-day leakage).

    Every lookup for a race on ``race_date`` (YYYYMMDD) ONLY reads completed runs with
    ``run_date < race_date`` (strictly earlier calendar days).
    """

    def __init__(self):
        # rider_name -> sorted list of (ymd_str, ordinal, venue_code, rank, agari, has_b, has_s, is_inc, win_kimarite)
        self._rider_runs: dict[str, list[tuple[str, int, str, int | None, float | None, int, int, int, str]]] = {}
        self._rider_dates: dict[str, list[str]] = {}
        # (name_a, name_b) canonical sorted pair -> sorted list of (ymd_str, is_onetwo)
        self._pair_runs: dict[tuple[str, str], list[tuple[str, int]]] = {}
        self._pair_dates: dict[tuple[str, str], list[str]] = {}
        # Follower resilience: outcomes when riding behind a line leader who sank (rank>=4 or inc) vs held (rank<=3)
        # rider_name -> sorted list of (ymd_str, my_top2, my_top3)
        self._rider_sink_runs: dict[str, list[tuple[str, int, int]]] = {}
        self._rider_sink_dates: dict[str, list[str]] = {}
        self._rider_hold_runs: dict[str, list[tuple[str, int]]] = {}
        self._rider_hold_dates: dict[str, list[str]] = {}
        # B-take (front-runner push/tsuppari) hold vs fade: (ymd, top1, top3)
        self._rider_b_runs: dict[str, list[tuple[str, int, int]]] = {}
        self._rider_b_dates: dict[str, list[str]] = {}
        # Non-B line-leader (makuri attempt) fail vs succeed: (ymd, failed_4plus)
        self._rider_makuri_runs: dict[str, list[tuple[str, int]]] = {}
        self._rider_makuri_dates: dict[str, list[str]] = {}
        # Direct H2H: canonical (name_a < name_b) -> sorted list of (ymd, ord_day, vcode, a_beat_b)
        self._h2h_runs: dict[tuple[str, str], list[tuple[str, int, str, int]]] = {}
        self._h2h_dates: dict[tuple[str, str], list[str]] = {}
        self._venue_circ: dict[str, int] = {
            str(vc).zfill(2): int(round(float(g.get('circumference_m', 0))))
            for vc, g in v2.load_venue_geometry().items()
            if g.get('circumference_m')
        }
        # race_id -> (wind_speed, is_rain)
        self._race_weather: dict[str, tuple[float | None, float]] = {}

    @classmethod
    def build_from_archives(cls, archive_paths: list[Path] | tuple[Path, ...]) -> 'RiderHistoryIndex':
        """Load historical results, kimarite, weather/wind, and line partnerships from SQLite archives."""
        idx = cls()
        raw_results: dict[tuple[str, str, int, int], tuple[str, int | None, float | None, int, int, int]] = {}
        raw_lines: dict[tuple[str, str, int, int], tuple[int, int]] = {}
        race_kimarite: dict[tuple[str, str, int], str] = {}

        for path in archive_paths:
            con = sqlite3.connect(f'file:{Path(path)}?mode=ro', uri=True)
            try:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if 'races' in tables:
                    for ymd, vcode, rno, kim, weather, wind in con.execute(
                        'SELECT race_date, venue_code, rno, kimarite, weather, wind_speed FROM races'
                    ).fetchall():
                        if not ymd:
                            continue
                        vc = str(vcode).zfill(2)
                        rn = int(rno)
                        if kim:
                            race_kimarite[(str(ymd), vc, rn)] = str(kim).strip()
                        w_val = float(wind) if wind is not None and isfinite(float(wind)) else None
                        w_str = str(weather or '')
                        is_rain = 1.0 if ('雨' in w_str or '雪' in w_str) else (0.0 if w_str else NAN)
                        idx._race_weather[f'{ymd}{vc}{rn:02d}'] = (w_val, is_rain)

                res_rows = con.execute(
                    'SELECT race_date, venue_code, rno, kumiban, racer_name, rank, agari, sb_mark, is_incident '
                    'FROM results'
                ).fetchall()
                for ymd, vcode, rno, car, name, rank, agari, sb, inc in res_rows:
                    if not ymd or not name:
                        continue
                    key = (str(ymd), str(vcode).zfill(2), int(rno), int(car))
                    rname = _norm_name(name)
                    if not rname:
                        continue
                    rk = int(rank) if rank is not None and str(rank).isdigit() else None
                    ag = float(agari) if agari is not None and isfinite(float(agari)) and 8.0 <= float(agari) <= 20.0 else None
                    sb_str = str(sb or '').upper()
                    has_b = 1 if 'B' in sb_str else 0
                    has_s = 1 if 'S' in sb_str else 0
                    is_inc = 1 if inc else 0
                    raw_results[key] = (rname, rk, ag, has_b, has_s, is_inc)

                line_rows = con.execute(
                    'SELECT race_date, venue_code, rno, kumiban, line_no, position_in_line FROM line_predictions'
                ).fetchall()
                for ymd, vcode, rno, car, lno, pos in line_rows:
                    if ymd and lno is not None and int(lno) > 0:
                        raw_lines[(str(ymd), str(vcode).zfill(2), int(rno), int(car))] = (int(lno), int(pos or 99))
            finally:
                con.close()

        # Group by race to populate rider runs, pair synergy, follower resilience, B-hold, makuri-fail, and H2H
        by_race: dict[tuple[str, str, int], list[tuple[int, str, int | None, float | None, int, int, int]]] = defaultdict(list)
        for (ymd, vcode, rno, car), vals in raw_results.items():
            by_race[(ymd, vcode, rno)].append((car, *vals))

        rider_buckets: dict[str, list] = defaultdict(list)
        pair_buckets: dict[tuple[str, str], list] = defaultdict(list)
        sink_buckets: dict[str, list] = defaultdict(list)
        hold_buckets: dict[str, list] = defaultdict(list)
        b_buckets: dict[str, list] = defaultdict(list)
        makuri_buckets: dict[str, list] = defaultdict(list)
        h2h_buckets: dict[tuple[str, str], list] = defaultdict(list)

        for (ymd, vcode, rno), members in sorted(by_race.items()):
            ord_day = _parse_ymd(ymd)
            win_kim = race_kimarite.get((ymd, vcode, rno), '')
            by_line: dict[int, list[tuple[int, str, int | None, int]]] = defaultdict(list)
            ranked_members: list[tuple[str, int]] = []
            for car, rname, rk, ag, has_b, has_s, is_inc in members:
                rk_kim = win_kim if rk == 1 else ''
                rider_buckets[rname].append((ymd, ord_day, vcode, rk, ag, has_b, has_s, is_inc, rk_kim))
                if rk is not None and not is_inc:
                    ranked_members.append((rname, rk))
                if has_b:
                    b_buckets[rname].append((ymd, 1 if rk == 1 else 0, 1 if (rk is not None and rk <= 3 and not is_inc) else 0))
                lp = raw_lines.get((ymd, vcode, rno, car))
                if lp is not None:
                    lno, pos = lp
                    by_line[lno].append((pos, rname, rk, is_inc))
                    if pos == 1 and not has_b:
                        makuri_failed = 1 if (is_inc or rk is None or rk >= 4) else 0
                        makuri_buckets[rname].append((ymd, makuri_failed))
            # Direct Head-to-Head pairwise finish outcomes within the race
            m_len = len(ranked_members)
            for i in range(m_len):
                n1, r1 = ranked_members[i]
                for j in range(i + 1, m_len):
                    n2, r2 = ranked_members[j]
                    if n1 == n2 or r1 == r2:
                        continue
                    if n1 < n2:
                        h2h_buckets[(n1, n2)].append((ymd, ord_day, vcode, 1 if r1 < r2 else 0))
                    else:
                        h2h_buckets[(n2, n1)].append((ymd, ord_day, vcode, 1 if r2 < r1 else 0))
            for _, line_members in by_line.items():
                if len(line_members) < 2:
                    continue
                line_members.sort(key=lambda x: x[0])
                # Line leader is position 1 (first element)
                lead_pos, _, lead_rk, lead_inc = line_members[0]
                if lead_pos == 1:
                    leader_sank = bool(lead_inc or lead_rk is None or lead_rk >= 4)
                    for f_pos, f_name, f_rk, _ in line_members[1:]:
                        if f_pos >= 2:
                            my_top2 = 1 if (f_rk is not None and f_rk <= 2) else 0
                            my_top3 = 1 if (f_rk is not None and f_rk <= 3) else 0
                            if leader_sank:
                                sink_buckets[f_name].append((ymd, my_top2, my_top3))
                            else:
                                hold_buckets[f_name].append((ymd, my_top3))
                for i in range(len(line_members)):
                    _, n1, r1, _ = line_members[i]
                    for j in range(i + 1, len(line_members)):
                        _, n2, r2, _ = line_members[j]
                        if n1 == n2:
                            continue
                        pair_key = (n1, n2) if n1 < n2 else (n2, n1)
                        is_onetwo = 1 if (r1 in (1, 2) and r2 in (1, 2)) else 0
                        pair_buckets[pair_key].append((ymd, is_onetwo))

        for rname, runs in rider_buckets.items():
            runs.sort(key=lambda x: x[0])
            idx._rider_runs[rname] = runs
            idx._rider_dates[rname] = [x[0] for x in runs]

        for pkey, pruns in pair_buckets.items():
            pruns.sort(key=lambda x: x[0])
            idx._pair_runs[pkey] = pruns
            idx._pair_dates[pkey] = [x[0] for x in pruns]

        for rname, sruns in sink_buckets.items():
            sruns.sort(key=lambda x: x[0])
            idx._rider_sink_runs[rname] = sruns
            idx._rider_sink_dates[rname] = [x[0] for x in sruns]

        for rname, hruns in hold_buckets.items():
            hruns.sort(key=lambda x: x[0])
            idx._rider_hold_runs[rname] = hruns
            idx._rider_hold_dates[rname] = [x[0] for x in hruns]

        for rname, bruns in b_buckets.items():
            bruns.sort(key=lambda x: x[0])
            idx._rider_b_runs[rname] = bruns
            idx._rider_b_dates[rname] = [x[0] for x in bruns]

        for rname, mruns in makuri_buckets.items():
            mruns.sort(key=lambda x: x[0])
            idx._rider_makuri_runs[rname] = mruns
            idx._rider_makuri_dates[rname] = [x[0] for x in mruns]

        for hkey, h2h_r in h2h_buckets.items():
            h2h_r.sort(key=lambda x: x[0])
            idx._h2h_runs[hkey] = h2h_r
            idx._h2h_dates[hkey] = [x[0] for x in h2h_r]

        return idx

    def rider_features(self, rider_name: str, race_date: str, venue_code: str) -> dict[str, float]:
        """Compute strictly pre-``race_date`` rolling features for one rider."""
        rname = _norm_name(rider_name)
        dates = self._rider_dates.get(rname)
        if not dates:
            return {k: NAN for k in HISTORY_NUMERIC if k.startswith('hist_')}
        cut = bisect_left(dates, race_date)
        if cut == 0:
            return {k: NAN for k in HISTORY_NUMERIC if k.startswith('hist_')}

        prior = self._rider_runs[rname][:cut]
        recent5 = prior[-5:]
        recent15 = prior[-15:]
        recent3 = prior[-3:]

        r5_ranks = [x[3] for x in recent5 if x[3] is not None]
        r15_ranks = [x[3] for x in recent15 if x[3] is not None]
        r5_agari = [x[4] for x in recent5 if x[4] is not None]

        r5_avg_rank = sum(r5_ranks) / len(r5_ranks) if r5_ranks else NAN
        r5_win = sum(1 for r in r5_ranks if r == 1) / len(r5_ranks) if r5_ranks else NAN
        r5_top2 = sum(1 for r in r5_ranks if r <= 2) / len(r5_ranks) if r5_ranks else NAN
        r5_top3 = sum(1 for r in r5_ranks if r <= 3) / len(r5_ranks) if r5_ranks else NAN
        r15_top2 = sum(1 for r in r15_ranks if r <= 2) / len(r15_ranks) if r15_ranks else NAN
        form_trend = (r5_top2 - r15_top2) if (isfinite(r5_top2) and isfinite(r15_top2)) else NAN

        r5_ag_mean = sum(r5_agari) / len(r5_agari) if r5_agari else NAN
        r5_b_rate = sum(x[5] for x in recent5) / len(recent5)
        r5_s_rate = sum(x[6] for x in recent5) / len(recent5)
        r3_inc = 1.0 if any(x[7] for x in recent3) else 0.0

        # Current meeting (今節): same venue within 1..3 days before race_date
        target_ord = _parse_ymd(race_date)
        vcode = str(venue_code).zfill(2)
        meeting_ranks = [
            x[3] for x in reversed(prior[-10:])
            if x[2] == vcode and 1 <= (target_ord - x[1]) <= 3 and x[3] is not None
        ]
        meeting_runs = float(len(meeting_ranks))
        meeting_avg_rank = (sum(meeting_ranks) / len(meeting_ranks)) if meeting_ranks else NAN

        # Venue affinity (all prior runs at same velodrome)
        venue_ranks = [x[3] for x in prior if x[2] == vcode and x[3] is not None]
        venue_top2 = (
            sum(1 for r in venue_ranks if r <= 2) / len(venue_ranks)
            if len(venue_ranks) >= 2 else NAN
        )

        # Prior winning kimarite distribution (逃 / 捲 / 差) with light Bayesian smoothing
        win_kims = [x[8] for x in prior if x[3] == 1 and x[8]]
        n_wk = len(win_kims)
        win_nige_r = (sum(1 for k in win_kims if '逃' in k) + 0.33) / (n_wk + 1.0) if n_wk > 0 else NAN
        win_makuri_r = (sum(1 for k in win_kims if '捲' in k) + 0.33) / (n_wk + 1.0) if n_wk > 0 else NAN
        win_sashi_r = (sum(1 for k in win_kims if '差' in k) + 0.33) / (n_wk + 1.0) if n_wk > 0 else NAN

        # Follower resilience when line leader sank vs held (strictly pre-race_date)
        s_dates = self._rider_sink_dates.get(rname)
        s_cut = bisect_left(s_dates, race_date) if s_dates else 0
        if s_cut > 0:
            s_prior = self._rider_sink_runs[rname][:s_cut]
            n_s = len(s_prior)
            # Bayesian smoothing toward 0.15 (top2) and 0.25 (top3) with strength 3
            sink_top2 = (sum(x[1] for x in s_prior) + 0.45) / (n_s + 3.0)
            sink_top3 = (sum(x[2] for x in s_prior) + 0.75) / (n_s + 3.0)
            sink_log = log1p(n_s)
        else:
            sink_top2, sink_top3, sink_log = NAN, NAN, 0.0

        h_dates = self._rider_hold_dates.get(rname)
        h_cut = bisect_left(h_dates, race_date) if h_dates else 0
        if h_cut > 0 and isfinite(sink_top3):
            h_prior = self._rider_hold_runs[rname][:h_cut]
            n_h = len(h_prior)
            hold_top3 = (sum(x[1] for x in h_prior) + 1.5) / (n_h + 3.0)
            sink_vs_hold = sink_top3 - hold_top3
        else:
            sink_vs_hold = NAN

        # B-take (tsuppari/front-running) hold vs fade rate (strictly pre-race_date)
        b_dates = self._rider_b_dates.get(rname)
        b_cut = bisect_left(b_dates, race_date) if b_dates else 0
        if b_cut > 0:
            b_prior = self._rider_b_runs[rname][:b_cut]
            n_b = len(b_prior)
            b_hold_win = (sum(x[1] for x in b_prior) + 0.45) / (n_b + 3.0)
            b_hold_top3 = (sum(x[2] for x in b_prior) + 1.2) / (n_b + 3.0)
        else:
            b_hold_win, b_hold_top3 = NAN, NAN

        # Non-B line-leader (makuri attempt) fail vs succeed rate (strictly pre-race_date)
        m_dates = self._rider_makuri_dates.get(rname)
        m_cut = bisect_left(m_dates, race_date) if m_dates else 0
        if m_cut > 0:
            m_prior = self._rider_makuri_runs[rname][:m_cut]
            n_m = len(m_prior)
            makuri_fail = (sum(x[1] for x in m_prior) + 1.2) / (n_m + 3.0)
        else:
            makuri_fail = NAN

        return {
            'hist_runs_log': log1p(len(prior)),
            'hist_recent5_avg_rank': r5_avg_rank,
            'hist_recent5_win_rate': r5_win,
            'hist_recent5_top2_rate': r5_top2,
            'hist_recent5_top3_rate': r5_top3,
            'hist_recent5_agari_mean': r5_ag_mean,
            'hist_recent5_agari_rel_field': NAN,  # filled at race level
            'hist_recent5_b_rate': r5_b_rate,
            'hist_recent5_s_rate': r5_s_rate,
            'hist_recent3_incident_flag': r3_inc,
            'hist_form_trend': form_trend,
            'hist_meeting_runs': meeting_runs,
            'hist_meeting_avg_rank': meeting_avg_rank,
            'hist_venue_top2_rate': venue_top2,
            'hist_win_nige_rate': win_nige_r,
            'hist_win_makuri_rate': win_makuri_r,
            'hist_win_sashi_rate': win_sashi_r,
            'hist_leader_sink_top3_rate': sink_top3,
            'hist_leader_sink_top2_rate': sink_top2,
            'hist_sink_vs_hold_drop': sink_vs_hold,
            'hist_leader_sink_samples_log': sink_log,
            'hist_b_hold_top3_rate': b_hold_top3,
            'hist_b_hold_win_rate': b_hold_win,
            'hist_makuri_fail_rate': makuri_fail,
            'hist_h2h_vs_field_win_rate': NAN,  # filled at race level
            'hist_h2h_vs_field_meetings_log': 0.0,
            'hist_h2h_venue_edge': 0.0,
        }

    def h2h_split_record(
        self,
        name_a: str,
        name_b: str,
        race_date: str,
        venue_code: str,
    ) -> tuple[int, int, int, int]:
        """Return strictly pre-``race_date`` ``(all_wins, all_total, venue_wins, venue_total)``."""
        na, nb = _norm_name(name_a), _norm_name(name_b)
        if not na or not nb or na == nb:
            return 0, 0, 0, 0
        if na < nb:
            hkey, flip = (na, nb), False
        else:
            hkey, flip = (nb, na), True
        dates = self._h2h_dates.get(hkey)
        if not dates:
            return 0, 0, 0, 0
        cut = bisect_left(dates, race_date)
        if cut == 0:
            return 0, 0, 0, 0
        prior = self._h2h_runs[hkey][:cut]
        target_vc = str(venue_code).zfill(2) if venue_code else ''
        all_t = len(prior)
        all_fw = 0
        ven_t = 0
        ven_fw = 0
        for _, _, vc, first_won in prior:
            all_fw += first_won
            if target_vc and vc == target_vc:
                ven_t += 1
                ven_fw += first_won
        if flip:
            return all_t - all_fw, all_t, ven_t - ven_fw, ven_t
        return all_fw, all_t, ven_fw, ven_t

    def h2h_record(
        self,
        name_a: str,
        name_b: str,
        race_date: str,
        venue_code: str = '',
    ) -> tuple[float, float]:
        """Return strictly pre-``race_date`` ``(a_wins, total)`` (unweighted overall when venue_code empty)."""
        all_w, all_t, _, _ = self.h2h_split_record(name_a, name_b, race_date, venue_code)
        return float(all_w), float(all_t)

    def pair_synergy(self, name_a: str, name_b: str, race_date: str) -> tuple[int, float]:
        """Return strictly pre-``race_date`` ``(coop_runs, onetwo_rate)`` for a rider pair."""
        na, nb = _norm_name(name_a), _norm_name(name_b)
        if not na or not nb or na == nb:
            return 0, NAN
        pkey = (na, nb) if na < nb else (nb, na)
        dates = self._pair_dates.get(pkey)
        if not dates:
            return 0, NAN
        cut = bisect_left(dates, race_date)
        if cut == 0:
            return 0, NAN
        prior = self._pair_runs[pkey][:cut]
        n = len(prior)
        # Bayesian smoothing toward 0.20 prior with strength 2 to avoid 1/1 overfitting
        rate = (sum(x[1] for x in prior) + 0.4) / (n + 2.0)
        return n, rate

    def enrich_card(
        self,
        v2_card: dict[str, Any],
        *,
        car_to_name: dict[int, str],
        wind_speed: float | None = None,
        is_rain: float | None = None,
    ) -> dict[str, Any]:
        """Return a new v3 card enriched with strictly pre-race rider history & pair synergy."""
        rid = v2_card['race_id']
        race_date = rid[:8]
        venue_code = rid[8:10]
        riders = [dict(r) for r in v2_card['riders']]
        groups = v2_card.get('line_groups')

        stored_wind, stored_rain = self._race_weather.get(rid, (None, NAN))
        eff_wind = wind_speed if wind_speed is not None else stored_wind
        eff_rain = is_rain if is_rain is not None else stored_rain

        # Build direct partner map & front-runner set from line_groups
        partner_of: dict[int, int] = {}
        front_runners: set[int] = set()
        if groups:
            for g in groups:
                if g:
                    front_runners.add(g[0])
                if len(g) >= 2:
                    partner_of[g[0]] = g[1]
                    for idx in range(1, len(g)):
                        partner_of[g[idx]] = g[idx - 1]

        # Compute per-rider history
        agari_vals = []
        per_car_hist: dict[int, dict[str, float]] = {}
        for r in riders:
            car = int(r['car'])
            rname = car_to_name.get(car, '')
            hf = self.rider_features(rname, race_date, venue_code)
            partner_car = partner_of.get(car)
            if partner_car is not None and partner_car in car_to_name:
                pn, prate = self.pair_synergy(rname, car_to_name[partner_car], race_date)
                hf['pair_coop_runs_log'] = log1p(pn) if pn > 0 else 0.0
                hf['pair_coop_onetwo_rate'] = prate
            else:
                hf['pair_coop_runs_log'] = 0.0
                hf['pair_coop_onetwo_rate'] = NAN
            hf['race_wind_speed'] = float(eff_wind) if eff_wind is not None and isfinite(float(eff_wind)) else NAN
            hf['race_is_rain'] = float(eff_rain) if eff_rain is not None and isfinite(float(eff_rain)) else NAN
            if isfinite(hf['race_wind_speed']):
                hf['wind_x_front_runner'] = hf['race_wind_speed'] if car in front_runners else 0.0
            else:
                hf['wind_x_front_runner'] = NAN
            if isfinite(hf['hist_recent5_agari_mean']):
                agari_vals.append(hf['hist_recent5_agari_mean'])
            per_car_hist[car] = hf

        field_agari = (sum(agari_vals) / len(agari_vals)) if agari_vals else NAN
        for r in riders:
            car = int(r['car'])
            hf = per_car_hist[car]
            if isfinite(hf['hist_recent5_agari_mean']) and isfinite(field_agari):
                hf['hist_recent5_agari_rel_field'] = hf['hist_recent5_agari_mean'] - field_agari
            r['history_features'] = hf

        # Pairwise cooperation matrix & direct H2H matrix for conditional stage-2/3 lookup
        pair_coop_matrix: dict[str, float] = {}
        h2h_matrix: dict[str, float] = {}
        h2h_wins_by_car: dict[int, int] = defaultdict(int)
        h2h_tot_by_car: dict[int, int] = defaultdict(int)
        h2h_ven_wins_by_car: dict[int, int] = defaultdict(int)
        h2h_ven_tot_by_car: dict[int, int] = defaultdict(int)
        cars_sorted = sorted(int(r['car']) for r in riders)
        for i, c1 in enumerate(cars_sorted):
            n1 = car_to_name.get(c1, '')
            for c2 in cars_sorted[i + 1:]:
                n2 = car_to_name.get(c2, '')
                pn, prate = self.pair_synergy(n1, n2, race_date)
                if pn > 0 and isfinite(prate):
                    pair_coop_matrix[f'{c1}-{c2}'] = prate
                    pair_coop_matrix[f'{c2}-{c1}'] = prate
                w_all, t_all, w_ven, t_ven = self.h2h_split_record(n1, n2, race_date, venue_code)
                if t_all > 0:
                    h2h_wins_by_car[c1] += w_all
                    h2h_tot_by_car[c1] += t_all
                    h2h_wins_by_car[c2] += (t_all - w_all)
                    h2h_tot_by_car[c2] += t_all
                    h2h_ven_wins_by_car[c1] += w_ven
                    h2h_ven_tot_by_car[c1] += t_ven
                    h2h_ven_wins_by_car[c2] += (t_ven - w_ven)
                    h2h_ven_tot_by_car[c2] += t_ven
                    ov12 = (w_all + 1.0) / (t_all + 2.0)
                    ov21 = ((t_all - w_all) + 1.0) / (t_all + 2.0)
                    if t_ven > 0:
                        shrink = t_ven / (t_ven + 4.0)
                        v12 = (w_ven + 1.0) / (t_ven + 2.0)
                        v21 = ((t_ven - w_ven) + 1.0) / (t_ven + 2.0)
                        h2h_matrix[f'{c1}-{c2}'] = ov12 + (v12 - ov12) * shrink
                        h2h_matrix[f'{c2}-{c1}'] = ov21 + (v21 - ov21) * shrink
                    else:
                        h2h_matrix[f'{c1}-{c2}'] = ov12
                        h2h_matrix[f'{c2}-{c1}'] = ov21

        for r in riders:
            car = int(r['car'])
            tot = h2h_tot_by_car.get(car, 0)
            vtot = h2h_ven_tot_by_car.get(car, 0)
            hf = r['history_features']
            if tot > 0:
                ov_r = (h2h_wins_by_car[car] + 1.0) / (tot + 2.0)
                hf['hist_h2h_vs_field_win_rate'] = ov_r
                hf['hist_h2h_vs_field_meetings_log'] = log1p(tot)
                if vtot > 0:
                    ven_r = (h2h_ven_wins_by_car[car] + 1.0) / (vtot + 2.0)
                    hf['hist_h2h_venue_edge'] = (ven_r - ov_r) * (vtot / (vtot + 4.0))
                else:
                    hf['hist_h2h_venue_edge'] = 0.0
            else:
                hf['hist_h2h_vs_field_win_rate'] = NAN
                hf['hist_h2h_vs_field_meetings_log'] = 0.0
                hf['hist_h2h_venue_edge'] = 0.0

        return {
            **v2_card,
            'riders': riders,
            'pair_coop_matrix': pair_coop_matrix,
            'h2h_matrix': h2h_matrix,
        }


@dataclass(frozen=True)
class ContextV3:
    race_id: str
    cars: tuple[int, ...]
    static: np.ndarray
    lines: tuple[int, ...] | None
    pair_coop: np.ndarray  # (n_cars, n_cars) historical 1-2 rate (NaN if none)
    h2h: np.ndarray | None = None  # (n_cars, n_cars) direct H2H win rate of row vs col
    meta: dict = field(default_factory=dict)

    def choices(self, prefix):
        options = tuple(i for i in range(len(self.cars)) if i not in prefix)
        size = len(options)
        conditioned = np.full((size, len(CONDITIONAL)), np.nan, dtype=np.float32)
        conditioned[:, 0] = len(prefix)
        data = self.static[list(options)]
        pos_idx = BASE.index('line_role')
        pts_idx = BASE.index('points')
        style_idx = BASE.index('style')
        age_idx = BASE.index('age')
        form_idx = BASE.index('hist_recent5_avg_rank')
        agari_idx = BASE.index('hist_recent5_agari_mean')

        # Pre-compute the direct follower's weakness behind prefix[0] (if any)
        prev1_follower_weakness = np.nan
        if len(prefix) >= 1 and self.lines is not None:
            p0 = prefix[0]
            p0_line = self.lines[p0]
            p0_pos = self.static[p0, pos_idx]
            p0_pts = self.static[p0, pts_idx]
            if np.isfinite(p0_pos) and np.isfinite(p0_pts):
                for j in range(len(self.cars)):
                    if j != p0 and self.lines[j] == p0_line and self.static[j, pos_idx] == p0_pos + 1.0:
                        f_pts = self.static[j, pts_idx]
                        f_age = self.static[j, age_idx]
                        if np.isfinite(f_pts):
                            gap = max(0.0, float(p0_pts - f_pts))
                            age_mult = max(0.5, (float(f_age) - 25.0) / 15.0) if np.isfinite(f_age) else 1.0
                            prev1_follower_weakness = gap * age_mult
                        break

        for place, previous in enumerate(prefix):
            if self.lines is not None:
                same_line = np.array(
                    [float(self.lines[i] == self.lines[previous]) for i in options],
                    dtype=np.float32,
                )
                pos_diff = data[:, pos_idx] - self.static[previous, pos_idx]
                conditioned[:, 1 + place] = same_line
                conditioned[:, 3 + place] = pos_diff
                if place == 0:
                    is_direct_f = ((same_line == 1.0) & (pos_diff == 1.0)).astype(np.float32)
                    conditioned[:, 11] = is_direct_f
                    conditioned[:, 12] = ((same_line == 1.0) & (pos_diff == -1.0)).astype(np.float32)
                    conditioned[:, 13] = (
                        (same_line == 0.0) & (data[:, pos_idx] == 1.0)
                    ).astype(np.float32)
                    # Feature 18: follower_chigire_risk (direct follower pts gap x age)
                    pts_gap = np.maximum(0.0, self.static[previous, pts_idx] - data[:, pts_idx])
                    age_factor = np.where(
                        np.isfinite(data[:, age_idx]),
                        np.maximum(0.0, data[:, age_idx] - 30.0) / 10.0,
                        1.0,
                    )
                    conditioned[:, 18] = np.where(is_direct_f == 1.0, pts_gap * age_factor, 0.0).astype(np.float32)
                    # Feature 19: follower_agari_gap_risk (direct follower slower agari vs leader)
                    ag_gap = np.maximum(0.0, data[:, agari_idx] - self.static[previous, agari_idx])
                    conditioned[:, 19] = np.where(is_direct_f == 1.0, ag_gap, 0.0).astype(np.float32)
                    # Feature 21: other_line_when_follower_weak (other-line stalker opportunity)
                    if np.isfinite(prev1_follower_weakness):
                        conditioned[:, 21] = np.where(same_line == 0.0, prev1_follower_weakness, 0.0).astype(np.float32)
                    # Feature 23: other_line_win_x_switch_ability (when another line won 1st, can this follower switch & survive?)
                    sink_idx = BASE.index('hist_leader_sink_top3_rate')
                    is_other_follower = ((same_line == 0.0) & (data[:, pos_idx] >= 2.0)).astype(np.float32)
                    conditioned[:, 23] = np.where(
                        is_other_follower == 1.0,
                        data[:, sink_idx],
                        0.0,
                    ).astype(np.float32)
                    # Feature 24: zubuzubu_2nd_boost (1st=bante pos2, 2nd=3rd-in-line pos3 of same line on long straight / 500m bank)
                    straight_idx = BASE.index('bank_straight_m')
                    long_bank_idx = BASE.index('is_long_bank')
                    is_bante_1st = (self.static[previous, pos_idx] == 2.0)
                    if is_bante_1st:
                        is_3rd_same = ((same_line == 1.0) & (data[:, pos_idx] == 3.0)).astype(np.float32)
                        s_m = np.where(np.isfinite(data[:, straight_idx]), data[:, straight_idx] / 50.0, 1.0)
                        lb = np.where(np.isfinite(data[:, long_bank_idx]), data[:, long_bank_idx], 0.0)
                        conditioned[:, 24] = np.where(is_3rd_same == 1.0, s_m + 0.35 * lb, 0.0).astype(np.float32)
                    else:
                        conditioned[:, 24] = 0.0
                    # Feature 27: third_win_to_same_line_2nd (1st=3rd-in-line breakthrough -> same-line bante/leader 2nd)
                    if self.static[previous, pos_idx] == 3.0:
                        is_same_bante = (same_line == 1.0) & (data[:, pos_idx] == 2.0)
                        is_same_leader = (same_line == 1.0) & (data[:, pos_idx] == 1.0)
                        conditioned[:, 27] = np.where(is_same_bante, 1.0, np.where(is_same_leader, 0.6, 0.0)).astype(np.float32)
                    else:
                        conditioned[:, 27] = 0.0
            conditioned[:, 5 + place] = data[:, pts_idx] - self.static[previous, pts_idx]
            conditioned[:, 7 + place] = self.static[previous, style_idx]
            conditioned[:, 9 + place] = self.static[previous, pos_idx]
            if place == 0:
                # Stage 2/3 conditional history & pair-synergy vs 1st-place rider
                conditioned[:, 15] = data[:, form_idx] - self.static[previous, form_idx]
                conditioned[:, 16] = data[:, agari_idx] - self.static[previous, agari_idx]
                conditioned[:, 17] = self.pair_coop[list(options), previous]
                # Feature 26: contested_other_leader_2nd_boost (in 競り races, rival jiriki riders thrive for 2nd over tangled markers)
                contested_idx = BASE.index('line_contested')
                if np.isfinite(self.static[previous, contested_idx]) and self.static[previous, contested_idx] == 1.0:
                    cand_styles = data[:, style_idx]
                    is_jiriki = (cand_styles == 0.0) | (cand_styles == 1.0) | (cand_styles == 4.0)
                    is_mark = (cand_styles == 2.0) | (cand_styles == 3.0)
                    conditioned[:, 26] = np.where(is_jiriki, 1.0, np.where(is_mark, -1.0, 0.0)).astype(np.float32)
                else:
                    conditioned[:, 26] = 0.0
        if len(prefix) == 2 and self.lines is not None:
            is_sweep = ((conditioned[:, 1] == 1.0) & (conditioned[:, 2] == 1.0)).astype(np.float32)
            conditioned[:, 14] = is_sweep
            # Feature 20: third_in_line_detach_risk (3rd in same line when leader is much stronger / older 3rd rider)
            p0 = prefix[0]
            p1 = prefix[1]
            pts_gap3 = np.maximum(0.0, self.static[p0, pts_idx] - data[:, pts_idx])
            age_f3 = np.where(
                np.isfinite(data[:, age_idx]),
                np.maximum(0.5, (data[:, age_idx] - 25.0) / 15.0),
                1.0,
            )
            # Makuri/Allround winner makes 3rd-in-line detachment more likely than steady Nige
            p0_style = self.static[p0, style_idx]
            makuri_mult = 1.5 if p0_style in (1.0, 4.0) else 0.8
            conditioned[:, 20] = np.where(is_sweep == 1.0, pts_gap3 * age_f3 * makuri_mult, 0.0).astype(np.float32)
            # Feature 22: prev1_makuri_x_third_in_line (historical makuri win rate of 1st-place rider when 3rd is in same line)
            mak_idx = BASE.index('hist_win_makuri_rate')
            p0_mak = self.static[p0, mak_idx]
            if np.isfinite(p0_mak):
                conditioned[:, 22] = np.where(is_sweep == 1.0, p0_mak, 0.0).astype(np.float32)
            # Feature 25: leader_fade_to_third_boost (exact ズブズブ: 1st=pos2 bante, 2nd=pos3 3rd-in-line, 3rd=pos1 leader)
            straight_idx = BASE.index('bank_straight_m')
            long_bank_idx = BASE.index('is_long_bank')
            if (
                self.lines[p0] == self.lines[p1]
                and self.static[p0, pos_idx] == 2.0
                and self.static[p1, pos_idx] == 3.0
            ):
                is_fading_leader = ((is_sweep == 1.0) & (data[:, pos_idx] == 1.0)).astype(np.float32)
                s_m = np.where(np.isfinite(data[:, straight_idx]), data[:, straight_idx] / 50.0, 1.0)
                lb = np.where(np.isfinite(data[:, long_bank_idx]), data[:, long_bank_idx], 0.0)
                conditioned[:, 25] = np.where(is_fading_leader == 1.0, s_m * (1.0 + 0.5 * lb), 0.0).astype(np.float32)
            else:
                conditioned[:, 25] = 0.0

        # v3.6 Solo-chain feature (Feature 28: solo_chain_in_chaos)
        if len(prefix) >= 1 and self.lines is not None:
            solo_idx = BASE.index('is_solo')
            nige_ld_idx = BASE.index('nige_leader_count')
            nige_ld = float(self.static[prefix[0], nige_ld_idx]) if np.isfinite(self.static[prefix[0], nige_ld_idx]) else 1.0
            chaos_m = 1.0 + 0.4 * max(0.0, nige_ld - 1.0)
            cand_solo = (data[:, solo_idx] == 1.0)
            cand_pos = data[:, pos_idx]
            p0 = prefix[0]
            p0_solo = bool(self.static[p0, solo_idx] == 1.0)

            if len(prefix) == 1:
                if p0_solo:
                    conditioned[:, 28] = np.where(
                        cand_solo, 1.5 * chaos_m,
                        np.where(cand_pos == 1.0, 1.0, np.where(cand_pos == 2.0, 0.8, 0.0)),
                    ).astype(np.float32)
                else:
                    conditioned[:, 28] = np.where(cand_solo, 1.0 * chaos_m, 0.0).astype(np.float32)
            elif len(prefix) == 2:
                p1 = prefix[1]
                p1_solo = bool(self.static[p1, solo_idx] == 1.0)
                solo_top2 = int(p0_solo) + int(p1_solo)
                if solo_top2 == 2:
                    conditioned[:, 28] = np.where(
                        (~cand_solo) & (cand_pos == 2.0), 1.2 * chaos_m,
                        np.where((~cand_solo) & (cand_pos == 1.0), 1.0 * chaos_m, np.where(cand_solo, 0.7 * chaos_m, 0.0)),
                    ).astype(np.float32)
                elif solo_top2 == 1:
                    same_with_line_rider = (conditioned[:, 2] == 1.0) if p0_solo else (conditioned[:, 1] == 1.0)
                    conditioned[:, 28] = np.where(
                        same_with_line_rider, 1.4,
                        np.where(cand_solo, 0.9 * chaos_m, 0.4),
                    ).astype(np.float32)
                else:
                    conditioned[:, 28] = np.where(cand_solo, 0.8 * chaos_m, 0.0).astype(np.float32)

        # v3.7 Direct H2H vs 1st-place rider (Feature 29) & bante-win x leader B-hold (Feature 30)
        if len(prefix) >= 1:
            p0 = prefix[0]
            if self.h2h is not None:
                conditioned[:, 29] = self.h2h[list(options), p0]
            if self.lines is not None and self.static[p0, pos_idx] == 2.0:
                b_hold_idx = BASE.index('hist_b_hold_top3_rate')
                is_same_leader = (conditioned[:, 1] == 1.0) & (data[:, pos_idx] == 1.0)
                conditioned[:, 30] = np.where(is_same_leader, data[:, b_hold_idx], 0.0).astype(np.float32)
            else:
                conditioned[:, 30] = 0.0

        return options, np.column_stack((data, conditioned))


def parse_kdreams_line_predictions(
    line_predictions: list[Any] | tuple[Any, ...] | None,
    cars: list[int] | tuple[int, ...],
    *,
    is_girls: bool = False,
) -> tuple[list[list[int]] | None, bool]:
    """Parse ``kdreams`` ``line_predictions`` rows into ``(line_groups, line_contested)``.

    Always detects contested ('競り') markers and returns ``(None, True)`` so live
    pipelines never mistake a contested-bante race for a peaceful multi-car line.
    """
    cars_sorted = sorted(int(c) for c in cars)
    if not line_predictions:
        return ([[c] for c in cars_sorted], False) if is_girls else (None, False)

    parsed_rows: list[tuple[int, int, int, str]] = []
    for row in line_predictions:
        if isinstance(row, dict):
            lno = int(row.get('line_no') or 0)
            pos = int(row.get('position_in_line') or 0)
            car = int(row.get('kumiban') or row.get('car') or 0)
            role = str(row.get('role') or '')
        else:
            # Standard kdreams/DB tuple: (ymd, vcode, vname, rno, line_no, pos, line_size, kumiban, role, ...)
            lno = int(row[4])
            pos = int(row[5])
            car = int(row[7])
            role = str(row[8] or '') if len(row) > 8 else ''
        parsed_rows.append((lno, pos, car, role))

    if any('競' in role for _, _, _, role in parsed_rows):
        return None, True

    by_line: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for lno, pos, car, _ in parsed_rows:
        if lno <= 0 or car <= 0:
            return None, False
        by_line[lno].append((pos, car))

    groups = [[car for _, car in sorted(members)] for _, members in sorted(by_line.items())]
    if sorted(c for g in groups for c in g) != cars_sorted:
        return None, False
    return groups, False


def context(race: dict[str, Any], *, venue_geometry=None) -> ContextV3:
    """Translate v3 enriched card (odds-free) into ContextV3 feature matrix."""
    # Reject any odds field to guarantee strict odds independence
    if 'odds' in race or 'odds_map' in race or 'market_probs' in race:
        raise ValueError('LEARNED_ORDER_V3_ODDS_FORBIDDEN')

    # Strip v3-only keys before passing to v2.context so v2 contract stays strict
    v2_riders = []
    hist_by_car: dict[int, dict[str, float]] = {}
    for r in race['riders']:
        r_copy = {k: val for k, val in r.items() if k != 'history_features'}
        v2_riders.append(r_copy)
        hist_by_car[int(r['car'])] = dict(r.get('history_features') or {})

    v2_card = {
        k: val for k, val in race.items()
        if k not in ('pair_coop_matrix', 'h2h_matrix')
    }
    v2_card['riders'] = v2_riders
    base_ctx = v2.context(v2_card, venue_geometry=venue_geometry)

    n = len(base_ctx.cars)
    hist_mat = np.full((n, len(HISTORY_NUMERIC)), np.nan, dtype=np.float32)
    for idx, car in enumerate(base_ctx.cars):
        hf = hist_by_car.get(car, {})
        for j, col in enumerate(HISTORY_NUMERIC):
            val = hf.get(col)
            if val is not None and type(val) in (int, float) and isfinite(float(val)):
                hist_mat[idx, j] = float(val)

    # Compute third_tsukinuke_potential (3rd-in-line breakthrough on long straight / faster closing kick vs bante)
    tsuk_j = HISTORY_NUMERIC.index('third_tsukinuke_potential')
    ag_j = HISTORY_NUMERIC.index('hist_recent5_agari_mean')
    sashi_j = HISTORY_NUMERIC.index('hist_win_sashi_rate')
    pos_b = v2.BASE.index('line_role')
    straight_b = v2.BASE.index('bank_straight_m')
    long_b = v2.BASE.index('is_long_bank')
    hist_mat[:, tsuk_j] = 0.0
    if base_ctx.lines is not None:
        for i in range(n):
            if base_ctx.static[i, pos_b] == 3.0:
                line_id = base_ctx.lines[i]
                my_ag = float(hist_mat[i, ag_j]) if np.isfinite(hist_mat[i, ag_j]) else NAN
                my_sashi = float(hist_mat[i, sashi_j]) if np.isfinite(hist_mat[i, sashi_j]) else 0.25
                bante_ag = NAN
                for j in range(n):
                    if base_ctx.lines[j] == line_id and base_ctx.static[j, pos_b] == 2.0:
                        if np.isfinite(hist_mat[j, ag_j]):
                            bante_ag = float(hist_mat[j, ag_j])
                        break
                ag_edge = max(0.0, bante_ag - my_ag) if (isfinite(bante_ag) and isfinite(my_ag)) else 0.0
                s_val = float(base_ctx.static[i, straight_b]) if np.isfinite(base_ctx.static[i, straight_b]) else 50.0
                lb_val = float(base_ctx.static[i, long_b]) if np.isfinite(base_ctx.static[i, long_b]) else 0.0
                straight_scale = (s_val / 50.0) * (1.0 + 0.35 * lb_val)
                hist_mat[i, tsuk_j] = float((0.3 + ag_edge + my_sashi) * straight_scale)

    pair_mat = np.full((n, n), np.nan, dtype=np.float32)
    raw_pairs = race.get('pair_coop_matrix') or {}
    car_to_idx = {car: i for i, car in enumerate(base_ctx.cars)}
    for k_str, val in raw_pairs.items():
        parts = str(k_str).split('-')
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            c1, c2 = int(parts[0]), int(parts[1])
            if c1 in car_to_idx and c2 in car_to_idx and isfinite(float(val)):
                pair_mat[car_to_idx[c1], car_to_idx[c2]] = float(val)

    h2h_mat = np.full((n, n), np.nan, dtype=np.float32)
    raw_h2h = race.get('h2h_matrix') or {}
    for k_str, val in raw_h2h.items():
        parts = str(k_str).split('-')
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            c1, c2 = int(parts[0]), int(parts[1])
            if c1 in car_to_idx and c2 in car_to_idx and isfinite(float(val)):
                h2h_mat[car_to_idx[c1], car_to_idx[c2]] = float(val)

    static_v3 = np.column_stack((base_ctx.static, hist_mat))
    return ContextV3(
        race_id=base_ctx.race_id,
        cars=base_ctx.cars,
        static=static_v3,
        lines=base_ctx.lines,
        pair_coop=pair_mat,
        h2h=h2h_mat,
        meta=dict(base_ctx.meta),
    )


def fit(
    examples,
    *,
    num_rounds=NUM_ROUNDS,
    learning_rate=0.05,
    num_leaves=31,
    min_data_in_leaf=160,
    feature_fraction=0.80,
    l2=8.0,
    threads=2,
):
    """Fit conditional LightGBM order booster on v3 feature matrix (identical objective to v2)."""
    rows, targets, offsets = [], [], [0]
    for ctx, winners in examples:
        place_of = {car: i for i, car in enumerate(ctx.cars)}
        # Accept either a single (c1, c2, c3) tuple or a collection of winning triples (ties)
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        for finish in finish_list:
            if not all(c in place_of for c in finish[:3]):
                continue
            chosen = []
            for winner in finish[:3]:
                options, matrix = ctx.choices(tuple(chosen))
                target = options.index(place_of[winner])
                rows.append(matrix)
                targets.append(target)
                offsets.append(offsets[-1] + len(options))
                chosen.append(place_of[winner])
    x = np.vstack(rows)
    y = np.asarray(targets, dtype=np.int32)
    off = np.asarray(offsets, dtype=np.int32)

    def objective(preds, _data):
        probs = v2.group_softmax(preds, off)
        grad = probs.copy()
        grad[off[:-1] + y] -= 1.0
        hess = np.maximum(probs * (1.0 - probs), 1e-6)
        return grad, hess

    dataset = lgb.Dataset(
        x,
        label=np.zeros(len(x), dtype=np.float32),
        feature_name=list(FEATURES),
        categorical_feature=[FEATURES.index(name) for name in CATEGORICAL],
        free_raw_data=False,
    )
    params = {
        'objective': objective,
        'boosting_type': 'gbdt',
        'learning_rate': learning_rate,
        'num_leaves': num_leaves,
        'min_data_in_leaf': min_data_in_leaf,
        'feature_fraction': feature_fraction,
        'feature_fraction_seed': 20261209,
        'lambda_l2': l2,
        'deterministic': True,
        'force_row_wise': True,
        'num_threads': threads,
        'seed': 20261209,
        'verbose': -1,
    }
    booster = lgb.train(params, dataset, num_boost_round=num_rounds)
    tree_text = booster.model_to_string()
    manifest = {
        'schema': SCHEMA,
        'model_id': MODEL_ID,
        'features': list(FEATURES),
        'categorical': list(CATEGORICAL),
        'num_rounds': num_rounds,
        'learning_rate': learning_rate,
        'num_leaves': num_leaves,
        'min_data_in_leaf': min_data_in_leaf,
        'feature_fraction': feature_fraction,
        'l2': l2,
        'tree_sha256': hashlib.sha256(tree_text.encode('utf-8')).hexdigest(),
        'training_races': len(examples),
        'training_groups': len(targets),
    }
    return booster, manifest, tree_text


def load_frozen(manifest, tree_text):
    if manifest.get('schema') != SCHEMA or manifest.get('model_id') != MODEL_ID:
        raise ValueError('LEARNED_ORDER_V3_MANIFEST_SCHEMA')
    if list(manifest.get('features', [])) != list(FEATURES):
        raise ValueError('LEARNED_ORDER_V3_MANIFEST_FEATURES')
    if hashlib.sha256(tree_text.encode('utf-8')).hexdigest() != manifest.get('tree_sha256'):
        raise ValueError('LEARNED_ORDER_V3_TREE_SHA')
    return lgb.Booster(model_str=tree_text)


def bases(trained, contexts, *, batch_size=64, threads=2):
    return v2.bases(trained, contexts, batch_size=batch_size, threads=threads)


def predict(trained, contexts, *, temperature=1.0, threads=2):
    return v2.predict(trained, contexts, temperature=temperature, threads=threads)


def calibrate_temperature(trained, examples, *, bounds=TEMPERATURE_BOUNDS, threads=2):
    return v2.calibrate_temperature(trained, examples, bounds=bounds, threads=threads)


def race_regime(ctx: ContextV3) -> str:
    """Classify a race into physically distinct Keirin regimes: GIRLS, CHALLENGE, or AS_CLASS."""
    comp = str(ctx.meta.get('competition') or '').upper()
    if comp == 'GIRLS':
        return 'GIRLS'
    stage = str(ctx.meta.get('round_stage') or '')
    if 'チャレンジ' in stage or 'CHALLENGE' in stage.upper():
        return 'CHALLENGE'
    # Also detect A3 challenge races from rider_class column if present
    rc_idx = BASE.index('rider_class')
    a3_code = float(v2.RIDER_CLASS.index('A3')) if 'A3' in v2.RIDER_CLASS else -1.0
    if a3_code >= 0.0 and np.all(ctx.static[:, rc_idx] == a3_code):
        return 'CHALLENGE'
    return 'AS_CLASS'


def fit_specialized_ensemble(
    train_examples,
    cal_examples,
    *,
    num_rounds=NUM_ROUNDS,
    learning_rate=0.04,
    l2=5.0,
    feature_fraction=0.85,
    min_data_in_leaf=160,
    threads=4,
):
    """Train global v3 booster + regime-specialized boosters (GIRLS / CHALLENGE / AS_CLASS).

    Each regime blends ``w * log(p_regime) + (1 - w) * log(p_global)`` with ``w`` tuned
    strictly on ``cal_examples`` (zero leakage, 100% odds-independent).
    """
    global_booster, global_manifest, _ = fit(
        train_examples,
        num_rounds=num_rounds,
        learning_rate=learning_rate,
        l2=l2,
        feature_fraction=feature_fraction,
        min_data_in_leaf=min_data_in_leaf,
        threads=threads,
    )
    cal_g = calibrate_temperature(global_booster, cal_examples, threads=threads)
    global_temp = float(cal_g['temperature'] if isinstance(cal_g, dict) else cal_g)

    by_regime_train: dict[str, list] = defaultdict(list)
    by_regime_cal: dict[str, list] = defaultdict(list)
    for ex in train_examples:
        by_regime_train[race_regime(ex[0])].append(ex)
    for ex in cal_examples:
        by_regime_cal[race_regime(ex[0])].append(ex)

    regime_models = {}
    regime_leaf = {'GIRLS': 60, 'CHALLENGE': 80, 'AS_CLASS': 140}
    for reg, tr_sub in by_regime_train.items():
        if len(tr_sub) < 300:
            continue
        b_reg, _, _ = fit(
            tr_sub,
            num_rounds=num_rounds,
            learning_rate=learning_rate,
            l2=l2 + 3.0,
            feature_fraction=feature_fraction,
            min_data_in_leaf=regime_leaf.get(reg, 100),
            threads=threads,
        )
        cal_sub = by_regime_cal.get(reg) or cal_examples
        c_reg = calibrate_temperature(b_reg, cal_sub, threads=threads)
        t_reg = float(c_reg['temperature'] if isinstance(c_reg, dict) else c_reg)

        # Tune blend weight w in [0.0, 1.0] on calibration slice to minimize trifecta log-loss
        g_preds = list(predict(global_booster, [ex[0] for ex in cal_sub], temperature=global_temp, threads=threads))
        r_preds = list(predict(b_reg, [ex[0] for ex in cal_sub], temperature=t_reg, threads=threads))
        best_w, best_ll = 0.0, float('inf')
        for w_int in range(0, 11):
            w = w_int / 10.0
            ll = 0.0
            cnt = 0
            for (_, winners), jg, jr in zip(cal_sub, g_preds, r_preds, strict=True):
                lg_m = jg.trifectas()
                lr_m = jr.trifectas()
                # Log-linear blend
                raw = {t: (max(1e-15, lg_m[t]) ** (1.0 - w)) * (max(1e-15, lr_m[t]) ** w) for t in lg_m}
                z = sum(raw.values())
                win_p = sum(raw.get(t, 0.0) for t in winners) / z if z > 0 else 1e-15
                ll += -float(np.log(max(1e-15, win_p)))
                cnt += 1
            if cnt and ll / cnt < best_ll:
                best_ll = ll / cnt
                best_w = w
        regime_models[reg] = {'booster': b_reg, 'temperature': t_reg, 'blend_weight': best_w}

    return {
        'global_booster': global_booster,
        'global_temperature': global_temp,
        'global_manifest': global_manifest,
        'regimes': regime_models,
    }


def predict_specialized(ensemble: dict[str, Any], contexts: list[ContextV3], *, threads: int = 4) -> list[JointFinish]:
    """Predict blended log-linear JointFinish distributions using global + regime-specialized v3 boosters."""
    g_preds = list(predict(ensemble['global_booster'], contexts, temperature=ensemble['global_temperature'], threads=threads))
    reg_groups: dict[str, list[int]] = defaultdict(list)
    for i, ctx in enumerate(contexts):
        reg = race_regime(ctx)
        if reg in ensemble['regimes'] and ensemble['regimes'][reg]['blend_weight'] > 0.0:
            reg_groups[reg].append(i)

    out = list(g_preds)
    for reg, idxs in reg_groups.items():
        rm = ensemble['regimes'][reg]
        w = rm['blend_weight']
        r_preds = list(predict(rm['booster'], [contexts[i] for i in idxs], temperature=rm['temperature'], threads=threads))
        for i, jr in zip(idxs, r_preds, strict=True):
            jg = g_preds[i]
            lg_m = jg.trifectas()
            lr_m = jr.trifectas()
            raw = {t: (max(1e-15, lg_m[t]) ** (1.0 - w)) * (max(1e-15, lr_m[t]) ** w) for t in lg_m}
            z = sum(raw.values())
            blended = {t: v / z for t, v in raw.items()}
            out[i] = JointFinish(contexts[i].cars, blended, tail=(0.0, 0.0))
    return out


def classify_follower_resilience_ja(history_features: dict[str, float]) -> str:
    """Classify a follower into a Japanese tactical tag: 自力切替型 / 標準マーク型 / 前依存・共倒れ注意."""
    sink_top3 = history_features.get('hist_leader_sink_top3_rate')
    sink_log = history_features.get('hist_leader_sink_samples_log', 0.0)
    if sink_top3 is None or not isfinite(float(sink_top3)) or float(sink_log or 0.0) < log1p(2):
        return 'データ蓄積中'
    val = float(sink_top3)
    if val >= 0.42:
        return f'自力切替型（前沈み時3着内{val*100:.0f}%）'
    if val <= 0.18:
        return f'前依存・共倒れ注意（前沈み時3着内{val*100:.0f}%）'
    return f'標準マーク型（前沈み時3着内{val*100:.0f}%）'


