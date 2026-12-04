"""Check prospective off-track weather evidence and the protected runner boundary."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import weather_capture as weather
from race_ai.keirin_github_evidence_client import GitHubEvidenceError
from research.chatgpt_dt_r1.policy import digest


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

    def test_expired_race_does_not_make_a_second_provider_request(self):
        before = datetime.fromisoformat('2026-12-03T08:51:59+09:00')
        after = datetime.fromisoformat('2026-12-03T08:52:01+09:00')
        with (patch.object(weather, '_official_race', return_value=RACE),
              patch.object(weather, '_now', side_effect=(before, after, after)),
              patch.object(weather, '_http_read', return_value=POINTER) as request):
            with self.assertRaisesRegex(ValueError, 'RACE_ALREADY_DUE'):
                weather._capture(ROOT, RACE['race_id'], ROOT)
            request.assert_called_once_with(f'{weather.JMA}/{weather.POINTER}', 80)

    def test_bounded_station_href_uses_observation_block(self):
        self.assertEqual(weather.station_url('44116', datetime.fromisoformat('2026-12-03T08:20:00+09:00')),
                         'https://www.jma.go.jp/bosai/amedas/data/point/44116/20261203_06.json')
        with self.assertRaises(ValueError):
            weather.station_url('44116/../meteo', datetime.fromisoformat('2026-12-03T08:20:00+09:00'))


class WeatherAutomaticCaptureTests(TestCase):
    def parent(self, **changes):
        repo = {'id': 1416489937, 'full_name': 'haji84/RACE-AI'}
        return dict({
            'id': 1234, 'head_sha': 'c' * 40, 'head_branch': 'main', 'event': 'schedule',
            'path': '.github/workflows/keirin-gorical-shadow.yml', 'run_attempt': 1,
            'created_at': '2026-12-02T23:07:00Z',
            'status': 'in_progress', 'repository': repo, 'head_repository': repo,
        }, **changes)

    def test_exact_scheduled_p1_event_requires_repo_branch_head_and_first_attempt(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'event.json'
            for change in ({}, {'event': 'workflow_dispatch'}, {'head_sha': 'e' * 40},
                           {'head_branch': 'topic'}, {'run_attempt': 2}, {'status': 'completed'},
                           {'repository': {'id': 19, 'full_name': 'other/repo'}}):
                with self.subTest(change=change):
                    payload = {'action': 'in_progress', 'workflow_run': self.parent(**change)}
                    path.write_text(json.dumps(payload))
                    if change:
                        with self.assertRaises(ValueError):
                            weather._p1_trigger(path, 'c' * 40)
                    else:
                        observed = weather._p1_trigger(path, 'c' * 40)
                        self.assertEqual(observed['run_id'], 1234)
                        self.assertEqual(observed['head_sha'], 'c' * 40)

    def test_automatic_readback_reproduces_selected_race_and_exact_parent(self):
        trigger = {'run_id': 1234, 'head_sha': 'c' * 40, 'created_at': '2026-12-02T23:07:00+00:00'}
        selection = {'p1': trigger, 'selected_at': '2026-12-03T08:08:00+09:00'}
        receipt = weather.capture_receipt(RACE, POINTER, packet(), TAKEN, selection=selection)
        rows = {RACE['race_id']: dict(RACE, observed_at=RACE['official_observed_at'])}
        with (patch.object(weather, '_official_store') as archive,
              patch.object(weather, '_bound_race', return_value=RACE)):
            archive.return_value.index = {'originals': rows}
            output = weather._verify_readback(ROOT, RACE['race_id'], receipt, POINTER, packet(), trigger)
            self.assertEqual(output['race']['race_id'], RACE['race_id'])
            with self.assertRaisesRegex(ValueError, 'P1_SELECTION_MISMATCH'):
                weather._verify_readback(ROOT, RACE['race_id'], receipt, POINTER, packet(), dict(trigger, run_id=4321))
            rows['202612032801'] = {'cutoff_at': '2026-12-03T08:43:00+09:00',
                                    'observed_at': RACE['official_observed_at']}
            with self.assertRaisesRegex(ValueError, 'RACE_SELECTION_MISMATCH'):
                weather._verify_readback(ROOT, RACE['race_id'], receipt, POINTER, packet(), trigger)

    def test_server_identity_cannot_substitute_the_official_parent(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'event.json'
            path.write_text(json.dumps({'action': 'in_progress', 'workflow_run': self.parent()}))
            binding = weather._p1_trigger(path, 'c' * 40)
        with patch.object(weather, 'GitHubEvidenceClient') as client:
            reply = client.return_value.json
            reply.return_value = self.parent(status='completed')
            weather._verify_trigger(binding)
            self.assertEqual([call.args[0] for call in reply.call_args_list],
                             ['/actions/runs/1234/attempts/1', '/actions/runs/1234'])
            reply.return_value = self.parent(created_at='2026-12-02T23:11:00Z')
            with self.assertRaises(ValueError):
                weather._verify_trigger(binding)

    def test_p1_creation_uses_the_run_clock_and_preserves_exact_attempt_trust(self):
        run = self.parent(created_at='2026-12-03T22:52:49Z')
        attempt = dict(run, created_at='2026-12-03T22:52:50Z')
        binding = weather._p1_binding(run, 'c' * 40, 'in_progress')
        run_path = '/actions/runs/1234'
        with patch.object(weather, 'GitHubEvidenceClient') as client:
            reply = client.return_value.json
            reply.side_effect = {run_path: run, run_path + '/attempts/1': attempt}.__getitem__
            self.assertTrue(weather._verify_trigger(binding))
            with self.assertRaisesRegex(ValueError, 'P1_SERVER_MISMATCH'):
                weather._verify_trigger(dict(binding, created_at='2026-12-03T22:52:50+00:00'))
            for invalid in (dict(attempt, run_attempt=2), dict(attempt, id=4321),
                            dict(attempt, head_sha='d' * 40), dict(attempt, status='queued')):
                reply.side_effect = {run_path: run, run_path + '/attempts/1': invalid}.__getitem__
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    weather._verify_trigger(binding)

    def test_legacy_sealed_capture_keeps_its_exact_attempt_clock(self):
        run = self.parent()
        binding = weather._p1_binding(run, 'c' * 40, 'in_progress')
        with patch.object(weather, 'GitHubEvidenceClient') as client:
            reply = client.return_value.json
            reply.return_value = run
            self.assertTrue(weather._verify_trigger(binding, legacy_attempt_clock=True))
            reply.assert_called_once_with('/actions/runs/1234/attempts/1')
            with self.assertRaisesRegex(ValueError, 'P1_SERVER_MISMATCH'):
                weather._verify_trigger(dict(binding, created_at='2026-12-02T23:07:01+00:00'),
                                        legacy_attempt_clock=True)

    def test_completed_automatic_p1_requires_the_executed_freeze_step(self):
        event = self.parent(event='workflow_run', status='completed', conclusion='success')
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'event.json'
            path.write_text(json.dumps({'action': 'completed', 'workflow_run': event}))
            binding = weather._p1_trigger(path, 'c' * 40)
            self.assertEqual(binding['event'], 'workflow_run')
            path.write_text(json.dumps({'action': 'completed', 'workflow_run': dict(event, event='workflow_dispatch')}))
            with self.assertRaises(ValueError):
                weather._p1_trigger(path, 'c' * 40)

        step = {'name': 'Freeze the earliest eligible GORICAL shadow cases', 'status': 'completed', 'conclusion': 'success'}
        freeze = {'name': 'freeze', 'run_id': 1234, 'run_attempt': 1, 'head_sha': 'c' * 40,
                  'status': 'completed', 'conclusion': 'success', 'steps': [step]}
        with patch.object(weather, 'GitHubEvidenceClient') as client:
            reply = client.return_value.json
            reply.side_effect = [event, event, {'total_count': 1, 'jobs': [freeze]}]
            weather._verify_trigger(binding)
            self.assertEqual(reply.call_args_list[-1].args[0], '/actions/runs/1234/attempts/1/jobs?per_page=100')
            step['conclusion'] = 'skipped'
            reply.side_effect = [event, event, {'total_count': 1, 'jobs': [freeze]}]
            with self.assertRaisesRegex(ValueError, 'P1_FREEZE_NOT_VERIFIED'):
                weather._verify_trigger(binding)

    def test_verified_skipped_freeze_is_only_a_successful_capture_noop(self):
        parent = self.parent(event='workflow_run', status='completed', conclusion='success')
        steps = [
            {'name': 'Confirm the triggering official capture job completed successfully',
             'status': 'completed', 'conclusion': 'success'},
            {'name': 'Freeze the earliest eligible GORICAL shadow cases',
             'status': 'completed', 'conclusion': 'skipped'},
        ]
        freeze = {'name': 'freeze', 'run_id': 1234, 'run_attempt': 1, 'head_sha': 'c' * 40,
                  'status': 'completed', 'conclusion': 'success', 'steps': steps}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            event = root / 'event.json'
            event.write_text(json.dumps({'action': 'completed', 'workflow_run': parent}))
            args = ['--repo', str(ROOT), '--race-id', '']
            with (patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'workflow_run', 'GITHUB_EVENT_PATH': str(event),
                                         'GITHUB_OUTPUT': str(root / 'outputs')}),
                  patch.object(weather, '_trusted_job', return_value=('5555', 'c' * 40)),
                  patch.object(weather.subprocess, 'check_output', return_value='c' * 40),
                  patch.object(weather, 'GitHubEvidenceClient') as client,
                  patch.object(weather, '_official_store') as official,
                  patch.object(weather, '_http_read') as request,
                  patch.object(weather, '_attest') as attest):
                query = client.return_value.json
                query.side_effect = [parent, parent, {'total_count': 1, 'jobs': [freeze]}]
                with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
                    self.assertEqual(weather.main(['capture', *args, '--output', str(root / 'artifact')]), 0)
                self.assertEqual(json.loads(output.getvalue()), {'state': 'GORICAL_WEATHER_P1_SOURCE_NOT_READY'})
                self.assertFalse((root / 'artifact').exists())
                self.assertFalse((root / 'outputs').exists())
                query.side_effect = [parent, parent, {'total_count': 1, 'jobs': [freeze]}]
                with redirect_stderr(StringIO()) as error:
                    self.assertEqual(weather.main(['attest', *args]), 2)
                self.assertEqual(json.loads(error.getvalue())['reason'], 'GORICAL_WEATHER_P1_FREEZE_NOT_VERIFIED')
                attest.assert_not_called()
                official.assert_not_called()
                request.assert_not_called()

    def test_capture_source_not_ready_does_not_admit_missing_failed_or_wrong_step_evidence(self):
        parent = self.parent(event='workflow_run', status='completed', conclusion='success')
        trigger = weather._p1_binding(parent, 'c' * 40, 'completed')
        source = {'name': 'Confirm the triggering official capture job completed successfully',
                  'status': 'completed', 'conclusion': 'success'}
        skipped = {'name': 'Freeze the earliest eligible GORICAL shadow cases',
                   'status': 'completed', 'conclusion': 'skipped'}
        freeze = {'name': 'freeze', 'run_id': 1234, 'run_attempt': 1, 'head_sha': 'c' * 40,
                  'status': 'completed', 'conclusion': 'success', 'steps': [source, skipped]}
        for bad in (dict(freeze, steps=[skipped]), dict(freeze, steps=[dict(source, conclusion='failure'), skipped]),
                    dict(freeze, steps=[source, dict(skipped, conclusion='failure')]),
                    dict(freeze, steps=[source, skipped, skipped]), dict(freeze, run_attempt=2),
                    dict(freeze, run_id=999), dict(freeze, head_sha='a' * 40)):
            with self.subTest(bad=bad), patch.object(weather, 'GitHubEvidenceClient') as client:
                client.return_value.json.side_effect = [parent, parent, {'total_count': 1, 'jobs': [bad]}]
                with self.assertRaisesRegex(ValueError, 'P1_FREEZE_NOT_VERIFIED'):
                    weather._verify_trigger(trigger, allow_source_not_ready=True)

    def test_only_nearby_future_mapped_registered_races_are_selected(self):
        active = datetime.fromisoformat('2026-12-03T08:07:00+09:00')
        table = {
            '202612033601': {'cutoff_at': '2026-12-03T08:48:00+09:00', 'observed_at': TAKEN},
            '202612032801': {'cutoff_at': '2026-12-03T08:20:00+09:00', 'observed_at': RACE['official_observed_at']},
            '202612032802': dict(RACE, observed_at=RACE['official_observed_at']),
            '202612032803': {'cutoff_at': '2026-12-03T10:00:00+09:00', 'observed_at': RACE['official_observed_at']},
            '202612042801': {'cutoff_at': '2026-12-04T08:25:00+09:00', 'observed_at': RACE['official_observed_at']},
        }
        self.assertEqual(weather._nearby_race(table, active), '202612032802')
        table.pop('202612032802')
        self.assertIsNone(weather._nearby_race(table, active))

    def test_study_capture_prefers_reserve_and_readback_reconstructs_both_rules(self):
        trigger = {'run_id': 1234, 'head_sha': 'c' * 40, 'created_at': '2026-12-02T23:07:00+00:00'}
        selected = datetime.fromisoformat('2026-12-03T08:27:00+09:00')
        near = dict(RACE, race_id='202612032801', cutoff_at='2026-12-03T08:48:00+09:00')
        rows = {row['race_id']: dict(row, observed_at=row['official_observed_at']) for row in (near, RACE)}
        with (patch.object(weather, '_official_store') as archive,
              patch.object(weather, '_bound_race', side_effect=lambda _, race: RACE if race == RACE['race_id'] else near),
              patch.object(weather, '_now', return_value=selected),
              patch.object(weather, '_http_read', side_effect=(POINTER, packet())),
              patch.object(weather, '_write')):
            archive.return_value.index = {'originals': rows}
            capture = weather._capture(ROOT, '', ROOT, trigger)
            self.assertEqual(capture['race'], RACE)
            self.assertEqual(capture['p1_selection'], {'p1': trigger, 'selected_at': selected.isoformat(),
                                                      'rule': 'prefer_12_min_before_t15_v1'})
            self.assertEqual(weather._verify_readback(ROOT, RACE['race_id'], capture, POINTER, packet(), trigger)['race'],
                             RACE)
            historical = weather.capture_receipt(
                near, POINTER, packet(), TAKEN, selection={'p1': trigger, 'selected_at': selected.isoformat()})
            prior = weather._verify_readback(ROOT, near['race_id'], historical, POINTER, packet(), trigger)
            self.assertEqual(prior['capture_sha256'], digest(historical))
            capture['p1_selection']['rule'] = 'unreviewed_other_rule'
            with self.assertRaisesRegex(ValueError, 'P1_SELECTION_MISMATCH'):
                weather._verify_readback(ROOT, RACE['race_id'], capture, POINTER, packet(), trigger)

    def test_reserve_is_inclusive_bounded_and_has_existing_fallback(self):
        rule = 'prefer_12_min_before_t15_v1'
        selected = datetime.fromisoformat('2026-12-09T08:00:00+09:00')
        rows = {f'20261209280{race}': {'cutoff_at': f'2026-12-09T{cutoff}+09:00',
                                    'observed_at': '2026-12-09T07:50:00+09:00'}
                for race, cutoff in ((1, '08:26:59'), (2, '08:27:00'), (3, '09:15:01'))}
        self.assertEqual(weather._nearby_race(rows, selected, rule=rule), '202612092802')
        rows.pop('202612092802')
        self.assertEqual(weather._nearby_race(rows, selected, rule=rule), '202612092801')
        self.assertEqual(weather._selection_rule(selected), rule)
        self.assertIsNone(weather._selection_rule(datetime.fromisoformat('2026-12-10T08:00:00+09:00')))
        self.assertIsNone(weather._selection_rule(datetime.fromisoformat('2026-12-02T08:00:00+09:00')))

    def test_only_a_new_fallback_receipt_admits_an_additional_mapped_venue(self):
        trigger = {'run_id': 1234, 'head_sha': 'c' * 40, 'created_at': '2026-12-02T23:07:00+00:00'}
        row = dict(RACE, race_id='202612037402', station='74182', cutoff_at='2026-12-03T08:55:00+09:00')
        unknown = dict(row, race_id='202612039902', cutoff_at='2026-12-03T08:50:00+09:00')
        selected_at = datetime.fromisoformat(TAKEN)
        rows = {value['race_id']: dict(value, observed_at=value['official_observed_at']) for value in (row, unknown)}
        with (patch.object(weather, '_official_store') as archive,
              patch.object(weather, '_bound_race', return_value=row),
              patch.object(weather, '_now', return_value=selected_at),
              patch.object(weather, '_http_read', side_effect=(POINTER, packet())) as request,
              patch.object(weather, '_write')):
            archive.return_value.index = {'originals': rows}
            capture = weather._capture(ROOT, '', ROOT, trigger)
            self.assertEqual(capture['race'], row)
            self.assertEqual(capture['p1_selection'], {
                'p1': trigger, 'selected_at': selected_at.isoformat(), 'rule': 'mapped_venue_fallback_v2',
            })
            self.assertEqual(request.call_args.args[0],
                             f'{weather.JMA}/point/74182/20261203_06.json')
            self.assertIsNone(weather._nearby_race(rows, selected_at, rule='prefer_12_min_before_t15_v1'))
            proof = weather._verify_readback(ROOT, row['race_id'], capture, POINTER, packet(), trigger)
            self.assertEqual(proof['capture_sha256'], digest(capture))
            old_capture = weather.capture_receipt(row, POINTER, packet(), TAKEN, selection={
                'p1': trigger, 'selected_at': selected_at.isoformat(), 'rule': 'mapped_venue_fallback_v1',
            })
            rows['202612032302'] = dict(row, cutoff_at='2026-12-03T08:52:00+09:00',
                                       observed_at=row['official_observed_at'])
            self.assertEqual(weather._nearby_race(rows, selected_at, rule='mapped_venue_fallback_v2'),
                             '202612032302')
            old = weather._verify_readback(ROOT, row['race_id'], old_capture, POINTER, packet(), trigger)
            self.assertEqual(old['capture_sha256'], digest(old_capture))
            rows.pop('202612032302')
            rows[RACE['race_id']] = dict(RACE, observed_at=RACE['official_observed_at'])
            with self.assertRaisesRegex(ValueError, 'RACE_SELECTION_MISMATCH'):
                weather._verify_readback(ROOT, row['race_id'], capture, POINTER, packet(), trigger)

    def test_added_venues_have_exact_station_identifiers_and_fallback_scope(self):
        selected = datetime.fromisoformat('2026-12-05T08:07:00+09:00')
        for venue, station in (('23', '45061'), ('55', '65042'), ('61', '66501')):
            race = f'20261205{venue}01'
            rows = {race: dict(cutoff_at='2026-12-05T08:57:00+09:00',
                               observed_at='2026-12-05T05:17:00+09:00')}
            with self.subTest(venue=venue):
                self.assertEqual(weather._station_for(race), station)
                self.assertEqual(weather._nearby_race(rows, selected, rule='mapped_venue_fallback_v2'), race)
                self.assertIsNone(weather._nearby_race(rows, selected, rule='mapped_venue_fallback_v1'))
                self.assertFalse(weather._is_humidity_study_race(race))

    def test_added_weather_venues_are_outside_the_registered_humidity_trial(self):
        for race, eligible in (('202612032801', True), ('202612092812', True), ('202612027401', False),
                               ('202612047401', False), ('202612048601', False), ('202612102801', False)):
            with self.subTest(race=race):
                self.assertEqual(weather._is_humidity_study_race(race), eligible)
        config = WORKFLOW.read_text()
        trial_gate = config.split('  weather-trial-producer:\n', 1)[1].split('    permissions:', 1)[0]
        self.assertIn("needs.weather-observation.outputs.humidity_study == 'true'", trial_gate)

    def test_automatic_no_candidate_never_requests_weather(self):
        trigger = {'run_id': 1234, 'head_sha': 'c' * 40, 'created_at': '2026-12-02T23:07:00+00:00'}
        with (patch.object(weather, '_official_store') as archive,
              patch.object(weather, '_now', return_value=datetime.fromisoformat('2026-12-03T08:07:01+09:00')),
              patch.object(weather, '_http_read') as request):
            archive.return_value.index = {'originals': {}}
            held = weather._capture(ROOT, '', ROOT, trigger)
            self.assertEqual(held['state'], 'GORICAL_WEATHER_NO_NEARBY_OFFICIAL_RACE')
            request.assert_not_called()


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
        weather_jobs = config.split('  weather-observation:\n', 1)[1].split('  weather-trial-producer:\n', 1)[0]

        self.assertIn("inputs.weather_race_id == ''", official)
        self.assertIn("github.ref == 'refs/heads/main' && github.ref_protected", weather_jobs)
        self.assertIn("workflows: ['GORICAL protected P1 shadow']", config)
        self.assertIn('types: [in_progress, completed]', config)
        self.assertIn("github.event.workflow_run.event == 'schedule'", weather_jobs)
        self.assertIn("github.event.workflow_run.event == 'workflow_run'", weather_jobs)
        self.assertIn("format('-weather-p1-signal-{0}', github.run_id)", config)
        self.assertIn('group: gorical-weather-observation', weather_jobs)
        self.assertIn('queue: max', weather_jobs)
        self.assertIn("steps.observation.outputs.ready == 'true'", weather_jobs)
        self.assertIn('needs: weather-observation', weather_jobs)
        self.assertIn('needs: [weather-observation, weather-readback]', weather_jobs)
        self.assertNotIn('contents: write', weather_jobs)
        self.assertNotIn('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', weather_jobs)
