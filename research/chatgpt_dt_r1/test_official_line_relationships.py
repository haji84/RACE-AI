"""Synthetic formula and proof checks for the official seven-column bridge."""

from copy import deepcopy
import unittest

import numpy as np

from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.features import FEATURE_NAMES, FeatureBuilder, _bind_feature_input
from research.chatgpt_dt_r1.model import _verify_feature_binding
from research.chatgpt_dt_r1.official_line_relationships import LINE_RELATIONSHIP_NAMES, augment
from research.chatgpt_dt_r1.policy import digest
from research.chatgpt_dt_r1.test_official_opponent_form import past, target
from research.chatgpt_dt_r1.test_official_tactics_input_audit import projection


AT = '2026-11-29T11:00:00+09:00'


def card(day, groups, *, ranks=(3, 2, 1, 4), status='FINISHED'):
    # Historical car 3 maps to target car 1 via official registration.
    row = past(day, entrants=((1, '000003', 100.), (2, '000002', 100.),
                              (3, '000001', 100.), (4, '000004', 100.)),
               outcomes=tuple((car, status if car == 4 else 'FINISHED', rank)
                              for car, rank in enumerate(ranks, 1)))
    row.update(lines_known=bool(groups), lines_applicable=True, line_groups=groups, published_line_groups=groups)
    row['input_sha256'] = input_digest(row)
    return row


def verifier(packet):
    return dict(verified=True, independent=True, verifier='synthetic-archive',
                payload_sha256=digest(packet), receipt_sha256='e'*64)


class OfficialLineRelationshipsTests(unittest.TestCase):
    def test_hand_calculated_archive_formula_and_registration_join(self):
        rows = [card('2026-11-28', [[3, 2], [1, 4]]),
                card('2026-11-22', [[1, 3], [2, 4]], ranks=(2, 1, 4, 3))]
        base = target(rows)
        before = base['features'].copy()
        featured = augment(base, prediction_at=AT, history_records=rows, history_verifier=verifier)
        self.assertEqual(featured['feature_names'], FEATURE_NAMES + LINE_RELATIONSHIP_NAMES)
        np.testing.assert_array_equal(before, featured['features'][:, :106])
        np.testing.assert_array_equal(before, base['features'])
        np.testing.assert_allclose(featured['features'][:, 106:], [
            [1/9, 1/18, 1/18, 1/9, 1/18, 1/9, 1/9],
            [1/9, -1/18, 0, 1/9, 1/18, 1/9, -1/9],
            [0, 0, 0, 0, 0, 0, 0],
        ])
        evidence = featured['history_evidence']['line_relationship']
        self.assertEqual(evidence['eligible_history_races'], 2)
        self.assertEqual(evidence['latest_earlier_day'], '2026-11-28')
        self.assertTrue(evidence['target_lines_known'])
        self.assertEqual(evidence['per_car_samples'], {
            '1': {'role': 1, 'teammate': 1, 'adjacent': 1},
            '2': {'role': 1, 'teammate': 1, 'adjacent': 1},
            '3': {'role': 0, 'teammate': 0, 'adjacent': 0},
        })
        _verify_feature_binding(featured, required=True)
        self.assertNotEqual(featured['feature_input_sha256'], base['feature_input_sha256'])
        self.assertNotIn('000001', str(evidence))

    def test_three_rider_line_averages_both_middle_edges_with_their_signs(self):
        rows = [card('2026-11-28', [[3, 2, 1], [4]])]
        base = target(rows)
        groups = [[1, 2, 3]]
        base = dict(base, line_groups=groups, published_line_groups=groups)
        base['input_sha256'] = input_digest(base)
        recomputed = _bind_feature_input(dict(FeatureBuilder().transform(base),
                                             history_evidence=base['history_evidence']))
        result = augment(recomputed, prediction_at=AT, history_records=rows, history_verifier=verifier)
        np.testing.assert_allclose(result['features'][:, -4:], [
            [1/9, 0, 1/9, 1/9], [1/9, 0, 1/9, 0.], [1/9, 0, 1/9, -1/9],
        ])
        samples = result['history_evidence']['line_relationship']['per_car_samples']
        self.assertEqual(samples['2'], {'role': 1, 'teammate': 2, 'adjacent': 2})

    def test_reverse_line_order_does_not_create_directional_support(self):
        rows = [card('2026-11-28', [[2, 3], [1, 4]])]
        result = augment(target(rows), prediction_at=AT, history_records=rows, history_verifier=verifier)
        np.testing.assert_allclose(result['features'][:2, 106+3], [1/9, 1/9])
        np.testing.assert_array_equal(result['features'][:, -2:], np.zeros((3, 2)))

    def test_unverified_cards_ties_and_nonfinishes_do_not_create_observations(self):
        rows = [card('2026-11-28', [[3, 2], [1, 4]], ranks=(3, 1, 1, 4)),
                card('2026-11-27', [[3, 2], [1, 4]], ranks=(3, 2, 1, None), status='FALL_DNF'),
                card('2026-11-26', [])]
        result = augment(target(rows), prediction_at=AT, history_records=rows, history_verifier=verifier)
        np.testing.assert_array_equal(result['features'][:, 106:], np.zeros((3, 7)))
        self.assertEqual(result['history_evidence']['line_relationship']['eligible_history_races'], 0)
        baseless = projection(known_order=False)
        baseless['history_evidence']['official_support'] = target([])['history_evidence']['official_support']
        result = augment(_bind_feature_input(baseless), prediction_at=AT, history_records=[], history_verifier=None)
        self.assertEqual(result['history_evidence']['line_relationship']['per_car_samples'], {})
        self.assertFalse(result['history_evidence']['line_relationship']['target_lines_known'])

    def test_rejects_bad_chronology_receipt_and_leaky_or_changed_records(self):
        row = card('2026-11-28', [[3, 2], [1, 4]])
        for rows in ([card('2026-11-29', [[3, 2], [1, 4]])],
                     [card('2026-11-30', [[3, 2], [1, 4]])],
                     [card('2026-11-21', [[3, 2], [1, 4]])], [row, row]):
            with self.subTest(size=len(rows)), self.assertRaises(ValueError):
                augment(target(rows), prediction_at=AT, history_records=rows, history_verifier=verifier)
        for changes in (dict(result_at='2026-11-29T11:00:01+09:00'),
                        dict(line_groups=[[3, 2], [1, 2]]), dict(official_result_authenticated=False)):
            other = dict(row, **changes)
            other['input_sha256'] = input_digest(other)
            with self.assertRaises(ValueError):
                augment(target([other]), prediction_at=AT, history_records=[other], history_verifier=verifier)
        other = deepcopy(row)
        other['riders'][0]['identity_key'] = '0'*64
        other['input_sha256'] = input_digest(other)
        with self.assertRaises(ValueError):
            augment(target([other]), prediction_at=AT, history_records=[other], history_verifier=verifier)
        for bad_receipt in (dict(independent=False), dict(receipt_sha256='f'*64)):
            with self.assertRaises(ValueError):
                augment(target([row]), prediction_at=AT, history_records=[row],
                        history_verifier=lambda packet: dict(verifier(packet), **bad_receipt))
        changed = dict(row, result_rows=list(reversed(row['result_rows'])))
        with self.assertRaises(ValueError):
            augment(target([row]), prediction_at=AT, history_records=[changed], history_verifier=verifier)
        late = dict(target([row]), result_rows=[{'car': 1, 'rank': 1}])
        with self.assertRaises(ValueError):
            augment(late, prediction_at=AT, history_records=[row], history_verifier=verifier)
