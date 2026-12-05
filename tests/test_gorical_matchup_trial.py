from copy import deepcopy
from datetime import datetime, timedelta
import unittest

from race_ai.gorical import matchup_trial as matchup, model
from race_ai.gorical.freeze import _check_forecast
from race_ai.gorical.official import OfficialInputs, official_history_record, official_race
from race_ai.gorical.replay import seed_for
from research.chatgpt_dt_r1 import official_inputs
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.policy import digest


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


def source(rows):
    target = official_row(TARGET_DAY, 11, [f'{car:06}' for car in range(1, 8)])
    target['source_proof'] = {'origin_receipt_sha256': '8' * 64}
    card = official_race(target, TARGET_AT)
    snapshot = digest(sorted(rows, key=lambda row: (row['day'], row['race_id'])))

    def verifier(packet):
        if digest(packet['history_records']) != snapshot:
            raise ValueError('TEST_HISTORY_CHANGED')
        return dict(verified=True, independent=True, verifier='test', payload_sha256=digest(packet),
                    receipt_sha256='e' * 64)

    rows = deepcopy(rows)
    history = [row for raw in rows if (row := official_history_record(raw, TARGET_AT)) is not None]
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

    def test_one_day_or_different_opponents_keep_champion_forecast(self):
        copy = official_row('2026-11-30', 2, ['000001', '000002', '000108'], [1, 2, 3])
        other = official_row('2026-12-02', 2, ['000001', '000101', '000108'], [1, 3, 2])
        for rows in ([], [self.old, copy], [self.old, other]):
            inputs = source(rows)
            self.assertEqual(forecast(inputs, True), forecast(inputs, False))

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
