from itertools import permutations
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from research.chatgpt_dt_r1 import official_back_training_study as study
from scripts import keirin_dt_r1_official_holdout as cli


class OfficialBackTrainingStudyTests(unittest.TestCase):
    def test_training_label_revised_after_the_development_boundary_is_held(self):
        store = SimpleNamespace(index={'results': {
            'before': [{'observed_at': '2026-11-27T23:59:00+09:00'}],
            'late': [{'observed_at': '2026-11-27T23:55:00+09:00'},
                     {'observed_at': '2026-11-28T00:01:00+09:00'}],
        }})
        admitted, held = study._training_result_ids(store, ('before', 'late', 'missing'))
        self.assertEqual(admitted, ['before', 'missing'])
        self.assertEqual(held, 1)

    def test_cli_uses_only_the_fixed_back_form_study_when_selected(self):
        args = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public',
                '--back-form-residual']
        with (patch.object(cli, 'run', return_value={'state': 'DT_R1_OFFICIAL_PRIOR_B_STUDY_SCORED'}) as run,
              redirect_stdout(StringIO())):
            self.assertEqual(cli.main(args), 0)
            self.assertTrue(run.call_args.kwargs['back_form_residual'])
        for extra in (['--day', study.TRAIN_DAY], ['--winner-residual'], ['--earlier-batch']):
            with (self.subTest(extra=extra), patch.object(cli, 'run') as run,
                  redirect_stderr(StringIO()), self.assertRaises(SystemExit)):
                cli.main(args + extra)
                run.assert_not_called()

    def test_fit_closes_before_development_and_every_prediction_precedes_its_result(self):
        events = []
        law = {triple: 1 / 6 for triple in permutations((1, 2, 3))}
        back = {car: dict(observed_starts=1, back_leads=int(car == 1)) for car in (1, 2, 3)}

        def inputs(day):
            events.append(('inputs', day))
            race = day.replace('-', '') + '1101'
            return {race: dict(day=day, race_id=race, joint=law, back_form=back)}, {'SOURCE_UNADMITTED': 1}, 2

        def results(day, races):
            events.append(('results', day))
            return {race: (1, 2, 3) for race in races}, {}

        def fit(cases, *, before):
            self.assertEqual(before, study.DEVELOPMENT_DAY)
            self.assertEqual([case['day'] for case in cases], [study.TRAIN_DAY])
            self.assertEqual([case['winner'] for case in cases], [1])
            events.append(('fit', before))
            return .2

        def adjust(joint, form, coefficient):
            self.assertEqual(form, back)
            self.assertEqual(coefficient, .2)
            events.append(('prediction', study.DEVELOPMENT_DAY))
            return joint

        with (patch.object(study, 'fit_coefficient', side_effect=fit),
              patch.object(study, 'adjust_joint', side_effect=adjust)):
            report = study.compare(inputs, results, frozen_model_sha='1' * 64, source_pin='2' * 40)
        self.assertEqual(events, [('inputs', study.TRAIN_DAY), ('results', study.TRAIN_DAY),
                                  ('fit', study.DEVELOPMENT_DAY), ('inputs', study.DEVELOPMENT_DAY),
                                  ('prediction', study.DEVELOPMENT_DAY), ('results', study.DEVELOPMENT_DAY)])
        self.assertEqual(report['training']['used_races'], 1)
        self.assertEqual(report['development']['common_scored_races'], 1)
        self.assertEqual(report['development']['frozen']['tri1'], report['development']['b_residual']['tri1'])
        self.assertFalse(report['independent_future_verified'])
        self.assertNotIn('coefficient', report)
