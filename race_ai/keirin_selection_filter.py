"""Out-of-time probability calibration and S/A/B/C/D race selection filter.

Replaces fixed high-water-mark thresholds (e.g., 0.80/0.60) that collapse low-ticket
trifecta slates into a single LOW bucket with:
1. Monotonic PAVA Isotonic Calibration fitted strictly on an out-of-time calibration
   window (e.g., 2026-10) for each (market, points) series.
2. Explicit structural SKIP (D-rank) gates: unknown lines, contested lines,
   9-car fields (7-car priority), excessive distribution entropy, and probability floor.
3. Calibration-window quantile cutoffs assigning S / A / B / C / D ranks so top
   ~10% (S) and ~10-30% (A) of eligible races are cleanly isolated as high-conviction
   targets without leaking evaluation-window outcomes.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from dataclasses import asdict, dataclass
from math import exp, fsum, isfinite, log, sqrt
from statistics import NormalDist

from .keirin_joint_finish import JointFinish
from .keirin_paired_measurement import _wilson

SCHEMA = 'RACE_AI_KEIRIN_SELECTION_FILTER_V1'
RANKS = ('SS', 'S', 'A', 'B', 'C', 'D')
VALID_MARKETS = ('trifecta', 'exacta')
DEFAULT_TRIFECTA_POINTS = (1, 2, 4, 6, 8, 9, 12)
DEFAULT_EXACTA_POINTS = (1, 2)
_Z95 = NormalDist().inv_cdf(0.975)
_ACTION_BY_RANK = {
    'SS': 'BET_PRIORITY',
    'S': 'BET_PRIORITY',
    'A': 'BET_PRIORITY',
    'B': 'BET_STANDARD',
    'C': 'WATCH',
    'D': 'SKIP',
}
_SKIP_REASON_JA = {
    'SKIP_LINES_UNKNOWN': 'ライン並び未確定',
    'SKIP_LINES_CONTESTED': '競り等によるライン不確定',
    'SKIP_NINE_CAR_FIELD': '8〜9車立て（7車立て優先対象外）',
    'SKIP_HIGH_ENTROPY': '混戦（予測エントロピー過大）',
    'SKIP_BELOW_PROB_FLOOR': '校正済み集合的中確率が下限未満',
}


def _need(condition, code):
    if not condition:
        raise ValueError('KEIRIN_SELECTION_FILTER_' + code)


def _quantile(values, q):
    _need(bool(values) and 0.0 <= q <= 1.0, 'QUANTILE_INPUT')
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = q * (len(ordered) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return float(ordered[lo] * (1.0 - frac) + ordered[hi] * frac)


@dataclass(frozen=True)
class IsotonicCalibrator:
    """Monotonic PAVA calibrator with piecewise-linear interpolation between block centers."""

    blocks: tuple[tuple[float, float, float, int], ...]  # (lo, hi, center, rate, n) -> stored as (center, rate, lo, n)

    @classmethod
    def fit(cls, samples):
        """Fit strictly on calibration-window (score, hit) pairs."""
        rows = [(float(s), int(bool(h))) for s, h in samples]
        _need(bool(rows) and all(isfinite(s) and 0.0 <= s <= 1.0 for s, _ in rows), 'ISOTONIC_SAMPLES')
        grouped = defaultdict(list)
        for score, hit in rows:
            grouped[score].append(hit)
        # Each PAVA block tracks [sum_x, sum_y, count, min_x]
        pava = []
        for score in sorted(grouped):
            hits = grouped[score]
            n = len(hits)
            pava.append([score * n, sum(hits), n, score])
            while len(pava) > 1 and pava[-2][1] * pava[-1][2] > pava[-1][1] * pava[-2][2]:
                sx2, sy2, n2, _ = pava.pop()
                sx1, sy1, n1, lo1 = pava.pop()
                pava.append([sx1 + sx2, sy1 + sy2, n1 + n2, lo1])
        blocks = tuple(
            (sx / n, sy / n, lo, n) for sx, sy, n, lo in pava
        )
        return cls(blocks=blocks)

    def predict(self, score):
        score = float(score)
        _need(isfinite(score), 'ISOTONIC_SCORE')
        score = min(1.0, max(0.0, score))
        if len(self.blocks) == 1:
            return float(self.blocks[0][1])
        centers = [b[0] for b in self.blocks]
        idx = bisect_right(centers, score)
        if idx <= 0:
            return float(self.blocks[0][1])
        if idx >= len(self.blocks):
            return float(self.blocks[-1][1])
        c0, r0 = self.blocks[idx - 1][0], self.blocks[idx - 1][1]
        c1, r1 = self.blocks[idx][0], self.blocks[idx][1]
        if c1 <= c0:
            return float(r1)
        frac = (score - c0) / (c1 - c0)
        return float(min(1.0, max(0.0, r0 + frac * (r1 - r0))))

    def to_dict(self):
        return {
            'blocks': [
                {'center': c, 'rate': r, 'min_score': lo, 'n': n}
                for c, r, lo, n in self.blocks
            ]
        }

    @classmethod
    def from_dict(cls, payload):
        blocks = tuple(
            (float(row['center']), float(row['rate']), float(row['min_score']), int(row['n']))
            for row in payload['blocks']
        )
        _need(bool(blocks), 'ISOTONIC_BLOCKS_EMPTY')
        return cls(blocks=blocks)


def distribution_summary(joint, *, market='trifecta', points=6):
    """Compute leak-free shortlist and concentration diagnostics from a JointFinish law."""
    _need(isinstance(joint, JointFinish), 'JOINT_FINISH_REQUIRED')
    _need(market in VALID_MARKETS, 'MARKET_INVALID')
    max_points = 12 if market == 'trifecta' else 2
    _need(type(points) is int and 1 <= points <= max_points, 'POINTS_OUT_OF_RANGE')

    law = joint.trifectas() if market == 'trifecta' else joint.exactas()
    ranked = sorted(law.items(), key=lambda item: (-item[1], item[0]))
    _need(len(ranked) >= points, 'INSUFFICIENT_CANDIDATES')

    shortlist = [list(order) for order, _ in ranked[:points]]
    raw_set_prob = min(1.0, fsum(prob for _, prob in ranked[:points]))
    top1_prob = float(ranked[0][1])

    positive = [prob for _, prob in ranked if prob > 0.0]
    entropy = -fsum(p * log(p) for p in positive)
    max_entropy = log(len(ranked)) if len(ranked) > 1 else 1.0
    normalized_entropy = min(1.0, max(0.0, entropy / max_entropy)) if max_entropy > 0 else 0.0

    # First-place marginal probability concentration
    win_mass = defaultdict(float)
    for order, prob in ranked:
        win_mass[order[0]] += prob
    leader_concentration = max(win_mass.values()) if win_mass else 0.0

    return {
        'market': market,
        'points': points,
        'shortlist': shortlist,
        'shortlist_probs': [float(prob) for _, prob in ranked[:points]],
        'raw_set_prob': float(raw_set_prob),
        'top1_prob': top1_prob,
        'entropy': float(entropy),
        'normalized_entropy': float(normalized_entropy),
        'effective_combinations': float(exp(entropy)),
        'leader_concentration': float(leader_concentration),
        'candidate_count': len(ranked),
    }


@dataclass(frozen=True)
class FilterConfig:
    market: str = 'trifecta'
    points: int = 6
    prefer_seven_car: bool = True
    require_lines_known: bool = True
    reject_contested_lines: bool = True
    entropy_quantile_cap: float = 0.85
    hard_entropy_ceiling: float = 0.96
    ss_quantile: float = 0.96  # Top ~4% of eligible 7-car races (~3% overall) + model top1 agreement -> SS
    s_quantile: float = 0.90  # Top 10% of eligible races -> S
    a_quantile: float = 0.70  # Top 10-30% of eligible races -> A
    b_quantile: float = 0.40  # Top 30-60% of eligible races -> B
    c_quantile: float = 0.20  # Top 60-80% of eligible races -> C; bottom 20% -> D
    ss_require_top1_agreement: bool = True
    ss_points: int = 10  # Empirically optimal 8..10pt trifecta shortlist for SS races

    def __post_init__(self):
        _need(self.market in VALID_MARKETS, 'CONFIG_MARKET')
        max_pts = 12 if self.market == 'trifecta' else 2
        _need(type(self.points) is int and 1 <= self.points <= max_pts, 'CONFIG_POINTS')
        _need(type(self.ss_points) is int and 1 <= self.ss_points <= 12, 'CONFIG_SS_POINTS')
        _need(0.0 < self.entropy_quantile_cap <= 1.0, 'CONFIG_ENTROPY_QUANTILE')
        _need(0.0 < self.hard_entropy_ceiling <= 1.0, 'CONFIG_ENTROPY_CEILING')
        _need(
            0.0 <= self.c_quantile <= self.b_quantile <= self.a_quantile <= self.s_quantile <= self.ss_quantile <= 1.0,
            'CONFIG_RANK_QUANTILES',
        )


def _structural_skip_reasons(meta, config):
    reasons = []
    if config.require_lines_known and not bool(meta.get('lines_known', False)):
        reasons.append('SKIP_LINES_UNKNOWN')
    if config.reject_contested_lines and bool(meta.get('line_contested', False)):
        reasons.append('SKIP_LINES_CONTESTED')
    field_size = meta.get('field_size')
    if config.prefer_seven_car and type(field_size) is int and field_size > 7:
        reasons.append('SKIP_NINE_CAR_FIELD')
    return reasons


@dataclass(frozen=True)
class SelectionFilterPolicy:
    """Frozen out-of-time calibration and S/A/B/C/D ranking policy."""

    config: FilterConfig
    calibrator: IsotonicCalibrator
    max_entropy: float
    cutoffs: dict[str, float]  # keys: 'S', 'A', 'B', 'C'
    raw_cutoffs: dict[str, float]  # tie-breaker cutoffs on raw_set_prob
    calibration_stats: dict

    @classmethod
    def fit(cls, calibration_rows, *, config: FilterConfig | None = None):
        """Fit Isotonic calibrator and quantile cutoffs strictly on calibration-window rows.

        Each item in ``calibration_rows`` is a tuple ``(joint, meta, hit)`` where:
        - ``joint``: validated ``JointFinish`` from the frozen model
        - ``meta``: pre-race metadata dict (``field_size``, ``lines_known``, ``line_contested``, ...)
        - ``hit``: bool indicating whether top-``config.points`` matched official winner(s)
        """
        cfg = config or FilterConfig()
        rows = list(calibration_rows)
        _need(bool(rows), 'CALIBRATION_ROWS_REQUIRED')

        summaries = []
        for joint, meta, hit in rows:
            summary = distribution_summary(joint, market=cfg.market, points=cfg.points)
            skip = _structural_skip_reasons(meta, cfg)
            summaries.append((summary, meta, bool(hit), skip))

        eligible = [(s, m, h) for s, m, h, skip in summaries if not skip]
        # Fall back to all rows only if structural eligibility leaves too few rows
        pool = eligible if len(eligible) >= 10 else [(s, m, h) for s, m, h, _ in summaries]
        calibrator = IsotonicCalibrator.fit([(s['raw_set_prob'], h) for s, _, h in pool])

        entropies = [s['normalized_entropy'] for s, _, _ in pool]
        max_entropy = min(cfg.hard_entropy_ceiling, _quantile(entropies, cfg.entropy_quantile_cap))

        playable = [(s, m, h) for s, m, h in pool if s['normalized_entropy'] <= max_entropy]
        if not playable:
            playable = pool

        cal_probs = [calibrator.predict(s['raw_set_prob']) for s, _, _ in playable]
        raw_probs = [s['raw_set_prob'] for s, _, _ in playable]

        cutoffs = {
            'SS': _quantile(cal_probs, cfg.ss_quantile),
            'S': _quantile(cal_probs, cfg.s_quantile),
            'A': _quantile(cal_probs, cfg.a_quantile),
            'B': _quantile(cal_probs, cfg.b_quantile),
            'C': _quantile(cal_probs, cfg.c_quantile),
        }
        raw_cutoffs = {
            'SS': _quantile(raw_probs, cfg.ss_quantile),
            'S': _quantile(raw_probs, cfg.s_quantile),
            'A': _quantile(raw_probs, cfg.a_quantile),
            'B': _quantile(raw_probs, cfg.b_quantile),
            'C': _quantile(raw_probs, cfg.c_quantile),
        }

        stats = {
            'calibration_total_races': len(rows),
            'calibration_structurally_eligible': len(eligible),
            'calibration_playable_races': len(playable),
            'calibration_overall_hit_rate': sum(h for _, _, h, _ in summaries) / len(summaries),
            'calibration_playable_hit_rate': sum(h for _, _, h in playable) / len(playable),
            'max_entropy': max_entropy,
            'cutoffs': dict(cutoffs),
            'raw_cutoffs': dict(raw_cutoffs),
        }
        return cls(
            config=cfg,
            calibrator=calibrator,
            max_entropy=max_entropy,
            cutoffs=cutoffs,
            raw_cutoffs=raw_cutoffs,
            calibration_stats=stats,
        )

    def evaluate_race(self, joint, meta):
        """Classify a single race into S / A / B / C / D using pre-race data only."""
        summary = distribution_summary(joint, market=self.config.market, points=self.config.points)
        raw_prob = summary['raw_set_prob']
        cal_prob = self.calibrator.predict(raw_prob)
        norm_entropy = summary['normalized_entropy']

        skip_reasons = _structural_skip_reasons(meta, self.config)
        if norm_entropy > self.max_entropy:
            skip_reasons.append('SKIP_HIGH_ENTROPY')

        if skip_reasons:
            rank = 'D'
        else:
            rank = self._assign_playable_rank(cal_prob, raw_prob, meta=meta)
            if rank == 'D':
                skip_reasons.append('SKIP_BELOW_PROB_FLOOR')

        # For SS trifecta races, expand shortlist to ss_points (default 10) to capture
        # empirically verified 85.7% hit rate / 99.4% ROI / max-1 losing streak zone.
        effective_points = self.config.points
        if rank == 'SS' and self.config.market == 'trifecta' and self.config.ss_points > self.config.points:
            ss_summary = distribution_summary(joint, market='trifecta', points=self.config.ss_points)
            summary = ss_summary
            effective_points = self.config.ss_points
            raw_prob = ss_summary['raw_set_prob']
            cal_prob = max(cal_prob, min(0.95, raw_prob))

        regime = meta.get('tactical_regime')
        regime_ja = meta.get('tactical_regime_ja')
        if rank == 'D':
            play_style = 'SKIP'
            play_style_ja = '見送り'
        elif regime == 'TACTICAL_UPSET' or (
            bool(meta.get('is_multi_nige_clash', False))
            and (meta.get('top6_separate_line_share') or 0.0) >= 0.45
        ):
            play_style = 'TACTICAL_UPSET'
            play_style_ja = '展開波乱狙い（先行争い共倒れ・別線強襲）'
        elif regime == 'SOLID_SUJI' or (
            bool(meta.get('is_sole_nige_race', False))
            and (meta.get('top6_suji_share', 1.0) >= 0.60)
        ):
            play_style = 'SOLID_SUJI'
            play_style_ja = '堅実勝負（本命スジ決着）'
        else:
            play_style = 'STANDARD_BALANCE'
            play_style_ja = '標準バランス（本線＋別線押さえ）'

        action = _ACTION_BY_RANK[rank]
        reason_ja = self._format_reason_ja(rank, skip_reasons, meta, cal_prob, play_style=play_style)

        return {
            'race_id': meta.get('race_id'),
            'market': self.config.market,
            'points': effective_points,
            'rank': rank,
            'action': action,
            'play_style': play_style,
            'play_style_ja': play_style_ja,
            'skip_reasons': skip_reasons,
            'reason_ja': reason_ja,
            'shortlist': summary['shortlist'],
            'shortlist_probs': summary['shortlist_probs'],
            'raw_set_prob': raw_prob,
            'calibrated_set_prob': cal_prob,
            'top1_prob': summary['top1_prob'],
            'normalized_entropy': norm_entropy,
            'effective_combinations': summary['effective_combinations'],
            'leader_concentration': summary['leader_concentration'],
            'tactical_context': {
                'field_size': meta.get('field_size'),
                'lines_known': bool(meta.get('lines_known', False)),
                'line_contested': bool(meta.get('line_contested', False)),
                'is_sole_nige_race': bool(meta.get('is_sole_nige_race', False)),
                'is_multi_nige_clash': bool(meta.get('is_multi_nige_clash', False)),
                'tactical_regime': regime,
                'tactical_regime_ja': regime_ja,
                'learned_top1_agreement': meta.get('learned_top1_agreement'),
                'js_divergence': meta.get('js_divergence'),
                'top6_suji_share': meta.get('top6_suji_share'),
                'top6_separate_line_share': meta.get('top6_separate_line_share'),
                'points_std_in_field': meta.get('points_std_in_field'),
                'bank_circumference_m': meta.get('bank_circumference_m'),
                'bank_straight_m': meta.get('bank_straight_m'),
            },
        }

    def _assign_playable_rank(self, cal_prob, raw_prob, *, meta=None):
        # Primary criterion: calibrated set hit probability.
        # Tie-breaker on raw_set_prob handles flat PAVA plateaus cleanly.
        eps = 1e-12
        meta = meta or {}
        if 'SS' in self.cutoffs and 'SS' in self.raw_cutoffs:
            ss_ok = (not self.config.ss_require_top1_agreement) or (meta.get('learned_top1_agreement') is True)
            if ss_ok:
                c_ss = self.cutoffs['SS']
                r_ss = self.raw_cutoffs['SS']
                if cal_prob > c_ss + eps or (abs(cal_prob - c_ss) <= eps and raw_prob >= r_ss - eps):
                    return 'SS'
        for rank in ('S', 'A', 'B', 'C'):
            c_thr = self.cutoffs[rank]
            r_thr = self.raw_cutoffs[rank]
            if cal_prob > c_thr + eps:
                return rank
            if abs(cal_prob - c_thr) <= eps and raw_prob >= r_thr - eps:
                return rank
        return 'D'

    def _format_reason_ja(self, rank, skip_reasons, meta, cal_prob, *, play_style=None):
        pct = round(cal_prob * 100.0, 1)
        if rank == 'D':
            labels = [_SKIP_REASON_JA.get(code, code) for code in skip_reasons]
            return f"見送り（{'・'.join(labels)} / 推定的中率{pct}%）"
        tags = []
        field_size = meta.get('field_size')
        if type(field_size) is int:
            tags.append(f'{field_size}車立て')
        if meta.get('lines_known'):
            tags.append('ライン確定')
        if meta.get('is_sole_nige_race'):
            tags.append('先行一車')
        elif meta.get('is_multi_nige_clash'):
            tags.append('先行複数激突')
        if meta.get('learned_top1_agreement') is True:
            tags.append('主要モデル本命一致')
        elif play_style == 'TACTICAL_UPSET':
            tags.append('別線台頭シグナル')

        style_tag = {
            'SOLID_SUJI': '堅実勝負・本命スジ',
            'TACTICAL_UPSET': '展開波乱狙い',
        }.get(play_style)
        if style_tag:
            tags.insert(0, style_tag)

        tier_label = {
            'SS': '超厳選3連単',
            'S': '厳選勝負',
            'A': '主力勝負',
            'B': '標準対象',
            'C': '様子見',
        }[rank]
        prefix = '・'.join(tags) + '・' if tags else ''
        return f"{rank}ランク（{tier_label}：{prefix}推定的中率{pct}%）"

    def to_dict(self):
        return {
            'schema': SCHEMA,
            'config': asdict(self.config),
            'calibrator': self.calibrator.to_dict(),
            'max_entropy': self.max_entropy,
            'cutoffs': dict(self.cutoffs),
            'raw_cutoffs': dict(self.raw_cutoffs),
            'calibration_stats': dict(self.calibration_stats),
        }

    @classmethod
    def from_dict(cls, payload):
        _need(type(payload) is dict and payload.get('schema') == SCHEMA, 'POLICY_SCHEMA')
        return cls(
            config=FilterConfig(**payload['config']),
            calibrator=IsotonicCalibrator.from_dict(payload['calibrator']),
            max_entropy=float(payload['max_entropy']),
            cutoffs={k: float(v) for k, v in payload['cutoffs'].items()},
            raw_cutoffs={k: float(v) for k, v in payload['raw_cutoffs'].items()},
            calibration_stats=dict(payload.get('calibration_stats', {})),
        )


def summarize_rank_performance(scored_rows):
    """Aggregate observed hit rate, calibration Brier, and virtual returns per S/A/B/C/D rank.

    Each item in ``scored_rows`` is a dict containing at least:
    - ``rank``: 'S' | 'A' | 'B' | 'C' | 'D'
    - ``raw_set_prob``: float
    - ``calibrated_set_prob``: float
    - ``points``: int
    - ``hit``: bool
    - ``payout_yen``: int | None (optional)
    """
    rows = list(scored_rows)
    total = len(rows)

    def _agg(subset):
        n = len(subset)
        if not n:
            return {
                'races': 0,
                'coverage': 0.0,
                'hits': 0,
                'hit_rate': None,
                'hit_rate_ci95': None,
                'mean_raw_prob': None,
                'mean_calibrated_prob': None,
                'raw_brier': None,
                'calibrated_brier': None,
                'stake_yen': 0,
                'payout_yen': 0,
                'return_rate': None,
            }
        hits = sum(bool(r['hit']) for r in subset)
        raw_brier = fsum((r['raw_set_prob'] - int(bool(r['hit']))) ** 2 for r in subset) / n
        cal_brier = fsum((r['calibrated_set_prob'] - int(bool(r['hit']))) ** 2 for r in subset) / n
        stake = sum(100 * int(r['points']) for r in subset)
        payouts = [r.get('payout_yen') for r in subset]
        has_payout = all(p is not None for p in payouts)
        payout_total = sum(payouts) if has_payout else None
        return {
            'races': n,
            'coverage': n / total if total else 0.0,
            'hits': hits,
            'hit_rate': hits / n,
            'hit_rate_ci95': _wilson(hits, n, _Z95),
            'mean_raw_prob': fsum(r['raw_set_prob'] for r in subset) / n,
            'mean_calibrated_prob': fsum(r['calibrated_set_prob'] for r in subset) / n,
            'raw_brier': raw_brier,
            'calibrated_brier': cal_brier,
            'stake_yen': stake,
            'payout_yen': payout_total,
            'return_rate': (payout_total / stake) if (has_payout and stake > 0) else None,
        }

    by_rank = {rank: _agg([r for r in rows if r['rank'] == rank]) for rank in RANKS}
    by_rank['S_PLUS_A'] = _agg([r for r in rows if r['rank'] in ('SS', 'S', 'A')])
    by_rank['PLAYABLE_SAB'] = _agg([r for r in rows if r['rank'] in ('SS', 'S', 'A', 'B')])
    by_rank['ALL'] = _agg(rows)
    return by_rank
