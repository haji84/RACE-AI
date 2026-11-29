"""Synthetic coverage and fail-closed checks for the 17 official-input fields."""

from copy import deepcopy
import json
import unittest

from research.chatgpt_dt_r1 import official_inputs
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.features import _bind_feature_input, FeatureBuilder, FEATURE_INDEX
from research.chatgpt_dt_r1.official_tactics_input_audit import OfficialTacticsInputAudit
from research.chatgpt_dt_r1.policy import digest


def projection(*, timed=False, known_order=True, lines_applicable=True, missing_rival=False,
               race_id='202611294301'):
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
        lines_known=known_order, lines_applicable=lines_applicable, line_status='KNOWN' if known_order else 'MISSING',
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


def prior_back(row, *, leader=3, day='2026-11-28', present=(1, 2, 3),
               result_at='2026-11-28T21:01:00+09:00'):
    # The car numbers change between days; registration is the join key.
    riders = [dict(rider, car=4 - rider['car']) for rider in row['riders'] if rider['car'] in present]
    return dict(day=day, race_id=day.replace('-', '') + '4801', riders=riders,
        official_back_leader_car=leader, result_at=result_at,
        result_rows=[dict(car=r['car'], status='FINISHED', rank=i + 1) for i, r in enumerate(riders)])


def with_prior(row, history):
    row['history_evidence']['official_support'].update(
        history_races=len(history), history_snapshot_sha256=digest(history))
    return _bind_feature_input(row)


