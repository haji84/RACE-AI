from datetime import date, datetime, time, timedelta, timezone
from dataclasses import replace
import unittest

from race_ai import keirin_public_confidence as confidence
from scripts import keirin_publish_shortlist_confidence as publisher


JST = timezone(timedelta(hours=9))
DAY = '2026-11-28'
ASSESSMENT = '2026-11-28T11:00:00+09:00'
ARCHIVE = 'a' * 40


def _row(day, index, hit, **changes):
    cutoff = datetime.combine(date.fromisoformat(day), time(18), JST)
    row = dict(lane='official', arm='A', race_id=day.replace('-', '') + f'{11 + index // 12:02}{1 + index % 12:02}',
               points=8, forecast_at=(cutoff - timedelta(hours=1)).isoformat(),
               cutoff_at=cutoff.isoformat(), result_at=(cutoff + timedelta(hours=1)).isoformat(), hit=hit)
    return confidence.ShortlistObservation(**(row | changes))


def _cohort(days, sizes, hits):
    count = 0
    for day, size in zip(days, sizes, strict=True):
        for i in range(size):
            yield _row(day, i, count < hits)
            count += 1


def _build(rows):
    return confidence.build(rows, day=DAY, assessed_at=ASSESSMENT, archive_commit=ARCHIVE)


