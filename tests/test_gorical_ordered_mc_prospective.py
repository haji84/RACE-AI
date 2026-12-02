"""Source-free acceptance for the preregistered ordered Monte Carlo shadow."""
from copy import deepcopy
from datetime import date, timedelta
from unittest import TestCase

from race_ai.gorical.evolution import ordered_mc_calibration_study
from race_ai.gorical.ordered_mc_prospective import combine_ordered_mc_period
from race_ai.gorical.pace_calibration import _outcome_totals
from research.chatgpt_dt_r1.policy import digest


DAYS = [(date(2026, 12, 3) + timedelta(days=offset)).isoformat() for offset in range(7)]
CLOSED = '2026-12-10T00:00:00+09:00'


def report(*, count=25, candidate_loss=1.0, bin_confidence=.7, hit=1, pending=0, back=True):
    def totals(loss, confidence, outcome, top):
        scores = dict(log_loss=loss, brier=.8, confidence=confidence, hit1=outcome, **{top: outcome})
        return _outcome_totals([scores] * count)

    arms = {}
    for name, loss in (('current', 1.6), ('candidate', candidate_loss)):
        arms[name] = {market: totals(loss, bin_confidence, hit, top)
                      for market, top in (('trifecta', 'hit4'), ('exacta', 'hit2'), ('winner', 'hit4'))}
        if back:
            arms[name]['back_leader'] = totals(1, .6, 1, 'hit4')
    return dict(study=ordered_mc_calibration_study(), holds={},
                coverage=dict(encountered=count + pending, admitted=count + pending, pending=pending,
                              held=0, scored=count), outcome_totals=arms,
                true_trifecta_zero_counts_before_scoring_floor=dict(current=0, candidate=0))


class OrderedMonteCarloPeriodTests(TestCase):
    def test_open_incomplete_pending_and_low_support_holds(self):
        partial = {DAYS[0]: report()}
        result = combine_ordered_mc_period(partial, observed_at='2026-12-09T23:59:59+09:00')
        self.assertEqual(result['state'], 'HELD_FUTURE_WINDOW_OPEN')
        result = combine_ordered_mc_period(partial, observed_at=CLOSED)
        self.assertEqual(result['state'], 'HELD_FUTURE_EVALUATION_DAYS')
        self.assertEqual(result['missing_days'], DAYS[1:])
        days = dict.fromkeys(DAYS)
        days.update({day: report(count=40) for day in DAYS[:3]})
        days[DAYS[3]] = report(pending=1)
        result = combine_ordered_mc_period(days, observed_at=CLOSED)
        self.assertEqual(result['state'], 'HELD_FUTURE_EVALUATION_DAYS')
        self.assertEqual(result['missing_days'], [DAYS[3]])
        self.assertEqual(result['pending_days'], [DAYS[3]])
        self.assertEqual((result['paired_jst_days'], result['paired_races']), (3, 120))
        days[DAYS[3]] = None
        result = combine_ordered_mc_period(days, observed_at=CLOSED)
        self.assertEqual(result['state'], 'HELD_FUTURE_PAIRED_COVERAGE')
        self.assertEqual((result['paired_jst_days'], result['paired_races']), (3, 120))

    def test_qualifies_only_in_shadow_and_pools_calibration_bins(self):
        reports = {day: report(bin_confidence=.7, hit=int(i % 2 == 0)) if i < 4 else None
                   for i, day in enumerate(DAYS)}
        result = combine_ordered_mc_period(reports, observed_at=CLOSED)
        self.assertEqual(result['state'], 'FUTURE_VALIDATED_SHADOW_ONLY')
        self.assertEqual((result['paired_jst_days'], result['paired_races']), (4, 100))
        self.assertFalse(result['operational_model_changed'])
        self.assertAlmostEqual(result['scores']['candidate']['trifecta']['ece_10_equal_width'], .2)
        self.assertEqual(result['candidate_minus_current_log_loss_ci95']['back_leader'], [0., 0.])
        self.assertEqual(result, combine_ordered_mc_period(dict(reversed(list(reports.items()))),
                                                           observed_at='2026-12-09T15:00:00Z'))
        body = {key: value for key, value in result.items() if key != 'evidence_sha256'}
        self.assertEqual(digest(body), result['evidence_sha256'])

    def test_existing_gate_rejects_higher_loss_and_known_checkpoint_regression(self):
        reports = {day: report(candidate_loss=1.8) if i < 4 else None for i, day in enumerate(DAYS)}
        result = combine_ordered_mc_period(reports, observed_at=CLOSED)
        self.assertEqual(result['state'], 'FUTURE_REJECTED')
        self.assertIn('TRIFECTA_LOG_LOSS_GAIN_UNCERTAIN', result['reasons'])

        bad_back = report()
        bad_back['outcome_totals']['candidate']['back_leader']['log_loss'] += 1
        reports = {day: bad_back if i < 4 else None for i, day in enumerate(DAYS)}
        result = combine_ordered_mc_period(reports, observed_at=CLOSED)
        self.assertEqual(result['state'], 'FUTURE_REJECTED')
        self.assertIn('BACK_LEADER_REGRESSION', result['reasons'])

    def test_unobserved_checkpoint_stays_out_of_finish_calibration_gate(self):
        reports = {day: report(back=False) if i < 4 else None for i, day in enumerate(DAYS)}
        result = combine_ordered_mc_period(reports, observed_at=CLOSED)
        self.assertEqual(result['state'], 'FUTURE_VALIDATED_SHADOW_ONLY')
        self.assertEqual(result['back_leader_paired_races'], 0)
        self.assertNotIn('back_leader', result['scores']['candidate'])

    def test_rejects_future_revision_or_forged_daily_totals(self):
        valid = report()
        bad_study = dict(valid, study=dict(valid['study'], study_sha256='0' * 64))
        bad_count = deepcopy(valid)
        bad_count['outcome_totals']['candidate']['exacta']['races'] = 3
        bad_bin = deepcopy(valid)
        bad_bin['outcome_totals']['candidate']['winner']['bins']['7'][0] = 100
        for day, value, now in (
            ('2026-12-02', None, CLOSED), (DAYS[-1], None, '2026-12-08T20:00:00+09:00'),
            (DAYS[0], bad_study, CLOSED), (DAYS[0], bad_count, CLOSED), (DAYS[0], bad_bin, CLOSED),
        ):
            with self.subTest(day=day, now=now), self.assertRaises(ValueError):
                combine_ordered_mc_period({day: value}, observed_at=now)
