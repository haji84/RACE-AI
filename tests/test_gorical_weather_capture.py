"""Check prospective off-track weather evidence and the protected runner boundary."""

from datetime import datetime
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import weather_capture as weather
from race_ai.keirin_github_evidence_client import GitHubEvidenceError


RACE = {
    'race_id': '202612032802',
    'archive_commit': 'a' * 40,
    'original_sha256': 'b' * 64,
    'cutoff_at': '2026-12-03T09:07:00+09:00',
    'official_observed_at': '2026-12-03T01:40:00+09:00',
    'station': '44116',
}
POINTER = b'2026-12-03T08:20:00+09:00\n'
OBSERVED = '20261203082000'
TAKEN = '2026-12-03T08:31:35+09:00'
FIELDS = {
    'temp': [9.3, 0], 'humidity': [90, 0], 'wind': [1.1, 0],
    'windDirection': [11, 0], 'precipitation10m': [0.0, 0], 'precipitation1h': [0.0, 0],
}
ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github' / 'workflows' / 'keirin-gorical-research.yml'


def packet(rows=None):
    return json.dumps({OBSERVED: FIELDS} if rows is None else rows).encode()


class WeatherObservationTests(TestCase):
    def test_selects_real_shape_and_binds_observation_not_provider_publication(self):
        result = weather.capture_receipt(RACE, POINTER, packet(), TAKEN)

        self.assertEqual(result['observation']['observed_at'], '2026-12-03T08:20:00+09:00')
        self.assertEqual(result['observation']['wind_direction_code'], 11)
        self.assertEqual(result['observation']['humidity_pct'], 90)
        self.assertEqual(result['observation']['source_kind'], 'OFF_TRACK_OBSERVATION')
        self.assertEqual(result['seconds_observed_to_retrieved'], 695)
        self.assertEqual(result['seconds_before_t15'], 1225)
        self.assertEqual(result['race'], RACE)

    def test_pointer_cannot_be_bypassed_by_a_more_recent_unannounced_row(self):
        latest = dict(FIELDS, temp=[13, 0])
        result = weather.capture_receipt(RACE, POINTER, packet({OBSERVED: FIELDS, '20261203083000': latest}), TAKEN)

        self.assertEqual(result['observation']['temperature_c'], 9.3)

    def test_flags_invalid_fields_and_future_data_hold(self):
        bad_observations = (
            {OBSERVED: dict(FIELDS, humidity=[90, 1])},
            {OBSERVED: dict(FIELDS, wind=[2, False])},
            {OBSERVED: dict(FIELDS, temp=[True, 0])},
            {OBSERVED: dict(FIELDS, temp=[10 ** 1000, 0])},
            {OBSERVED: dict(FIELDS, windDirection=[17, 0])},
            {'20261203084000': FIELDS},
            {'20261203010000': FIELDS},
        )
        for rows in bad_observations:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                weather.capture_receipt(RACE, POINTER, packet(rows), TAKEN)

    def test_quality_hold_on_missing_latest_uses_qualified_earlier_tick(self):
        rows = {'20261203081000': FIELDS, OBSERVED: dict(FIELDS, humidity=[None, 1])}
        result = weather.capture_receipt(RACE, POINTER, packet(rows), TAKEN)

        self.assertEqual(result['observation']['observed_at'], '2026-12-03T08:10:00+09:00')

    def test_unmapped_venue_and_observation_after_gate_are_ineligible(self):
        cases = (
            (dict(RACE, race_id='202612033602'), TAKEN),
            (dict(RACE, station='44132'), TAKEN),
            (dict(RACE, official_observed_at='2026-12-03T08:31:36+09:00'), TAKEN),
            (RACE, '2026-12-03T08:52:01+09:00'),
        )
        for race, timestamp in cases:
            with self.subTest(race=race, timestamp=timestamp), self.assertRaises(ValueError):
                weather.capture_receipt(race, POINTER, packet(), timestamp)

    def test_official_index_row_requires_matching_retained_ciphertext(self):
        from race_ai import keirin_official_nationwide_records as records

        record = {'evidence_sha256': 'b' * 64, 'cutoff_at': RACE['cutoff_at'],
                  'observed_at': '2026-12-03T01:40:00+09:00'}
        with (patch.object(records, 'fetch_partial_head', return_value=RACE['archive_commit']),
              patch.object(records, 'RecordStore') as store):
            store.return_value.index = {'originals': {RACE['race_id']: record}}
            store.return_value.head = RACE['archive_commit']
            store.return_value.read_cipher.side_effect = ValueError('EVIDENCE_CIPHER_SHA')
            with self.assertRaisesRegex(ValueError, 'EVIDENCE_CIPHER_SHA'):
                weather._official_race(ROOT, RACE['race_id'])
            store.return_value.read_cipher.assert_called_once_with(record)

    def test_bounded_station_href_uses_observation_block(self):
        self.assertEqual(weather.station_url('44116', datetime.fromisoformat('2026-12-03T08:20:00+09:00')),
                         'https://www.jma.go.jp/bosai/amedas/data/point/44116/20261203_06.json')
        with self.assertRaises(ValueError):
            weather.station_url('44116/../meteo', datetime.fromisoformat('2026-12-03T08:20:00+09:00'))