class PublicConfidenceTests(unittest.TestCase):
    def test_prior_fit_frequency_scores_on_three_separate_validation_days(self):
        fit = list(_cohort(('2026-11-18', '2026-11-20', '2026-11-24'), (7, 7, 6), 12))
        validate = list(_cohort(('2026-11-25', '2026-11-26', '2026-11-27'), (10, 10, 10), 18))
        validate[10] = _row('2026-11-26', 0, True, forecast_at='2026-11-25T22:00:00+09:00')
        result = _build(fit + validate)
        self.assertEqual(result['schema'], 'RACE_AI_KEIRIN_PUBLIC_SHORTLIST_CONFIDENCE_V1')
        self.assertEqual(result['training_window'], ['2026-11-18', '2026-11-24'])
        self.assertEqual(result['validation_window'], ['2026-11-25', '2026-11-27'])
        self.assertEqual(result['assessed_at'], ASSESSMENT)
        self.assertEqual(result['archive_commit'], ARCHIVE)
        row, = result['rows']
        self.assertEqual(row['fit'], {'n': 20, 'hits': 12, 'days': 3})
        self.assertEqual(row['validation'], {'n': 30, 'hits': 18, 'days': 3})
        self.assertEqual((row['state'], row['probability'], row['grade']), ('GRADED', .60, 'MEDIUM'))
        self.assertLess(row['ci95'][0], .60)
        self.assertGreater(row['ci95'][1], .60)
        self.assertEqual(_build(list(reversed(fit + validate))), result)

    def test_no_pooling_and_explicit_holds_with_descriptive_validation(self):
        fit = list(_cohort(('2026-11-18', '2026-11-20', '2026-11-24'), (7, 7, 6), 17))
        validate = list(_cohort(('2026-11-25', '2026-11-26', '2026-11-27'), (10, 10, 10), 26))
        fit += [_row('2026-11-24', 0, True, lane='reference'), _row('2026-11-24', 0, True, arm='B'),
                _row('2026-11-24', 0, True, points=7)]
        validate += [_row('2026-11-26', 0, True, lane='reference')]
        rows = {(r['lane'], r['arm'], r['points']): r for r in _build(fit + validate)['rows']}
        high = rows['official', 'A', 8]
        self.assertEqual(high['state'], 'HOLD_CALIBRATION_WILSON_LOWER_TARGET')
        self.assertIsNone(high['probability'])
        self.assertIsNone(high['grade'])
        self.assertIsNotNone(high['ci95'])
        for key in (('reference', 'A', 8), ('official', 'B', 8), ('official', 'A', 7)):
            self.assertEqual(rows[key]['state'], 'HOLD_CALIBRATION_FIT_INSUFFICIENT')
            self.assertEqual(rows[key]['fit'], {'n': 1, 'hits': 1, 'days': 1})
        self.assertEqual(rows['reference', 'A', 8]['validation'], {'n': 1, 'hits': 1, 'days': 1})
        self.assertIsNotNone(rows['reference', 'A', 8]['ci95'])

    def test_jst_boundaries_ignore_late_results_and_accept_earlier_publication(self):
        observations = [
            _row('2026-11-24', 0, True, result_at='2026-11-24T15:00:00Z'),
            _row('2026-11-24', 1, True, forecast_at='2026-11-24T18:00:00+09:00'),
            _row('2026-11-26', 0, True, forecast_at='2026-11-25T15:59:00+09:00'),
            _row('2026-11-25', 0, True, forecast_at='2026-11-24T22:00:00+09:00'),
            _row('2026-11-27', 0, True, result_at='2026-11-27T15:00:00Z'),
            _row('2026-11-28', 0, True),
        ]
        row, = _build(observations)['rows']
        self.assertEqual(row['fit'], {'n': 0, 'hits': 0, 'days': 0})
        self.assertEqual(row['validation'], {'n': 1, 'hits': 1, 'days': 1})

    def test_duplicate_and_wrong_race_day_are_rejected(self):
        row = _row('2026-11-18', 0, False)
        with self.assertRaisesRegex(ValueError, 'DUPLICATE'):
            _build([row, row])
        with self.assertRaisesRegex(ValueError, 'RACE_DAY'):
            _build([_row('2026-11-18', 0, True, cutoff_at='2026-11-19T11:00:00+09:00')])

    def test_published_seven_point_arm_without_history_gets_a_visible_hold(self):
        report = confidence.build([], day=DAY, assessed_at=ASSESSMENT, archive_commit=ARCHIVE,
                                  target_groups={('reference', 'B', 7)})
        row, = report['rows']
        self.assertEqual((row['lane'], row['arm'], row['points']), ('reference', 'B', 7))
        self.assertEqual(row['state'], 'HOLD_CALIBRATION_FIT_INSUFFICIENT')
        self.assertEqual(row['fit'], {'n': 0, 'hits': 0, 'days': 0})
        self.assertEqual(row['validation'], {'n': 0, 'hits': 0, 'days': 0})
        self.assertIsNone(row['probability'])
        self.assertIsNone(row['grade'])

    def test_wide_official_displayed_groups_get_only_exact_count_holds(self):
        groups = publisher._displayed_groups({'official': {'races': [
            {'a': [None] * 11, 'b': [None] * 8},
        ]}})
        report = confidence.build([_row('2026-11-20', 0, True)], day=DAY, assessed_at=ASSESSMENT,
                                  archive_commit=ARCHIVE,
                                  target_groups=groups | {('official', 'B', 9), ('official', 'B', 12)})
        rows = {(row['lane'], row['arm'], row['points']): row for row in report['rows']}
        self.assertEqual(rows['official', 'A', 8]['fit'], {'n': 1, 'hits': 1, 'days': 1})
        for arm, points in (('A', 11), ('B', 9), ('B', 12)):
            self.assertEqual(rows['official', arm, points], dict(
                lane='official', arm=arm, points=points, state='HOLD_CALIBRATION_FIT_INSUFFICIENT',
                probability=None, grade=None, ci95=None, fit={'n': 0, 'hits': 0, 'days': 0},
                validation={'n': 0, 'hits': 0, 'days': 0}))

    def test_other_wide_targets_and_wide_history_remain_unsupported(self):
        for group in (('reference', 'A', 9), ('racecard', 'B', 12), ('official', 'A', 13)):
            with self.subTest(group=group), self.assertRaisesRegex(ValueError, 'TARGET_GROUP'):
                confidence.build([], day=DAY, assessed_at=ASSESSMENT, archive_commit=ARCHIVE,
                                 target_groups={group})
        with self.assertRaisesRegex(ValueError, 'PUBLIC_CONFIDENCE_OBSERVATION'):
            _build([_row('2026-11-20', 0, True, points=11)])

    def test_four_model_grade_is_specific_to_version_market_and_points(self):
        key = ('racecard-forecasts', 'gorione', '2t', 2, 'a' * 64)
        other_version = (*key[:4], 'b' * 64)
        other_market = (*key[:2], '3t', *key[3:])
        unpinned = ('racecard-forecasts', 'b', '3t', 8, '')
        fit = list(_cohort(('2026-11-18', '2026-11-20', '2026-11-24'), (7, 7, 6), 12))
        validation = list(_cohort(('2026-11-25', '2026-11-26', '2026-11-27'), (10, 10, 10), 18))
        report = confidence.build_models([(profile, replace(row, lane=profile[0], arm=profile[1], points=profile[3]))
                                          for profile in (key, unpinned)
                                          for row in fit + validation],
                                         day=DAY, assessed_at=ASSESSMENT,
                                         target_groups={key, other_version, other_market, unpinned})
        by_key = {tuple(row['series']): row for row in report['rows']}
        self.assertEqual((by_key[key]['grade'], by_key[key]['probability']), ('MEDIUM', .60))
        self.assertEqual(by_key[key]['validation'], {'n': 30, 'days': 3, 'hits': 18})
        self.assertEqual(by_key[other_version]['state'], 'HOLD_CALIBRATION_FIT_INSUFFICIENT')
        self.assertEqual(by_key[other_market]['fit']['n'], 0)
        self.assertEqual(by_key[unpinned]['state'], 'HOLD_CALIBRATION_MODEL_PROVENANCE')
        self.assertIsNone(by_key[unpinned]['probability'])

    def test_public_exacta_uses_unambiguous_settled_order_and_excludes_late_or_mismatched_offers(self):
        row = _row('2026-11-26', 0, True)
        rid, cutoff, observed = row.race_id, row.cutoff_at, row.result_at
        source = 'https://keirin.kdreams.jp/hakodate/racedetail/1120261126010001/'
        roster = dict(schema='KEIRIN_PUBLIC_RESULT_ROSTER_V1', date='2026-11-26', generated_at=row.forecast_at,
                      forecast_asset_sha256='c' * 64, races=[
                          dict(race_id=rid, date='2026-11-26', venue='函館', race_no=1, published_cutoff_at=cutoff,
                               source_url=source, observed_riders=[dict(number=car) for car in (1, 2, 3, 4)])])
        comparison = dict(race_id=rid, authority='cross_source_reference', comparison_scope='POST_CUTOFF_REFERENCE',
                          observed_at=observed, winning_3t=[2, 1, 3], winning_2t=[2, 1], sources=[
                              dict(source_id='kdreams', url=source+'?pageType=result', checked_at=observed),
                              dict(source_id='netkeirin', url=f'https://keirin.netkeiba.com/race/result/?race_id={rid}',
                                   checked_at=observed)])
        results = dict(schema='KEIRIN_PUBLISHED_RESULTS_V1', date='2026-11-26', checked_at=observed,
                       races=[dict(race_id=rid, state='matched', comparison=comparison)])
        settled = publisher._settled_orders('2026-11-26', results, roster, {})
        key = ('racecard-forecasts', 'gorione', '2t', 1, 'a' * 64)
        offer = publisher.PublicSelection(key, rid, cutoff, row.forecast_at, (1, 2, 3, 4), [[2, 1]])
        item, = publisher._model_observations([
            offer, replace(offer, available=cutoff), replace(offer, starters=(1, 2, 3, 5))], settled)
        self.assertEqual(item[0], key)
        self.assertTrue(item[1].hit)
