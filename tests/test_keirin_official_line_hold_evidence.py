"""Synthetic, result-free tests for protected starter-only evidence."""
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import unittest
from unittest.mock import patch

from race_ai import keirin_official_line_hold_evidence as evidence
from race_ai import keirin_official_nationwide_extension as extension
from tests import test_keirin_official_nationwide_extension as layouts
from tests import test_keirin_official_sp_receipt as official


MISMATCH = 'OFFICIAL_EXTENSION_LINE_LABEL_GROUP_COUNT_MISMATCH'
CONTESTED = 'OFFICIAL_EXTENSION_CONTESTED_OR_MULTILEVEL_LINE_UNSUPPORTED'


def fixture(reason=MISMATCH, *, mutate_line=None, mutate_roster=None, mutate_list=None, field_size=7):
    detail, script = layouts.line_fixture()
    line = detail['SJ0314']['narabiyoso']
    if field_size != 7:
        detail['SJ0315'] = official.detail_data(field_size)['SJ0315']
        line['shaban'] = [dict(shaban=str(car)) for car in range(1, field_size + 1)]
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


def contested_grid(line, positions=(1, 2, 3, 5, 6, 8, 16), **overrides):
    line.update({'chushiFlg': '1', 'lineKeitai': '三分戦', **overrides})
    for rider, position in zip(line['shaban'], positions, strict=True):
        rider['ichi'] = str(position)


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

    def test_opt_in_preserves_the_upper_grid_and_projects_only_one_contested_bante(self):
        args, receipt, now = fixture(CONTESTED, mutate_line=contested_grid)
        record = evidence.build(args, receipt, CONTESTED, now=now)
        saved = deepcopy(record)
        ordinary = evidence.verify(record, now=now)
        with patch.object(evidence, '_CONTEST_LINE_VIEW_SHA256',
                          args['line_view_source']['expected_sha256']):
            research = evidence.verify(record, now=now, include_contest_layout=True)
        self.assertEqual(research['contest_layout'], [[1, (2, 7), 3], [4, 5], [6]])
        self.assertEqual({key: value for key, value in research.items() if key != 'contest_layout'}, ordinary)
        self.assertEqual(record, saved)

    def test_opt_in_supports_nine_car_fields_but_keeps_five_car_fields_held(self):
        cases = (
            (9, (1, 2, 5, 6, 7, 9, 10, 11, 20), [[1, 2], [3, (4, 9), 5], [6, 7, 8]]),
            (5, (1, 2, 4, 5, 16), None),
        )
        for size, positions, expected in cases:
            with self.subTest(size=size):
                args, receipt, now = fixture(CONTESTED, field_size=size,
                    mutate_line=lambda line: contested_grid(line, positions))
                record = evidence.build(args, receipt, CONTESTED, now=now)
                with patch.object(evidence, '_CONTEST_LINE_VIEW_SHA256',
                                  args['line_view_source']['expected_sha256']):
                    self.assertEqual(evidence.verify(record, now=now, include_contest_layout=True)
                                     .get('contest_layout'), expected)

    def test_opt_in_keeps_unsupported_geometry_and_inactive_lines_held(self):
        cases = (
            (dict(positions=(1, 2, 3, 5, 6, 8, 15)), 'SECOND_POSITION_UNVERIFIED'),
            (dict(positions=(1, 2, 3, 5, 6, 8, 17)), 'SECOND_POSITION_UNVERIFIED'),
            (dict(positions=(1, 2, 3, 5, 6, 8, 18)), 'SECOND_POSITION_UNVERIFIED'),
            (dict(positions=(1, 2, 3, 5, 6, 16, 16)), 'CELL_MAPPING'),
            (dict(positions=(1, 2, 3, 5, 6, 16, 19)), 'LOWER_ROW_COUNT'),
            (dict(positions=(1, 2, 3, 5, 6, 8, 30)), 'CELL_MAPPING'),
            (dict(positions=(1, 2, 3, 5, 6, 8, '016')), 'CELL_MAPPING'),
            (dict(chushiFlg='0'), 'ACTIVE_DISPLAY_UNVERIFIED'),
            (dict(kyoHyoji='false'), 'NO_EXPLICIT_TWO_ROW_CONTEST'),
            (dict(maxAxixY=3), 'NO_EXPLICIT_TWO_ROW_CONTEST'),
        )
        for options, hold in cases:
            with self.subTest(options=options):
                args, receipt, now = fixture(CONTESTED, mutate_line=lambda line: contested_grid(line, **options))
                record = evidence.build(args, receipt, CONTESTED, now=now)
                with patch.object(evidence, '_CONTEST_LINE_VIEW_SHA256',
                                  args['line_view_source']['expected_sha256']):
                    self.assertEqual(evidence.verify(record, now=now, include_contest_layout=True),
                                     dict(evidence.verify(record, now=now), contest_layout_hold=hold))

    def test_opt_in_uses_the_official_display_rule_for_regular_scalars_and_absent_flag(self):
        missing = object()
        for flag in (missing, None, True, 1, 2.5, 'true', '00'):
            with self.subTest(flag=flag):
                def layout(line):
                    contested_grid(line, chushiFlg=flag)
                    if flag is missing:
                        del line['chushiFlg']

                args, receipt, now = fixture(CONTESTED, mutate_line=layout)
                record = evidence.build(args, receipt, CONTESTED, now=now)
                with patch.object(evidence, '_CONTEST_LINE_VIEW_SHA256',
                                  args['line_view_source']['expected_sha256']):
                    research = evidence.verify(record, now=now, include_contest_layout=True)
                self.assertEqual(research.get('contest_layout'), [[1, (2, 7), 3], [4, 5], [6]])
                self.assertNotIn('contest_layout_hold', research)
                self.assertNotIn('contest_layout', evidence.verify(record, now=now))

    def test_opt_in_keeps_cancelled_and_non_scalar_display_flags_held(self):
        for flag in ('0', 0, 0.0, False, [], ['1'], {}, {'flag': '1'}):
            with self.subTest(flag=flag, value_type=type(flag)):
                args, receipt, now = fixture(CONTESTED,
                    mutate_line=lambda line: contested_grid(line, chushiFlg=flag))
                record = evidence.build(args, receipt, CONTESTED, now=now)
                with patch.object(evidence, '_CONTEST_LINE_VIEW_SHA256',
                                  args['line_view_source']['expected_sha256']):
                    research = evidence.verify(record, now=now, include_contest_layout=True)
                self.assertEqual(research.get('contest_layout_hold'), 'ACTIVE_DISPLAY_UNVERIFIED')
                self.assertNotIn('contest_layout', research)

    def test_research_requires_the_exact_authenticated_renderer(self):
        args, receipt, now = fixture(CONTESTED, mutate_line=contested_grid)
        record = evidence.build(args, receipt, CONTESTED, now=now)
        projected = evidence.verify(record, now=now, include_contest_layout=True)
        self.assertNotIn('contest_layout', projected)
        self.assertEqual(projected['contest_layout_hold'], 'RENDERER_VERSION')

        record['card_arguments']['line_view_source']['raw_bytes'] += b'changed'
        with self.assertRaisesRegex(ValueError, 'SOURCE_SHA_MISMATCH'):
            evidence.verify(record, now=now, include_contest_layout=True)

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
