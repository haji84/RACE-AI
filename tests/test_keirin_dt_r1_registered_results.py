import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from scripts import keirin_dt_r1_registered_results as study
from scripts.keirin_dt_r1_actions_followup import PROSPECTIVE_BASE
from scripts.keirin_official_sp_watchdog import Hold, REPO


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


def claim_artifact(name, *, artifact_id=30, run_id=20):
    return dict(id=artifact_id, name=name, expired=False,
                workflow_run=dict(id=run_id, repository_id=study.REPO_ID, head_repository_id=study.REPO_ID,
                                  head_branch='main', head_sha=HEAD))


def watchdog_receipts(*, dispatch_conclusion='skipped'):
    workflow = dict(id=19, path='.github/workflows/keirin-pr71-watchdog.yml', state='active')
    identity = dict(id=study.REPO_ID, full_name=REPO)
    run = dict(id=20, workflow_id=19, head_sha=HEAD, head_branch='main', path=workflow['path'],
               status='completed', conclusion='success', run_attempt=1, event='schedule',
               repository=identity, head_repository=identity)
    steps = [
        dict(name='Claim this independent readback and official result revision', number=8,
             conclusion='success', status='completed'),
        dict(name='Dispatch the existing protected official rescore', number=9,
             conclusion=dispatch_conclusion, status='completed'),
    ]
    job = dict(name='trusted-fallback', id=21, run_id=20, run_attempt=1, head_sha=HEAD,
               status='completed', conclusion='success', steps=steps)
    return workflow, run, job


