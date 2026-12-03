"""Verify fixed cohort scoring of attested lap segment predictions."""

from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from race_ai.gorical.lap_segment_audit import evaluate_lap_segments, run_lap_segment_audit
from research.chatgpt_dt_r1.policy import digest
from scripts import keirin_gorical


DAY = '2026-12-03'
CUTOFF = '2026-12-03T11:15:00+00:00'
READBACK = '2026-12-03T10:40:00+00:00'
AT = datetime.fromisoformat('2026-12-03T11:50:00+00:00')
INDEX = 'a' * 40
ATTESTATION = {'selection': {'day_jst': DAY}, 'run': {'run_id': '47072646079', 'attempt': 1},
               'readback_completed_at': READBACK, 'evidence_sha256': 'f' * 64}


def fixture(race, revision):
    original = {'race_id': race, 'evidence_sha256': '1' * 64}
    timings = dict.fromkeys(map(str, range(1, 8)), {'mean_seconds': 13., 'p10_seconds': 12., 'p90_seconds': 14.})
    case = {
        'payload': {'day_jst': DAY, 'race_id': race, 'cutoff_at': CUTOFF,
                    'source_record_sha256': digest(original), 'forecast_sha256': '3' * 64},
        'origin': {'evidence_sha256': digest(race)},
        'late': timings, 'early': timings, 'final': timings,
    }
    result = {
        'race_id': race, 'day': DAY, 'venue_code': '01', 'cutoff_at': CUTOFF,
        'source_admission_status': 'ADMITTED', 'result_admission_status': 'ADMITTED',
        'official_result_authenticated': True, 'result_at': '2026-12-03T11:21:00+00:00',
        'source_original_evidence_sha256': original['evidence_sha256'],
        'result_source_sha256': '9' * 64, 'result_revision_evidence_sha256': revision,
        'riders': [dict(car=n, official_registration_id=str(10000 + n), competition_points=None)
                   for n in range(1, 8)],
        'result_rows': [dict(car=n, rank=n, status='FINISHED') for n in range(1, 8)],
    }
    timed = dict(result, result_rows=[dict(row, half_lap_seconds=13.5 if row['car'] <= 2 else None)
                                     for row in result['result_rows']])
    return case, (original, result, [revision]), (original, timed, [revision])


