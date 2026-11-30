"""Bounded official B-head replay contract tests without provider requests."""
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from research.chatgpt_dt_r1 import official_prior_back_head as head
from scripts import keirin_dt_r1_blind_day as blind


class OfficialPriorBackReplayTests(TestCase):
    def test_predictions_for_all_inputs_precede_prefetch_and_target_reads(self):
        race_ids = tuple(f'20261129{venue:02d}{number:02d}' for venue in range(21, 26)
                         for number in range(1, 13))[:head.REPLAY_REGISTRY_SIZE]
        current = SimpleNamespace(head=head.RESULT_PIN, index={'originals': dict.fromkeys(race_ids, {})})
        source = SimpleNamespace(head=head.SOURCE_PIN, index=current.index)
        card = dict(cutoff_at='2026-11-29T12:00:00+09:00', starters=[1, 2, 3])
        frozen = dict.fromkeys(race_ids[:head.REPLAY_COHORT_SIZE], card)
        at = datetime(2026, 11, 30, tzinfo=timezone.utc)
        events = []

        def predict(_models, row, _hist, *, inputs_as_of):
            events.append('prediction')
            if row['race_id'] == race_ids[49]:
                raise ValueError('fixture')
            return dict(eight_card_columns={1: .35, 2: .45, 3: .20},
                        with_prior_back={1: .6, 2: .25, 3: .15}), int(row['race_id'] != race_ids[0]), 3

        def result(_store, rid, _private, _meta, _now, *, phase_fields):
            events.append('result')
            if rid == race_ids[48]:
                return dict(result_status='VERIFIED_NORMAL')
            return dict(result_status='VERIFIED_NORMAL', back_leader_car=1)

        rows = ((rid, dict(race_id=rid, context_as_of=at.isoformat(), cutoff_at=card['cutoff_at'],
                           riders=[{'car': car} for car in card['starters']]), [], None) for rid in frozen)
        with (patch.object(blind, '_admitted_replay', return_value=(source, race_ids, {}, frozen,
                            dict(forecast_cipher_sha256='a' * 64, projection_sha256='b' * 64))),
              patch.object(blind, '_tactics_input_rows', return_value=rows),
              patch.object(blind, 'validate_forecast', side_effect=lambda row: row),
              patch.object(head, 'load_models', return_value=object()),
              patch.object(head, 'replay_probabilities', side_effect=predict),
              patch.object(blind.settlement, '_prefetch_result_ciphers',
                           side_effect=lambda *_: events.append('prefetch')),
              patch.object(blind.settlement, '_result_row', side_effect=result)):
            report = blind._replay_prior_back_head(current, repo=Path('.'), model_repo=Path('.'),
                day=head.REPLAY_DAY, private=b'fixture', producer_run=head.PRODUCER_RUN,
                client=object(), now=lambda: at)
        self.assertEqual(events, ['prediction'] * 51 + ['prefetch'] + ['result'] * 50)
        self.assertEqual(report['registered_races'], 54)
        self.assertEqual(report['common_labeled_races'], 49)
        self.assertEqual(report['target_result_checks'], 50)
        self.assertEqual(report['input_holds'], {'B_HEAD_PROJECTION_UNVERIFIED': 1})
        self.assertEqual(report['result_holds'], {'OFFICIAL_B_LABEL_UNAVAILABLE': 1})
        self.assertEqual(report['prior_support']['with_history']['common_labeled_races'], 48)
        self.assertEqual(report['prior_support']['without_history']['common_labeled_races'], 1)
        self.assertNotIn('paired', report)
        self.assertNotIn('arms', report)
        self.assertTrue(report['gate']['passed'])
        self.assertNotIn(race_ids[0], repr(report))

    def test_wrong_scope_and_wrong_official_result_pin_stop_before_reads(self):
        with patch.object(blind.continuation, '_runtime') as runtime:
            with self.assertRaisesRegex(ValueError, 'B_HEAD_REPLAY_SCOPE_MISMATCH'):
                blind.run(repo=Path('.'), private_root=Path('.'), day=head.REPLAY_DAY,
                          owner_public_pem=Path('test.pem'), owner_private_pem=b'fixture',
                          replay_prior_back_producer='1')
        runtime.assert_not_called()
        with patch.object(blind, '_admitted_replay') as load:
            with self.assertRaisesRegex(ValueError, 'B_HEAD_RESULT_PIN_MISMATCH'):
                blind._replay_prior_back_head(SimpleNamespace(head='a' * 40), repo=Path('.'),
                    model_repo=Path('.'), day=head.REPLAY_DAY, private=b'fixture',
                    producer_run=head.PRODUCER_RUN, client=object(), now=object())
        load.assert_not_called()

    def test_gate_needs_minimum_common_sample_and_log_loss_guard(self):
        rows = [(1, dict(eight_card_columns={1: .35, 2: .45, 3: .2},
                          with_prior_back={1: .4, 2: .35, 3: .25}), 1, 3)] * 29
        self.assertFalse(head.summarize(rows)['gate']['passed'])
        rows.append((2, dict(eight_card_columns={1: .01, 2: .98, 3: .01},
                             with_prior_back={1: .5, 2: 1e-9, 3: .5 - 1e-9}), 1, 3))
        self.assertFalse(head.summarize(rows)['gate']['passed'])

    def test_only_the_complete_fixed_cohort_discloses_exact_metrics(self):
        one = (1, dict(eight_card_columns={1: .35, 2: .45, 3: .2},
                       with_prior_back={1: .4, 2: .35, 3: .25}), 1, 3)
        for n in (0, 1, 30, 50):
            report = head.summarize([one] * n)
            self.assertEqual(report['gate']['passed'], n >= 30)
            self.assertNotIn('arms', report)
            self.assertNotIn('paired', report)
        report = head.summarize([one] * head.REPLAY_COHORT_SIZE)
        self.assertEqual(report['paired']['candidate_only'], 51)
        self.assertIn('log_loss', report['arms'][head.ARMS[0]])
        for partition in report['prior_support'].values():
            self.assertEqual(set(partition), {'common_labeled_races', 'supported_rider_rows', 'rider_rows'})
