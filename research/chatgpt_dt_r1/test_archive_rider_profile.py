import unittest

from research.chatgpt_dt_r1.archive_rider_profile import ARCHIVE_PROFILE_LAYOUT, archived_profile_target
from research.chatgpt_dt_r1.data import IDENTITY_STATUS, PINNED_SOURCE_SHA256, input_digest
from research.chatgpt_dt_r1.model import _verify_feature_binding
from research.chatgpt_dt_r1.test_rider_line_history import example


def card(day, finish=()):
    normalized = example(day, [[1, 2, 3], [4]], finish)
    normalized.update(top3=list(finish[:3]) if finish else None, finish=list(finish) if finish else None)
    for rider in normalized['riders']:
        rider.update(identity_key=f"fictional-{rider['car']}", identity_status=IDENTITY_STATUS,
                     identity_usable=True)
    normalized['input_sha256'] = input_digest(normalized)
    return normalized


class ArchiveRiderProfileTest(unittest.TestCase):
    def test_earlier_windows_tactics_and_opponents_feed_rider_and_line(self):
        earlier = card('2025-10-01', [1, 2, 3, 4])
        earlier['archive_personal_result'] = dict(source_sha256=PINNED_SOURCE_SHA256['keirin.db'],
                                                   s_car=2, b_car=1, winner_tactic=1)
        result = archived_profile_target(card('2026-01-01'), [earlier])
        self.assertEqual(result['feature_names'], ARCHIVE_PROFILE_LAYOUT)
        _verify_feature_binding(result, required=True)
        features = [dict(zip(result['feature_names'], row)) for row in result['features']]
        self.assertEqual(features[0]['history_profile_count_90d'], 0.)
        self.assertGreater(features[0]['history_profile_count_365d'], 0.)
        self.assertEqual(features[0]['history_profile_makuri_wins'], 1.)
        self.assertEqual(features[0]['history_profile_b_rate'], 1.)
        self.assertEqual(features[1]['history_profile_s_rate'], 1.)
        self.assertLess(features[1]['history_profile_predecessor_strength_gap'], 0.)
        self.assertGreater(features[0]['history_profile_opponent_strength'], 0.)
        self.assertEqual(features[3]['history_profile_teammate_strength_vs_field'], 0.)

    def test_same_day_is_refused_and_target_results_never_materialize_as_profile(self):
        target = card('2026-01-01')
        clean = archived_profile_target(target, [])
        mutated = archived_profile_target(dict(target, top3=[1, 2, 3], archive_personal_result={'unknown': True}), [])
        self.assertEqual(mutated['feature_input_sha256'], clean['feature_input_sha256'])
        with self.assertRaisesRegex(ValueError, 'ARCHIVE_PROFILE_HISTORY_MUST_PRECEDE_RACE_DAY'):
            archived_profile_target(target, [card('2026-01-01', [1, 2, 3, 4])])

    def test_missing_markers_have_no_sample_and_unpinned_source_is_refused(self):
        earlier = card('2025-12-30', [1, 2, 3, 4])
        result = archived_profile_target(card('2026-01-01'), [earlier])
        columns = dict(zip(result['feature_names'], result['features'][0]))
        self.assertEqual(columns['history_profile_b_count'], 0.)
        self.assertEqual(columns['history_profile_tactic_count'], 0.)
        earlier['archive_personal_result'] = dict(source_sha256='0'*64, s_car=None, b_car=1, winner_tactic=None)
        with self.assertRaisesRegex(ValueError, 'ARCHIVE_PROFILE_UNEXPECTED_RESULT_SOURCE'):
            archived_profile_target(card('2026-01-01'), [earlier])
