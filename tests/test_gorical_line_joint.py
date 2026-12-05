from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from race_ai import keirin_github_evidence_client, keirin_official_nationwide_records
from race_ai.gorical import model, official, score_privacy
from research.chatgpt_dt_r1 import official_history, venues
from scripts import keirin_gorical
from tests.test_gorical_line_trial import _inputs, _row


class GoricalLineJointTests(unittest.TestCase):
    def test_different_same_trial_pairing_with_identical_marginals(self):
        lines = [[1, 2], [3]]
        back = np.array([1, 3, 1, 3])
        same = model._same_line_back_to_winner(lines, back, np.array([2, 3, 2, 3]))
        other = model._same_line_back_to_winner(lines, back, np.array([3, 2, 3, 2]))
        self.assertEqual(same, dict(same_trial=1.0, independent_marginals=0.5))
        self.assertEqual(other, dict(same_trial=0.0, independent_marginals=0.5))

    def test_same_simulation_default_laws_and_wire_shape(self):
        inputs = _inputs(_row(8), [])
        options = dict(seed=441, config=model.SimulationConfig(trials=64, max_trials=64))
        baseline = model.predict(inputs.card, inputs.history, **options)
        diagnosed = model.predict(inputs.card, inputs.history, include_line_joint=True, **options)
        probabilities = diagnosed.pop('same_line_back_to_winner')
        for forecast in (baseline, diagnosed):
            del forecast['simulation']['elapsed_seconds']
        self.assertEqual(baseline, diagnosed)
        self.assertGreaterEqual(probabilities['same_trial'], 0)
        self.assertLessEqual(probabilities['same_trial'], 1)
        for invalid in (None, [[car] for car in range(1, 8)], [list(range(1, 8))]):
            card = dict(inputs.card, lines=invalid)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                model.predict(card, inputs.history, include_line_joint=True, **options)

    def test_scores_official_b_and_winner_only_when_both_in_registered_field(self):
        card = _inputs(_row(8), []).card
        truth = dict(finish=list(range(1, 8)), back_leader=2, entrants=card['entrants'])
        probabilities = dict(same_trial=1., independent_marginals=.5)
        scores = official._line_joint_scores(probabilities, card['lines'], truth)
        self.assertLess(scores['same_trial']['log_loss'], scores['independent_marginals']['log_loss'])
        scores = official._line_joint_scores(probabilities, card['lines'], dict(truth, back_leader=4))
        self.assertGreater(scores['same_trial']['brier'], scores['independent_marginals']['brier'])
        for mark in (None, 8, True):
            with self.assertRaises(ValueError):
                official._line_joint_scores(probabilities, card['lines'], dict(truth, back_leader=mark))


