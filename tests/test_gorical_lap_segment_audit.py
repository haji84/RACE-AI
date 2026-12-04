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
        'late': timings, 'early': timings,
        'final': dict.fromkeys(timings, {'mean_seconds': 26., 'p10_seconds': 24., 'p90_seconds': 28.}),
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

    def video_review(self, race):
        original, result, _ = self.official[race]
        return dict(race_id=race, day_jst=DAY, cutoff_at=CUTOFF,
                    original_evidence_sha256=original['evidence_sha256'],
                    result_revision_sha256=result['result_revision_evidence_sha256'],
                    available_at='2026-12-03T11:35:00+00:00', video_evidence_sha256='a' * 64,
                    intervals={'early': {'1': ('10001', (13.5, 14.))},
                               'final': {'1': ('10001', (26.5, 27.))}})

    def score_with_video(self, video):
        return evaluate_lap_segments(ATTESTATION, self.cases, self.official.__getitem__, self.timed.__getitem__,
                                     index_commit=INDEX, at=AT,
                                     approved_video_lookup=lambda original, result: video.get(result['race_id']))

    def test_direct_video_intervals_score_only_same_race_and_rider_in_attested_case(self):
        video = {race: self.video_review(race) for race in self.official}
        report, metrics = self.score_with_video(video)
        self.assertEqual(report['segments']['early']['state'], 'SCORED_INDEPENDENT_VIDEO_SEGMENT')
        self.assertEqual(report['segments']['final']['paired_rider_starts'], 2)
        self.assertEqual(report['segments']['final']['paired_races'], 2)
        self.assertEqual(metrics['independent_video']['final']['mae_bounds_seconds'], [0.5, 1.0])
        self.assertEqual(metrics['independent_video']['final']['predictive_80pct_relations'],
                         {'CONTAINS_OBSERVED_INTERVAL': 2})
        self.assertEqual(len(report['video_review_set_sha256']), 64)
        self.assertNotIn('10001', str(report['segments']))
        self.assertNotIn('26.5', str(report['segments']))

    def test_reviewed_video_finishes_even_when_official_late_clock_is_missing(self):
        race = '202612030101'
        original, _, revisions = self.timed[race]
        self.timed[race] = (original, None, revisions)
        video = {race: self.video_review(race) for race in self.official}
        report, metrics = self.score_with_video(video)
        self.assertEqual(report['state'], 'HOLD_OFFICIAL_TIMING_COVERAGE')
        self.assertEqual(report['segments']['final']['state'], 'SCORED_INDEPENDENT_VIDEO_SEGMENT')
        self.assertIsNone(metrics['official_late']['mean_absolute_error_seconds'])
        self.assertEqual(metrics['independent_video']['final']['mae_bounds_seconds'], [0.5, 1.0])

    def test_wrong_revision_roster_or_review_clock_cannot_supply_a_direct_interval(self):
        race = '202612030101'
        valid = self.video_review(race)
        for changed in (dict(result_revision_sha256='8' * 64), dict(original_evidence_sha256='5' * 64),
                        dict(available_at='2026-12-03T11:50:01Z'), dict(race_id='202612030109'),
                        dict(intervals={'final': {'1': ('10002', (26.5, 27.))}}),
                        dict(intervals={'early_inferred': {'1': ('10001', (13.5, 14.))}}),
                        dict(intervals={'final': {'1': ('10001', (27., 26.5))}})):
            with self.subTest(changed=changed):
                report, metrics = self.score_with_video({race: valid | changed})
                self.assertEqual(report['segments']['final']['paired_rider_starts'], 0)
                self.assertEqual(report['holds']['independent_video_review_held'], 1)
                self.assertNotIn('independent_video', metrics)

    def test_single_race_video_review_exposes_coverage_and_withholds_aggregate_metrics(self):
        race = '202612030101'
        review = self.video_review(race)
        review['intervals'].pop('early')
        report, metrics = self.score_with_video({race: review})
        self.assertEqual(report['segments']['early']['state'], 'HOLD_NO_INDEPENDENT_MEASUREMENT')
        self.assertEqual(report['segments']['final']['paired_rider_starts'], 1)
        self.assertEqual(report['segments']['final']['state'], 'HOLD_INDEPENDENT_MEASUREMENT_COVERAGE')
        self.assertIsNone(metrics['independent_video']['final']['mae_bounds_seconds'])
        changed, _ = self.score_with_video({race: review | {'video_evidence_sha256': '5' * 64}})
        self.assertNotEqual(changed['video_review_set_sha256'], report['video_review_set_sha256'])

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

    def test_pinned_audit_prefers_the_exact_approved_review_and_holds_broken_video_only(self):
        store = SimpleNamespace(head=INDEX, index={'results': {}})
        with (patch('race_ai.gorical.lap_segment_audit.read_verified_lap_study',
                    return_value=(ATTESTATION, self.cases)),
              patch('race_ai.gorical.lap_segment_audit.records.RecordStore', return_value=store),
              patch('race_ai.gorical.lap_segment_audit._official_lookups',
                    return_value=(None, self.timed.__getitem__, self.official.__getitem__)),
              patch('race_ai.gorical.lap_video_approvals.read_approved_lap_review') as read,
              patch('race_ai.gorical.komatsushima_video.read_approved_lap_review', return_value=None) as legacy):
            read.side_effect = [self.video_review(next(iter(self.official))), ValueError('invalid approval')]
            report, _ = run_lap_segment_audit('.', DAY, INDEX, '47072646079:1', b'fixture', now=lambda: AT)
            self.assertEqual(report['state'], 'SCORED_OFFICIAL_LATE_SEGMENT')
            self.assertEqual(report['segments']['early']['paired_rider_starts'], 1)
            self.assertEqual(report['holds']['independent_video_review_held'], 1)
            self.assertEqual([call.args[1] for call in read.call_args_list], [INDEX, INDEX])
            legacy.assert_not_called()

            read.side_effect = None
            read.return_value = None
            report, _ = run_lap_segment_audit('.', DAY, INDEX, '47072646079:1', b'fixture', now=lambda: AT)
            self.assertEqual(report['segments']['early']['state'], 'HOLD_NO_INDEPENDENT_MEASUREMENT')
            legacy.assert_not_called()

            first = next(iter(self.official))
            row, result, _ = self.official[first]
            read.side_effect = ValueError('malformed generic approvals')
            legacy.return_value = (self.video_review(first), {}, {})
            with (patch('race_ai.gorical.komatsushima_video.RACE', first),
                  patch('race_ai.gorical.komatsushima_video.ORIGINAL_SHA', row['evidence_sha256']),
                  patch('race_ai.gorical.komatsushima_video.RESULT_SHA', result['result_revision_evidence_sha256'])):
                report, _ = run_lap_segment_audit('.', DAY, INDEX, '47072646079:1', b'fixture', now=lambda: AT)
            self.assertEqual(report['segments']['early']['paired_rider_starts'], 1)
            self.assertEqual(report['holds']['independent_video_review_held'], 1)
            legacy.assert_called_once_with('.', INDEX, b'fixture', row, result, AT)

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

    def test_approval_push_without_admitted_video_does_not_seal_or_reuse_official_only_metrics(self):
        from race_ai.gorical import lap_segment_receipts
        from scripts.keirin_gorical_score import GENUINE_RUNTIME

        report, metrics = self.score()
        args = SimpleNamespace(repo=Path('.'), day=DAY, index_commit=INDEX, study_ref='47072646079:1',
                               as_of=AT.isoformat(), result_set_sha256='8' * 64, lap_receipt=Path('unused'))
        report.update(as_of=args.as_of, result_set_sha256=args.result_set_sha256)
        runtime = GENUINE_RUNTIME | dict(GITHUB_SHA=INDEX, GITHUB_RUN_ID='123', GITHUB_RUN_ATTEMPT='1',
                                         GITHUB_EVENT_NAME='push', RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture')
        with (patch.dict('os.environ', runtime, clear=True),
              patch('race_ai.keirin_nationwide_cipher_history._cmd', return_value=(0, INDEX)),
              patch('race_ai.gorical.lap_segment_audit.run_lap_segment_audit', return_value=(report, metrics)),
              patch.object(lap_segment_receipts, 'find_retained_lap_score') as reused,
              patch.object(keirin_gorical, '_seal_metrics_report') as seal):
            visible = keirin_gorical._lap_segment_report(args)
        self.assertEqual(visible['schema'], lap_segment_receipts.VIDEO_HELD_SCHEMA)
        self.assertEqual(visible['result_set_sha256'], args.result_set_sha256)
        self.assertNotIn('segments', visible)
        reused.assert_not_called()
        seal.assert_not_called()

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
