"""Regression coverage for the read-only audit of registered frozen forecasts."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical.freeze import _slot
from race_ai.gorical.model import PHASES
from race_ai.gorical import prospective_checkpoints as audit
from research.chatgpt_dt_r1.policy import digest
from scripts import keirin_gorical


DAY = '2026-12-03'
CUTOFF = '2026-12-03T10:00:00+00:00'
OBSERVED = '2026-12-03T10:05:00+00:00'
CLOSED = datetime(2026, 12, 3, 11, tzinfo=timezone.utc)
RACES = ('202612038601', '202612038602')
SLOTS = [_slot(DAY, race) for race in RACES]


class CheckpointCohortTests(TestCase):
    def setUp(self):
        self.orig = {race: dict(race_id=race, cutoff_at=CUTOFF, evidence_sha256=str(n + 1) * 64)
                     for n, race in enumerate(RACES)}
        self.reg = dict(day=DAY, plan_sha256='a' * 64, archive_commit='f' * 40, phases=list(PHASES),
                        cases=[dict(race_id=race, cutoff_at=CUTOFF,
                                    official_original_sha256=self.orig[race]['evidence_sha256'])
                               for race in RACES])
        self.revised = {race: dict(
            source_admission_status='ADMITTED', result_admission_status='ADMITTED',
            official_result_authenticated=True, result_at=OBSERVED, result_revision_evidence_sha256='b' * 64,
            result_source_sha256='c' * 64, source_original_evidence_sha256=self.orig[race]['evidence_sha256'],
            race_id=race, day=DAY, cutoff_at=CUTOFF, venue_code='86', official_back_leader_car=2,
            riders=[dict(car=car, official_registration_id=f'{car:06d}', competition_points=90,
                         name='fixture confidential rider') for car in range(1, 8)],
            result_rows=[dict(car=car, status='FINISHED', rank=car) for car in range(1, 8)],
        ) for race in RACES}
        self.payloads = {slot: dict(
            race_id=race, day_jst=DAY, source_record_sha256=digest(self.orig[race]), cutoff_at=CUTOFF,
            forecast_sha256='d' * 64,
            forecast=dict(model_version='gorical-fixture',
                marginals={str(car): {} for car in range(1, 8)},
                phases={phase: {'leader': {str(car): float(car == (1 if phase == 'GOAL' else 2))
                                           for car in range(1, 8)}} for phase in PHASES}),
        ) for slot, race in zip(SLOTS, RACES, strict=True)}
        proof = dict(evidence_sha256='e' * 64, latest_server_evidence_at='2026-12-03T09:40:00+00:00')
        self.records = [({'slot_sha256': slot}, b'fixture private original', proof) for slot in SLOTS]

    def lookup(self, race):
        return self.orig[race], lambda: self.revised[race], ['b' * 64]

    def evaluate(self, lookup=None, records=None, at=CLOSED, annotations=()):
        def validated(row, raw, proof, day, private_pem):
            self.assertEqual(raw, b'fixture private original')
            self.assertEqual(day, DAY)
            return row, self.payloads[row['slot_sha256']]
        with patch.object(audit, '_verified_payload', side_effect=validated) as validate:
            report = audit.score_checkpoint_cohort(
                self.reg, self.orig, self.records if records is None else records,
                lookup or self.lookup, private_pem=b'fixture key', at=at, annotations=annotations,
            )
        return report, validate.call_count

    def test_registered_originals_yield_official_phase_scores_and_explicit_missing_phases(self):
        foreign = ({'slot_sha256': '9' * 64}, b'must never read', {})
        report, calls = self.evaluate(records=[foreign, *self.records])
        self.assertEqual(calls, 2)
        self.assertEqual(report['coverage']['official_results_authenticated'], 2)
        self.assertEqual(report['coverage']['verified_forecasts'], 2)
        self.assertEqual(set(report['phases']), set(PHASES))
        for phase in ('GOAL', 'FINAL_BACK'):
            source = report['phases'][phase]['sources']['official_result']
            self.assertEqual(source['references'], 2)
            self.assertEqual(source['scores']['model']['hit1'], 2)
        for phase in ('INITIAL', 'BELL', 'FINAL_HOME', 'FOURTH_CORNER'):
            self.assertEqual(report['phases'][phase]['missing_reference'], 2)
            self.assertEqual(report['phases'][phase]['sources'], {})
        public = json.dumps(report)
        for value in (*RACES, 'fixture private original', 'fixture confidential rider', 'fixture key'):
            self.assertNotIn(value, public)

    def test_protected_audit_publishes_coverage_and_writes_only_authenticated_cipher(self):
        exact, _ = self.evaluate()
        exact.update(as_of=CLOSED.isoformat(), archive_commit='c' * 40, result_set_sha256='e' * 64,
                     archive_origin_holds={}, annotation_set_sha256='f' * 64, evidence_sha256='1' * 64)
        exact['half_lap']['mean_absolute_error_seconds'] = .1234
        args = ['prospective-checkpoint-audit', '--repo', '.', '--day', DAY, '--index-commit', 'c' * 40]
        with (TemporaryDirectory() as folder, patch.dict(os.environ, GITHUB_ACTIONS='true'),
              patch.object(audit, 'run_checkpoint_audit', return_value=exact) as run,
              patch.object(audit, 'seal_score_metrics', return_value=b'fixture-cipher') as seal,
              patch.object(audit, 'open_score_metrics', return_value=exact) as decrypt,
              redirect_stderr(StringIO()), redirect_stdout(StringIO()) as output):
            self.assertEqual(keirin_gorical.main(args), 2)
            run.assert_not_called()
            self.assertEqual(output.getvalue(), '')
            target = Path(folder) / 'metrics.sealed.json'
            os.environ['RACE_AI_KEIRIN_PRIVATE_RSA_PEM'] = 'fixture'
            self.assertEqual(keirin_gorical.main(args + ['--sealed-metrics', str(target)]), 0)
            self.assertEqual(target.read_bytes(), b'fixture-cipher')
        public = json.loads(output.getvalue())
        self.assertEqual(public['schema'], audit.PUBLIC_SCHEMA)
        self.assertEqual(public['phases']['FINAL_BACK']['sources']['official_result'], {'references': 2, 'scored': 2})
        self.assertEqual(public['half_lap']['coverage'], exact['half_lap']['coverage'])
        self.assertEqual(public['metrics_cipher_sha256'], sha256(b'fixture-cipher').hexdigest())
        ref = public['evidence_sha256']
        self.assertEqual(ref, digest({key: value for key, value in public.items()
                                     if key not in ('metrics_cipher_sha256', 'evidence_sha256')}))
        for metric in ('scores', 'log_loss', 'brier', 'mean_absolute_error_seconds', '.1234', '1' * 64):
            self.assertNotIn(metric, output.getvalue())
        self.assertIs(seal.call_args.kwargs['metrics'], exact)
        self.assertEqual(seal.call_args.kwargs['report_ref'], ref)
        decrypt.assert_called_once_with(b'fixture-cipher', b'fixture', DAY, report_ref=ref,
                                        scope=audit.CHECKPOINT_METRICS_SCOPE)

    def test_protected_audit_can_reuse_verified_receipt_without_private_evaluation_or_upload(self):
        from race_ai.gorical import checkpoint_receipts
        from scripts.keirin_gorical_score import GENUINE_RUNTIME

        code = 'b' * 40
        prior = dict(artifact_id=12, artifact_zip_sha256='c' * 64, receipt=dict(
            archive_commit='d' * 40, evidence_sha256='e' * 64, run_id='5'))
        env = dict(GENUINE_RUNTIME, GITHUB_JOB='checkpoint-audit', GITHUB_RUN_ID='6', GITHUB_RUN_ATTEMPT='1',
                   GITHUB_SHA=code, GITHUB_EVENT_NAME='repository_dispatch')
        args = ['prospective-checkpoint-audit', '--repo', '.', '--day', DAY, '--index-commit', 'a' * 40,
                '--as-of', CLOSED.isoformat(), '--result-set-sha256', 'f' * 64]
        with (TemporaryDirectory() as folder, patch.dict(os.environ, env, clear=True),
              patch.object(audit.archive, '_cmd', return_value=(0, code)),
              patch.object(audit, 'checkpoint_input_scope', return_value='a' * 64),
              patch.object(checkpoint_receipts, 'find_retained_checkpoint', return_value=prior),
              patch.object(audit, 'run_checkpoint_audit') as evaluate,
              redirect_stderr(StringIO()), redirect_stdout(StringIO()) as output):
            sealed = Path(folder) / 'gorical-checkpoint.metrics.sealed.json'
            receipt = Path(folder) / 'checkpoint-receipt.json'
            argv = args + ['--sealed-metrics', str(sealed), '--checkpoint-receipt', str(receipt)]
            self.assertEqual(keirin_gorical.main(argv), 0)
            evaluate.assert_not_called()
            self.assertFalse(sealed.exists())
            self.assertFalse(receipt.exists())
        public = json.loads(output.getvalue())
        self.assertEqual(public['schema'], 'GORICAL_PROSPECTIVE_CHECKPOINT_REUSED_V1')
        self.assertEqual(public['retained_artifact_id'], 12)
        self.assertEqual(public['archive_commit'], 'a' * 40)

    def test_protected_audit_recomputes_a_prior_receipt_from_an_unrelated_archive(self):
        from race_ai.gorical import checkpoint_receipts
        from scripts.keirin_gorical_score import GENUINE_RUNTIME

        code, scope = 'b' * 40, '6' * 64
        prior = dict(artifact_id=12, receipt=dict(archive_commit='d' * 40))
        exact, _ = self.evaluate()
        exact.update(as_of=CLOSED.isoformat(), archive_commit='a' * 40, result_set_sha256='f' * 64,
                     archive_origin_holds={}, annotation_set_sha256='e' * 64)
        env = dict(GENUINE_RUNTIME, GITHUB_JOB='checkpoint-audit', GITHUB_RUN_ID='6', GITHUB_RUN_ATTEMPT='1',
                   GITHUB_SHA=code, GITHUB_EVENT_NAME='workflow_run', RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture')
        args = ['prospective-checkpoint-audit', '--repo', '.', '--day', DAY, '--index-commit', 'a' * 40,
                '--as-of', CLOSED.isoformat(), '--result-set-sha256', 'f' * 64]
        with (TemporaryDirectory() as folder, patch.dict(os.environ, env, clear=True),
              patch.object(audit.archive, '_cmd', side_effect=[(0, code), (1, '')]),
              patch.object(audit, 'checkpoint_input_scope', return_value=scope),
              patch.object(checkpoint_receipts, 'find_retained_checkpoint', return_value=prior),
              patch.object(audit, 'run_checkpoint_audit', return_value=exact) as evaluate,
              patch.object(audit, 'seal_score_metrics', return_value=b'fixture sealed') as seal,
              patch.object(audit, 'open_score_metrics', return_value=exact),
              redirect_stderr(StringIO()), redirect_stdout(StringIO()) as output):
            sealed = Path(folder) / 'gorical-checkpoint.metrics.sealed.json'
            receipt = Path(folder) / 'checkpoint-receipt.json'
            argv = args + ['--sealed-metrics', str(sealed), '--checkpoint-receipt', str(receipt)]
            self.assertEqual(keirin_gorical.main(argv), 0)
            evaluate.assert_called_once()
            self.assertEqual(sealed.read_bytes(), b'fixture sealed')
            self.assertEqual(json.loads(receipt.read_bytes()), json.loads(output.getvalue()))
        public = json.loads(output.getvalue())
        self.assertEqual(public['checkpoint_scope_sha256'], scope)
        self.assertEqual(public['run_id'], '6')
        self.assertEqual(public['run_attempt'], '1')
        self.assertEqual(public['schema'], audit.PUBLIC_SCHEMA)
        self.assertEqual(seal.call_args.kwargs['report_ref'], public['evidence_sha256'])

    def test_open_window_and_missing_forecast_keep_the_fixed_denominator(self):
        def partial(race):
            return self.lookup(race) if race == RACES[0] else (self.orig[race], None, [])
        report, _ = self.evaluate(lookup=partial, records=self.records[:1])
        self.assertFalse(report['coverage']['official_result_window_closed'])
        self.assertEqual(report['coverage']['registered'], 2)
        self.assertEqual(report['coverage']['verified_forecasts'], 1)
        self.assertEqual(report['coverage']['official_results_authenticated'], 1)
        self.assertEqual(report['phases']['FINAL_BACK']['missing_reference'], 0)
        self.assertEqual(report['phases']['FINAL_BACK']['unassessed_without_authenticated_pair'], 1)
        self.assertEqual(report['phases']['BELL']['missing_reference'], 1)
        self.assertIsNone(report['phases']['GOAL']['sources']['official_result']['scores'])

    def test_forecast_bound_to_a_changed_official_original_is_held(self):
        def changed(race):
            original, result, versions = self.lookup(race)
            if race == RACES[1]:
                original = original | {'evidence_sha256': 'f' * 64}
            return original, result, versions
        report, calls = self.evaluate(lookup=changed)
        self.assertEqual(calls, 1)
        self.assertEqual(report['holds']['registered_original_mismatch'], 1)
        self.assertEqual(report['coverage']['verified_forecasts'], 1)
        self.assertIsNone(report['phases']['GOAL']['sources']['official_result']['scores'])

    def test_reviewed_annotations_must_match_the_exact_official_revision_and_registration(self):
        annotations = [
            dict(race_id=race, phase='BELL', source='editorial_explicit', car=2, registration_id='000002',
                 official_original_sha256=self.orig[race]['evidence_sha256'], result_revision_sha256='b' * 64)
            for race in RACES
        ]
        report, _ = self.evaluate(annotations=annotations)
        self.assertEqual(report['phases']['BELL']['sources']['editorial_explicit']['scores']['model']['hit1'], 2)
        wrong = [annotations[0], annotations[1] | {'registration_id': '999999', 'result_revision_sha256': '1' * 64}]
        report, _ = self.evaluate(annotations=wrong)
        self.assertEqual(report['coverage']['annotations_held'], 1)
        self.assertEqual(report['phases']['BELL']['missing_reference'], 1)
        self.assertIsNone(report['phases']['BELL']['sources']['editorial_explicit']['scores'])

    def test_editorial_leader_conflict_preserves_the_official_checkpoint(self):
        label = dict(race_id=RACES[0], phase='FINAL_BACK', source='editorial_explicit', car=3,
                     registration_id='000003', official_original_sha256=self.orig[RACES[0]]['evidence_sha256'],
                     result_revision_sha256='b' * 64)
        report, _ = self.evaluate(annotations=[label])
        self.assertEqual(report['coverage']['annotations_held'], 1)
        self.assertEqual(report['holds']['annotation_conflicts_with_official_result'], 1)
        self.assertEqual(set(report['phases']['FINAL_BACK']['sources']), {'official_result'})

    def test_initial_lap_reference_does_not_score_the_frozen_start_order(self):
        label = dict(race_id=RACES[0], car=2, registration_id='000002',
                     official_original_sha256=self.orig[RACES[0]]['evidence_sha256'],
                     result_revision_sha256='b' * 64)
        report, _ = self.evaluate(annotations=[
            dict(label, phase='INITIAL', source='reviewed_video'),
            dict(label, phase='BELL', source='editorial_explicit'),
        ])
        self.assertEqual(report['coverage']['annotations_bound'], 2)
        self.assertEqual(report['coverage']['annotations_held'], 0)
        self.assertEqual(report['phases']['INITIAL']['missing_reference'], 1)
        self.assertEqual(report['phases']['INITIAL']['sources']['reviewed_video'],
                         dict(references=1, scored=0, scores=None))
        self.assertEqual(report['holds']['initial_lap_crossing_forecast_unavailable'], 1)
        self.assertEqual(report['phases']['BELL']['sources']['editorial_explicit']['scored'], 1)

    def test_registration_is_the_exact_published_five_case_plan(self):
        repo = Path(__file__).resolve().parents[1]
        actual = audit.read_registration(repo, DAY)
        self.assertEqual(len(actual['cases']), 5)
        self.assertEqual(actual['plan_sha256'], '9f5ead6b1e2439a33b469431079c1a7bb548985b4c1da52bdaa992990c222e87')
        with self.assertRaises(ValueError):
            audit.read_registration(repo, '2026-12-04')


class AutomaticCheckpointPlanTests(TestCase):
    def setUp(self):
        self.repo = Path(__file__).resolve().parents[1]
        self.plan = audit.read_registration(self.repo, DAY)
        self.pin = 'b' * 40
        self.head = 'c' * 40
        self.run = '123'
        self.ready_at = datetime(2026, 12, 3, 4, 15, tzinfo=timezone.utc)
        self.index = {'day_jst': DAY, 'originals': {}, 'results': {}}
        for number, case in enumerate(self.plan['cases']):
            race = case['race_id']
            self.index['originals'][race] = {'race_id': race, 'cutoff_at': case['cutoff_at'],
                                              'evidence_sha256': case['official_original_sha256']}
            self.index['results'][race] = [dict(evidence_sha256=str(number + 1) * 64,
                observed_at=f'2026-12-03T04:0{number}:00+00:00', producer_run_id=self.run,
                producer_commit=self.head)]
        self.last_race = self.plan['cases'][-1]['race_id']
        self.notice = {'day': DAY, 'result_sha256': '5' * 64, 'run_id': int(self.run), 'head_sha': self.head}
        self.completion = {'run_id': self.run, 'head_sha': self.head}

    def schedule(self, *, notice=None, completion=None, day=DAY, at=None, **options):
        with patch.object(audit.records, 'RecordStore', return_value=SimpleNamespace(head=self.pin, index=self.index)):
            return audit.plan_checkpoint_audit(self.repo, day, self.pin, at=at or self.ready_at,
                                               result_notice=notice, completion=completion, **options)

    def test_last_result_or_its_writer_completion_produce_the_same_stable_request(self):
        request = self.schedule(notice=self.notice)
        self.assertEqual(set(request), {'day', 'archive_commit', 'as_of', 'result_set_sha256'})
        self.assertEqual(request['day'], DAY)
        self.assertEqual(request['archive_commit'], self.pin)
        self.assertEqual(request['as_of'], self.ready_at.isoformat())
        self.assertEqual(request, self.schedule(completion=self.completion))
        self.index['results']['unregistered'] = [dict(evidence_sha256='a' * 64)]
        self.assertEqual(request, self.schedule(notice=self.notice))

    def test_verified_settlement_wakeup_is_unpinned_and_keeps_the_same_result_identity(self):
        self.assertEqual(self.schedule(settlement_wakeup=True), self.schedule(notice=self.notice))
        self.assertIsNone(self.schedule(notice=self.notice, settlement_wakeup=True))
        self.index['results'].pop(self.last_race)
        self.assertIsNone(self.schedule(settlement_wakeup=True))

    def test_unrelated_notification_wrong_writer_and_manual_execution_do_not_start(self):
        self.assertIsNone(self.schedule(notice=self.notice | {'result_sha256': '4' * 64}))
        self.assertIsNone(self.schedule(notice=self.notice | {'day': '2026-12-02'}))
        self.assertIsNone(self.schedule(completion=self.completion | {'run_id': '124'}))
        self.assertIsNone(self.schedule(notice=self.notice | {'head_sha': 'f' * 40}))
        self.assertIsNone(self.schedule())

    def test_missing_result_wrong_original_and_unsettled_clock_hold(self):
        last = self.index['results'].pop(self.last_race)
        self.assertIsNone(self.schedule(notice=self.notice))
        self.index['results'][self.last_race] = last
        original = self.index['originals'][self.last_race]['evidence_sha256']
        self.index['originals'][self.last_race]['evidence_sha256'] = 'f' * 64
        self.assertIsNone(self.schedule(notice=self.notice))
        self.index['originals'][self.last_race]['evidence_sha256'] = original
        last[0]['observed_at'] = self.ready_at.isoformat()
        self.assertIsNone(self.schedule(notice=self.notice))
        last[0]['observed_at'] = self.index['originals'][self.last_race]['cutoff_at']
        self.assertIsNone(self.schedule(notice=self.notice))

    def test_new_cohort_correction_changes_the_digest_and_invalidates_the_older_wake(self):
        first = self.schedule(notice=self.notice)
        version = self.index['results'][self.last_race][-1]
        self.index['results'][self.last_race].append(version | {
            'evidence_sha256': '6' * 64, 'observed_at': '2026-12-03T04:10:00+00:00'})
        self.assertIsNone(self.schedule(notice=self.notice))
        later = self.schedule(notice=self.notice | {'result_sha256': '6' * 64})
        self.assertNotEqual(first['result_set_sha256'], later['result_set_sha256'])

    def test_consumer_rejects_changed_results_before_opening_any_forecast(self):
        request = self.schedule(notice=self.notice)
        base = SimpleNamespace(head=self.plan['archive_commit'], index=self.index)
        current = SimpleNamespace(head=self.pin, index=self.index, repo=self.repo)
        self.index['results'][self.last_race][-1]['evidence_sha256'] = 'f' * 64
        with (patch.object(audit.records, 'RecordStore', side_effect=(base, current)),
              patch.object(audit.archive, '_cmd', return_value=(0, '')),
              patch.object(audit, 'load_annotations', return_value=()),
              patch.object(audit, 'verify_day_records') as forecasts):
            with self.assertRaisesRegex(ValueError, 'AUTOMATIC_RESULT_SET_MISMATCH'):
                audit.run_checkpoint_audit(self.repo, DAY, self.pin, b'fixture-key',
                                           now=lambda: self.ready_at, as_of=request['as_of'],
                                           expected_result_set_sha256=request['result_set_sha256'])
        forecasts.assert_not_called()

    def test_reuse_scope_changes_only_when_bound_evidence_or_code_changes(self):
        request = self.schedule(notice=self.notice)
        store = SimpleNamespace(repo=self.repo, head=self.pin, index=self.index)
        origins = [{'evidence_sha256': 'e' * 64}]
        labels = []
        forest = ['100644 blob ' + '9' * 40 + '\tstate/fixture']

        def scope(at=self.ready_at, code=self.head):
            return audit.checkpoint_input_scope(
                self.repo, DAY, self.pin, as_of=at.isoformat(), expected_result_set=request['result_set_sha256'],
                code_sha=code, now=lambda: self.ready_at + timedelta(hours=1))

        def git(repo, *args, **options):
            if 'merge-base' in args:
                return 0, ''
            self.assertIn('ls-tree', args)
            self.assertGreater(len(args), 25)
            return 0, '\n'.join(forest)

        with (patch.object(audit.records, 'RecordStore', return_value=store),
              patch.object(audit.archive, '_cmd', side_effect=git),
              patch.object(audit, 'load_annotations', return_value=labels),
              patch.object(audit, 'verify_day_records', side_effect=lambda *a, **k: [(None, None, row) for row in origins])):
            initial = scope()
            self.index['results']['unrelated'] = [{'evidence_sha256': '0' * 64}]
            self.assertEqual(scope(self.ready_at + timedelta(minutes=10)), initial)
            self.assertNotEqual(scope(code='9' * 40), initial)
            origins[0]['evidence_sha256'] = 'd' * 64
            self.assertNotEqual(scope(), initial)
            origins[0]['evidence_sha256'] = 'e' * 64
            forest.append('100644 blob ' + '8' * 40 + '\tother-encrypted-object')
            self.assertNotEqual(scope(), initial)
            forest.pop()
            labels.append({'fixture': 'new admitted observation'})
            self.assertNotEqual(scope(), initial)
            labels.clear()
            old_result = self.index['results'][self.plan['cases'][0]['race_id']]
            old_result.insert(0, old_result[0] | {
                'observed_at': '2026-12-03T03:59:00+00:00', 'evidence_sha256': '0' * 64,
            })
            self.assertNotEqual(scope(), initial)

    def test_before_last_cutoff_and_different_day_do_not_open_archive(self):
        with patch.object(audit.records, 'RecordStore') as archive_store:
            early = datetime(2026, 12, 3, 3, 56, tzinfo=timezone.utc)
            self.assertIsNone(audit.plan_checkpoint_audit(self.repo, DAY, self.pin, at=early,
                                                          result_notice=self.notice))
            self.assertIsNone(audit.plan_checkpoint_audit(self.repo, '2026-12-04', self.pin,
                                                          at=self.ready_at, completion=self.completion))
        archive_store.assert_not_called()
