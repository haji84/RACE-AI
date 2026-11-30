"""Verify the result-blind paired shadow against real frozen inference."""
from collections import defaultdict
from math import fsum
import unittest
from unittest.mock import Mock

from research.chatgpt_dt_r1 import contest_site_shadow as shadow
from research.chatgpt_dt_r1.policy import digest
from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay, card_from_kdreams
from research.chatgpt_dt_r1.public_shortlists import MODEL, MODEL_SHA
from tests.test_keirin_dt_r1_public_card_replay import KDREAMS_CUTOFF, RACE_ID, REPO, receipt, source_page


PREDICTION = '2030-01-15T17:00:00+09:00'
CONTEST = ('bracket_open', (2, '競り'), (3, '競り'), 'bracket_close')
LINE = (1, *CONTEST, 'space', 4, 5)


class ContestSiteShadowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.replay = PublicCardReplay(REPO)

    def pair(self, raw, **kwargs):
        return shadow.predict_contest_pair(self.replay, race_id=RACE_ID, raw=raw, receipt=receipt(raw),
                                           prediction_at=PREDICTION, **kwargs)

    def test_unchanged_direct_and_equal_weight_mixture_of_full_ticket_laws(self):
        raw = source_page(formation=LINE)
        pair = self.pair(raw, cutoff_hint=KDREAMS_CUTOFF)
        card = card_from_kdreams(RACE_ID, raw, receipt(raw))
        direct = self.replay.predict(card, calculated_at=PREDICTION)
        self.assertEqual(pair['direct'], direct)
        self.assertEqual(pair['source']['receipt_sha256'], digest(receipt(raw)))
        self.assertEqual(pair['source']['bytes_sha256'], receipt(raw)['bytes_sha256'])
        self.assertEqual(pair['source']['cutoff_at'], KDREAMS_CUTOFF)
        self.assertEqual(pair['prediction_at'], PREDICTION)
        self.assertEqual(pair['direct_forecast_sha256'], digest(direct['forecast']))
        self.assertFalse(pair['independent_pre_cutoff_seal_verified'])
        self.assertFalse(pair['production_promoted'])
        rival_layouts = ([[1, 2], [4, 5], [3]], [[1, 3], [4, 5], [2]])
        self.assertEqual([item['line_groups'] for item in pair['hypotheses']], list(rival_layouts))
        self.assertEqual([(item['occupant_car'], item['solo_car'], item['weight']) for item in pair['hypotheses']],
                         [(2, 3, .5), (3, 2, .5)])
        cards = {key: value for key, value in card.items() if key != 'line_status'}
        distributions = []
        for groups, hypothesis in zip(rival_layouts, pair['hypotheses'], strict=True):
            output = self.replay.predict(dict(cards, line_groups=groups), calculated_at=PREDICTION)
            self.assertEqual(hypothesis['forecast_sha256'], digest(output['forecast']))
            distributions.append({tuple(row['cars']): row['probability'] for row in output['forecast']['trifectas']})
        mixture = pair['mixture']['forecast']
        self.assertEqual((mixture['model_id'], mixture['model_sha256']), (MODEL, MODEL_SHA))
        self.assertEqual(mixture['cohort'], 'retrospective')
        self.assertIsNone(mixture['prediction_at'])
        self.assertEqual(pair['mixture_forecast_sha256'], digest(mixture))
        self.assertEqual(len(mixture['trifectas']), 60)
        self.assertEqual(len(mixture['exactas']), 20)
        self.assertAlmostEqual(fsum(row['probability'] for row in mixture['trifectas']), 1.0)
        self.assertAlmostEqual(fsum(row['probability'] for row in mixture['exactas']), 1.0)
        exactas = defaultdict(list)
        for row in mixture['trifectas']:
            key = tuple(row['cars'])
            self.assertAlmostEqual(row['probability'], (distributions[0][key] + distributions[1][key]) / 2)
            exactas[key[:2]].append(row['probability'])
        for row in mixture['exactas']:
            self.assertAlmostEqual(row['probability'], fsum(exactas[tuple(row['cars'])]))
        self.assertGreater(len(pair['mixture']['selection']['tickets']), 0)
        self.assertEqual(pair['mixture']['selection']['selected_at'], PREDICTION)
        self.assertNotEqual(mixture['trifectas'], direct['forecast']['trifectas'])

    def test_exact_t_minus_fifteen_retains_existing_shadow_margin(self):
        raw = source_page(formation=LINE)
        boundary = '2030-01-15T20:00:00+09:00'
        pair = shadow.predict_contest_pair(self.replay, race_id=RACE_ID, raw=raw, receipt=receipt(raw),
                                           prediction_at=boundary)
        self.assertEqual(pair['mixture']['selection']['selected_at'], boundary)
        self.assertFalse(pair['independent_pre_cutoff_seal_verified'])

    def test_receipt_and_cutoff_guards_run_before_inference(self):
        raw = source_page(formation=LINE)
        replay = Mock()
        observed = receipt(raw)
        for receipt_fields, prediction, hint in (
            ({'bytes_sha256': '0'*64}, PREDICTION, None),
            ({'bytes': len(raw) - 1}, PREDICTION, None),
            ({'captured_at': '2030-01-14T23:59:00+09:00'}, PREDICTION, None),
            ({'captured_at': '2030-01-15T18:00:00+09:00'}, PREDICTION, None),
            ({}, '2030-01-15T20:00:01+09:00', None),
            ({}, '2030-01-15T17:00:00', None),
            ({}, PREDICTION, '2030-01-15T20:16:00+09:00'),
        ):
            with self.subTest(receipt_fields=receipt_fields, prediction=prediction, hint=hint):
                with self.assertRaises(ValueError):
                    shadow.predict_contest_pair(replay, race_id=RACE_ID, raw=raw,
                        receipt=dict(observed, **receipt_fields), prediction_at=prediction, cutoff_hint=hint)
        replay.predict.assert_not_called()

    def test_exactly_one_explicit_second_position_and_non_girls_required(self):
        replay = Mock()
        exceptions = (
            source_page(formation=(1, 4, *CONTEST, 'space', 5)),
            source_page(formation=(1, 'bracket_open', 2, 3, 'bracket_close', 'space', 4, 5)),
            source_page(formation=(1, *CONTEST, 'space', 4, 4)),
            source_page(formation=LINE, class_label='ガールズ予選'),
            source_page(formation=(1, *CONTEST, 'bracket_open', (4, '競り'), (5, '競り'), 'bracket_close')),
            source_page(formation=(1, 2, 'space', 3, 4, 5)),
        )
        for raw in exceptions:
            with self.subTest(raw_size=len(raw)), self.assertRaises(ValueError):
                shadow.predict_contest_pair(replay, race_id=RACE_ID, raw=raw,
                                             receipt=receipt(raw), prediction_at=PREDICTION)
        replay.predict.assert_not_called()
