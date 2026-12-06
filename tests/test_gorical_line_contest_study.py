from datetime import datetime, timezone
import unittest

from race_ai.gorical import line_contest_study as study
from race_ai.gorical.model import SimulationConfig, predict
from research.chatgpt_dt_r1.policy import digest


class LineContestStudyTests(unittest.TestCase):
    def test_registration_is_bounded_and_does_not_reopen_historical_cases(self):
        for day in ('2026-12-06', '2027-02-08'):
            with self.subTest(day=day):
                self.assertFalse(study.study_active(day))
        for day in ('2026-12-07', '2027-02-07'):
            with self.subTest(day=day):
                self.assertTrue(study.study_active(day))
        self.assertEqual(study.MAX_TRIAL_PAIRS_PER_RUN, 2)
        self.assertEqual(study.STUDY_SHA256, digest(study.REGISTRATION))
        self.assertIsNone(study.checked_prospective_contest({'forecast': {}}, '2026-12-07'))

    def test_readback_rebuilds_the_laws_input_bindings_from_authenticated_layout(self):
        day = '2026-12-07'
        as_of = datetime(2026, 12, 7, 1, tzinfo=timezone.utc).isoformat()
        layout = [[1, (2, 7), 3], [4, 5], [6]]
        args = dict(race_id='202612079801', cutoff_at='2026-12-07T10:30:00+09:00', inputs_as_of=as_of,
                    entrants=[dict(number=car, rider_id=f'rider-{car}', pre_rating=70 + car) for car in range(1, 8)])
        config = SimulationConfig()
        baseline = predict(args, [], seed=123, config=config)
        candidate = predict(dict(args, line_hypotheses=study.contest_hypotheses(layout)), [], seed=123, config=config)
        case = dict(forecast=baseline, race_id=args['race_id'], line_status='CONTESTED',
                    cutoff_at=args['cutoff_at'], inputs_as_of=as_of, training_sha256=baseline['training_sha256'],
                    contest_forecast=candidate, contest_forecast_sha256=digest(candidate),
                    contest_study_sha256=study.STUDY_SHA256, contest_layout_sha256=digest(layout))
        self.assertIs(study.checked_prospective_contest(case, day), candidate)
        study.verify_official_contest_input(case, args, layout)
        bounded = study.run_bounded_contest(dict(args, line_hypotheses=study.contest_hypotheses(layout)), [], 123)
        self.assertEqual(bounded['input_sha256'], candidate['input_sha256'])
        self.assertEqual(bounded['trifecta'], candidate['trifecta'])
        swapped = [[1, (2, 6), 3], [4, 5], [7]]
        with self.assertRaisesRegex(ValueError, 'LAYOUT_BINDING'):
            study.verify_official_contest_input(case, args, swapped)
        larger_score = dict(args, entrants=[dict(row, pre_rating=100) for row in args['entrants']])
        with self.assertRaisesRegex(ValueError, 'INPUT_BINDING'):
            study.verify_official_contest_input(case, larger_score, layout)

        for change in (dict(contest_study_sha256='f' * 64), dict(contest_forecast_sha256='f' * 64),
                       dict(line_status='MISSING'), dict(contest_layout_sha256=None)):
            with self.subTest(changed=tuple(change)), self.assertRaises(ValueError):
                study.checked_prospective_contest(dict(case, **change), day)
        altered = dict(candidate, training_sha256='d' * 64)
        with self.assertRaises(ValueError):
            study.checked_prospective_contest(dict(case, contest_forecast=altered,
                                                 contest_forecast_sha256=digest(altered)), day)
        malformed = dict(candidate, trifecta={'1-2-3': 1})
        with self.assertRaises(ValueError):
            study.checked_prospective_contest(dict(case, contest_forecast=malformed,
                                                 contest_forecast_sha256=digest(malformed)), day)
        with self.assertRaises(ValueError):
            study.checked_prospective_contest(case, '2026-12-06')


if __name__ == '__main__':
    unittest.main()
