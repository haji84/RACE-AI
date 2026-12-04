"""The starter-only route must use its own authenticated, result-free facts."""

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1 import official_line_hold_inputs as inputs
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.policy import validate_forecast
from scripts.keirin_dt_r1_future_shadow import load_frozen


AT = datetime.fromisoformat('2030-01-15T08:00:00+09:00')
DAY = '2030-01-15'
RACE = '203001155301'
CUTOFF = '2030-01-15T11:00:00+09:00'


def card():
    return dict(race_id=RACE, official_cutoff_at=CUTOFF, source_observed_at=(AT - timedelta(minutes=4)).isoformat(),
                source_sha256='a'*64, competition='A1_A2', round_stage_raw='A級予選',
                lines_known=False, lines_applicable=True, line_groups=[], published_line_groups=[], line_status='CONTESTED',
                riders=[dict(car=c, registration_id=f'{12300+c:06d}', style_raw='追', score_raw='80.00',
                             statistics_raw={'backCnt': str(c)}) for c in range(1, 8)])


class TestOfficialLineHoldInputs(unittest.TestCase):
    def test_projection_runs_the_real_frozen_model_without_line_or_target_labels(self):
        proof = dict(receipt_sha256='b'*64, store_sha='c'*40, readback_at=(AT - timedelta(minutes=1)).isoformat())
        source = card()
        target = inputs._target(source, proof, prediction_at=AT.isoformat())
        self.assertEqual(target['input_sha256'], input_digest(target))
        self.assertEqual(target['race_class'], 'A12')
        self.assertEqual(target['line_status'], 'CONTESTED')
        self.assertFalse(target['lines_known'])
        self.assertFalse(target['result_rows'])
        self.assertTrue(all(rider['official_registration_id'] for rider in target['riders']))
        self.assertTrue(all(rider['win_rate'] is None and rider['age'] is None for rider in target['riders']))
        model, venues = load_frozen(Path.cwd())
        forecast = validate_forecast(inputs.forecast_target(target, AT.isoformat(), model, venues))
        self.assertEqual(len(forecast['trifectas']), 210)
        self.assertEqual(forecast['starters'], list(range(1, 8)))

    def test_projection_refuses_unverified_clocks_and_a_claimed_line(self):
        proof = dict(receipt_sha256='b'*64, store_sha='c'*40, readback_at=(AT + timedelta(minutes=1)).isoformat())
        with self.assertRaisesRegex(ValueError, 'LINE_HOLD_SOURCE_OR_PREDICTION_CLOCK'):
            inputs._target(card(), proof, prediction_at=AT.isoformat())
        proof['readback_at'] = (AT - timedelta(minutes=1)).isoformat()
        with self.assertRaisesRegex(ValueError, 'LINE_HOLD_SOURCE_SCOPE'):
            inputs._target(dict(card(), lines_known=True), proof, prediction_at=AT.isoformat())

    def test_reader_binds_exact_registry_before_replaying_starters(self):
        pin, head, run = 'c'*40, 'd'*40, '123456789'
        producer = dict(run_id=int(run), commit=head, job_id=1, runner_id=3, started_at=AT,
            completed_at=AT + timedelta(seconds=20), archive_sha256='a'*64,
            report=dict(day_jst=DAY, registered_races=1, unadmitted_line_cards_archived=1,
                        new_unadmitted_line_cards_archived=1, line_hold_registry_archive_commit=pin,
                        line_hold_registry_cipher_sha256='e'*64))
        reader = dict(producer, job_id=2, runner_id=4, started_at=AT + timedelta(seconds=20),
            completed_at=AT + timedelta(seconds=30), archive_sha256='b'*64,
            report=dict(day_jst=DAY, line_hold_registry=dict(archive_commit=pin, producer_run_id=run, total=1,
                        cipher_sha256='f'*64, state='SECOND_RUNNER_LINE_HOLD_REGISTRY_SHA_CONFIRMED')))
        current = SimpleNamespace(repo=Path.cwd(), day=DAY, head=head, index={'originals': {}})
        client = SimpleNamespace(read_run_bundle=Mock(return_value=dict(producer=producer, readback=reader)))
        with patch.object(inputs.origin, '_bundle', side_effect=lambda packet, **_: packet), \
                patch.object(inputs.records, 'RecordStore') as store:
            with self.assertRaisesRegex(ValueError, 'LINE_HOLD_READBACK_BINDING'):
                inputs.restore_cards(current, run, b'private-fixture', client=client, now=AT + timedelta(minutes=2))
        store.assert_not_called()

        reader['report']['line_hold_registry']['cipher_sha256'] = 'e'*64
        observed = AT + timedelta(seconds=15)
        meta = dict(cipher_sha256='e'*64, producer_run_id=run, producer_commit=head, observed_at=observed.isoformat())
        source = object()
        stored = dict(observed_at=observed.isoformat(), unadmitted_line_evidence={RACE: source})
        with (patch.object(inputs.origin, '_bundle', side_effect=lambda packet, **_: packet),
              patch.object(inputs.archive, '_cmd', return_value=(0, '')) as lineage,
              patch.object(inputs.records, 'RecordStore') as store,
              patch.object(inputs.records, 'replay_registry', return_value=dict(registered_race_ids=[RACE])),
              patch.object(inputs.line_hold, 'verify', return_value=card()) as parse):
            store.return_value.index = {'registry': meta}
            store.return_value.read.return_value = stored
            verified, held = inputs.restore_cards(current, run, b'private-fixture', client=client,
                                                  now=AT + timedelta(minutes=2))
            lineage.assert_called_once()
            parse.assert_called_once_with(source, now=observed)
            self.assertEqual(held, 0)
            self.assertEqual(verified[RACE][1]['capture_run_id'], run)
            self.assertEqual(verified[RACE][1]['registry_cipher_sha256'], 'e'*64)
            self.assertEqual(verified[RACE][1]['readback_at'], reader['completed_at'].isoformat())

            parse.return_value = dict(card(), official_cutoff_at=(AT + timedelta(minutes=15)).isoformat())
            verified, held = inputs.restore_cards(current, run, b'private-fixture', client=client,
                                                  now=AT + timedelta(minutes=2))
            self.assertEqual((verified, held), ({}, 1))

            parse.return_value = card()
            stored['unadmitted_line_evidence'][RACE] = {'validated_at': (AT - timedelta(seconds=1)).isoformat()}
            verified, held = inputs.restore_cards(current, run, b'private-fixture', client=client,
                                                  now=AT + timedelta(minutes=2), fresh_source_commit=head)
            client.read_run_bundle.assert_called_with(run, policy=inputs.records.POLICY, attempt=1)
            self.assertEqual((verified, held), ({}, 0))
            stored['unadmitted_line_evidence'][RACE]['validated_at'] = observed.isoformat()
            verified, _ = inputs.restore_cards(current, run, b'private-fixture', client=client,
                                               now=AT + timedelta(minutes=2), fresh_source_commit=head)
            self.assertIn(RACE, verified)
            with self.assertRaisesRegex(ValueError, 'LINE_HOLD_NOTIFIED_SOURCE_COMMIT'):
                inputs.restore_cards(current, run, b'private-fixture', client=client,
                                     now=AT + timedelta(minutes=2), fresh_source_commit='f' * 40)
