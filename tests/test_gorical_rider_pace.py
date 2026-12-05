from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from race_ai.gorical import model
from race_ai.gorical.official import OfficialInputs, official_history_record
from race_ai.gorical.rider_pace import (
    advance_rider_pace, learn_rider_final_speed, seal_rider_pace_replay, update_rider_pace,
)
from race_ai.gorical.score_privacy import RIDER_PACE_REVIEW_SCOPE
from research.chatgpt_dt_r1.policy import digest


TARGET_AT = '2026-12-03T11:45:00+09:00'
TARGET_CUTOFF = '2026-12-03T12:00:00+09:00'


def predecessor(day, index, times):
    id_day = day.replace('-', '')
    riders = [dict(car=car, official_registration_id=f'{car:06}', competition_points=90)
              for car in range(1, len(times) + 1)]
    return dict(
        race_id=f'{id_day}86{index:02}', day=day, venue_code='86', cutoff_at=f'{day}T12:00:00+09:00',
        result_at=f'{day}T12:15:00+09:00', source_available_at_verified=True,
        pre_cutoff_authenticated=True, source_admission_status='ADMITTED', result_admission_status='ADMITTED',
        official_result_authenticated=True, source_original_evidence_sha256='a' * 64,
        result_revision_evidence_sha256=f'{index:064x}', result_source_sha256='b' * 64,
        riders=riders, result_rows=[dict(car=car, rank=car, status='FINISHED', half_lap_seconds=value)
                                   for car, value in enumerate(times, 1)],
    )


def source(rows):
    card = dict(race_id='202612038611', cutoff_at=TARGET_CUTOFF, inputs_as_of=TARGET_AT,
                entrants=[dict(number=car, rider_id=f'official:{car:06}') for car in range(1, 8)])
    archived = deepcopy(rows)
    for row in archived:
        for result in row['result_rows']:
            result['half_lap_seconds'] = None
    history = [official_history_record(row, TARGET_AT) for row in archived]
    arguments = {'target': dict(race_id=card['race_id'], cutoff_at=TARGET_CUTOFF, day='2026-12-03'),
                 'history_args': {'history_records': archived}}
    return OfficialInputs(card, history, arguments)


class TimingReader:
    def __init__(self, rows):
        self.rows = {row['race_id']: row for row in rows}
        self.lookups = []

    def _store(self, day):
        return SimpleNamespace(day=day, index={
            'originals': {key: {'race': key} for key, row in self.rows.items() if row['day'] == day},
            'results': {key: [{'revision': row['result_revision_evidence_sha256']}]
                        for key, row in self.rows.items() if row['day'] == day},
        })

    def _latest(self, store, original, versions, at):
        self.lookups.append((store.day, at, versions[0]['revision']))
        return self.rows[original['race']]


