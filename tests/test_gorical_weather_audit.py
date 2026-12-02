from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from race_ai import keirin_official_nationwide_records as records
from race_ai.gorical.weather_audit import run_weather_audit
from research.chatgpt_dt_r1.venues import VenueStore


DAY = '2026-12-02'
PIN = 'a' * 40
CUTOFF = '2026-12-02T10:30:00+09:00'
CAPTURE = '2026-12-02T10:00:00+09:00'
VERIFIED = '2026-12-02T10:10:00+09:00'
RACE = '202612022801'


def page(code, content, html=''):
    body = json.dumps(content)
    return (f'<html><body><script>var jsonData = {{}};jsonData["{code}"] = {body};</script>'
            f'{html}</body></html>').encode()


def case(weather, clock=VERIFIED):
    detail_raw = page('SC0201', {'C0201data': {'weather': weather, 'private_id': RACE}},
                      '<p>気温：12.7 ℃</p><script>var label = "風向";</script><template><p>湿度</p></template>')
    list_raw = page('SJ0301', {'kaisaiDayList': []}, '<p>天候</p><p>雨天のご案内</p>')
    args = dict(detail_raw=detail_raw, detail_sha256=sha256(detail_raw).hexdigest(), detail_observed_at=CAPTURE,
                list_raw=list_raw, list_sha256=sha256(list_raw).hexdigest(), list_observed_at=CAPTURE)
    snapshot = dict(race_id=RACE, published_cutoff_at=CUTOFF, as_of=CAPTURE,
                    cutoff_source={'bytes_sha256': args['detail_sha256'], 'captured_at': CAPTURE})
    payload = dict(race_id=RACE, snapshot=snapshot, baseline_arguments={'card_arguments': args})
    proof = dict(race_id=RACE, official_cutoff_at=CUTOFF, latest_server_evidence_at=clock,
                 state='GITHUB_PRE_CUTOFF_ORIGIN_VERIFIED')
    admitted = dict(race_id=RACE, snapshot=snapshot, origin_receipts={'baseline_origin': proof})
    meta = dict(race_id=RACE, cutoff_at=CUTOFF)
    return payload, admitted, meta


