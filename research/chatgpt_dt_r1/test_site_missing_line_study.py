import unittest

from .data import input_digest
from .features import FeatureBuilder
from .site_missing_line_study import _wider, site_card


class SiteMissingLineStudyTests(unittest.TestCase):
    def test_only_line_topology_differs_and_no_answers_or_identity_enter(self):
        riders = [dict(car=car, rider_class='S1', style='NIGE' if car == 1 else 'OI',
                       competition_points=103 - car, published_line_role='先頭',
                       identity_key=str(car), identity_usable=True)
                  for car in (1, 2, 3)]
        source = dict(race_id='202611011001', day='2026-11-01', venue_code='10',
                      race_class='S', race_type='予選', meeting_grade='F1', field_size=3,
                      field_supported=True, riders=riders, lines_applicable=True,
                      line_status='KNOWN', lines_known=True, line_groups=[[1, 2], [3]],
                      published_line_groups=[[1, 2], [3]], top3=[3, 2, 1],
                      finish=[3, 2, 1], result_rows=[{'rank': 1}], result_status='FINAL')
        source['input_sha256'] = input_digest(source)
        observed = site_card(source, keep_lines=True)
        hidden = site_card(source, keep_lines=False)
        line_fields = {'line_status', 'lines_known', 'line_groups', 'published_line_groups', 'input_sha256'}
        self.assertEqual({k: v for k, v in observed.items() if k not in line_fields},
                         {k: v for k, v in hidden.items() if k not in line_fields})
        self.assertEqual(observed['line_groups'], [[1, 2], [3]])
        self.assertEqual(hidden['line_groups'], [])
        self.assertFalse(hidden['lines_known'])
        self.assertEqual(hidden['line_status'], 'MISSING')
        for projected in (observed, hidden):
            self.assertTrue({'top3', 'finish', 'result_rows', 'result_status'}.isdisjoint(projected))
            self.assertEqual(projected['input_sha256'], input_digest(projected))
            for rider in projected['riders']:
                self.assertFalse(rider['identity_usable'])
                self.assertIsNone(rider['identity_key'])
                self.assertNotIn('published_line_role', rider)
        frozen = _wider(FeatureBuilder().transform(hidden), None)
        self.assertEqual(frozen['features'].shape, (3, 462))
        self.assertEqual(frozen['context_evidence']['as_of'], '2026-11-30T15:00:00+00:00')
