"""Keirin v4.0 Pace-Clash Order Model, Direct Top-2/3 Inclusion Stacking & 25-Feature ML Upset Classifier.

100% odds-independent. Leaves ``keirin_learned_order`` (v1), ``v2``, and ``v3`` untouched while
building three tightly integrated, strictly leak-free upgrades:

  1. ``v4.0`` Order Booster (+9 pace-clash / favorite-vulnerability / meeting-overperform features
     on top of v3.9's 121 features = 130 features total).
  2. Direct ``Top-2`` & ``Top-3`` Inclusion LightGBM Models + Regime-Aware 3-Model Stacking
     (``v4.0`` + ``DT-R1`` + Direct ``Top-2/Top-3`` inclusion) producing calibrated Trifecta,
     Trio (3連複), Exacta (2車単), and Quinella (2車複) distributions.
  3. 25-Feature ML Upset Classifier predicting calibrated ``P(payout >= 3,000円)`` and
     ``P(payout >= 10,000円)`` plus Japanese upset archetype classification
     (先行共倒れ型 / 本命失速型 / 混戦・ヒモ荒れ型).
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from itertools import permutations
from math import isfinite, log
from typing import Any

import lightgbm as lgb
import numpy as np
from scipy.optimize import minimize, minimize_scalar

from . import keirin_learned_order_v2 as v2
from . import keirin_learned_order_v3 as v3
from .keirin_joint_finish import JointFinish

SCHEMA = 'RACE_AI_KEIRIN_V4_UPSET_ENSEMBLE'
NAN = float('nan')
EPS = 1e-12

V4_EXTRA_NUMERIC = (
    'race_leader_b_clash',
    'race_leader_b_ratio',
    'is_pace_war_victim',
    'is_pace_war_beneficiary',
    'race_pts_gap_1_to_3',
    'race_pts_gap_1_to_5',
    'race_fav_vulnerability',
    'my_fav_shock_benefit',
    'rider_meeting_overperform',
)

V42_EXTRA_NUMERIC = (
    'solo_nige_dominance',
    'race_3way_pace_clash',
    'bante_chigire_risk_me',
    'my_bante_chigire_risk',
    'third_chigire_risk_me',
    'bante_behind_clash_resilience',
)

V43_EXTRA_NUMERIC = (
    'days_since_last_race',
    'prev_race_incident',
    'crash_layoff_risk',
    'comeback_day2_flag',
    'pts_vs_class_avg',
    'hist_solo_top3_rate_active',
    'hist_bessen_top3_rate_active',
    'hist_himo_top23_rate',
)

V44_EXTRA_NUMERIC = (
    'meet_prev_runs',
    'meet_last_rank',
    'meet_best_rank',
    'meet_last_agari_delta',
    'meet_prev_inc',
    'day_n_prior',
    'day_bank_nige_rate',
    'day_bank_sashi_rate',
    'day_bank_agari_delta',
    'day_bank_style_match',
)

BASE_V4 = v3.BASE + V4_EXTRA_NUMERIC
FEATURES_V4 = BASE_V4 + v3.CONDITIONAL
BASE_V42 = BASE_V4 + V42_EXTRA_NUMERIC
FEATURES_V42 = BASE_V42 + v3.CONDITIONAL
BASE_V43 = BASE_V42 + V43_EXTRA_NUMERIC
FEATURES_V43 = BASE_V43 + v3.CONDITIONAL
BASE_V44 = BASE_V42 + V44_EXTRA_NUMERIC
FEATURES_V44 = BASE_V44 + v3.CONDITIONAL
CATEGORICAL_V4 = v3.CATEGORICAL

UPSET_FEATURES = (
    'top1_prob',
    'top3_prob',
    'top6_prob',
    'top8_prob',
    'top12_prob',
    't8_minus_t6',
    't12_minus_t6',
    'trifecta_entropy',
    'win_entropy',
    'top1_win_prob',
    'top2_win_prob',
    'win_gap_1_to_2',
    'models_agreed',
    'kl_v4_dt',
    'js_v4_dt',
    'top3_win_overlap',
    'race_leader_b_clash',
    'race_leader_b_ratio',
    'race_fav_vulnerability',
    'race_pts_gap_1_to_3',
    'race_pts_gap_1_to_5',
    'pts_std',
    'field_size',
    'multi_lines',
    'solos',
    'max_line',
    'line_contested',
    'bank_straight_m',
    'is_girls',
)

STAGE2_EXTRA_FEATURES = (
    's2_is_direct_bante_of_p0',
    's2_is_direct_bante_x_straight',
    's2_is_leader_beaten_by_bante',
    's2_is_leader_beaten_x_b_hold',
    's2_is_3rd_behind_bante_win',
    's2_is_strongest_rival_leader',
    's2_pts_rank_remaining',
    's2_pts_gap_best_remaining',
    's2_pts_vs_remaining_mean',
    's2_top2_rate_vs_remaining',
    's2_agari_vs_remaining',
    's2_h2h_vs_remaining_mean',
)

FEATURES_V4_STAGE2 = FEATURES_V4 + STAGE2_EXTRA_FEATURES
FEATURES_V42_STAGE2 = FEATURES_V42 + STAGE2_EXTRA_FEATURES
FEATURES_V43_STAGE2 = FEATURES_V43 + STAGE2_EXTRA_FEATURES
FEATURES_V44_STAGE2 = FEATURES_V44 + STAGE2_EXTRA_FEATURES

STAGE3_EXTRA_FEATURES = (
    's3_is_12_same_line',
    's3_is_12_suji_pattern',
    's3_is_3rd_behind_12_suji',
    's3_is_3rd_behind_12_x_straight',
    's3_is_fading_leader_3rd',
    's3_is_strongest_rival_leader',
    's3_is_direct_follower_of_p1',
    's3_is_direct_follower_of_p0_cross',
    's3_pts_rank_remaining',
    's3_pts_gap_best_remaining',
    's3_pts_vs_remaining_mean',
    's3_top3_rate_vs_remaining',
    's3_agari_vs_remaining',
    's3_h2h_vs_remaining_mean',
    's3_pair_coop_with_p1',
    's3_h2h_vs_p1',
)

FEATURES_V4_STAGE3 = FEATURES_V4 + STAGE3_EXTRA_FEATURES
FEATURES_V42_STAGE3 = FEATURES_V42 + STAGE3_EXTRA_FEATURES
FEATURES_V43_STAGE3 = FEATURES_V43 + STAGE3_EXTRA_FEATURES
FEATURES_V44_STAGE3 = FEATURES_V44 + STAGE3_EXTRA_FEATURES

_IDX_PTS = BASE_V4.index('points')
_IDX_TOP2 = BASE_V4.index('top2_rate')
_IDX_H_TOP2 = BASE_V4.index('hist_recent5_top2_rate')
_IDX_TOP3 = BASE_V4.index('top3_rate')
_IDX_H_TOP3 = BASE_V4.index('hist_recent5_top3_rate')
_IDX_H_AGARI = BASE_V4.index('hist_recent5_agari_mean')
_IDX_B_HOLD = BASE_V4.index('hist_b_hold_top3_rate')
_IDX_SINK_T3 = BASE_V4.index('hist_leader_sink_top3_rate')
_IDX_ROLE = BASE_V4.index('line_role')
_IDX_SOLO = BASE_V4.index('is_solo')
_IDX_STRAIGHT = BASE_V4.index('bank_straight_m')


@dataclass(frozen=True)
class ContextV4:
    """v4.0 race context extending ContextV3 with 9 pace-clash & vulnerability static features."""
    race_id: str
    cars: tuple[int, ...]
    static: np.ndarray  # (n_cars, len(BASE_V4))
    lines: tuple[int, ...] | None
    pair_coop: np.ndarray
    h2h: np.ndarray | None = None
    meta: dict = field(default_factory=dict)
    race_signals: dict[str, float] = field(default_factory=dict)

    def choices(self, prefix: tuple[int, ...]):
        # Delegate conditional columns to a lightweight ContextV3 view over the first len(v3.BASE) cols,
        # then stitch back the full BASE_V4 static matrix so all conditional logic stays 100% consistent.
        v3_view = v3.ContextV3(
            race_id=self.race_id,
            cars=self.cars,
            static=self.static[:, :len(v3.BASE)],
            lines=self.lines,
            pair_coop=self.pair_coop,
            h2h=self.h2h,
            meta=self.meta,
        )
        options, v3_mat = v3_view.choices(prefix)
        cond_cols = v3_mat[:, len(v3.BASE):]
        extra_cols = self.static[list(options), len(v3.BASE):]
        return options, np.column_stack((v3_mat[:, :len(v3.BASE)], extra_cols, cond_cols))


def _norm_v43_name(name: str | None) -> str:
    return ''.join(str(name or '').split())


class V43RiderProfileIndex:
    """Strictly leak-free chronological O(log N) rider index for v4.3 features."""

    def __init__(
        self,
        riders: dict[str, dict[str, list[int]]],
        class_avg_pts: dict[str, float],
    ) -> None:
        self.riders = riders
        self.class_avg_pts = class_avg_pts

    @classmethod
    def build_from_archives(cls, archive_paths) -> 'V43RiderProfileIndex':
        from datetime import date
        import sqlite3

        rows_by_race: dict[tuple[str, str, int], list[tuple[int, str, str, float | None, str, int, int, int | None, int | None]]] = defaultdict(list)
        seen_keys: set[tuple[str, str, int, int]] = set()
        cls_sum: dict[str, float] = defaultdict(float)
        cls_cnt: dict[str, int] = defaultdict(int)

        for p in archive_paths:
            if not p:
                continue
            p_str = str(p)
            try:
                conn = sqlite3.connect(p_str)
                q = (
                    "SELECT e.race_date, e.venue_code, e.rno, e.kumiban, e.racer_name, "
                    "e.racer_class, e.keisoku_tokuten, r.rank, r.is_incident, "
                    "ra.is_girls, lp.line_no, lp.line_size "
                    "FROM entries e "
                    "JOIN results r ON e.race_date=r.race_date AND e.venue_code=r.venue_code AND e.rno=r.rno AND e.kumiban=r.kumiban "
                    "LEFT JOIN races ra ON e.race_date=ra.race_date AND e.venue_code=ra.venue_code AND e.rno=ra.rno "
                    "LEFT JOIN line_predictions lp ON e.race_date=lp.race_date AND e.venue_code=lp.venue_code AND e.rno=lp.rno AND e.kumiban=lp.kumiban "
                    "WHERE e.racer_name IS NOT NULL AND e.racer_name != ''"
                )
                for row in conn.execute(q):
                    rdate, vcode, rno, kumi, rname, rcls, pts, rnk, inc, is_g, lno, lsize = row
                    key = (str(rdate), str(vcode), int(rno), int(kumi))
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    nkey = _norm_v43_name(rname)
                    if not nkey:
                        continue
                    rcls_s = str(rcls or '').strip()
                    pts_f = float(pts) if pts is not None else None
                    if rcls_s and pts_f is not None and pts_f > 30.0:
                        cls_sum[rcls_s] += pts_f
                        cls_cnt[rcls_s] += 1
                    rows_by_race[(str(rdate), str(vcode), int(rno))].append((
                        int(kumi), nkey, rcls_s, pts_f, str(rnk or '').strip(),
                        int(inc or 0), int(is_g or 0),
                        (int(lno) if lno is not None else None),
                        (int(lsize) if lsize is not None else None),
                    ))
                conn.close()
            except Exception:
                continue

        class_avg_pts = {k: (cls_sum[k] / cls_cnt[k]) for k in cls_cnt if cls_cnt[k] >= 20}

        # Collect per-rider chronological events
        ev_by_rider: dict[str, list[tuple[int, int, int, int, int, int, int, int]]] = defaultdict(list)
        ord_cache: dict[str, int] = {}

        def _to_ord(ymd: str) -> int:
            o = ord_cache.get(ymd)
            if o is None:
                o = date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8])).toordinal()
                ord_cache[ymd] = o
            return o

        for (rdate, _vc, rno), rlist in sorted(rows_by_race.items()):
            if len(rlist) < 4 or len(rdate) != 8 or not rdate.isdigit():
                continue
            d_ord = _to_ord(rdate)
            pts_vals = sorted([x[3] if x[3] is not None else -1.0 for x in rlist], reverse=True)
            r3_th = pts_vals[2] if len(pts_vals) >= 3 else -1.0
            r4_th = pts_vals[3] if len(pts_vals) >= 4 else -1.0
            fav_line = max(rlist, key=lambda x: x[3] if x[3] is not None else -1.0)[7]

            for _kumi, nkey, rcls_s, pts_f, rnk_s, inc, is_g, lno, lsize in rlist:
                try:
                    r_int = int(rnk_s)
                except Exception:
                    r_int = 99
                is_inc = 1 if (inc == 1 or rnk_s in ('落', '棄', '失', '欠', '故', '妨') or r_int == 99) else 0
                w3 = 1 if r_int <= 3 else 0
                w23 = 1 if r_int in (2, 3) else 0
                is_mens = (is_g == 0) and (not rcls_s.startswith('L'))
                s_n = 1 if (is_mens and lsize == 1) else 0
                s_w3 = w3 if s_n else 0
                b_n = 1 if (is_mens and lno is not None and fav_line is not None and lno != fav_line and (lsize or 0) >= 2 and pts_f is not None and r3_th > 0 and pts_f <= r3_th) else 0
                b_w3 = w3 if b_n else 0
                h_n = 1 if (pts_f is not None and r4_th > 0 and pts_f <= r4_th) else 0
                h_w23 = w23 if h_n else 0
                ev_by_rider[nkey].append((d_ord, rno, is_inc, s_n, s_w3, b_n, b_w3, h_n, h_w23))

        riders: dict[str, dict[str, list[int]]] = {}
        for nkey, evs in ev_by_rider.items():
            evs.sort(key=lambda x: (x[0], x[1]))
            ords: list[int] = []
            incs: list[int] = []
            l1s: list[int] = []
            sn_c: list[int] = []
            sw_c: list[int] = []
            bn_c: list[int] = []
            bw_c: list[int] = []
            hn_c: list[int] = []
            hw_c: list[int] = []
            prev_o = -1
            csn = csw = cbn = cbw = chn = chw = 0
            for d_ord, _rno, is_inc, s_n, s_w3, b_n, b_w3, h_n, h_w23 in evs:
                l1 = 1 if (prev_o > 0 and (d_ord - prev_o) >= 36) else 0
                csn += s_n; csw += s_w3
                cbn += b_n; cbw += b_w3
                chn += h_n; chw += h_w23
                ords.append(d_ord)
                incs.append(is_inc)
                l1s.append(l1)
                sn_c.append(csn); sw_c.append(csw)
                bn_c.append(cbn); bw_c.append(cbw)
                hn_c.append(chn); hw_c.append(chw)
                prev_o = d_ord
            riders[nkey] = {
                'o': ords, 'inc': incs, 'l1': l1s,
                'sn': sn_c, 'sw': sw_c,
                'bn': bn_c, 'bw': bw_c,
                'hn': hn_c, 'hw': hw_c,
            }
        return cls(riders, class_avg_pts)

    def rider_features(
        self,
        rider_name: str | None,
        target_ymd: str,
        *,
        racer_class: str | None,
        points: float | None,
        is_solo_today: bool,
        is_bessen_today: bool,
    ) -> tuple[float, float, float, float, float, float, float, float]:
        from bisect import bisect_left
        from datetime import date

        nkey = _norm_v43_name(rider_name)
        rcls = str(racer_class or '').strip()
        c_avg = self.class_avg_pts.get(rcls)
        pts_vs_cls = float(points - c_avg) if (points is not None and isfinite(points) and c_avg is not None) else NAN

        rec = self.riders.get(nkey)
        if not rec or len(target_ymd) != 8 or not target_ymd.isdigit():
            return (NAN, 0.0, 0.0, 0.0, pts_vs_cls, 0.0, 0.0, 0.22)

        t_ord = date(int(target_ymd[:4]), int(target_ymd[4:6]), int(target_ymd[6:8])).toordinal()
        idx = bisect_left(rec['o'], t_ord)
        if idx <= 0:
            return (NAN, 0.0, 0.0, 0.0, pts_vs_cls, 0.0, 0.0, 0.22)

        k = idx - 1
        gap = max(1, min(180, t_ord - rec['o'][k]))
        prev_inc = float(rec['inc'][k])
        crash_layoff = float(prev_inc * min(1.0, gap / 45.0))
        day2 = 1.0 if (gap <= 3 and rec['l1'][k] == 1) else 0.0

        s_rate = (rec['sw'][k] + 4.0 * 0.28) / (rec['sn'][k] + 4.0)
        b_rate = (rec['bw'][k] + 5.0 * 0.30) / (rec['bn'][k] + 5.0)
        h_rate = (rec['hw'][k] + 6.0 * 0.22) / (rec['hn'][k] + 6.0)

        solo_active = float(s_rate - 0.28) if is_solo_today else 0.0
        bessen_active = float(b_rate - 0.30) if is_bessen_today else 0.0
        return (float(gap), prev_inc, crash_layoff, day2, pts_vs_cls, solo_active, bessen_active, float(h_rate))


class MeetAndDayBiasIndex:
    """Strictly leak-free index for v4.4:
    1) Current-meeting form (prior days in same meeting at same venue: rank, best rank, agari vs venue avg, incident)
    2) Same-day bank bias (prior races rno_prev < rno on same race_date & venue_code: kimarite & agari bias)
    """

    def __init__(
        self,
        rider_runs: dict[str, tuple[list[int], list[str], list[int | None], list[int], list[float]]],
        day_races: dict[tuple[str, str], list[tuple[int, int, float]]],
        venue_avg_agari: dict[str, float],
        global_avg_agari: float = 11.8,
    ) -> None:
        self.rider_runs = rider_runs
        self.day_races = day_races
        self.venue_avg_agari = venue_avg_agari
        self.global_avg_agari = global_avg_agari

    @classmethod
    def build_from_archives(cls, archive_paths, *, avg_cutoff_ymd: str = '20261031') -> 'MeetAndDayBiasIndex':
        from datetime import date
        from pathlib import Path
        import sqlite3

        def _ymd_ord(ymd: str) -> int:
            return date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8])).toordinal()

        v_sum: dict[str, float] = defaultdict(float)
        v_cnt: dict[str, int] = defaultdict(int)
        raw_results: dict[tuple[str, str, int, int], tuple[str, int | None, int, float | None]] = {}
        raw_kim: dict[tuple[str, str, int], str] = {}

        for p in archive_paths:
            if not p or not Path(p).exists():
                continue
            con = sqlite3.connect(str(p))
            try:
                for rd, vc, rno, kim in con.execute('SELECT race_date, venue_code, rno, kimarite FROM races'):
                    k = (str(rd), str(vc).zfill(2), int(rno))
                    if k not in raw_kim and kim:
                        raw_kim[k] = str(kim)
                for rd, vc, rno, car, rk, inc, nm, ag in con.execute(
                    'SELECT race_date, venue_code, rno, kumiban, rank, is_incident, racer_name, agari FROM results'
                ):
                    key = (str(rd), str(vc).zfill(2), int(rno), int(car))
                    if key in raw_results:
                        continue
                    rk_i = int(rk) if (rk is not None and str(rk).isdigit()) else None
                    ag_f = float(ag) if (ag is not None and 7.0 < float(ag) < 25.0) else None
                    raw_results[key] = (_norm_v43_name(nm), rk_i, int(inc or 0), ag_f)
                    if ag_f is not None and str(rd) <= avg_cutoff_ymd:
                        v_sum[str(vc).zfill(2)] += ag_f
                        v_cnt[str(vc).zfill(2)] += 1
            except Exception:
                pass
            finally:
                con.close()

        venue_avg = {vc: v_sum[vc] / v_cnt[vc] for vc in v_sum if v_cnt[vc] > 0}
        global_avg = sum(v_sum.values()) / max(1, sum(v_cnt.values())) if v_sum else 11.8

        rider_tmp: dict[str, list[tuple[int, str, int | None, int, float]]] = defaultdict(list)
        race_ag: dict[tuple[str, str, int], list[float]] = defaultdict(list)
        for (rd, vc, rno, _car), (nm, rk_i, inc, ag_f) in raw_results.items():
            v_mu = venue_avg.get(vc, global_avg)
            ag_d = (ag_f - v_mu) if ag_f is not None else NAN
            if nm and len(rd) == 8 and rd.isdigit():
                rider_tmp[nm].append((_ymd_ord(rd), vc, rk_i, inc, ag_d))
            if ag_f is not None:
                race_ag[(rd, vc, rno)].append(ag_d)

        rider_runs = {}
        for nm, lst in rider_tmp.items():
            lst.sort(key=lambda x: x[0])
            rider_runs[nm] = (
                [x[0] for x in lst],
                [x[1] for x in lst],
                [x[2] for x in lst],
                [x[3] for x in lst],
                [x[4] for x in lst],
            )

        day_tmp: dict[tuple[str, str], list[tuple[int, int, float]]] = defaultdict(list)
        for (rd, vc, rno) in set(raw_kim.keys()) | set(race_ag.keys()):
            kim = raw_kim.get((rd, vc, rno), '')
            kcat = 1 if '逃' in kim else (2 if '捲' in kim else (3 if ('差' in kim or 'マ' in kim) else 0))
            ags = race_ag.get((rd, vc, rno))
            mean_ag = (sum(ags) / len(ags)) if ags else NAN
            day_tmp[(rd, vc)].append((rno, kcat, mean_ag))
        for k in day_tmp:
            day_tmp[k].sort(key=lambda x: x[0])

        return cls(rider_runs, dict(day_tmp), venue_avg, global_avg)

    def race_extra_matrix(
        self,
        rid: str,
        cars: tuple[int, ...],
        car_to_name: dict[int, str],
        card: dict[str, Any],
        *,
        live_meet_forms: dict[int, dict[str, Any]] | None = None,
        live_day_priors: list[tuple[int, int, float]] | None = None,
    ) -> np.ndarray:
        from bisect import bisect_left
        from datetime import date

        rd = str(rid)[:8]
        vc = str(rid)[8:10]
        rno = int(str(rid)[10:12]) if len(str(rid)) >= 12 and str(rid)[10:12].isdigit() else 1
        t_ord = date(int(rd[:4]), int(rd[4:6]), int(rd[6:8])).toordinal() if len(rd) == 8 and rd.isdigit() else 0
        v_mu = self.venue_avg_agari.get(vc, self.global_avg_agari)

        if live_day_priors is not None:
            priors = [x for x in live_day_priors if x[0] < rno]
        else:
            priors = [x for x in self.day_races.get((rd, vc), ()) if x[0] < rno]
        n_pr = len(priors)
        nige_c = sum(1 for _, kc, _ in priors if kc == 1)
        mak_c = sum(1 for _, kc, _ in priors if kc == 2)
        sas_c = sum(1 for _, kc, _ in priors if kc == 3)
        kn = nige_c + mak_c + sas_c
        nige_r = (nige_c + 3.0 * 0.23) / (kn + 3.0)
        mak_r = (mak_c + 3.0 * 0.31) / (kn + 3.0)
        sas_r = (sas_c + 3.0 * 0.46) / (kn + 3.0)
        ags = [a for _, _, a in priors if isfinite(a)]
        day_ag_d = (sum(ags) / len(ags)) if ags else 0.0

        riders_by_car = {int(r['car']): r for r in (card.get('riders') or ())}
        mat = np.zeros((len(cars), len(V44_EXTRA_NUMERIC)), dtype=np.float32)
        for i, c in enumerate(cars):
            c_int = int(c)
            m_runs = 0
            m_last_rk = NAN
            m_best_rk = NAN
            m_last_ag = NAN
            m_inc = 0.0

            lf = (live_meet_forms or {}).get(c_int)
            if lf and lf.get('runs', 0) > 0:
                m_runs = int(lf['runs'])
                if lf.get('last_rank') is not None:
                    m_last_rk = float(lf['last_rank'])
                if lf.get('best_rank') is not None:
                    m_best_rk = float(lf['best_rank'])
                if lf.get('last_agari') is not None:
                    m_last_ag = float(lf['last_agari']) - v_mu
                m_inc = 1.0 if lf.get('inc') else 0.0
            else:
                nm = _norm_v43_name(car_to_name.get(c_int, ''))
                rec = self.rider_runs.get(nm)
                if rec and t_ord > 0:
                    ords, vcs, rks, incs, agds = rec
                    idx = bisect_left(ords, t_ord)
                    j = idx - 1
                    while j >= 0 and (t_ord - ords[j]) <= 4:
                        if vcs[j] == vc:
                            m_runs += 1
                            if m_runs == 1:
                                if rks[j] is not None:
                                    m_last_rk = float(rks[j])
                                if isfinite(agds[j]):
                                    m_last_ag = float(agds[j])
                            if rks[j] is not None:
                                m_best_rk = float(rks[j]) if not isfinite(m_best_rk) else min(m_best_rk, float(rks[j]))
                            if incs[j]:
                                m_inc = 1.0
                        j -= 1

            r_info = riders_by_car.get(c_int, {})
            st = str(r_info.get('style') or '')
            n_w = 0.55 if '逃' in st else (0.25 if '両' in st else 0.05)
            m_w = 0.35 if '逃' in st else (0.45 if '両' in st else 0.15)
            s_w = 0.10 if '逃' in st else (0.30 if '両' in st else 0.80)
            style_match = n_w * (nige_r - 0.23) + m_w * (mak_r - 0.31) + s_w * (sas_r - 0.46)

            mat[i, 0] = float(m_runs)
            mat[i, 1] = m_last_rk
            mat[i, 2] = m_best_rk
            mat[i, 3] = m_last_ag
            mat[i, 4] = m_inc
            mat[i, 5] = float(n_pr)
            mat[i, 6] = float(nige_r)
            mat[i, 7] = float(sas_r)
            mat[i, 8] = float(day_ag_d)
            mat[i, 9] = float(style_match)
        return mat


def context_v4(
    v3_card: dict[str, Any],
    *,
    venue_geometry=None,
    include_v42: bool = False,
    include_v43: bool = False,
    v43_index: V43RiderProfileIndex | None = None,
    include_v44: bool = False,
    v44_index: MeetAndDayBiasIndex | None = None,
    v44_extra: np.ndarray | None = None,
    car_to_name: dict[int, str] | None = None,
) -> ContextV4:
    """Build ContextV4 from a v3-enriched (odds-free) card."""
    if include_v43 or include_v44:
        include_v42 = True
    base_v3 = v3.context(v3_card, venue_geometry=venue_geometry)
    n = len(base_v3.cars)
    extra = np.zeros((n, len(V4_EXTRA_NUMERIC)), dtype=np.float32)

    pts_idx = v3.BASE.index('points')
    pos_idx = v3.BASE.index('line_role')
    style_idx = v3.BASE.index('style')
    b_cnt_idx = v3.BASE.index('b_count')
    hist_b_idx = v3.BASE.index('hist_recent5_b_rate')
    b_hold_idx = v3.BASE.index('hist_b_hold_top3_rate')
    inc_idx = v3.BASE.index('hist_recent3_incident_flag')
    meet_rk_idx = v3.BASE.index('hist_meeting_avg_rank')
    trend_idx = v3.BASE.index('hist_form_trend')
    straight_idx = v3.BASE.index('bank_straight_m')
    solo_idx = v3.BASE.index('is_solo')

    pts = base_v3.static[:, pts_idx]
    valid_pts = [float(x) for x in pts if np.isfinite(x)]
    sorted_pts = sorted(valid_pts, reverse=True)
    pts_std = float(np.std(valid_pts)) if len(valid_pts) >= 2 else 0.0
    gap_1_3 = (sorted_pts[0] - sorted_pts[2]) if len(sorted_pts) >= 3 else (
        (sorted_pts[0] - sorted_pts[-1]) if len(sorted_pts) >= 2 else 0.0
    )
    gap_1_5 = (sorted_pts[0] - sorted_pts[4]) if len(sorted_pts) >= 5 else (
        (sorted_pts[0] - sorted_pts[-1]) if len(sorted_pts) >= 2 else 0.0
    )

    # Identify points rank per rider (1 = highest points)
    order_pts = sorted(
        range(n),
        key=lambda i: (-(float(pts[i]) if np.isfinite(pts[i]) else -1e9), base_v3.cars[i]),
    )
    pts_rank = {idx: rk for rk, idx in enumerate(order_pts, start=1)}
    fav_idx = order_pts[0] if order_pts else 0

    # Favorite vulnerability (recent incident + poor meeting rank + negative form trend)
    fav_inc = float(base_v3.static[fav_idx, inc_idx]) if np.isfinite(base_v3.static[fav_idx, inc_idx]) else 0.0
    fav_mrk = float(base_v3.static[fav_idx, meet_rk_idx]) if np.isfinite(base_v3.static[fav_idx, meet_rk_idx]) else NAN
    fav_trd = float(base_v3.static[fav_idx, trend_idx]) if np.isfinite(base_v3.static[fav_idx, trend_idx]) else 0.0
    fav_vuln = (
        fav_inc * 1.5
        + (max(0.0, fav_mrk - 2.5) * 0.55 if isfinite(fav_mrk) else 0.0)
        + max(0.0, -fav_trd) * 1.8
    )

    # Leader B-count / hist_b_rate clash across distinct lines
    leader_aggr: list[tuple[float, int, int]] = []  # (aggression, rider_idx, line_id)
    if base_v3.lines is not None:
        by_line: dict[int, list[int]] = defaultdict(list)
        for i in range(n):
            by_line[base_v3.lines[i]].append(i)
        for lid, members in by_line.items():
            if len(members) < 2:
                continue
            lead_i = next((i for i in members if base_v3.static[i, pos_idx] == 1.0), members[0])
            hb = float(base_v3.static[lead_i, hist_b_idx]) if np.isfinite(base_v3.static[lead_i, hist_b_idx]) else NAN
            bc = float(base_v3.static[lead_i, b_cnt_idx]) if np.isfinite(base_v3.static[lead_i, b_cnt_idx]) else NAN
            bc_norm = min(1.0, max(0.0, bc / 12.0)) if isfinite(bc) else NAN
            if isfinite(hb) and isfinite(bc_norm):
                aggr = 0.6 * hb + 0.4 * bc_norm
            elif isfinite(hb):
                aggr = hb
            elif isfinite(bc_norm):
                aggr = bc_norm
            else:
                st = base_v3.static[lead_i, style_idx]
                aggr = 0.45 if st == 0.0 else (0.20 if st == 1.0 else 0.05)
            leader_aggr.append((aggr, lead_i, lid))

    leader_aggr.sort(key=lambda x: -x[0])
    if len(leader_aggr) >= 2:
        b1, lead1_i, lid1 = leader_aggr[0]
        b2, lead2_i, lid2 = leader_aggr[1]
        b_clash = float(min(b1, b2))
        b_ratio = float(b2 / (b1 + 0.15))
        clashing_leaders = {lead1_i, lead2_i} if b_clash >= 0.15 else set()
        clashing_lines = {lid1, lid2} if b_clash >= 0.15 else set()
    else:
        b_clash = 0.0
        b_ratio = 0.0
        clashing_leaders = set()
        clashing_lines = set()

    s_raw = float(base_v3.static[0, straight_idx]) if (n > 0 and np.isfinite(base_v3.static[0, straight_idx])) else 50.0
    straight_scale = s_raw / 50.0

    for i in range(n):
        extra[i, 0] = b_clash
        extra[i, 1] = b_ratio

        # is_pace_war_victim
        if i in clashing_leaders:
            bh = float(base_v3.static[i, b_hold_idx]) if np.isfinite(base_v3.static[i, b_hold_idx]) else 0.40
            extra[i, 2] = float(b_clash * (1.2 - bh) * straight_scale)

        # is_pace_war_beneficiary (3rd-line leader/makuri, solo rider, or non-clashing stalker)
        if b_clash > 0.0 and base_v3.lines is not None:
            my_lid = base_v3.lines[i]
            is_solo = bool(base_v3.static[i, solo_idx] == 1.0)
            my_pos = float(base_v3.static[i, pos_idx]) if np.isfinite(base_v3.static[i, pos_idx]) else 0.0
            my_st = base_v3.static[i, style_idx]
            is_mak_sashi = my_st in (1.0, 2.0, 3.0, 4.0)
            if is_solo or (my_lid not in clashing_lines):
                role_m = 1.35 if (is_solo or my_pos == 1.0) else 0.95
                extra[i, 3] = float(b_clash * straight_scale * role_m * (1.2 if is_mak_sashi else 0.8))
            elif my_pos >= 2.0:
                # Follower behind clashing leader can still benefit modestly on long straight if switcher
                extra[i, 3] = float(b_clash * straight_scale * 0.35)

        extra[i, 4] = gap_1_3
        extra[i, 5] = gap_1_5
        extra[i, 6] = fav_vuln
        extra[i, 7] = (-fav_vuln if i == fav_idx else fav_vuln * (1.0 / max(1.0, pts_rank[i] - 1.0)))

        # rider_meeting_overperform: positive when beating points-expected rank in THIS meeting
        mrk = float(base_v3.static[i, meet_rk_idx]) if np.isfinite(base_v3.static[i, meet_rk_idx]) else NAN
        extra[i, 8] = float(pts_rank[i] - mrk) if isfinite(mrk) else 0.0

    static_v4 = np.column_stack((base_v3.static, extra))
    if include_v42:
        age_idx = v3.BASE.index('age')
        fail_t3_idx = v3.BASE.index('hist_leader_sink_top3_rate')
        add42 = np.zeros((n, len(V42_EXTRA_NUMERIC)), dtype=np.float32)

        all_aggr: list[tuple[float, int, int]] = []
        by_line_42: dict[int, list[int]] = defaultdict(list)
        if base_v3.lines is not None:
            for i in range(n):
                by_line_42[base_v3.lines[i]].append(i)
            for lid, members in by_line_42.items():
                lead_i = next((i for i in members if base_v3.static[i, pos_idx] == 1.0), members[0])
                hb = float(base_v3.static[lead_i, hist_b_idx]) if np.isfinite(base_v3.static[lead_i, hist_b_idx]) else NAN
                bc = float(base_v3.static[lead_i, b_cnt_idx]) if np.isfinite(base_v3.static[lead_i, b_cnt_idx]) else NAN
                bc_norm = min(1.0, max(0.0, bc / 12.0)) if isfinite(bc) else NAN
                if isfinite(hb) and isfinite(bc_norm):
                    aggr = 0.6 * hb + 0.4 * bc_norm
                elif isfinite(hb):
                    aggr = hb
                elif isfinite(bc_norm):
                    aggr = bc_norm
                else:
                    s_val = base_v3.static[lead_i, style_idx]
                    aggr = 0.45 if s_val == 0.0 else (0.20 if s_val == 1.0 else 0.05)
                if len(members) >= 2 or aggr >= 0.35:
                    all_aggr.append((aggr, lead_i, lid))

        all_aggr.sort(key=lambda x: -x[0])
        b1_42 = all_aggr[0][0] if len(all_aggr) >= 1 else 0.0
        b2_42 = all_aggr[1][0] if len(all_aggr) >= 2 else 0.0
        b3_42 = all_aggr[2][0] if len(all_aggr) >= 3 else 0.0
        dom_lid = all_aggr[0][2] if (len(all_aggr) >= 1 and b1_42 >= 0.42 and b2_42 < 0.25) else None
        solo_dom = float(max(0.0, b1_42 - b2_42)) if dom_lid is not None else 0.0

        line_bante_chigire: dict[int, float] = {}
        line_front_max_pts: dict[int, float] = {}
        for lid, members in by_line_42.items():
            if len(members) < 2:
                continue
            lead_i = next((i for i in members if base_v3.static[i, pos_idx] == 1.0), members[0])
            ban_i = next((i for i in members if base_v3.static[i, pos_idx] == 2.0), members[1])
            lp = float(base_v3.static[lead_i, pts_idx]) if np.isfinite(base_v3.static[lead_i, pts_idx]) else NAN
            bp = float(base_v3.static[ban_i, pts_idx]) if np.isfinite(base_v3.static[ban_i, pts_idx]) else NAN
            bage = float(base_v3.static[ban_i, age_idx]) if np.isfinite(base_v3.static[ban_i, age_idx]) else 35.0
            b_gap = max(0.0, lp - bp) if (isfinite(lp) and isfinite(bp)) else 0.0
            b_age_m = max(0.5, (bage - 25.0) / 15.0)
            line_bante_chigire[lid] = float(b_gap * b_age_m)
            cands = [x for x in (lp, bp) if isfinite(x)]
            line_front_max_pts[lid] = max(cands) if cands else NAN

        clash_lids_42 = {x[2] for x in all_aggr[:2]} if (len(all_aggr) >= 2 and min(b1_42, b2_42) >= 0.15) else set()
        for i in range(n):
            lid = base_v3.lines[i] if base_v3.lines is not None else -1
            pos = float(base_v3.static[i, pos_idx]) if np.isfinite(base_v3.static[i, pos_idx]) else 0.0
            if dom_lid is not None:
                add42[i, 0] = solo_dom if lid == dom_lid else (-0.35 * solo_dom)
            add42[i, 1] = float(b3_42)
            bc_risk = line_bante_chigire.get(lid, 0.0)
            if pos == 2.0:
                add42[i, 2] = bc_risk
            if pos == 1.0 or pos >= 3.0:
                add42[i, 3] = bc_risk
            if pos >= 3.0:
                fp = line_front_max_pts.get(lid, NAN)
                mp = float(base_v3.static[i, pts_idx]) if np.isfinite(base_v3.static[i, pts_idx]) else NAN
                mage = float(base_v3.static[i, age_idx]) if np.isfinite(base_v3.static[i, age_idx]) else 35.0
                t_gap = max(0.0, fp - mp) if (isfinite(fp) and isfinite(mp)) else 0.0
                t_age_m = max(0.5, (mage - 25.0) / 15.0)
                add42[i, 4] = float(t_gap * t_age_m + 0.5 * bc_risk)
            if pos == 2.0 and lid in clash_lids_42:
                ft3 = float(base_v3.static[i, fail_t3_idx]) if np.isfinite(base_v3.static[i, fail_t3_idx]) else 0.30
                add42[i, 5] = float(b_clash * (ft3 - 0.30))

        static_v4 = np.column_stack((static_v4, add42)).astype(np.float32)
    if include_v43:
        add43 = np.zeros((n, len(V43_EXTRA_NUMERIC)), dtype=np.float32)
        add43[:, 0] = NAN
        add43[:, 4] = NAN
        add43[:, 7] = 0.22
        if v43_index is not None:
            rid_s = str(v3_card.get('race_id') or '')
            target_ymd = rid_s[:8] if len(rid_s) >= 8 and rid_s[:8].isdigit() else ''
            is_girls_43 = v3_card.get('competition') == 'GIRLS'
            lg_43 = v3_card.get('line_groups') or []
            rider_by_car = {int(r['car']): r for r in (v3_card.get('riders') or [])}
            # Determine fav line (line containing highest-points car)
            fav_car_43 = max(
                (int(r['car']) for r in (v3_card.get('riders') or [])),
                key=lambda c: float(rider_by_car[c].get('points') or -1.0),
                default=-1,
            )
            fav_line_43: set[int] = set()
            solo_cars_43: set[int] = set()
            for g in lg_43:
                g_ints = [int(x) for x in g]
                if len(g_ints) == 1:
                    solo_cars_43.add(g_ints[0])
                if fav_car_43 in g_ints:
                    fav_line_43 = set(g_ints)
            c2n = car_to_name or {}
            for i, car in enumerate(base_v3.cars):
                c_int = int(car)
                rc_obj = rider_by_car.get(c_int) or {}
                r_name = c2n.get(c_int) or rc_obj.get('name') or ''
                r_cls = rc_obj.get('rider_class') or rc_obj.get('racer_class') or ''
                r_pts = rc_obj.get('points')
                is_solo_t = (not is_girls_43) and (c_int in solo_cars_43)
                is_bessen_t = (not is_girls_43) and (c_int not in solo_cars_43) and (c_int not in fav_line_43)
                vals43 = v43_index.rider_features(
                    r_name,
                    target_ymd,
                    racer_class=r_cls,
                    points=(float(r_pts) if r_pts is not None else None),
                    is_solo_today=is_solo_t,
                    is_bessen_today=is_bessen_t,
                )
                for j in range(len(V43_EXTRA_NUMERIC)):
                    add43[i, j] = vals43[j]
        static_v4 = np.column_stack((static_v4, add43)).astype(np.float32)
    if include_v44:
        if v44_extra is not None:
            add44 = np.asarray(v44_extra, dtype=np.float32)
        elif v44_index is not None:
            add44 = v44_index.race_extra_matrix(
                str(v3_card.get('race_id') or ''),
                tuple(int(c) for c in base_v3.cars),
                car_to_name or {},
                v3_card,
            )
        else:
            add44 = np.zeros((n, len(V44_EXTRA_NUMERIC)), dtype=np.float32)
            add44[:, 1] = NAN
            add44[:, 2] = NAN
            add44[:, 3] = NAN
            add44[:, 6] = 0.23
            add44[:, 7] = 0.46
        static_v4 = np.column_stack((static_v4, add44)).astype(np.float32)
    lg = v3_card.get('line_groups') or []
    race_signals = {
        'race_leader_b_clash': float(b_clash),
        'race_leader_b_ratio': float(b_ratio),
        'race_fav_vulnerability': float(fav_vuln),
        'race_pts_gap_1_to_3': float(gap_1_3),
        'race_pts_gap_1_to_5': float(gap_1_5),
        'pts_std': float(pts_std),
        'field_size': float(n),
        'multi_lines': float(sum(1 for g in lg if len(g) >= 2)),
        'solos': float(sum(1 for g in lg if len(g) == 1)),
        'max_line': float(max((len(g) for g in lg), default=1)),
        'line_contested': float(1.0 if v3_card.get('line_contested') else 0.0),
        'bank_straight_m': float(s_raw),
        'is_girls': float(1.0 if v3_card.get('competition') == 'GIRLS' else 0.0),
    }
    return ContextV4(
        race_id=base_v3.race_id,
        cars=base_v3.cars,
        static=static_v4,
        lines=base_v3.lines,
        pair_coop=base_v3.pair_coop,
        h2h=base_v3.h2h,
        meta=dict(base_v3.meta),
        race_signals=race_signals,
    )


def fit_v4_order(
    examples,
    *,
    num_rounds: int = v3.NUM_ROUNDS,
    learning_rate: float = 0.05,
    num_leaves: int = 31,
    min_data_in_leaf: int = 160,
    feature_fraction: float = 0.80,
    l2: float = 8.0,
    threads: int = 2,
    sample_weights: dict[str, float] | None = None,
) -> lgb.Booster:
    """Fit conditional LightGBM order booster on v4.0 130-feature matrix."""
    rows, targets, offsets, row_weights = [], [], [0], []
    for ctx, winners in examples:
        place_of = {car: i for i, car in enumerate(ctx.cars)}
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        base_w = float(sample_weights.get(ctx.race_id, 1.0)) if sample_weights else 1.0
        tie_w = base_w / max(1, len(finish_list))
        for finish in finish_list:
            if not all(c in place_of for c in finish[:3]):
                continue
            chosen: list[int] = []
            for winner in finish[:3]:
                options, matrix = ctx.choices(tuple(chosen))
                target = options.index(place_of[winner])
                rows.append(matrix)
                targets.append(target)
                offsets.append(offsets[-1] + len(options))
                if sample_weights is not None or len(finish_list) > 1:
                    row_weights.extend([tie_w] * len(options))
                else:
                    row_weights.extend([1.0] * len(options))
                chosen.append(place_of[winner])

    x = np.vstack(rows)
    y = np.asarray(targets, dtype=np.int32)
    off = np.asarray(offsets, dtype=np.int32)
    w_arr = np.asarray(row_weights, dtype=np.float64) if sample_weights is not None else None

    def objective(preds, _data):
        probs = v2.group_softmax(preds, off)
        grad = probs.copy()
        grad[off[:-1] + y] -= 1.0
        hess = np.maximum(probs * (1.0 - probs), 1e-6)
        if w_arr is not None:
            grad *= w_arr
            hess *= w_arr
        return grad, hess

    feat_names = (
        FEATURES_V44 if x.shape[1] == len(FEATURES_V44)
        else (FEATURES_V43 if x.shape[1] == len(FEATURES_V43)
              else (FEATURES_V42 if x.shape[1] == len(FEATURES_V42) else FEATURES_V4))
    )
    dataset = lgb.Dataset(
        x,
        label=np.zeros(len(x), dtype=np.float32),
        feature_name=list(feat_names),
        categorical_feature=[feat_names.index(name) for name in CATEGORICAL_V4],
        free_raw_data=True,
    )
    params = {
        'objective': objective,
        'learning_rate': learning_rate,
        'num_leaves': num_leaves,
        'min_data_in_leaf': min_data_in_leaf,
        'feature_fraction': feature_fraction,
        'lambda_l2': l2,
        'num_threads': threads,
        'verbosity': -1,
        'seed': 42,
    }
    return lgb.train(params, dataset, num_boost_round=num_rounds)


def predict_v4_order(booster: lgb.Booster, contexts: list[ContextV4], *, temperature: float = 1.0, threads: int = 2):
    """Yield JointFinish distributions from v4.0 booster (reuses v3 batched scoring)."""
    yield from v3.predict(booster, contexts, temperature=temperature, threads=threads)


def calibrate_v4_temperature(booster: lgb.Booster, examples, *, threads: int = 2) -> float:
    cal = v3.calibrate_temperature(booster, examples, threads=threads)
    return float(cal['temperature'] if isinstance(cal, dict) else cal)


def fit_v4_xgb_order(
    examples,
    *,
    num_rounds: int = 280,
    learning_rate: float = 0.045,
    max_depth: int = 6,
    min_child_weight: float = 100.0,
    colsample_bytree: float = 0.80,
    subsample: float = 0.85,
    l2: float = 12.0,
    threads: int = 2,
    sample_weights: dict[str, float] | None = None,
    seed: int = 101,
):
    """Fit conditional XGBoost order booster (diverse-family ensemble partner to LightGBM)."""
    import xgboost as xgb

    rows, targets, offsets, row_weights = [], [], [0], []
    for ctx, winners in examples:
        place_of = {car: i for i, car in enumerate(ctx.cars)}
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        base_w = float(sample_weights.get(ctx.race_id, 1.0)) if sample_weights else 1.0
        tie_w = base_w / max(1, len(finish_list))
        for finish in finish_list:
            if not all(c in place_of for c in finish[:3]):
                continue
            chosen: list[int] = []
            for winner in finish[:3]:
                options, matrix = ctx.choices(tuple(chosen))
                target = options.index(place_of[winner])
                rows.append(matrix)
                targets.append(target)
                offsets.append(offsets[-1] + len(options))
                row_weights.extend([tie_w] * len(options))
                chosen.append(place_of[winner])

    x = np.vstack(rows).astype(np.float32)
    y = np.asarray(targets, dtype=np.int32)
    off = np.asarray(offsets, dtype=np.int32)
    w_arr = np.asarray(row_weights, dtype=np.float64)

    def xgb_obj(preds, _dtrain):
        probs = v2.group_softmax(preds, off)
        grad = probs.copy()
        grad[off[:-1] + y] -= 1.0
        hess = np.maximum(probs * (1.0 - probs), 1e-6)
        grad *= w_arr
        hess *= w_arr
        return grad.astype(np.float32), hess.astype(np.float32)

    dtrain = xgb.DMatrix(x)
    params = {
        'max_depth': max_depth,
        'eta': learning_rate,
        'subsample': subsample,
        'colsample_bytree': colsample_bytree,
        'min_child_weight': min_child_weight,
        'reg_lambda': l2,
        'tree_method': 'hist',
        'nthread': threads,
        'seed': seed,
    }
    return xgb.train(params, dtrain, num_boost_round=num_rounds, obj=xgb_obj)


def predict_v4_xgb_order(
    booster,
    contexts: list[ContextV4],
    *,
    temperature: float = 1.0,
) -> list[dict[tuple[int, int, int], float]]:
    """Predict full trifecta probability dicts for each ContextV4 using an XGBoost order booster."""
    import xgboost as xgb

    if not contexts:
        return []
    temp = max(0.15, float(temperature))

    s0_mats, s0_opts = [], []
    for ctx in contexts:
        opts, mat = ctx.choices(())
        s0_opts.append(opts)
        s0_mats.append(mat)
    p0_raw = booster.predict(xgb.DMatrix(np.vstack(s0_mats).astype(np.float32)))
    pos = 0
    p0_probs = []
    for opts in s0_opts:
        k = len(opts)
        z = p0_raw[pos:pos + k] / temp
        z = z - np.max(z)
        ez = np.exp(z)
        p0_probs.append({idx: float(pv) for idx, pv in zip(opts, ez / np.sum(ez))})
        pos += k

    s1_mats, s1_meta = [], []
    for ri, (ctx, opts0) in enumerate(zip(contexts, s0_opts)):
        for i1 in opts0:
            opts1, mat1 = ctx.choices((i1,))
            s1_mats.append(mat1)
            s1_meta.append((ri, i1, opts1))
    p1_raw = booster.predict(xgb.DMatrix(np.vstack(s1_mats).astype(np.float32)))
    pos = 0
    p1_map: list[dict[int, dict[int, float]]] = [{} for _ in contexts]
    for ri, i1, opts1 in s1_meta:
        k = len(opts1)
        z = p1_raw[pos:pos + k] / temp
        z = z - np.max(z)
        ez = np.exp(z)
        p1_map[ri][i1] = {i2: float(pv) for i2, pv in zip(opts1, ez / np.sum(ez))}
        pos += k

    s2_mats, s2_meta = [], []
    for ri, (ctx, opts0) in enumerate(zip(contexts, s0_opts)):
        for i1 in opts0:
            for i2 in p1_map[ri][i1]:
                opts2, mat2 = ctx.choices((i1, i2))
                s2_mats.append(mat2)
                s2_meta.append((ri, i1, i2, opts2))
    p2_raw = booster.predict(xgb.DMatrix(np.vstack(s2_mats).astype(np.float32)))
    pos = 0
    tri_out: list[dict[tuple[int, int, int], float]] = [{} for _ in contexts]
    for ri, i1, i2, opts2 in s2_meta:
        k = len(opts2)
        z = p2_raw[pos:pos + k] / temp
        z = z - np.max(z)
        ez = np.exp(z)
        pr = ez / np.sum(ez)
        cars = contexts[ri].cars
        c1, c2 = int(cars[i1]), int(cars[i2])
        base_p = p0_probs[ri][i1] * p1_map[ri][i1][i2]
        for i3, pv in zip(opts2, pr):
            tri_out[ri][(c1, c2, int(cars[i3]))] = base_p * float(pv)
        pos += k
    return tri_out


def calibrate_v4_xgb_temperature(booster, examples) -> float:
    """Calibrate softmax temperature for XGBoost order booster via 1D golden-section search."""
    from scipy.optimize import minimize_scalar
    import xgboost as xgb

    rows, targets, offsets = [], [], [0]
    for ctx, winners in examples:
        place_of = {car: i for i, car in enumerate(ctx.cars)}
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        for finish in finish_list:
            if not all(c in place_of for c in finish[:3]):
                continue
            chosen: list[int] = []
            for winner in finish[:3]:
                options, matrix = ctx.choices(tuple(chosen))
                rows.append(matrix)
                targets.append(options.index(place_of[winner]))
                offsets.append(offsets[-1] + len(options))
                chosen.append(place_of[winner])
    if not rows:
        return 1.0
    logits = booster.predict(xgb.DMatrix(np.vstack(rows).astype(np.float32)))
    y = np.asarray(targets, dtype=np.int32)
    off = np.asarray(offsets, dtype=np.int32)

    def nll(temp: float) -> float:
        probs = v2.group_softmax(logits / temp, off)
        chosen_p = np.maximum(probs[off[:-1] + y], 1e-12)
        return float(-np.mean(np.log(chosen_p)))

    res = minimize_scalar(nll, bounds=(0.4, 2.5), method='bounded')
    return float(res.x)


def fit_inclusion_models(
    examples,
    *,
    num_rounds: int = 220,
    learning_rate: float = 0.04,
    num_leaves: int = 31,
    min_data_in_leaf: int = 120,
    threads: int = 2,
    sample_weights: dict[str, float] | None = None,
) -> tuple[lgb.Booster, lgb.Booster]:
    """Fit direct Top-2 and Top-3 rider inclusion LightGBM binary classifiers on BASE_V4."""
    xs = []
    y2s = []
    y3s = []
    ws = []
    for ctx, winners in examples:
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        if not finish_list:
            continue
        top2_cars = {c for f in finish_list for c in f[:2]}
        top3_cars = {c for f in finish_list for c in f[:3]}
        xs.append(ctx.static)
        y2s.extend(1.0 if car in top2_cars else 0.0 for car in ctx.cars)
        y3s.extend(1.0 if car in top3_cars else 0.0 for car in ctx.cars)
        if sample_weights is not None:
            w = float(sample_weights.get(ctx.race_id, 1.0))
            ws.extend([w] * len(ctx.cars))

    x_mat = np.vstack(xs)
    w_vec = np.asarray(ws, dtype=np.float32) if sample_weights is not None else None
    base_names = (
        BASE_V44 if x_mat.shape[1] == len(BASE_V44)
        else (BASE_V43 if x_mat.shape[1] == len(BASE_V43)
              else (BASE_V42 if x_mat.shape[1] == len(BASE_V42) else BASE_V4))
    )
    cat_idx = [base_names.index(name) for name in CATEGORICAL_V4 if name in base_names]
    params = {
        'objective': 'binary',
        'metric': 'binary_logloss',
        'learning_rate': learning_rate,
        'num_leaves': num_leaves,
        'min_data_in_leaf': min_data_in_leaf,
        'feature_fraction': 0.80,
        'bagging_fraction': 0.85,
        'bagging_freq': 1,
        'lambda_l2': 6.0,
        'num_threads': threads,
        'verbosity': -1,
        'seed': 42,
    }
    d2 = lgb.Dataset(
        x_mat, label=np.asarray(y2s, dtype=np.float32), weight=w_vec,
        feature_name=list(base_names), categorical_feature=cat_idx,
    )
    d3 = lgb.Dataset(
        x_mat, label=np.asarray(y3s, dtype=np.float32), weight=w_vec,
        feature_name=list(base_names), categorical_feature=cat_idx,
    )
    m2 = lgb.train(params, d2, num_boost_round=num_rounds)
    m3 = lgb.train(params, d3, num_boost_round=num_rounds)
    return m2, m3


def predict_inclusion_probs(
    m_top2: lgb.Booster,
    m_top3: lgb.Booster,
    contexts: list[ContextV4],
    *,
    threads: int = 2,
) -> list[tuple[dict[int, float], dict[int, float]]]:
    """Return per-race ``(p_top2_by_car, p_top3_by_car)`` dictionaries."""
    if not contexts:
        return []
    x_all = np.vstack([ctx.static for ctx in contexts])
    p2_all = m_top2.predict(x_all, num_threads=threads)
    p3_all = m_top3.predict(x_all, num_threads=threads)
    out = []
    pos = 0
    for ctx in contexts:
        n = len(ctx.cars)
        p2_slice = p2_all[pos:pos + n]
        p3_slice = p3_all[pos:pos + n]
        pos += n
        # Normalize mean to 2.0 / 3.0 per race so scale is field-size invariant
        s2 = float(np.sum(p2_slice)) or 1.0
        s3 = float(np.sum(p3_slice)) or 1.0
        p2_map = {car: float(np.clip(p * 2.0 / s2, 1e-4, 0.999)) for car, p in zip(ctx.cars, p2_slice)}
        p3_map = {car: float(np.clip(p * 3.0 / s3, 1e-4, 0.999)) for car, p in zip(ctx.cars, p3_slice)}
        out.append((p2_map, p3_map))
    return out


def stack_trifecta_distribution(
    tri_v4: dict[tuple[int, int, int], float],
    tri_dt: dict[tuple[int, int, int], float] | None,
    p_top2: dict[int, float] | None,
    p_top3: dict[int, float] | None,
    *,
    w_dt: float = 0.22,
    alpha_top2: float = 0.20,
    beta_top3: float = 0.20,
) -> dict[tuple[int, int, int], float]:
    """Blend v4.0 + DT-R1 + Direct Top-2/3 inclusion into a calibrated Trifecta law."""
    has_dt = bool(tri_dt)
    eff_w_dt = w_dt if has_dt else 0.0
    eff_w_v4 = 1.0 - eff_w_dt
    raw: dict[tuple[int, int, int], float] = {}
    total = 0.0
    for k, pv4 in tri_v4.items():
        base_p = eff_w_v4 * pv4 + (eff_w_dt * tri_dt.get(k, 0.0) if has_dt else 0.0)
        if base_p <= 0.0:
            continue
        mult = 1.0
        a, b, c = k
        if p_top2 and alpha_top2 > 0.0:
            mult *= (max(EPS, p_top2.get(a, 0.25) * p_top2.get(b, 0.25))) ** alpha_top2
        if p_top3 and beta_top3 > 0.0:
            mult *= (max(EPS, p_top3.get(a, 0.35) * p_top3.get(b, 0.35) * p_top3.get(c, 0.35))) ** beta_top3
        val = base_p * mult
        raw[k] = val
        total += val
    if total <= 0.0:
        return dict(tri_v4)
    inv = 1.0 / total
    return {k: v * inv for k, v in raw.items()}


def derive_markets_from_stacked(
    tri_stacked: dict[tuple[int, int, int], float],
    p_top2: dict[int, float] | None = None,
    p_top3: dict[int, float] | None = None,
    *,
    gamma_trio: float = 0.25,
    gamma_quinella: float = 0.25,
) -> dict[str, dict[tuple[int, ...], float]]:
    """Derive Trifecta, Exacta, Trio (3連複), and Quinella (2車複) distributions."""
    exa: dict[tuple[int, int], float] = defaultdict(float)
    trio_base: dict[tuple[int, int, int], float] = defaultdict(float)
    qui_base: dict[tuple[int, int], float] = defaultdict(float)

    for (a, b, c), p in tri_stacked.items():
        exa[(a, b)] += p
        trio_base[tuple(sorted((a, b, c)))] += p
        qui_base[tuple(sorted((a, b)))] += p

    # Blend Trio with direct Top-3 product & Quinella with direct Top-2 product
    if p_top3 and gamma_trio > 0.0:
        trio_raw = {}
        tot = 0.0
        for k, pb in trio_base.items():
            prod3 = max(EPS, p_top3.get(k[0], 0.3) * p_top3.get(k[1], 0.3) * p_top3.get(k[2], 0.3))
            v = (pb ** (1.0 - gamma_trio)) * (prod3 ** gamma_trio)
            trio_raw[k] = v
            tot += v
        trio = {k: v / tot for k, v in trio_raw.items()} if tot > 0 else dict(trio_base)
    else:
        trio = dict(trio_base)

    if p_top2 and gamma_quinella > 0.0:
        qui_raw = {}
        tot = 0.0
        for k, pb in qui_base.items():
            prod2 = max(EPS, p_top2.get(k[0], 0.25) * p_top2.get(k[1], 0.25))
            v = (pb ** (1.0 - gamma_quinella)) * (prod2 ** gamma_quinella)
            qui_raw[k] = v
            tot += v
        qui = {k: v / tot for k, v in qui_raw.items()} if tot > 0 else dict(qui_base)
    else:
        qui = dict(qui_base)

    return {
        'trifecta': tri_stacked,
        'exacta': dict(exa),
        'trio': trio,
        'quinella': qui,
    }


def tune_stacking_weights(
    cal_records: list[dict[str, Any]],
) -> dict[str, float]:
    """Tune (w_dt, alpha_top2, beta_top3) by minimizing trifecta log-loss on calibration window."""
    if not cal_records:
        return {'w_dt': 0.20, 'alpha_top2': 0.15, 'beta_top3': 0.15}

    def loss(theta):
        w_dt, a2, b3 = float(theta[0]), float(theta[1]), float(theta[2])
        tot = 0.0
        for rec in cal_records:
            law = stack_trifecta_distribution(
                rec['tri_v4'], rec['tri_dt'], rec['p_top2'], rec['p_top3'],
                w_dt=w_dt, alpha_top2=a2, beta_top3=b3,
            )
            win_mass = sum(law.get(w, 0.0) for w in rec['winners'])
            tot -= log(max(1e-12, win_mass))
        return tot / len(cal_records)

    res = minimize(
        loss,
        x0=[0.20, 0.15, 0.15],
        bounds=[(0.0, 0.50), (0.0, 0.60), (0.0, 0.60)],
        method='L-BFGS-B',
        options={'maxiter': 15},
    )
    w_dt, a2, b3 = [float(x) for x in res.x]
    return {'w_dt': round(w_dt, 4), 'alpha_top2': round(a2, 4), 'beta_top3': round(b3, 4)}


def extract_upset_features(
    ctx: ContextV4,
    tri_v4: dict[tuple[int, int, int], float],
    tri_dt: dict[tuple[int, int, int], float] | None,
) -> tuple[np.ndarray, dict[str, float]]:
    """Build the 29-feature odds-independent vector for the ML Upset Classifier."""
    tri_sorted = sorted(tri_v4.items(), key=lambda kv: (-kv[1], kv[0]))
    probs_desc = [p for _, p in tri_sorted]
    top1 = probs_desc[0] if probs_desc else 0.0
    top3 = sum(probs_desc[:3])
    top6 = sum(probs_desc[:6])
    top8 = sum(probs_desc[:8])
    top12 = sum(probs_desc[:12])
    tri_ent = -sum(p * log(max(EPS, p)) for p in probs_desc if p > 0.0)

    win_v4: dict[int, float] = defaultdict(float)
    for (a, _, _), p in tri_v4.items():
        win_v4[a] += p
    win_sorted = sorted(win_v4.items(), key=lambda kv: (-kv[1], kv[0]))
    top1_win = win_sorted[0][1] if win_sorted else 0.0
    top2_win = win_sorted[1][1] if len(win_sorted) >= 2 else 0.0
    win_ent = -sum(p * log(max(EPS, p)) for _, p in win_sorted if p > 0.0)

    v4_top1_car = win_sorted[0][0] if win_sorted else 0
    v4_top3_cars = {c for c, _ in win_sorted[:3]}

    if tri_dt:
        win_dt: dict[int, float] = defaultdict(float)
        for (a, _, _), p in tri_dt.items():
            win_dt[a] += p
        dt_sorted = sorted(win_dt.items(), key=lambda kv: (-kv[1], kv[0]))
        dt_top1_car = dt_sorted[0][0] if dt_sorted else 0
        dt_top3_cars = {c for c, _ in dt_sorted[:3]}
        agreed = 1.0 if v4_top1_car == dt_top1_car else 0.0
        overlap = float(len(v4_top3_cars & dt_top3_cars))
        cars_u = set(win_v4.keys()) | set(win_dt.keys())
        kl = 0.0
        js = 0.0
        for c in cars_u:
            p = max(1e-6, win_v4.get(c, 1e-6))
            q = max(1e-6, win_dt.get(c, 1e-6))
            m = 0.5 * (p + q)
            kl += p * log(p / q)
            js += 0.5 * (p * log(p / m) + q * log(q / m))
    else:
        agreed = 1.0
        overlap = 3.0
        kl = 0.0
        js = 0.0

    rs = ctx.race_signals
    feat_map = {
        'top1_prob': float(top1),
        'top3_prob': float(top3),
        'top6_prob': float(top6),
        'top8_prob': float(top8),
        'top12_prob': float(top12),
        't8_minus_t6': float(top8 - top6),
        't12_minus_t6': float(top12 - top6),
        'trifecta_entropy': float(tri_ent),
        'win_entropy': float(win_ent),
        'top1_win_prob': float(top1_win),
        'top2_win_prob': float(top2_win),
        'win_gap_1_to_2': float(top1_win - top2_win),
        'models_agreed': float(agreed),
        'kl_v4_dt': float(kl),
        'js_v4_dt': float(js),
        'top3_win_overlap': float(overlap),
        'race_leader_b_clash': rs.get('race_leader_b_clash', 0.0),
        'race_leader_b_ratio': rs.get('race_leader_b_ratio', 0.0),
        'race_fav_vulnerability': rs.get('race_fav_vulnerability', 0.0),
        'race_pts_gap_1_to_3': rs.get('race_pts_gap_1_to_3', 0.0),
        'race_pts_gap_1_to_5': rs.get('race_pts_gap_1_to_5', 0.0),
        'pts_std': rs.get('pts_std', 0.0),
        'field_size': rs.get('field_size', 7.0),
        'multi_lines': rs.get('multi_lines', 2.0),
        'solos': rs.get('solos', 0.0),
        'max_line': rs.get('max_line', 3.0),
        'line_contested': rs.get('line_contested', 0.0),
        'bank_straight_m': rs.get('bank_straight_m', 50.0),
        'is_girls': rs.get('is_girls', 0.0),
    }
    vec = np.asarray([feat_map[k] for k in UPSET_FEATURES], dtype=np.float32)
    return vec, feat_map


def classify_upset_archetype_ja(feat_map: dict[str, float]) -> str:
    """Classify the dominant Japanese upset archetype from pre-race signals."""
    if feat_map.get('line_contested', 0.0) >= 1.0:
        return '番手競り・共倒れ型'
    if feat_map.get('race_leader_b_clash', 0.0) >= 0.35 and feat_map.get('multi_lines', 0.0) >= 3.0:
        return '先行共倒れ・別線強襲型'
    if feat_map.get('race_fav_vulnerability', 0.0) >= 1.2 or feat_map.get('kl_v4_dt', 0.0) >= 0.25:
        return '本命失速・展開分岐型'
    return '混戦・ヒモ荒れ型'


def fit_upset_classifiers(
    x_mat: np.ndarray,
    y_mid: np.ndarray,
    y_big: np.ndarray,
    *,
    num_rounds: int = 160,
    threads: int = 2,
) -> tuple[lgb.Booster, lgb.Booster]:
    """Fit calibrated LightGBM classifiers for P(>=3,000円) and P(>=10,000円)."""
    params = {
        'objective': 'binary',
        'metric': 'binary_logloss',
        'learning_rate': 0.04,
        'num_leaves': 15,
        'max_depth': 4,
        'min_data_in_leaf': 80,
        'feature_fraction': 0.85,
        'bagging_fraction': 0.85,
        'bagging_freq': 1,
        'lambda_l2': 8.0,
        'num_threads': threads,
        'verbosity': -1,
        'seed': 42,
    }
    dm = lgb.Dataset(x_mat, label=y_mid.astype(np.float32), feature_name=list(UPSET_FEATURES))
    db = lgb.Dataset(x_mat, label=y_big.astype(np.float32), feature_name=list(UPSET_FEATURES))
    return (
        lgb.train(params, dm, num_boost_round=num_rounds),
        lgb.train(params, db, num_boost_round=num_rounds),
    )


def stage3_choices(ctx: ContextV4, p0: int, p1: int) -> tuple[tuple[int, ...], np.ndarray]:
    """Build the 146-feature Stage-3 matrix (3rd | 1st=p0, 2nd=p1) for all remaining riders."""
    options, base_mat = ctx.choices((p0, p1))
    m = len(options)
    extra = np.full((m, len(STAGE3_EXTRA_FEATURES)), np.nan, dtype=np.float32)

    static = ctx.static
    lines = ctx.lines
    pts = static[:, _IDX_PTS]
    roles = static[:, _IDX_ROLE]
    solos = static[:, _IDX_SOLO]
    straight = float(static[0, _IDX_STRAIGHT]) if (len(static) > 0 and np.isfinite(static[0, _IDX_STRAIGHT])) else 50.0
    straight_scale = straight / 50.0

    l0 = lines[p0] if lines is not None else -1
    l1 = lines[p1] if lines is not None else -2
    is_12_same = 1.0 if (lines is not None and l0 == l1 and solos[p0] != 1.0 and solos[p1] != 1.0) else 0.0
    r0 = float(roles[p0]) if np.isfinite(roles[p0]) else 0.0
    r1 = float(roles[p1]) if np.isfinite(roles[p1]) else 0.0
    if is_12_same == 1.0:
        if r0 == 1.0 and r1 == 2.0:
            suji_pattern = 1.0
        elif r0 == 2.0 and r1 == 1.0:
            suji_pattern = 2.0
        elif r0 >= 2.0 and r1 >= 2.0:
            suji_pattern = 3.0
        else:
            suji_pattern = 0.0
    else:
        suji_pattern = 0.0

    strongest_rival_leader = -1
    if is_12_same == 1.0 and lines is not None:
        best_rival_pts = -1e9
        for idx in options:
            if lines[idx] != l0 and solos[idx] != 1.0 and roles[idx] == 1.0:
                pv = float(pts[idx]) if np.isfinite(pts[idx]) else -1e8
                if pv > best_rival_pts:
                    best_rival_pts = pv
                    strongest_rival_leader = idx

    rem_pts = [float(pts[i]) if np.isfinite(pts[i]) else NAN for i in options]
    valid_pts = [v for v in rem_pts if isfinite(v)]
    best_rem_pts = max(valid_pts) if valid_pts else NAN
    mean_rem_pts = (sum(valid_pts) / len(valid_pts)) if valid_pts else NAN
    pts_order = sorted(
        range(m),
        key=lambda k: (-(rem_pts[k] if isfinite(rem_pts[k]) else -1e9), ctx.cars[options[k]]),
    )
    pts_rank_map = {k: float(rk) for rk, k in enumerate(pts_order, start=1)}

    rem_t3 = []
    rem_ag = []
    for i in options:
        t3v = float(static[i, _IDX_TOP3]) if np.isfinite(static[i, _IDX_TOP3]) else (
            float(static[i, _IDX_H_TOP3]) if np.isfinite(static[i, _IDX_H_TOP3]) else NAN
        )
        agv = float(static[i, _IDX_H_AGARI]) if np.isfinite(static[i, _IDX_H_AGARI]) else NAN
        rem_t3.append(t3v)
        rem_ag.append(agv)
    valid_t3 = [v for v in rem_t3 if isfinite(v)]
    valid_ag = [v for v in rem_ag if isfinite(v)]
    mean_t3 = (sum(valid_t3) / len(valid_t3)) if valid_t3 else NAN
    mean_ag = (sum(valid_ag) / len(valid_ag)) if valid_ag else NAN

    for k, idx in enumerate(options):
        my_role = float(roles[idx]) if np.isfinite(roles[idx]) else 0.0
        my_line = lines[idx] if lines is not None else -3
        is_3rd_suji = (
            1.0
            if (is_12_same == 1.0 and my_line == l0 and my_role == 3.0 and {r0, r1} == {1.0, 2.0})
            else 0.0
        )
        fading_leader = 0.0
        if lines is not None and my_role == 1.0 and (my_line == l0 or my_line == l1):
            bh = float(static[idx, _IDX_B_HOLD]) if np.isfinite(static[idx, _IDX_B_HOLD]) else 0.40
            fading_leader = bh

        direct_f_p1 = (
            1.0
            if (lines is not None and my_line == l1 and solos[idx] != 1.0 and r1 >= 1.0 and my_role == r1 + 1.0)
            else 0.0
        )
        direct_f_p0_cross = (
            1.0
            if (is_12_same == 0.0 and lines is not None and my_line == l0 and solos[idx] != 1.0 and r0 >= 1.0 and my_role == r0 + 1.0)
            else 0.0
        )

        extra[k, 0] = is_12_same
        extra[k, 1] = suji_pattern
        extra[k, 2] = is_3rd_suji
        extra[k, 3] = is_3rd_suji * straight_scale
        extra[k, 4] = fading_leader
        extra[k, 5] = 1.0 if idx == strongest_rival_leader else 0.0
        extra[k, 6] = direct_f_p1
        extra[k, 7] = direct_f_p0_cross
        extra[k, 8] = pts_rank_map[k]
        if isfinite(rem_pts[k]) and isfinite(best_rem_pts):
            extra[k, 9] = best_rem_pts - rem_pts[k]
            extra[k, 10] = rem_pts[k] - mean_rem_pts
        if isfinite(rem_t3[k]) and isfinite(mean_t3):
            extra[k, 11] = rem_t3[k] - mean_t3
        if isfinite(rem_ag[k]) and isfinite(mean_ag):
            extra[k, 12] = rem_ag[k] - mean_ag
        if ctx.h2h is not None:
            h_vals = [float(ctx.h2h[idx, o]) for o in options if o != idx and np.isfinite(ctx.h2h[idx, o])]
            if h_vals:
                extra[k, 13] = sum(h_vals) / len(h_vals)
            if np.isfinite(ctx.h2h[idx, p1]):
                extra[k, 15] = float(ctx.h2h[idx, p1])
        if ctx.pair_coop is not None and np.isfinite(ctx.pair_coop[idx, p1]):
            extra[k, 14] = float(ctx.pair_coop[idx, p1])

    return options, np.column_stack((base_mat, extra))


def fit_stage3_specialist(
    examples,
    *,
    num_rounds: int = 240,
    learning_rate: float = 0.04,
    num_leaves: int = 31,
    min_data_in_leaf: int = 140,
    feature_fraction: float = 0.80,
    l2: float = 10.0,
    threads: int = 2,
    sample_weights: dict[str, float] | None = None,
) -> lgb.Booster:
    """Fit a dedicated Stage-3 (3rd | 1st, 2nd) group-softmax LightGBM specialist booster."""
    rows, targets, offsets, row_weights = [], [], [0], []
    for ctx, winners in examples:
        place_of = {car: i for i, car in enumerate(ctx.cars)}
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        base_w = float(sample_weights.get(ctx.race_id, 1.0)) if sample_weights else 1.0
        tie_w = base_w / max(1, len(finish_list))
        for finish in finish_list:
            if not all(c in place_of for c in finish[:3]):
                continue
            p0, p1, p2 = place_of[finish[0]], place_of[finish[1]], place_of[finish[2]]
            options, mat = stage3_choices(ctx, p0, p1)
            target = options.index(p2)
            rows.append(mat)
            targets.append(target)
            offsets.append(offsets[-1] + len(options))
            row_weights.extend([tie_w] * len(options))

    x = np.vstack(rows)
    y = np.asarray(targets, dtype=np.int32)
    off = np.asarray(offsets, dtype=np.int32)
    w_arr = np.asarray(row_weights, dtype=np.float64) if sample_weights is not None else None

    def objective(preds, _data):
        probs = v2.group_softmax(preds, off)
        grad = probs.copy()
        grad[off[:-1] + y] -= 1.0
        hess = np.maximum(probs * (1.0 - probs), 1e-6)
        if w_arr is not None:
            grad *= w_arr
            hess *= w_arr
        return grad, hess

    feat_names = (
        FEATURES_V44_STAGE3 if x.shape[1] == len(FEATURES_V44_STAGE3)
        else (FEATURES_V43_STAGE3 if x.shape[1] == len(FEATURES_V43_STAGE3)
              else (FEATURES_V42_STAGE3 if x.shape[1] == len(FEATURES_V42_STAGE3) else FEATURES_V4_STAGE3))
    )
    dataset = lgb.Dataset(
        x,
        label=np.zeros(len(x), dtype=np.float32),
        feature_name=list(feat_names),
        categorical_feature=[feat_names.index(name) for name in CATEGORICAL_V4],
        free_raw_data=True,
    )
    params = {
        'objective': objective,
        'learning_rate': learning_rate,
        'num_leaves': num_leaves,
        'min_data_in_leaf': min_data_in_leaf,
        'feature_fraction': feature_fraction,
        'lambda_l2': l2,
        'num_threads': threads,
        'verbosity': -1,
        'seed': 42,
    }
    return lgb.train(params, dataset, num_boost_round=num_rounds)


def calibrate_stage3_temperature(
    booster_s3: lgb.Booster,
    examples,
    *,
    bounds: tuple[float, float] = (0.4, 3.0),
    threads: int = 2,
) -> float:
    """Calibrate Stage-3 specialist temperature minimizing conditional -log P(c3 | c1, c2)."""
    rows, targets, offsets = [], [], [0]
    for ctx, winners in examples:
        place_of = {car: i for i, car in enumerate(ctx.cars)}
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        for finish in finish_list:
            if not all(c in place_of for c in finish[:3]):
                continue
            p0, p1, p2 = place_of[finish[0]], place_of[finish[1]], place_of[finish[2]]
            options, mat = stage3_choices(ctx, p0, p1)
            rows.append(mat)
            targets.append(options.index(p2))
            offsets.append(offsets[-1] + len(options))
    if not targets:
        return 1.0
    logits = booster_s3.predict(np.vstack(rows), raw_score=True, num_threads=threads)
    y = np.asarray(targets, dtype=np.int32)
    off = np.asarray(offsets, dtype=np.int32)

    def nll(temp: float) -> float:
        probs = v2.group_softmax(logits / float(temp), off)
        p_win = np.maximum(probs[off[:-1] + y], 1e-12)
        return float(-np.mean(np.log(p_win)))

    res = minimize_scalar(nll, bounds=bounds, method='bounded', options={'xatol': 1e-4})
    return round(float(res.x), 6)


def predict_stage3_conditionals(
    booster_s3: lgb.Booster,
    contexts: list[ContextV4],
    *,
    temperature: float = 1.0,
    batch_size: int = 64,
    threads: int = 2,
) -> list[dict[tuple[int, int], dict[int, float]]]:
    """Batch-predict P_s3(car3 | car1, car2) for every ordered (car1, car2) pair per race."""
    out: list[dict[tuple[int, int], dict[int, float]]] = []
    inv_t = 1.0 / max(1e-6, float(temperature))
    for start in range(0, len(contexts), batch_size):
        batch = contexts[start:start + batch_size]
        arrays, race_meta, positions = [], [], [0]
        for ctx in batch:
            n = len(ctx.cars)
            groups, ends = [], [0]
            for p0, p1 in permutations(range(n), 2):
                options, mat = stage3_choices(ctx, p0, p1)
                arrays.append(mat)
                groups.append((ctx.cars[p0], ctx.cars[p1], tuple(ctx.cars[o] for o in options)))
                ends.append(ends[-1] + len(options))
            race_meta.append((groups, np.asarray(ends, dtype=np.int32)))
            positions.append(positions[-1] + ends[-1])
        logits = booster_s3.predict(np.vstack(arrays), raw_score=True, num_threads=threads) * inv_t
        for (groups, ends), a, b in zip(race_meta, positions[:-1], positions[1:], strict=True):
            probs = v2.group_softmax(logits[a:b], ends)
            cond_map: dict[tuple[int, int], dict[int, float]] = {}
            for (c1, c2, opt_cars), ga, gb in zip(groups, ends[:-1], ends[1:], strict=True):
                cond_map[(c1, c2)] = {c3: float(p) for c3, p in zip(opt_cars, probs[ga:gb], strict=True)}
            out.append(cond_map)
    return out


def blend_stage3_into_trifecta(
    tri_base: dict[tuple[int, int, int], float],
    s3_cond: dict[tuple[int, int], dict[int, float]],
    *,
    w_s3: float = 0.50,
    mode: str = 'log',
) -> dict[tuple[int, int, int], float]:
    """Replace/blend P(c3 | c1, c2) with Stage-3 specialist while preserving exact P(c1, c2)."""
    if w_s3 <= 0.0 or not s3_cond:
        return dict(tri_base)
    by_pair: dict[tuple[int, int], list[tuple[int, float]]] = defaultdict(list)
    pair_mass: dict[tuple[int, int], float] = defaultdict(float)
    for (c1, c2, c3), p in tri_base.items():
        by_pair[(c1, c2)].append((c3, p))
        pair_mass[(c1, c2)] += p

    out: dict[tuple[int, int, int], float] = {}
    w = min(1.0, max(0.0, float(w_s3)))
    for (c1, c2), items in by_pair.items():
        pm = pair_mass[(c1, c2)]
        if pm <= 0.0:
            continue
        cond_s3 = s3_cond.get((c1, c2))
        if not cond_s3:
            for c3, p in items:
                out[(c1, c2, c3)] = p
            continue
        raw = []
        tot = 0.0
        for c3, p in items:
            pb = max(EPS, p / pm)
            ps = max(EPS, cond_s3.get(c3, pb))
            if mode == 'linear':
                val = (1.0 - w) * pb + w * ps
            else:
                val = (pb ** (1.0 - w)) * (ps ** w)
            raw.append((c3, val))
            tot += val
        inv = pm / tot if tot > 0.0 else 0.0
        for c3, val in raw:
            out[(c1, c2, c3)] = val * inv
    return out


def tune_stage3_blend(
    tri_base_list: list[dict[tuple[int, int, int], float]],
    s3_cond_list: list[dict[tuple[int, int], dict[int, float]]],
    winners_list: list[list[tuple[int, int, int]]],
) -> dict[str, Any]:
    """Tune (mode, w_s3) on calibration races by minimizing exact trifecta log-loss."""
    if not tri_base_list:
        return {'mode': 'log', 'w_s3': 0.0, 'cal_ll': 0.0, 'base_ll': 0.0}

    def eval_cfg(mode: str, w: float) -> float:
        tot = 0.0
        for tb, s3, wins in zip(tri_base_list, s3_cond_list, winners_list, strict=True):
            law = blend_stage3_into_trifecta(tb, s3, w_s3=w, mode=mode)
            tot -= log(max(1e-12, sum(law.get(k, 0.0) for k in wins)))
        return tot / len(tri_base_list)

    base_ll = eval_cfg('log', 0.0)
    best = {'mode': 'log', 'w_s3': 0.0, 'cal_ll': base_ll, 'base_ll': base_ll}
    for mode in ('log', 'linear'):
        res = minimize_scalar(lambda w: eval_cfg(mode, float(w)), bounds=(0.0, 1.0), method='bounded', options={'xatol': 1e-3})
        if float(res.fun) < best['cal_ll']:
            best = {
                'mode': mode,
                'w_s3': round(float(res.x), 4),
                'cal_ll': float(res.fun),
                'base_ll': base_ll,
            }
    return best


def _is_same_line_pair(ctx: ContextV4, c1: int, c2: int) -> bool:
    if ctx.lines is None:
        return False
    pos = {car: i for i, car in enumerate(ctx.cars)}
    i1, i2 = pos.get(c1), pos.get(c2)
    if i1 is None or i2 is None:
        return False
    return bool(
        ctx.lines[i1] == ctx.lines[i2]
        and ctx.static[i1, _IDX_SOLO] != 1.0
        and ctx.static[i2, _IDX_SOLO] != 1.0
    )


def blend_stage3_split(
    ctx: ContextV4,
    tri_base: dict[tuple[int, int, int], float],
    s3_cond: dict[tuple[int, int], dict[int, float]],
    *,
    w_same: float = 0.40,
    w_cross: float = 0.80,
    mode: str = 'linear',
) -> dict[tuple[int, int, int], float]:
    """Blend Stage-3 specialist with separate weights for same-line vs cross-line 1-2 pairs."""
    if not s3_cond or (w_same <= 0.0 and w_cross <= 0.0):
        return dict(tri_base)
    by_pair: dict[tuple[int, int], list[tuple[int, float]]] = defaultdict(list)
    pair_mass: dict[tuple[int, int], float] = defaultdict(float)
    for (c1, c2, c3), p in tri_base.items():
        by_pair[(c1, c2)].append((c3, p))
        pair_mass[(c1, c2)] += p

    pos = {car: i for i, car in enumerate(ctx.cars)}
    out: dict[tuple[int, int, int], float] = {}
    for (c1, c2), items in by_pair.items():
        pm = pair_mass[(c1, c2)]
        if pm <= 0.0:
            continue
        cond_s3 = s3_cond.get((c1, c2))
        if not cond_s3:
            for c3, p in items:
                out[(c1, c2, c3)] = p
            continue
        is_same = False
        if ctx.lines is not None and c1 in pos and c2 in pos:
            i1, i2 = pos[c1], pos[c2]
            is_same = bool(
                ctx.lines[i1] == ctx.lines[i2]
                and ctx.static[i1, _IDX_SOLO] != 1.0
                and ctx.static[i2, _IDX_SOLO] != 1.0
            )
        w = min(1.0, max(0.0, float(w_same if is_same else w_cross)))
        if w <= 0.0:
            for c3, p in items:
                out[(c1, c2, c3)] = p
            continue
        raw = []
        tot = 0.0
        for c3, p in items:
            pb = max(EPS, p / pm)
            ps = max(EPS, cond_s3.get(c3, pb))
            val = ((1.0 - w) * pb + w * ps) if mode == 'linear' else ((pb ** (1.0 - w)) * (ps ** w))
            raw.append((c3, val))
            tot += val
        inv = pm / tot if tot > 0.0 else 0.0
        for c3, val in raw:
            out[(c1, c2, c3)] = val * inv
    return out


def tune_stage3_split_blend(
    ctx_list: list[ContextV4],
    tri_base_list: list[dict[tuple[int, int, int], float]],
    s3_cond_list: list[dict[tuple[int, int], dict[int, float]]],
    winners_list: list[list[tuple[int, int, int]]],
) -> dict[str, Any]:
    """Tune separate (w_same, w_cross) Stage-3 blend weights on calibration races."""
    if not tri_base_list:
        return {'mode': 'linear', 'w_same': 0.0, 'w_cross': 0.0, 'cal_ll': 0.0, 'base_ll': 0.0}
    same_idx, cross_idx = [], []
    for i, (ctx, wins) in enumerate(zip(ctx_list, winners_list, strict=True)):
        w0 = wins[0]
        if _is_same_line_pair(ctx, w0[0], w0[1]):
            same_idx.append(i)
        else:
            cross_idx.append(i)

    def eval_subset(idxs, mode: str, w: float) -> float:
        if not idxs:
            return 0.0
        tot = 0.0
        for i in idxs:
            law = blend_stage3_into_trifecta(tri_base_list[i], s3_cond_list[i], w_s3=w, mode=mode)
            tot -= log(max(1e-12, sum(law.get(k, 0.0) for k in winners_list[i])))
        return tot / len(idxs)

    all_idx = list(range(len(tri_base_list)))
    base_ll = eval_subset(all_idx, 'linear', 0.0)
    best = {'mode': 'linear', 'w_same': 0.0, 'w_cross': 0.0, 'cal_ll': base_ll, 'base_ll': base_ll}
    for mode in ('linear', 'log'):
        rs = minimize_scalar(lambda w: eval_subset(same_idx, mode, float(w)), bounds=(0.0, 1.0), method='bounded', options={'xatol': 1e-3}) if same_idx else None
        rc = minimize_scalar(lambda w: eval_subset(cross_idx, mode, float(w)), bounds=(0.0, 1.0), method='bounded', options={'xatol': 1e-3}) if cross_idx else None
        ws = float(rs.x) if rs is not None else 0.0
        wc = float(rc.x) if rc is not None else 0.0
        tot = 0.0
        for ctx, tb, s3, wins in zip(ctx_list, tri_base_list, s3_cond_list, winners_list, strict=True):
            law = blend_stage3_split(ctx, tb, s3, w_same=ws, w_cross=wc, mode=mode)
            tot -= log(max(1e-12, sum(law.get(k, 0.0) for k in wins)))
        cal_ll = tot / len(tri_base_list)
        if cal_ll < best['cal_ll']:
            best = {
                'mode': mode,
                'w_same': round(ws, 4),
                'w_cross': round(wc, 4),
                'cal_ll': cal_ll,
                'base_ll': base_ll,
            }
    return best


def stage2_choices(ctx: ContextV4, p0: int) -> tuple[tuple[int, ...], np.ndarray]:
    """Build the 142-feature Stage-2 matrix (2nd | 1st=p0) for all remaining riders."""
    options, base_mat = ctx.choices((p0,))
    m = len(options)
    extra = np.full((m, len(STAGE2_EXTRA_FEATURES)), np.nan, dtype=np.float32)

    static = ctx.static
    lines = ctx.lines
    pts = static[:, _IDX_PTS]
    roles = static[:, _IDX_ROLE]
    solos = static[:, _IDX_SOLO]
    straight = float(static[0, _IDX_STRAIGHT]) if (len(static) > 0 and np.isfinite(static[0, _IDX_STRAIGHT])) else 50.0
    straight_scale = straight / 50.0

    l0 = lines[p0] if lines is not None else -1
    r0 = float(roles[p0]) if np.isfinite(roles[p0]) else 0.0
    p0_not_solo = solos[p0] != 1.0

    strongest_rival_leader = -1
    if lines is not None:
        best_rival_pts = -1e9
        for idx in options:
            if lines[idx] != l0 and solos[idx] != 1.0 and roles[idx] == 1.0:
                pv = float(pts[idx]) if np.isfinite(pts[idx]) else -1e8
                if pv > best_rival_pts:
                    best_rival_pts = pv
                    strongest_rival_leader = idx

    rem_pts = [float(pts[i]) if np.isfinite(pts[i]) else NAN for i in options]
    valid_pts = [v for v in rem_pts if isfinite(v)]
    best_rem_pts = max(valid_pts) if valid_pts else NAN
    mean_rem_pts = (sum(valid_pts) / len(valid_pts)) if valid_pts else NAN
    pts_order = sorted(
        range(m),
        key=lambda k: (-(rem_pts[k] if isfinite(rem_pts[k]) else -1e9), ctx.cars[options[k]]),
    )
    pts_rank_map = {k: float(rk) for rk, k in enumerate(pts_order, start=1)}

    rem_t2 = []
    rem_ag = []
    for i in options:
        t2v = float(static[i, _IDX_TOP2]) if np.isfinite(static[i, _IDX_TOP2]) else (
            float(static[i, _IDX_H_TOP2]) if np.isfinite(static[i, _IDX_H_TOP2]) else NAN
        )
        agv = float(static[i, _IDX_H_AGARI]) if np.isfinite(static[i, _IDX_H_AGARI]) else NAN
        rem_t2.append(t2v)
        rem_ag.append(agv)
    valid_t2 = [v for v in rem_t2 if isfinite(v)]
    valid_ag = [v for v in rem_ag if isfinite(v)]
    mean_t2 = (sum(valid_t2) / len(valid_t2)) if valid_t2 else NAN
    mean_ag = (sum(valid_ag) / len(valid_ag)) if valid_ag else NAN

    for k, idx in enumerate(options):
        my_role = float(roles[idx]) if np.isfinite(roles[idx]) else 0.0
        my_line = lines[idx] if lines is not None else -3
        same_l = bool(lines is not None and my_line == l0 and p0_not_solo and solos[idx] != 1.0)
        direct_bante = 1.0 if (same_l and r0 >= 1.0 and my_role == r0 + 1.0) else 0.0
        leader_beaten = 1.0 if (same_l and r0 == 2.0 and my_role == 1.0) else 0.0
        bh = float(static[idx, _IDX_B_HOLD]) if np.isfinite(static[idx, _IDX_B_HOLD]) else 0.40
        third_behind_bante = 1.0 if (same_l and r0 == 2.0 and my_role == 3.0) else 0.0

        extra[k, 0] = direct_bante
        extra[k, 1] = direct_bante * straight_scale
        extra[k, 2] = leader_beaten
        extra[k, 3] = leader_beaten * bh
        extra[k, 4] = third_behind_bante
        extra[k, 5] = 1.0 if idx == strongest_rival_leader else 0.0
        extra[k, 6] = pts_rank_map[k]
        if isfinite(rem_pts[k]) and isfinite(best_rem_pts):
            extra[k, 7] = best_rem_pts - rem_pts[k]
            extra[k, 8] = rem_pts[k] - mean_rem_pts
        if isfinite(rem_t2[k]) and isfinite(mean_t2):
            extra[k, 9] = rem_t2[k] - mean_t2
        if isfinite(rem_ag[k]) and isfinite(mean_ag):
            extra[k, 10] = rem_ag[k] - mean_ag
        if ctx.h2h is not None:
            h_vals = [float(ctx.h2h[idx, o]) for o in options if o != idx and np.isfinite(ctx.h2h[idx, o])]
            if h_vals:
                extra[k, 11] = sum(h_vals) / len(h_vals)

    return options, np.column_stack((base_mat, extra))


def fit_stage2_specialist(
    examples,
    *,
    num_rounds: int = 240,
    learning_rate: float = 0.04,
    num_leaves: int = 31,
    min_data_in_leaf: int = 160,
    feature_fraction: float = 0.80,
    l2: float = 12.0,
    threads: int = 2,
    sample_weights: dict[str, float] | None = None,
) -> lgb.Booster:
    """Fit a dedicated Stage-2 (2nd | 1st) group-softmax LightGBM specialist booster."""
    rows, targets, offsets, row_weights = [], [], [0], []
    for ctx, winners in examples:
        place_of = {car: i for i, car in enumerate(ctx.cars)}
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        base_w = float(sample_weights.get(ctx.race_id, 1.0)) if sample_weights else 1.0
        tie_w = base_w / max(1, len(finish_list))
        for finish in finish_list:
            if not all(c in place_of for c in finish[:2]):
                continue
            p0, p1 = place_of[finish[0]], place_of[finish[1]]
            options, mat = stage2_choices(ctx, p0)
            target = options.index(p1)
            rows.append(mat)
            targets.append(target)
            offsets.append(offsets[-1] + len(options))
            row_weights.extend([tie_w] * len(options))

    x = np.vstack(rows)
    y = np.asarray(targets, dtype=np.int32)
    off = np.asarray(offsets, dtype=np.int32)
    w_arr = np.asarray(row_weights, dtype=np.float64) if sample_weights is not None else None

    def objective(preds, _data):
        probs = v2.group_softmax(preds, off)
        grad = probs.copy()
        grad[off[:-1] + y] -= 1.0
        hess = np.maximum(probs * (1.0 - probs), 1e-6)
        if w_arr is not None:
            grad *= w_arr
            hess *= w_arr
        return grad, hess

    feat_names = (
        FEATURES_V44_STAGE2 if x.shape[1] == len(FEATURES_V44_STAGE2)
        else (FEATURES_V43_STAGE2 if x.shape[1] == len(FEATURES_V43_STAGE2)
              else (FEATURES_V42_STAGE2 if x.shape[1] == len(FEATURES_V42_STAGE2) else FEATURES_V4_STAGE2))
    )
    dataset = lgb.Dataset(
        x,
        label=np.zeros(len(x), dtype=np.float32),
        feature_name=list(feat_names),
        categorical_feature=[feat_names.index(name) for name in CATEGORICAL_V4],
        free_raw_data=True,
    )
    params = {
        'objective': objective,
        'learning_rate': learning_rate,
        'num_leaves': num_leaves,
        'min_data_in_leaf': min_data_in_leaf,
        'feature_fraction': feature_fraction,
        'lambda_l2': l2,
        'num_threads': threads,
        'verbosity': -1,
        'seed': 42,
    }
    return lgb.train(params, dataset, num_boost_round=num_rounds)


def calibrate_stage2_temperature(
    booster_s2: lgb.Booster,
    examples,
    *,
    bounds: tuple[float, float] = (0.4, 3.0),
    threads: int = 2,
) -> float:
    """Calibrate Stage-2 specialist temperature minimizing conditional -log P(c2 | c1)."""
    rows, targets, offsets = [], [], [0]
    for ctx, winners in examples:
        place_of = {car: i for i, car in enumerate(ctx.cars)}
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        for finish in finish_list:
            if not all(c in place_of for c in finish[:2]):
                continue
            p0, p1 = place_of[finish[0]], place_of[finish[1]]
            options, mat = stage2_choices(ctx, p0)
            rows.append(mat)
            targets.append(options.index(p1))
            offsets.append(offsets[-1] + len(options))
    if not targets:
        return 1.0
    logits = booster_s2.predict(np.vstack(rows), raw_score=True, num_threads=threads)
    y = np.asarray(targets, dtype=np.int32)
    off = np.asarray(offsets, dtype=np.int32)

    def nll(temp: float) -> float:
        probs = v2.group_softmax(logits / float(temp), off)
        return float(-np.mean(np.log(np.maximum(probs[off[:-1] + y], 1e-12))))

    res = minimize_scalar(nll, bounds=bounds, method='bounded', options={'xatol': 1e-4})
    return round(float(res.x), 6)


def predict_stage2_conditionals(
    booster_s2: lgb.Booster,
    contexts: list[ContextV4],
    *,
    temperature: float = 1.0,
    batch_size: int = 128,
    threads: int = 2,
) -> list[dict[int, dict[int, float]]]:
    """Batch-predict P_s2(car2 | car1) for every car1 in each race."""
    out: list[dict[int, dict[int, float]]] = []
    inv_t = 1.0 / max(1e-6, float(temperature))
    for start in range(0, len(contexts), batch_size):
        batch = contexts[start:start + batch_size]
        arrays, race_meta, positions = [], [], [0]
        for ctx in batch:
            n = len(ctx.cars)
            groups, ends = [], [0]
            for p0 in range(n):
                options, mat = stage2_choices(ctx, p0)
                arrays.append(mat)
                groups.append((ctx.cars[p0], tuple(ctx.cars[o] for o in options)))
                ends.append(ends[-1] + len(options))
            race_meta.append((groups, np.asarray(ends, dtype=np.int32)))
            positions.append(positions[-1] + ends[-1])
        logits = booster_s2.predict(np.vstack(arrays), raw_score=True, num_threads=threads) * inv_t
        for (groups, ends), a, b in zip(race_meta, positions[:-1], positions[1:], strict=True):
            probs = v2.group_softmax(logits[a:b], ends)
            cond_map: dict[int, dict[int, float]] = {}
            for (c1, opt_cars), ga, gb in zip(groups, ends[:-1], ends[1:], strict=True):
                cond_map[c1] = {c2: float(p) for c2, p in zip(opt_cars, probs[ga:gb], strict=True)}
            out.append(cond_map)
    return out


def blend_stage2_into_trifecta(
    tri_base: dict[tuple[int, int, int], float],
    s2_cond: dict[int, dict[int, float]],
    *,
    w_s2: float = 0.50,
    mode: str = 'linear',
) -> dict[tuple[int, int, int], float]:
    """Blend P(c2 | c1) with Stage-2 specialist while preserving exact P(c1) and P(c3 | c1, c2)."""
    if w_s2 <= 0.0 or not s2_cond:
        return dict(tri_base)
    c1_mass: dict[int, float] = defaultdict(float)
    pair_mass: dict[tuple[int, int], float] = defaultdict(float)
    c1_c2s: dict[int, set[int]] = defaultdict(set)
    for (c1, c2, _), p in tri_base.items():
        c1_mass[c1] += p
        pair_mass[(c1, c2)] += p
        c1_c2s[c1].add(c2)

    w = min(1.0, max(0.0, float(w_s2)))
    pair_scale: dict[tuple[int, int], float] = {}
    for c1, c2_set in c1_c2s.items():
        m1 = c1_mass[c1]
        if m1 <= 0.0:
            continue
        cond = s2_cond.get(c1)
        if not cond:
            for c2 in c2_set:
                pair_scale[(c1, c2)] = 1.0
            continue
        raw = {}
        tot = 0.0
        for c2 in c2_set:
            pb = max(EPS, pair_mass[(c1, c2)] / m1)
            ps = max(EPS, cond.get(c2, pb))
            val = ((1.0 - w) * pb + w * ps) if mode == 'linear' else ((pb ** (1.0 - w)) * (ps ** w))
            raw[c2] = val
            tot += val
        for c2 in c2_set:
            old_pm = pair_mass[(c1, c2)]
            new_pm = (m1 * raw[c2] / tot) if tot > 0.0 else old_pm
            pair_scale[(c1, c2)] = (new_pm / old_pm) if old_pm > 0.0 else 0.0

    return {(c1, c2, c3): p * pair_scale.get((c1, c2), 1.0) for (c1, c2, c3), p in tri_base.items()}


def tune_stage2_blend(
    tri_base_list: list[dict[tuple[int, int, int], float]],
    s2_cond_list: list[dict[int, dict[int, float]]],
    winners_list: list[list[tuple[int, int, int]]],
) -> dict[str, Any]:
    """Tune (mode, w_s2) on calibration races by minimizing exact trifecta log-loss."""
    if not tri_base_list:
        return {'mode': 'linear', 'w_s2': 0.0, 'cal_ll': 0.0, 'base_ll': 0.0}

    def eval_cfg(mode: str, w: float) -> float:
        tot = 0.0
        for tb, s2, wins in zip(tri_base_list, s2_cond_list, winners_list, strict=True):
            law = blend_stage2_into_trifecta(tb, s2, w_s2=w, mode=mode)
            tot -= log(max(1e-12, sum(law.get(k, 0.0) for k in wins)))
        return tot / len(tri_base_list)

    base_ll = eval_cfg('linear', 0.0)
    best = {'mode': 'linear', 'w_s2': 0.0, 'cal_ll': base_ll, 'base_ll': base_ll}
    for mode in ('linear', 'log'):
        res = minimize_scalar(lambda w: eval_cfg(mode, float(w)), bounds=(0.0, 1.0), method='bounded', options={'xatol': 1e-3})
        if float(res.fun) < best['cal_ll']:
            best = {'mode': mode, 'w_s2': round(float(res.x), 4), 'cal_ll': float(res.fun), 'base_ll': base_ll}
    return best


def fit_stage1_specialist(
    examples,
    *,
    num_rounds: int = 240,
    learning_rate: float = 0.04,
    num_leaves: int = 31,
    min_data_in_leaf: int = 160,
    feature_fraction: float = 0.80,
    l2: float = 12.0,
    threads: int = 2,
    sample_weights: dict[str, float] | None = None,
) -> lgb.Booster:
    """Fit a dedicated Stage-1 (1st-place Winner) group-softmax LightGBM booster on BASE_V4."""
    rows, targets, offsets, row_weights = [], [], [0], []
    for ctx, winners in examples:
        place_of = {car: i for i, car in enumerate(ctx.cars)}
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        base_w = float(sample_weights.get(ctx.race_id, 1.0)) if sample_weights else 1.0
        tie_w = base_w / max(1, len(finish_list))
        for finish in finish_list:
            if finish[0] not in place_of:
                continue
            rows.append(ctx.static)
            targets.append(place_of[finish[0]])
            offsets.append(offsets[-1] + len(ctx.cars))
            row_weights.extend([tie_w] * len(ctx.cars))

    x = np.vstack(rows)
    y = np.asarray(targets, dtype=np.int32)
    off = np.asarray(offsets, dtype=np.int32)
    w_arr = np.asarray(row_weights, dtype=np.float64) if sample_weights is not None else None

    def objective(preds, _data):
        probs = v2.group_softmax(preds, off)
        grad = probs.copy()
        grad[off[:-1] + y] -= 1.0
        hess = np.maximum(probs * (1.0 - probs), 1e-6)
        if w_arr is not None:
            grad *= w_arr
            hess *= w_arr
        return grad, hess

    base_names = (
        BASE_V44 if x.shape[1] == len(BASE_V44)
        else (BASE_V43 if x.shape[1] == len(BASE_V43)
              else (BASE_V42 if x.shape[1] == len(BASE_V42) else BASE_V4))
    )
    cat_idx = [base_names.index(name) for name in CATEGORICAL_V4 if name in base_names]
    dataset = lgb.Dataset(
        x,
        label=np.zeros(len(x), dtype=np.float32),
        feature_name=list(base_names),
        categorical_feature=cat_idx,
        free_raw_data=True,
    )
    params = {
        'objective': objective,
        'learning_rate': learning_rate,
        'num_leaves': num_leaves,
        'min_data_in_leaf': min_data_in_leaf,
        'feature_fraction': feature_fraction,
        'lambda_l2': l2,
        'num_threads': threads,
        'verbosity': -1,
        'seed': 42,
    }
    return lgb.train(params, dataset, num_boost_round=num_rounds)


def calibrate_stage1_temperature(
    booster_s1: lgb.Booster,
    examples,
    *,
    bounds: tuple[float, float] = (0.4, 3.0),
    threads: int = 2,
) -> float:
    """Calibrate Stage-1 specialist temperature minimizing -log P(c1)."""
    rows, targets, offsets = [], [], [0]
    for ctx, winners in examples:
        place_of = {car: i for i, car in enumerate(ctx.cars)}
        finish_list = (
            [winners]
            if isinstance(winners, tuple) and len(winners) >= 3 and isinstance(winners[0], int)
            else list(winners)
        )
        for finish in finish_list:
            if finish[0] not in place_of:
                continue
            rows.append(ctx.static)
            targets.append(place_of[finish[0]])
            offsets.append(offsets[-1] + len(ctx.cars))
    if not targets:
        return 1.0
    logits = booster_s1.predict(np.vstack(rows), raw_score=True, num_threads=threads)
    y = np.asarray(targets, dtype=np.int32)
    off = np.asarray(offsets, dtype=np.int32)

    def nll(temp: float) -> float:
        probs = v2.group_softmax(logits / float(temp), off)
        return float(-np.mean(np.log(np.maximum(probs[off[:-1] + y], 1e-12))))

    res = minimize_scalar(nll, bounds=bounds, method='bounded', options={'xatol': 1e-4})
    return round(float(res.x), 6)


def predict_stage1_probs(
    booster_s1: lgb.Booster,
    contexts: list[ContextV4],
    *,
    temperature: float = 1.0,
    threads: int = 2,
) -> list[dict[int, float]]:
    """Batch-predict P_s1(car1) for a list of race contexts."""
    if not contexts:
        return []
    inv_t = 1.0 / max(1e-6, float(temperature))
    x_all = np.vstack([ctx.static for ctx in contexts])
    offsets = np.r_[0, np.cumsum([len(ctx.cars) for ctx in contexts])].astype(np.int32)
    logits = booster_s1.predict(x_all, raw_score=True, num_threads=threads) * inv_t
    probs = v2.group_softmax(logits, offsets)
    return [
        {car: float(p) for car, p in zip(ctx.cars, probs[a:b], strict=True)}
        for ctx, a, b in zip(contexts, offsets[:-1], offsets[1:], strict=True)
    ]


def blend_stage1_into_trifecta(
    tri_base: dict[tuple[int, int, int], float],
    s1_probs: dict[int, float],
    *,
    w_s1: float = 0.50,
    mode: str = 'linear',
) -> dict[tuple[int, int, int], float]:
    """Blend P(c1) with Stage-1 specialist while preserving exact P(c2 | c1) and P(c3 | c1, c2)."""
    if w_s1 <= 0.0 or not s1_probs:
        return dict(tri_base)
    c1_mass: dict[int, float] = defaultdict(float)
    for (c1, _, _), p in tri_base.items():
        c1_mass[c1] += p
    w = min(1.0, max(0.0, float(w_s1)))
    raw = {}
    tot = 0.0
    for c1, m1 in c1_mass.items():
        pb = max(EPS, m1)
        ps = max(EPS, s1_probs.get(c1, pb))
        val = ((1.0 - w) * pb + w * ps) if mode == 'linear' else ((pb ** (1.0 - w)) * (ps ** w))
        raw[c1] = val
        tot += val
    scale = {c1: ((raw[c1] / tot) / c1_mass[c1]) if (tot > 0.0 and c1_mass[c1] > 0.0) else 0.0 for c1 in c1_mass}
    return {(c1, c2, c3): p * scale.get(c1, 1.0) for (c1, c2, c3), p in tri_base.items()}


def tune_stage1_blend(
    tri_base_list: list[dict[tuple[int, int, int], float]],
    s1_prob_list: list[dict[int, float]],
    winners_list: list[list[tuple[int, int, int]]],
) -> dict[str, Any]:
    """Tune (mode, w_s1) on calibration races by minimizing exact trifecta log-loss."""
    if not tri_base_list:
        return {'mode': 'linear', 'w_s1': 0.0, 'cal_ll': 0.0, 'base_ll': 0.0}

    def eval_cfg(mode: str, w: float) -> float:
        tot = 0.0
        for tb, s1, wins in zip(tri_base_list, s1_prob_list, winners_list, strict=True):
            law = blend_stage1_into_trifecta(tb, s1, w_s1=w, mode=mode)
            tot -= log(max(1e-12, sum(law.get(k, 0.0) for k in wins)))
        return tot / len(tri_base_list)

    base_ll = eval_cfg('linear', 0.0)
    best = {'mode': 'linear', 'w_s1': 0.0, 'cal_ll': base_ll, 'base_ll': base_ll}
    for mode in ('linear', 'log'):
        res = minimize_scalar(lambda w: eval_cfg(mode, float(w)), bounds=(0.0, 1.0), method='bounded', options={'xatol': 1e-3})
        if float(res.fun) < best['cal_ll']:
            best = {'mode': mode, 'w_s1': round(float(res.x), 4), 'cal_ll': float(res.fun), 'base_ll': base_ll}
    return best