class OfficialTacticsInputAuditTests(unittest.TestCase):
    def test_official_line_history_uses_registration_order_and_finished_pairs(self):
        row = projection()
        reverse = dict(prior_back(row, day='2026-11-27', result_at='2026-11-27T21:01:00+09:00'),
                       lines_known=True, lines_applicable=True, line_status='KNOWN', line_groups=[[2, 3], [1]])
        same = dict(prior_back(row), lines_known=True, lines_applicable=True, line_status='KNOWN',
                    line_groups=[[3, 2], [1]])
        same['result_rows'][1].update(status='DNF', rank=None, incident=True)
        history = [reverse, same]
        audit = OfficialTacticsInputAudit()
        audit.add(with_prior(row, history), line_history_records=history)
        report = audit.report()['line_history_coverage']
        self.assertEqual(report['published_line_races'], 1)
        self.assertEqual(report['published_line_rider_rows'], 3)
        self.assertEqual(report['same_role_rider_rows'], 2)
        self.assertEqual(report['same_and_other_role_rider_rows'], 1)
        self.assertEqual(report['published_teammate_pairs'], 1)
        self.assertEqual(report['matched_teammate_pairs'], 1)
        self.assertEqual(report['published_adjacent_pairs'], 1)
        self.assertEqual(report['matched_directional_adjacent_pairs'], 0)
        for private in ('000001', '202611284801', '21:01:00'):
            self.assertNotIn(private, json.dumps(report))
        same['result_rows'][1].update(status='FINISHED', rank=2, incident=False)
        audit = OfficialTacticsInputAudit()
        audit.add(with_prior(row, history), line_history_records=history)
        report = audit.report()['line_history_coverage']
        self.assertEqual(report['same_role_rider_rows'], 3)
        self.assertEqual(report['same_and_other_role_rider_rows'], 2)
        self.assertEqual(report['matched_directional_adjacent_pairs'], 1)
        self.assertEqual(report['repeated_same_role_rider_rows'], 1)
        self.assertEqual(report['repeated_teammate_pairs'], 1)
        self.assertEqual(report['repeated_directional_adjacent_pairs'], 0)

    def test_nonfinishing_middle_rider_does_not_make_outside_riders_adjacent(self):
        row = projection()
        past = dict(prior_back(row), lines_known=True, lines_applicable=True, line_status='KNOWN',
                    line_groups=[[3, 1, 2]])
        past['result_rows'][2].update(status='DNF', rank=None, incident=True)
        audit = OfficialTacticsInputAudit()
        audit.add(with_prior(row, [past]), line_history_records=[past])
        report = audit.report()['line_history_coverage']
        self.assertEqual(report['matched_teammate_pairs'], 1)
        self.assertEqual(report['matched_directional_adjacent_pairs'], 0)

    def test_line_audit_separates_inapplicable_and_missing_and_rejects_late_or_changed_history(self):
        audit = OfficialTacticsInputAudit()
        no_line = projection(known_order=False, lines_applicable=False, race_id='202611294302')
        missing = projection(known_order=False, race_id='202611294303')
        for row in (no_line, missing):
            history = [prior_back(row)]
            audit.add(with_prior(row, history), line_history_records=history)
        report = audit.report()['line_history_coverage']
        self.assertEqual(report['line_not_applicable_races'], 1)
        self.assertEqual(report['unavailable_line_races'], 1)
        self.assertEqual(report['published_line_races'], 0)
        row = projection()
        late = [prior_back(row, result_at='2026-11-29T11:00:01+09:00')]
        with self.assertRaisesRegex(ValueError, 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_INVALID'):
            audit.add(with_prior(row, late), line_history_records=late)
        history = [prior_back(row)]
        changed = [dict(history[0], line_groups=[[1], [2], [3]])]
        with self.assertRaisesRegex(ValueError, 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_INVALID'):
            audit.add(with_prior(row, history), line_history_records=changed)
        self.assertEqual(audit.report()['audited_races'], 2)

    def test_verified_back_form_matches_registration_and_keeps_unknowns(self):
        from research.chatgpt_dt_r1.official_tactics_input_audit import _back_form

        row = projection(timed=True)
        prior = [prior_back(row, leader=None, day='2026-11-27'), prior_back(row, present=(1, 3))]
        prior[0]['result_at'] = '2026-11-27T21:01:00+09:00'
        row = with_prior(row, prior)
        form = _back_form(row, prior)
        self.assertEqual([item['observed_starts'] for item in form], [1, 0, 1])
        self.assertEqual([item['rate'] for item in form], [1., None, 0.])
        self.assertEqual([item['rival_pressure'] for item in form], [0., 0., 0.])
        audit = OfficialTacticsInputAudit(include_back=True)
        audit.add(row, timing_verified=True, back_history_records=prior)
        report = audit.report()
        self.assertEqual(report['back_history_coverage']['observed_start_exposures'], 2)
        self.assertEqual(report['back_history_coverage']['back_leader_exposures'], 1)
        columns = report['columns']
        self.assertEqual(columns['history_profile_b_rate']['supported_rider_rows'], 2)
        self.assertEqual(columns['history_profile_b_rate']['known_zero_rider_rows'], 1)
        self.assertEqual(columns['history_profile_b_rate']['missing_rider_rows'], 1)
        self.assertEqual(columns['history_profile_b_count']['known_zero_rider_rows'], 0)
        self.assertEqual(columns['history_dt_rival_pressure']['known_zero_rider_rows'], 3)
        self.assertEqual(columns['history_profile_opponent_strength_vs_field']['scope'], 'STRUCTURAL_HOLD')
        for value in ('000001', '202611284801', 'rival_pressure_values', '21:01:00'):
            self.assertNotIn(value, json.dumps(report))

    def test_unobserved_rival_prevents_treating_partial_pressure_as_zero(self):
        from research.chatgpt_dt_r1.official_tactics_input_audit import _back_form

        row = projection()
        row['line_groups'] = [[1], [2], [3]]
        prior = [prior_back(row, present=(1, 2))]
        form = _back_form(with_prior(row, prior), prior)
        self.assertEqual([item['rate'] for item in form], [1., 0., None])
        self.assertEqual([item['rival_pressure'] for item in form], [None, None, None])

    def test_back_history_requires_the_verified_clock_and_packet(self):
        audit = OfficialTacticsInputAudit(include_back=True)
        for prior_args in (dict(day='2026-11-29'), dict(result_at='2026-11-29T11:00:01+09:00'),
                           dict(leader=8)):
            row = projection()
            prior = [prior_back(row, **prior_args)]
            with self.assertRaisesRegex(ValueError, 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_'):
                audit.add(with_prior(row, prior), back_history_records=prior)
        row = projection()
        original = [prior_back(row)]
        changed = [prior_back(row, leader=None)]
        with self.assertRaisesRegex(ValueError, 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_'):
            audit.add(with_prior(row, original), back_history_records=changed)
        with self.assertRaisesRegex(ValueError, 'DT_R1_OFFICIAL_TACTICS_INPUT_AUDIT_'):
            OfficialTacticsInputAudit().add(row, back_history_records=original)
        self.assertEqual(audit.report()['audited_races'], 0)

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
