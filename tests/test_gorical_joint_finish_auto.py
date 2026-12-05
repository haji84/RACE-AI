"""Regressions for waking the registered prospective interval score."""

from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import joint_finish_auto as auto
from research.chatgpt_dt_r1.policy import clock, digest
from scripts.keirin_gorical_score import _publish_joint_finish_score


AT = '2026-12-06T02:00:00+00:00'
PIN = 'a' * 40
HEAD = 'b' * 40
RACES = ('202612067401', '202612067403', '202612062303', '202612067404')
CUTOFFS = ('2026-12-05T23:47:00+00:00', '2026-12-06T00:27:00+00:00',
           '2026-12-06T00:37:00+00:00', '2026-12-06T00:47:00+00:00')


class JointFinishAutoTests(TestCase):
    def setUp(self):
        originals = {race: dict(cutoff_at=cutoff, evidence_sha256=f'{i:064x}')
                     for i, (race, cutoff) in enumerate(zip(RACES, CUTOFFS, strict=True), start=1)}
        self.cases = {race: (row['cutoff_at'], digest(row)) for race, row in originals.items()}
        results = {race: [dict(observed_at='2026-12-06T01:00:00+00:00', evidence_sha256=f'{i:064x}',
                               producer_run_id='123', producer_commit=HEAD)]
                   for i, race in enumerate(RACES, start=21)}
        self.index = dict(day_jst=auto.DAY, originals=originals, results=results)
        self.stubs = [patch.object(auto, '_CASES', self.cases),
                      patch.object(auto.records, 'RecordStore', side_effect=self.make_store),
                      patch.object(auto.archive, '_cmd', return_value=(0, ''))]
        self.cases_mock, self.store, self.ancestry = (item.start() for item in self.stubs)
        for item in self.stubs:
            self.addCleanup(item.stop)

    def make_store(self, repo, day, *, index_commit):
        self.assertEqual(day, auto.DAY)
        return SimpleNamespace(head=index_commit, index=self.index, repo=repo)

    def test_waits_for_all_four_and_uses_no_archive_before_last_cutoff(self):
        self.assertIsNone(auto.plan_joint_finish_score('.', PIN, at=clock(CUTOFFS[-1])))
        self.store.assert_not_called()
        self.index['results'].pop(RACES[-1])
        self.assertIsNone(auto.plan_joint_finish_score('.', PIN, at=clock(AT)))

    def test_official_notice_has_to_match_a_selected_current_revision(self):
        result = self.index['results'][RACES[-1]][-1]
        notice = dict(day=auto.DAY, run_id=123, head_sha=HEAD, result_sha256=result['evidence_sha256'])
        actual = auto.plan_joint_finish_score('.', PIN, at=clock(AT), notice=notice)
        self.assertEqual(set(actual), {'index_commit', 'as_of', 'result_set_sha256'})
        self.assertEqual(actual['index_commit'], PIN)
        for changes in (dict(day='2026-12-05'), dict(run_id=999), dict(head_sha='c' * 40),
                        dict(result_sha256='9' * 64)):
            with self.subTest(changes=changes):
                self.assertIsNone(auto.plan_joint_finish_score('.', PIN, at=clock(AT), notice=notice | changes))
        self.assertEqual(auto.plan_joint_finish_score('.', PIN, at=clock(AT), completion=dict(run_id='123', head_sha=HEAD)),
                         actual)
        self.assertIsNone(auto.plan_joint_finish_score('.', PIN, at=clock(AT), completion=dict(run_id='999', head_sha=HEAD)))

    def test_scope_survives_unrelated_appends_and_changes_on_official_correction(self):
        base = auto.plan_joint_finish_score('.', PIN, at=clock(AT))['result_set_sha256']
        self.index['results']['202612067405'] = [deepcopy(self.index['results'][RACES[0]][-1])]
        later = auto.plan_joint_finish_score('.', 'd' * 40, at=clock('2026-12-06T03:00:00+00:00'))
        self.assertEqual(later['result_set_sha256'], base)
        self.index['results'][RACES[0]].append(dict(observed_at='2026-12-06T01:31:00+00:00',
                                                   evidence_sha256='e' * 64,
                                                   producer_run_id='456', producer_commit=HEAD))
        self.assertNotEqual(auto.plan_joint_finish_score('.', PIN, at=clock(AT))['result_set_sha256'], base)

    def test_request_is_recomputed_and_superseded_before_expensive_scoring(self):
        request = auto.plan_joint_finish_score('.', PIN, at=clock(AT))
        self.assertEqual(auto.checked_request('.', request, archive_tip='d' * 40, now=clock(AT)), clock(AT))
        with self.assertRaisesRegex(ValueError, 'FINISH_REQUEST'):
            auto.checked_request('.', request | {'result_set_sha256': '0' * 64}, archive_tip=PIN, now=clock(AT))
        with self.assertRaisesRegex(ValueError, 'FINISH_REQUEST'):
            auto.checked_request('.', request, archive_tip=PIN, now=clock('2026-12-06T01:50:00+00:00'))
        old = deepcopy(self.index)
        self.index['results'][RACES[-1]].append(dict(observed_at='2026-12-06T01:40:00+00:00',
                                                    evidence_sha256='e' * 64,
                                                    producer_run_id='456', producer_commit=HEAD))
        self.store.side_effect = lambda repo, day, *, index_commit: SimpleNamespace(
            head=index_commit, index=old if index_commit == PIN else self.index, repo=repo)
        with self.assertRaisesRegex(ValueError, 'RESULT_SET_SUPERSEDED'):
            auto.checked_request('.', request, archive_tip='d' * 40, now=clock(AT))

    def test_unsafe_clocks_replaced_originals_and_archive_lineage_hold(self):
        revisions = self.index['results'][RACES[-1]]
        for at in (AT, '2026-12-06T00:37:00+00:00'):
            with self.subTest(observed_at=at):
                revisions[-1]['observed_at'] = at
                self.assertIsNone(auto.plan_joint_finish_score('.', PIN, at=clock(AT)))
        revisions[-1]['observed_at'] = '2026-12-06T01:00:00+00:00'
        self.index['originals'][RACES[-1]]['evidence_sha256'] = '9' * 64
        self.assertIsNone(auto.plan_joint_finish_score('.', PIN, at=clock(AT)))
        self.ancestry.return_value = (1, '')
        with self.assertRaisesRegex(ValueError, 'ARCHIVE_LINEAGE'):
            auto.plan_joint_finish_score('.', PIN, at=clock(AT))

    def test_only_existing_official_score_job_emits_the_request(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / 'output'
            env = dict(GITHUB_OUTPUT=str(output), GITHUB_EVENT_NAME='workflow_run', GITHUB_JOB='official-score')
            with patch.dict(os.environ, env, clear=True):
                _publish_joint_finish_score('.', PIN, (auto.DAY,), clock(AT))
                self.assertFalse(output.exists())
            env['GITHUB_EVENT_NAME'] = 'repository_dispatch'
            with patch.dict(os.environ, env | {'GITHUB_JOB': 'comparison-period'}, clear=True):
                _publish_joint_finish_score('.', PIN, (auto.DAY,), clock(AT))
                self.assertFalse(output.exists())
            with patch.dict(os.environ, env, clear=True):
                _publish_joint_finish_score('.', PIN, (auto.DAY,), clock(AT))
            name, request = output.read_text().strip().split('=', 1)
            self.assertEqual(name, 'joint_finish_request')
            self.assertEqual(json.loads(request), auto.plan_joint_finish_score('.', PIN, at=clock(AT)))
