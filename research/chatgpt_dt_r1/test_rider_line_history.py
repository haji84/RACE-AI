from copy import deepcopy
import unittest

from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.features import FEATURE_NAMES, FeatureBuilder
from research.chatgpt_dt_r1.rider_line_history import (
    LINE_RELATIONSHIP_NAMES, LineRelationshipHistory, bind_archive_line_identities,
)


NAMES = ('架空 太郎', '見本 次郎', '試験 花子', '例示 三郎')


def example(day, groups, finish=(), *, cities=None):
    rid = day.replace('-', '') + '2505'
    raw = {'race_id': rid, 'source': 'pinned_monthly_csv', 'riders': [
        dict(car=car, name=name + '  群', pref='馬', term='115')
        for car, name in enumerate(NAMES, 1)
    ]}
    if cities:
        raw['riders'][1]['pref'] = cities
    record = dict(race_id=rid, day=day, cohort='retrospective', venue_code='25', race_class='S',
                  field_size=4, field_supported=True, lines_known=bool(groups), line_groups=groups,
                  lines_applicable=True, riders=[dict(car=i, competition_points=90 + i) for i in range(1, 5)])
    record['input_sha256'] = input_digest(record)
    record['result_rows'] = [dict(car=car, rank=rank) for rank, car in enumerate(finish, 1)]
    return bind_archive_line_identities(record, raw)


def values(row, car):
    index = next(n for n, rider in enumerate(row['riders']) if rider['car'] == car)
    return dict(zip(row['feature_names'], row['features'][index]))


class RiderLineHistoryTest(unittest.TestCase):
    def test_earlier_races_learn_role_and_known_partner(self):
        history = LineRelationshipHistory()
        history.update_day([example('2025-01-01', [[1, 2], [3, 4]], [2, 1, 3, 4])])
        history.update_day([example('2025-01-02', [[2], [1, 3, 4]], [1, 3, 4, 2])])
        profile = FeatureBuilder().transform(example('2025-01-03', [[1, 2], [3, 4]]))
        augmented = history.augment(profile)
        follower = values(augmented, 2)
        self.assertEqual(augmented['feature_names'], FEATURE_NAMES + LINE_RELATIONSHIP_NAMES)
        self.assertEqual(profile['feature_names'], FEATURE_NAMES)
        self.assertGreater(follower['line_relationship_role_win_lift'], 0)
        self.assertGreater(follower['line_relationship_team_top3_lift'], 0)
        self.assertGreater(follower['line_relationship_adjacent_ahead_edge'], 0)
        self.assertLess(values(augmented, 1)['line_relationship_adjacent_ahead_edge'], 0)
        self.assertNotEqual(profile['feature_input_sha256'], augmented['feature_input_sha256'])

    def test_no_same_day_or_future_history(self):
        row = example('2025-01-01', [[1, 2], [3, 4]], [1, 2, 3, 4])
        history = LineRelationshipHistory()
        history.update_day([row])
        with self.assertRaisesRegex(ValueError, 'LINE_HISTORY_MUST_PRECEDE_TARGET_DAY'):
            history.augment(FeatureBuilder().transform(row))
        with self.assertRaisesRegex(ValueError, 'LINE_HISTORY_DAY_ORDER_REQUIRED'):
            history.update_day([deepcopy(row)])

    def test_rejected_batch_does_not_add_any_line_history(self):
        valid = example('2025-01-01', [[1, 2], [3, 4]], [1, 2, 3, 4])
        invalid = dict(valid, race_id='202501012506', line_groups=[[1, 1], [3, 4]])
        history = LineRelationshipHistory()
        with self.assertRaisesRegex(ValueError, 'LINE_HISTORY_GROUPS_MUST_PARTITION_ROSTER'):
            history.update_day([valid, invalid])
        self.assertFalse(history.teammates)
        self.assertFalse(history.roles)
        self.assertIsNone(history.latest_day)

    def test_pair_lookup_respects_displayed_direction(self):
        history = LineRelationshipHistory()
        history.update_day([example('2025-02-01', [[1, 2], [3, 4]], [2, 1, 3, 4])])
        reversed_line = FeatureBuilder().transform(example('2025-02-02', [[2, 1], [3, 4]]))
        result = values(history.augment(reversed_line), 1)
        self.assertGreater(result['line_relationship_team_support'], 0)
        self.assertEqual(result['line_relationship_adjacent_support'], 0)

    def test_missing_or_mismatched_identity_cannot_borrow_partner_history(self):
        history = LineRelationshipHistory()
        history.update_day([example('2025-01-01', [[1, 2], [3, 4]], [1, 2, 3, 4])])
        target = example('2025-01-02', [[1, 2], [3, 4]], cities='山')
        result = values(history.augment(FeatureBuilder().transform(target)), 2)
        self.assertTrue(all(result[col] == 0 for col in LINE_RELATIONSHIP_NAMES))
        target['cohort'] = 'prospective'
        with self.assertRaisesRegex(ValueError, 'RETROSPECTIVE_LINE_IDENTITIES_REQUIRED'):
            history.augment(FeatureBuilder().transform(target))
