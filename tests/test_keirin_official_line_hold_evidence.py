"""Synthetic, result-free tests for protected starter-only evidence."""
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import unittest

from race_ai import keirin_official_line_hold_evidence as evidence
from race_ai import keirin_official_nationwide_extension as extension
from tests import test_keirin_official_nationwide_extension as layouts
from tests import test_keirin_official_sp_receipt as official


MISMATCH = 'OFFICIAL_EXTENSION_LINE_LABEL_GROUP_COUNT_MISMATCH'
CONTESTED = 'OFFICIAL_EXTENSION_CONTESTED_OR_MULTILEVEL_LINE_UNSUPPORTED'


def fixture(reason=MISMATCH, *, mutate_line=None, mutate_roster=None, mutate_list=None):
    detail, script = layouts.line_fixture()
    line = detail['SJ0314']['narabiyoso']
    if reason == MISMATCH:
        line['lineKeitai'] = '二分戦'
    elif reason == CONTESTED:
        line.update(kyoHyoji='true', maxAxixY=2)
    for rider in detail['SJ0315']['sensyuTypeInfo']:
        rider['kyuhan'] = 'S2'
    if mutate_line:
        mutate_line(line)
    if mutate_roster:
        mutate_roster(detail['SJ0315']['sensyuTypeInfo'])
    detail_raw = official.html(detail).replace(
        b'</body>', ('<script src="' + extension.LINE_VIEW_PATH + '"></script></body>').encode())
    listing = official.list_data()
    race = listing['SJ0301']['kaisaiDayList'][1]['raceProgramList'][0]
    race['strSyumokuName'] = 'S級予選'
    if mutate_list:
        mutate_list(race)
    list_raw = official.html(listing)
    observed = official.AT + timedelta(seconds=4)
    view_url = 'https://keirin.jp' + extension.LINE_VIEW_PATH
    view_at = (observed + timedelta(seconds=1)).isoformat()
    view_receipt = dict(source_url=view_url, method='GET', form_fields=None, http_status=200,
        captured_at=view_at, bytes_sha256=script['expected_sha256'], kind='PROGRAM')
    args = dict(list_raw=list_raw, detail_raw=detail_raw, expected_day=official.DAY,
        venue_code=98, race_number=1, calendar_receipt=official.calendar_receipt(),
        list_observed_at=observed - timedelta(seconds=2), detail_observed_at=observed,
        list_sha256=sha256(list_raw).hexdigest(), detail_sha256=sha256(detail_raw).hexdigest(),
        line_view_source=dict(script, observed_at=view_at, receipt=view_receipt, source_url=view_url,
                              request_url=view_url, http_status=200))
    detail_receipt = dict(source_url='https://keirin.jp/sp/race', method='POST', http_status=200,
        form_fields={'encp': race['strRaceLnkPrm'], 'disp': 'SJ0315'}, captured_at=observed.isoformat(),
        bytes_sha256=args['detail_sha256'], kind='PROGRAM')
    return args, detail_receipt, observed + timedelta(seconds=2)


