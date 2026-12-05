from copy import deepcopy
from datetime import datetime, timedelta
import unittest
from unittest.mock import patch

from race_ai.gorical import freeze, matchup_trial as matchup, model
from race_ai.gorical.freeze import _check_forecast
from race_ai.gorical.official import OfficialInputs, official_history_record, official_race
from race_ai.gorical.replay import seed_for
from research.chatgpt_dt_r1 import official_inputs
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.policy import clock, digest


TARGET_DAY = '2026-12-03'
TARGET_AT = '2026-12-03T11:45:00+09:00'
TARGET_CUTOFF = '2026-12-03T12:00:00+09:00'
CONFIG = model.SimulationConfig(trials=160, max_trials=160)


def official_row(day, index, roster, finish=None):
    cutoff = f'{day}T12:00:00+09:00'
    row = dict(race_id=f'{day.replace("-", "")}86{index:02}', day=day, venue_code='86',
               cutoff_at=cutoff, available_at=f'{day}T10:00:00+09:00',
               source_verified_at=f'{day}T10:01:00+09:00', source_available_at_verified=True,
               pre_cutoff_authenticated=True, source_admission_status='ADMITTED',
               source_attestation_sha256='a' * 64, source_original_evidence_sha256='b' * 64,
               riders=[dict(car=car, official_registration_id=reg, competition_points=90,
                            identity_status='OFFICIAL_REGISTRATION_SOURCE_BOUND', identity_usable=True,
                            identity_key=digest({'namespace': official_inputs.IDENTITY_NAMESPACE,
                                                 'registration': reg}))
                       for car, reg in enumerate(roster, 1)])
    if finish:
        row.update(result_admission_status='ADMITTED', official_result_authenticated=True,
                   result_source_sha256='c' * 64, result_revision_evidence_sha256='d' * 64,
                   result_source_observed_at=f'{day}T12:14:00+09:00', result_at=f'{day}T12:15:00+09:00',
                   result_rows=[dict(car=car, rank=rank, status='FINISHED')
                                for rank, car in enumerate(finish, 1)])
    row['input_sha256'] = input_digest(row)
    return row


def source(rows, *, at=TARGET_AT):
    target = official_row(TARGET_DAY, 11, [f'{car:06}' for car in range(1, 8)])
    target['source_proof'] = {'origin_receipt_sha256': '8' * 64}
    card = official_race(target, at)
    snapshot = digest(sorted(rows, key=lambda row: (row['day'], row['race_id'])))

    def verifier(packet):
        if digest(packet['history_records']) != snapshot:
            raise ValueError('TEST_HISTORY_CHANGED')
        return dict(verified=True, independent=True, verifier='test', payload_sha256=digest(packet),
                    receipt_sha256='e' * 64)

    rows = deepcopy(rows)
    history = [row for raw in rows if (row := official_history_record(raw, at)) is not None]
    args = dict(target=target, history_args=dict(history_records=rows, history_verifier=verifier))
    proof = dict(history_snapshot_sha256=snapshot, history_receipt_sha256='e' * 64 if rows else None,
                 normalized_card_sha256=target['input_sha256'], official_origin_sha256='8' * 64,
                 source_attestation_sha256=target['source_attestation_sha256'])
    return OfficialInputs(card, history, args, proof)


def forecast(inputs, challenger):
    seed = seed_for(inputs.card['race_id'])
    if challenger:
        result = matchup.predict_matchup_challenger(inputs, seed=seed, config=CONFIG)
    else:
        result = model.predict(inputs.card, inputs.history, seed=seed, config=CONFIG)
    result['simulation'].pop('elapsed_seconds')
    return result


