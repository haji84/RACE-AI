from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from race_ai import keirin_github_evidence_client, keirin_official_nationwide_records as records
from race_ai.gorical import model, profile_home_trial as trial
from race_ai.gorical.official import OfficialInputs
from race_ai.gorical.replay import seed_for
from research.chatgpt_dt_r1 import official_history, venues
from research.chatgpt_dt_r1.policy import clock, digest


RACE = '202612027401'
CUTOFF = '2026-12-02T07:00:00+09:00'
AT = '2026-12-02T06:45:00+09:00'
OBSERVED = '2026-12-02T06:40:00+09:00'
RESULT = '2026-12-02T07:13:00+09:00'


def official_inputs(home=(0, 8, 200)):
    card = dict(race_id=RACE, cutoff_at=CUTOFF, inputs_as_of=AT, context={'venue': '74'},
                entrants=[dict(number=car, rider_id=f'official:{car:06d}', pre_rating=90., age=None, style=None)
                          for car in range(1, 4)])
    snapshot = dict(race_id=RACE, published_cutoff_at=CUTOFF, as_of=OBSERVED,
                    riders=[dict(car=car, athlete_id=f'{car:06d}', h_count=count)
                            for car, count in enumerate(home, 1)])
    origin = dict(state='GITHUB_PRE_CUTOFF_ORIGIN_VERIFIED', race_id=RACE, official_cutoff_at=CUTOFF,
                  latest_server_evidence_at=OBSERVED, cipher_sha256='a' * 64)
    origin['evidence_sha256'] = digest(origin)
    payload = dict(race_id=RACE, day_jst=trial.PROFILE_HOME_DAY, snapshot=snapshot,
                   baseline_cipher_sha256='a' * 64)
    original = dict(payload, baseline={'source_facts_sha256': digest(snapshot)},
                    origin_receipts={'baseline_origin': origin})
    target = dict(race_id=RACE, day=trial.PROFILE_HOME_DAY, venue_code='74', cutoff_at=CUTOFF,
                  source_admission_status='ADMITTED', source_available_at_verified=True,
                  pre_cutoff_authenticated=True, source_verified_at=OBSERVED,
                  input_sha256='b' * 64, source_attestation_sha256='c' * 64,
                  source_proof=dict(origin_receipt_sha256=origin['evidence_sha256'],
                                    source_receipt_sha256='c' * 64, baseline_cipher_sha256='a' * 64),
                  riders=[dict(car=car, official_registration_id=f'{car:06d}', competition_points=90.)
                          for car in range(1, 4)])
    source = dict(original=original, payload=payload, target=target,
                  original_meta=dict(race_id=RACE, cutoff_at=CUTOFF, baseline_cipher_sha256='a' * 64))
    proof = dict(normalized_card_sha256='b' * 64, official_origin_sha256=origin['evidence_sha256'],
                 source_attestation_sha256='c' * 64)
    return OfficialInputs(card, [], source, proof)


