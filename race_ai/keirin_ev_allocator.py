"""Expected-value (EV) filter, anti-torigami allocation, and fractional Kelly risk control.

Connects ``keirin_selection_filter`` (S/A/B/C/D + tactical play style) with live/pre-cutoff
odds quotes to produce actionable Japanese-ready staking recommendations:
- ``SOLID_SUJI`` (堅実勝負): synthetic-odds equalized allocation preventing torigami,
  sized via fractional Kelly (1/6 Kelly by default) with per-race stake cap.
- ``TACTICAL_UPSET`` (展開波乱狙い): EV-threshold extraction (default EV >= 1.15) with
  automatic drawdown / losing-streak lot-size reduction safety brake.
- ``STANDARD_BALANCE`` (標準バランス): conservative EV filter (EV >= 1.00) + 1/8 Kelly.
- ``PRE_ODDS_PROVISIONAL`` (朝一事前予想フォールバック): cleanly returns the pre-race
  recommended shortlist (1-12 tickets), calibrated hit probability, and tactical style
  when live odds are not yet available.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from math import floor, fsum, isfinite
import re

SCHEMA = 'RACE_AI_KEIRIN_EV_ALLOCATION_V1'
UNIT_YEN = 100
_TICKET_RE = re.compile(r'^[1-9](?:-[1-9]){1,2}$')


def _need(condition, code):
    if not condition:
        raise ValueError('KEIRIN_EV_ALLOCATOR_' + code)


def _ticket_str(order):
    if isinstance(order, str):
        _need(_TICKET_RE.fullmatch(order) is not None, 'TICKET_STR_INVALID')
        return order
    return '-'.join(str(int(c)) for c in order)


def _round_down_unit(amount_yen: float, unit: int = UNIT_YEN) -> int:
    if not isfinite(amount_yen) or amount_yen <= 0:
        return 0
    return int(floor(amount_yen / unit)) * unit


@dataclass(frozen=True)
class AllocatorConfig:
    bankroll_yen: int = 100_000
    max_race_stake_yen: int = 3_000
    max_bankroll_fraction: float = 0.03
    # Fractional Kelly multipliers (1/4 .. 1/8 range)
    solid_kelly_fraction: float = 0.20      # 1/5 Kelly for high-conviction SOLID_SUJI
    standard_kelly_fraction: float = 0.125  # 1/8 Kelly for STANDARD_BALANCE
    upset_kelly_fraction: float = 0.125     # 1/8 Kelly for TACTICAL_UPSET
    # EV & anti-torigami thresholds
    solid_min_ev: float = 0.85              # Allow slight market vig on high-hit suji if synthetic >= floor
    min_synthetic_odds: float = 1.15        # Prevent torigami (合成オッズ下限)
    standard_min_ev: float = 1.00
    upset_min_ev: float = 1.15              # High-payout EV filter for TACTICAL_UPSET
    odds_drift_discount: float = 0.95       # Conservative 5% drift margin for live odds
    # Safety brake thresholds for consecutive losses / drawdown
    streak_level1: int = 5
    streak_level2: int = 10
    drawdown_level1: float = 0.15
    drawdown_level2: float = 0.25

    def __post_init__(self):
        _need(type(self.bankroll_yen) is int and self.bankroll_yen >= UNIT_YEN, 'BANKROLL_INVALID')
        _need(type(self.max_race_stake_yen) is int and self.max_race_stake_yen >= UNIT_YEN, 'MAX_STAKE_INVALID')
        _need(0.0 < self.max_bankroll_fraction <= 0.20, 'MAX_BANKROLL_FRACTION_INVALID')
        for frac in (self.solid_kelly_fraction, self.standard_kelly_fraction, self.upset_kelly_fraction):
            _need(0.0 < frac <= 0.50, 'KELLY_FRACTION_INVALID')
        _need(0.5 <= self.odds_drift_discount <= 1.0, 'ODDS_DISCOUNT_INVALID')
        _need(self.min_synthetic_odds >= 1.0, 'MIN_SYNTHETIC_ODDS_INVALID')


@dataclass(frozen=True)
class RiskState:
    """Tracks recent drawdown / losing streak for automatic lot-size reduction."""

    consecutive_losses: int = 0
    drawdown_ratio: float = 0.0  # e.g., 0.18 means 18% drawdown from equity peak

    def __post_init__(self):
        _need(type(self.consecutive_losses) is int and self.consecutive_losses >= 0, 'STREAK_INVALID')
        _need(
            type(self.drawdown_ratio) in (int, float)
            and isfinite(self.drawdown_ratio)
            and 0.0 <= self.drawdown_ratio <= 1.0,
            'DRAWDOWN_INVALID',
        )


def risk_multiplier(risk: RiskState, config: AllocatorConfig) -> tuple[float, str | None]:
    """Return ``(multiplier, japanese_safety_note)`` for drawdown / losing-streak braking."""
    if risk.consecutive_losses >= config.streak_level2 or risk.drawdown_ratio >= config.drawdown_level2:
        return 0.25, '安全装置作動（連敗・下落幅大のため投資額を25%へ自動縮小）'
    if risk.consecutive_losses >= config.streak_level1 or risk.drawdown_ratio >= config.drawdown_level1:
        return 0.50, '安全装置作動（連敗・下落幅警戒のため投資額を50%へ自動縮小）'
    return 1.0, None


def _calibrated_ticket_probs(decision: dict) -> list[tuple[str, list[int], float]]:
    """Scale shortlist ticket probabilities proportionally so their sum matches calibrated_set_prob."""
    shortlist = decision['shortlist']
    raw_probs = decision['shortlist_probs']
    cal_set_prob = float(decision['calibrated_set_prob'])
    raw_sum = fsum(raw_probs)
    out = []
    for order, p_raw in zip(shortlist, raw_probs, strict=True):
        if raw_sum > 0:
            p_cal = cal_set_prob * (float(p_raw) / raw_sum)
        else:
            p_cal = cal_set_prob / max(1, len(shortlist))
        out.append((_ticket_str(order), [int(c) for c in order], min(1.0, max(0.0, p_cal))))
    return out


def _normalize_odds_map(odds_map: dict | None) -> dict[str, float]:
    if not odds_map:
        return {}
    clean = {}
    for key, val in odds_map.items():
        t_str = _ticket_str(key)
        if type(val) in (int, float) and isfinite(val) and float(val) >= 1.0:
            clean[t_str] = float(val)
    return clean


def _synthetic_odds(odds_list: list[float]) -> float:
    """Synthetic (combined) odds: ``1 / sum(1 / o_i)``."""
    inv_sum = fsum(1.0 / o for o in odds_list if o > 0)
    return (1.0 / inv_sum) if inv_sum > 0 else 0.0


def _equalize_torigami_free(candidates: list[dict], budget_yen: int) -> list[dict]:
    """Allocate ``budget_yen`` in 100-yen units inversely proportional to odds.

    Ensures every selected ticket achieves a uniform target payout above total stake
    whenever ``synthetic_odds > 1.0`` and ``budget_yen`` is sufficient.
    """
    n = len(candidates)
    if n == 0 or budget_yen < n * UNIT_YEN:
        return []
    inv_weights = [1.0 / c['odds'] for c in candidates]
    inv_total = fsum(inv_weights)
    if inv_total <= 0:
        return []

    stakes = [max(UNIT_YEN, _round_down_unit(budget_yen * (w / inv_total))) for w in inv_weights]
    # Trim excess if rounding/minimum pushed sum above budget_yen
    while sum(stakes) > budget_yen:
        # Reduce highest-stake ticket above 100 yen
        idx = max(range(n), key=lambda i: (stakes[i] > UNIT_YEN, stakes[i], candidates[i]['odds']))
        if stakes[idx] <= UNIT_YEN:
            break
        stakes[idx] -= UNIT_YEN

    # Distribute remaining 100-yen units to ticket with lowest projected payout (raises minimum return)
    remaining = budget_yen - sum(stakes)
    while remaining >= UNIT_YEN:
        idx = min(range(n), key=lambda i: (stakes[i] * candidates[i]['odds'], -candidates[i]['prob']))
        stakes[idx] += UNIT_YEN
        remaining -= UNIT_YEN

    total_stake = sum(stakes)
    allocated = []
    for cand, stake in zip(candidates, stakes, strict=True):
        payout = int(round(stake * cand['odds']))
        allocated.append({
            **cand,
            'stake_yen': stake,
            'expected_payout_yen': payout,
            'net_profit_if_hit_yen': payout - total_stake,
            'is_torigami': payout < total_stake,
        })
    return allocated


def _allocate_kelly_upset(
    candidates: list[dict],
    budget_yen: int,
    *,
    bankroll_yen: int,
    kelly_fraction: float,
    risk_mult: float,
) -> list[dict]:
    """Allocate fractional Kelly stakes per positive-EV ticket, capped by ``budget_yen``."""
    if not candidates or budget_yen < UNIT_YEN:
        return []
    raw_stakes = []
    for c in candidates:
        b = c['effective_odds'] - 1.0
        p = c['prob']
        if b <= 0:
            raw_stakes.append(0.0)
            continue
        full_kelly = max(0.0, (b * p - (1.0 - p)) / b)
        raw_stakes.append(bankroll_yen * full_kelly * kelly_fraction * risk_mult)

    total_raw = fsum(raw_stakes)
    if total_raw <= 0:
        # Fallback: proportional to positive EV edge within budget
        edges = [max(0.01, c['ev'] - 1.0) for c in candidates]
        edge_sum = fsum(edges)
        raw_stakes = [budget_yen * (e / edge_sum) for e in edges]
        total_raw = fsum(raw_stakes)

    scale = min(1.0, budget_yen / total_raw) if total_raw > 0 else 0.0
    stakes = [max(UNIT_YEN, _round_down_unit(s * scale)) for s in raw_stakes]
    while sum(stakes) > budget_yen and len(stakes) > 0:
        # Drop lowest-EV ticket if even 100 yen each exceeds budget
        if all(s <= UNIT_YEN for s in stakes):
            drop_idx = min(range(len(candidates)), key=lambda i: (candidates[i]['ev'], candidates[i]['prob']))
            candidates = [c for i, c in enumerate(candidates) if i != drop_idx]
            stakes = [s for i, s in enumerate(stakes) if i != drop_idx]
        else:
            idx = max(range(len(stakes)), key=lambda i: (stakes[i] > UNIT_YEN, stakes[i]))
            stakes[idx] -= UNIT_YEN

    total_stake = sum(stakes)
    allocated = []
    for cand, stake in zip(candidates, stakes, strict=True):
        payout = int(round(stake * cand['odds']))
        allocated.append({
            **cand,
            'stake_yen': stake,
            'expected_payout_yen': payout,
            'net_profit_if_hit_yen': payout - total_stake,
            'is_torigami': payout < total_stake,
        })
    return allocated


def allocate_race(
    decision: dict,
    *,
    odds_map: dict | None = None,
    config: AllocatorConfig | None = None,
    risk_state: RiskState | None = None,
) -> dict:
    """Compute EV-filtered tickets and yen allocations for one race.

    Supports both live-odds mode and morning pre-odds fallback (``odds_map=None``).
    """
    cfg = config or AllocatorConfig()
    risk = risk_state or RiskState()
    rank = decision['rank']
    play_style = decision.get('play_style', 'SKIP' if rank == 'D' else 'STANDARD_BALANCE')
    play_style_ja = decision.get('play_style_ja', '見送り' if rank == 'D' else '標準バランス')
    tickets = _calibrated_ticket_probs(decision)
    risk_mult, safety_note_ja = risk_multiplier(risk, cfg)

    rank_scale = {'S': 1.0, 'A': 0.75, 'B': 0.50, 'C': 0.25, 'D': 0.0}.get(rank, 0.0)
    hard_cap_yen = min(
        cfg.max_race_stake_yen,
        _round_down_unit(cfg.bankroll_yen * cfg.max_bankroll_fraction),
    )
    race_budget_yen = _round_down_unit(hard_cap_yen * rank_scale * risk_mult)

    base_out = {
        'schema': SCHEMA,
        'race_id': decision.get('race_id'),
        'market': decision['market'],
        'rank': rank,
        'play_style': play_style,
        'play_style_ja': play_style_ja,
        'calibrated_set_prob': float(decision['calibrated_set_prob']),
        'risk_multiplier': risk_mult,
        'safety_note_ja': safety_note_ja,
        'race_budget_cap_yen': race_budget_yen,
    }

    # 1. D-rank SKIP -> never bet
    if rank == 'D' or play_style == 'SKIP' or race_budget_yen < UNIT_YEN:
        return {
            **base_out,
            'status': 'SKIP',
            'status_ja': '見送り',
            'odds_available': False,
            'total_stake_yen': 0,
            'synthetic_odds': None,
            'portfolio_ev': None,
            'picks': [],
            'summary_ja': decision.get('reason_ja', '見送り対象のため投資なし'),
        }

    clean_odds = _normalize_odds_map(odds_map)

    # 2. Pre-odds fallback (朝一事前予想フェーズ)
    if not clean_odds:
        provisional_picks = [
            {
                'ticket': t_str,
                'order': order,
                'prob': round(prob, 6),
                'odds': None,
                'ev': None,
                'stake_yen': None,
                'expected_payout_yen': None,
                'is_torigami': False,
            }
            for t_str, order, prob in tickets
        ]
        return {
            **base_out,
            'status': 'PRE_ODDS_PROVISIONAL',
            'status_ja': 'オッズ発表待ち（事前推奨）',
            'odds_available': False,
            'total_stake_yen': 0,
            'synthetic_odds': None,
            'portfolio_ev': None,
            'picks': provisional_picks,
            'summary_ja': (
                f"直前オッズ未取得のため事前推奨{len(provisional_picks)}点を表示"
                f"（上限予算{race_budget_yen:,}円／オッズ確定後に自動配分）"
            ),
        }

    # 3. Enrich tickets with live odds & conservative drift-discounted EV
    enriched = []
    for t_str, order, prob in tickets:
        quote = clean_odds.get(t_str)
        if quote is None:
            continue
        eff_odds = max(1.0, quote * cfg.odds_drift_discount)
        raw_ev = prob * quote
        conservative_ev = prob * eff_odds
        enriched.append({
            'ticket': t_str,
            'order': order,
            'prob': round(prob, 6),
            'odds': round(quote, 2),
            'effective_odds': round(eff_odds, 4),
            'ev': round(raw_ev, 4),
            'conservative_ev': round(conservative_ev, 4),
        })

    if not enriched:
        return {
            **base_out,
            'status': 'HOLD_ODDS_UNMATCHED',
            'status_ja': 'オッズ照合待ち',
            'odds_available': False,
            'total_stake_yen': 0,
            'synthetic_odds': None,
            'portfolio_ev': None,
            'picks': [],
            'summary_ja': '推奨買い目のオッズが取得できていないため配分を保留',
        }

    # 4. Mode-specific filtering & allocation
    if play_style == 'TACTICAL_UPSET':
        # Extract high-payout tickets meeting EV >= upset_min_ev
        qualified = [c for c in enriched if c['conservative_ev'] >= cfg.upset_min_ev]
        qualified.sort(key=lambda c: (-c['conservative_ev'], -c['prob'], c['ticket']))
        if not qualified:
            return {
                **base_out,
                'status': 'SKIP_LOW_EV',
                'status_ja': '見送り（期待値不足）',
                'odds_available': True,
                'total_stake_yen': 0,
                'synthetic_odds': None,
                'portfolio_ev': None,
                'picks': [],
                'summary_ja': f"展開波乱狙い条件（期待値{cfg.upset_min_ev:.2f}以上）を満たす買い目がなく見送り",
            }
        allocated = _allocate_kelly_upset(
            qualified,
            race_budget_yen,
            bankroll_yen=cfg.bankroll_yen,
            kelly_fraction=cfg.upset_kelly_fraction,
            risk_mult=risk_mult,
        )
    else:
        # SOLID_SUJI or STANDARD_BALANCE: anti-torigami equalized allocation + fractional Kelly budget
        min_ev = cfg.solid_min_ev if play_style == 'SOLID_SUJI' else cfg.standard_min_ev
        kelly_frac = (
            cfg.solid_kelly_fraction if play_style == 'SOLID_SUJI' else cfg.standard_kelly_fraction
        )
        qualified = [c for c in enriched if c['conservative_ev'] >= min_ev]
        # Prune lowest-odds / lowest-EV items iteratively if synthetic odds < min_synthetic_odds
        while len(qualified) > 1 and _synthetic_odds([c['odds'] for c in qualified]) < cfg.min_synthetic_odds:
            drop_idx = min(range(len(qualified)), key=lambda i: (qualified[i]['conservative_ev'], qualified[i]['odds']))
            qualified.pop(drop_idx)

        if not qualified:
            return {
                **base_out,
                'status': 'SKIP_LOW_EV',
                'status_ja': '見送り（期待値不足）',
                'odds_available': True,
                'total_stake_yen': 0,
                'synthetic_odds': None,
                'portfolio_ev': None,
                'picks': [],
                'summary_ja': f"期待値基準（{min_ev:.2f}以上）を満たす買い目がなく見送り",
            }

        synth = _synthetic_odds([c['odds'] for c in qualified])
        if synth < cfg.min_synthetic_odds:
            return {
                **base_out,
                'status': 'SKIP_TORIGAMI',
                'status_ja': '見送り（トリガミ回避）',
                'odds_available': True,
                'total_stake_yen': 0,
                'synthetic_odds': round(synth, 2),
                'portfolio_ev': None,
                'picks': [],
                'summary_ja': f"合成オッズ{synth:.2f}倍が下限（{cfg.min_synthetic_odds:.2f}倍）未満のためトリガミ回避で見送り",
            }

        # Fractional Kelly sizing on the combined synthetic bet
        set_p = min(0.99, fsum(c['prob'] for c in qualified))
        eff_synth = max(1.01, synth * cfg.odds_drift_discount)
        b_synth = eff_synth - 1.0
        kelly_edge = max(0.0, (b_synth * set_p - (1.0 - set_p)) / b_synth)
        kelly_budget = _round_down_unit(cfg.bankroll_yen * kelly_edge * kelly_frac * risk_mult)
        # Floor at minimum needed for 100 yen/ticket when rank is S/A and synthetic odds pass
        min_needed = len(qualified) * UNIT_YEN
        effective_budget = min(race_budget_yen, max(min_needed, kelly_budget))
        if effective_budget < min_needed:
            # Trim to fit budget while preserving highest-probability picks
            qualified = qualified[: max(1, race_budget_yen // UNIT_YEN)]
            effective_budget = min(race_budget_yen, max(len(qualified) * UNIT_YEN, kelly_budget))

        allocated = _equalize_torigami_free(qualified, effective_budget)
        if not allocated or any(p['is_torigami'] for p in allocated):
            return {
                **base_out,
                'status': 'SKIP_TORIGAMI',
                'status_ja': '見送り（トリガミ回避）',
                'odds_available': True,
                'total_stake_yen': 0,
                'synthetic_odds': round(_synthetic_odds([c['odds'] for c in qualified]), 2),
                'portfolio_ev': None,
                'picks': [],
                'summary_ja': '100円単位の配分でトリガミを解消できないため見送り',
            }

    total_stake = sum(p['stake_yen'] for p in allocated)
    synth_final = _synthetic_odds([p['odds'] for p in allocated])
    portfolio_ev = (
        fsum(p['prob'] * p['stake_yen'] * p['odds'] for p in allocated) / total_stake
        if total_stake > 0 else 0.0
    )

    note_suffix = f"／{safety_note_ja}" if safety_note_ja else ''
    return {
        **base_out,
        'status': 'ALLOCATED',
        'status_ja': '配分確定',
        'odds_available': True,
        'total_stake_yen': total_stake,
        'synthetic_odds': round(synth_final, 2),
        'portfolio_ev': round(portfolio_ev, 3),
        'picks': allocated,
        'summary_ja': (
            f"{len(allocated)}点・合計{total_stake:,}円"
            f"（合成オッズ{synth_final:.2f}倍／期待値{portfolio_ev:.2f}{note_suffix}）"
        ),
    }
