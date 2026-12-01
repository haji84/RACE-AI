import unittest
from datetime import date

import numpy as np

from research.chatgpt_dt_r1 import official_window_refit as refit
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.shared_line_scenarios import rank_choices


class OfficialWindowRefitTests(unittest.TestCase):
    def history(self):
        return dict(race_id='fixture', day='2026-02-02', venue_code='01', field_supported=True, race_class='S', riders=[
            dict(car=car, identity_key=str(car), identity_usable=True,
                 published_line_role='先行', rider_class='S1') for car in range(1, 6)
        ], result_rows=[
            dict(car=car, rank=car, absence=False, cancelled=False, incident=False,
                 half_lap_seconds=12.1, final_lap_seconds=24.2, sb_mark='B' if car == 1 else '')
            for car in range(1, 6)
        ])

    def test_prior_has_only_observable_state(self):
        source = self.history()
        filtered = refit.official_style_history(source)
        self.assertEqual(filtered['race_class'], 'UNKNOWN')
        self.assertEqual([row['rank'] for row in filtered['result_rows']], list(range(1, 6)))
        self.assertTrue(all(row.get(key) is None for row in filtered['result_rows'] for key in
                            ('sb_mark', 'half_lap_seconds', 'final_lap_seconds')))
        self.assertEqual(source['result_rows'][0]['sb_mark'], 'B')
        self.assertEqual(refit.official_style_history(dict(source, race_class='L1'))['race_class'], 'L1')

    def test_requires_complete_prior_roster(self):
        source = self.history()
        self.assertIsNone(refit.official_style_history(dict(source, result_rows=source['result_rows'][:-1])))
        source['result_rows'][4]['absence'] = True
        self.assertIsNone(refit.official_style_history(source))
        source['result_rows'][4]['absence'] = False
        source['riders'][4]['identity_key'] = '4'
        self.assertIsNone(refit.official_style_history(source))

    def test_exact_calendar_cutoff(self):
        observations = [(prior, [dict(refit.official_style_history(self.history()),
                                     race_id=prior.isoformat(), day=prior.isoformat())])
                        for prior in (date(2026, 1, 29), date(2026, 1, 30), date(2026, 2, 6))]
        builder = refit.prior_builder(observations, date(2026, 2, 6), refit.LOOKBACK_DAYS)
        self.assertEqual([row['day'] for row in builder.history['1']], ['2026-01-30'])

    def test_masks_card_fields_unavailable_in_ordinary_official_path(self):
        source = self.history()
        source.update(lines_known=True, lines_applicable=True, line_groups=[[1, 3], [4, 2, 5]])
        for rider in source['riders']:
            rider.update(competition_points=100., age=16, style='MAKURI', gear_ratio=3.9,
                         win_rate=.4, top2_rate=.7, top3_rate=.6)
        masked = refit.official_style_card(source)
        self.assertIsNone(refit.target_hold(masked))
        self.assertEqual(masked['line_groups'], source['line_groups'])
        self.assertEqual(masked['riders'][0]['style'], 'UNKNOWN')
        self.assertTrue(all(masked['riders'][0][key] is None for key in
                            ('published_line_role', 'age', 'gear_ratio', 'top2_rate', 'top3_rate')))
        self.assertEqual(refit.target_hold(dict(masked, lines_known=False)), 'held_line')

    def test_expanding_compact_model_preserves_distribution(self):
        full_names = ('points','style_unknown','history_numeric_log','history_b_rate')
        compact = RankModel.zero((full_names[0], full_names[2]))
        compact.weights[:3] = [[.3, .6], [-.4, .2], [.7, .1]]
        compact.pair_weights[1:, 0] = .17
        compact.fit_meta['feature_mask'] = [True, True]
        compact.temperature = .92
        expanded = refit.expand_model(compact, full_names, [0, 2])
        card = dict(riders=[dict(car=1), dict(car=3), dict(car=4), dict(car=6)],
                    lines_known=True, line_groups=[[3, 6], [1, 4]], feature_names=full_names,
                    features=np.array([[.4, 1., .16, 10.], [.7, 0., .3, 5.],
                                       [.1, 0., .7, -1.], [.6, 0., .2, 6.]]))
        compact_card = dict(card, features=card['features'][:, [0, 2]], feature_names=compact.feature_names)
        for left, right in zip(rank_choices(compact, compact_card)[1], rank_choices(expanded, card)[1], strict=True):
            np.testing.assert_allclose(left, right, atol=1e-14, rtol=0)
        self.assertEqual(expanded.fit_meta['feature_mask'], [True, False, True, False])