class MatchupTrialTests(unittest.TestCase):
    def setUp(self):
        # Registered riders 1 and 2 drew different cars in both prior races.
        self.old = official_row('2026-11-30', 1, ['000002', '000101', '000001'], [3, 2, 1])
        self.recent = official_row('2026-12-02', 1, ['000102', '000001', '000002'], [2, 1, 3])

    def prospective(self, *, schema=freeze.SCHEMA, rows=None):
        at = '2026-12-03T11:35:00+09:00'
        inputs = source([self.old, self.recent] if rows is None else rows, at=at)
        race = inputs.card['race_id']
        original_meta = dict(race_id=race, cutoff_at=TARGET_CUTOFF, evidence_sha256='d' * 64)
        inputs.comparison_args['original_meta'] = original_meta
        prediction = model.predict(inputs.card, inputs.history, seed=seed_for(race))
        payload = dict(schema=schema, scope=freeze.SHADOW, stage=freeze.STAGE, day_jst=TARGET_DAY, race_id=race,
                       slot_sha256=freeze._slot(TARGET_DAY, race), archive_commit='1' * 40, code_commit='2' * 40,
                       source_record_sha256=digest(original_meta), cutoff_at=TARGET_CUTOFF, input_at=at,
                       source_read_at='2026-12-03T11:36:00+09:00', seal_started_at='2026-12-03T11:37:00+09:00',
                       forecast_sha256=digest(prediction), forecast=prediction, safe_report=freeze._safe_report(TARGET_DAY))
        if schema == freeze.SCHEMA:
            payload['ticket_selection'] = freeze.make_selection(prediction)
        return payload, inputs

    def build(self, payload, inputs, **changes):
        flags = dict(source_archive_commit='1' * 40, prediction_at='2026-12-03T11:38:00+09:00')
        return matchup.build_prospective_matchup_trial(payload, inputs, **(flags | changes))

    def test_supported_prospective_trial_reproduces_one_private_arm_against_exact_saved_champion(self):
        for schema in (freeze.LEGACY_SCHEMA, freeze.SCHEMA):
            payload, inputs = self.prospective(schema=schema)
            original = deepcopy(payload)
            with patch.object(model, 'predict', wraps=model.predict) as simulate:
                trial = self.build(payload, inputs)
                simulate.assert_called_once()
                self.assertIsNotNone(simulate.call_args.kwargs['_matchup_evidence'])
            self.assertEqual(self.build(payload, inputs), trial)
            self.assertEqual(payload, original)
            self.assertEqual(trial['champion_forecast_sha256'], payload['forecast_sha256'])
            self.assertEqual(trial['source_record_sha256'], digest(inputs.comparison_args['original_meta']))
            self.assertEqual(trial['training_sha256'], payload['forecast']['training_sha256'])
            self.assertEqual(trial['prediction_at'], clock('2026-12-03T11:38:00+09:00').isoformat())
            self.assertEqual(trial['trial_sha256'],
                             digest({key: value for key, value in trial.items() if key != 'trial_sha256'}))
            self.assertNotEqual(trial['candidate']['trifecta'], payload['forecast']['trifecta'])
            self.assertAlmostEqual(sum(trial['candidate']['trifecta'].values()), 1)
            self.assertNotIn('elapsed_seconds', repr(trial))
            with self.assertRaisesRegex(ValueError, 'TARGET_BINDING'):
                matchup.predict_matchup_challenger(inputs, seed=payload['forecast']['seed'])

    def test_prospective_insufficient_or_mixed_evidence_is_not_labelled_a_candidate(self):
        payload, inputs = self.prospective(rows=[self.old])
        with patch.object(model, 'predict') as simulate:
            self.assertIsNone(self.build(payload, inputs))
            simulate.assert_not_called()
        for changes in (dict(prediction_at='2026-12-03T11:46:00+09:00'),
                        dict(prediction_at='2026-12-03T11:36:59+09:00'), dict(source_archive_commit='3' * 40)):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, 'PROSPECTIVE_MATCHUP_INVALID'):
                self.build(payload, inputs, **changes)

        payload, inputs = self.prospective()
        for field, replacement in (('input_at', '2026-12-03T11:36:00+09:00'),
                                   ('source_record_sha256', '3' * 64), ('forecast_sha256', '4' * 64)):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'PROSPECTIVE_MATCHUP_INVALID'):
                self.build(dict(payload, **{field: replacement}), inputs)
        for field, replacement in (('training_sha256', '4' * 64), ('input_sha256', '4' * 64),
                                   ('config', dict(payload['forecast']['config'], trials=999)), ('seed', 7),
                                   ('simulation', dict(payload['forecast']['simulation'], trials=1_001))):
            changed = dict(payload['forecast'], **{field: replacement})
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'PROSPECTIVE_MATCHUP_INVALID'):
                self.build(dict(payload, forecast=changed, forecast_sha256=digest(changed)), inputs)
        with self.assertRaisesRegex(ValueError, 'PROSPECTIVE_MATCHUP_INVALID'):
            self.build(dict(payload, ticket_selection=None), inputs)

        late_history = dict(self.recent, source_verified_at='2026-12-02T11:46:00+09:00')
        payload, inputs = self.prospective(rows=[self.old, late_history])
        with self.assertRaisesRegex(ValueError, 'PROSPECTIVE_MATCHUP_INVALID'):
            self.build(payload, inputs)

    def test_prospective_pair_evidence_without_a_net_adjustment_does_not_simulate(self):
        payload, inputs = self.prospective()
        with (patch.object(model, 'predict') as simulate,
              patch.object(matchup, '_matchup_adjustments', return_value={}) as check):
            self.assertIsNone(self.build(payload, inputs))
        check.assert_called_once()
        simulate.assert_not_called()

    def test_one_day_or_different_opponents_keep_champion_forecast(self):
        copy = official_row('2026-11-30', 2, ['000001', '000002', '000108'], [1, 2, 3])
        other = official_row('2026-12-02', 2, ['000001', '000101', '000108'], [1, 3, 2])
        for rows in ([], [self.old, copy], [self.old, other]):
            inputs = source(rows)
            self.assertEqual(forecast(inputs, True), forecast(inputs, False))

    @staticmethod
    def common_opponent_history():
        # A beats the common opponent. The same opponent beats B.
        return [
            *(official_row(day, 3, ['000001', '000101', '000121'], [1, 2, 3])
              for day in ('2026-11-27', '2026-11-28')),
            *(official_row(day, 4, ['000102', '000101', '000002'], [2, 3, 1])
              for day in ('2026-11-30', '2026-12-02')),
        ]

    def common_opponent_forecast(self, rows, config=CONFIG):
        inputs = source(rows)
        candidate = matchup.predict_matchup_challenger(
            inputs, seed=seed_for(inputs.card['race_id']), config=config, common_opponents=True)
        candidate['simulation'].pop('elapsed_seconds')
        return candidate

    def test_indirect_approach_changes_the_simulation_only_through_supported_target_pairs(self):
        rows = self.common_opponent_history()
        inputs = source(rows)
        seed = seed_for(inputs.card['race_id'])
        config = model.SimulationConfig()
        base = model.predict(inputs.card, inputs.history, seed=seed, config=config)
        self.assertEqual(forecast(inputs, True), forecast(inputs, False))
        candidate = self.common_opponent_forecast(rows, config)
        self.assertEqual(candidate, self.common_opponent_forecast(rows[::-1], config))
        self.assertEqual(candidate['model_version'], matchup.COMMON_OPPONENT_VERSION)
        self.assertEqual(candidate['coverage']['matchup_supported_pairs'], 1)
        self.assertEqual(candidate['coverage']['matchup_common_opponent_links'], 1)
        self.assertEqual(candidate['training_sha256'], base['training_sha256'])
        self.assertEqual(candidate['seed'], base['seed'])
        self.assertNotEqual(candidate['trifecta'], base['trifecta'])
        offsets = {car: state['baseline'] - base['rider_state'][car]['baseline']
                   for car, state in candidate['rider_state'].items()}
        self.assertGreater(offsets['1'], 0)
        self.assertLess(offsets['2'], 0)
        self.assertAlmostEqual(sum(offsets.values()), 0)
        self.assertTrue(all(delta == 0 for car, delta in offsets.items() if car not in ('1', '2')))

    def test_common_opponent_keeps_directly_supported_and_weak_pairs_out_of_the_research_arm(self):
        rows = self.common_opponent_history()
        duplicate_date = official_row('2026-12-02', 5, ['000002', '000101', '000102'], [2, 1, 3])
        for examples in ([*rows[:2], rows[-1], duplicate_date], rows + [self.old, self.recent]):
            self.assertEqual(self.common_opponent_forecast(examples), forecast(source(examples), False))

    def test_common_opponent_does_not_use_a_result_available_at_the_cutoff_clock(self):
        rows = self.common_opponent_history()
        rows[-1]['result_at'] = TARGET_AT
        self.assertEqual(self.common_opponent_forecast(rows), forecast(source(rows), False))

    def test_shrunk_pair_effect_changes_matchup_only_and_three_ticket_law(self):
        inputs = source([self.old, self.recent])
        base, candidate = (forecast(inputs, arm) for arm in (False, True))
        self.assertEqual(candidate, forecast(source([self.recent, self.old]), True))
        self.assertEqual(candidate['model_version'], matchup.MATCHUP_VERSION)
        self.assertEqual(candidate['coverage']['matchup_supported_pairs'], 1)
        self.assertEqual(candidate['coverage']['matchup_supported_pair_days'], 2)
        self.assertEqual(base['training_sha256'], candidate['training_sha256'])
        self.assertNotEqual(base['input_sha256'], candidate['input_sha256'])
        offsets = {car: state['baseline'] - base['rider_state'][car]['baseline']
                   for car, state in candidate['rider_state'].items()}
        self.assertGreater(offsets['1'], 0)
        self.assertLess(offsets['2'], 0)
        self.assertAlmostEqual(sum(offsets.values()), 0)
        self.assertTrue(all(abs(delta) <= .12 for delta in offsets.values()))
        self.assertTrue(all(delta == 0 for car, delta in offsets.items() if car not in '12'))
        self.assertNotEqual(base['phases']['FOURTH_CORNER']['simulated_means'],
                            candidate['phases']['FOURTH_CORNER']['simulated_means'])
        self.assertNotEqual(base['trifecta'], candidate['trifecta'])
        self.assertAlmostEqual(sum(candidate['trifecta'].values()), 1.0)
        cutoff = datetime.fromisoformat(TARGET_CUTOFF)
        with self.assertRaisesRegex(ValueError, 'FORECAST_IDENTITY'):
            _check_forecast(candidate, race_id=inputs.card['race_id'], cutoff=cutoff, at=cutoff-timedelta(minutes=15))

    def test_corrected_and_tampered_evidence_cannot_reuse_same_matchup_law(self):
        valid = source([self.old, self.recent])
        candidate = forecast(valid, True)
        revised = deepcopy(self.recent)
        revised['result_revision_evidence_sha256'] = '9' * 64
        same_order = forecast(source([self.old, revised]), True)
        self.assertEqual(same_order['trifecta'], candidate['trifecta'])
        self.assertNotEqual(same_order['input_sha256'], candidate['input_sha256'])
        revised['result_rows'][0]['rank'], revised['result_rows'][2]['rank'] = 3, 1
        revised['result_source_sha256'] = '7' * 64
        self.assertNotEqual(forecast(source([self.old, revised]), True)['input_sha256'], candidate['input_sha256'])
        tampered = deepcopy(valid)
        tampered.comparison_args['history_args']['history_records'][1] = revised
        with self.assertRaises(ValueError):
            forecast(tampered, True)
        with self.assertRaises(ValueError):
            forecast(source([self.old, self.recent, revised]), True)
        source_late = dict(revised, source_verified_at='2026-12-02T11:46:00+09:00')
        with self.assertRaisesRegex(ValueError, 'HISTORY_SOURCE'):
            forecast(source([self.old, source_late]), True)
        late = dict(revised, result_at=TARGET_AT)
        late_source = source([self.old, late])
        self.assertEqual(forecast(late_source, True), forecast(late_source, False))
        future = dict(revised, result_at='2026-12-03T11:46:00+09:00')
        with self.assertRaises(ValueError):
            forecast(source([self.old, future]), True)

    def test_changed_active_card_and_hybrid_simulation_are_withheld(self):
        valid = source([self.old, self.recent])
        with self.assertRaisesRegex(ValueError, 'FIXED_UNPERTURBED'):
            matchup.predict_matchup_challenger(valid, seed=123,
                                               config=model.SimulationConfig(trials=160, form_weight=.9))
        valid.card['scratches'] = [2]
        with self.assertRaisesRegex(ValueError, 'TARGET_BINDING'):
            forecast(valid, True)


if __name__ == '__main__':
    unittest.main()
