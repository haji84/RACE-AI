"""Stacking ensemble (``keirin-stacking-ensemble-v1``) over heterogeneous Keirin models.

Integrates calibrated and tactical base models on a shared candidate space of all
``N * (N - 1) * (N - 2)`` trifecta permutations:
1. ``trees_v2``: ``keirin-conditional-order-trees-v2`` (LightGBM conditional trees)
2. ``dt_r1``: ``chatgpt-dt-r1`` (462-feature conditional linear RankModel from frozen_model.json)
3. ``gorione``: optional ``gorione`` (462-feature RankModel when decrypted with owner key)
4. ``model_b``: ``line-tactical-six-phase-untrained-v1`` (6-phase tactical branch weights)
5. ``display_b``: ``role-and-pace-on-evidenced-scenarios`` (evidenced local-pass scenario mass)

Meta-Learner design:
- Fits a regularized grouped-softmax multinomial regression (L-BFGS-B) strictly on
  out-of-time / OOF calibration-window predictions (e.g., ``2026-10``).
- Combines per-candidate log-probabilities, model presence indicators, tactical
  structure interactions (7-car, sole-attacker ``先行一車``, multi-attacker clash,
  bank straight ratio, suji 1-2 indicator, non-favorite line upset indicator), and
  inter-model agreement / symmetric KL divergence (Jensen-Shannon divergence).
- Exposes tactical regime diagnostics (``SOLID_SUJI`` vs ``TACTICAL_UPSET`` vs ``BALANCED``)
  for seamless integration with ``keirin_selection_filter``.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from itertools import permutations
import json
from math import exp, fsum, isfinite, log
from pathlib import Path

import numpy as np
from scipy.optimize import minimize

from . import keirin_learned_order_v2 as order_v2
from . import keirin_nationwide_auto_generator as core
from .keirin_joint_finish import JointFinish

MODEL_ID = 'keirin-stacking-ensemble-v1'
SCHEMA = 'RACE_AI_KEIRIN_STACKING_ENSEMBLE_V1'

BASE_ARMS = ('trees_v2', 'dt_r1', 'gorione', 'model_b', 'display_b')
ARM_NATIVE_IDS = {
    'trees_v2': order_v2.MODEL_ID,
    'dt_r1': 'chatgpt-dt-r1',
    'gorione': 'gorione',
    'model_b': core.MODEL_B,
    'display_b': core.EVIDENCE_B,
}

META_FEATURES = (
    # Base model centered log-probabilities (0.0 when arm unavailable)
    'lp_trees_v2',
    'lp_dt_r1',
    'lp_gorione',
    'lp_model_b',
    'lp_display_b',
    # Explicit availability masks * centered log-prob guard & tactical rank cues
    'trees_v2_top1_flag',
    'dt_r1_top1_flag',
    'tactical_b_supported_flag',
    'consensus_mean_lp',
    'prob_spread_across_arms',
    # Candidate x Race tactical structure interactions
    'is_suji_pair',               # 1st and 2nd belong to same line
    'is_suji_sweep',              # 1st, 2nd, 3rd all belong to same 3+ car line
    'is_bante_sashi_order',       # 1st = line pos 2, 2nd = line pos 1 (番手差し)
    'is_separate_line_1_2',       # 1st and 2nd from different lines (別線決着/スジ違い)
    'sole_nige_x_suji',           # 先行一車 x 同ライン決着 (堅実本命ブースト)
    'clash_x_non_nige_head',      # 先行複数争い(nige>=2) x 捲り/差し頭 (展開波乱・共倒れ捲り)
    'long_straight_x_bante_or_sashi',  # 長直線バンク(>=56m) x 番手差し/別線強襲
    'short_bank_x_leader_hold',   # 短走路(<=335m) x ライン先頭押し切り
    # Inter-model disagreement / upset signal
    'js_divergence_x_tactical_b', # モデル間JS乖離大 x 戦術B支持 (展開波乱シグナル)
    'seven_car_x_consensus_lp',   # 7車立て x 合意対数確率
)

PROB_FLOOR = 1e-7
UNIFORM_SMOOTHING = 0.12  # Smooth sparse tactical branch distributions over full N*(N-1)*(N-2)

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_DT_R1_PATH = (
    _DEFAULT_REPO_ROOT / 'research' / 'chatgpt_dt_r1' / 'evidence' / '20261128-resume' / 'frozen_model.json'
)
_DEFAULT_VENUE_PATH = (
    _DEFAULT_REPO_ROOT / 'research' / 'chatgpt_dt_r1' / 'fixtures' / 'venue_geometry.json'
)
_DEFAULT_GORIONE_PATH = _DEFAULT_REPO_ROOT / 'config' / 'keirin-gorione-20261130.sealed.json'


def _need(condition, code):
    if not condition:
        raise ValueError('KEIRIN_STACKING_' + code)


def _digest(payload):
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    return sha256(raw).hexdigest()


def _normalize_trifecta_law(cars, raw_map, *, uniform_mix=0.0):
    """Ensure a strictly positive, normalized probability distribution over all triples."""
    orders = list(permutations(sorted(cars), 3))
    _need(bool(orders), 'EMPTY_TRIFECTA_UNIVERSE')
    uniform = 1.0 / len(orders)
    vals = {}
    for order in orders:
        v = float(raw_map.get(order, 0.0))
        vals[order] = max(0.0, v) if isfinite(v) else 0.0
    total = fsum(vals.values())
    if total <= 0.0:
        return {order: uniform for order in orders}
    mixed = {
        order: max(PROB_FLOOR, (1.0 - uniform_mix) * (vals[order] / total) + uniform_mix * uniform)
        for order in orders
    }
    norm = fsum(mixed.values())
    return {order: mixed[order] / norm for order in orders}


def _jensen_shannon_divergence(distributions: list[dict[tuple[int, int, int], float]]):
    """Normalized multi-distribution Jensen-Shannon divergence in [0, 1]."""
    k = len(distributions)
    if k < 2:
        return 0.0
    orders = list(distributions[0].keys())
    mean_dist = {o: fsum(d[o] for d in distributions) / k for o in orders}
    h_mean = -fsum(p * log(max(PROB_FLOOR, p)) for p in mean_dist.values())
    h_avg = fsum(
        -fsum(d[o] * log(max(PROB_FLOOR, d[o])) for o in orders)
        for d in distributions
    ) / k
    raw_js = max(0.0, h_mean - h_avg)
    max_js = log(k)
    return float(min(1.0, raw_js / max_js)) if max_js > 0 else 0.0


def infer_tactical_b_distributions(card):
    """Derive normalized full-support trifecta distributions from Model B and Display B.

    Operates directly on a standard pre-race card dict without requiring network receipts.
    Returns a dict containing available keys among ``{'model_b', 'display_b'}``.
    """
    riders = sorted(card['riders'], key=lambda r: r['car'])
    cars = tuple(r['car'] for r in riders)
    if not 5 <= len(cars) <= 9:
        return {}
    groups = card.get('line_groups')
    contested = bool(card.get('line_contested', False))
    if groups is None or contested:
        return {}
    if sorted(c for g in groups for c in g) != list(cars):
        return {}

    out = {}

    # 1. Model B (line-tactical-six-phase-untrained-v1) internal branch weights
    norm_riders = []
    for r in riders:
        pts = r.get('points') if r.get('points') is not None else r.get('competition_points')
        if pts is None or not isfinite(float(pts)):
            pts = 80.0
        win_rate = r.get('win_rate')
        form_score = (
            float(win_rate) / 100.0 if (type(win_rate) in (int, float) and isfinite(win_rate))
            else float(r.get('recent_form_score') or 0.15)
        )
        form_score = min(1.0, max(0.0, form_score))
        mark = r.get('mark_rank')
        if type(mark) is not int or not 1 <= mark <= len(cars):
            mark = 'UNMARKED'
        style = r.get('style') or 'UNKNOWN'
        if style not in core.STYLES:
            style = 'UNKNOWN'
        norm_riders.append({
            'car': r['car'],
            'mark_rank': mark,
            'competition_points': float(pts),
            'recent_form_score': form_score,
            'h_count': int(r.get('h_count') or 0),
            'b_count': int(r.get('b_count') or 0),
            'style': style,
        })

    snap_b = {'riders': norm_riders, 'line_groups': [list(g) for g in groups], 'round_rule': None}
    strengths = core._strengths(norm_riders)
    leaders = [g[0] for g in groups]
    leaders.sort(key=lambda c: (-strengths[c], c))
    b_agg = defaultdict(float)
    for pos, leader in enumerate(leaders[:5]):
        challenger = next((c for c in leaders if c != leader), leader)
        lead_style = next(r['style'] for r in norm_riders if r['car'] == leader)
        for variant in range(4):
            steps = core._scenario(snap_b, strengths, leader, challenger, variant)
            mode_w = (1.00, 0.77, 0.56, 0.37)[variant]
            if lead_style == 'NIGE' and variant in (0, 3):
                mode_w *= 1.12
            elif lead_style in ('MAKURI', 'ALLROUND') and variant in (1, 2):
                mode_w *= 1.12
            mass = max(0.01, strengths[leader] + 0.15) * (1.0 / (1.0 + pos)) * mode_w
            ticket = tuple(steps[-1]['projected_top3'])
            b_agg[ticket] += mass
    if b_agg:
        out['model_b'] = _normalize_trifecta_law(cars, b_agg, uniform_mix=UNIFORM_SMOOTHING)

    # 2. Display B (role-and-pace-on-evidenced-scenarios) candidate evidence
    disp_riders = []
    for r, nr in zip(riders, norm_riders):
        disp_riders.append({
            'car': r['car'],
            'competition_points': nr['competition_points'],
            'win_rate': r.get('win_rate'),
            'top2_rate': r.get('top2_rate'),
            'top3_rate': r.get('top3_rate'),
            'h_count': r.get('h_count'),
            'b_count': r.get('b_count'),
            'S': r.get('s_count'),
            'nige': r.get('nige'),
            'makuri': r.get('makuri'),
            'sashi': r.get('sashi'),
            'mark': r.get('mark'),
            'gear': r.get('gear'),
            'style': nr['style'],
            'mark_rank': nr['mark_rank'],
        })
    try:
        analysis = core.generate_evidence_analysis({
            'race_id': card['race_id'],
            'riders': disp_riders,
            'line_groups': [list(g) for g in groups],
        })
        b_ev = analysis.get('B', {}).get('candidate_evidence', {}).get('3t', [])
        if b_ev:
            disp_map = {tuple(item['ticket']): float(item['support']) for item in b_ev if item.get('support', 0) > 0}
            if disp_map:
                out['display_b'] = _normalize_trifecta_law(cars, disp_map, uniform_mix=UNIFORM_SMOOTHING)
    except core.AutomaticForecastError:
        pass

    return out


class DtR1CardScorer:
    """Offline scorer wrapping ``chatgpt-dt-r1`` (and optional decrypted ``gorione``) RankModels."""

    def __init__(self, *, dt_r1_model=None, venue_store=None, gorione_model=None):
        self.dt_r1 = dt_r1_model
        self.venues = venue_store
        self.gorione = gorione_model

    @classmethod
    def from_repository(
        cls,
        repo: Path | None = None,
        *,
        owner_private_pem: Path | None = None,
        gorione_sealed_path: Path | None = None,
    ):
        from research.chatgpt_dt_r1.model import RankModel
        from research.chatgpt_dt_r1.venues import VenueStore

        root = Path(repo) if repo is not None else _DEFAULT_REPO_ROOT
        dt_path = root / 'research' / 'chatgpt_dt_r1' / 'evidence' / '20261128-resume' / 'frozen_model.json'
        venue_path = root / 'research' / 'chatgpt_dt_r1' / 'fixtures' / 'venue_geometry.json'

        dt_model = RankModel.from_dict(json.loads(dt_path.read_text(encoding='utf-8'))) if dt_path.is_file() else None
        venues = VenueStore.load(venue_path) if venue_path.is_file() else None

        gorione_model = None
        g_path = gorione_sealed_path or (root / 'config' / 'keirin-gorione-20261130.sealed.json')
        if owner_private_pem is not None and Path(owner_private_pem).is_file() and g_path.is_file():
            from research.chatgpt_dt_r1 import gorione

            gorione_model = gorione.load_encrypted_model(Path(g_path), Path(owner_private_pem))

        return cls(dt_r1_model=dt_model, venue_store=venues, gorione_model=gorione_model)

    def score_card(self, card, *, feature_builder=None, as_of=None):
        """Infer ``dt_r1`` (and optional ``gorione``) trifecta laws from a standard race card."""
        if self.dt_r1 is None and self.gorione is None:
            return {}
        from research.chatgpt_dt_r1.abilities import augment_abilities
        from research.chatgpt_dt_r1.agari import augment_agari
        from research.chatgpt_dt_r1.context import augment_features
        from research.chatgpt_dt_r1.data import _class, input_digest
        from research.chatgpt_dt_r1.features import FeatureBuilder

        rid = card['race_id']
        day_iso = f'{rid[:4]}-{rid[4:6]}-{rid[6:8]}'
        venue_code = rid[8:10]
        riders_sorted = sorted(card['riders'], key=lambda r: r['car'])
        cars = tuple(r['car'] for r in riders_sorted)
        style_map = {
            'NIGE': 'NIGE', 'MAKURI': 'MAKURI', 'SASHI': 'SASHI',
            'MARK': 'OI', 'ALLROUND': 'RYO', 'OI': 'OI', 'RYO': 'RYO',
            'JIZAI': 'JIZAI', '逃': 'NIGE', '両': 'RYO', '追': 'OI',
        }
        dt_riders = []
        for r in riders_sorted:
            wr, t2, t3 = r.get('win_rate'), r.get('top2_rate'), r.get('top3_rate')
            # Card rates in v1/v2 are percentages [0, 100]; DT-R1 expects fractions [0, 1]
            norm_rate = lambda val: (
                None if val is None or not isfinite(float(val))
                else (float(val) / 100.0 if float(val) > 1.0 else float(val))
            )
            pts = r.get('points') if r.get('points') is not None else r.get('competition_points')
            pts_val = float(pts) if (pts is not None and isfinite(float(pts)) and float(pts) > 0) else None
            age_val = float(r['age']) if (r.get('age') is not None and isfinite(float(r['age']))) else None
            gear_val = float(r['gear']) if (r.get('gear') is not None and isfinite(float(r['gear']))) else None
            reg = r.get('registration') or r.get('athlete_id')
            id_key = str(reg) if reg else None
            dt_riders.append({
                'car': r['car'],
                'identity_key': id_key,
                'identity_status': 'CALLER_SUPPLIED' if id_key else 'UNRESOLVED_CARD',
                'identity_usable': bool(id_key),
                'identity_collision': False,
                'identity_collision_risk': not bool(id_key),
                'rider_class': r.get('rider_class') or '',
                'competition_points': pts_val,
                'age': age_val,
                'style': style_map.get(r.get('style'), 'UNKNOWN'),
                'gear_ratio': gear_val,
                'win_rate': norm_rate(wr),
                'top2_rate': norm_rate(t2),
                'top3_rate': norm_rate(t3),
                'missing_fields': [
                    k for k, v in (
                        ('competition_points', pts_val), ('age', age_val), ('gear_ratio', gear_val),
                        ('win_rate', norm_rate(wr)), ('top2_rate', norm_rate(t2)), ('top3_rate', norm_rate(t3)),
                    ) if v is None
                ],
            })

        race_class = _class(dt_riders)
        groups = card.get('line_groups')
        contested = bool(card.get('line_contested', False))
        girls = (card.get('competition') == 'GIRLS' or race_class == 'L1')
        if contested:
            line_info = {
                'line_groups': [], 'lines_known': False,
                'line_status': 'CONTESTED', 'lines_applicable': not girls,
                'published_line_groups': [],
            }
        elif groups is not None and sorted(c for g in groups for c in g) == list(cars):
            line_info = {
                'line_groups': [list(g) for g in groups], 'lines_known': not girls,
                'line_status': 'NOT_APPLICABLE' if girls else 'KNOWN',
                'lines_applicable': not girls,
                'published_line_groups': [list(g) for g in groups],
            }
        else:
            line_info = {
                'line_groups': [], 'lines_known': False,
                'line_status': 'UNKNOWN', 'lines_applicable': not girls,
                'published_line_groups': [],
            }

        record = {
            'race_id': rid,
            'day': day_iso,
            'venue_code': venue_code,
            'race_class': race_class,
            'race_type': card.get('round_stage') or 'UNKNOWN',
            'meeting_grade': card.get('meeting_grade') or 'UNKNOWN',
            'cohort': 'retrospective',
            'field_size': len(cars),
            'field_supported': 3 <= len(cars) <= 9,
            'riders': dt_riders,
            **line_info,
        }
        record['input_sha256'] = input_digest(record)

        builder = feature_builder if feature_builder is not None else FeatureBuilder()
        clock_str = as_of or datetime.now(timezone.utc).isoformat()
        feat_row = builder.transform(record)
        ctx_row = augment_features(
            [feat_row],
            venue_store=self.venues,
            as_of=clock_str,
            allow_current_geometry_assumption=True,
        )
        full_row = augment_abilities(augment_agari(ctx_row))[0]

        outputs = {}
        for arm_name, rank_model in (('dt_r1', self.dt_r1), ('gorione', self.gorione)):
            if rank_model is None:
                continue
            try:
                dist = rank_model.distribution(full_row, full=False)
                law = {tuple(item['cars']): float(item['probability']) for item in dist['trifectas']}
                outputs[arm_name] = _normalize_trifecta_law(cars, law, uniform_mix=0.0)
            except (ValueError, KeyError):
                continue
        return outputs


def build_meta_features(card, arm_laws: dict[str, dict[tuple[int, int, int], float]], *, venue_geometry=None):
    """Build ``(orders, X_matrix, diagnostics)`` for one race across all N*(N-1)*(N-2) triples."""
    ctx_v2 = order_v2.context(card, venue_geometry=venue_geometry)
    cars = ctx_v2.cars
    orders = list(permutations(cars, 3))
    n_orders = len(orders)
    _need(bool(arm_laws) and set(arm_laws) <= set(BASE_ARMS), 'ARM_LAWS_INVALID')

    normalized_arms = {
        arm: _normalize_trifecta_law(cars, law, uniform_mix=0.0)
        for arm, law in arm_laws.items()
    }

    # Centered log-probabilities per arm (zero vector if arm absent)
    centered_lps = {}
    top1_orders = {}
    for arm in BASE_ARMS:
        if arm in normalized_arms:
            law = normalized_arms[arm]
            raw_lp = np.array([log(max(PROB_FLOOR, law[o])) for o in orders], dtype=np.float64)
            centered_lps[arm] = raw_lp - float(raw_lp.mean())
            top1_orders[arm] = max(orders, key=lambda o: (law[o], tuple(-c for c in o)))
        else:
            centered_lps[arm] = np.zeros(n_orders, dtype=np.float64)
            top1_orders[arm] = None

    present_lps = [centered_lps[arm] for arm in BASE_ARMS if arm in normalized_arms]
    consensus_lp = np.mean(present_lps, axis=0)
    prob_matrix = np.column_stack([
        np.array([normalized_arms[arm][o] for o in orders], dtype=np.float64)
        for arm in BASE_ARMS if arm in normalized_arms
    ])
    prob_spread = (
        np.std(prob_matrix, axis=1)
        if prob_matrix.shape[1] >= 2 else np.zeros(n_orders, dtype=np.float64)
    )

    js_div = _jensen_shannon_divergence(list(normalized_arms.values()))
    learned_arms_present = [a for a in ('trees_v2', 'dt_r1', 'gorione') if a in normalized_arms]
    learned_js_div = _jensen_shannon_divergence([normalized_arms[a] for a in learned_arms_present])

    # Pre-race structural lookups
    riders_by_car = {r['car']: r for r in card['riders']}
    groups = card.get('line_groups') if ctx_v2.meta['lines_known'] else None
    line_of = {}
    pos_of = {}
    size_of = {}
    if groups is not None:
        for lid, grp in enumerate(groups):
            for pos, c in enumerate(grp, 1):
                line_of[c] = lid
                pos_of[c] = pos
                size_of[c] = len(grp)

    sole_nige = float(bool(ctx_v2.meta.get('is_sole_nige_race', False)))
    nige_leaders = ctx_v2.meta.get('nige_leader_count') or 0
    is_clash = float(nige_leaders >= 2)
    straight_m = ctx_v2.meta.get('bank_straight_m')
    circ_m = ctx_v2.meta.get('bank_circumference_m')
    is_long_straight = float(straight_m is not None and straight_m >= 56.0)
    is_short_bank = float(circ_m is not None and circ_m <= 335.0)
    is_seven_car = float(len(cars) == 7)

    # Top-8 tactical B support set
    tactical_top_set = set()
    for b_arm in ('display_b', 'model_b'):
        if b_arm in normalized_arms:
            law = normalized_arms[b_arm]
            ranked_b = sorted(orders, key=lambda o: (-law[o], o))[:8]
            tactical_top_set.update(ranked_b)

    mat = np.zeros((n_orders, len(META_FEATURES)), dtype=np.float64)
    for idx, order in enumerate(orders):
        c1, c2, c3 = order
        same_12 = float(groups is not None and line_of.get(c1) == line_of.get(c2))
        same_123 = float(
            same_12 == 1.0 and size_of.get(c1, 0) >= 3 and line_of.get(c1) == line_of.get(c3)
        )
        bante_sashi = float(
            same_12 == 1.0 and pos_of.get(c1) == 2 and pos_of.get(c2) == 1
        )
        separate_12 = float(groups is not None and line_of.get(c1) != line_of.get(c2))
        c1_style = riders_by_car[c1].get('style')
        non_nige_head = float(c1_style in ('MAKURI', 'SASHI', 'MARK', 'ALLROUND'))
        leader_hold = float(groups is not None and pos_of.get(c1) == 1 and size_of.get(c1, 0) >= 2)
        tac_b_flag = float(order in tactical_top_set)

        mat[idx] = (
            centered_lps['trees_v2'][idx],
            centered_lps['dt_r1'][idx],
            centered_lps['gorione'][idx],
            centered_lps['model_b'][idx],
            centered_lps['display_b'][idx],
            float(order == top1_orders['trees_v2']),
            float(order == top1_orders['dt_r1']),
            tac_b_flag,
            consensus_lp[idx],
            prob_spread[idx],
            same_12,
            same_123,
            bante_sashi,
            separate_12,
            sole_nige * same_12,
            is_clash * non_nige_head,
            is_long_straight * max(bante_sashi, separate_12 * non_nige_head),
            is_short_bank * leader_hold,
            js_div * tac_b_flag,
            is_seven_car * consensus_lp[idx],
        )

    agree_top1 = (
        len({top1_orders[a] for a in learned_arms_present}) == 1
        if len(learned_arms_present) >= 2 else None
    )

    diagnostics = {
        'race_id': card['race_id'],
        'available_arms': sorted(normalized_arms.keys()),
        'arm_top1': {a: list(top1_orders[a]) for a in normalized_arms if top1_orders[a] is not None},
        'learned_top1_agreement': agree_top1,
        'js_divergence': js_div,
        'learned_js_divergence': learned_js_div,
        'is_sole_nige_race': bool(sole_nige == 1.0),
        'is_multi_nige_clash': bool(is_clash == 1.0),
        'nige_leader_count': int(nige_leaders),
        'field_size': len(cars),
        'lines_known': bool(ctx_v2.meta['lines_known']),
        'line_contested': bool(ctx_v2.meta['line_contested']),
        'points_std_in_field': ctx_v2.meta.get('points_std_in_field'),
        'bank_circumference_m': circ_m,
        'bank_straight_m': straight_m,
    }
    return orders, mat, diagnostics


def _classify_tactical_regime(joint: JointFinish, card: dict, diagnostics: dict):
    """Classify predicted race structure into SOLID_SUJI / TACTICAL_UPSET / BALANCED."""
    trifectas = joint.trifectas()
    ranked = sorted(trifectas.items(), key=lambda kv: (-kv[1], kv[0]))
    top_order, top_prob = ranked[0]
    top6_orders = [o for o, _ in ranked[:6]]

    groups = card.get('line_groups') if diagnostics.get('lines_known') else None
    line_of = {c: idx for idx, g in enumerate(groups) for c in g} if groups else {}

    suji_mass_top6 = 0.0
    separate_mass_top6 = 0.0
    top6_total = fsum(p for _, p in ranked[:6])
    for order, prob in ranked[:6]:
        if groups and line_of.get(order[0]) == line_of.get(order[1]):
            suji_mass_top6 += prob
        elif groups:
            separate_mass_top6 += prob

    suji_share = suji_mass_top6 / top6_total if top6_total > 0 else 0.0
    separate_share = separate_mass_top6 / top6_total if top6_total > 0 else 0.0
    learned_js = diagnostics.get('learned_js_divergence', 0.0)
    is_clash = diagnostics.get('is_multi_nige_clash', False)
    is_sole = diagnostics.get('is_sole_nige_race', False)
    agree = diagnostics.get('learned_top1_agreement')
    top1_is_suji = bool(groups and line_of.get(top_order[0]) == line_of.get(top_order[1]))

    if (groups and top1_is_suji and (is_sole or agree is True)
            and suji_share >= 0.55 and learned_js <= 0.25):
        regime = 'SOLID_SUJI'
        label_ja = '堅実勝負（本命スジ決着濃厚）'
    elif groups and (
        (is_clash and separate_share >= 0.40)
        or separate_share >= 0.55
        or (agree is False and learned_js >= 0.22)
    ):
        regime = 'TACTICAL_UPSET'
        label_ja = '展開波乱狙い（先行争い・別線強襲警戒）'
    else:
        regime = 'BALANCED'
        label_ja = '標準展開（本線・別線併用）'

    return {
        'tactical_regime': regime,
        'tactical_regime_ja': label_ja,
        'top6_suji_share': round(suji_share, 4),
        'top6_separate_line_share': round(separate_share, 4),
        'top1_order': list(top_order),
        'top1_prob': float(top_prob),
        'top6_orders': [list(o) for o in top6_orders],
    }


@dataclass(frozen=True)
class StackingMetaModel:
    """Regularized conditional multinomial meta-learner over candidate trifectas."""

    feature_names: tuple[str, ...]
    weights: np.ndarray
    temperature: float = 1.0
    l2_penalty: float = 1.0
    fit_meta: dict = field(default_factory=dict)

    @classmethod
    def default_prior(cls):
        """Sensible normalized prior weights before or without fitting."""
        w = np.zeros(len(META_FEATURES), dtype=np.float64)
        prior_map = {
            'lp_trees_v2': 0.52,
            'lp_dt_r1': 0.36,
            'lp_gorione': 0.0,
            'lp_model_b': 0.06,
            'lp_display_b': 0.06,
            'sole_nige_x_suji': 0.10,
            'clash_x_non_nige_head': 0.08,
        }
        for name, val in prior_map.items():
            w[META_FEATURES.index(name)] = val
        return cls(feature_names=META_FEATURES, weights=w, temperature=1.0, l2_penalty=1.0)

    @classmethod
    def fit(cls, oof_examples, *, l2_penalty=2.0, max_iter=200):
        """Fit meta-weights strictly on OOF / calibration-window examples.

        Each item in ``oof_examples`` is ``(card, arm_laws, winning_tickets_dict_or_set)``.
        Uses L-BFGS-B anchored around a non-negative base-model prior so small cohorts
        cannot invert calibrated base log-probabilities.
        """
        _need(l2_penalty > 0 and max_iter >= 10, 'INVALID_HYPERPARAMETERS')
        matrices = []
        target_vectors = []
        lengths = []

        for card, arm_laws, winners in oof_examples:
            if not winners or not arm_laws:
                continue
            orders, mat, _ = build_meta_features(card, arm_laws)
            win_set = {tuple(t) for t in winners}
            matched = [i for i, o in enumerate(orders) if o in win_set]
            if not matched:
                continue
            y = np.zeros(len(orders), dtype=np.float64)
            for idx in matched:
                y[idx] = 1.0 / len(matched)
            matrices.append(mat)
            target_vectors.append(y)
            lengths.append(len(orders))

        _need(len(lengths) >= 4, 'INSUFFICIENT_STACKING_EXAMPLES')

        big_x = np.concatenate(matrices, axis=0)
        big_y = np.concatenate(target_vectors, axis=0)
        offsets = np.r_[0, np.cumsum(lengths)]
        n_races = len(lengths)
        n_feat = len(META_FEATURES)

        # Prior anchor: equal share across observed learned arms + light tactical share
        w0 = np.zeros(n_feat, dtype=np.float64)
        learned_indices = [META_FEATURES.index(f'lp_{a}') for a in ('trees_v2', 'dt_r1', 'gorione')]
        active_learned = [i for i in learned_indices if np.any(big_x[:, i] != 0.0)]
        if active_learned:
            for idx in active_learned:
                w0[idx] = 0.88 / len(active_learned)
        tactical_indices = [META_FEATURES.index(f'lp_{a}') for a in ('model_b', 'display_b')]
        active_tactical = [i for i in tactical_indices if np.any(big_x[:, i] != 0.0)]
        if active_tactical:
            for idx in active_tactical:
                w0[idx] = 0.12 / len(active_tactical)

        # Non-negativity bounds on direct log-prob terms; bounded [-2, 2] on interaction adjustments
        bounds = []
        for name in META_FEATURES:
            if name.startswith('lp_') or name == 'consensus_mean_lp':
                bounds.append((0.0, 2.5))
            else:
                bounds.append((-1.5, 1.5))

        def loss_and_grad(w):
            scores = big_x @ w
            probs = order_v2.group_softmax(scores, offsets)
            # Cross-entropy over races + L2 shrinkage toward prior anchor w0
            win_probs = np.add.reduceat(probs * big_y, offsets[:-1])
            nll = -float(np.sum(np.log(np.maximum(win_probs, 1e-15)))) / n_races
            diff_w = w - w0
            reg = 0.5 * (l2_penalty / n_races) * float(np.dot(diff_w, diff_w))

            # Exact gradient for grouped softmax with soft target big_y summing to 1 per group
            residual = (probs - big_y) / n_races
            grad = big_x.T @ residual + (l2_penalty / n_races) * diff_w
            return nll + reg, grad

        init_nll, _ = loss_and_grad(w0)
        res = minimize(
            loss_and_grad,
            w0,
            method='L-BFGS-B',
            jac=True,
            bounds=bounds,
            options={'maxiter': max_iter, 'ftol': 1e-9},
        )
        fitted_w = np.asarray(res.x, dtype=np.float64)
        final_scores = big_x @ fitted_w

        # Post-fit scalar temperature check
        def temp_nll(temp):
            p = order_v2.group_softmax(final_scores / temp, offsets)
            wp = np.add.reduceat(p * big_y, offsets[:-1])
            return -float(np.sum(np.log(np.maximum(wp, 1e-15)))) / n_races

        best_temp = 1.0
        best_nll = temp_nll(1.0)
        for cand_t in (0.85, 0.92, 1.0, 1.08, 1.18):
            val = temp_nll(cand_t)
            if val < best_nll:
                best_nll = val
                best_temp = cand_t

        meta = {
            'oof_races': n_races,
            'prior_log_loss': round(init_nll, 6),
            'fitted_log_loss': round(best_nll, 6),
            'optimizer_converged': bool(res.success),
            'l2_penalty': l2_penalty,
            'weights_by_feature': {
                name: round(float(val), 6)
                for name, val in zip(META_FEATURES, fitted_w, strict=True)
            },
        }
        return cls(
            feature_names=META_FEATURES,
            weights=fitted_w,
            temperature=best_temp,
            l2_penalty=l2_penalty,
            fit_meta=meta,
        )

    def predict_race(self, card, arm_laws, *, venue_geometry=None):
        """Return ``(JointFinish, enriched_meta_dict)`` for downstream S/A/B/C/D filtering."""
        orders, mat, diagnostics = build_meta_features(card, arm_laws, venue_geometry=venue_geometry)
        cars = tuple(sorted(r['car'] for r in card['riders']))
        logits = (mat @ self.weights) / self.temperature
        max_logit = float(np.max(logits))
        exp_scores = np.exp(logits - max_logit)
        probs = exp_scores / float(np.sum(exp_scores))
        trifecta_map = {order: float(prob) for order, prob in zip(orders, probs, strict=True)}
        joint = JointFinish(cars, trifecta_map, tail=(0.0, 0.0))

        regime_info = _classify_tactical_regime(joint, card, diagnostics)
        enriched_meta = {
            **diagnostics,
            **regime_info,
            'model_id': MODEL_ID,
        }
        return joint, enriched_meta

    def to_dict(self):
        payload = {
            'schema': SCHEMA,
            'model_id': MODEL_ID,
            'feature_names': list(self.feature_names),
            'weights': [float(v) for v in self.weights],
            'temperature': float(self.temperature),
            'l2_penalty': float(self.l2_penalty),
            'fit_meta': dict(self.fit_meta),
        }
        payload['model_sha256'] = _digest(payload)
        return payload

    @classmethod
    def from_dict(cls, payload):
        _need(type(payload) is dict and payload.get('schema') == SCHEMA, 'MANIFEST_SCHEMA')
        body = {k: v for k, v in payload.items() if k != 'model_sha256'}
        _need(_digest(body) == payload.get('model_sha256'), 'MANIFEST_SHA_MISMATCH')
        names = tuple(payload['feature_names'])
        _need(names == META_FEATURES, 'MANIFEST_FEATURES_MISMATCH')
        weights = np.asarray(payload['weights'], dtype=np.float64)
        _need(weights.shape == (len(META_FEATURES),) and np.isfinite(weights).all(), 'MANIFEST_WEIGHTS')
        temp = float(payload['temperature'])
        _need(isfinite(temp) and 0.1 <= temp <= 10.0, 'MANIFEST_TEMPERATURE')
        return cls(
            feature_names=names,
            weights=weights,
            temperature=temp,
            l2_penalty=float(payload.get('l2_penalty', 1.0)),
            fit_meta=dict(payload.get('fit_meta', {})),
        )