class OfficialLineHoldEvidenceTests(unittest.TestCase):
    def test_replays_each_exact_line_hold_without_groups(self):
        for reason, status in ((MISMATCH, 'MISSING'), (CONTESTED, 'CONTESTED')):
            with self.subTest(status=status):
                args, receipt, now = fixture(reason)
                record = evidence.build(args, receipt, reason, now=now)
                card = evidence.verify(record, now=now + timedelta(days=1))
                self.assertEqual(card['race_id'], record['race_id'])
                self.assertEqual(card['official_cutoff_at'], record['official_cutoff_at'])
                self.assertEqual(card['line_status'], status)
                self.assertEqual(card['line_groups'], [])
                self.assertEqual(card['published_line_groups'], [])
                self.assertFalse(card['lines_known'])
                self.assertNotIn('line_prediction', card)
                self.assertEqual(len(card['riders']), 7)
                with self.assertRaisesRegex(extension.OfficialExtensionError, reason):
                    extension.parse_extension_card(**args, now=now)

    def test_rejects_valid_unknown_and_misrepresented_line_states(self):
        for args, receipt, now in (fixture(None),
                                  fixture(mutate_line=lambda line: line.update(lineKeitai='未知表示')),
                                  fixture(CONTESTED)):
            with self.assertRaises(ValueError):
                evidence.build(args, receipt, MISMATCH, now=now)
        args, receipt, now = fixture(CONTESTED, mutate_line=lambda line: line.update(kyoHyoji='?', maxAxixY=None))
        with self.assertRaises(ValueError):
            evidence.build(args, receipt, CONTESTED, now=now)

    def test_fragmented_layout_is_admitted_without_rewriting_old_hold(self):
        def five_groups(line):
            line['lineKeitai'] = 'コマ切れ'
            for rider, pos in zip(line['shaban'], (1, 2, 4, 5, 7, 9, 11), strict=True):
                rider['ichi'] = str(pos)

        args, receipt, now = fixture(mutate_line=five_groups)
        starter_args = {key: value for key, value in args.items() if key != 'line_view_source'}
        starter = extension.parse_extension_starter(**starter_args, now=now)
        previously_saved = dict(schema=evidence.SCHEMA, race_id=starter['race_id'],
            official_cutoff_at=starter['official_cutoff_at'], validated_at=now.isoformat(), reason=MISMATCH,
            line_status='MISSING', card_arguments=args, detail_receipt=receipt)

        restored = evidence.verify(previously_saved, now=now + timedelta(days=1))
        self.assertEqual(restored['line_groups'], [])
        self.assertEqual(restored['published_line_groups'], [])
        self.assertFalse(restored['lines_known'])
        self.assertTrue(restored['historical_fragmented_label_hold'])
        with self.assertRaisesRegex(ValueError, 'LINE_ALREADY_VALID'):
            evidence.build(args, receipt, MISMATCH, now=now)
        self.assertEqual(extension.parse_extension_card(**args, now=now)['line_prediction']['groups'],
                         [[1, 2], [3, 4], [5], [6], [7]])

    def test_rejects_receipt_token_route_digest_or_clock_change(self):
        args, receipt, now = fixture()
        changes = (
            dict(form_fields={'encp': 'x' * 43, 'disp': 'SJ0315'}),
            dict(form_fields=dict(receipt['form_fields'], disp='SJ0326')),
            dict(http_status=403), dict(method='GET'), dict(source_url='https://keirin.jp/sp/racelist'),
            dict(bytes_sha256='a' * 64), dict(captured_at=now.isoformat()),
        )
        for values in changes:
            with self.subTest(field=next(iter(values))), self.assertRaises(ValueError):
                evidence.build(args, dict(receipt, **values), MISMATCH, now=now)
        args['line_view_source']['receipt']['method'] = 'POST'
        with self.assertRaisesRegex(ValueError, 'LINE_VIEW_RECEIPT'):
            evidence.build(args, receipt, MISMATCH, now=now)

    def test_rejects_late_or_future_evidence_and_changed_record_metadata(self):
        args, receipt, now = fixture()
        near_cutoff = official.AT + timedelta(hours=1, minutes=33)
        with self.assertRaises(ValueError):
            evidence.build(args, receipt, MISMATCH, now=near_cutoff)
        record = evidence.build(args, receipt, MISMATCH, now=now)
        with self.assertRaises(ValueError):
            evidence.verify(record, now=now - timedelta(seconds=1))
        for key, value in (('validated_at', near_cutoff.isoformat()), ('race_id', '203001159802'),
                           ('line_status', 'CONTESTED'), ('official_cutoff_at', now.isoformat())):
            with self.subTest(field=key), self.assertRaises(ValueError):
                evidence.verify(dict(record, **{key: value}), now=near_cutoff)
        wrong = deepcopy(record)
        wrong['card_arguments']['detail_raw'] += b'changed'
        with self.assertRaises(ValueError):
            evidence.verify(wrong, now=now)

    def test_rejects_unresolved_rosters_and_past_navigation(self):
        for mutate in (lambda rows: rows[0].update(sensyuRegistNo='000000'),
                       lambda rows: rows[1].update(ketujyouTuikaHojyu='欠場'),
                       lambda rows: rows[0].update(kyuhan='A1')):
            args, receipt, now = fixture(mutate_roster=mutate)
            with self.assertRaises(ValueError):
                evidence.build(args, receipt, MISMATCH, now=now)
        args, receipt, now = fixture(mutate_list=lambda race: race.update(strRaceLnkKbn='2'))
        with self.assertRaises(ValueError):
            evidence.build(args, receipt, MISMATCH, now=now)


if __name__ == '__main__':
    unittest.main()