class OfficialLineJointReplayTests(unittest.TestCase):
    def replay(self, *, result='verified', line='known'):
        target = _row(2)
        cutoff = target['cutoff_at']
        at = '2026-12-02T00:33:00Z'
        meta = dict(race_id=target['race_id'], cutoff_at=cutoff, evidence_sha256='a' * 64)
        actual = dict(target, official_back_leader_car=2)
        if result == 'missing':
            actual = None
        elif result == 'exceptional':
            actual['result_rows'] = [dict(row) for row in actual['result_rows']]
            actual['result_rows'][1]['rank'] = 1
        elif result == 'missingB':
            actual['official_back_leader_car'] = None
        elif result == 'wrongRevision':
            actual['source_original_evidence_sha256'] = 'd' * 64
        if line == 'late':
            target['source_verified_at'] = '2026-12-02T00:34:00Z'
        card = official.official_race(_row(2), at)
        source = official.OfficialInputs(card, [], dict(target=target))
        store = SimpleNamespace(head=official.LINE_JOINT_ARCHIVE,
                                index=dict(originals={target['race_id']: meta}, results={target['race_id']: []}))
        reader = Mock()
        called = []

        def predict(card, history, **options):
            reader._latest.assert_not_called()
            called.append((card, history, options))
            return model.predict(card, history, **options)

        reader._latest.return_value = actual
        with (patch.object(keirin_official_nationwide_records, 'RecordStore', return_value=store),
              patch.object(keirin_official_nationwide_records, 'prefetch_original_sources'),
              patch.object(keirin_github_evidence_client, 'GitHubEvidenceClient'),
              patch.object(official_history, 'OfficialHistory', return_value=reader),
              patch.object(venues.VenueStore, 'load'),
              patch.object(official, '_source_bundle', return_value=source)):
            report = official.run_official_replay(repo=Path('.'), day=official.LINE_JOINT_DAY,
                index_commit=store.head, private_pem=b'fixture', count=96, predict=predict,
                config=model.SimulationConfig(), compare_line_joint=True)
        return report, called, reader

    def test_fixed_replay_once_and_counts_only_public_projection(self):
        report, called, reader = self.replay()
        self.assertEqual(len(called), 1)
        self.assertTrue(called[0][2]['include_line_joint'])
        self.assertEqual(called[0][2]['config'].trials, 1000)
        reader._latest.assert_called_once()
        self.assertEqual(report['scores']['trifecta']['races'], 1)
        scores = report['line_joint_comparison']['scores']
        self.assertEqual(set(scores), {'same_trial', 'independent_marginals'})
        public = official.public_line_joint_replay(report)
        self.assertEqual(public['counts']['paired_races'], 1)
        self.assertEqual(public['state'], 'SCORED_RESEARCH_ONLY')
        self.assertEqual(public['independent_future_races'], 0)
        encoded = json.dumps(public, sort_keys=True)
        for field in ('log_loss', 'brier', 'trifecta', '202612022801', 'result_rows', 'same_trial'):
            self.assertNotIn(field, encoded)
        malformed = deepcopy(report)
        malformed['line_joint_comparison']['coverage']['paired_races'] += 1
        with self.assertRaisesRegex(ValueError, 'PUBLIC_BINDING'):
            official.public_line_joint_replay(malformed)

    def test_late_card_is_held_before_simulation_or_result_and_bad_truth_is_held(self):
        late, called, reader = self.replay(line='late')
        self.assertFalse(called)
        reader._latest.assert_not_called()
        self.assertEqual(official.public_line_joint_replay(late)['counts']['line_provenance_or_unknown_held'], 1)
        for result, hold in (('missing', 'official_result_held'), ('exceptional', 'official_result_held'),
                             ('missingB', 'official_back_or_field_held'), ('wrongRevision', 'official_back_or_field_held')):
            with self.subTest(result=result):
                report, called, reader = self.replay(result=result)
                self.assertEqual(len(called), 1)
                reader._latest.assert_called_once()
                public = official.public_line_joint_replay(report)
                self.assertEqual(public['counts'][hold], 1)
                self.assertEqual(public['counts']['paired_races'], 0)
                self.assertEqual(public['state'], 'HELD_NO_AUTHENTICATED_PAIRS')

    def test_requires_fixed_scope_and_owner_sealed_cli_output(self):
        args = dict(repo=Path('.'), day='2026-12-03', index_commit=official.LINE_JOINT_ARCHIVE, count=96,
                    private_pem=b'fixture', predict=Mock(), config=model.SimulationConfig(), compare_line_joint=True)
        with self.assertRaisesRegex(ValueError, 'REQUIRES_REGISTERED_REPLAY'):
            official.run_official_replay(**args)
        with self.assertRaisesRegex(ValueError, 'COMPARE_ONE_CANDIDATE'):
            official.run_official_replay(**args, compare_line_formation_sensitivity=True)
        base = ['official-replay', '--repo', '.', '--day', official.LINE_JOINT_DAY, '--count', '96',
                '--index-commit', official.LINE_JOINT_ARCHIVE, '--compare-line-joint']
        report, _, _ = self.replay()
        with (patch.object(official, 'run_official_replay', return_value=report) as runner,
              patch.object(keirin_gorical, '_seal_metrics_report', side_effect=lambda _, public, *rest: public) as seal,
              patch.dict(os.environ, {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture-only'}),
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO())):
            self.assertEqual(keirin_gorical.main(base), 2)
            runner.assert_not_called()
            self.assertEqual(keirin_gorical.main(base + ['--sealed-line-joint-metrics', 'cipher.json']), 0)
        self.assertTrue(runner.call_args.kwargs['compare_line_joint'])
        self.assertEqual(seal.call_args.args[0].sealed_metrics, Path('cipher.json'))
        self.assertEqual(seal.call_args.args[2:], (report, score_privacy.LINE_JOINT_METRICS_SCOPE))
        self.assertEqual(json.loads(output.getvalue()), official.public_line_joint_replay(report))
