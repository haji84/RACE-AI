"""Regression coverage for the read-only audit of registered frozen forecasts."""

from datetime import datetime, timezone
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical.freeze import _slot
from race_ai.gorical.model import PHASES
from race_ai.gorical import prospective_checkpoints as audit
from research.chatgpt_dt_r1.policy import digest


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

    def test_registration_is_the_exact_published_five_case_plan(self):
        repo = Path(__file__).resolve().parents[1]
        actual = audit.read_registration(repo, DAY)
        self.assertEqual(len(actual['cases']), 5)
        self.assertEqual(actual['plan_sha256'], '9f5ead6b1e2439a33b469431079c1a7bb548985b4c1da52bdaa992990c222e87')
        with self.assertRaises(ValueError):
            audit.read_registration(repo, '2026-12-04')
