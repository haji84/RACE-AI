"""Source-free paired prospective pace evaluation checks."""
from copy import deepcopy
from datetime import date, timedelta
from unittest import TestCase

from race_ai.gorical import pace_archive
from race_ai.gorical.pace_archive import FUTURE_MIN_DAYS, FUTURE_SCHEMA
from race_ai.gorical.pace_calibration import EVALUATION_MIN_RACES
from race_ai.gorical.pace_prospective import combine_future_pace, score_pace_trial, summarize_pace_day
from research.chatgpt_dt_r1.policy import digest
from tests import test_gorical_pace_trial as trial_fixture


DAYS = [(date(2026, 10, 8) + timedelta(days=index)).isoformat() for index in range(7)]
CLOSED = '2026-10-15T00:01:00+09:00'


def sealed(report):
    return dict(report, evidence_sha256=digest({key: value for key, value in report.items()
                                               if key != 'evidence_sha256'}))


def registration():
    return sealed(dict(schema=FUTURE_SCHEMA, state='REGISTERED_SHADOW', operational_model_changed=False,
                       first_day=DAYS[0], last_day=DAYS[-1], final_pace_scale=.96,
                       registered_at='2026-10-07T00:00:00+00:00', minimum_paired_jst_days=FUTURE_MIN_DAYS,
                       minimum_paired_races=EVALUATION_MIN_RACES))


def sample(candidate_error=.2, back=True):
    def scores():
        markets = ('trifecta', 'exacta', 'winner', 'back_leader') if back else ('trifecta', 'exacta', 'winner')
        return {market: dict(log_loss=1.5, brier=.6, confidence=.7, hit1=1,
                             **{'hit2' if market == 'exacta' else 'hit4': 1}) for market in markets}

    def times(error):
        return [(error, inside) for inside in (True, True, True, True, False)]

    return dict(timings=dict(current=times(.6), candidate=times(candidate_error)),
                outcomes=dict(current=scores(), candidate=scores()), missing_official_rider_times=2)


