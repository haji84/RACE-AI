"""Scoring boundaries for the independently reproduced joint-finish interval pilot."""

from contextlib import ExitStack
from copy import deepcopy
from math import log
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from race_ai.gorical import joint_finish_prospective_score as scorer
from race_ai.gorical.official import OfficialInputs
from research.chatgpt_dt_r1.policy import digest


class ProspectiveJointFinishScoreTests(unittest.TestCase):
    def setUp(self):
        self.day, self.race = '2026-12-08', '202612082801'
        self.source_pin, self.origin_pin, self.pin, self.tip = (value * 40 for value in 'abcd')
        self.cutoff = '2026-12-08T00:48:00+00:00'
        self.input_at = '2026-12-08T00:25:00+00:00'
        self.result_at = '2026-12-08T01:00:00+00:00'
        self.now = '2026-12-08T01:10:00+00:00'
        self.cars = tuple(range(1, 8))
        self.samples = (self.cars, np.array([[1, 2], [1, 2], [2, 3], [1, 3]]),
                        np.array([[11.5, 12, 12, 12, 12, 12, 12], [11.4, 12, 12, 12, 12, 12, 12],
                                  [11.9, 12, 12, 12, 12, 12, 12], [12.2, 12, 12, 12, 12, 12, 12]]))
        original_meta = dict(race_id=self.race, cutoff_at=self.cutoff, evidence_sha256='1' * 64)
        self.original = dict(day_jst=self.day, race_id=self.race, archive_commit=self.source_pin,
                             source_record_sha256=digest(original_meta), cutoff_at=self.cutoff,
                             input_at=self.input_at, slot_sha256='3' * 64)
        self.proof = dict(joint_finish_interval_cases=1, run=dict(run_id='123', attempt=1, code_sha='a' * 40),
                          selection=dict(day_jst=self.day, origin_sha=self.origin_pin, slots=['3' * 64]),
                          readback_completed_at='2026-12-08T00:29:00+00:00', evidence_sha256='e' * 64)
        self.case = dict(payload=self.original, origin={},
                         joint_finish_samples_sha256=scorer.study.joint_finish_samples_sha256(self.samples))
        revision = dict(evidence_sha256='2' * 64, observed_at=self.result_at)
        self.finish = dict(race_id=self.race, day=self.day, cutoff_at=self.cutoff, result_at=self.result_at,
                           venue_code='28', source_admission_status='ADMITTED', result_admission_status='ADMITTED',
                           official_result_authenticated=True, source_original_evidence_sha256='1' * 64,
                           result_revision_evidence_sha256='2' * 64,
                           riders=[dict(car=n, official_registration_id=f'{n:06d}', competition_points=None)
                                   for n in self.cars],
                           result_rows=[dict(car=n, rank=n, status='FINISHED') for n in self.cars])
        self.stores = {
            pin: SimpleNamespace(head=pin, index=dict(originals={self.race: deepcopy(original_meta)},
                                                      results={} if pin == self.source_pin else {
                                                          self.race: [deepcopy(revision)]}))
            for pin in (self.source_pin, self.pin, self.tip)
        }
        source = OfficialInputs(
            dict(race_id=self.race, cutoff_at=self.cutoff, inputs_as_of=self.input_at,
                 entrants=[dict(number=n, rider_id=f'official:{n:06d}') for n in self.cars]),
            [], dict(original_meta=original_meta)
        )
        patches = self.enterContext(ExitStack())
        patches.enter_context(patch.object(scorer.study, 'read_verified_lap_study',
                                           return_value=(self.proof, [self.case])))
        patches.enter_context(patch.object(scorer.study, 'reproduce_joint_finish_samples',
                                           return_value=self.samples))
        patches.enter_context(patch.object(scorer.archive, '_cmd', return_value=(0, '')))
        patches.enter_context(patch.object(scorer.records, 'RecordStore',
                                           side_effect=lambda _r, _d, *, index_commit, **_: self.stores[index_commit]))
        patches.enter_context(patch.object(scorer, 'GitHubEvidenceClient'))
        patches.enter_context(patch.object(scorer.VenueStore, 'load'))
        patches.enter_context(patch.object(scorer, '_source_bundle', return_value=source))
        history = patches.enter_context(patch.object(scorer, 'OfficialHistory'))
        self.read_result = history.return_value._latest
        self.read_result.return_value = self.finish
        self.timing = patches.enter_context(patch.object(scorer, '_bound_official_timing',
                                                         return_value={1: (11.5, .1), 2: (12., .1)}))

    def run_score(self):
        return scorer.score_prospective_joint_finish(
            '.', self.day, self.pin, '123', 1, b'owner-key-fixture', at=self.now, archive_tip=self.tip)

    def test_commitment_mismatch_holds_before_official_result_read(self):
        self.samples[2][0, 0] = 11.6
        public, private = self.run_score()
        self.assertEqual(public['paired_races'], 0)
        self.assertEqual(private['cases'][0]['hold'], 'joint_finish_samples_mismatch')
        self.read_result.assert_not_called()

    def test_earlier_pin_with_later_official_correction_is_held(self):
        self.stores[self.tip].index['results'][self.race].append(
            dict(evidence_sha256='4' * 64, observed_at='2026-12-08T01:12:00+00:00'))
        public, private = self.run_score()
        self.assertEqual(public['paired_races'], 0)
        self.assertEqual(private['cases'][0]['hold'], 'official_result_revision_superseded')
        self.read_result.assert_not_called()

    def test_prescoring_clock_excludes_result_with_same_observation_timestamp(self):
        self.now = self.result_at
        public, private = self.run_score()
        self.assertEqual(public['paired_races'], 0)
        self.assertEqual(private['cases'][0]['hold'], 'official_result_clock_pending')
        self.read_result.assert_not_called()

    def test_strict_finish_and_timing_must_use_latest_exact_revision(self):
        self.finish['result_revision_evidence_sha256'] = '5' * 64
        public, private = self.run_score()
        self.assertEqual(public['paired_races'], 0)
        self.assertEqual(private['cases'][0]['hold'], 'official_result_revision_mismatch')
        self.timing.assert_not_called()

    def test_missing_runner_up_timing_holds_without_public_detail(self):
        self.timing.return_value = {1: (11.5, .1)}
        public, private = self.run_score()
        self.assertEqual(public['state'], 'HELD_NO_OFFICIAL_INTERVALS')
        self.assertEqual(public['held_races'], 1)
        self.assertEqual(private['cases'][0]['hold'], 'missing_top2_timing')
        self.assertNotIn('missing_top2_timing', str(public))
        self.assertEqual(private['scores'], {})

    def test_changed_official_registration_holds_the_full_result(self):
        self.finish['riders'][1]['official_registration_id'] = '888888'
        public, private = self.run_score()
        self.assertEqual(public['paired_races'], 0)
        self.assertEqual(private['cases'][0]['hold'], 'official_result_field_mismatch')
        self.timing.assert_not_called()

    def test_late_independent_witness_holds_before_official_result_read(self):
        self.proof['readback_completed_at'] = '2026-12-08T00:33:00+00:00'
        public, private = self.run_score()
        self.assertEqual(public['paired_races'], 0)
        self.assertEqual(private['cases'][0]['hold'], 'frozen_input_clock_mismatch')
        self.read_result.assert_not_called()

    def test_unauthenticated_timing_excludes_the_pair_and_details_stay_private(self):
        self.timing.side_effect = ValueError('private official source diagnostic')
        public, private = self.run_score()
        self.assertEqual(public['held_races'], 1)
        self.assertEqual(private['cases'][0]['hold'], 'exact_timing_revision_held')
        self.assertNotIn('private official source diagnostic', str((public, private)))

    def test_overlapping_display_intervals_are_eligible_for_this_endpoint(self):
        self.timing.return_value = {1: (12., .1), 2: (12., .1)}
        public, private = self.run_score()
        self.assertEqual(public['paired_races'], 1)
        self.assertEqual(private['scores']['same_trial']['mean_raw_mass'], 0)
        self.assertEqual(private['scores']['factorized_exacta_timing']['mean_raw_mass'], .25)

    def test_exact_losses_remain_private_and_each_arm_uses_identical_marginals(self):
        public, private = self.run_score()
        self.assertEqual(public['state'], 'SCORED_RESEARCH_ONLY')
        self.assertEqual(public['paired_races'], 1)
        self.assertEqual(public['held_races'], 0)
        self.assertIs(public['operational_model_changed'], False)
        self.assertEqual(set(public), {
            'schema', 'scope', 'state', 'day_jst', 'official_index_commit', 'observed_archive_commit',
            'attestation_sha256', 'selected_races', 'paired_races', 'held_races',
            'operational_model_changed', 'evidence_sha256',
        })
        self.assertEqual(public['evidence_sha256'], digest({k: v for k, v in public.items()
                                                          if k != 'evidence_sha256'}))
        self.assertEqual(private['report'], public)
        self.assertEqual(private['source_study'], dict(selection=self.proof['selection'], run=self.proof['run']))
        same = private['scores']['same_trial']
        factorized = private['scores']['factorized_exacta_timing']
        self.assertEqual(same['mean_raw_mass'], .5)
        self.assertEqual(factorized['mean_raw_mass'], .25)
        self.assertAlmostEqual(same['mean_log_loss'], -log(.5))
        self.assertAlmostEqual(factorized['mean_log_loss'], -log(.3))
        self.assertAlmostEqual(private['same_trial_minus_factorized_mean_log_loss'], log(.3) - log(.5))
        self.assertEqual(private['cases'][0]['result_revision_sha256'], '2' * 64)
