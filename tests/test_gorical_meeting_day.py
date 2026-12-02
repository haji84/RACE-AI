"""Synthetic authenticated-artifact fixtures for the scheduled meeting ordinal."""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from unittest import TestCase

from race_ai import keirin_official_nationwide_records as records
from race_ai.gorical.meeting_day import verified_scheduled_meeting_day
from tests.test_keirin_form_canary_origin import replace_report
from tests.test_keirin_github_origin_evidence import HEAD, RUN_ID, evidence_fixture
from tests.test_keirin_official_schedule import meeting, page, venue
from tests.test_keirin_official_sp_receipt import detail_data, html, list_data


def fixture(*, day='2030-01-15', start='2030-01-14', end='2030-01-16', label='2日目', race_no=1):
    race = date.fromisoformat(day)
    at = datetime.fromisoformat(f'{day}T02:00:00+00:00')
    cutoff = f'{day}T12:47:00+09:00'
    calendar = page([venue(98, [meeting(start, end)])], year=day[:4], month=day[5:7])
    listing = list_data()
    group = listing['SJ0301']['kaisaiDayList'][1]
    group['strKaisaiNitijName'] = f'{label}({race.month}/{race.day})'
    # Relative list position is not evidence of the scheduled day index.
    listing['SJ0301']['kaisaiDayList'] = [group]
    raw_list = html(listing)
    detail = detail_data()
    detail['SC0201']['C0201data'].update(txtEventDate=race.strftime('%Y/%m/%d'),
                                         aftBetDate=race.strftime('%Y%m%d') + '1247', selRaceNo=race_no)
    raw_detail = html(detail)
    args = dict(expected_day=day, venue_code=98, race_number=race_no,
                list_raw=raw_list, list_sha256=sha256(raw_list).hexdigest(),
                list_observed_at=at + timedelta(minutes=1),
                detail_raw=raw_detail, detail_sha256=sha256(raw_detail).hexdigest(),
                detail_observed_at=at + timedelta(minutes=2),
                calendar_receipt=dict(raw_bytes=calendar, expected_sha256=sha256(calendar).hexdigest(),
                                      observed_at=at))
    rid = race.strftime('%Y%m%d') + f'98{race_no:02d}'
    snapshot = dict(race_id=rid, published_cutoff_at=cutoff, as_of=(at + timedelta(minutes=3)).isoformat(),
                    cutoff_source=dict(bytes_sha256=args['detail_sha256'],
                                       captured_at=args['detail_observed_at'].isoformat()))
    baseline = dict(race_id=rid, published_cutoff_at=cutoff, generated_at=(at + timedelta(minutes=4)).isoformat(),
                    source_facts_sha256=records.model.digest(snapshot), prediction_sha256='a' * 64)
    payload = dict(schema=records.PRE_SCHEMA, day_jst=day, race_id=rid,
                   producer_run_id=str(RUN_ID), producer_commit=HEAD, baseline_cipher_sha256='b' * 64,
                   baseline=baseline, baseline_sealed_at=(at + timedelta(minutes=5)).isoformat(),
                   snapshot=snapshot, baseline_arguments=dict(card_arguments=args))
    meta = dict(kind='original', race_id=rid, cutoff_at=cutoff, producer_run_id=str(RUN_ID),
                producer_commit=HEAD, cipher_sha256='c' * 64, baseline_cipher_sha256='b' * 64,
                observed_at=(at + timedelta(minutes=6)).isoformat())
    bind_plaintext(payload, meta)
    packet = evidence_fixture()[0]
    packet['run']['created_at'] = (at - timedelta(minutes=10)).strftime('%Y-%m-%dT%H:%M:%SZ')
    packet['job'].update(name=records.POLICY.producer_job_name,
                         started_at=(at - timedelta(minutes=5)).strftime('%Y-%m-%dT%H:%M:%SZ'),
                         completed_at=f'{day}T03:32:00Z')
    packet['artifact'].update(name=records.POLICY.producer_artifact_name.format(run_id=RUN_ID),
                              created_at=f'{day}T02:12:00Z')
    report = {
        'schema': 'RACE_AI_KEIRIN_GITHUB_ONLY_LIVE_AB_DAY_V1', 'day_jst': day,
        'new_A_B_sealed': 1, 'new_A_B_git_archived': 1,
        'new_encrypted_originals': [dict(race_id=rid, cipher_sha256=meta['baseline_cipher_sha256'],
                                         evidence_cipher_sha256=meta['cipher_sha256'],
                                         baseline_prediction_sha256=baseline['prediction_sha256'])],
    }
    replace_report(packet, 'summary.json', report)
    return payload, meta, packet, report


def bind_plaintext(payload, meta):
    meta['evidence_sha256'] = sha256(records.history._canonical(records.wire(payload))).hexdigest()


