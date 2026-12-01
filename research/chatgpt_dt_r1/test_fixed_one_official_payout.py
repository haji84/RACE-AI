"""Synthetic checks for pricing sealed, official fixed-one tickets."""

from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from race_ai import keirin_official_exacta_evidence
from scripts import keirin_dt_r1_probability_payout as payout


DAY = '2026-12-01'
PIN = payout.RESULTS[DAY]
RACES = ('202612012401', '202612012402', '202612012403')
CUTOFF = DAY + 'T11:00:00+09:00'
OBSERVED = DAY + 'T11:06:00+09:00'
ARCHIVED = DAY + 'T11:07:00+09:00'
HASH = 'a' * 64
NOW = lambda: datetime.fromisoformat(DAY + 'T18:00:00+09:00')


class FixedOneOfficialPayoutTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            dict(race_id=rid, day=DAY, cutoff_at=CUTOFF, result_cipher_sha256=HASH,
                 official_result_observed_at=OBSERVED, result_at=ARCHIVED,
                 selected_tickets=[dict(cars=[1, 2, 3])], hit=hit)
            for rid, hit in zip(RACES, (1, 0, 0))
        ]
        self.archive = SimpleNamespace(day=DAY, head=PIN, index=dict(
            originals={rid: dict(cutoff_at=CUTOFF) for rid in RACES},
            results={rid: [dict(cipher_sha256=HASH, observed_at=ARCHIVED, monetary_complete=unit)] for rid, unit in
                     zip(RACES, (True, True, False))}))
        self.packet = dict(safe_report=dict(result_archive_commit=PIN, scored_races=3),
                           markets=dict(trifecta=dict(observations=self.rows)))
        self.outcomes = [
            dict(race_id=rid, day=DAY, result_status='VERIFIED_NORMAL', top3=list(order),
                 probability_evidence=dict(official_result_observed_at=OBSERVED,
                                           result_at=ARCHIVED, cipher_sha256=HASH),
                 **({'trifecta_payouts_100yen': {order: 650}} if unit else {}))
            for rid, order, unit in zip(RACES, ((1, 2, 3), (2, 1, 3), (3, 2, 1)), (True, True, False))
        ]

    def measure(self, packet, reader, **options):
        with (patch.object(payout, 'RESULTS', {DAY: PIN}),
              patch.object(payout.records, 'fetch_partial_head'),
              patch.object(payout.records, 'RecordStore', return_value=self.archive),
              patch.object(payout.records, 'prefetch_original_sources'),
              patch.object(payout.settle, '_prefetch_result_ciphers'),
              patch.object(payout.settle, '_result_row', reader)):
            return payout.measure({DAY: packet}, repo=None, owner_private_pem=b'', now=NOW, **options)

    def exacta_packet(self):
        packet = deepcopy(self.packet)
        exactas = []
        for row in packet['markets']['trifecta']['observations']:
            row.update(forecast_cipher_sha256=HASH, input_sha256=HASH, prediction_at=DAY + 'T10:00:00+09:00')
            exactas.append(dict(row, selected_tickets=[dict(cars=[1, 2])]))
        packet['markets']['exacta'] = dict(observations=list(reversed(exactas)))
        return packet

    def test_exacta_uses_matched_pins_and_prices_only_verified_payouts(self):
        outcomes = deepcopy(self.outcomes)
        field = 'R2SHHaraiGakuDispItemSubData'
        present = dict(present=1, valid_ordered_pair=1, matches_first_second=1, labelled_exacta=1)
        for index, outcome in enumerate(outcomes):
            outcome['exacta_evidence'] = dict(state='VERIFIED_EXACTA_PAYMENT', fields={field: present},
                payouts_100yen={tuple(outcome['top3'][:2]): 500}) if index < 2 else dict(
                state='HOLD_EXACTA_FIELD_MISSING', fields={})
        reader = Mock(side_effect=outcomes)
        combined = self.measure(self.exacta_packet(), reader, include_exacta=True)
        exacta = combined.pop('official_exacta_payout')
        self.assertEqual(combined, self.measure(self.packet, Mock(side_effect=self.outcomes)))
        self.assertEqual(exacta['forecast_result_pairs'], 3)
        self.assertEqual(exacta['forecast_hits'], 1)
        self.assertEqual(exacta['monetary_scorable_races'], 2)
        self.assertEqual(exacta['state'], 'OFFICIAL_EXACTA_PAYOUT_PARTIAL')
        self.assertEqual(exacta['unverified_official_payout'], 1)
        self.assertEqual(exacta['missing_official_payout_unit'], 0)
        self.assertEqual(exacta['holds_by_state'], {'HOLD_EXACTA_FIELD_MISSING': 1})
        self.assertEqual(exacta['field_structure'], {field: dict.fromkeys(present, 2)})
        self.assertEqual((exacta['payout_yen'], exacta['stake_yen'], exacta['return_rate']), (500, 200, 2.5))
        self.assertTrue(all(call.kwargs['include_exacta_payment'] for call in reader.call_args_list))
        self.assertNotIn('selected_tickets', str(exacta))
        self.assertNotIn(RACES[0], str(exacta))

    def test_exacta_holds_all_unproven_prices_even_when_one_ticket_hit(self):
        outcomes = [dict(outcome, exacta_evidence=dict(state=state, fields={}))
                    for outcome, state in zip(self.outcomes, ['HOLD_EXACTA_FIELD_MISSING',
                        'HOLD_EXACTA_MARKET_LABEL', 'HOLD_EXACTA_UNIT_UNVERIFIED'], strict=True)]
        exacta = self.measure(self.exacta_packet(), Mock(side_effect=outcomes),
                             include_exacta=True)['official_exacta_payout']
        self.assertEqual((exacta['forecast_hits'], exacta['monetary_scorable_races']), (1, 0))
        self.assertEqual(exacta['state'], 'HOLD_OFFICIAL_EXACTA_PAYOUT_EVIDENCE')
        self.assertEqual(exacta['unverified_official_payout'], 3)
        self.assertEqual(exacta['missing_official_payout_unit'], 1)
        self.assertIsNone(exacta['return_rate'])
        self.assertIsNone(exacta['virtual_roi'])

    def test_exacta_rejects_divergent_sealed_origin_or_hit(self):
        packet = self.exacta_packet()
        packet['markets']['exacta']['observations'][0]['forecast_cipher_sha256'] = 'b' * 64
        reader = Mock()
        with self.assertRaisesRegex(ValueError, 'FIXED_ONE_EXACTA_PAYOUT_BINDING'):
            self.measure(packet, reader, include_exacta=True)
        reader.assert_not_called()
        packet = self.exacta_packet()
        packet['markets']['exacta']['observations'][-1]['hit'] = 0
        with self.assertRaisesRegex(ValueError, 'FIXED_ONE_EXACTA_PAYOUT_HIT'):
            self.measure(packet, Mock(return_value=self.outcomes[0]), include_exacta=True)

    def test_official_payout_preserves_a_loss_and_reports_missing_unit_separately(self):
        reader = Mock(side_effect=self.outcomes)
        summary = self.measure(self.packet, reader)
        self.assertEqual({key: summary[key] for key in (
            'forecast_result_pairs', 'monetary_scorable_races', 'missing_official_payout_unit',
            'hits', 'stake_yen', 'payout_yen', 'virtual_profit_yen', 'return_rate')},
            {'forecast_result_pairs': 3, 'monetary_scorable_races': 2, 'missing_official_payout_unit': 1,
             'hits': 1, 'stake_yen': 200, 'payout_yen': 650, 'virtual_profit_yen': 450, 'return_rate': 3.25})
        self.assertEqual(summary['state'], 'OFFICIAL_TRIFECTA_PAYOUT_MEASURED')
        self.assertEqual(summary['official_result_archive_commits'], {DAY: PIN})
        self.assertNotIn(RACES[0], str(summary))
        self.assertNotIn('selected_tickets', str(summary))
        self.assertTrue(all(call.kwargs == {
            'include_probability_evidence': True, 'include_trifecta_payment': True}
            for call in reader.call_args_list))
        self.assertTrue(all(call.args[-1] == NOW() for call in reader.call_args_list))

    def test_changed_official_revision_or_prediction_clock_stops_settlement(self):
        for field in ('result_cipher_sha256', 'cutoff_at'):
            with self.subTest(field=field):
                packet = deepcopy(self.packet)
                packet['markets']['trifecta']['observations'][0][field] = (
                    'b' * 64 if field.endswith('sha256') else DAY + 'T11:01:00+09:00')
                reader = Mock()
                with self.assertRaisesRegex(ValueError, 'FIXED_ONE_PAYOUT_ORIGINAL_OR_RESULT'):
                    self.measure(packet, reader)
                reader.assert_not_called()

    def test_wrong_ticket_or_official_evidence_is_not_a_financial_miss(self):
        for field in ('top3', 'probability_evidence'):
            with self.subTest(field=field):
                outcome = deepcopy(self.outcomes[0])
                if field == 'top3':
                    outcome[field] = [2, 1, 3]
                else:
                    outcome[field]['official_result_observed_at'] = ARCHIVED
                with self.assertRaisesRegex(ValueError, 'FIXED_ONE_PAYOUT_(HIT|REPLAY)'):
                    self.measure(self.packet, Mock(return_value=outcome))

    def test_authenticated_result_adapter_prices_the_saved_final_revision(self):
        def official(store, original, result, private):
            n = next(i for i, rid in enumerate(RACES) if result is store.index['results'][rid][-1])
            winner = self.outcomes[n]['top3']
            final = dict(race_id=RACES[n], observed_at=OBSERVED, official_cutoff_at=CUTOFF,
                         status='FINAL_NORMAL', refund_status='NONE', winning_triples=[winner],
                         starters=[dict(car=car) for car in (1, 2, 3)],
                         monetary_comparison_eligible=result['monetary_complete'])
            if final['monetary_comparison_eligible']:
                final['payouts_100yen'] = [dict(triple=winner, yen=650)]
            return None, {'official_result': final}, {}

        with patch.object(payout.records, '_replay_saved_result', side_effect=official):
            result = self.measure(self.packet, payout.settle._result_row)
        self.assertEqual((result['hits'], result['stake_yen'], result['payout_yen']), (1, 200, 650))

    def test_exacta_adapter_observes_only_normal_replayed_capture_when_requested(self):
        raw = b'fixture-result'
        rid = RACES[0]
        original = self.archive.index['originals'][rid]
        final = dict(race_id=rid, observed_at=OBSERVED, official_cutoff_at=CUTOFF, status='FINAL_NORMAL',
                     refund_status='NONE', winning_triples=[[1, 2, 3]], starters=[dict(car=i) for i in (1, 2, 3)])
        expected = dict(state='HOLD_EXACTA_FIELD_MISSING', fields={})
        with (patch.object(payout.records, '_replay_saved_result',
                           return_value=(None, {'official_result': final}, {'raw_result': raw})),
              patch.object(keirin_official_exacta_evidence, 'observe', return_value=expected) as observe):
            default = payout.settle._result_row(self.archive, rid, b'', original, NOW())
            self.assertNotIn('exacta_evidence', default)
            observed = payout.settle._result_row(self.archive, rid, b'', original, NOW(), include_exacta_payment=True)
            self.assertEqual(observed['exacta_evidence'], expected)
            observe.assert_called_once_with(raw, final)
            final['status'], final['refund_status'] = 'CANCELLED', 'FULL'
            cancelled = payout.settle._result_row(self.archive, rid, b'', original, NOW(), include_exacta_payment=True)
            self.assertEqual(cancelled['result_status'], 'OFFICIAL_CANCELLED')
            self.assertEqual(observe.call_count, 1)


if __name__ == '__main__':
    unittest.main()