class GoricalWeatherAuditTests(unittest.TestCase):
    def _run(self, weather, *, verified=VERIFIED, change=None, failed_admission=False, include_race_distance=False):
        payload, admitted, meta = case(weather, verified)
        if change is not None:
            change(payload, admitted, meta)
        store = SimpleNamespace(head=PIN, index={'originals': {RACE: meta}}, read=lambda *_: payload)
        config = dict(side_effect=ValueError('private error')) if failed_admission else dict(return_value=(admitted, {}))
        with (patch.object(records, 'RecordStore', return_value=store),
              patch.object(records, 'prefetch_original_sources') as prefetch,
              patch.object(records, 'admit_original', **config)):
            report = run_weather_audit(Path('.'), DAY, PIN, b'fixture',
                                       **({'include_race_distance': True} if include_race_distance else {}))
        prefetch.assert_called_once_with(store, [RACE])
        return report

    def test_report_keeps_only_aggregate_structure_clock_and_label_counts(self):
        report = self._run({'temperature_c': 12.7, 'windSpeed': 3, 'observed_at': CAPTURE})
        self.assertEqual(report['archive_commit'], PIN)
        self.assertEqual(report['coverage']['audited_races'], 1)
        detail = report['detail']
        self.assertEqual(detail['races_with_structured_fields'], {'weather': 1, 'temperature': 1, 'wind_speed': 1})
        self.assertEqual(detail['races_with_static_labels'], {'temperature': 1})
        self.assertEqual(detail['races_with_unit_and_observation_candidates'], {'temperature': 1})
        self.assertEqual(report['list']['races_with_static_labels'], {'weather': 1})
        self.assertEqual(report['admitted_weather_inputs'], 0)
        self.assertNotIn('programmed_distance', report)
        for private in (RACE, '12.7', CAPTURE, 'private_id'):
            self.assertNotIn(private, json.dumps(report))

    def test_unit_and_same_object_observation_are_required_by_capture_clock(self):
        for weather in (
            {'temperature_c': 12.7},
            {'temperature_c': 12.7, 'observed_at': '2026-12-02T10:01:00+09:00'},
            {'temperature_c': 12.7, 'observed_at': '2026-12-02T09:40:00'},
            {'temperature_c': '---', 'observed_at': CAPTURE},
            {'value': {'temperature_c': 12.7}, 'observed_at': CAPTURE},
            {'temperature': 12.7, 'observed_at': CAPTURE},
        ):
            with self.subTest(weather=weather):
                report = self._run(weather)
                self.assertEqual(report['coverage']['audited_races'], 1)
                self.assertEqual(report['detail']['races_with_unit_and_observation_candidates'], {})

    def test_unverified_or_late_records_never_contribute_weather_markers(self):
        for kwargs, outcome in (
            ({'failed_admission': True}, 'source_proof_or_read_held'),
            ({'verified': '2026-12-02T10:15:01+09:00'}, 'source_verified_after_t15'),
            ({'change': lambda payload, _admitted, _meta:
              payload['baseline_arguments']['card_arguments'].update(detail_raw=b'<html></html>')}, 'capture_binding_held'),
            ({'change': lambda _payload, _admitted, meta:
              meta.update(cutoff_at='2026-12-02T11:30:00+09:00')}, 'capture_binding_held'),
        ):
            with self.subTest(outcome=outcome):
                report = self._run({'temperature_c': 12.7, 'observed_at': CAPTURE}, **kwargs)
                self.assertEqual(report['coverage'][outcome], 1)
                self.assertEqual(report['coverage']['audited_races'], 0)
                self.assertEqual(report['detail']['races_with_structured_fields'], {})
                self.assertNotIn('private error', json.dumps(report))

    def test_native_datetime_capture_is_supported(self):
        def clock_as_datetime(payload, _admitted, _meta):
            args = payload['baseline_arguments']['card_arguments']
            args['list_observed_at'] = datetime.fromisoformat(args['list_observed_at'])
            args['detail_observed_at'] = datetime.fromisoformat(args['detail_observed_at'])

        report = self._run({}, change=clock_as_datetime)
        self.assertEqual(report['coverage']['audited_races'], 1)


    def test_programmed_distance_uses_the_admitted_detail_and_timely_geometry(self):
        def distance_detail(payload, _admitted, _meta):
            raw = page('SC0201', {'resultCd': 0, 'C0201data': {
                'selRaceNo': 1, 'txtEventDate': '2026/12/02', 'kyori': '2,025', 'syukai': '5',
            }}, '<script src="/sp/static/js/SC0201_v.js"></script>')
            source_sha = sha256(raw).hexdigest()
            payload['baseline_arguments']['card_arguments'].update(detail_raw=raw, detail_sha256=source_sha)
            payload['snapshot']['cutoff_source']['bytes_sha256'] = source_sha

        with patch.object(VenueStore, 'load') as load:
            features = load.return_value.features
            features.return_value = {'venue_circumference_m': 400.0}
            report = self._run({}, change=distance_detail, include_race_distance=True)
        features.assert_called_once_with('28', DAY, '2026-12-02T01:15:00+00:00')
        self.assertEqual(report['coverage']['audited_races'], 1)
        self.assertEqual(report['programmed_distance'], {
            'verified_races': 1, 'holds': {}, 'scheduled_lap_counts': {5: 1},
            'scheduled_races_over_two_laps': 1, 'distance_m_range': [2025, 2025],
            'races_with_timely_nominal_geometry': 1,
            'distance_beyond_two_laps_m_range': [1225.0, 1225.0],
        })
        self.assertNotIn(RACE, json.dumps(report))

    def test_programmed_distance_holds_do_not_disable_other_audit_or_read_late_detail(self):
        with patch.object(VenueStore, 'load') as load:
            unbound = self._run({}, include_race_distance=True)
            late = self._run({}, verified='2026-12-02T10:15:01+09:00', include_race_distance=True)
        load.return_value.features.assert_not_called()
        self.assertEqual(unbound['coverage']['audited_races'], 1)
        self.assertEqual(unbound['programmed_distance']['verified_races'], 0)
        self.assertEqual(unbound['programmed_distance']['holds'], {'HEADER_BINDING': 1})
        self.assertEqual(unbound['programmed_distance']['distance_beyond_two_laps_m_range'], None)
        self.assertEqual(late['coverage']['source_verified_after_t15'], 1)
        self.assertEqual(late['programmed_distance']['verified_races'], 0)
        self.assertEqual(late['programmed_distance']['holds'], {})