class ProfileHomeTrialTests(TestCase):
    def test_profile_is_centered_bounded_and_binds_exact_card_and_clocks(self):
        source = official_inputs()
        evidence = trial._profile_home_evidence(source)
        card, as_of = model._card(source.card)
        shifts = trial.profile_home_shifts(evidence, card, as_of)
        self.assertEqual(trial.profile_home_shifts(evidence, card, as_of.astimezone(ZoneInfo('Asia/Tokyo'))), shifts)
        ratios = (0., .5, 200 / 208)
        for car, ratio in enumerate(ratios, 1):
            self.assertAlmostEqual(shifts[car], .16 * (ratio - sum(ratios) / 3))
        self.assertAlmostEqual(sum(shifts.values()), 0)
        self.assertLess(max(map(abs, shifts.values())), .16)
        for changed_card, changed_clock, changed_evidence in (
                (dict(card, race_id='202612027402'), as_of, evidence),
                (dict(card, cutoff_at=AT), as_of, evidence),
                (card, as_of + timedelta(seconds=1), evidence),
                (dict(card, cars=card['cars'] | {2: dict(card['cars'][2], rider_id='official:010002')}),
                 as_of, evidence),
                (card, as_of, replace(evidence, snapshot_sha256='d' * 64))):
            with self.assertRaises(ValueError):
                trial.profile_home_shifts(changed_evidence, changed_card, changed_clock)

    def test_missing_ambiguous_and_unchanged_official_counts_hold(self):
        for invalid in (None, False, '8', -1, 201):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                trial._profile_home_evidence(official_inputs((0, invalid, 200)))
        source = official_inputs((8, 8, 8))
        self.assertEqual(trial.profile_home_shifts(trial._profile_home_evidence(source), *model._card(source.card)), {})
        source.comparison_args['original']['baseline']['source_facts_sha256'] = 'f' * 64
        with self.assertRaises(ValueError):
            trial._profile_home_evidence(source)
        for field in ('source_verified_at', 'source_attestation_sha256'):
            source = official_inputs()
            source.comparison_args['target'][field] = CUTOFF if field == 'source_verified_at' else 'e' * 64
            with self.assertRaises(ValueError):
                trial._profile_home_evidence(source)

    def test_only_the_registered_cohort_can_use_the_protected_replay(self):
        for day, pin, secret in (('2026-12-03', trial.PROFILE_HOME_ARCHIVE, 'key'),
                                 (trial.PROFILE_HOME_DAY, 'f' * 40, 'key'),
                                 (trial.PROFILE_HOME_DAY, trial.PROFILE_HOME_ARCHIVE, '')):
            with self.subTest(day=day, pin=pin, secret=bool(secret)), self.assertRaises(ValueError):
                trial.run_profile_home_replay('.', day, index_commit=pin, private_pem=secret)

    def test_protected_replay_pairs_before_result_read_and_exports_only_counts(self):
        source = official_inputs()
        revision = {'observed_at': RESULT, 'evidence_sha256': 'e' * 64}
        boundary_version = dict(revision, observed_at='2026-12-03T00:00:00+09:00')
        held_race = '202612027402'
        store = SimpleNamespace(head=trial.PROFILE_HOME_ARCHIVE, index={
            'originals': {RACE: source.comparison_args['original_meta'],
                          held_race: dict(race_id=held_race, cutoff_at=CUTOFF)},
            'results': {RACE: [revision, boundary_version]},
        })
        official = dict(source.comparison_args['target'], result_at=RESULT,
                        official_result_authenticated=True, result_admission_status='ADMITTED',
                        result_revision_evidence_sha256=revision['evidence_sha256'], official_back_leader_car=2,
                        result_rows=[dict(car=car, rank=car, status='FINISHED') for car in range(1, 4)])
        forecast = dict(race_id=RACE, cutoff_at=clock(CUTOFF).isoformat(), inputs_as_of=clock(AT).isoformat(),
                        seed=seed_for(RACE), training_sha256='1' * 64, simulation={'trials': 1000},
                        trifecta={'1-2-3': .6, '2-1-3': .4}, exacta={'1-2': .6, '2-1': .4},
                        phases=dict(INITIAL={}, BELL={}, FINAL_HOME={'leader': {'1': .5, '2': .5}},
                                    GOAL={'leader': {'1': .6, '2': .4}},
                                    FINAL_BACK={'leader': {'1': .3, '2': .7}}))
        simulator = Mock()

        def predict(card, history, *, seed, config, _profile_home_evidence=None):
            self.assertEqual((card, history, seed), (source.card, source.history, seed_for(RACE)))
            self.assertEqual((config.trials, config.max_trials), (1000, 1000))
            if _profile_home_evidence is None:
                return dict(forecast, model_version=model.MODEL_VERSION, input_sha256='2' * 64, config={})
            return dict(forecast, trifecta={'1-2-3': .4, '2-1-3': .6},
                        model_version=trial.PROFILE_HOME_VERSION, input_sha256='3' * 64,
                        config={'profile_home_evidence_sha256': _profile_home_evidence.evidence_sha256})

        simulator.side_effect = predict

        def outcome(replayed_store, meta, versions, as_of):
            self.assertIs(replayed_store, store)
            self.assertEqual((meta['race_id'], versions), (RACE, [revision]))
            self.assertEqual(simulator.call_count, 2)
            self.assertEqual(as_of, clock(boundary_version['observed_at']))
            return official

        with (patch.object(records, 'RecordStore', return_value=store),
              patch.object(records, 'prefetch_original_sources'),
              patch.object(keirin_github_evidence_client, 'GitHubEvidenceClient'),
              patch.object(official_history, 'OfficialHistory') as reader,
              patch.object(venues.VenueStore, 'load'),
              patch.object(trial, '_source_bundle', return_value=source),
              patch.object(model, 'predict', simulator)):
            reader.return_value._latest.side_effect = outcome
            public, private = trial.run_profile_home_replay(
                '.', trial.PROFILE_HOME_DAY, index_commit=trial.PROFILE_HOME_ARCHIVE, private_pem='fixture')
        self.assertEqual(public['schema'], trial.PROFILE_HOME_PUBLIC_SCHEMA)
        self.assertEqual(public['coverage']['attempted'], 2)
        self.assertEqual(public['coverage']['indexed_result_held'], 1)
        self.assertEqual(public['coverage']['paired_races'], 1)
        self.assertEqual(public['coverage']['changed_final_home_distributions'], 0)
        self.assertEqual(public['primary_metric'], 'TRIFECTA_HIT_AT_1')
        self.assertEqual(public['primary_metric_direction'], 'HELD_SINGLE_PAIR')
        self.assertEqual(private['primary_metric_direction'], 'LOWER')
        self.assertEqual(private['scores']['candidate']['trifecta']['hit1'], 0)
        self.assertEqual(private['scores']['candidate']['back_leader']['hit1'], 1)
        self.assertNotIn('scores', public)
        self.assertNotIn(RACE, str(public))