class LapSegmentAuditTests(unittest.TestCase):
    def setUp(self):
        races = ('202612030101', '202612030102')
        self.cases, official, timed = zip(*(fixture(race, str(n) * 64) for n, race in enumerate(races, 2)), strict=True)
        self.official, self.timed = dict(zip(races, official, strict=True)), dict(zip(races, timed, strict=True))

    def score(self):
        return evaluate_lap_segments(ATTESTATION, self.cases, self.official.__getitem__, self.timed.__getitem__,
                                     index_commit=INDEX, at=AT)

    def test_attested_predictions_match_only_authenticated_late_measurements(self):
        report, metrics = self.score()
        self.assertEqual(report['state'], 'SCORED_OFFICIAL_LATE_SEGMENT')
        self.assertEqual(report['segments']['late']['paired_rider_starts'], 4)
        self.assertEqual(report['segments']['early'], dict(forecast_rider_starts=14, paired_rider_starts=0,
                                                            state='HOLD_NO_INDEPENDENT_MEASUREMENT'))
        self.assertEqual(report['segments']['final']['paired_rider_starts'], 0)
        self.assertEqual(metrics['official_late']['mean_absolute_error_seconds'], .5)
        self.assertNotIn('13.5', str(report))
        self.assertNotIn('mean_absolute_error_seconds', str(report))
        self.assertNotIn('202612030101', str(report))

    def test_open_cohort_withholds_partial_score_and_binding_changes_when_result_arrives(self):
        race = '202612030102'
        closed_report, _ = self.score()
        original, _, _ = self.official[race]
        self.official[race] = (original, None, [])
        report, metrics = self.score()
        self.assertEqual(report['state'], 'AWAITING_OFFICIAL_RESULTS')
        self.assertEqual(report['official_results_authenticated'], 1)
        self.assertNotEqual(report['binding_sha256'], closed_report['binding_sha256'])
        self.assertIsNone(metrics['official_late']['mean_absolute_error_seconds'])

    def test_mixed_result_version_cannot_supply_a_clock(self):
        race = '202612030101'
        original, timed, _ = self.timed[race]
        different = '5' * 64
        self.timed[race] = (original, dict(timed, result_revision_evidence_sha256=different), [different])
        report, metrics = self.score()
        self.assertEqual(report['state'], 'HOLD_OFFICIAL_TIMING_COVERAGE')
        self.assertEqual(report['holds']['official_timing_binding_held'], 1)
        self.assertEqual(report['segments']['late']['paired_rider_starts'], 2)
        self.assertIsNone(metrics['official_late']['mean_absolute_error_seconds'])

    def test_selected_pending_revision_holds_the_cohort_without_falling_back(self):
        pending = {'observed_at': AT.isoformat(), 'evidence_sha256': '6' * 64}
        store = SimpleNamespace(head=INDEX, index={'results': {
            '202612030101': [pending], '202612030109': [pending],
        }})
        with (patch('race_ai.gorical.lap_segment_audit.read_verified_lap_study',
                    return_value=(ATTESTATION, self.cases)),
              patch('race_ai.gorical.lap_segment_audit.records.RecordStore', return_value=store),
              patch('race_ai.gorical.lap_segment_audit._official_lookups',
                    return_value=(None, self.timed.__getitem__, self.official.__getitem__))):
            public, metrics = run_lap_segment_audit('.', DAY, INDEX, '47072646079:1', b'fixture', now=lambda: AT)
            self.assertEqual(public['state'], 'AWAITING_OFFICIAL_RESULT_CLOCK')
            self.assertEqual(public['holds']['official_result_clock_pending'], 1)
            self.assertIsNone(metrics['official_late']['mean_absolute_error_seconds'])
            del store.index['results']['202612030101']
            settled, _ = run_lap_segment_audit('.', DAY, INDEX, '47072646079:1', b'fixture', now=lambda: AT)
            self.assertEqual(settled['state'], 'SCORED_OFFICIAL_LATE_SEGMENT')

    def test_automatic_request_checks_registration_and_exact_pinned_result_set(self):
        result_set = '8' * 64
        study_ref = '47072646079:1'
        store = SimpleNamespace(head=INDEX, index={'results': {}})
        with (patch('race_ai.gorical.lap_segment_audit.read_verified_lap_study',
                    return_value=(ATTESTATION, self.cases)),
              patch('race_ai.gorical.lap_segment_audit.records.RecordStore', return_value=store),
              patch('race_ai.gorical.lap_segment_registration.check_registered_study') as registration,
              patch('race_ai.gorical.lap_segment_registration.lap_result_set_sha256',
                    return_value=result_set) as bound_results,
              patch('race_ai.gorical.lap_segment_audit._official_lookups',
                    return_value=(None, self.timed.__getitem__, self.official.__getitem__)) as lookups):
            options = dict(now=lambda: AT, as_of=AT.isoformat(), expected_result_set_sha256=result_set)
            report, _ = run_lap_segment_audit('.', DAY, INDEX, study_ref, b'fixture', **options)
            self.assertEqual(report['result_set_sha256'], result_set)
            self.assertEqual(report['as_of'], AT.isoformat())
            registration.assert_called_once_with(DAY, study_ref, ATTESTATION, self.cases)
            bound_results.assert_called_once_with(store.index, DAY, AT)
            lookups.reset_mock()
            for conflicting in (None, '9' * 64):
                bound_results.return_value = conflicting
                with self.assertRaisesRegex(ValueError, 'RESULT_SET'):
                    run_lap_segment_audit('.', DAY, INDEX, study_ref, b'fixture', **options)
            lookups.assert_not_called()

    def test_automatic_request_rejects_incomplete_or_future_clock_before_reading_data(self):
        with patch('race_ai.gorical.lap_segment_audit.read_verified_lap_study') as read:
            for invalid in ({'as_of': AT.isoformat()}, {'expected_result_set_sha256': '8' * 64},
                            {'as_of': '2026-12-03T11:50:01Z', 'expected_result_set_sha256': '8' * 64}):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    run_lap_segment_audit('.', DAY, INDEX, '47072646079:1', b'fixture', now=lambda: AT, **invalid)
            read.assert_not_called()

    def test_research_entrypoint_seals_scores_before_public_output(self):
        report, metrics = self.score()
        out = StringIO()
        with TemporaryDirectory() as temp:
            sealed = Path(temp) / 'metrics.sealed.json'
            with (patch.dict('os.environ', {'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'test-key'}),
                  patch('race_ai.gorical.lap_segment_audit.run_lap_segment_audit', return_value=(report, metrics)),
                  patch('race_ai.gorical.score_privacy.seal_score_metrics', return_value=b'encrypted') as encrypt,
                  redirect_stdout(out)):
                status = keirin_gorical.main(['prospective-lap-segment-audit', '--repo', '.', '--day', DAY,
                                              '--index-commit', INDEX, '--study-ref', '47072646079:1',
                                              '--sealed-metrics', str(sealed)])
                self.assertEqual(status, 0)
                self.assertEqual(sealed.read_bytes(), b'encrypted')
            self.assertEqual(encrypt.call_args.kwargs['metrics'], metrics)
        visible = json.loads(out.getvalue())
        self.assertEqual(visible['evidence_sha256'], encrypt.call_args.kwargs['report_ref'])
        self.assertNotIn('mean_absolute_error_seconds', out.getvalue())
