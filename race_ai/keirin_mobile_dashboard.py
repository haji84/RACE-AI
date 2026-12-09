"""Mobile-first 100% Japanese Keirin dashboard JSON builder and strict UI sanitizer.

Transforms ``keirin_selection_filter`` + ``keirin_ev_allocator`` outputs and optional
race settlement results into a lightweight JSON payload (``web/keirin_mobile/data/latest.json``)
for one-handed smartphone viewing.

Guarantees:
- Zero English model IDs, SHA-256 hashes, source paths, or raw technical tokens in any
  user-facing display field.
- Complete 3-tab data structure:
  1. 本日の勝負レース (S / A priority cards)
  2. 全レース・結果照合 (venue & status filterable list with hit/miss/skip badges)
  3. 収支・成績分析 (daily & cumulative ROI, hit rate, S/A/B/C/D and play-style summaries)
"""
from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
import re

from . import keirin_ev_allocator as allocator

_HEX64_RE = re.compile(r'\b[0-9a-fA-F]{64}\b')
_FORBIDDEN_DISPLAY_RE = re.compile(
    r'(?:keirin-conditional-order|keirin-stacking|chatgpt-dt-r1|multisport-|'
    r'line-tactical-six-phase|marks-ordinal-plus|gorical-motion|'
    r'SOLID_SUJI|TACTICAL_UPSET|STANDARD_BALANCE|PRE_ODDS_PROVISIONAL|'
    r'BET_PRIORITY|SKIP_LINES|SKIP_NINE|SKIP_HIGH_ENTROPY|HOLD_CALIBRATION|'
    r'RACE_AI_|\.py\b|sha256|log_loss|brier)',
    re.IGNORECASE,
)

_RANK_META = {
    'SS': {'rank_label': 'SSランク', 'rank_title': '超厳選3連単（8〜10点）', 'is_priority': True},
    'S': {'rank_label': 'Sランク', 'rank_title': '厳選2点勝負', 'is_priority': True},
    'A': {'rank_label': 'Aランク', 'rank_title': '主力勝負（2〜6点）', 'is_priority': True},
    'B': {'rank_label': 'Bランク', 'rank_title': '標準対象', 'is_priority': False},
    'C': {'rank_label': 'Cランク', 'rank_title': '様子見', 'is_priority': False},
    'D': {'rank_label': 'Dランク', 'rank_title': '見送り', 'is_priority': False},
}
_RANK_ORDER = {'SS': 0, 'S': 1, 'A': 2, 'B': 3, 'C': 4, 'D': 5}

_STYLE_META = {
    'SOLID_SUJI': {'badge': '堅実勝負', 'detail': '本命スジ決着'},
    'TACTICAL_UPSET': {'badge': '展開波乱狙い', 'detail': '共倒れ・別線強襲'},
    'STANDARD_BALANCE': {'badge': '標準展開', 'detail': '本線＋別線押さえ'},
    'SKIP': {'badge': '見送り', 'detail': '条件不適合・混戦'},
}

_STATE_JA = {
    'open': '発売中',
    'settled': '確定済み',
    'skipped': '見送り',
}


def format_line_prediction(line_groups: list[list[int]] | None, *, contested: bool = False) -> str:
    """Format line groups as Japanese Keirin notation (e.g. ``← 1 5 2 ・ 4 3 ・ 7 6``)."""
    if contested:
        return '競り・並び不確定'
    if not line_groups:
        return '並び未確定'
    parts = [' '.join(str(int(car)) for car in group) for group in line_groups if group]
    return '← ' + ' ・ '.join(parts) if parts else '並び未確定'


def _assert_clean_text(value, path='root'):
    if isinstance(value, str):
        if _HEX64_RE.search(value) or _FORBIDDEN_DISPLAY_RE.search(value):
            raise ValueError(f'FORBIDDEN_TECHNICAL_TOKEN_IN_UI:{path}:{value}')
    elif isinstance(value, dict):
        for k, v in value.items():
            # Skip internal non-display machine keys (rank letter, state code, style code)
            if k in ('rank', 'state_code', 'style_code', 'weight_tier', 'race_id', 'car', 'cars', 'order'):
                continue
            _assert_clean_text(v, f'{path}.{k}')
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _assert_clean_text(item, f'{path}[{i}]')


