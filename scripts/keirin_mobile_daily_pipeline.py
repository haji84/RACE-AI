"""Daily end-to-end pipeline connecting stacking inference, S/A/B/C/D selection,
EV/anti-torigami allocation (empirical defaults: S=2pt dutching, A=2..6pt, EV>=1.00 cut),
and rolling risk/history state into the 100%-Japanese mobile dashboard JSON.

Usage examples:
  1. Live/staged official cards (+ optional live odds & settled results):
     python -m scripts.keirin_mobile_daily_pipeline \
       --day 2026-12-08 \
       --cards-json path/to/cards.json \
       --odds-json path/to/odds.json \
       --results-json path/to/results.json \
       --out web/keirin_mobile/data/latest.json

  2. Archive replay verification (using real Keirin SQLite archive):
     python -m scripts.keirin_mobile_daily_pipeline \
       --day 2026-11-22 \
       --archive-db /tmp/keirin_study_run/archives/keirin_2026q4.db \
       --out /tmp/keirin_mobile_replay.json
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

from race_ai import keirin_ev_allocator as allocator
from race_ai import keirin_learned_order_v2 as learned_v2
from race_ai import keirin_mobile_dashboard as dashboard
from race_ai import keirin_selection_filter as sel_filter
from race_ai import keirin_stacking_ensemble as stacking
from race_ai.keirin_joint_finish import JointFinish

JST = timezone(timedelta(hours=9))
DEFAULT_REPO = Path(__file__).resolve().parent.parent

# Official Japanese velodrome names keyed by 2-digit venue_code
VENUE_NAMES_JA: dict[str, str] = {
    '11': '函館', '12': '青森', '13': 'いわき平', '21': '弥彦', '22': '前橋',
    '23': '取手', '24': '宇都宮', '25': '大宮', '26': '西武園', '27': '京王閣',
    '28': '立川', '31': '松戸', '32': '千葉', '34': '川崎', '35': '平塚',
    '36': '小田原', '37': '伊東', '38': '静岡', '42': '名古屋', '43': '岐阜',
    '44': '大垣', '45': '豊橋', '46': '富山', '47': '松阪', '48': '四日市',
    '51': '福井', '53': '奈良', '54': '向日町', '55': '和歌山', '56': '岸和田',
    '61': '玉野', '62': '広島', '63': '防府', '71': '高松', '73': '小松島',
    '74': '高知', '75': '松山', '81': '小倉', '83': '久留米', '84': '武雄',
    '85': '佐世保', '86': '別府', '87': '熊本',
}


def _now_jst() -> datetime:
    return datetime.now(JST)


def _format_day_ja(day_iso: str) -> str:
    try:
        dt = datetime.strptime(day_iso, '%Y-%m-%d')
        return f'{dt.year}年{dt.month}月{dt.day}日'
    except ValueError:
        return day_iso


def _extract_line_groups(card: dict[str, Any]) -> tuple[list[list[int]] | None, bool]:
    """Extract ordered line groups ``[[1, 5, 2], [4, 3], ...]`` from a normalized card."""
    contested = bool(card.get('line_contested', False))
    if not contested:
        for rider in card.get('riders', []):
            role_txt = str(rider.get('line_role_text') or rider.get('role') or '')
            if '競' in role_txt:
                contested = True
                break
    if not contested:
        for lp in card.get('line_predictions', ()) or ():
            role_txt = str(lp.get('role', '') if isinstance(lp, dict) else (lp[8] if len(lp) > 8 else ''))
            if '競' in role_txt:
                contested = True
                break
    if contested:
        return None, True
    if 'line_groups' in card:
        raw_groups = card.get('line_groups')
        if not raw_groups:
            return None, False
        groups = [[int(c) for c in g] for g in raw_groups if g]
        return (groups if groups else None), False
    if not card.get('lines_known', True):
        return None, False
    by_line: dict[int, list[tuple[int, int]]] = {}
    singles: list[int] = []
    for rider in card.get('riders', []):
        car = int(rider['car'])
        lno = rider.get('line_no')
        pos = rider.get('position_in_line')
        if lno is None or int(lno) <= 0:
            singles.append(car)
        else:
            by_line.setdefault(int(lno), []).append((int(pos or 99), car))
    groups = [
        [car for _, car in sorted(members)]
        for _, members in sorted(by_line.items())
    ]
    for car in sorted(singles):
        groups.append([car])
    return (groups if groups else None), False


def _default_heuristic_policy() -> sel_filter.SelectionFilterPolicy:
    """Fallback calibrated policy when no saved study policy JSON is supplied."""
    calibrator = sel_filter.IsotonicCalibrator(
        blocks=(
            (0.10, 0.10, 0.00, 20),
            (0.25, 0.25, 0.18, 20),
            (0.40, 0.40, 0.32, 20),
            (0.55, 0.55, 0.48, 20),
            (0.70, 0.68, 0.62, 20),
        )
    )
    cfg = sel_filter.FilterConfig(market='trifecta', points=6, prefer_seven_car=True)
    return sel_filter.SelectionFilterPolicy(
        config=cfg,
        calibrator=calibrator,
        max_entropy=4.2,
        cutoffs={'SS': 0.62, 'S': 0.56, 'A': 0.44, 'B': 0.34, 'C': 0.24},
        raw_cutoffs={'SS': 0.60, 'S': 0.54, 'A': 0.42, 'B': 0.32, 'C': 0.22},
        calibration_stats={'source': 'default_empirical_fallback'},
    )


def _load_models(
    *,
    repo: Path = DEFAULT_REPO,
    v2_manifest_path: Path | None = None,
    v2_trees_path: Path | None = None,
    stacking_model_path: Path | None = None,
    selection_policy_path: Path | None = None,
) -> dict[str, Any]:
    """Load optional trained v2 booster, stacking meta-model, selection policy, and DT-R1 scorer."""
    venue_geometry = learned_v2.load_venue_geometry()
    dt_scorer = stacking.DtR1CardScorer.from_repository(repo)

    trained_v2 = None
    v2_temp = 1.0
    if v2_manifest_path and v2_trees_path and v2_manifest_path.exists() and v2_trees_path.exists():
        manifest = json.loads(v2_manifest_path.read_text(encoding='utf-8'))
        tree_text = v2_trees_path.read_text(encoding='utf-8')
        trained_v2 = learned_v2.load_frozen(manifest, tree_text)
        v2_temp = float(manifest.get('temperature', 1.0))

    meta_model = None
    if stacking_model_path and stacking_model_path.exists():
        raw_meta = json.loads(stacking_model_path.read_text(encoding='utf-8'))
        if 'stacking_meta_model' in raw_meta:
            raw_meta = raw_meta['stacking_meta_model']
        meta_model = stacking.StackingMetaModel.from_dict(raw_meta)

    policy = None
    if selection_policy_path and selection_policy_path.exists():
        raw_pol = json.loads(selection_policy_path.read_text(encoding='utf-8'))
        if 'selection_policies' in raw_pol:
            raw_pol = raw_pol['selection_policies'].get('trifecta_top6')
        if raw_pol:
            policy = sel_filter.SelectionFilterPolicy.from_dict(raw_pol)
    if policy is None:
        policy = _default_heuristic_policy()

    return {
        'venue_geometry': venue_geometry,
        'dt_scorer': dt_scorer,
        'trained_v2': trained_v2,
        'v2_temp': v2_temp,
        'meta_model': meta_model,
        'policy': policy,
    }


def _score_single_card(
    card: dict[str, Any],
    models: dict[str, Any],
    *,
    as_of_iso: str,
    threads: int = 2,
) -> tuple[JointFinish, dict[str, Any]]:
    """Run available base arms + stacking meta-learner for one race card."""
    venue_geometry = models['venue_geometry']
    arm_laws: dict[str, dict[tuple[int, int, int], float]] = {}

    if models['trained_v2'] is not None:
        ctx = learned_v2.context(card, venue_geometry=venue_geometry)
        j_v2 = next(
            iter(
                learned_v2.predict(
                    models['trained_v2'],
                    [ctx],
                    temperature=models['v2_temp'],
                    threads=threads,
                )
            )
        )
        arm_laws['trees_v2'] = j_v2.trifectas()

    arm_laws.update(models['dt_scorer'].score_card(card, as_of=as_of_iso))
    arm_laws.update(stacking.infer_tactical_b_distributions(card))

    if models['meta_model'] is not None and 'trees_v2' in arm_laws:
        return models['meta_model'].predict_race(card, arm_laws, venue_geometry=venue_geometry)

    # Graceful fallback when stacking meta-model artifact is not provided:
    # blend trees_v2 (if available) or dt_r1 with display_b/model_b deterministically.
    cars = tuple(sorted(int(r['car']) for r in card['riders']))
    primary = arm_laws.get('trees_v2') or arm_laws.get('dt_r1') or arm_laws.get('display_b')
    secondary = arm_laws.get('display_b') or arm_laws.get('model_b') or primary
    blended: dict[tuple[int, int, int], float] = {}
    keys = set(primary) | set(secondary)
    for k in keys:
        blended[k] = 0.85 * primary.get(k, 0.0) + 0.15 * secondary.get(k, 0.0)
    norm_law = stacking._normalize_trifecta_law(cars, blended)
    joint = JointFinish(cars, norm_law, tail=(0.0, 0.0))
    _, _, diagnostics = stacking.build_meta_features(card, arm_laws, venue_geometry=venue_geometry)
    regime = stacking._classify_tactical_regime(joint, card, diagnostics)
    lines_known = bool(card.get('line_groups')) if 'line_groups' in card else bool(card.get('lines_known', True))
    meta = {
        'field_size': len(cars),
        'lines_known': lines_known,
        'line_contested': bool(card.get('line_contested', False)),
        'is_girls': bool(card.get('is_girls', False) or card.get('competition') == 'GIRLS'),
        **diagnostics,
        **regime,
    }
    return joint, meta


def _load_risk_state(path: Path | None) -> tuple[allocator.RiskState, dict[str, Any]]:
    default_raw = {
        'consecutive_losses': 0,
        'cum_profit_yen': 0,
        'peak_profit_yen': 0,
        'bankroll_yen': allocator.AllocatorConfig().bankroll_yen,
        'drawdown_ratio': 0.0,
    }
    if path and path.exists():
        loaded = json.loads(path.read_text(encoding='utf-8'))
        default_raw.update(loaded)
    risk = allocator.RiskState(
        consecutive_losses=int(default_raw['consecutive_losses']),
        drawdown_ratio=float(default_raw['drawdown_ratio']),
    )
    return risk, default_raw


def _update_risk_state(
    prev_raw: dict[str, Any],
    cards: list[dict[str, Any]],
    *,
    bankroll_yen: int,
) -> dict[str, Any]:
    """Update rolling losing-streak and drawdown ratio from newly settled bet cards."""
    consec = int(prev_raw.get('consecutive_losses', 0))
    cum_profit = int(prev_raw.get('cum_profit_yen', 0))
    peak_profit = int(prev_raw.get('peak_profit_yen', 0))

    settled_bets = [
        c for c in sorted(cards, key=lambda x: (x.get('cutoff_time_jst', ''), x['race_id']))
        if c['state_code'] == 'settled' and c['hit'] is not None and c['total_stake_yen'] > 0
    ]
    for c in settled_bets:
        if c['hit']:
            consec = 0
        else:
            consec += 1
        cum_profit += int(c.get('net_yen') or 0)
        if cum_profit > peak_profit:
            peak_profit = cum_profit

    dd_yen = max(0, peak_profit - cum_profit)
    dd_ratio = min(1.0, dd_yen / max(1, bankroll_yen))
    return {
        'consecutive_losses': consec,
        'cum_profit_yen': cum_profit,
        'peak_profit_yen': peak_profit,
        'bankroll_yen': bankroll_yen,
        'drawdown_ratio': round(dd_ratio, 4),
    }


def _update_daily_history(
    prev_history: list[dict[str, Any]],
    day_iso: str,
    cards: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Upsert today's settled aggregate into rolling daily history (without double-counting)."""
    settled_bets = [
        c for c in cards
        if c['state_code'] == 'settled' and c['hit'] is not None and c['total_stake_yen'] > 0
    ]
    cleaned = [d for d in prev_history if d.get('date') != day_iso]
    if settled_bets:
        cleaned.append({
            'date': day_iso,
            'races': len(settled_bets),
            'hits': sum(1 for c in settled_bets if c['hit']),
            'stake_yen': sum(int(c['total_stake_yen']) for c in settled_bets),
            'payout_yen': sum(int(c.get('payout_yen') or 0) for c in settled_bets),
        })
    cleaned.sort(key=lambda d: str(d.get('date', '')), reverse=True)
    return cleaned[:90]


