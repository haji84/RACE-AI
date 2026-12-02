"""Regression tests for the fixed protected editorial phase replay."""

from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai.gorical import editorial_phase as study


class EditorialPhaseTests(TestCase):
    def setUp(self):
        self.guard = ExitStack()
        self.addCleanup(self.guard.close)
        self.repo = '/synthetic-repo'
        self.key = b'fixture-only-owner-key'
        self.names = {number: f'Fixture Rider {number}' for number in range(1, 10)}
        self.ids = ('fixture-race-A', 'fixture-race-B')
        self.cases = tuple(study.EditorialCase(
            race_id, f'{n + 1}' * 64, f'{n + 3}' * 64, f'{n + 5}' * 64,
            self.name_hash(n + 1), self.name_hash(4),
        ) for n, race_id in enumerate(self.ids))
        self.guard.enter_context(patch.object(study, 'CASES', self.cases))
        self.store = Mock(head=study.INDEX, index=dict(
            originals={case.race_id: dict(evidence_sha256=case.original_sha256,
                        cutoff_at='2026-11-21T18:23:00+09:00') for case in self.cases},
            results={case.race_id: [dict(evidence_sha256=case.result_sha256,
                      observed_at='2026-11-21T12:09:11+00:00')] for case in self.cases},
        ))
        self.record_store = self.guard.enter_context(
            patch('race_ai.keirin_official_nationwide_records.RecordStore', return_value=self.store))
        self.guard.enter_context(patch('race_ai.keirin_official_nationwide_records.prefetch_original_sources'))
        official_history = self.guard.enter_context(patch.object(study, 'OfficialHistory'))
        self.guard.enter_context(patch.object(study.VenueStore, 'load'))
        self.reader = official_history.return_value
        self.events = []
        self.inputs = self.guard.enter_context(patch.object(study, '_source_bundle', side_effect=self.source))
        self.predict = self.guard.enter_context(patch.object(study, 'predict', side_effect=self.prediction))
        self.reader._latest.side_effect = self.result
        self.result_record = self.guard.enter_context(patch.object(study, 'official_history_record',
                                                                  side_effect=lambda row, at: row))
        self.roster = self.guard.enter_context(patch.object(study, 'project_sp_starter_row',
                                                           side_effect=self.roster_row))

    def name_hash(self, number):
        return sha256(self.names[number].replace(' ', '').encode()).hexdigest()

    def source(self, store, race_id, *, at, **kwargs):
        self.events.append(('source', race_id))
        return SimpleNamespace(
            card={'race_id': race_id, 'inputs_as_of': at, 'entrants': [
                dict(number=car, rider_id=f'official:{car:06d}') for car in self.names]},
            history=[{'race_id': 'prior-only-record', 'available_at': '2026-11-20T03:00:00+00:00'}],
            comparison_args={'payload': {'baseline_arguments': {'card_arguments': {'race_id': race_id}}},
                             'original': {'snapshot': {'private': 'fixture-protected-original'}}},
            comparison_proof={'history_snapshot_sha256': '7' * 64, 'history_races': 1},
        )

    def prediction(self, card, history, *, seed, config):
        self.events.append(('predict', card['race_id']))
        self.assertEqual(history[0]['race_id'], 'prior-only-record')
        self.assertEqual(card['inputs_as_of'], '2026-11-21T09:08:00+00:00')
        self.assertEqual((config.trials, config.max_trials), (1000, 1000))
        leaders = dict.fromkeys(map(str, self.names), 0.0)
        leaders[str(self.ids.index(card['race_id']) + 1)] = 1.0
        return {'phases': {'FINAL_HOME': {'leader': leaders}}, 'model_version': 'fixture-model'}

    def result(self, store, original, versions, at):
        self.events.append(('result', original['evidence_sha256']))
        self.assertEqual(len(versions), 1)
        self.assertGreater(at.isoformat(), versions[0]['observed_at'])
        return dict(
            race_id=self.ids[0 if original['evidence_sha256'] == self.cases[0].original_sha256 else 1],
            source_original_evidence_sha256=original['evidence_sha256'],
            result_revision_evidence_sha256=versions[0]['evidence_sha256'],
            result_source_sha256='a' * 64, finish=[4, 1, 2, 3, 5, 6, 7, 8, 9],
        )

    def roster_row(self, card_args, snapshot):
        self.assertEqual(snapshot, {'private': 'fixture-protected-original'})
        return {'race_id': card_args['race_id'], 'source_at': '2026-11-21T04:15:00+00:00',
                'riders': [dict(number=car, registration=f'{car:06d}', name=name)
                           for car, name in self.names.items()]}

    def run_audit(self, **overrides):
        args = dict(repo=self.repo, day=study.DAY, index_commit=study.INDEX, private_pem=self.key)
        return study.run_editorial_phase_audit(**(args | overrides))

    def test_fixed_pair_uses_timing_boundary_then_scores_only_in_aggregate(self):
        report = self.run_audit()
        self.assertEqual(self.events[:4], [
            ('source', self.ids[0]), ('predict', self.ids[0]),
            ('source', self.ids[1]), ('predict', self.ids[1]),
        ])
        self.assertEqual([name for name, _ in self.events[4:]], ['result', 'result'])
        self.assertEqual(report['coverage']['scored'], 2)
        self.assertEqual(report['scores']['model']['hit1'], 2)
        self.assertAlmostEqual(report['scores']['uniform']['mean_log_loss'], 2.197224577)
        self.assertEqual(report['verified_video_timing'], 0)
        self.assertEqual(report['genuine_pre_cutoff_gorical_originals'], 0)
        self.assertEqual(len(report['evidence_sha256']), 64)
        public = json.dumps(report)
        for redacted in (*self.ids, self.names[1], self.key.decode(), 'fixture-protected-original',
                         'prior-only-record', self.cases[0].result_sha256, '000001'):
            self.assertNotIn(redacted, public)

    def test_rejects_unregistered_pin_or_key_before_opening(self):
        for override in (dict(index_commit='0' * 40), dict(day='2026-11-22'), dict(private_pem=b'')):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.run_audit(**override)
        self.record_store.assert_not_called()

    def test_ambiguous_registered_result_is_held_without_partial_metrics(self):
        versions = self.store.index['results'][self.ids[1]]
        versions.append(versions[0] | {'evidence_sha256': '8' * 64})
        report = self.run_audit()
        self.assertEqual(report['coverage']['scored'], 1)
        self.assertEqual(report['holds'], {'pinned_result_held': 1})
        self.assertIsNone(report['scores'])
        self.assertEqual(self.reader._latest.call_count, 1)

    def test_mismatch_between_editorial_winner_and_official_result_holds_pair(self):
        conflicting_cases = (self.cases[0], replace(self.cases[1], winner_sha256=self.name_hash(6)))
        with patch.object(study, 'CASES', conflicting_cases):
            report = self.run_audit()
        self.assertEqual(report['coverage']['scored'], 1)
        self.assertEqual(report['holds'], {'editorial_identity_held': 1})
        self.assertIsNone(report['scores'])
