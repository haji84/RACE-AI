"""Synthetic coverage and fail-closed checks for the 17 official-input fields."""

from copy import deepcopy
import json
import unittest

from research.chatgpt_dt_r1 import official_inputs
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.features import _bind_feature_input, FeatureBuilder, FEATURE_INDEX
from research.chatgpt_dt_r1.official_tactics_input_audit import OfficialTacticsInputAudit
from research.chatgpt_dt_r1.policy import digest


def projection(*, timed=False, known_order=True, missing_rival=False, race_id='202611294301'):
    at = '2026-11-29T11:00:00+09:00'
    close = '2026-11-29T11:15:00+09:00'
    riders = []
    for car, style, points in ((1, 'NIGE', 100.), (2, 'UNKNOWN', 101.), (3, 'OI', 100.)):
        registration = f'{car:06}'
        riders.append(dict(car=car, official_registration_id=registration, identity_usable=True,
            identity_status='OFFICIAL_REGISTRATION_SOURCE_BOUND',
            identity_key=digest(dict(namespace=official_inputs.IDENTITY_NAMESPACE, registration=registration)),
            competition_points=None if missing_rival and car == 3 else points,
            style=style, published_line_role=None))
    target = dict(day='2026-11-29', race_id=race_id, venue_code='43',
        riders=riders, field_size=3, race_class='A12', cutoff_at=close, published_cutoff_at=close,
        available_at=at, context_as_of=at, source_verified_at=at, source_attestation_sha256='a'*64,
        source_proof=dict(schema=official_inputs.SCHEMA, source_receipt_sha256='a'*64,
                          input_payload_sha256='b'*64, baseline_cipher_sha256='c'*64,
                          origin_receipt_sha256='d'*64),
        source_projection_schema=official_inputs.SCHEMA, source_admission_status='ADMITTED',
        pre_cutoff_authenticated=True, source_available_at_verified=True, cohort='prospective',
        identity_scope=official_inputs.IDENTITY_NAMESPACE, result_status='PENDING', result_rows=[],
        top3=None, finish=None, official_result_authenticated=False,
        lines_known=known_order, lines_applicable=True, line_status='KNOWN' if known_order else 'MISSING',
        line_groups=[[1, 2], [3]] if known_order else [],
        published_line_groups=[[1, 2], [3]] if known_order else [])
    target['input_sha256'] = input_digest(target)
    history = FeatureBuilder()
    history.update_day([dict(target, race_id='202611284301', day='2026-11-28',
        result_rows=[dict(car=1, rank=3, half_lap_seconds=12.4 if timed else None)])])
    row = history.transform(target)
    evidence = row['history_evidence']
    evidence.update(identities_are_unresolved=False, identity_namespace=official_inputs.IDENTITY_NAMESPACE,
        official_support=dict(history_races=1, status='INDEPENDENTLY_VERIFIED',
            history_snapshot_sha256=('e' if timed else 'f')*64,
            verification_receipt_sha256=('0' if timed else '1')*64))
    for item in evidence['rider_evidence'].values():
        item['official_identity_verified'] = True
    return _bind_feature_input(row)


class OfficialTacticsInputAuditTests(unittest.TestCase):
    def test_support_and_verified_zero_are_distinct_from_missing(self):
        audit = OfficialTacticsInputAudit()
        audit.add(projection(timed=True), timing_verified=True)
        report = audit.report()
        self.assertEqual((report['audited_races'], report['rider_rows'], report['timed_projection_races']), (1, 3, 1))
        columns = report['columns']
        self.assertEqual(len(columns), 17)
        for name, supported, known_zero in (
            ('style_oi', 2, 1), ('line_position_fraction', 3, 2), ('history_dt_rival_strength_gap', 3, 3),
            ('history_form_last10', 1, 1), ('history_same_venue_form', 1, 1),
            ('history_venue_half_lap_mean', 1, 0), ('history_venue_half_lap_missing', 3, 1),
            ('history_profile_b_rate', 0, 0),
        ):
            with self.subTest(name=name):
                self.assertEqual((columns[name]['supported_rider_rows'], columns[name]['known_zero_rider_rows']),
                                 (supported, known_zero))
        self.assertEqual(report['history_coverage']['same_venue_timed_finish_exposures'], 1)
        text = json.dumps(report)
        for private in ('202611294301', '000001', '11:00:00', '12.4', 'sha256', 'probability'):
            self.assertNotIn(private, text)

    def test_optional_timed_projection_and_no_line_or_unknown_rival(self):
        audit = OfficialTacticsInputAudit()
        audit.add(projection(known_order=False, race_id='202611294302'))
        audit.add(projection(missing_rival=True), timing_verified=True)
        report = audit.report()
        self.assertEqual(report['timed_projection_races'], 1)
        columns = report['columns']
        self.assertEqual(columns['line_known']['known_zero_rider_rows'], 3)
        self.assertEqual(columns['line_position_fraction']['missing_rider_rows'], 3)
        self.assertEqual(columns['history_dt_rival_strength_gap']['missing_rider_rows'], 6)
        self.assertEqual(columns['history_venue_half_lap_mean']['missing_rider_rows'], 6)
        self.assertEqual(columns['history_venue_half_lap_missing']['supported_rider_rows'], 3)
        self.assertEqual(columns['history_venue_half_lap_missing']['known_zero_rider_rows'], 0)

    def test_bad_timing_or_evidence_does_not_partially_record(self):
        audit = OfficialTacticsInputAudit()
        good, timed = projection(), projection(timed=True)
        for change in (
            lambda row: row.update(context_as_of='2026-11-29T11:01:00+09:00'),
            lambda row: row['history_evidence']['rider_evidence']['1'].update(numeric_finishes=0),
            lambda row: row['history_evidence']['rider_evidence']['1']['timing_counts'].update(venue_half_lap=0),
            lambda row: row['riders'][0].update(official_registration_id='990001'),
        ):
            row = deepcopy(timed)
            change(row)
            with self.assertRaisesRegex(ValueError, 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_'):
                audit.add(_bind_feature_input(row), timing_verified=True)
        self.assertEqual(audit.report()['audited_races'], 0)
        with self.assertRaisesRegex(ValueError, 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_'):
            audit.add(timed)
        with self.assertRaisesRegex(ValueError, 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_'):
            audit.add(good, timing_verified=1)
        bad = projection()
        bad['features'][0, FEATURE_INDEX['history_venue_half_lap_mean']] = 0.123
        with self.assertRaisesRegex(ValueError, 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_'):
            audit.add(_bind_feature_input(bad))
        bad['features'][0, 0] = 0.123
        with self.assertRaisesRegex(ValueError, 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_'):
            audit.add(bad)
        audit.add(good)
        with self.assertRaisesRegex(ValueError, 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_'):
            audit.add(good)
        self.assertEqual(audit.report()['audited_races'], 1)
