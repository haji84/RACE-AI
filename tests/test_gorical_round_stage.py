"""Synthetic same-clock replay of a retained official race category."""
from hashlib import sha256
import json
from unittest import TestCase

from race_ai import keirin_official_nationwide_records as records
from race_ai.gorical.round_stage import RoundStageEvidenceHold, verified_scheduled_round_stage
from tests.test_gorical_meeting_day import bind_plaintext, fixture
from tests.test_keirin_official_sp_receipt import html, list_data


def round_fixture(label, *, saved_label=None, meeting_label='2日目'):
    payload, meta, packet, _ = fixture(label=meeting_label)
    args = payload['baseline_arguments']['card_arguments']
    raw = list_data()
    group = raw['SJ0301']['kaisaiDayList'][1]
    group['strKaisaiNitijName'] = f'{meeting_label}(1/15)'
    group['raceProgramList'][0]['strSyumokuName'] = label
    raw['SJ0301']['kaisaiDayList'] = [group]
    args['list_raw'] = html(raw)
    args['list_sha256'] = sha256(args['list_raw']).hexdigest()
    payload['snapshot']['round_stage'] = label if saved_label is None else saved_label
    payload['baseline']['source_facts_sha256'] = records.model.digest(payload['snapshot'])
    bind_plaintext(payload, meta)
    return payload, meta, packet


class RoundStageTests(TestCase):
    def test_authenticated_known_and_unknown_rounds_need_no_ordinal(self):
        for raw, expected in (('Ａ級チャレンジ準決勝', 'SEMI_FINAL'),
                              ('S級特別優秀', None), ('A級決勝', 'FINAL')):
            with self.subTest(raw=raw):
                payload, meta, packet = round_fixture(raw, meeting_label='3日目')
                restored = records.pipeline.restore_private_snapshot_json(
                    json.loads(records.history._canonical(records.wire(payload))))
                self.assertEqual(verified_scheduled_round_stage(restored, meta, packet), expected)

    def test_disagreed_or_missing_labels_hold_safely(self):
        for raw, saved in (('A級予選', 'A級決勝'), ('', ''), ('A級予選', '')):
            with self.subTest(raw=raw, saved=saved), self.assertRaises(RoundStageEvidenceHold) as caught:
                verified_scheduled_round_stage(*round_fixture(raw, saved_label=saved))
            self.assertEqual(caught.exception.stage, 'ROUND_LABEL')
            self.assertEqual(str(caught.exception), 'GORICAL_SCHEDULED_ROUND_STAGE_UNVERIFIED')

    def test_tamper_private_wrapper_or_retained_raw_fails_closed(self):
        payload, meta, packet = round_fixture('A級決勝')
        args = payload['baseline_arguments']['card_arguments']
        args['list_raw'] += b'unproven'
        with self.assertRaises(RoundStageEvidenceHold) as wrong_wrapper:
            verified_scheduled_round_stage(payload, meta, packet)
        self.assertEqual(wrong_wrapper.exception.stage, 'WRAPPER_SHA')
        bind_plaintext(payload, meta)
        with self.assertRaises(RoundStageEvidenceHold) as wrong_source:
            verified_scheduled_round_stage(payload, meta, packet)
        self.assertEqual(wrong_source.exception.stage, 'OFFICIAL_LIST_OR_DETAIL')

    def test_own_t15_boundary_and_detail_cutoff(self):
        payload, meta, packet = round_fixture('A級予選')
        self.assertEqual(verified_scheduled_round_stage(payload, meta, packet), 'PRELIMINARY')
        packet['job']['completed_at'] = '2030-01-15T03:32:01Z'
        with self.assertRaises(RoundStageEvidenceHold) as late:
            verified_scheduled_round_stage(payload, meta, packet)
        self.assertEqual(late.exception.stage, 'SOURCE_CLOCKS')

        payload, meta, packet = round_fixture('A級予選')
        args = payload['baseline_arguments']['card_arguments']
        args['detail_raw'] = args['detail_raw'].replace(b'203001151247', b'203001151248')
        args['detail_sha256'] = sha256(args['detail_raw']).hexdigest()
        payload['snapshot']['cutoff_source']['bytes_sha256'] = args['detail_sha256']
        payload['baseline']['source_facts_sha256'] = records.model.digest(payload['snapshot'])
        bind_plaintext(payload, meta)
        with self.assertRaises(RoundStageEvidenceHold) as wrong_cutoff:
            verified_scheduled_round_stage(payload, meta, packet)
        self.assertEqual(wrong_cutoff.exception.stage, 'OFFICIAL_LIST_OR_DETAIL')
