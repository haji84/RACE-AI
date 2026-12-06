from hashlib import sha256
from unittest import TestCase

from race_ai.gorical.grade_round_form import _condition_arms, _venue_balanced_selection
from race_ai.gorical.model import _context, _context_match
from race_ai.gorical.round_stage import verified_scheduled_race_conditions
from tests.test_gorical_round_stage import round_fixture
from tests.test_gorical_meeting_day import bind_plaintext


class GradeRoundFormTest(TestCase):
    def test_original_authentication_recovers_the_grade_and_round_together(self):
        payload, meta, packet = round_fixture('A級準決勝')
        calendar = payload['baseline_arguments']['card_arguments']['calendar_receipt']
        body = calendar['raw_bytes'].replace('<img alt="架空等級">'.encode(),
                                              b'<img alt="F1" src="/sp/static/img/icon/grade/ico_f1.png">')
        self.assertNotEqual(calendar['raw_bytes'], body)
        calendar.update(raw_bytes=body, expected_sha256=sha256(body).hexdigest())
        bind_plaintext(payload, meta)
        self.assertEqual(verified_scheduled_race_conditions(payload, meta, packet), ('F1', 'SEMI_FINAL'))

    def test_combination_is_the_only_difference_in_the_model_context(self):
        ordinary, enriched = _condition_arms({'venue':'26'}, ('F1', 'SEMI_FINAL'))
        self.assertEqual(ordinary, {'venue':'26','grade':'F1','round_type':'SEMI_FINAL'})
        self.assertEqual(enriched, dict(ordinary, grade_round='F1/SEMI_FINAL'))
        self.assertEqual(_context(enriched), enriched)
        other, other_enriched = _condition_arms({'venue':'26'}, ('F2', 'SEMI_FINAL'))
        self.assertLess(_context_match(enriched, other_enriched), _context_match(ordinary, other))
        self.assertEqual(_condition_arms({'venue':'26'}, (None,'SEMI_FINAL')),
                         ({'venue':'26','round_type':'SEMI_FINAL'}, {'venue':'26','round_type':'SEMI_FINAL'}))
        with self.assertRaisesRegex(ValueError, 'CONDITION'):
            _condition_arms({'grade':'F2'}, ('F1','SEMI_FINAL'))

    def test_fixed_selection_spreads_coverage_before_taking_another_venue_slot(self):
        rows = ['202612042601','202612042602','202612043401','202612045501','202612045502']
        selected = _venue_balanced_selection(rows, 4)
        self.assertEqual(len(set(selected)), 4)
        self.assertEqual({rid[8:10] for rid in selected[:3]}, {'26','34','55'})
        self.assertEqual(selected, _venue_balanced_selection(list(reversed(rows)), 4))
