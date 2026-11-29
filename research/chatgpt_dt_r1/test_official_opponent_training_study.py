"""Source-free checks for the chronological official opponent-form experiment."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import permutations
import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1 import official_back_residual as residual
from research.chatgpt_dt_r1 import official_opponent_training_study as study
from scripts import keirin_dt_r1_official_holdout as cli


JOINT = {order: 1 / 6 for order in permutations((1, 2, 3))}
ADJUSTED = {1: .35, 2: -.1, 3: 0.}
PLAIN = {1: .25, 2: 0., 3: -.25}


def cases(day, count, *, observed=True):
    out = {}
    for index in range(count):
        rid = day.replace('-', '') + f'{index // 12 + 11:02d}{index % 12 + 1:02d}'
        values = ADJUSTED if observed else dict.fromkeys(ADJUSTED, 0.)
        out[rid] = dict(day=day, race_id=rid, joint=JOINT, opponent_form=dict(
            adjusted=values, plain=PLAIN if observed else values, starts={i: int(observed) for i in ADJUSTED},
            pair_exposures=6 if observed else 0))
    return out


class OpponentTrainingStudyTests(unittest.TestCase):
    def test_cli_uses_only_the_fixed_opponent_study_when_selected(self):
        args = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public',
                '--opponent-form-residual']
        with patch.object(cli, 'run', return_value={'state': study.SCORED}) as run, redirect_stdout(StringIO()):
            self.assertEqual(cli.main(args), 0)
            self.assertTrue(run.call_args.kwargs['opponent_form_residual'])
            self.assertFalse(run.call_args.kwargs['back_form_residual'])
        for extra in (['--day', study.TRAIN_DAY], ['--back-form-residual'], ['--earlier-batch']):
            with self.subTest(extra=extra), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                cli.main(args + extra)

    def test_missing_informative_history_stops_before_target_results(self):
        training = cases(study.TRAIN_DAY, 35, observed=False)
        results = Mock()
        report = study.compare(lambda _: (training, {}, 35), results,
                               frozen_model_sha='a' * 64, source_pin='b' * 40)
        self.assertEqual(report['state'], 'HOLD_DT_R1_OFFICIAL_OPPONENT_TRAINING_SUPPORT')
        self.assertEqual(report['training']['adjusted_informative_races'], 0)
        self.assertEqual(report['training']['matched_t15_inputs'], 35)
        results.assert_not_called()

    def test_history_gate_runs_again_after_admitting_older_official_finishes(self):
        training = cases(study.TRAIN_DAY, 31)
        inputs = Mock(return_value=(training, {}, 31))

        def results(day, ids):
            self.assertEqual(day, study.TRAIN_DAY)
            return {ids[0]: (1, 2, 3)}, {'MISSING_SAVED_RESULT': 30}

        report = study.compare(inputs, results, frozen_model_sha='a' * 64, source_pin='b' * 40)
        self.assertEqual(report['state'], 'HOLD_DT_R1_OFFICIAL_OPPONENT_TRAINING_SUPPORT')
        self.assertEqual(report['training']['adjusted_informative_races'], 31)
        self.assertEqual(report['training']['informative_races_with_result'], {'plain': 1, 'adjusted': 1})
        inputs.assert_called_once_with(study.TRAIN_DAY)

    def test_controls_fit_once_and_all_predictions_precede_development_results(self):
        events = []

        def inputs(day):
            events.append(('inputs', day))
            count = 30 if day == study.TRAIN_DAY else 3
            return cases(day, count), {}, count

        def results(day, ids):
            events.append(('results', day))
            return dict.fromkeys(ids, (1, 2, 3)), {}

        def fit(fit_cases, *, before):
            values = [case['features'] for case in fit_cases]
            self.assertEqual(len(values), 30)
            self.assertEqual(before, study.DEVELOPMENT_DAY)
            self.assertTrue(all(row == values[0] for row in values))
            events.append(('fit', values[0]))
            return .25

        def predict(joint, feature, coefficient):
            events.append(('predict', feature))
            self.assertEqual(coefficient, .25)
            return joint

        with (patch.object(study, 'fit_numeric_coefficient', side_effect=fit),
              patch.object(study, 'adjust_numeric_joint', side_effect=predict)):
            report = study.compare(inputs, results, frozen_model_sha='a' * 64, source_pin='b' * 40)
        self.assertEqual(events[:5], [('inputs', study.TRAIN_DAY), ('results', study.TRAIN_DAY),
                                     ('fit', PLAIN), ('fit', ADJUSTED), ('inputs', study.DEVELOPMENT_DAY)])
        self.assertEqual(events[5:-1], [('predict', PLAIN), ('predict', ADJUSTED)] * 3)
        self.assertEqual(events[-1], ('results', study.DEVELOPMENT_DAY))
        self.assertEqual(report['development']['common_scored_races'], 3)
        self.assertEqual(report['development']['adjusted']['tri1'], report['development']['plain']['tri1'])
        self.assertFalse(report['continuation_condition'])
        self.assertFalse(report['independent_future_verified'])

    def test_scalar_correction_preserves_second_and_third_given_the_winner(self):
        adjusted = residual.adjust_numeric_joint(JOINT, ADJUSTED, .5)
        self.assertGreater(adjusted[(1, 2, 3)], JOINT[(1, 2, 3)])
        for first in ADJUSTED:
            orders = [order for order in JOINT if order[0] == first]
            mass = sum(adjusted[order] for order in orders)
            self.assertAlmostEqual(adjusted[orders[0]] / mass, .5)
        self.assertEqual(residual.adjust_numeric_joint(JOINT, dict.fromkeys(ADJUSTED, 0.), .5), JOINT)
        with self.assertRaises(ValueError):
            residual.adjust_numeric_joint(JOINT, dict(ADJUSTED, **{'1': .5}), .5)
