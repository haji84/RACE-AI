"""Synthetic paired scores for the registered contest challenger decision."""

import unittest

from race_ai.gorical.line_contest_qualification import evaluate_contest_pairs


DAYS = ('2026-12-07', '2026-12-08', '2026-12-09', '2026-12-10')
CONTROL = dict(hit1=0, hit4=1, log_loss=1.8, brier=.9, confidence=.3)
CHALLENGER = dict(hit1=1, hit4=1, log_loss=.3, brier=.2, confidence=.8)


def cohort(baseline=CONTROL, challenger=CHALLENGER):
    return {day: [(baseline, challenger)] * 25 for day in DAYS}


class LineContestQualificationTests(unittest.TestCase):
    def test_empty_counts_no_days_and_does_not_invent_scores_or_interval(self):
        result = evaluate_contest_pairs({DAYS[0]: []})
        self.assertEqual((result['paired_races'], result['paired_days']), (0, 0))
        self.assertEqual(result['state'], 'HOLD_INSUFFICIENT_PAIRED_RESULTS')
        self.assertEqual((result['baseline'], result['challenger']), ({}, {}))
        self.assertIsNone(result['candidate_minus_control_hit1_ci95'])

    def test_both_registered_thresholds_are_required_and_boundary_qualifies(self):
        fewer_pairs = cohort()
        fewer_pairs[DAYS[0]].pop()
        fewer_days = cohort()
        fewer_days[DAYS[1]].extend(fewer_days.pop(DAYS[0]))
        for pairs, races, days in ((fewer_pairs, 99, 4), (fewer_days, 100, 3)):
            with self.subTest(races=races, days=days):
                result = evaluate_contest_pairs(pairs)
                self.assertEqual((result['paired_races'], result['paired_days']), (races, days))
                self.assertEqual(result['state'], 'HOLD_INSUFFICIENT_PAIRED_RESULTS')
        qualified = evaluate_contest_pairs(cohort())
        self.assertEqual((qualified['paired_races'], qualified['paired_days']), (100, 4))
        self.assertEqual(qualified['state'], 'ELIGIBLE_FOR_REVIEW')
        self.assertEqual(qualified['candidate_minus_control_hit1_ci95'], [1, 1])
        self.assertEqual(qualified['baseline']['races'], qualified['challenger']['races'])
        self.assertEqual((qualified['baseline']['hit1'], qualified['challenger']['hit1']), (0, 100))

    def test_hit1_regression_tie_and_day_block_uncertainty_take_priority(self):
        negative = evaluate_contest_pairs(cohort(CHALLENGER, CONTROL))
        self.assertEqual(negative['state'], 'REJECTED_HIT1')
        self.assertEqual(negative['candidate_minus_control_hit1_ci95'], [-1, -1])
        equal = evaluate_contest_pairs(cohort(CONTROL, CONTROL))
        self.assertEqual(equal['state'], 'HOLD_UNCERTAIN_HIT1')
        self.assertEqual(equal['candidate_minus_control_hit1_ci95'], [0, 0])
        by_day = cohort()
        by_day[DAYS[0]] = [(CHALLENGER, CONTROL)] * 25
        by_day[DAYS[1]] = [(CHALLENGER, CONTROL)] * 25
        uncertain = evaluate_contest_pairs(by_day)
        self.assertEqual(uncertain['state'], 'HOLD_UNCERTAIN_HIT1')
        # Resampling whole days can draw all wins or all losses. A race-level
        # bootstrap on these same 100 score pairs would not have this interval.
        self.assertEqual(uncertain['candidate_minus_control_hit1_ci95'], [-1, 1])
        for day in DAYS[2:]:
            by_day[day] = [(CONTROL, CONTROL)] * 25
        boundary = evaluate_contest_pairs(by_day)
        self.assertEqual(boundary['candidate_minus_control_hit1_ci95'], [-1, 0])
        self.assertEqual(boundary['state'], 'HOLD_UNCERTAIN_HIT1')

    def test_positive_primary_interval_cannot_bypass_any_guardrail(self):
        for metric, score in (
            ('TOP4_REGRESSION', dict(CHALLENGER, hit1=0, hit4=0)),
            ('LOG_LOSS_REGRESSION', dict(CHALLENGER, log_loss=2.5)),
            ('BRIER_REGRESSION', dict(CHALLENGER, brier=1.1)),
            ('CALIBRATION_REGRESSION', dict(CHALLENGER, confidence=.1)),
        ):
            with self.subTest(metric=metric):
                pairs = cohort()
                pairs[DAYS[0]][0] = CONTROL, score
                if metric != 'TOP4_REGRESSION':
                    pairs = cohort(challenger=score)
                result = evaluate_contest_pairs(pairs)
                self.assertGreater(result['candidate_minus_control_hit1_ci95'][0], 0)
                self.assertEqual(result['state'], 'REJECTED_GUARDRAIL')
                self.assertIn(metric, result['reasons'])

    def test_invalid_matched_scores_fail_closed_without_requalifying_other_pairs(self):
        for defective in (
            {key: value for key, value in CHALLENGER.items() if key != 'hit4'},
            dict(CHALLENGER, log_loss=float('nan')),
            dict(CHALLENGER, confidence=float('inf')),
            dict(CHALLENGER, brier=float('-inf')),
            dict(CHALLENGER, hit4=False),
            dict(CHALLENGER, hit4=0),
            dict(CHALLENGER, confidence=1.1),
        ):
            with self.subTest(defective=defective):
                pairs = cohort()
                pairs[DAYS[0]].append((CONTROL, defective))
                with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_CONTEST_INVALID_PAIRED_RESULTS'):
                    evaluate_contest_pairs(pairs)

    def test_rejects_non_date_keys_and_unpaired_rows(self):
        for pairs in ({'20261207': []}, {DAYS[0]: [(CONTROL,)]}):
            with self.subTest(pairs=pairs), self.assertRaises(ValueError):
                evaluate_contest_pairs(pairs)


if __name__ == '__main__':
    unittest.main()