class RiderPaceTests(unittest.TestCase):
    def test_complete_separate_days_are_weighted_and_shrunk(self):
        prior = [
            predecessor('2026-11-28', 1, [10, 14, 12, 12, 12, 12, 12]),
            predecessor('2026-12-02', 1, [11, 13, 12, 12, 12, 12, 12]),
        ]
        reader = TimingReader(prior)
        adjustments, counts = learn_rider_final_speed(source(prior), reader)

        def expected(first, recent):
            old_weight, new_weight = .5 ** (5 / 7), .5 ** (1 / 7)
            velocity = 16 * ((12 / first - 1) * old_weight + (12 / recent - 1) * new_weight)
            return round(velocity / (6 + old_weight + new_weight), 6)

        self.assertEqual(adjustments, {1: expected(10, 11), 2: expected(14, 13)})
        self.assertEqual(counts['prior_race_references_with_complete_half_lap'], 2)
        self.assertEqual(counts['rider_starts_with_two_timed_prior_days'], 7)
        self.assertEqual(counts['adjusted_rider_starts'], 2)
        self.assertEqual([clock for _, clock, _ in reader.lookups], [datetime.fromisoformat(TARGET_AT)] * 2)

    def test_same_day_and_partial_measurement_do_not_fit_a_rider(self):
        prior = [
            predecessor('2026-12-01', 1, [10, 14, 12, 12, 12, 12, 12]),
            predecessor('2026-12-01', 2, [10, 14, 12, 12, 12, 12, 12]),
            predecessor('2026-12-02', 1, [10, 14, 12, 12, 12, 12, None]),
        ]
        adjustments, counts = learn_rider_final_speed(source(prior), TimingReader(prior))
        self.assertEqual(adjustments, {})
        self.assertEqual(counts['prior_race_references_with_complete_half_lap'], 2)
        self.assertEqual(counts['prior_race_references_with_missing_half_lap'], 1)
        self.assertEqual(counts['rider_starts_with_two_timed_prior_days'], 0)

    def test_different_result_revision_and_future_observation_cannot_train(self):
        prior = [
            predecessor('2026-11-28', 1, [10, 14, 12, 12, 12, 12, 12]),
            predecessor('2026-12-01', 1, [10, 14, 12, 12, 12, 12, 12]),
            predecessor('2026-12-02', 1, [10, 14, 12, 12, 12, 12, 12]),
        ]
        changed = deepcopy(prior)
        changed[1]['result_revision_evidence_sha256'] = 'c' * 64
        changed[2]['result_at'] = '2026-12-03T11:46:00+09:00'
        adjustments, counts = learn_rider_final_speed(source(prior), TimingReader(changed))
        self.assertEqual(adjustments, {})
        self.assertEqual(counts['prior_race_references_with_complete_half_lap'], 1)
        self.assertEqual(counts['prior_race_references_with_unverified_half_lap'], 2)

    def test_old_measurements_and_wrong_target_clock_are_excluded(self):
        old = [predecessor('2026-11-25', 1, [10, 14, 12, 12, 12, 12, 12])]
        reader = TimingReader(old)
        pair = source(old)
        self.assertEqual(learn_rider_final_speed(pair, reader)[0], {})
        self.assertEqual(reader.lookups, [])
        pair.card['inputs_as_of'] = '2026-12-03T11:46:00+09:00'
        with self.assertRaisesRegex(ValueError, 'TARGET_LINKAGE'):
            learn_rider_final_speed(pair, reader)


    def test_incremental_fit_replaces_only_reauthenticated_revisions(self):
        priors = [
            predecessor('2026-11-28', 1, [10, 14, 12, 12, 12, 12, 12]),
            predecessor('2026-12-02', 2, [11, 13, 12, 12, 12, 12, 12]),
        ]
        reader = TimingReader(priors)
        fit = update_rider_pace(source(priors), reader)
        self.assertEqual(fit.rider_final_speed_mps, learn_rider_final_speed(source(priors), reader)[0])
        retry = update_rider_pace(source(list(reversed(priors))), reader, previous=fit.state)
        self.assertEqual(retry, fit)

        fixed = deepcopy(priors)
        fixed[1]['result_at'] = '2026-12-03T11:40:00+09:00'
        fixed[1]['result_revision_evidence_sha256'] = 'c' * 64
        fixed[1]['result_source_sha256'] = 'd' * 64
        fixed[1]['result_rows'][0]['half_lap_seconds'] = 15
        refit = update_rider_pace(source(fixed), TimingReader(fixed), previous=fit.state)
        rebuilt = update_rider_pace(source(fixed), TimingReader(fixed))
        self.assertEqual(refit, rebuilt)
        self.assertNotEqual(refit.rider_final_speed_mps, fit.rider_final_speed_mps)
        self.assertNotEqual(refit.training_sha256, fit.training_sha256)
        self.assertNotEqual(refit.input_sha256, fit.input_sha256)

        # A correction with a missing half-lap removes its earlier observations.
        fixed[1]['result_at'] = '2026-12-03T11:41:00+09:00'
        fixed[1]['result_revision_evidence_sha256'] = 'e' * 64
        fixed[1]['result_source_sha256'] = 'f' * 64
        fixed[1]['result_rows'][0]['half_lap_seconds'] = None
        held = update_rider_pace(source(fixed), TimingReader(fixed), previous=refit.state)
        self.assertEqual(held.rider_final_speed_mps, {})
        self.assertEqual(held.coverage['prior_race_references_with_complete_half_lap'], 1)

    def test_fit_fails_closed_on_late_conflicting_and_rollback_evidence(self):
        older = predecessor('2026-11-28', 1, [10, 14, 12, 12, 12, 12, 12])
        recent = predecessor('2026-12-02', 2, [11, 13, 12, 12, 12, 12, 12])
        original = update_rider_pace(source([older, recent]), TimingReader([older, recent]))
        late = dict(recent, result_at=TARGET_AT, result_revision_evidence_sha256='e' * 64)
        unverified = update_rider_pace(source([older, recent]), TimingReader([older, late]),
                                      previous=original.state)
        self.assertEqual(unverified.rider_final_speed_mps, {})
        self.assertEqual(unverified.coverage['prior_race_references_with_unverified_half_lap'], 1)

        conflict = dict(recent, result_revision_evidence_sha256='f' * 64)
        ambiguous = update_rider_pace(source([older, conflict]), TimingReader([older, conflict]),
                                     previous=original.state)
        self.assertEqual(ambiguous.rider_final_speed_mps, {})
        self.assertEqual(ambiguous.coverage['prior_race_references_with_conflicting_revision'], 1)
        retry = update_rider_pace(source([older, recent]), TimingReader([older, recent]),
                                  previous=ambiguous.state)
        self.assertEqual(retry.rider_final_speed_mps, {})

        previous_card = source([older, recent])
        previous_card.card['inputs_as_of'] = '2026-12-03T11:44:00+09:00'
        previous_card.card['cutoff_at'] = '2026-12-03T11:59:00+09:00'
        previous_card.comparison_args['target']['cutoff_at'] = previous_card.card['cutoff_at']
        with self.assertRaisesRegex(ValueError, 'CLOCK'):
            update_rider_pace(previous_card, TimingReader([older, recent]), previous=original.state)

    def test_result_arrival_is_idempotent_strict_and_usable_at_next_prediction(self):
        older = predecessor('2026-11-28', 1, [10, 14, 12, 12, 12, 12, 12])
        recent = predecessor('2026-12-02', 2, [11, 13, 12, 12, 12, 12, 12])
        at = '2026-12-02T12:16:00+09:00'
        initial = advance_rider_pace(None, [older], at=recent['result_at'])
        equal = advance_rider_pace(initial, [recent], at=recent['result_at'])
        self.assertEqual(initial, equal)
        updated = advance_rider_pace(initial, [recent], at=at)
        self.assertEqual(advance_rider_pace(updated, [recent, recent], at=at), updated)
        self.assertNotEqual(updated.state_sha256, initial.state_sha256)

        new_card = source([older, recent])
        learned = update_rider_pace(new_card, TimingReader([older, recent]), previous=updated)
        rebuilt = update_rider_pace(new_card, TimingReader([older, recent]))
        self.assertEqual(learned, rebuilt)
        self.assertTrue(learned.rider_final_speed_mps)
        self.assertEqual(learned.state.state_sha256, updated.state_sha256)
        new_card.card['context'] = {'lap_m': 400}
        options = dict(seed=441, config=model.SimulationConfig(trials=128, max_trials=128),
                       include_half_lap_times=True)
        baseline = model.predict(new_card.card, new_card.history, **options)
        evolved = model.predict(new_card.card, new_card.history, **options,
                                rider_final_speed_mps=learned.rider_final_speed_mps)
        self.assertEqual(evolved['model_version'], model.RIDER_PACE_VERSION)
        self.assertEqual(evolved['training_sha256'], baseline['training_sha256'])
        self.assertNotEqual(evolved['input_sha256'], baseline['input_sha256'])
        self.assertEqual(evolved['phases']['FINAL_BACK'], baseline['phases']['FINAL_BACK'])
        self.assertLess(evolved['half_lap_times']['1']['mean_seconds'],
                        baseline['half_lap_times']['1']['mean_seconds'])

        corrected = deepcopy(recent)
        corrected['result_at'] = '2026-12-02T12:17:00+09:00'
        corrected['result_revision_evidence_sha256'] = 'c' * 64
        corrected['result_source_sha256'] = 'd' * 64
        corrected['result_rows'][0]['status'] = 'DNF'
        corrected['result_rows'][0]['rank'] = None
        revised = advance_rider_pace(updated, [corrected, recent], at='2026-12-02T12:18:00+09:00')
        self.assertNotEqual(revised.state_sha256, updated.state_sha256)
        self.assertEqual(advance_rider_pace(revised, [recent], at='2026-12-02T12:18:00+09:00'), revised)
        omitted = update_rider_pace(source([older]), TimingReader([older]), previous=revised)
        self.assertEqual(omitted.rider_final_speed_mps, {})
        expired = advance_rider_pace(revised, [], at='2026-12-10T00:00:00+09:00')
        self.assertEqual(expired.observations, ())
        with self.assertRaisesRegex(ValueError, 'UNVERIFIED'):
            advance_rider_pace(None, [dict(recent, official_result_authenticated=False)], at=at)


