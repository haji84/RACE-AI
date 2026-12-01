import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from scripts import keirin_dt_r1_registered_results as study
from scripts.keirin_dt_r1_actions_followup import PROSPECTIVE_BASE

from scripts.keirin_official_sp_watchdog import Hold


DAY = '2026-12-02'
HEAD = '1' * 40
PIN = '2' * 40
NOW = datetime(2026, 12, 2, 16, tzinfo=timezone.utc)
MODE = 'dt-r1-official-back-third-rescore'
BASE = dict(id=10, status='completed', conclusion='success', run_attempt=1)
FROZEN = dict(BASE, id=11)
READER = dict(BASE, id=12, created_at='2026-12-02T00:10:00Z')
RUNS = {
    '10': (BASE, (PROSPECTIVE_BASE, '-', '-')),
    '11': (FROZEN, (study.PROSPECTIVE_READERS[MODE], '10', '-')),
    '12': (READER, (MODE, '11', '10')),
}


def index(*digests):
    return dict(schema=study.INDEX_SCHEMA, day_jst=DAY, originals={'race': {}},
                results={'race': [{'evidence_sha256': value * 64} for value in digests]}
                if digests else {})


class RegisteredResultTests(unittest.TestCase):
    def test_only_result_versions_change_snapshot(self):
        source = index('a')
        version = study.result_snapshot(source, DAY)
        self.assertEqual(len(version), 64)
        self.assertEqual(version, study.result_snapshot(dict(source, registry={'new': True}), DAY))
        self.assertNotEqual(version, study.result_snapshot(index('a', 'b'), DAY))
        self.assertIsNone(study.result_snapshot(index(), DAY))
        with self.assertRaises(Hold):
            study.result_snapshot(index('z'), DAY)

    def test_verified_reader_and_unclaimed_official_revision_yield_one_plan(self):
        verify = Mock(return_value={'verified_readback_run_id': '12'})
        claims = Mock(return_value=[])
        with patch.object(study, '_prospective_verified_reader', verify), \
             patch.object(study, '_index_at_tip', return_value=index('a')), \
             patch.object(study, '_result_claims', claims):
            plan = study.pick_result(Mock(), Mock(), RUNS, now=NOW, pin=PIN)
            self.assertEqual((plan['mode'], plan['base_run'], plan['producer_run'], plan['readback_run']),
                             (MODE, '10', '11', '12'))
            self.assertEqual(plan['source_index_commit'], PIN)
            self.assertEqual(plan['day_jst'], DAY)
            verify.assert_called_once()
            claims.return_value = [{'id': 9}]
            self.assertIsNone(study.pick_result(Mock(), Mock(), RUNS, now=NOW, pin=PIN))
            verify.assert_called_once()  # skip expensive re-verification on an existing claim

    def test_open_day_result_and_unverified_readback_do_not_enqueue(self):
        with patch.object(study, '_index_at_tip', return_value=index()) as read, \
             patch.object(study, '_prospective_verified_reader', return_value={}), \
             patch.object(study, '_result_claims', return_value=[]):
            before_midnight = NOW.replace(hour=13)
            self.assertIsNone(study.pick_result(Mock(), Mock(), RUNS, now=before_midnight, pin=PIN))
            read.assert_not_called()
            self.assertIsNone(study.pick_result(Mock(), Mock(), RUNS, now=NOW, pin=PIN))
            read.return_value = index('a')
            with self.assertRaises(Hold):
                study.pick_result(Mock(), Mock(), RUNS, now=NOW, pin=PIN)

    def test_study_gate_needs_three_fully_settled_distinct_days(self):
        def report(day, candidate_only, comparator_only):
            cell = dict(candidate_only=candidate_only, comparator_only=comparator_only, both_hit=0,
                        both_miss=2-candidate_only-comparator_only)
            return dict(day_jst=day, forecast_results_pending=0, common_scorable=2,
                paired_top1={pair: {'trifecta': cell} for pair in study.PRIMARY_COMPARATORS[MODE]})

        scores = [report(day, 0, 1) for day in (DAY, '2026-12-03', '2026-12-04')]
        self.assertEqual(study.study_decision(MODE, scores[:2]), 'WAIT_REGISTERED_OFFICIAL_RESULTS')
        self.assertEqual(study.study_decision(MODE, scores[:2] + scores[:1]), 'WAIT_REGISTERED_OFFICIAL_RESULTS')
        self.assertEqual(study.study_decision(MODE, scores), 'STOP_NO_TOP1_GAIN')
        self.assertEqual(study.study_decision(MODE, [dict(scores[0], forecast_results_pending=1), *scores[1:]]),
                         'WAIT_REGISTERED_OFFICIAL_RESULTS')
        gains = [report(row['day_jst'], 1, 0) for row in scores]
        self.assertEqual(study.study_decision(MODE, gains), 'WAIT_INDEPENDENT_CONFIRMATION')

    def test_dispatch_claim_deduplicates_and_refuses_a_superseded_result(self):
        digest = study.result_snapshot(index('a'), DAY)
        name = study._name('12', digest)
        plan = dict(schema=study.SCHEMA, state='READY_REGISTERED_RESULT', day_jst=DAY, mode=MODE, base_run='10',
                    producer_run='11', readback_run='12', source_index_commit=PIN, result_snapshot_sha256=digest,
                    claim_name=name)
        claim = dict(id=30, name=name, expired=False,
            workflow_run=dict(id=20, repository_id=study.REPO_ID, head_repository_id=study.REPO_ID,
                              head_branch='main', head_sha=HEAD))
        gh = Mock(return_value=b'{"workflow_run_id":40}')
        with patch.object(study, '_result_claims', return_value=[claim]), \
             patch.object(study, '_queue_clear'), patch.object(study, '_workflow_id', return_value=11), \
             patch.object(study, '_archive_tip', return_value=PIN), \
             patch.object(study, '_index_at_tip', return_value=index('a', 'b')) as current, \
             patch.object(study, 'main_head', return_value=HEAD):
            with self.assertRaisesRegex(Hold, 'SUPERSEDED'):
                study.dispatch_result(gh, plan=plan, checkout=HEAD, now=NOW, run_id=20, artifact_id=30)
            gh.assert_not_called()
            current.return_value = index('a')
            result = study.dispatch_result(gh, plan=plan, checkout=HEAD, now=NOW, run_id=20, artifact_id=30)
            self.assertEqual(result['result_run_id'], 40)
            self.assertIn('inputs[dt_r1_probability_archive]=' + PIN, gh.call_args.args[0])
