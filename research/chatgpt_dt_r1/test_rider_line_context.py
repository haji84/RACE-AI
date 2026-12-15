import unittest

from research.chatgpt_dt_r1.features import FEATURE_INDEX, FeatureBuilder, _bind_feature_input
from research.chatgpt_dt_r1.model import _verify_feature_binding
from research.chatgpt_dt_r1.rider_line_context import LINE_CONTEXT_NAMES, augment_line_context
from research.chatgpt_dt_r1.rider_line_history import LineRelationshipHistory
from research.chatgpt_dt_r1.test_rider_line_history import example


class RiderLineContextTest(unittest.TestCase):
    def row(self, groups):
        row = FeatureBuilder().transform(example('2026-01-01', groups))
        features = row['features']
        for name, values in (
            ('history_same_class_form', (.9, .5, .1, .3)),
            ('history_same_class_missing', (0, 0, 0, 1)),
            ('history_same_venue_form', (.7, .4, .8, .6)),
            ('history_same_venue_missing', (0, 0, 0, 1)),
            ('history_venue_half_lap_mean', (.55, .6, .65, 0)),
            ('history_venue_half_lap_missing', (0, 0, 0, 1)),
        ):
            features[:, FEATURE_INDEX[name]] = values
        return LineRelationshipHistory().augment(_bind_feature_input(row))

    def test_forms_are_linked_to_planned_roles_and_predecessors(self):
        row = self.row([[2, 1, 3], [4]])
        enriched = augment_line_context(row)
        self.assertEqual(enriched['feature_names'][-len(LINE_CONTEXT_NAMES):], LINE_CONTEXT_NAMES)
        _verify_feature_binding(enriched, required=True)
        self.assertNotEqual(enriched['feature_input_sha256'], row['feature_input_sha256'])
        lookup = [dict(zip(enriched['feature_names'], r)) for r in enriched['features']]
        self.assertAlmostEqual(lookup[0]['line_context_own_class_form_as_second'], .4)
        self.assertAlmostEqual(lookup[2]['line_context_own_class_form_as_third'], -.4)
        self.assertAlmostEqual(lookup[2]['line_context_venue_form_gap_to_predecessor'], .1)
        self.assertAlmostEqual(lookup[2]['line_context_bank_agari_gap_to_predecessor'], -.1)
        self.assertEqual(lookup[2]['line_context_bank_agari_pair_observed'], 1.)
        self.assertAlmostEqual(lookup[1]['line_context_teammate_class_form_vs_field'], 0.)
        self.assertAlmostEqual(lookup[2]['line_context_teammate_class_form_vs_field'], .2)
        self.assertFalse(enriched['features'][3, -len(LINE_CONTEXT_NAMES):].any())

    def test_missing_line_and_unobserved_timing_stay_missing(self):
        missing_line = augment_line_context(self.row([]))
        self.assertFalse(missing_line['features'][:, -len(LINE_CONTEXT_NAMES):].any())
        missing_timing = augment_line_context(self.row([[4, 1, 2], [3]]))
        self.assertFalse(missing_timing['features'][0, -2:].any())

    def test_altered_input_is_rejected(self):
        row = self.row([[1, 2, 3], [4]])
        row['line_groups'] = [[1, 3, 2], [4]]
        with self.assertRaisesRegex(ValueError, 'FEATURE_INPUT_HASH_MISMATCH'):
            augment_line_context(row)

    def test_target_outcome_cannot_change_features(self):
        row = self.row([[1, 2, 3], [4]])
        before = augment_line_context(row)
        after = augment_line_context(dict(row, top3=[3, 4, 2], result_rows=[{'car': 3, 'rank': 1}]))
        self.assertEqual(after['feature_input_sha256'], before['feature_input_sha256'])
