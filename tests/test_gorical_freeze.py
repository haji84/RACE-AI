from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai.gorical import freeze
from race_ai.gorical.model import SimulationConfig, predict
from race_ai.keirin_official_run_history import storage
from tests.test_gorical_model import card
from tests.test_gorical_pace_trial import REGISTERED


DAY = '2026-10-08'
RACE = '202610080101'
COMMIT = 'a' * 40
CODE = 'b' * 40
START = datetime(2026, 10, 8, 1, tzinfo=timezone.utc)
CUTOFF = START + timedelta(minutes=20)


def matched_source_proof():
    return dict(normalized_card_sha256='a' * 64, source_attestation_sha256='b' * 64,
                official_origin_sha256='d' * 64,
                history_snapshot_sha256='c' * 64, history_receipt_sha256=None, history_races=0)


def matched_arms(forecast):
    fields = dict(model_id='fixture-dt-r1', model_sha256='1' * 64, model_file_sha256='2' * 64,
                  feature_input_sha256='3' * 64)
    return {'dt_r1': dict(fields, trifecta=forecast['trifecta'], exacta=forecast['exacta'])}


class GoricalFreezeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption())
        cls.public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                                   serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.pin = sha256(key.public_key().public_bytes(serialization.Encoding.DER,
                                                      serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()

    def setUp(self):
        key_pin = patch.object(storage, 'PINNED_OWNER_SPKI_SHA256', self.pin)
        key_pin.start()
        self.addCleanup(key_pin.stop)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve() / 'shadow'
        self.store = SimpleNamespace(day=DAY, head=COMMIT, index={
            'originals': {RACE: {'race_id': RACE, 'cutoff_at': CUTOFF.isoformat(), 'evidence_sha256': '1' * 64}}
        })

    def source(self, race_id, at):
        return freeze.OfficialInputs(dict(card(), race_id=race_id, cutoff_at=CUTOFF.isoformat(), inputs_as_of=at), [])

    def freeze_day(self, *, now=lambda: START, source=None, compare=None, config=None, count=1,
                   predictor=predict, **options):
        return freeze._freeze_day(store=self.store, code_commit=CODE, output_dir=self.folder,
                                  load_source=source or self.source, private_pem=self.private,
                                  owner_public_pem=self.public, count=count, predict=predictor,
                                  config=config or SimulationConfig(trials=16, max_trials=16), now=now,
                                  compare=compare, **options)

    def test_same_simulation_seals_private_lap_timings_without_changing_forecast(self):
        config = SimulationConfig(trials=16, max_trials=16)
        report = self.freeze_day(config=config)
        self.assertEqual(report['coverage'].get('baseline_half_lap_saved'), 1)
        self.assertEqual(report['coverage'].get('baseline_final_lap_saved'), 1)
        self.assertEqual(report['coverage'].get('baseline_early_half_lap_saved'), 1)
        path, = self.folder.iterdir()
        raw = path.read_bytes()
        payload = freeze.codec.decrypt_evidence(raw, self.private)
        self.assertEqual(payload['baseline_half_lap_times'].keys(), payload['forecast']['marginals'].keys())
        self.assertEqual(payload['baseline_final_lap_times'].keys(), payload['forecast']['marginals'].keys())
        inputs = self.source(RACE, START.isoformat())
        reference = predict(inputs.card, inputs.history, seed=freeze.seed_for(RACE), config=config)
        self.assertEqual(payload['forecast_sha256'], freeze.digest(payload['forecast']))
        for forecast in (reference, payload['forecast']):
            del forecast['simulation']['elapsed_seconds']
        self.assertEqual(payload['forecast'], reference)
        read = freeze.validate_shadow_cipher(raw, private_pem=self.private, expected_cipher_sha256=sha256(raw).hexdigest(),
                                             independent_at=START + timedelta(minutes=1))
        self.assertIs(read['baseline_half_lap_read'], True)
        self.assertIs(read['baseline_final_lap_read'], True)
        self.assertIs(read['baseline_early_half_lap_read'], True)
        self.assertNotIn('baseline_early_half_lap_times', payload['forecast'])
        self.assertNotIn('baseline_early_half_lap_times', read)
        self.assertEqual(freeze.checked_baseline_early_half_lap_times(payload).keys(),
                         payload['forecast']['marginals'].keys())
        self.assertNotIn('baseline_half_lap_times', read)
        self.assertNotIn('baseline_final_lap_times', read)

    def test_variable_selection_is_recomputed_on_independent_cipher_readback(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        raw = path.read_bytes()
        payload = freeze.codec.decrypt_evidence(raw, self.private)
        expected = freeze.make_selection(payload['forecast'])
        self.assertEqual(payload['ticket_selection'], expected)

        def read(cipher):
            return freeze.validate_shadow_cipher(
                cipher, private_pem=self.private, expected_cipher_sha256=sha256(cipher).hexdigest(),
                independent_at=START + timedelta(minutes=1))

        self.assertTrue(read(raw)['ticket_selection_read'])
        self.assertNotIn('ticket_selection', read(raw))
        for bad in (None, dict(expected, tickets=['1-2-9'])):
            if bad is None:
                payload.pop('ticket_selection')
            else:
                payload['ticket_selection'] = bad
            tampered = freeze.codec.seal_evidence(payload, self.public, DAY, payload['seal_started_at'])
            with self.assertRaisesRegex(ValueError, 'TICKET_SELECTION'):
                read(tampered)

        payload['schema'] = freeze.LEGACY_SCHEMA
        payload.pop('ticket_selection')
        legacy = freeze.codec.seal_evidence(payload, self.public, DAY, payload['seal_started_at'])
        self.assertNotIn('ticket_selection_read', read(legacy))

    def test_fixed_selection_rejects_a_trial_count_above_the_frozen_config(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        payload['forecast']['simulation']['trials'] = 100_000
        payload['forecast_sha256'] = freeze.digest(payload['forecast'])
        payload['ticket_selection'] = freeze.make_selection(payload['forecast'])
        raw = freeze.codec.seal_evidence(payload, self.public, DAY, payload['seal_started_at'])
        with self.assertRaisesRegex(ValueError, 'TICKET_SELECTION_TRIAL_COUNT'):
            freeze.validate_shadow_cipher(
                raw, private_pem=self.private, expected_cipher_sha256=sha256(raw).hexdigest(),
                independent_at=START + timedelta(minutes=1))

    def test_near_deadline_keeps_baseline_forecast_and_half_lap_without_full_lap(self):
        report = self.freeze_day(now=lambda: CUTOFF - freeze.T15 - timedelta(seconds=15))
        self.assertEqual(report['new_ciphertexts'], 1)
        self.assertEqual(report['coverage'].get('baseline_final_lap_deadline_reserve'), 1)
        self.assertEqual(report['coverage'].get('baseline_half_lap_saved'), 1)
        self.assertNotIn('baseline_final_lap_saved', report['coverage'])
        self.assertFalse(any(key.startswith('baseline_early_half_lap_') for key in report['coverage']))

    def test_first_home_trial_uses_the_programmed_crossing_and_survives_independent_readback(self):
        def source(race, at):
            base = self.source(race, at)
            base.card['context'].update(lap_m=400, straight_m=55)
            return freeze.OfficialInputs(
                base.card, base.history,
                {'original_meta': self.store.index['originals'][RACE], 'target': {'source_sha256': '5' * 64}},
                matched_source_proof(),
            )

        with patch.object(freeze, '_official_programmed_distance', return_value=(2025, 5)) as distance:
            report = self.freeze_day(source=source, config=SimulationConfig(), collect_first_home_trial=True)
        distance.assert_called_once()
        self.assertEqual(report['coverage'].get('first_home_trial_saved'), 1)
        path, = self.folder.iterdir()
        raw = path.read_bytes()
        payload = freeze.codec.decrypt_evidence(raw, self.private)
        candidate = payload['first_home_trial']
        self.assertEqual(candidate['checkpoint'], 'FIRST_HOME_CROSSING')
        self.assertEqual(candidate['distance_to_crossing_m'], 425.0)
        self.assertEqual(candidate['source_record_sha256'], payload['source_record_sha256'])
        self.assertEqual(candidate['distance_source_sha256'], '5' * 64)
        self.assertEqual(candidate['baseline_forecast_sha256'], payload['forecast_sha256'])
        self.assertNotIn('programmed_distance', payload['forecast']['config'])
        self.assertNotEqual(candidate['leader'], payload['forecast']['phases']['INITIAL']['leader'])
        def validate(cipher, **options):
            return freeze.validate_shadow_cipher(cipher, private_pem=self.private,
                expected_cipher_sha256=sha256(cipher).hexdigest(), independent_at=START + timedelta(minutes=1),
                **options)

        from race_ai.gorical.first_home_trial import _source_binding

        training = payload['forecast']['training_sha256']
        expected = _source_binding(source(RACE, START.isoformat()), (2025, 5), training)
        load = Mock(return_value=expected)
        pending = validate(raw)
        self.assertTrue(pending['first_home_trial_pending'])
        self.assertNotIn('first_home_trial_sha256', pending)
        read = validate(raw, load_first_home_source=load)
        self.assertEqual(read['first_home_trial_sha256'], candidate['trial_sha256'])
        load.assert_called_once_with(COMMIT, RACE, START.isoformat(), training)
        self.assertNotIn('first_home_trial', read)

        for changes in (
                {'source_record_sha256': 'f' * 64},
                {'distance_source_sha256': 'e' * 64, 'official_origin_sha256': '6' * 64,
                 'input_sha256': 'c' * 64, 'programmed_distance': dict(distance_m=2050, laps=5),
                 'distance_to_crossing_m': 450.0},
                {'geometry': dict(lap_m=400, straight_m=54)}):
            with self.subTest(changes=changes):
                bad = candidate | changes
                bad['trial_sha256'] = freeze.digest({key: value for key, value in bad.items() if key != 'trial_sha256'})
                changed = freeze.codec.seal_evidence(payload | {'first_home_trial': bad}, self.public, DAY,
                                                     payload['seal_started_at'])
                read = validate(changed, load_first_home_source=load)
                self.assertTrue(read['first_home_trial_held'])
                self.assertTrue(read['baseline_final_lap_read'])
                self.assertNotIn('first_home_trial_sha256', read)

    def test_first_home_trial_does_not_use_the_primary_sealing_reserve(self):
        with patch.object(freeze, '_official_programmed_distance') as distance:
            report = self.freeze_day(config=SimulationConfig(), collect_first_home_trial=True,
                now=lambda: CUTOFF - freeze.T15 - timedelta(seconds=45))
        distance.assert_not_called()
        self.assertEqual(report['coverage'].get('first_home_trial_outside_compute_reserve'), 1)
        self.assertEqual(report['new_ciphertexts'], 1)

    def test_supplement_only_loads_authorized_slots_with_enough_readback_time(self):
        other = RACE[:-2] + '02'
        self.store.index['originals'][other] = dict(self.store.index['originals'][RACE], race_id=other)
        source = Mock(side_effect=self.source)
        slots = (freeze._slot(DAY, RACE),)
        reserve = timedelta(minutes=6)
        held = self.freeze_day(source=source, eligible_slots=slots, readback_reserve=reserve, count=2)
        self.assertEqual(held['new_ciphertexts'], 0)
        source.assert_not_called()
        saved = self.freeze_day(now=lambda: START - timedelta(minutes=2), source=source,
                                eligible_slots=slots, readback_reserve=reserve, count=2)
        self.assertEqual(saved['new_ciphertexts'], 1)
        source.assert_called_once()
        self.assertEqual(source.call_args.args[0], RACE)

    def test_missing_early_telemetry_never_retries_or_drops_other_timings(self):
        def omit_early(*args, **kwargs):
            result = predict(*args, **kwargs)
            result.pop('early_half_lap_times', None)
            return result

        predictor = Mock(side_effect=omit_early)
        report = self.freeze_day(predictor=predictor)
        self.assertEqual(predictor.call_count, 1)
        self.assertIs(predictor.call_args.kwargs['allow_missing_early_half_lap_times'], True)
        self.assertEqual(report['new_ciphertexts'], 1)
        self.assertEqual(report['coverage'].get('baseline_half_lap_saved'), 1)
        self.assertEqual(report['coverage'].get('baseline_final_lap_saved'), 1)
        self.assertEqual(report['coverage'].get('baseline_early_half_lap_held'), 1)
        self.assertNotIn('baseline_early_half_lap_saved', report['coverage'])

    def test_invalid_early_clock_leaves_original_and_both_prior_timings_readable(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        original = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        original['baseline_early_half_lap_times']['1']['mean_seconds'] += .01

        def validate(payload, *, independent=True):
            cipher = freeze.codec.seal_evidence(payload, self.public, DAY, payload['seal_started_at'])
            return freeze.validate_shadow_cipher(
                cipher, private_pem=self.private, expected_cipher_sha256=sha256(cipher).hexdigest(),
                independent_at=START + timedelta(minutes=1) if independent else None)

        verified = validate(original)
        self.assertIs(verified['baseline_early_half_lap_held'], True)
        self.assertNotIn('baseline_early_half_lap_read', verified)
        self.assertIs(verified['baseline_half_lap_read'], True)
        self.assertIs(verified['baseline_final_lap_read'], True)
        self.assertNotIn('baseline_early_half_lap_held', validate(original, independent=False))
        del original['baseline_early_half_lap_times']
        legacy = validate(original)
        self.assertFalse(any(key.startswith('baseline_early_half_lap_') for key in legacy))

    def test_malformed_optional_final_lap_is_held_without_holding_the_original(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        original = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        original['baseline_final_lap_times']['1']['mean_seconds'] = .25
        cipher = freeze.codec.seal_evidence(original, self.public, DAY, original['seal_started_at'])
        result = freeze.validate_shadow_cipher(cipher, private_pem=self.private,
            expected_cipher_sha256=sha256(cipher).hexdigest(), independent_at=START + timedelta(minutes=1))
        self.assertIs(result['baseline_half_lap_read'], True)
        self.assertIs(result['baseline_final_lap_held'], True)
        self.assertNotIn('baseline_final_lap_read', result)

    def test_missing_geometry_and_malformed_optional_timing_leave_primary_cipher_readable(self):
        def no_geometry(race_id, at):
            source = self.source(race_id, at)
            del source.card['context']['lap_m']
            return source

        report = self.freeze_day(source=no_geometry)
        self.assertNotIn('baseline_half_lap_saved', report['coverage'])
        path, = self.folder.iterdir()
        raw = path.read_bytes()
        original = freeze.codec.decrypt_evidence(raw, self.private)
        self.assertNotIn('baseline_half_lap_times', original)
        untouched = freeze.validate_shadow_cipher(
            raw, private_pem=self.private, expected_cipher_sha256=sha256(raw).hexdigest(), independent_at=START)
        self.assertNotIn('baseline_half_lap_read', untouched)
        malformed = dict(original, baseline_half_lap_times={'1': {
            'mean_seconds': 11, 'p10_seconds': 12, 'p90_seconds': 10}})
        cipher = freeze.codec.seal_evidence(malformed, self.public, DAY, original['seal_started_at'])
        held = freeze.validate_shadow_cipher(
            cipher, private_pem=self.private, expected_cipher_sha256=sha256(cipher).hexdigest(), independent_at=START)
        self.assertEqual(held['slot_sha256'], untouched['slot_sha256'])
        self.assertIs(held.get('baseline_half_lap_held'), True)
        self.assertNotIn('baseline_half_lap_read', held)

    def test_optional_half_lap_crossing_failure_still_seals_primary_forecast(self):
        def predictor(race, history, *, include_half_lap_times=False, **settings):
            if include_half_lap_times:
                raise ValueError('GORICAL_HALF_LAP_CROSSING_UNAVAILABLE')
            return predict(race, history, **settings)

        report = self.freeze_day(predictor=predictor)
        self.assertEqual(report['coverage'].get('baseline_half_lap_held'), 1)
        self.assertEqual(report['new_ciphertexts'], 1)
        path, = self.folder.iterdir()
        payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        self.assertNotIn('baseline_half_lap_times', payload)

    def test_registered_ordered_candidate_is_committed_and_read_independently(self):
        day, race_id = '2026-12-03', '202612030101'
        at = START.replace(month=12, day=3)
        cutoff = at + timedelta(minutes=20)
        self.store.day = day
        self.store.index['originals'] = {race_id: dict(
            race_id=race_id, cutoff_at=cutoff.isoformat(), evidence_sha256='1' * 64)}

        def source(race_id, when):
            return freeze.OfficialInputs(dict(card(), race_id=race_id, cutoff_at=cutoff.isoformat(),
                                              inputs_as_of=when), [])

        report = self.freeze_day(now=lambda: at, source=source, config=SimulationConfig())
        self.assertEqual(report['coverage']['ordered_mc_calibration_saved'], 1)
        path, = self.folder.iterdir()
        raw = path.read_bytes()
        payload = freeze.codec.decrypt_evidence(raw, self.private)
        trial = payload['ordered_mc_calibration_trial']
        self.assertEqual(payload['forecast_sha256'], trial['forecast_sha256'])
        proof = freeze.validate_shadow_cipher(raw, private_pem=self.private, expected_cipher_sha256=sha256(raw).hexdigest(),
                                              independent_at=at + timedelta(minutes=4), verify_ordered_mc_calibration=True)
        self.assertEqual(proof['ordered_mc_calibration_sha256'], trial['trial_sha256'])
        self.assertNotIn('candidate_score_input_sha256', proof)
        trial['trial_sha256'] = 'a' * 64
        invalid = freeze.codec.seal_evidence(payload, self.public, day, payload['seal_started_at'])
        held = freeze.validate_shadow_cipher(invalid, private_pem=self.private,
                                            expected_cipher_sha256=sha256(invalid).hexdigest(), independent_at=at,
                                            verify_ordered_mc_calibration=True)
        self.assertEqual(held['slot_sha256'], proof['slot_sha256'])
        self.assertTrue(held['ordered_mc_calibration_held'])
        self.assertNotIn('ordered_mc_calibration_sha256', held)

    def test_adaptive_p1_readback_checks_the_trial_budget_and_precision_verdict(self):
        report = self.freeze_day(config=SimulationConfig(max_trials=16_000, tolerance=.01))
        self.assertEqual(report['new_ciphertexts'], 1)
        path, = self.folder.iterdir()
        raw = path.read_bytes()
        verified = freeze.validate_shadow_cipher(
            raw, private_pem=self.private, expected_cipher_sha256=sha256(raw).hexdigest(),
            independent_at=START + timedelta(minutes=3))
        self.assertTrue(verified['model_version'].endswith('-adaptive-p1-v1'))
        adaptive = verified['adaptive_monte_carlo']
        self.assertIn(adaptive['trials'], (2000, 4000, 8000, 16000))
        self.assertIs(type(adaptive['precision_target_met']), bool)
        self.assertGreater(adaptive['simulation_seconds'], 0)

        payload = freeze.codec.decrypt_evidence(raw, self.private)
        self.assertEqual(payload['forecast']['config'], {
            'trials': 1000, 'max_trials': 16000, 'tolerance': .01, 'recency_days': 21.0,
            'baseline_days': 365.0, 'shrinkage': 8.0, 'draft_strength': .19,
            'travel_weight': 1.0, 'form_weight': 1.0,
        })
        payload['forecast']['config']['form_estimator'] = 'mean_reverting'
        with self.assertRaisesRegex(ValueError, 'ADAPTIVE_MONTE_CARLO_CONFIG'):
            freeze._adaptive_monte_carlo(payload['forecast'])
        del payload['forecast']['config']['form_estimator']
        payload['forecast']['simulation']['trials'] = 2345
        payload['forecast_sha256'] = freeze.digest(payload['forecast'])
        tampered = freeze.codec.seal_evidence(payload, self.public, DAY, payload['seal_started_at'])
        with self.assertRaisesRegex(ValueError, 'ADAPTIVE_MONTE_CARLO'):
            freeze.validate_shadow_cipher(
                tampered, private_pem=self.private, expected_cipher_sha256=sha256(tampered).hexdigest())

    def test_research_form_estimator_cannot_be_sealed_as_primary_p1(self):
        config = SimulationConfig(trials=16, max_trials=16, form_estimator='mean_reverting')
        with self.assertRaisesRegex(ValueError, 'RESEARCH_FORM_NOT_ADMITTED_FOR_P1'):
            self.freeze_day(config=config)
        self.assertFalse(list(self.folder.iterdir()))

    def test_research_ability_spread_cannot_be_sealed_as_primary_p1(self):
        config = SimulationConfig(trials=16, max_trials=16, ability_uncertainty_scale=1.25)
        with self.assertRaisesRegex(ValueError, 'RESEARCH_ABILITY_UNCERTAINTY_NOT_ADMITTED_FOR_P1'):
            self.freeze_day(config=config)
        self.assertFalse(list(self.folder.iterdir()))

    def test_research_ability_trend_cannot_be_admitted_as_primary_p1(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        payload['forecast']['config']['ability_trend'] = True
        payload['forecast_sha256'] = freeze.digest(payload['forecast'])
        raw = freeze.codec.seal_evidence(payload, self.public, DAY, payload['seal_started_at'])
        with self.assertRaisesRegex(ValueError, 'RESEARCH_ABILITY_TREND_NOT_ADMITTED_FOR_P1'):
            freeze.validate_shadow_cipher(raw, private_pem=self.private, expected_cipher_sha256=sha256(raw).hexdigest())

    def test_reviewed_motion_challengers_cannot_be_admitted_as_primary_p1(self):
        from race_ai.gorical.matchup_trial import COMMON_OPPONENT_VERSION

        self.freeze_day()
        path, = self.folder.iterdir()
        for version, field, reason in (
            (freeze.START_VERSION, 'reviewed_start_orders_sha256', 'RESEARCH_REVIEWED_START_NOT_ADMITTED_FOR_P1'),
            (freeze.TACTICAL_VERSION, 'tactical_review_packet_sha256', 'RESEARCH_TACTICAL_NOT_ADMITTED_FOR_P1'),
            (freeze.PROFILE_HOME_VERSION, 'profile_home_evidence_sha256', 'RESEARCH_PROFILE_HOME_NOT_ADMITTED_FOR_P1'),
            (freeze.LINE_FOLLOW_VERSION, 'reviewed_line_follow_sha256', 'RESEARCH_LINE_FOLLOW_NOT_ADMITTED_FOR_P1'),
            (freeze.MATCHUP_VERSION, 'matchup_evidence_sha256', 'RESEARCH_MATCHUP_NOT_ADMITTED_FOR_P1'),
            (COMMON_OPPONENT_VERSION, 'matchup_evidence_sha256', 'RESEARCH_MATCHUP_NOT_ADMITTED_FOR_P1'),
            (freeze.DYNAMIC_VERSION, 'dynamic_review_sha256', 'RESEARCH_DYNAMIC_NOT_ADMITTED_FOR_P1'),
        ):
            payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
            forecast = payload['forecast']
            for change in ({'model_version': version}, {'config': dict(forecast['config'], **{field: 'c' * 64})}):
                with self.subTest(version=version, fields=tuple(change)):
                    adjusted = dict(forecast, **change)
                    sealed = dict(payload, forecast=adjusted, forecast_sha256=freeze.digest(adjusted))
                    raw = freeze.codec.seal_evidence(sealed, self.public, DAY, payload['seal_started_at'])
                    with self.assertRaisesRegex(ValueError, reason):
                        freeze.validate_shadow_cipher(
                            raw, private_pem=self.private, expected_cipher_sha256=sha256(raw).hexdigest())

    def test_fixed_pace_trial_is_read_back_without_replacing_primary_p1(self):
        registration = dict(REGISTERED, evidence_sha256=freeze.digest(REGISTERED))
        report = self.freeze_day(config=SimulationConfig(), pace_registration=registration)
        self.assertEqual(report['coverage']['pace_trial_saved'], 1)
        path, = self.folder.iterdir()
        raw = path.read_bytes()
        payload = freeze.codec.decrypt_evidence(raw, self.private)
        self.assertNotIn('final_pace_scale', payload['forecast']['config'])
        self.assertEqual(payload['pace_trial']['gorical_forecast_sha256'], payload['forecast_sha256'])
        reader = Mock(return_value=registration)
        readback = freeze.validate_shadow_cipher(raw, private_pem=self.private, expected_cipher_sha256=sha256(raw).hexdigest(),
                                                independent_at=START, load_pace_registration=reader)
        self.assertEqual(readback['pace_trial_sha256'], payload['pace_trial']['trial_sha256'])
        reader.assert_called_once_with(COMMIT, DAY, CODE)
        held = freeze.validate_shadow_cipher(raw, private_pem=self.private, expected_cipher_sha256=sha256(raw).hexdigest(),
                                            independent_at=START, load_pace_registration=lambda *_: None)
        self.assertTrue(held['pace_trial_held'])
        self.assertEqual(held['slot_sha256'], readback['slot_sha256'])
        self.assertNotIn('pace_trial_sha256', held)

    def test_research_rider_pace_cannot_be_read_as_primary_p1(self):
        from race_ai.gorical.model import RIDER_PACE_VERSION

        self.freeze_day()
        path, = self.folder.iterdir()
        for field in ('config', 'model_version'):
            with self.subTest(field=field):
                payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
                if field == 'config':
                    payload['forecast']['config']['rider_final_speed_mps_sha256'] = 'f' * 64
                else:
                    payload['forecast']['model_version'] = RIDER_PACE_VERSION
                payload['forecast_sha256'] = freeze.digest(payload['forecast'])
                raw = freeze.codec.seal_evidence(payload, self.public, DAY, payload['seal_started_at'])
                with self.assertRaisesRegex(ValueError, 'RESEARCH_RIDER_PACE_NOT_ADMITTED_FOR_P1'):
                    freeze.validate_shadow_cipher(raw, private_pem=self.private,
                                                  expected_cipher_sha256=sha256(raw).hexdigest())

    def test_research_motion_trials_cannot_be_read_as_primary_p1(self):
        from race_ai.gorical.model import (
            ACCELERATION_CROSSINGS_VERSION, COMPLETED_ACTIVITY_VERSION, LATE_LINE_FOLLOWING_VERSION,
            RECENT_RACE_LOAD_ABLATION_VERSION,
        )

        self.freeze_day()
        path, = self.folder.iterdir()
        for mode, key, scale, version in (
            ('LATE_LINE_FOLLOWING', 'late_line_following_scale', 0.5, LATE_LINE_FOLLOWING_VERSION),
            ('RECENT_RACE_LOAD', 'recent_race_load_scale', 0.0, RECENT_RACE_LOAD_ABLATION_VERSION),
            ('COMPLETED_ACTIVITY', 'additional_completed_activity_sha256', 'c' * 64, COMPLETED_ACTIVITY_VERSION),
            ('ACCELERATION_CROSSINGS', 'acceleration_aware_crossings', True, ACCELERATION_CROSSINGS_VERSION),
        ):
            for field in ('config', 'model_version'):
                with self.subTest(mode=mode, field=field):
                    payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
                    forecast = payload['forecast']
                    if field == 'config':
                        forecast['config'][key] = scale
                    else:
                        forecast['model_version'] = version
                    payload['forecast_sha256'] = freeze.digest(forecast)
                    raw = freeze.codec.seal_evidence(payload, self.public, DAY, payload['seal_started_at'])
                    with self.assertRaisesRegex(ValueError, f'RESEARCH_{mode}_NOT_ADMITTED_FOR_P1'):
                        freeze.validate_shadow_cipher(raw, private_pem=self.private,
                                                      expected_cipher_sha256=sha256(raw).hexdigest())

    def test_research_pace_scale_cannot_be_read_as_primary_p1(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        payload['forecast']['config']['final_pace_scale'] = .97
        payload['forecast_sha256'] = freeze.digest(payload['forecast'])
        raw = freeze.codec.seal_evidence(payload, self.public, DAY, payload['seal_started_at'])
        with self.assertRaisesRegex(ValueError, 'RESEARCH_PACE_NOT_ADMITTED_FOR_P1'):
            freeze.validate_shadow_cipher(raw, private_pem=self.private, expected_cipher_sha256=sha256(raw).hexdigest())

    def test_programmed_motion_cannot_be_read_as_primary_p1(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        for field in ('config', 'model_version'):
            with self.subTest(field=field):
                payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
                if field == 'config':
                    payload['forecast']['config']['programmed_distance'] = {'distance_m': 2025, 'laps': 5}
                else:
                    payload['forecast']['model_version'] = 'gorical-programmed-motion-v1'
                payload['forecast_sha256'] = freeze.digest(payload['forecast'])
                raw = freeze.codec.seal_evidence(payload, self.public, DAY, payload['seal_started_at'])
                with self.assertRaisesRegex(ValueError, 'RESEARCH_PROGRAMMED_MOTION_NOT_ADMITTED_FOR_P1'):
                    freeze.validate_shadow_cipher(raw, private_pem=self.private,
                                                  expected_cipher_sha256=sha256(raw).hexdigest())

    def test_pace_trial_compute_timeout_preserves_the_primary_p1(self):
        registration = dict(REGISTERED, evidence_sha256=freeze.digest(REGISTERED))
        with patch.object(freeze, 'make_pace_trial_with_budget', side_effect=TimeoutError):
            report = self.freeze_day(config=SimulationConfig(), pace_registration=registration)
        self.assertEqual(report['coverage']['pace_trial_held'], 1)
        self.assertEqual(report['new_ciphertexts'], 1)
        path, = self.folder.iterdir()
        payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        self.assertNotIn('pace_trial', payload)

    def test_tight_margin_seals_primary_p1_without_starting_registration_lookup(self):
        registry = Mock(side_effect=TimeoutError)
        at = CUTOFF - timedelta(minutes=15, seconds=30)
        report = self.freeze_day(config=SimulationConfig(), now=lambda: at, load_pace_registration=registry)
        registry.assert_not_called()
        self.assertEqual(report['coverage']['pace_trial_outside_compute_reserve'], 1)
        self.assertEqual(report['new_ciphertexts'], 1)

    def test_pace_research_preserves_the_primary_batch_limit_after_successful_trial(self):
        from race_ai.gorical.pace_trial import make_pace_trial

        originals = self.store.index['originals']
        for number in range(2, 6):
            key = RACE[:-2] + f'{number:02}'
            originals[key] = dict(originals[RACE], race_id=key)
        registration = dict(REGISTERED, evidence_sha256=freeze.digest(REGISTERED))
        source = Mock(wraps=self.source)
        with patch.object(freeze, 'make_pace_trial_with_budget', wraps=make_pace_trial):
            report = self.freeze_day(config=SimulationConfig(), count=2, pace_registration=registration, source=source)
        self.assertEqual(report['new_ciphertexts'], 2)
        self.assertEqual(report['coverage']['pace_trial_saved'], 2)
        self.assertEqual(source.call_count, 2)

    def test_line_role_candidate_cannot_be_admitted_as_primary_p1(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        inputs = self.source(RACE, START.isoformat())
        payload['forecast'] = predict(inputs.card, inputs.history,
                                      seed=freeze.seed_for(RACE), config=SimulationConfig(trials=16, max_trials=16),
                                      line_role_form={1: .2})
        payload['forecast_sha256'] = freeze.digest(payload['forecast'])
        raw = freeze.codec.seal_evidence(payload, self.public, DAY, payload['seal_started_at'])
        with self.assertRaisesRegex(ValueError, 'RESEARCH_LINE_ROLE_NOT_ADMITTED_FOR_P1'):
            freeze.validate_shadow_cipher(raw, private_pem=self.private, expected_cipher_sha256=sha256(raw).hexdigest())

    def test_profile_finish_candidate_cannot_be_admitted_in_older_p1_format(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        payload['forecast']['config']['profile_finish_evidence'] = {
            'proof_sha256': 'd' * 64, 'effective_events_sha256': 'e' * 64}
        payload['forecast_sha256'] = freeze.digest(payload['forecast'])
        raw = freeze.codec.seal_evidence(payload, self.public, DAY, payload['seal_started_at'])
        with self.assertRaisesRegex(ValueError, 'RESEARCH_PROFILE_FINISH_NOT_ADMITTED_FOR_P1'):
            freeze.validate_shadow_cipher(raw, private_pem=self.private, expected_cipher_sha256=sha256(raw).hexdigest())

    def test_matched_predictions_are_bound_to_shared_input_and_primary_cipher(self):
        def matched(source, forecast, at, started):
            self.assertEqual(source.card['inputs_as_of'], at)
            self.assertLessEqual(at, started)
            return matched_arms(forecast)

        def common(race_id, at):
            source = self.source(race_id, at)
            return freeze.OfficialInputs(source.card, source.history, {}, matched_source_proof())

        report = self.freeze_day(source=common, compare=matched)
        self.assertEqual(report['coverage']['matched_dt_r1_saved'], 1)
        path, = self.folder.iterdir()
        raw = path.read_bytes()
        clear = freeze.codec.decrypt_evidence(raw, self.private)
        self.assertEqual(clear['matched_inputs']['information']['input_at'], START.isoformat())
        self.assertEqual(clear['matched_inputs']['information']['source_record_sha256'],
                         clear['source_record_sha256'])
        self.assertEqual(clear['matched_inputs']['gorical_forecast_sha256'], clear['forecast_sha256'])
        verified = freeze.validate_shadow_cipher(raw, private_pem=self.private,
            expected_cipher_sha256=sha256(raw).hexdigest(), independent_at=START + timedelta(minutes=3))
        self.assertEqual(verified['matched_models'], ['dt_r1'])
        boundary = dict(clear, seal_started_at=(CUTOFF - timedelta(minutes=15)).isoformat())
        sealed_at_boundary = freeze.codec.seal_evidence(boundary, self.public, DAY, boundary['seal_started_at'])
        with self.assertRaisesRegex(ValueError, 'MATCHED_PREDICTION_CLOCK'):
            freeze.validate_shadow_cipher(sealed_at_boundary, private_pem=self.private,
                expected_cipher_sha256=sha256(sealed_at_boundary).hexdigest())
        del boundary['matched_inputs']
        ordinary_at_boundary = freeze.codec.seal_evidence(boundary, self.public, DAY, boundary['seal_started_at'])
        self.assertEqual(freeze.validate_shadow_cipher(ordinary_at_boundary, private_pem=self.private,
            expected_cipher_sha256=sha256(ordinary_at_boundary).hexdigest())['matched_models'], [])
        bound = clear['matched_inputs']
        bound['information']['input_at'] = (START + timedelta(seconds=1)).isoformat()
        bound['comparison_sha256'] = freeze.digest(
            {key: value for key, value in bound.items() if key != 'comparison_sha256'})
        replaced = freeze.codec.seal_evidence(clear, self.public, DAY, clear['seal_started_at'])
        with self.assertRaisesRegex(ValueError, 'MATCHED_INPUT_BINDING'):
            freeze.validate_shadow_cipher(replaced, private_pem=self.private,
                expected_cipher_sha256=sha256(replaced).hexdigest())

    def test_gorione_requires_native_pins_and_same_frozen_dt_features(self):
        from research.chatgpt_dt_r1 import gorione, public_shortlists

        at = '2026-12-02T01:00:00+00:00'
        race_id, day = '202612022801', '2026-12-02'
        cutoff = '2026-12-02T01:30:00+00:00'
        forecast = predict(dict(card(), race_id=race_id, cutoff_at=cutoff, inputs_as_of=at), [],
                           seed=611, config=SimulationConfig(trials=16, max_trials=16))
        payload = dict(race_id=race_id, day_jst=day, cutoff_at=cutoff, input_at=at, archive_commit=COMMIT,
                       source_record_sha256='a' * 64, source_read_at=at, seal_started_at=at,
                       forecast_sha256=freeze.digest(forecast), forecast=forecast)
        arms = matched_arms(forecast)
        arms['dt_r1'].update(model_id=public_shortlists.MODEL, model_sha256=public_shortlists.MODEL_SHA)
        arms['gorione'] = dict(arms['dt_r1'], model_id=public_shortlists.MODEL,
                               model_sha256=gorione.MODEL_SHA, model_file_sha256=gorione.MODEL_FILE_SHA)
        matched = freeze.make_matched_inputs(payload, matched_source_proof(), arms, at)
        self.assertEqual(freeze.checked_matched_models(dict(payload, matched_inputs=matched)), arms)
        for key in ('feature_input_sha256', 'model_id', 'model_sha256', 'model_file_sha256'):
            other = dict(arms, gorione=dict(arms['gorione'], **{key: 'c' * 64}))
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'MATCHED_GORIONE_BINDING'):
                freeze.make_matched_inputs(payload, matched_source_proof(), other, at)
        unknown_reference = dict(arms, dt_r1=dict(arms['dt_r1'], model_sha256='d' * 64))
        with self.assertRaisesRegex(ValueError, 'MATCHED_GORIONE_BINDING'):
            freeze.make_matched_inputs(payload, matched_source_proof(), unknown_reference, at)
        with self.assertRaisesRegex(ValueError, 'MATCHED_GORIONE_BINDING'):
            freeze.make_matched_inputs(payload, matched_source_proof(), {'gorione': arms['gorione']}, at)
        with self.assertRaisesRegex(ValueError, 'MATCHED_GORIONE_BINDING'):
            freeze.make_matched_inputs(dict(payload, day_jst='2026-11-30'), matched_source_proof(), arms, at)

    def test_unavailable_or_late_comparators_leave_an_ordinary_original(self):
        def common(race_id, at):
            source = self.source(race_id, at)
            return freeze.OfficialInputs(source.card, source.history, {}, matched_source_proof())

        compare = Mock(side_effect=ValueError('fixed model unavailable'))
        report = self.freeze_day(source=common, compare=compare)
        self.assertEqual(report['new_ciphertexts'], 1)
        self.assertEqual(report['coverage']['matched_model_inference_held'], 1)
        path, = self.folder.iterdir()
        payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        self.assertNotIn('matched_inputs', payload)
        self.folder = self.folder.with_name('timed-out')
        compare.side_effect = TimeoutError('compute budget')
        report = self.freeze_day(source=common, compare=compare)
        self.assertEqual(report['new_ciphertexts'], 1)
        self.assertEqual(report['coverage']['matched_model_compute_budget_held'], 1)
        self.folder = self.folder.with_name('late')
        compare.reset_mock()
        late = START + timedelta(minutes=4, seconds=30)
        report = self.freeze_day(source=common, compare=compare, now=lambda: late)
        self.assertEqual(report['coverage']['matched_models_outside_compute_reserve'], 1)
        self.assertEqual(report['new_ciphertexts'], 1)
        compare.assert_not_called()

    def test_automatic_comparison_uses_first_eligible_reserve_once(self):
        candidates = {
            RACE: START + timedelta(minutes=18),
            '202610080102': START + timedelta(minutes=19),
            '202610080103': START + timedelta(minutes=20),
            '202610080104': START + timedelta(minutes=30),
        }
        self.store.index['originals'] = {
            race: dict(race_id=race, cutoff_at=cutoff.isoformat(), evidence_sha256='1' * 64)
            for race, cutoff in candidates.items()
        }

        def source(race, at):
            if race == '202610080102':
                raise ValueError('unavailable source')
            return freeze.OfficialInputs(dict(card(), race_id=race, cutoff_at=candidates[race].isoformat(),
                inputs_as_of=at), [], {}, matched_source_proof())

        prepare = Mock()
        compare = Mock(side_effect=lambda source, forecast, at, started: matched_arms(forecast))
        report = self.freeze_day(source=source, compare=compare, automatic_comparison=True,
                                 prepare_comparators=prepare, count=4)
        self.assertEqual(report['new_ciphertexts'], 3)
        self.assertEqual(report['coverage']['official_source_held'], 1)
        self.assertEqual(report['coverage']['automatic_comparison_outside_compute_reserve'], 1)
        self.assertEqual(report['coverage']['automatic_comparison_attempted'], 1)
        self.assertEqual(report['coverage']['matched_dt_r1_saved'], 1)
        prepare.assert_called_once_with()
        compare.assert_called_once()
        self.assertEqual(compare.call_args.args[0].card['race_id'], '202610080103')

    def test_auto_does_not_prepare_on_existing_archive_or_when_all_races_lack_margin(self):
        for label, now, slots in (
            ('existing', START, {'1' * 64}),
            ('near', START + timedelta(minutes=2), ()),
        ):
            with self.subTest(label=label):
                self.folder = self.folder.with_name(label)
                prepare, compare = Mock(), Mock()
                report = self.freeze_day(compare=compare, automatic_comparison=True, now=lambda: now,
                                         prepare_comparators=prepare, existing_slots=slots)
                self.assertEqual(report['new_ciphertexts'], 1)
                prepare.assert_not_called()
                compare.assert_not_called()

    def test_source_ready_compares_one_new_candidate_in_a_later_batch(self):
        cutoff_by_race = {RACE: CUTOFF, '202610080102': CUTOFF + timedelta(minutes=1),
                          '202610080103': CUTOFF + timedelta(minutes=2)}
        self.store.index['originals'] = {
            race: dict(race_id=race, cutoff_at=cutoff.isoformat(), evidence_sha256='1' * 64)
            for race, cutoff in cutoff_by_race.items()
        }
        existing = freeze._slot(DAY, RACE)

        def source(race, at):
            return freeze.OfficialInputs(dict(card(), race_id=race, cutoff_at=cutoff_by_race[race].isoformat(),
                inputs_as_of=at), [], {}, matched_source_proof())

        load = Mock(side_effect=source)
        prepare = Mock()
        compare = Mock(side_effect=lambda source, forecast, at, started: matched_arms(forecast))
        report = self.freeze_day(source=load, compare=compare, automatic_comparison=True, source_ready_comparison=True,
                                 prepare_comparators=prepare, count=2, existing_slots=(existing,))
        self.assertEqual(report['coverage']['existing_slot_preserved'], 1)
        self.assertEqual(report['new_ciphertexts'], 2)
        self.assertEqual(report['coverage']['matched_dt_r1_saved'], 1)
        prepare.assert_called_once_with()
        compare.assert_called_once()
        self.assertEqual([call.args[0] for call in load.call_args_list], ['202610080102', '202610080103'])
        self.assertEqual(compare.call_args.args[0].card['race_id'], '202610080102')
        self.assertFalse((self.folder / (existing + '.sealed.json')).exists())

    def test_source_ready_holds_near_cutoff_and_times_out_with_original_preserved(self):
        for label, seconds in (('near', 61), ('timeout', 0)):
            with self.subTest(label=label):
                self.folder = self.folder.with_name(label)
                now = START + timedelta(seconds=seconds)

                def timeout(*_):
                    nonlocal now
                    now += timedelta(seconds=37)
                    raise TimeoutError('optional worker budget')

                prepare, compare = Mock(), Mock(side_effect=timeout)
                report = self.freeze_day(compare=compare, automatic_comparison=True, source_ready_comparison=True,
                                         now=lambda: now, prepare_comparators=prepare, existing_slots=('e' * 64,))
                self.assertEqual(report['new_ciphertexts'], 1)
                if label == 'near':
                    self.assertEqual(report['coverage']['automatic_comparison_outside_compute_reserve'], 1)
                    prepare.assert_not_called()
                    compare.assert_not_called()
                else:
                    self.assertEqual(report['coverage']['matched_model_compute_budget_held'], 1)
                    prepare.assert_called_once_with()
                    compare.assert_called_once()
                path, = self.folder.iterdir()
                self.assertNotIn('matched_inputs', freeze.codec.decrypt_evidence(path.read_bytes(), self.private))

    def test_source_ready_keeps_existing_local_cipher_and_checks_mode(self):
        self.freeze_day()
        original, = self.folder.iterdir()
        first = original.read_bytes()
        later_race = '202610080102'
        self.store.index['originals'][later_race] = dict(self.store.index['originals'][RACE], race_id=later_race)
        prepare, compare = Mock(), Mock()
        report = self.freeze_day(compare=compare, automatic_comparison=True, source_ready_comparison=True,
                                 prepare_comparators=prepare)
        self.assertEqual(report['new_ciphertexts'], 1)
        self.assertEqual(report['coverage']['automatic_comparison_existing_slots_held'], 1)
        self.assertEqual(original.read_bytes(), first)
        prepare.assert_not_called()
        compare.assert_not_called()
        for source_ready, auto in ((True, False), ('true', True)):
            with self.subTest(source_ready=source_ready, auto=auto), self.assertRaisesRegex(
                    ValueError, 'GORICAL_SHADOW_SOURCE_READY_COMPARISON_REQUIRES_AUTOMATIC'):
                self.freeze_day(source_ready_comparison=source_ready, automatic_comparison=auto)

    def test_optional_prepare_failure_or_remaining_reserve_preserves_the_primary_cipher(self):
        for label, error, elapsed in (
            ('failure', RuntimeError('private dependency error'), 10),
            ('inference', None, 10),
            ('slow', None, 250),
            ('late', None, 301),
        ):
            with self.subTest(label=label):
                self.folder = self.folder.with_name(label)
                now = START

                def prepare():
                    nonlocal now
                    now = START + timedelta(seconds=elapsed)
                    if error:
                        raise error

                compare = Mock(side_effect=RuntimeError('private inference error'))
                report = self.freeze_day(compare=compare, automatic_comparison=True, now=lambda: now,
                                         prepare_comparators=prepare)
                self.assertEqual(report['coverage']['automatic_comparison_attempted'], 1)
                self.assertEqual(report['new_ciphertexts'], int(label != 'late'))
                if label == 'inference':
                    compare.assert_called_once()
                    self.assertEqual(compare.call_args.args[-1], now.isoformat())
                    self.assertEqual(report['coverage']['matched_model_inference_held'], 1)
                else:
                    compare.assert_not_called()
                if label == 'failure':
                    self.assertEqual(report['coverage']['automatic_comparison_preparation_held'], 1)
                if label != 'late':
                    path, = self.folder.iterdir()
                    self.assertNotIn('matched_inputs', freeze.codec.decrypt_evidence(path.read_bytes(), self.private))

    def test_create_only_restore_keeps_first_ciphertext_and_validates_bundle(self):
        report = self.freeze_day()
        self.assertEqual(report['new_ciphertexts'], 1)
        self.assertEqual(report['genuine_gorical_pre_cutoff_originals'], 0)
        path, = self.folder.iterdir()
        saved = path.read_bytes()
        self.assertNotIn(RACE.encode(), saved)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        digest = sha256(saved).hexdigest()
        readback = freeze.validate_shadow_cipher(saved, private_pem=self.private,
            expected_cipher_sha256=digest, expected_slot=path.name.removesuffix('.sealed.json'),
            expected_archive_commit=COMMIT, independent_at=START + timedelta(minutes=4))
        self.assertEqual(readback['archive_commit'], COMMIT)
        self.assertEqual(readback['cipher_sha256'], digest)
        self.assertEqual(readback['cutoff_at'], CUTOFF.isoformat())
        self.assertEqual(readback['stage'], 'P1')
        self.assertEqual(readback['scope'], freeze.SHADOW)
        with self.assertRaisesRegex(ValueError, 'CIPHER_HASH'):
            freeze.validate_shadow_cipher(saved, private_pem=self.private, expected_cipher_sha256='f' * 64)
        with self.assertRaisesRegex(ValueError, 'INDEPENDENT_CLOCK'):
            freeze.validate_shadow_cipher(saved, private_pem=self.private,
                expected_cipher_sha256=digest, independent_at=START + timedelta(minutes=6))
        source = Mock(side_effect=AssertionError('Existing original must never be regenerated'))
        second = self.freeze_day(source=source)
        self.assertEqual(second['new_ciphertexts'], 0)
        self.assertEqual(second['coverage'].get('existing_slot_preserved'), 1)
        self.assertEqual(path.read_bytes(), saved)
        source.assert_not_called()

    def test_elapsed_clock_discards_sealing_after_t15(self):
        readings = iter([START, START, START, START, START + timedelta(minutes=6)])
        report = self.freeze_day(now=lambda: next(readings))
        self.assertEqual(report['new_ciphertexts'], 0)
        self.assertEqual(report['coverage'].get('outside_margin_after_seal'), 1)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_previous_day_replay_and_same_day_label_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'NOT_CURRENT_JST_DAY'):
            self.freeze_day(now=lambda: START + timedelta(days=1))
        def labelled_card(race_id, at):
            current = self.source(race_id, at)
            return freeze.OfficialInputs(current.card, [{'race_id': 'other', 'activity_day': DAY,
                                                        'available_at': (START - timedelta(minutes=1)).isoformat()}])
        report = self.freeze_day(source=labelled_card)
        self.assertEqual(report['new_ciphertexts'], 0)
        self.assertEqual(report['coverage'].get('official_source_held'), 1)

    def test_producer_holds_a_clock_regression_after_cipher_creation(self):
        readings = iter([START, START, START, START, START, START + timedelta(seconds=1), START])
        report = self.freeze_day(now=lambda: next(readings))
        self.assertEqual(report['genuine_gorical_pre_cutoff_originals'], 0)
        self.assertEqual(report['coverage'].get('local_create_clock_held'), 1)
        self.assertEqual(report['coverage'].get('local_create_within_margin'), None)

    def test_readback_rejects_disagreement_between_authenticated_clocks(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        resealed = freeze.codec.seal_evidence(payload, self.public, DAY,
                                             (START - timedelta(minutes=1)).isoformat())
        with self.assertRaisesRegex(ValueError, 'PRODUCER_CLOCK'):
            freeze.validate_shadow_cipher(resealed, private_pem=self.private,
                expected_cipher_sha256=sha256(resealed).hexdigest())

    def test_reader_rejects_a_payload_with_retained_old_forecast_digest(self):
        self.freeze_day()
        path, = self.folder.iterdir()
        payload = freeze.codec.decrypt_evidence(path.read_bytes(), self.private)
        modified = deepcopy(payload)
        modified['forecast']['trifecta']['1-2-3'] = 1.0
        sealed = freeze.codec.seal_evidence(modified, self.public, DAY, payload['seal_started_at'])
        with self.assertRaisesRegex(ValueError, 'FORECAST_BINDING'):
            freeze.validate_shadow_cipher(sealed, private_pem=self.private,
                expected_cipher_sha256=sha256(sealed).hexdigest())


if __name__ == '__main__':
    unittest.main()
