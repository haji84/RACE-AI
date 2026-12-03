"""Regression coverage for a pre-cutoff off-track humidity experiment."""

from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import weather_trial as trial
from race_ai.gorical.official import OfficialInputs
from research.chatgpt_dt_r1.policy import digest


RACE = '202612032807'
CUTOFF = '2026-12-03T10:52:00+09:00'
INPUT = '2026-12-03T10:19:00+09:00'
ATTESTATION = {
    'schema': 'GORICAL_OFF_TRACK_WEATHER_READBACK_V1',
    'scope': 'GORICAL_OFF_TRACK_WEATHER_RESEARCH_ATTESTATION_V1',
    'race': {'race_id': RACE, 'cutoff_at': CUTOFF, 'archive_commit': 'a' * 40,
             'original_sha256': 'b' * 64, 'station': '44116'},
    'observation': {'observed_at': '2026-12-03T10:10:00+09:00', 'humidity_pct': 86,
                    'temperature_c': 13, 'wind_mps': 5, 'source_kind': 'OFF_TRACK_OBSERVATION'},
    'readback_completed_at': '2026-12-03T10:16:00+09:00',
    'capture_sha256': 'c' * 64, 'run_id': '47003661899', 'code_sha': 'd' * 40,
    'forecast_admitted': False,
}


def source(**extra_context):
    card = {'race_id': RACE, 'cutoff_at': CUTOFF, 'inputs_as_of': INPUT,
            'entrants': [{'number': car, 'rider_id': f'fixture:{car}', 'pre_rating': 89 + car}
                         for car in range(1, 8)],
            'context': {'lap_m': 400, 'venue': '28', **extra_context}}
    return OfficialInputs(card, [], {'original_meta': {'evidence_sha256': 'b' * 64}})


class WeatherTrialTests(TestCase):
    def test_same_card_clock_seed_and_history_with_only_humidity_overlay(self):
        inputs = source()
        paired = trial.build_trial(inputs, ATTESTATION, inputs_as_of=INPUT)
        control, candidate = (paired['arms'][arm] for arm in trial.ARMS)
        self.assertEqual(paired['study_sha256'], digest(trial.STUDY))
        self.assertEqual(paired['source_record_sha256'], digest(inputs.comparison_args['original_meta']))
        for key in ('seed', 'inputs_as_of', 'training_sha256', 'config'):
            self.assertEqual(control[key], candidate[key])
        self.assertEqual(control['simulation']['trials'], 1000)
        self.assertNotIn('elapsed_seconds', control['simulation'])
        self.assertNotEqual(control['input_sha256'], candidate['input_sha256'])
        self.assertEqual(set(candidate['coverage']['context_present']) -
                         set(control['coverage']['context_present']), {'humidity_pct'})
        self.assertTrue(all('half_lap_times' in paired['arms'][arm] for arm in trial.ARMS))
        self.assertNotIn('humidity_pct', inputs.card['context'])
        self.assertEqual(digest(paired), digest(trial.build_trial(inputs, ATTESTATION, inputs_as_of=INPUT)))

    def test_rejects_later_weather_other_card_stale_values_and_existing_weather(self):
        at = datetime.fromisoformat(INPUT)
        cases = (
            (source(), dict(ATTESTATION, readback_completed_at=(at + timedelta(seconds=1)).isoformat())),
            (source(), dict(ATTESTATION, race=dict(ATTESTATION['race'], race_id='202612032806'))),
            (source(), dict(ATTESTATION, race=dict(ATTESTATION['race'], original_sha256='f' * 64))),
            (source(), dict(ATTESTATION, observation=dict(ATTESTATION['observation'],
                       observed_at=(at - timedelta(hours=2)).isoformat()))),
            (source(), dict(ATTESTATION, observation=dict(ATTESTATION['observation'], humidity_pct=True))),
            (source(humidity_pct=63), ATTESTATION),
        )
        for inputs, attestation in cases:
            with self.subTest(attestation=attestation), self.assertRaises(ValueError):
                trial.build_trial(inputs, attestation, inputs_as_of=INPUT)

    def test_native_jobs_must_be_independent_and_finish_by_t_minus_15(self):
        input_at = datetime.fromisoformat(INPUT)
        sealed = input_at + timedelta(seconds=20)
        proof = {'race_id': RACE, 'cutoff_at': CUTOFF, 'inputs_as_of': INPUT,
                 'sealed_at': sealed.isoformat(), 'code_sha': 'd' * 40}
        producer = {'started_at': input_at - timedelta(seconds=90), 'commit': 'd' * 40,
                    'runner_id': 1, 'run_id': 55, 'completed_at': sealed + timedelta(seconds=12)}
        reader = {'started_at': sealed + timedelta(seconds=15), 'commit': 'd' * 40,
                  'runner_id': 2, 'run_id': 55, 'completed_at': sealed + timedelta(seconds=45)}
        reports = {'producer': {'artifact': {'created_at': (sealed + timedelta(seconds=9)).isoformat()}},
                   'readback': {'artifact': {'created_at': (sealed + timedelta(seconds=40)).isoformat()}}}
        self.assertGreater(trial.verify_trial_clocks(proof, producer, reader, reports)
                           ['readback_seconds_before_t15'], 0)
        with self.assertRaises(ValueError):
            trial.verify_trial_clocks(proof, producer, dict(reader, runner_id=1), reports)
        with self.assertRaises(ValueError):
            trial.verify_trial_clocks(proof, producer, dict(reader, completed_at=datetime.fromisoformat(CUTOFF)
                                                           - timedelta(minutes=14)), reports)

    def test_one_race_score_metrics_and_their_digest_stay_inside_encryption(self):
        score = dict(schema='GORICAL_WEATHER_TRIAL_SCORE_V1', scope=trial.SCOPE, state='SCORED',
                     archive_commit='a' * 40, result_revision_sha256='b' * 64,
                     coverage={'paired_races': 1}, holds={},
                     scores={'control': {'log_loss': 1.25}}, half_lap={'control': {'mae': 1.4}},
                     evidence_sha256='e' * 64)
        root = Path(__file__).resolve().parents[1]
        day = '2026-12-03'
        with TemporaryDirectory() as output, patch.object(trial.codec, 'seal_evidence', return_value=b'cipher') as seal:
            safe = trial._save_score(root, Path(output), day, score, {'origin_sha256': 'a' * 64})
            self.assertEqual(seal.call_args.args[0]['score'], score)
            self.assertEqual((Path(output) / trial.SCORE).read_bytes(), b'cipher')
        self.assertEqual(safe['coverage'], {'paired_races': 1})
        self.assertFalse({'scores', 'half_lap', 'evidence_sha256'} & safe.keys())

    def test_study_jobs_are_protected_and_observation_jobs_remain_independent(self):
        path = Path(__file__).resolve().parents[1] / trial.weather.WORKFLOW
        text = path.read_text()
        for job, following in (('weather-trial-producer', 'weather-trial-readback'),
                               ('weather-trial-readback', 'weather-trial-score'),
                               ('weather-trial-score', None)):
            block = text.split(f'  {job}:\n', 1)[1]
            if following:
                block = block.split(f'  {following}:\n', 1)[0]
            self.assertIn("github.ref == 'refs/heads/main'", block)
            self.assertIn("github.ref_protected && github.run_attempt == '1'", block)
            self.assertIn('actions: read', block)
            self.assertNotIn('contents: write', block)
            self.assertIn('persist-credentials: false', block)
        self.assertEqual(trial.POLICY.producer_archive_members, (trial.MANIFEST, trial.SEALED))
        self.assertIn('needs: [weather-observation, weather-attest]', text)