def build_race_card(
    *,
    race_id: str,
    venue_name: str,
    race_no: int,
    race_title: str,
    grade_ja: str,
    cutoff_time_jst: str,
    field_size: int,
    line_groups: list[list[int]] | None,
    decision: dict,
    allocation: dict,
    line_contested: bool = False,
    official_result: dict | None = None,
) -> dict:
    """Build one mobile-ready 100%-Japanese race card dict."""
    rank = decision['rank']
    rmeta = _RANK_META.get(rank, _RANK_META['D'])
    style_code = allocation.get('play_style', decision.get('play_style', 'SKIP'))
    smeta = _STYLE_META.get(style_code, _STYLE_META['SKIP'])

    is_skip = (rank == 'D' or allocation['status'] in ('SKIP', 'SKIP_TORIGAMI', 'SKIP_LOW_EV'))
    hit_flag = None
    payout_yen = None
    net_yen = None
    result_badge = None
    winning_combo = None

    if official_result is not None:
        state_code = 'settled'
        winning_combo = official_result.get('winning_combo')
        official_payout = int(official_result.get('payout_yen') or 0)
        if is_skip or allocation['total_stake_yen'] <= 0:
            result_badge = '見送り'
            hit_flag = None
            payout_yen = 0
            net_yen = 0
        else:
            matched_pick = next(
                (p for p in allocation['picks'] if p['ticket'] == winning_combo),
                None,
            )
            if matched_pick is not None:
                hit_flag = True
                payout_yen = int(round((matched_pick['stake_yen'] / 100.0) * official_payout))
                net_yen = payout_yen - allocation['total_stake_yen']
                sign = '+' if net_yen >= 0 else ''
                result_badge = f"的中（{sign}{net_yen:,}円）"
            else:
                hit_flag = False
                payout_yen = 0
                net_yen = -allocation['total_stake_yen']
                result_badge = f"不的中（{net_yen:,}円）"
    else:
        state_code = 'skipped' if is_skip else 'open'
        result_badge = '見送り' if is_skip else allocation['status_ja']

    picks_ui = []
    for p in allocation.get('picks', []):
        picks_ui.append({
            'ticket': p['ticket'],
            'cars': [int(c) for c in p['order']],
            'prob_pct': round(float(p['prob']) * 100.0, 1),
            'odds_text': f"{p['odds']:.1f}倍" if p.get('odds') is not None else '発表待ち',
            'ev_text': f"{p['ev']:.2f}" if p.get('ev') is not None else '—',
            'stake_yen': p.get('stake_yen'),
            'stake_text': f"{p['stake_yen']:,}円" if p.get('stake_yen') is not None else '発表後自動配分',
            'expected_payout_text': (
                f"{p['expected_payout_yen']:,}円" if p.get('expected_payout_yen') is not None else '—'
            ),
            'weight_tier': p.get('weight_tier', 'core'),
            'weight_label_ja': p.get('weight_label_ja', '本線'),
            'stake_share_pct': p.get('stake_share_pct'),
        })

    cal_prob_pct = round(float(decision['calibrated_set_prob']) * 100.0, 1)
    ev_val = allocation.get('portfolio_ev')
    synth_val = allocation.get('synthetic_odds')
    total_stake = int(allocation.get('total_stake_yen') or 0)

    card = {
        'race_id': race_id,
        'venue_name': venue_name,
        'race_no': int(race_no),
        'race_label': f'{venue_name} {int(race_no)}R',
        'race_title': race_title,
        'grade_ja': grade_ja,
        'cutoff_time_jst': cutoff_time_jst,
        'field_label': f'{int(field_size)}車立て',
        'line_text': format_line_prediction(line_groups, contested=line_contested),
        'rank': rank,
        'rank_label': rmeta['rank_label'],
        'rank_title': rmeta['rank_title'],
        'is_priority': bool(rmeta['is_priority'] and not is_skip),
        'style_code': style_code,
        'style_badge': smeta['badge'],
        'style_detail': smeta['detail'],
        'state_code': state_code,
        'state_label': _STATE_JA[state_code],
        'result_badge': result_badge,
        'winning_combo': winning_combo,
        'hit': hit_flag,
        'payout_yen': payout_yen,
        'net_yen': net_yen,
        'hit_prob_pct': cal_prob_pct,
        'hit_prob_text': f'{cal_prob_pct:.1f}%',
        'ev_value': ev_val,
        'ev_text': f'{ev_val:.2f}' if ev_val is not None else 'オッズ待ち',
        'synthetic_odds_text': f'{synth_val:.2f}倍' if synth_val is not None else '—',
        'total_stake_yen': total_stake,
        'total_stake_text': f'{total_stake:,}円' if total_stake > 0 else ('0円（見送り）' if is_skip else 'オッズ待ち'),
        'ticket_count': len(picks_ui),
        'picks': picks_ui,
        'reason_ja': decision.get('reason_ja', ''),
        'allocation_policy_ja': allocation.get('allocation_policy_ja', ''),
        'allocation_summary_ja': allocation.get('summary_ja', ''),
        'safety_note_ja': allocation.get('safety_note_ja'),
    }
    _assert_clean_text(card, f'race:{race_id}')
    return card