class WeatherServerReceiptTests(TestCase):
    def verify(self, **overrides):
        arguments = {
            'captured_at': TAKEN,
            'official_cutoff_at': RACE['cutoff_at'],
            'producer_started_at': '2026-12-02T23:30:00Z',
            'producer_completed_at': '2026-12-02T23:32:02Z',
            'producer_artifact_at': '2026-12-02T23:31:38Z',
            'readback_started_at': '2026-12-02T23:32:07Z',
            'readback_completed_at': '2026-12-02T23:33:00Z',
            'readback_artifact_at': '2026-12-02T23:32:58Z',
        }
        arguments.update(overrides)
        return weather.verify_server_clocks(**arguments)

    def test_timing_uses_github_readback_job_and_artifact_not_local_clock_only(self):
        self.assertEqual(self.verify()['readback_seconds_before_t15'], 1140)
        for replacement in (
            dict(readback_completed_at='2026-12-02T23:52:01Z'),
            dict(producer_artifact_at='2026-12-02T23:31:01Z'),
            dict(producer_started_at='2026-12-02T23:32:00Z'),
            dict(readback_artifact_at='2026-12-02T23:32:03Z'),
        ):
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                self.verify(**replacement)

    def test_readback_recomputes_exact_packet_and_pinned_official_binding(self):
        receipt = weather.capture_receipt(RACE, POINTER, packet(), TAKEN)
        with patch.object(weather, '_official_race', return_value=RACE) as official:
            output = weather._verify_readback(ROOT, RACE['race_id'], receipt, POINTER, packet())
            official.assert_called_with(ROOT, RACE['race_id'], RACE['archive_commit'])
            self.assertEqual(output['race'], RACE)

            modified = packet({OBSERVED: dict(FIELDS, temp=[12.0, 0])})
            with self.assertRaisesRegex(ValueError, 'CAPTURE_REPRODUCTION_MISMATCH'):
                weather._verify_readback(ROOT, RACE['race_id'], receipt, POINTER, modified)

    def test_retries_only_expected_metadata_delay_for_the_original_attempt(self):
        transient = GitHubEvidenceError('GITHUB_EVIDENCE_NAMED_OBJECT_MISSING_OR_AMBIGUOUS')
        denied = GitHubEvidenceError('GITHUB_EVIDENCE_HTTP_403')
        with patch.object(weather, 'GitHubEvidenceClient') as clients, patch.object(weather, 'sleep') as pause:
            response = clients.return_value.read_run_bundle
            response.side_effect = (transient, {'producer': {}, 'readback': {}})
            self.assertEqual(weather._server_packets('1234'), {'producer': {}, 'readback': {}})
            pause.assert_called_once_with(5)
            response.assert_called_with('1234', policy=weather.POLICY, attempt=1)
            response.reset_mock(side_effect=True)
            pause.reset_mock()
            response.side_effect = denied
            with self.assertRaises(GitHubEvidenceError):
                weather._server_packets('1234')
            response.assert_called_once()
            pause.assert_not_called()

    def test_workflow_uses_protected_read_only_jobs_and_skips_official_replay(self):
        config = WORKFLOW.read_text()
        official = config.split('  official-replay:\n', 1)[1].split('    permissions:', 1)[0]
        weather_jobs = config.split('  weather-observation:\n', 1)[1]

        self.assertIn("inputs.weather_race_id == ''", official)
        self.assertIn("github.ref == 'refs/heads/main' && github.ref_protected", weather_jobs)
        self.assertIn('needs: weather-observation', weather_jobs)
        self.assertIn('needs: [weather-observation, weather-readback]', weather_jobs)
        self.assertNotIn('contents: write', weather_jobs)
        self.assertNotIn('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', weather_jobs)
