"""Focused checks for the frozen exacta / ordered third experiment."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from research.chatgpt_dt_r1 import archive_ordered_third_line as study
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.history_mix_study import _score
from research.chatgpt_dt_r1.model import RankModel


def card(groups, *, known=True, applicable=True):
    cars = [1, 2, 3, 4, 5, 6]
    return dict(riders=[dict(car=car) for car in cars], line_groups=groups,
                lines_known=known, lines_applicable=applicable, feature_names=('fixture',),
                features=np.asarray([[float(i)] for i in cars]))


class OrderedThirdLineTest(unittest.TestCase):
    def test_basis_distinguishes_the_candidate_relative_to_ordered_prefix(self):
        row = card([[1, 3, 4], [2, 5], [6]])
        lines = study.line_membership(row, (1, 2, 3, 4, 5, 6))
        np.testing.assert_array_equal(study.third_basis(1, 3, (2, 4), lines), [[0, 0, 0, 0], [1, 0, 1, 0]])
        np.testing.assert_array_equal(study.third_basis(3, 1, (2, 4), lines), [[0, 0, 0, 0], [1, 0, -1, 0]])
        np.testing.assert_array_equal(study.third_basis(1, 2, (3, 5, 6), lines),
                                      [[0, 1, 0, 1], [0, 1, 0, -1], [0, 0, 0, 0]])
        np.testing.assert_array_equal(study.third_basis(2, 1, (3, 5, 6), lines),
                                      [[0, 1, 0, -1], [0, 1, 0, 1], [0, 0, 0, 0]])

    def test_frozen_native_law_and_exacta_are_preserved_under_order_correction(self):
        row = card([[1, 3, 4], [2, 5], [6]])
        model = RankModel.zero(row['feature_names'])
        model.weights[0, 0] = .07
        model.weights[2, 0] = -.12
        out = study.forecast(model, row, dict(symmetric=np.array([.2, .3]), ordered=np.array([.2, .3, .4, 2.])))
        baseline = model.distribution(row)
        native_exactas = {tuple(t['cars']): t['probability'] for t in baseline['exactas']}
        native_tri = {tuple(t['cars']): t['probability'] for t in baseline['trifectas']}
        self.assertEqual(dict(zip(out.exacta_tickets, out.exacta, strict=True)), native_exactas)
        self.assertEqual(dict(zip(out.trifecta_tickets, out.joints['fixed_462'].ravel(), strict=True)), native_tri)
        for joint in out.joints.values():
            np.testing.assert_allclose(joint.sum(axis=1), out.exacta, rtol=0, atol=1e-13)
        first = out.exacta_tickets.index((1, 2))
        reverse = out.exacta_tickets.index((2, 1))
        self.assertFalse(np.allclose(out.joints['ordered'][first] / out.exacta[first],
                                     out.joints['ordered'][reverse] / out.exacta[reverse]))
        self.assertGreater(out.diagnostics['ordered_top_third_reversals'], 0)
        self.assertEqual(out.diagnostics['native_swap_failures'], 0)
        result = (1, 2, 5)
        for key, value in _score(native_tri, result).items():
            self.assertAlmostEqual(study.score(out, result)['fixed_462'][key], value)

    def test_unknown_inapplicable_and_partial_lines_are_native_byte_for_byte(self):
        model = RankModel.zero(('fixture',))
        corrections = dict(symmetric=np.array([.2, .3]), ordered=np.array([.2, .3, .4, 2.]))
        for row in (card([[1, 2, 3, 4, 5, 6]], known=False),
                    card([[1, 2, 3, 4, 5, 6]], applicable=False), card([[1, 2, 3, 4, 5]], known=False)):
            with self.subTest(lines=row['line_groups'], known=row['lines_known'], applicable=row['lines_applicable']):
                out = study.forecast(model, row, corrections)
                self.assertFalse(out.known_line)
                self.assertIs(out.joints['symmetric'], out.joints['fixed_462'])
                self.assertIs(out.joints['ordered'], out.joints['fixed_462'])
        self.assertFalse(study.line_membership(card([[1, 2, 3, 4, 5]]), (1, 2, 3, 4, 5, 6)))

    def test_all_predictions_in_a_period_precede_scoring_the_first_truth(self):
        rows = [(object(), card([[1, 3, 4], [2, 5], [6]])) for _ in range(2)]
        batches = [('day-one', rows[:1]), ('day-two', rows[1:])]
        events = []
        ranker = RankModel.zero(('fixture',))
        corrections = dict(symmetric=np.zeros(2), ordered=np.zeros(4))

        def forecast(*args):
            events.append('forecast')
            return real_forecast(*args)

        def read_truth(_record):
            events.append('truth')
            return (1, 2, 3)

        real_forecast = study.forecast
        with patch.object(study, 'forecast', side_effect=forecast), patch.object(study, '_result_key', side_effect=read_truth):
            report = study.evaluate(batches, ranker, corrections)
        self.assertEqual(events, ['forecast', 'forecast', 'truth', 'truth'])
        self.assertEqual(report['coverage']['common'], 2)
        self.assertFalse(report['passed'])
        self.assertIn('tri12', report['arms']['ordered']['hits'])
        self.assertIn('tri9', report['paired_differences']['symmetric'])

    def test_study_runs_both_fits_and_evaluations_with_the_pinned_ranker_on_fixtures(self):
        def record(day, number, truth, *, known=True, num_riders=6):
            row = card([[1, 3, 4], [2, 5], [6]] if known else [], known=known)
            row.pop('features')
            row.pop('feature_names')
            row['riders'] = [dict(car=car, competition_points=90. - car, identity_key=f'fixture-{car}',
                                  identity_usable=True) for car in range(1, num_riders + 1)]
            row.update(race_id=f'fixture-{number}', day=day, venue_code='11', race_class='A1',
                       field_size=num_riders, field_supported=num_riders >= 3, cohort='retrospective',
                       top3=truth, finish=truth or (), result_status='COMPLETE' if truth else 'MISSING')
            row['input_sha256'] = input_digest(row)
            return row

        records = [
            record('2026-01-31', 1, (1, 2, 3)),
            record('2026-02-02', 2, (1, 2, 3)),
            record('2026-03-10', 3, (2, 1, 5)),
            record('2026-04-20', 4, (3, 1, 4)),
            record('2026-05-02', 5, (2, 1, 5)),
            record('2026-05-02', 6, (3, 1, 4), known=False),
            record('2026-05-02', 7, None),
            record('2026-05-02', 8, None, known=False, num_riders=2),
            record('2026-06-02', 9, (1, 2, 3)),
            record('2026-07-01', 10, (1, 2, 3)),
        ]
        with (TemporaryDirectory() as tmp,
              patch.object(study, 'load_archives', return_value=(records, dict(dataset_sha256='a' * 64)))):
            out = Path(tmp) / 'aggregate.json'
            study.run(Path(tmp) / 'keirin.db', out)
            report = json.loads(out.read_bytes())
        self.assertEqual(report['fit']['training_races'], 3)
        self.assertEqual(report['fit']['arms']['ordered']['input_columns'], list(study.COLUMNS))
        self.assertEqual(report['evaluation']['may']['coverage'], dict(
            registered=4, input_held=1, result_held=1, result_missing=1, common=2, ready_with_known_line=2,
            ready_without_known_line=1, common_with_known_line=1, common_without_known_line=1))
        self.assertEqual(report['evaluation']['june']['coverage']['common'], 1)
        self.assertEqual(report['evaluation']['may']['diagnostics']['native_swap_failures'], 0)
        self.assertNotIn('fixture-', json.dumps(report))
        self.assertFalse(report['production_promoted'])


if __name__ == '__main__':
    unittest.main()