def _summarize_analytics(cards: list[dict], daily_history: list[dict] | None = None) -> dict:
    settled_bet = [c for c in cards if c['state_code'] == 'settled' and c['hit'] is not None]
    today_stake = sum(c['total_stake_yen'] for c in settled_bet)
    today_payout = sum(int(c['payout_yen'] or 0) for c in settled_bet)
    today_hits = sum(1 for c in settled_bet if c['hit'])
    today_n = len(settled_bet)
    today_roi = round((today_payout / today_stake) * 100.0, 1) if today_stake > 0 else None
    today_hit_rate = round((today_hits / today_n) * 100.0, 1) if today_n > 0 else None

    history = list(daily_history or [])
    cum_stake = today_stake + sum(int(d.get('stake_yen', 0)) for d in history)
    cum_payout = today_payout + sum(int(d.get('payout_yen', 0)) for d in history)
    cum_hits = today_hits + sum(int(d.get('hits', 0)) for d in history)
    cum_races = today_n + sum(int(d.get('races', 0)) for d in history)

    by_rank = []
    for r in ('SS', 'S', 'A', 'B', 'C', 'D'):
        subset = [c for c in cards if c['rank'] == r]
        bet_sub = [c for c in subset if c['state_code'] == 'settled' and c['hit'] is not None]
        st = sum(c['total_stake_yen'] for c in bet_sub)
        py = sum(int(c['payout_yen'] or 0) for c in bet_sub)
        ht = sum(1 for c in bet_sub if c['hit'])
        by_rank.append({
            'rank': r,
            'rank_label': _RANK_META[r]['rank_label'],
            'rank_title': _RANK_META[r]['rank_title'],
            'total_races': len(subset),
            'settled_races': len(bet_sub),
            'hits': ht,
            'hit_rate_pct': round((ht / len(bet_sub)) * 100.0, 1) if bet_sub else None,
            'stake_yen': st,
            'payout_yen': py,
            'roi_pct': round((py / st) * 100.0, 1) if st > 0 else None,
        })

    by_style = []
    for code in ('SOLID_SUJI', 'TACTICAL_UPSET', 'STANDARD_BALANCE'):
        subset = [c for c in cards if c['style_code'] == code]
        bet_sub = [c for c in subset if c['state_code'] == 'settled' and c['hit'] is not None]
        st = sum(c['total_stake_yen'] for c in bet_sub)
        py = sum(int(c['payout_yen'] or 0) for c in bet_sub)
        ht = sum(1 for c in bet_sub if c['hit'])
        by_style.append({
            'style_code': code,
            'style_label': _STYLE_META[code]['badge'],
            'style_detail': _STYLE_META[code]['detail'],
            'total_races': len(subset),
            'settled_races': len(bet_sub),
            'hits': ht,
            'hit_rate_pct': round((ht / len(bet_sub)) * 100.0, 1) if bet_sub else None,
            'stake_yen': st,
            'payout_yen': py,
            'roi_pct': round((py / st) * 100.0, 1) if st > 0 else None,
        })

    return {
        'today': {
            'settled_races': today_n,
            'hits': today_hits,
            'hit_rate_pct': today_hit_rate,
            'stake_yen': today_stake,
            'payout_yen': today_payout,
            'net_yen': today_payout - today_stake,
            'roi_pct': today_roi,
        },
        'cumulative': {
            'settled_races': cum_races,
            'hits': cum_hits,
            'hit_rate_pct': round((cum_hits / cum_races) * 100.0, 1) if cum_races > 0 else None,
            'stake_yen': cum_stake,
            'payout_yen': cum_payout,
            'net_yen': cum_payout - cum_stake,
            'roi_pct': round((cum_payout / cum_stake) * 100.0, 1) if cum_stake > 0 else None,
        },
        'by_rank': by_rank,
        'by_style': by_style,
        'daily_history': history,
    }