class RiderPacePublicationTests(unittest.TestCase):
    def test_aggregate_coverage_is_public_exact_metrics_are_bound_to_owner_ciphertext(self):
        report = {
            'schema': 'GORICAL_OFFICIAL_REPLAY_V1', 'scope': 'REPLAY_OF_AUTHENTICATED_OFFICIAL_INPUTS',
            'day': '2026-12-03', 'archive_commit': 'a' * 40, 'code_sha': 'b' * 40, 'run_id': '650',
            'replayed_inputs': 3, 'genuine_gorical_pre_cutoff_originals': 0,
            'coverage': {}, 'elapsed_seconds': 2,
            'scores': {'trifecta': {'log_loss': 1.1}},
            'official_half_lap_verification': {'mean_error_seconds': -.18},
            'rider_pace_comparison': {
                'state': 'PAIRED_RETROSPECTIVE_RESULTS', 'model_version': 'rider-pace',
                'feature_rule': 'fixture', 'coverage': {'timed_races': 1}, 'independent_future_races': 0,
                'prior_coverage_unit': 'PER_TARGET_RACE_EXPOSURES',
                'candidate_minus_current_log_loss': {'trifecta': .2},
                'timings': {'current': {'starts': 1, 'absolute_error': .7, 'signed_error': -.7},
                            'candidate': {'starts': 1, 'absolute_error': .5, 'signed_error': -.5}},
            },
        }
        for races in (1, 2):
            report['rider_pace_comparison']['coverage']['timed_races'] = races
            with self.subTest(races=races), patch('race_ai.gorical.score_privacy.seal_score_metrics',
                                                  return_value=b'ciphertext') as seal:
                public, sealed = seal_rider_pace_replay('.', report, TARGET_AT)
                self.assertEqual(sealed, b'ciphertext')
                expected_hash = digest({key: value for key, value in public.items()
                                        if key not in ('evidence_sha256', 'metrics_cipher_sha256')})
                self.assertEqual(public['evidence_sha256'], expected_hash)
                self.assertEqual(public['metrics_cipher_sha256'], sha256(sealed).hexdigest())
                seal.assert_called_once_with('.', '2026-12-03', report_ref=expected_hash,
                                             scope=RIDER_PACE_REVIEW_SCOPE, observed_at=TARGET_AT, metrics=report)
                self.assertNotIn('scores', public)
                self.assertNotIn('official_half_lap_verification', public)
                comparison = public['rider_pace_comparison']
                self.assertNotIn('timings', comparison)
                self.assertNotIn('candidate_minus_current_log_loss', comparison)
                self.assertEqual(comparison['timed_starts'], 1)
                self.assertEqual(comparison.get('half_lap_mae_direction'), 'LOWER' if races == 2 else None)
                self.assertEqual(comparison.get('trifecta_log_loss_direction'), 'HIGHER' if races == 2 else None)


if __name__ == '__main__':
    unittest.main()
