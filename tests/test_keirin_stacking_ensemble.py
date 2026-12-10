"""Unit and end-to-end tests for keirin_stacking_ensemble and keirin_stacking_study."""
from itertools import permutations
import math
from pathlib import Path
import random
import tempfile
import unittest

from race_ai import keirin_learned_order_v2 as order_v2
from race_ai import keirin_selection_filter as sel_filter
from race_ai import keirin_stacking_ensemble as stacking
from scripts import keirin_stacking_study as stacking_study
from tests.test_keirin_learned_order_v2 import _build_synthetic_archive, _make_7car_race


def _synthetic_arm_law(cars, preferred_top3, concentration=2.2):
    orders = list(permutations(cars, 3))
    raw = {}
    for idx, o in enumerate(orders):
        score = -0.015 * idx
        if o == preferred_top3:
            score += concentration
        elif o[:2] == preferred_top3[:2]:
            score += concentration * 0.65
        elif o[0] == preferred_top3[0]:
            score += concentration * 0.30
        raw[o] = math.exp(score)
    total = math.fsum(raw.values())
    return {o: v / total for o, v in raw.items()}


class StackingEnsembleTests(unittest.TestCase):
    def test_dt_r1_card_scorer_and_tactical_b_produce_normalized_laws(self):
        scorer = stacking.DtR1CardScorer.from_repository()
        self.assertIsNotNone(scorer.dt_r1)
        self.assertIsNotNone(scorer.venues)

        card = _make_7car_race(race_id='202611051101', sole_nige=True)
        dt_out = scorer.score_card(card, as_of='2026-11-05T01:00:00+00:00')
        self.assertIn('dt_r1', dt_out)
        self.assertEqual(len(dt_out['dt_r1']), 7 * 6 * 5)
        self.assertAlmostEqual(sum(dt_out['dt_r1'].values()), 1.0, places=6)

        tac_out = stacking.infer_tactical_b_distributions(card)
        self.assertIn('model_b', tac_out)
        self.assertIn('display_b', tac_out)
        for arm_name, law in tac_out.items():
            self.assertEqual(len(law), 7 * 6 * 5, msg=arm_name)
            self.assertAlmostEqual(sum(law.values()), 1.0, places=6)
            self.assertTrue(all(p > 0.0 for p in law.values()))

    def test_optional_gorione_arm_integrates_seamlessly_when_supplied(self):
        # Verify DtR1CardScorer with an injected gorione RankModel scores both dt_r1 and gorione
        base_scorer = stacking.DtR1CardScorer.from_repository()
        dual_scorer = stacking.DtR1CardScorer(
            dt_r1_model=base_scorer.dt_r1,
            venue_store=base_scorer.venues,
            gorione_model=base_scorer.dt_r1,
        )
        card = _make_7car_race(race_id='202611053102', sole_nige=True)
        laws = dual_scorer.score_card(card, as_of='2026-11-05T01:00:00+00:00')
        self.assertEqual(set(laws), {'dt_r1', 'gorione'})

        orders, mat, diag = stacking.build_meta_features(card, {
            'trees_v2': laws['dt_r1'],
            **laws,
            **stacking.infer_tactical_b_distributions(card),
        })
        self.assertEqual(len(orders), 210)
        self.assertEqual(mat.shape, (210, len(stacking.META_FEATURES)))
        self.assertEqual(set(diag['available_arms']), set(stacking.BASE_ARMS))
        self.assertTrue(diag['learned_top1_agreement'])

    def test_meta_learner_fit_roundtrip_and_solid_vs_upset_filter_integration(self):
        rng = random.Random(77)
        cars = (1, 2, 3, 4, 5, 6, 7)
        oof_examples = []
        cal_filter_rows = []

        for i in range(24):
            sole = (i % 2 == 0)
            card = _make_7car_race(race_id=f'202610{(i % 20) + 1:02d}11{(i % 9) + 1:02d}', sole_nige=sole)
            # Line [1, 2, 3] vs [4, 5]: suji is (1, 2, 3), clash upset is (4, 1, 5)
            target = (1, 2, 3) if sole else (4, 5, 2)
            v2_law = _synthetic_arm_law(cars, target, concentration=2.6 if sole else 1.8)
            dt_law = _synthetic_arm_law(cars, target if sole else (4, 1, 5), concentration=2.4 if sole else 2.2)
            tac_laws = stacking.infer_tactical_b_distributions(card)
            arm_laws = {'trees_v2': v2_law, 'dt_r1': dt_law, **tac_laws}
            oof_examples.append((card, arm_laws, {target}))

        meta_model = stacking.StackingMetaModel.fit(oof_examples, l2_penalty=1.5)
        payload = meta_model.to_dict()
        restored = stacking.StackingMetaModel.from_dict(payload)
        self.assertEqual(payload['model_id'], stacking.MODEL_ID)

        for idx, (card, arm_laws, winners) in enumerate(oof_examples):
            joint, meta = restored.predict_race(card, arm_laws)
            ranked = sorted(joint.trifectas(), key=lambda o: (-joint.trifectas()[o], o))
            hit = any(t in winners for t in ranked[:6])
            cal_filter_rows.append((joint, meta, hit or (idx % 3 == 0)))

        policy = sel_filter.SelectionFilterPolicy.fit(
            cal_filter_rows,
            config=sel_filter.FilterConfig(market='trifecta', points=6, prefer_seven_car=True),
        )

        # Case A: Sole-nige race where v2 and DT-R1 agree on suji (1, 2, 3) -> SOLID_SUJI / 堅実勝負
        solid_card = _make_7car_race(race_id='202611101101', sole_nige=True)
        solid_arms = {
            'trees_v2': _synthetic_arm_law(cars, (1, 2, 3), concentration=3.4),
            'dt_r1': _synthetic_arm_law(cars, (1, 2, 3), concentration=3.2),
            **stacking.infer_tactical_b_distributions(solid_card),
        }
        solid_joint, solid_meta = restored.predict_race(solid_card, solid_arms)
        solid_dec = policy.evaluate_race(solid_joint, solid_meta)
        self.assertIn(solid_dec['rank'], ('SS', 'S', 'A'))
        self.assertEqual(solid_dec['play_style'], 'SOLID_SUJI')
        self.assertIn('堅実勝負', solid_dec['reason_ja'])
        self.assertAlmostEqual(sum(solid_joint.trifectas().values()), 1.0, places=6)

        # Case B: Multi-nige clash race where separate-line orders dominate -> TACTICAL_UPSET / 展開波乱狙い
        clash_card = _make_7car_race(race_id='202611102402', sole_nige=False)
        clash_arms = {
            'trees_v2': _synthetic_arm_law(cars, (4, 1, 5), concentration=3.2),
            'dt_r1': _synthetic_arm_law(cars, (5, 4, 1), concentration=2.9),
            **stacking.infer_tactical_b_distributions(clash_card),
        }
        clash_joint, clash_meta = restored.predict_race(clash_card, clash_arms)
        clash_dec = policy.evaluate_race(clash_joint, clash_meta)
        self.assertNotEqual(clash_dec['rank'], 'D')
        self.assertEqual(clash_dec['play_style'], 'TACTICAL_UPSET')
        self.assertIn('展開波乱狙い', clash_dec['reason_ja'])

    def test_end_to_end_stacking_study_compares_v2_dt_r1_and_stacking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'synthetic_stacking.db'
            out_dir = root / 'private_stacking_out'
            out_dir.mkdir(mode=0o700)
            _build_synthetic_archive(db_path)

            report = stacking_study.run(
                [db_path],
                out_dir,
                threads=1,
                allow_unpinned=True,
                train_window=('20260901', '20260929'),
                calibrate_window=('20261001', '20261029'),
                evaluate_window=('20261101', '20261122'),
                train_results_before='20260930',
                calibration_results_before='20261031',
                v2_num_rounds=8,
                min_data_in_leaf=4,
            )

            self.assertEqual(report['schema'], stacking_study.SCHEMA)
            self.assertEqual(report['coverage']['trifecta_settled'], 24)
            self.assertEqual(report['coverage']['exacta_settled'], 24)

            tri_arms = report['model_comparison']['trifecta']['arms']
            self.assertEqual(
                set(tri_arms),
                {order_v2.MODEL_ID, 'chatgpt-dt-r1', stacking.MODEL_ID},
            )
            for arm_id, metrics in tri_arms.items():
                self.assertEqual(metrics['races'], 24, msg=arm_id)
                self.assertIsNotNone(metrics['mean_log_loss'])
                for k in (1, 2, 4, 6, 8, 9, 12):
                    self.assertIn(f'Hit@{k}', metrics['hit_rates'])

            # Rank selection and play_style breakdown are populated for primary ticket budgets
            for series in ('trifecta_top4', 'trifecta_top6', 'trifecta_top8', 'trifecta_top12'):
                self.assertIn(series, report['rank_selection'])
                self.assertEqual(report['rank_selection'][series]['ALL']['races'], 24)
                self.assertIn(series, report['play_style_breakdown'])


if __name__ == '__main__':
    unittest.main()