def build_dashboard_payload(
    *,
    day_label_ja: str,
    updated_at_ja: str,
    race_cards: list[dict],
    daily_history: list[dict] | None = None,
) -> dict:
    """Assemble and sanitize the complete mobile dashboard JSON payload."""
    priority_races = sorted(
        [c for c in race_cards if c['is_priority']],
        key=lambda c: (_RANK_ORDER.get(c['rank'], 9), c.get('cutoff_time_jst', ''), c['race_id']),
    )
    venues = sorted({c['venue_name'] for c in race_cards})
    analytics = _summarize_analytics(race_cards, daily_history=daily_history)

    payload = {
        'app_title': '競輪AI 勝負レース速報',
        'day_label_ja': day_label_ja,
        'updated_at_ja': updated_at_ja,
        'counts': {
            'total': len(race_cards),
            'priority': len(priority_races),
            'open': sum(1 for c in race_cards if c['state_code'] == 'open'),
            'settled': sum(1 for c in race_cards if c['state_code'] == 'settled'),
            'skipped': sum(1 for c in race_cards if c['state_code'] == 'skipped'),
        },
        'venues': venues,
        'priority_races': priority_races,
        'all_races': race_cards,
        'analytics': analytics,
    }
    _assert_clean_text(payload, 'dashboard')
    return payload