def run_daily_pipeline(
    *,
    day_iso: str,
    race_entries: list[dict[str, Any]],
    odds_by_race: dict[str, dict[str, float]] | None = None,
    results_by_race: dict[str, dict[str, Any]] | None = None,
    daily_history: list[dict[str, Any]] | None = None,
    risk_state_raw: dict[str, Any] | None = None,
    allocator_config: allocator.AllocatorConfig | None = None,
    models: dict[str, Any] | None = None,
    updated_at_jst: str | None = None,
    threads: int = 2,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Run full daily inference + EV allocation + 100%-Japanese mobile dashboard build.

    Returns ``(dashboard_payload, next_risk_state_raw, updated_daily_history)``.
    """
    cfg = allocator_config or allocator.AllocatorConfig()
    active_models = models or _load_models()
    policy: sel_filter.SelectionFilterPolicy = active_models['policy']
    odds_map_all = odds_by_race or {}
    results_map_all = results_by_race or {}

    base_risk_raw = dict(risk_state_raw or {
        'consecutive_losses': 0,
        'cum_profit_yen': 0,
        'peak_profit_yen': 0,
        'bankroll_yen': cfg.bankroll_yen,
        'drawdown_ratio': 0.0,
    })
    risk = allocator.RiskState(
        consecutive_losses=int(base_risk_raw.get('consecutive_losses', 0)),
        drawdown_ratio=float(base_risk_raw.get('drawdown_ratio', 0.0)),
    )

    now = _now_jst()
    as_of_iso = now.astimezone(timezone.utc).isoformat()
    updated_str = updated_at_jst or now.strftime('%Y-%m-%d %H:%M JST')

    cards: list[dict[str, Any]] = []
    for entry in race_entries:
        card = entry['card']
        rid = str(entry.get('race_id') or card.get('race_id') or '')
        venue_code = str(entry.get('venue_code') or card.get('venue_code') or '').zfill(2)
        venue_name = str(entry.get('venue_name') or VENUE_NAMES_JA.get(venue_code, '競輪場'))
        race_no = int(entry.get('race_no') or card.get('rno') or 1)
        race_title = str(entry.get('race_title') or card.get('race_type') or '一般戦')
        grade_ja = str(entry.get('grade_ja') or card.get('grade') or 'F1')
        cutoff_jst = str(entry.get('cutoff_time_jst') or f'{10 + (race_no % 10):02d}:30')

        joint, meta = _score_single_card(card, active_models, as_of_iso=as_of_iso, threads=threads)
        decision = policy.evaluate_race(joint, meta)
        decision['race_id'] = rid

        race_odds = odds_map_all.get(rid)
        alloc = allocator.allocate_race(
            decision,
            odds_map=race_odds,
            config=cfg,
            risk_state=risk,
        )

        line_groups, line_contested = _extract_line_groups(card)
        official_res = results_map_all.get(rid)

        cards.append(
            dashboard.build_race_card(
                race_id=rid,
                venue_name=venue_name,
                race_no=race_no,
                race_title=race_title,
                grade_ja=grade_ja,
                cutoff_time_jst=cutoff_jst,
                field_size=len(card['riders']),
                line_groups=line_groups,
                decision=decision,
                allocation=alloc,
                line_contested=line_contested,
                official_result=official_res,
            )
        )

    prev_history = [d for d in (daily_history or []) if d.get('date') != day_iso]
    payload = dashboard.build_dashboard_payload(
        day_label_ja=_format_day_ja(day_iso),
        updated_at_ja=updated_str,
        race_cards=cards,
        daily_history=prev_history,
    )
    next_risk = _update_risk_state(base_risk_raw, cards, bankroll_yen=cfg.bankroll_yen)
    next_history = _update_daily_history(prev_history, day_iso, cards)
    return payload, next_risk, next_history


def _load_entries_from_archive(archive_paths: list[Path], day_iso: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load real race cards and settled payouts for one JST day from SQLite archives."""
    from scripts import keirin_learned_order_v2_study as v2_study

    day_compact = day_iso.replace('-', '')
    _, cards_by_id = v2_study._cards_v1_v2(archive_paths, (day_compact, day_compact))
    payouts = v2_study._settlements(archive_paths, (day_compact, day_compact))

    entries: list[dict[str, Any]] = []
    results_by_race: dict[str, dict[str, Any]] = {}
    for rid, card in sorted(cards_by_id.items()):
        if card is None:
            continue
        if '_' in rid:
            parts = rid.split('_')
            vcode = parts[1].zfill(2)
            rno = int(parts[2])
        elif len(rid) >= 12 and rid[:12].isdigit():
            vcode = rid[8:10]
            rno = int(rid[10:12])
        else:
            vcode = str(card.get('venue_code', '00')).zfill(2)
            rno = int(card.get('rno', 1))
        entries.append({
            'race_id': rid,
            'venue_code': vcode,
            'venue_name': VENUE_NAMES_JA.get(vcode, f'場{vcode}'),
            'race_no': rno,
            'race_title': str(card.get('round_stage') or '本戦'),
            'grade_ja': str(card.get('meeting_grade') or 'F1'),
            'cutoff_time_jst': f'{10 + (rno % 11):02d}:30',
            'card': card,
        })
        actual = payouts.get((rid, '3連単'))
        if actual:
            win_tuple, win_pay = next(iter(sorted(actual.items())))
            results_by_race[rid] = {
                'winning_combo': '-'.join(str(c) for c in win_tuple),
                'payout_yen': int(win_pay),
            }
    return entries, results_by_race


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day', default=_now_jst().strftime('%Y-%m-%d'), help='Target JST date YYYY-MM-DD')
    parser.add_argument('--cards-json', type=Path, default=None, help='JSON list of race card entries')
    parser.add_argument('--archive-db', nargs='+', type=Path, default=None, help='SQLite archive DB(s) for replay')
    parser.add_argument('--odds-json', type=Path, default=None, help='Optional JSON map {race_id: {ticket: odds}}')
    parser.add_argument('--results-json', type=Path, default=None, help='Optional JSON map {race_id: {winning_combo, payout_yen}}')
    parser.add_argument('--v2-manifest', type=Path, default=None)
    parser.add_argument('--v2-trees', type=Path, default=None)
    parser.add_argument('--stacking-model', type=Path, default=None)
    parser.add_argument('--selection-policy', type=Path, default=None)
    parser.add_argument('--risk-state-json', type=Path, default=None, help='Optional rolling risk_state.json (read & updated)')
    parser.add_argument('--history-json', type=Path, default=None, help='Optional rolling daily_history.json (read & updated)')
    parser.add_argument('--out', type=Path, default=DEFAULT_REPO / 'web/keirin_mobile/data/latest.json')
    parser.add_argument('--threads', type=int, default=2)
    args = parser.parse_args(argv)

    odds_by_race = json.loads(args.odds_json.read_text(encoding='utf-8')) if args.odds_json and args.odds_json.exists() else {}
    results_by_race = json.loads(args.results_json.read_text(encoding='utf-8')) if args.results_json and args.results_json.exists() else {}
    daily_history = json.loads(args.history_json.read_text(encoding='utf-8')) if args.history_json and args.history_json.exists() else []
    _, risk_raw = _load_risk_state(args.risk_state_json)

    if args.cards_json:
        race_entries = json.loads(args.cards_json.read_text(encoding='utf-8'))
    elif args.archive_db:
        race_entries, archive_results = _load_entries_from_archive(args.archive_db, args.day)
        if not results_by_race:
            results_by_race = archive_results
    else:
        raise SystemExit('Specify either --cards-json or --archive-db')

    models = _load_models(
        repo=DEFAULT_REPO,
        v2_manifest_path=args.v2_manifest,
        v2_trees_path=args.v2_trees,
        stacking_model_path=args.stacking_model,
        selection_policy_path=args.selection_policy,
    )

    payload, next_risk, next_history = run_daily_pipeline(
        day_iso=args.day,
        race_entries=race_entries,
        odds_by_race=odds_by_race,
        results_by_race=results_by_race,
        daily_history=daily_history,
        risk_state_raw=risk_raw,
        models=models,
        threads=args.threads,
    )

    dashboard.write_dashboard_json(payload, args.out)
    if args.risk_state_json:
        args.risk_state_json.parent.mkdir(parents=True, exist_ok=True)
        args.risk_state_json.write_text(json.dumps(next_risk, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if args.history_json:
        args.history_json.parent.mkdir(parents=True, exist_ok=True)
        args.history_json.write_text(json.dumps(next_history, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    print(json.dumps({
        'out': str(args.out),
        'day': args.day,
        'total_races': payload['counts']['total'],
        'priority_races': payload['counts']['priority'],
        'settled_races': payload['counts']['settled'],
        'skipped_races': payload['counts']['skipped'],
        'next_risk_state': next_risk,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