class PaceProspectiveTests(TestCase):
    def test_private_scoring_reuses_identical_measured_riders_pairwise(self):
        fixture = trial_fixture.PaceTrialTests()
        fixture.setUpClass()
        trial = fixture.make_trial()
        truth = {'finish': list(range(1, 8)), 'back_leader': 3}
        self.assertIsNone(score_pace_trial(fixture.forecast, trial, {'result_rows': []}, truth))
        result = {'result_rows': [{'car': 2, 'half_lap_seconds': 11.5},
                                  {'car': 5, 'half_lap_seconds': None},
                                  {'car': 3, 'half_lap_seconds': 12.5}]}
        paired = score_pace_trial(fixture.forecast, trial, result, truth)
        self.assertEqual(paired['missing_official_rider_times'], 5)
        measured = [('2', 11.5), ('3', 12.5)]
        for arm, times in (('current', trial['baseline_half_lap_times']),
                           ('candidate', trial['candidate']['half_lap_times'])):
            self.assertEqual([error for error, _ in paired['timings'][arm]],
                             [times[car]['mean_seconds'] - seconds for car, seconds in measured])
            self.assertEqual(set(paired['outcomes'][arm]), {'trifecta', 'exacta', 'winner', 'back_leader'})

    def test_empty_partial_and_unclosed_cohorts_hold(self):
        reg = registration()
        day = summarize_pace_day(reg, DAYS[0], [sample(), None, None])
        self.assertEqual(day['paired_races'], 1)
        self.assertEqual(day['paired_rider_starts'], 5)
        self.assertEqual(day['coverage'], dict(admitted_trials=3, no_official_timing_races=2,
                                               missing_official_rider_times=2))
        empty = summarize_pace_day(reg, DAYS[0], [])
        self.assertEqual(empty['outcomes'], dict(current={}, candidate={}))
        self.assertEqual(empty['paired_rider_starts'], 0)
        result = combine_future_pace(reg, [empty], observed_at='2026-10-08T21:00:00+09:00')
        self.assertEqual(result['state'], 'HELD_FUTURE_WINDOW_OPEN')
        self.assertEqual(result['paired_jst_days'], 0)
        result = combine_future_pace(reg, [empty], observed_at=CLOSED)
        self.assertEqual(result['state'], 'HELD_FUTURE_EVALUATION_DAYS')
        self.assertEqual(result['missing_days'], DAYS[1:])
        reports = [summarize_pace_day(reg, at, [sample()] * 40 if i < 3 else []) for i, at in enumerate(DAYS)]
        result = combine_future_pace(reg, reports, observed_at=CLOSED)
        self.assertEqual(result['state'], 'HELD_FUTURE_PAIRED_COVERAGE')
        self.assertEqual(result['paired_jst_days'], 3)
        self.assertEqual(result['paired_races'], 120)

    def test_final_gate_accepts_shadow_only_and_rejects_clear_loss(self):
        reg = registration()
        for error, back, state in ((.2, True, 'FUTURE_VALIDATED_SHADOW_ONLY'),
                                   (.9, True, 'FUTURE_REJECTED'), (.2, False, 'FUTURE_REJECTED')):
            with self.subTest(error=error, back=back):
                reports = [summarize_pace_day(reg, at, [sample(error, back)] * 25 if i < 4 else [])
                           for i, at in enumerate(DAYS)]
                result = combine_future_pace(reg, reversed(reports), observed_at=CLOSED)
                self.assertEqual(result['state'], state)
                self.assertEqual(result['paired_jst_days'], 4)
                self.assertEqual(result['paired_races'], 100)
                self.assertEqual(result['paired_rider_starts'], 500)
                self.assertFalse(result['operational_model_changed'])
                self.assertEqual(sealed(result), result)
                if error > .6:
                    self.assertIn('HALF_LAP_MAE_GAIN_UNCERTAIN', result['reasons'])
                elif not back:
                    self.assertIn('BACK_LEADER_EVIDENCE_REQUIRED', result['reasons'])

    def test_registered_hit1_guard_blocks_regression_and_uncertainty(self):
        reg = sealed(dict(registration(), selection_policy='TRIFECTA_HIT1_NON_REGRESSION_V1'))

        def review(pairs, registered=reg):
            reports = []
            for index, day in enumerate(DAYS):
                rows = []
                if index < len(pairs):
                    case = sample()
                    current, candidate = pairs[index]
                    case['outcomes']['current']['trifecta'].update(hit1=current, confidence=current)
                    case['outcomes']['candidate']['trifecta'].update(hit1=candidate, confidence=candidate, log_loss=1.1)
                    rows = [case] * 25
                reports.append(summarize_pace_day(registered, day, rows))
            return combine_future_pace(registered, reports, observed_at=CLOSED)

        last_approved = review([(1, 1)] * 4)
        self.assertEqual(last_approved['candidate_minus_current_trifecta_hit1_ci95'], [0, 0])
        adopted = pace_archive._research_pace_decision(last_approved, None)
        self.assertEqual(adopted['state'], 'RESEARCH_PACE_ADOPTED')
        previous = dict(research_decision=adopted, evidence_sha256='a' * 64)

        worse = review([(1, 0)] * 4)
        self.assertEqual(worse['candidate_minus_current_trifecta_hit1_ci95'], [-1, -1])
        public = pace_archive.public_future_review_report(worse)
        self.assertEqual(public['state'], 'FUTURE_REJECTED')
        self.assertIn('TRIFECTA_HIT1_REGRESSION', public['reasons'])
        self.assertNotIn('candidate_minus_current_trifecta_hit1_ci95', public)
        self.assertEqual(pace_archive._research_pace_decision(worse, None)['state'], 'RESEARCH_PACE_REJECTED')
        rolled_back = pace_archive._research_pace_decision(worse, previous)
        self.assertEqual(rolled_back['state'], 'RESEARCH_PACE_ROLLED_BACK')
        self.assertEqual(rolled_back['selected_final_pace_scale'], 1.0)

        uncertain = review([(1, 0), (0, 1), (1, 1), (1, 1)])
        self.assertLess(uncertain['candidate_minus_current_trifecta_hit1_ci95'][0], 0)
        self.assertEqual(pace_archive.public_future_review_report(uncertain)['state'], 'HELD_FUTURE_HIT1_UNCERTAIN')
        self.assertEqual(pace_archive._research_pace_decision(uncertain, None)['state'], 'RESEARCH_PACE_HELD')
        insufficient = review([(1, 0)] * 3)
        self.assertEqual(pace_archive._research_pace_decision(insufficient, None)['state'], 'RESEARCH_PACE_HELD')
        for wrong_interval in ([0, -1], [-2, 1], [0, 1], [False, 0]):
            with self.subTest(wrong_interval=wrong_interval), self.assertRaises(ValueError):
                pace_archive._research_pace_decision(
                    dict(worse, candidate_minus_current_trifecta_hit1_ci95=wrong_interval), None)

        legacy = review([(1, 0)] * 4, registration())
        self.assertNotIn('candidate_minus_current_trifecta_hit1_ci95', legacy)
        self.assertEqual(pace_archive._research_pace_decision(legacy, None)['state'], 'RESEARCH_PACE_ADOPTED')

    def test_incompatible_reports_and_impossible_clocks_cannot_be_used(self):
        reg = registration()
        good = summarize_pace_day(reg, DAYS[0], [sample()])
        for changes in (dict(day=DAYS[-1]), dict(registration_sha256='f' * 64), dict(paired_races=0),
                        dict(coverage=dict(good['coverage'], secret='metadata'))):
            invalid = dict(good, **changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                combine_future_pace(reg, [sealed(invalid)],
                    observed_at='2026-10-12T00:00:00+09:00' if 'day' in changes else CLOSED)
        broken = deepcopy(good)
        broken['outcomes']['candidate']['back_leader']['races'] = 0
        with self.assertRaises(ValueError):
            combine_future_pace(reg, [sealed(broken)], observed_at=CLOSED)
        with self.assertRaises(ValueError):
            combine_future_pace(reg, [good, good], observed_at=CLOSED)
        with self.assertRaises(ValueError):
            combine_future_pace(reg, [good], observed_at='2026-10-07T12:01:00+09:00')
        with self.assertRaises(ValueError):
            combine_future_pace(sealed(dict(reg, minimum_paired_races=1)), [], observed_at=CLOSED)