def build_sample_dashboard_payload() -> dict:
    """Generate a realistic sample payload covering all ranks, play styles, odds states, and settlements."""
    cfg = allocator.AllocatorConfig(bankroll_yen=100_000, max_race_stake_yen=3_000)

    def _dec(rid, rank, play_style, play_style_ja, shortlist, probs, cal_prob, reason_ja):
        return {
            'race_id': rid,
            'market': 'trifecta',
            'points': len(shortlist),
            'rank': rank,
            'play_style': play_style,
            'play_style_ja': play_style_ja,
            'shortlist': shortlist,
            'shortlist_probs': probs,
            'calibrated_set_prob': cal_prob,
            'reason_ja': reason_ja,
        }

    samples = [
        # 1. Sランク・堅実勝負・発売中（オッズあり）
        dict(
            race_id='202612081105',
            venue_name='函館',
            race_no=5,
            race_title='A級特選',
            grade_ja='F1',
            cutoff_time_jst='17:15',
            field_size=7,
            line_groups=[[1, 5, 2], [4, 3], [7, 6]],
            decision=_dec(
                '202612081105', 'S', 'SOLID_SUJI', '堅実勝負（本命スジ決着）',
                [[1, 5, 2], [1, 5, 4], [5, 1, 2], [1, 5, 3], [5, 1, 4], [1, 2, 5]],
                [0.24, 0.14, 0.12, 0.08, 0.06, 0.05],
                0.68,
                'Sランク（厳選勝負：堅実勝負・本命スジ・7車立て・ライン確定・先行一車・主要モデル本命一致・推定的中率68.0%）',
            ),
            odds={'1-5-2': 5.8, '1-5-4': 9.4, '5-1-2': 11.2, '1-5-3': 16.5, '5-1-4': 21.0, '1-2-5': 24.5},
            result=None,
        ),
        # 2. Aランク・展開波乱狙い・発売中（高配当EV抽出）
        dict(
            race_id='202612082408',
            venue_name='宇都宮',
            race_no=8,
            race_title='S級準決勝',
            grade_ja='F1',
            cutoff_time_jst='18:02',
            field_size=7,
            line_groups=[[2, 6], [4, 1, 7], [3, 5]],
            decision=_dec(
                '202612082408', 'A', 'TACTICAL_UPSET', '展開波乱狙い（先行争い共倒れ・別線強襲）',
                [[3, 5, 1], [3, 1, 5], [3, 5, 4], [4, 1, 3], [5, 3, 1], [3, 4, 1]],
                [0.14, 0.11, 0.09, 0.08, 0.06, 0.05],
                0.52,
                'Aランク（主力勝負：展開波乱狙い・7車立て・ライン確定・先行複数激突・別線台頭シグナル・推定的中率52.0%）',
            ),
            odds={'3-5-1': 18.4, '3-1-5': 24.0, '3-5-4': 29.5, '4-1-3': 10.2, '5-3-1': 36.8, '3-4-1': 31.2},
            result=None,
        ),
        # 3. Sランク・堅実勝負・確定済み（的中）
        dict(
            race_id='202612083503',
            venue_name='平塚',
            race_no=3,
            race_title='A級予選',
            grade_ja='F2',
            cutoff_time_jst='11:40',
            field_size=7,
            line_groups=[[2, 1, 4], [5, 3], [6], [7]],
            decision=_dec(
                '202612083503', 'S', 'SOLID_SUJI', '堅実勝負（本命スジ決着）',
                [[2, 1, 4], [2, 1, 5], [1, 2, 4], [2, 1, 3]],
                [0.26, 0.16, 0.14, 0.10],
                0.66,
                'Sランク（厳選勝負：堅実勝負・本命スジ・7車立て・ライン確定・先行一車・推定的中率66.0%）',
            ),
            odds={'2-1-4': 4.9, '2-1-5': 8.2, '1-2-4': 9.6, '2-1-3': 14.0},
            result={'winning_combo': '2-1-5', 'payout_yen': 820},
        ),
        # 4. Aランク・展開波乱狙い・確定済み（不的中）
        dict(
            race_id='202612088406',
            venue_name='武雄',
            race_no=6,
            race_title='A級準決勝',
            grade_ja='F1',
            cutoff_time_jst='13:25',
            field_size=7,
            line_groups=[[1, 4], [3, 7, 2], [5, 6]],
            decision=_dec(
                '202612088406', 'A', 'TACTICAL_UPSET', '展開波乱狙い（先行争い共倒れ・別線強襲）',
                [[5, 6, 7], [5, 7, 6], [7, 5, 6], [5, 6, 3]],
                [0.13, 0.10, 0.08, 0.07],
                0.44,
                'Aランク（主力勝負：展開波乱狙い・7車立て・ライン確定・先行複数激突・推定的中率44.0%）',
            ),
            odds={'5-6-7': 22.5, '5-7-6': 27.0, '7-5-6': 34.0, '5-6-3': 19.8},
            result={'winning_combo': '3-7-1', 'payout_yen': 1450},
        ),
        # 5. Aランク・朝一オッズ未取得フォールバック
        dict(
            race_id='202612081111',
            venue_name='函館',
            race_no=11,
            race_title='S級決勝',
            grade_ja='F1',
            cutoff_time_jst='20:18',
            field_size=7,
            line_groups=[[1, 7, 3], [2, 5], [4, 6]],
            decision=_dec(
                '202612081111', 'A', 'SOLID_SUJI', '堅実勝負（本命スジ決着）',
                [[1, 7, 3], [7, 1, 3], [1, 7, 2], [7, 1, 2], [1, 7, 5], [7, 1, 5]],
                [0.20, 0.16, 0.10, 0.08, 0.06, 0.05],
                0.61,
                'Aランク（主力勝負：堅実勝負・本命スジ・7車立て・ライン確定・推定的中率61.0%）',
            ),
            odds=None,
            result=None,
        ),
        # 6. Dランク・見送り（9車立て）
        dict(
            race_id='202612082412',
            venue_name='宇都宮',
            race_no=12,
            race_title='S級特選',
            grade_ja='G3',
            cutoff_time_jst='16:25',
            field_size=9,
            line_groups=[[1, 9, 5], [2, 7], [3, 8], [4, 6]],
            decision=_dec(
                '202612082412', 'D', 'SKIP', '見送り',
                [[1, 9, 5], [1, 9, 2], [9, 1, 5], [1, 9, 3]],
                [0.08, 0.06, 0.05, 0.04],
                0.24,
                '見送り（8〜9車立て（7車立て優先対象外） / 推定的中率24.0%）',
            ),
            odds=None,
            result=None,
        ),
    ]

    cards = []
    for item in samples:
        alloc = allocator.allocate_race(item['decision'], odds_map=item['odds'], config=cfg)
        cards.append(
            build_race_card(
                race_id=item['race_id'],
                venue_name=item['venue_name'],
                race_no=item['race_no'],
                race_title=item['race_title'],
                grade_ja=item['grade_ja'],
                cutoff_time_jst=item['cutoff_time_jst'],
                field_size=item['field_size'],
                line_groups=item['line_groups'],
                decision=item['decision'],
                allocation=alloc,
                official_result=item['result'],
            )
        )

    daily_history = [
        {'day_ja': '12月5日', 'races': 12, 'hits': 6, 'stake_yen': 24000, 'payout_yen': 29800, 'roi_pct': 124.2},
        {'day_ja': '12月6日', 'races': 14, 'hits': 7, 'stake_yen': 28000, 'payout_yen': 31200, 'roi_pct': 111.4},
        {'day_ja': '12月7日', 'races': 10, 'hits': 5, 'stake_yen': 20000, 'payout_yen': 23400, 'roi_pct': 117.0},
    ]

    return build_dashboard_payload(
        day_label_ja='2026年12月8日（火）',
        updated_at_ja='16:50 更新',
        race_cards=cards,
        daily_history=daily_history,
    )


def write_dashboard_json(payload: dict, destination: Path) -> Path:
    _assert_clean_text(payload, 'write_dashboard_json')
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + '\n',
        encoding='utf-8',
    )
    return destination
