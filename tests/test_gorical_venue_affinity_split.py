from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from race_ai.gorical import venue_affinity_split as split
from research.chatgpt_dt_r1.official_history import OfficialHistory


class RetainedVenueAffinitySplitTests(unittest.TestCase):
    def test_training_censors_revision_at_boundary_and_holds_late_original(self):
        timely = {'cutoff_at': '2026-12-01T11:00:00+09:00', 'observed_at': '2026-12-01T10:45:00+09:00',
                  'evidence_sha256': 'a' * 64}
        late = dict(timely, observed_at='2026-12-01T10:45:01+09:00')
        prior = {'observed_at': '2026-12-01T23:59:59+09:00', 'evidence_sha256': '1' * 64}
        boundary = {'observed_at': '2026-12-02T00:00:00+09:00', 'evidence_sha256': '2' * 64}
        revised = {'observed_at': '2026-12-02T00:00:01+09:00', 'evidence_sha256': '3' * 64}
        index = {'originals': {'202612011101': timely, '202612011102': late, '202612011103': timely},
                 'results': {'202612011101': [prior, boundary, revised], '202612011102': [prior],
                             '202612011103': [boundary]}}
        eligible = split._training_index(index)
        self.assertEqual(eligible, {'originals': {'202612011101': timely}, 'results': {'202612011101': [prior]}})
        self.assertEqual(len(index['results']['202612011101']), 3)

    def test_targets_are_frozen_from_originals_and_exclude_preliminary_cases(self):
        day = '2026-12-04'
        prefix = day.replace('-', '') + '11'
        first, no_outcome, late = (prefix + suffix for suffix in ('01', '02', '03'))
        original = {'cutoff_at': day + 'T11:00:00+09:00', 'observed_at': day + 'T10:45:00+09:00',
                    'evidence_sha256': 'a' * 64}
        index = {'originals': {first: original, no_outcome: original,
                               late: dict(original, observed_at=day + 'T10:45:01+09:00')},
                 'results': {first: [{'evidence_sha256': 'd' * 64}]}}
        with patch.object(split, '_registered_sample', return_value=(None, (), (first,), split.PRELIMINARY_STUDY_SHA256, 14)):
            with patch.object(split, 'PRELIMINARY_COUNT', 1):
                excluded = split._preliminary_exclusions(Path('.'), day, b'key')
        self.assertEqual(split._evaluation_frame(index, excluded), [[no_outcome, 'a' * 64]])

    def test_frozen_reader_can_replay_only_registered_training_versions_and_t15_targets(self):
        day = '2026-12-02'
        rid = '202612021102'
        end = split.clock(day + 'T10:45:00+09:00')
        target_store = SimpleNamespace(repo=Path('.'), head=split.ARCHIVE_PIN, day=day,
                                       index={'originals': {rid: {'cutoff_at': day + 'T11:00:00+09:00'}}})
        original = {'race_id': '202612011101', 'cutoff_at': '2026-12-01T11:00:00+09:00', 'evidence_sha256': 'b' * 64}
        prior = {'evidence_sha256': 'c' * 64, 'observed_at': '2026-12-01T12:00:00+09:00'}
        train_store = SimpleNamespace(day='2026-12-01', index={'originals': {original['race_id']: original},
                                                              'results': {original['race_id']: [prior]}})
        reader = split._FrozenAffinityHistory(target_store, b'key', {train_store.day: train_store}, (rid,))
        target = {'race_id': rid, 'day': day, 'cutoff_at': day + 'T11:00:00+09:00'}
        with patch.object(OfficialHistory, '_arguments_for_target', return_value={'verified': True}) as arguments:
            self.assertEqual(reader._arguments_for_target(target, end.isoformat()), {'verified': True})
            arguments.assert_called_once()
            for changed, at in ((dict(target, race_id='202612021103'), end),
                                (dict(target, cutoff_at=day + 'T11:01:00+09:00'), end),
                                (target, split.clock(day + 'T10:46:00+09:00'))):
                with self.subTest(changed=changed, at=at), self.assertRaisesRegex(ValueError, 'TARGET_CLOCK'):
                    reader._arguments_for_target(changed, at.isoformat())
        self.assertIs(reader._store(train_store.day), train_store)
        self.assertEqual(reader._store(day).index['results'], {})
        row = {'race_class': 'UNKNOWN', 'source_verified_at': '2026-12-01T10:45:00+09:00'}
        with patch.object(OfficialHistory, '_latest', return_value=row) as latest:
            with self.assertRaisesRegex(ValueError, 'TRAINING_SCOPE'):
                reader._latest(target_store, original, [prior], end)
            with self.assertRaisesRegex(ValueError, 'TRAINING_SCOPE'):
                reader._latest(train_store, original, [dict(prior, evidence_sha256='d' * 64)], end)
            latest.assert_not_called()
            self.assertIs(reader._latest(train_store, original, [prior], end), row)
            self.assertEqual(latest.call_args.args[-1], split.FIT_FREEZE)
            latest.return_value = dict(row, source_verified_at='2026-12-01T10:45:01+09:00')
            self.assertIsNone(reader._latest(train_store, original, [prior], end))

    def test_wrong_pin_fails_before_opening_any_index(self):
        with patch.object(split.records, 'RecordStore') as store:
            with self.assertRaisesRegex(ValueError, 'FIXED_SCOPE'):
                split.load_retained_venue_affinity_sample(Path('.'), 'f' * 40, '2026-12-02', b'key')
            store.assert_not_called()

    def test_sample_checks_both_manifests_and_never_requires_target_outcome_index(self):
        train_day, eval_day = '2026-12-01', '2026-12-02'
        train_race, eval_race = '202612011101', '202612021101'
        original = {'cutoff_at': train_day + 'T11:00:00+09:00', 'observed_at': train_day + 'T10:45:00+09:00',
                    'evidence_sha256': 'a' * 64}
        train_index = {'originals': {train_race: original}, 'results': {train_race: [
            {'observed_at': train_day + 'T12:00:00+09:00', 'evidence_sha256': 'b' * 64}]}}
        eval_original = dict(original, cutoff_at=eval_day + 'T11:00:00+09:00',
                             observed_at=eval_day + 'T10:45:00+09:00', evidence_sha256='c' * 64)
        eval_index = {'originals': {eval_race: eval_original}}
        training_pin = split.digest({train_day: [[train_race, 'a' * 64, ['b' * 64]]]})
        evaluation_pin = split.digest({eval_day: [[eval_race, 'c' * 64]]})

        def record(repo, day, *, index_commit, reuse_owner_key):
            self.assertTrue(reuse_owner_key)
            return SimpleNamespace(repo=repo, day=day, head=index_commit,
                                   index={train_day: train_index, eval_day: eval_index}[day])

        with (patch.object(split, 'TRAIN_DAYS', (train_day,)), patch.object(split, 'EVAL_DAYS', (eval_day,)),
              patch.object(split, 'TRAINING_MANIFEST_SHA256', training_pin),
              patch.object(split, 'EVALUATION_MANIFEST_SHA256', evaluation_pin),
              patch.object(split.records, 'RecordStore', side_effect=record)):
            sample = split.load_retained_venue_affinity_sample(Path('.'), split.ARCHIVE_PIN, eval_day, b'key')
            self.assertEqual(sample.selected, (eval_race,))
            self.assertEqual(sample.evidence['independent_future_races'], 0)
            self.assertEqual(sample.evidence['training_index_candidates'], 1)
            self.assertNotIn(eval_race, repr(sample))
            eval_original['evidence_sha256'] = 'd' * 64
            with self.assertRaisesRegex(ValueError, 'EVALUATION_MANIFEST_CHANGED'):
                split.load_retained_venue_affinity_sample(Path('.'), split.ARCHIVE_PIN, eval_day, b'key')