def recovery_metadata(receipts):
    workflow, run, job = receipts
    responses = {
        f'{study.REPO_API}/actions/workflows/keirin-pr71-watchdog.yml': workflow,
        f'{study.REPO_API}/actions/runs/20': run,
        f'{study.REPO_API}/actions/runs/20/attempts/1/jobs?per_page=100': dict(total_count=1, jobs=[job]),
    }
    return Mock(side_effect=lambda gh, path: responses[path])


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
            claims.reset_mock()
            attempted = (dict(display_title=f'KEIRIN registered result {MODE} 12 {plan["result_snapshot_sha256"]}'), None)
            self.assertIsNone(study.pick_result(Mock(), Mock(), dict(RUNS, attempted=attempted), now=NOW, pin=PIN))
            claims.assert_not_called()
            verify.assert_called_once()  # Do not reopen a previously requested rescore.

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

    def test_skipped_dispatch_can_only_plan_one_recovery_of_the_same_revision(self):
        digest = study.result_snapshot(index('a'), DAY)
        name = study._name('12', digest)
        claims = {name: [claim_artifact(name)]}
        with patch.object(study, '_prospective_verified_reader', return_value={'verified_readback_run_id': '12'}) as verify, \
             patch.object(study, '_index_at_tip', return_value=index('a')), \
             patch.object(study, '_result_claims', side_effect=lambda gh, key: claims.get(key, [])), \
             patch.object(study, 'metadata', recovery_metadata(watchdog_receipts())):
            plan = study.pick_result(Mock(), Mock(), RUNS, now=NOW, pin=PIN)
            self.assertEqual((plan['claim_name'], plan['original_claim_id']), (name + '-recovery', 30))
            self.assertEqual(plan['result_snapshot_sha256'], digest)
            claims[name + '-recovery'] = [claim_artifact(name + '-recovery', artifact_id=31, run_id=22)]
            self.assertIsNone(study.pick_result(Mock(), Mock(), RUNS, now=NOW, pin=PIN))
            verify.assert_called_once()
            del claims[name]  # An older first claim can expire before the recovery claim.
            self.assertIsNone(study.pick_result(Mock(), Mock(), RUNS, now=NOW, pin=PIN))

    def test_only_completed_unique_skipped_step_in_the_exact_original_job_is_recoverable(self):
        digest = study.result_snapshot(index('a'), DAY)
        name = study._name('12', digest)
        for bad_fact in ('failed step', 'cancelled step', 'success step', 'running step', 'missing step',
                         'duplicate step', 'wrong run', 'rerun', 'incomplete job', 'wrong workflow',
                         'missing run status', 'missing job status', 'wrong step order', 'inaccessible'):
            with self.subTest(bad_fact=bad_fact):
                workflow, run, job = watchdog_receipts()
                dispatch = job['steps'][-1]
                if bad_fact in ('failed step', 'cancelled step', 'success step'):
                    dispatch['conclusion'] = {'failed step': 'failure', 'cancelled step': 'cancelled',
                                              'success step': 'success'}[bad_fact]
                elif bad_fact == 'running step':
                    dispatch['status'] = 'in_progress'
                elif bad_fact == 'missing step':
                    job['steps'].pop()
                elif bad_fact == 'duplicate step':
                    job['steps'].append(dict(dispatch, number=10))
                elif bad_fact == 'wrong run':
                    run['head_repository'] = dict(id=25, full_name='untrusted/fork')
                elif bad_fact == 'rerun':
                    run['run_attempt'] = 2
                elif bad_fact == 'incomplete job':
                    job['status'] = 'in_progress'
                elif bad_fact == 'wrong workflow':
                    run['workflow_id'] = 15
                elif bad_fact == 'missing run status':
                    del run['status']
                elif bad_fact == 'missing job status':
                    del job['status']
                elif bad_fact == 'wrong step order':
                    dispatch['number'] = 7
                fake_meta = recovery_metadata((workflow, run, job))
                if bad_fact == 'inaccessible':
                    fake_meta.side_effect = Hold('HOLD_GITHUB_REQUEST_FAILED')
                with patch.object(study, '_prospective_verified_reader') as verify, \
                     patch.object(study, '_index_at_tip', return_value=index('a')), \
                     patch.object(study, '_result_claims', side_effect=lambda gh, key: [claim_artifact(name)]
                                  if key == name else []), \
                     patch.object(study, 'metadata', fake_meta):
                    with self.assertRaises(Hold):
                        study.pick_result(Mock(), Mock(), RUNS, now=NOW, pin=PIN)
                    verify.assert_not_called()

    def test_held_original_revision_does_not_suppress_independent_result_update(self):
        old = study._name('12', study.result_snapshot(index('a'), DAY))
        with patch.object(study, '_prospective_verified_reader', return_value={'verified_readback_run_id': '12'}), \
             patch.object(study, '_index_at_tip', return_value=index('a', 'b')), \
             patch.object(study, '_result_claims', side_effect=lambda gh, key: [claim_artifact(old)]
                          if key == old else []), \
             patch.object(study, 'metadata') as read:
            plan = study.pick_result(Mock(), Mock(), RUNS, now=NOW, pin=PIN)
            self.assertNotIn('original_claim_id', plan)
            self.assertNotEqual(plan['claim_name'], old)
            read.assert_not_called()

    def test_recovery_rechecks_old_skip_and_current_claim_before_dispatch(self):
        digest = study.result_snapshot(index('a'), DAY)
        name = study._name('12', digest)
        plan = dict(schema=study.SCHEMA, state='READY_REGISTERED_RESULT', day_jst=DAY, mode=MODE, base_run='10',
                    producer_run='11', readback_run='12', source_index_commit=PIN, result_snapshot_sha256=digest,
                    claim_name=name + '-recovery', original_claim_id=30)
        claims = {
            name: [claim_artifact(name)],
            name + '-recovery': [claim_artifact(name + '-recovery', artifact_id=31, run_id=22)],
        }
        gh = Mock(return_value=b'{"workflow_run_id":40}')
        with patch.object(study, '_result_claims', side_effect=lambda gh, key: claims.get(key, [])), \
             patch.object(study, '_archive_tip', return_value=PIN), \
             patch.object(study, '_index_at_tip', return_value=index('a')), \
             patch.object(study, 'main_head', return_value=HEAD), \
             patch.object(study, '_workflow_id', return_value=19), \
             patch.object(study, '_runs_for_study', return_value={}) as recent, \
             patch.object(study, 'metadata', recovery_metadata(watchdog_receipts(dispatch_conclusion='success'))) as read:
            with self.assertRaises(Hold):
                study.dispatch_result(gh, plan=plan, checkout=HEAD, now=NOW, run_id=22, artifact_id=31)
            gh.assert_not_called()
            read.side_effect = recovery_metadata(watchdog_receipts()).side_effect
            recent.return_value = {
                '23': (dict(display_title=f'KEIRIN registered result {MODE} 12 {digest}'), None),
            }
            with self.assertRaises(Hold):
                study.dispatch_result(gh, plan=plan, checkout=HEAD, now=NOW, run_id=22, artifact_id=31)
            gh.assert_not_called()
            recent.return_value = {}
            result = study.dispatch_result(gh, plan=plan, checkout=HEAD, now=NOW, run_id=22, artifact_id=31)
            self.assertEqual(result['result_run_id'], 40)
            self.assertIn('inputs[dt_r1_prospective_result_sha]=' + digest, gh.call_args.args[0])