class GoricalMeetingDayTests(TestCase):
    def test_normal_bound_day_uses_exact_server_cutoff_and_not_list_position(self):
        payload, meta, packet, _ = fixture()
        self.assertEqual(verified_scheduled_meeting_day(payload, meta, packet), 2)

    def test_rejection_stage_reports_only_bounded_public_values(self):
        from race_ai.gorical.meeting_day import MeetingDayEvidenceHold

        for stage in (
            'ORIGINAL_IDENTITY', 'WRAPPER_SHA', 'PRODUCER_RECEIPT',
            'PRODUCER_WRAPPER_BINDING', 'SOURCE_CLOCKS',
            'OFFICIAL_LIST_OR_DETAIL', 'CALENDAR_RANGE_OR_DAY_LABEL',
        ):
            with self.subTest(stage=stage):
                label = '3日目' if stage == 'CALENDAR_RANGE_OR_DAY_LABEL' else '2日目'
                payload, meta, packet, report = fixture(label=label)
                args = payload['baseline_arguments']['card_arguments']
                if stage == 'ORIGINAL_IDENTITY':
                    meta['kind'] = 'result'
                elif stage == 'WRAPPER_SHA':
                    meta['evidence_sha256'] = 'd' * 64
                elif stage == 'PRODUCER_RECEIPT':
                    packet['job']['conclusion'] = 'failure'
                elif stage == 'PRODUCER_WRAPPER_BINDING':
                    report['new_encrypted_originals'][0]['evidence_cipher_sha256'] = 'd' * 64
                    replace_report(packet, 'summary.json', report)
                elif stage == 'SOURCE_CLOCKS':
                    meta['observed_at'] = '2030-01-15T03:32:01Z'
                elif stage == 'OFFICIAL_LIST_OR_DETAIL':
                    args['detail_raw'] += b'unproven-private-evidence'
                    bind_plaintext(payload, meta)

                with self.assertRaises(MeetingDayEvidenceHold) as caught:
                    verified_scheduled_meeting_day(payload, meta, packet)
                self.assertIsInstance(caught.exception, ValueError)
                self.assertEqual(caught.exception.stage, stage)
                self.assertEqual(str(caught.exception), 'GORICAL_SCHEDULED_MEETING_DAY_UNVERIFIED')

    def test_restored_encrypted_wrapper_shape_preserves_calendar_clock_admission(self):
        payload, meta, packet, _ = fixture()
        self.assertEqual(verified_scheduled_meeting_day(payload, meta, packet), 2)
        raw = records.history._canonical(records.wire(payload))
        restored = records.pipeline.restore_private_snapshot_json(json.loads(raw))
        self.assertIsInstance(restored['baseline_arguments']['card_arguments']
                              ['calendar_receipt']['observed_at'], str)
        self.assertEqual(verified_scheduled_meeting_day(restored, meta, packet), 2)
        self.assertEqual(raw, records.history._canonical(records.wire(restored)))

    def test_scheduled_first_and_cross_year_final(self):
        for args, expected in (
            (dict(day='2030-01-14', label='初日'), 1),
            (dict(day='2030-01-01', start='2029-12-30', end='2030-01-01', label='最終日'), 3),
        ):
            with self.subTest(args=args):
                payload, meta, packet, _ = fixture(**args)
                self.assertEqual(verified_scheduled_meeting_day(payload, meta, packet), expected)

    def test_calendar_conflicts_race_absence_and_late_or_invalid_sources_are_held(self):
        for args in (dict(label='初日'), dict(label='最終日'), dict(label='3日目'),
                     dict(start='2030-01-16'), dict(race_no=4)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                payload, meta, packet, _ = fixture(**args)
                verified_scheduled_meeting_day(payload, meta, packet)
        for key, value in (('list_observed_at', '2030-01-15T03:32:01Z'), ('list_sha256', 'd' * 64),
                           ('detail_raw', b'invalid')):
            with self.subTest(key=key), self.assertRaises(ValueError):
                payload, meta, packet, _ = fixture()
                payload['baseline_arguments']['card_arguments'][key] = value
                bind_plaintext(payload, meta)
                verified_scheduled_meeting_day(payload, meta, packet)

    def test_requires_exact_wrapper_and_successful_timely_same_producer(self):
        for field in ('evidence_cipher_sha256', 'cipher_sha256', 'baseline_prediction_sha256'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                payload, meta, packet, report = fixture()
                report['new_encrypted_originals'][0][field] = 'e' * 64
                replace_report(packet, 'summary.json', report)
                verified_scheduled_meeting_day(payload, meta, packet)
        for section, field, value in (
            ('job', 'completed_at', '2030-01-15T03:32:01Z'), ('job', 'conclusion', 'failure'),
            ('run', 'head_branch', 'topic'), ('run', 'head_sha', 'd' * 40),
        ):
            with self.subTest(section=section, field=field), self.assertRaises(ValueError):
                payload, meta, packet, _ = fixture()
                packet[section][field] = value
                verified_scheduled_meeting_day(payload, meta, packet)
        payload, meta, packet, _ = fixture()
        payload['baseline_arguments']['card_arguments']['list_raw'] += b'unbound'
        with self.assertRaises(ValueError):
            verified_scheduled_meeting_day(payload, meta, packet)
